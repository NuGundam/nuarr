r"""
nuarr - job queue and workers

WHAT THIS FIXES ABOUT TDARR
---------------------------
* Tdarr starts work regardless of what else the box is doing. Here every
  dispatch asks the gate first (Plex busy? balancer running? arr renaming?).
* Tdarr's progress is a percentage with no context. Here each worker reports
  the file, the plan, fps, speed, ETA and the live ffmpeg line.
* Tdarr commits by renaming over the original. Here the output is written to
  NVMe cache, verified, and only then swapped in through fileops - which waits
  for locks and can roll back.
* Cancelling in Tdarr can leave a .tmp behind. Here cancellation kills the
  process AND removes the partial file.

Worker counts come from workers.py and are re-read on every dispatch, so raising
or lowering them takes effect immediately - no restart, like Tdarr's +/- but
honest about the NVENC ceiling.
"""
from __future__ import annotations

import asyncio
import collections
import json
import os
import psutil
import re
import shlex
import sqlite3
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import dvfix, fileops, gate, joblog, rules, workers  # noqa: F401  (rules used in snapshot)
# The two snapshot builders name a local `workers` (the list of running
# Worker objects), which shadows the module; the pause switch reads the
# module through this alias.
from . import workers as _wcfg
from .config import NO_WINDOW, SETTINGS, hidden_si
from .db import cursor, log_event

# ---------------------------------------------------------------- state ----
RUNNING: dict[str, "Worker"] = {}

# Single background thread for best-effort stage bookkeeping - see
# Worker.set_stage. One worker, so transitions persist in the order they
# happened; daemon, so it never holds up shutdown.
_STAGE_DB = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stage-db")

# THE WORK POOL, SEPARATE FROM THE ONE EVERY REQUEST USES.
#
# asyncio.to_thread hands everything to the loop's default executor - by
# default min(32, cores+4) threads, 24 on this box. That pool was carrying the
# job bodies (a subtitle rewrite that counts lines for ninety seconds, a
# Whisper listen of ten to twenty seconds, a picture sample of thirty) AND the
# feeders' library scans (one measured at seventeen seconds) AND every
# endpoint's database read. Measured on the live process: a no-op to_thread
# waited 988 ms for a thread, and every page felt it - /api/workers, a
# handful of key-value reads, took 388 ms.
#
# Long bodies go here now, sized for the sum of every pool's workers with
# room to spare. The default executor keeps the short reads, and is widened at
# startup so a burst of them does not queue either.
WORK = ThreadPoolExecutor(max_workers=48, thread_name_prefix="work")


async def in_work(fn, *args, **kwargs):
    """Run a long, blocking job body on the work pool rather than the loop's
    default executor - see WORK."""
    import functools
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(WORK, functools.partial(fn, *args, **kwargs))
QUEUE: list["Job"] = []
_lock = asyncio.Lock()
_pump_task: asyncio.Task | None = None
PAUSED_REASON: str | None = None

# A SHRINK must save at least this fraction to be committed, otherwise the
# output is discarded and the original kept.
MIN_SAVING = 0.05

# A COMPATIBILITY conversion is allowed to grow - see the size gate in
# _transcode(). 1.75 rather than something tighter because the encoder is
# already capped at maxrateFactor (1.5) x the source bitrate, so a healthy
# conversion lands at or below ~150%; measured AV1 -> HEVC came in at 100-140%.
# This ceiling is not a size policy, it is a "the encode went wrong" detector.
#
# KEPT ONLY AS THE FALLBACK for plans stored before src_height / src_vcodec
# existed. Live decisions use growth_allowance() below, because a flat ratio
# is the wrong instrument - see the comment there.
MAX_GROWTH = 1.75

# HOW MUCH A CONVERSION MAY GROW, AND WHY A RATIO ALONE CANNOT SAY.
#
# A DVD-era Swat Kats episode was converted mpeg4 -> h264 for compatibility.
# It came out at 175% (175 MB -> 306 MB) and was discarded as "the encode
# looks wrong". It was not wrong. The output was 480p at 1.6 Mbps - a
# perfectly ordinary bitrate for standard definition. The file then stayed in
# the codec the conversion existed to remove, got re-flagged by the rule
# check, re-encoded, re-discarded, forever.
#
# Two things the flat ceiling could not know:
#
#   1. OLD CODECS GROW ON PURPOSE. A quality-targeted encode has to reproduce
#      what it is given, and a low-bitrate mpeg4/VC-1/RealVideo source is
#      full of blocking and mosquito noise. Those artefacts are high-frequency
#      detail and cost real bits to preserve. Growth is the expected outcome
#      of converting a bad old encode faithfully, not evidence of a fault.
#
#   2. RATIO IS RELATIVE TO A NUMBER THAT MAY ITSELF BE TINY. Doubling
#      0.8 Mbps is unremarkable; doubling 20 Mbps is not. The same "175%"
#      describes both.
#
# So the question is asked the way a person would ask it: IS THE OUTPUT
# BITRATE SANE FOR THIS RESOLUTION? That reuses the per-tier Mbps ceilings the
# space-saver already exposes in Settings, so the numbers stay ones you set
# and can see - no new hidden constants. And because
#     output_mbps = ratio x source_mbps
# it needs no duration lookup and no second probe.
#
# Generation numbers below are "how efficient is the codec this came from",
# which is what decides whether growth is expected.
_CODEC_GEN = {
    # pre-h264: inefficient, and in practice always low-bitrate sources
    "mpeg1video": 1, "mpeg2video": 1, "mpeg4": 1, "msmpeg4": 1,
    "msmpeg4v1": 1, "msmpeg4v2": 1, "msmpeg4v3": 1, "wmv1": 1, "wmv2": 1,
    "wmv3": 1, "vc1": 1, "h263": 1, "h263p": 1, "flv1": 1, "theora": 1,
    "rv10": 1, "rv20": 1, "rv30": 1, "rv40": 1, "svq1": 1, "svq3": 1,
    "cinepak": 1, "indeo3": 1, "indeo4": 1, "indeo5": 1, "dvvideo": 1,
    # the h264 era
    "h264": 2, "avc": 2, "vp8": 2,
    # modern, more efficient than the usual targets - converting DOWN from
    # these grows by design (the AV1 -> HEVC case this gate first learned on)
    "hevc": 3, "h265": 3, "vp9": 3, "av1": 3,
}
# Ratio headroom by source generation: proportionate growth that needs no
# further justification. Old codecs get more because converting them
# faithfully costs bits (see above).
_GEN_GROWTH = {1: 3.0, 2: 1.75, 3: 1.75}
# The absolute stop. Past this the output is not "larger", it is wrong, and no
# bitrate argument rescues it. Old sources get more room for the same reason
# they get more ratio.
_GEN_HARD_CAP = {1: 4.0, 2: 2.5, 3: 2.5}


def growth_allowance(plan, size_before: int = 0) -> tuple[float, str]:
    """(max acceptable ratio, how it was decided) for a compatibility encode.

    Returns a RATIO so the caller's arithmetic stays unchanged, but the number
    comes from an absolute bitrate judgement:

        allow the LARGER of
            proportionate growth for this codec generation, and
            whatever this RESOLUTION comfortably needs
        but never past the hard cap.

    The middle term is what rescues the DVD case: 3 Mbps is unremarkable for
    standard definition whatever the source happened to be, so an 0.9 Mbps
    mpeg4 may triple and still be ordinary. The hard cap is what stops that
    reasoning being abused - it was tried without one, and a 4 Mbps AV1 file
    could have ballooned 5.5x to 22 Mbps and still passed as "fine for 1080p".
    """
    src_mbps = float(getattr(plan, "source_mbps", 0) or 0)
    height = int(getattr(plan, "src_height", 0) or 0)
    vcodec = (getattr(plan, "src_vcodec", "") or "").lower()
    gen = _CODEC_GEN.get(vcodec, 2)
    gen_ratio = _GEN_GROWTH.get(gen, MAX_GROWTH)
    hard = _GEN_HARD_CAP.get(gen, 2.5)
    if not src_mbps or not height:
        # Plan predates the fields, or the probe gave nothing to reason from.
        return gen_ratio, "no source bitrate on the plan - flat ceiling"
    try:
        from . import rules
        tier = rules._res_tier(height)
        # HALF the space-saver ceiling. That ceiling is "above this we would
        # shrink it" - an upper bound of tolerable, not a target. Half of it
        # is comfortably normal for the resolution, which is the question
        # being asked here.
        comfy = float(rules.CONFIG["spaceSaver"]["maxMbps"][tier]) / 2.0
    except Exception:                                        # noqa: BLE001
        return gen_ratio, "resolution ceiling unavailable - codec ceiling only"
    allowed = min(max(gen_ratio, comfy / src_mbps), hard)
    return (allowed,
            f"up to {allowed * src_mbps:.1f} Mbps is normal for {tier} "
            f"(source {src_mbps:.1f} Mbps {vcodec or 'unknown codec'}, "
            f"{comfy:.1f} Mbps is unremarkable at this resolution)")

REFRESH_DEBOUNCE_S = 120.0
_LAST_REFRESH: dict[tuple[str, int], float] = {}
_refresh_lock = asyncio.Lock()

# ---------------------------------------------------------------- batch ----
# WHY THIS IS NOT "average seconds per file".
#
# The first version averaged wall-clock per finished job. It reported "8s per
# file" and a 2-minute ETA for 61 queued files while NVENC sat pinned at 99%,
# because a SKIPPED file finishes in well under a second and was averaged in
# with real encodes. The mean then lurched every time the mix of skips to
# encodes shifted - which is exactly the bouncing.
#
# Two files are also not equal units of work: a 22-minute episode and a 2-hour
# remux differ by ~6x. So measure THROUGHPUT as media-seconds processed per
# wall second, per pool, and size the remaining queue in media-seconds too.
# That is stable because it does not depend on how the queue is ordered.
BATCH: dict = {
    "started_at": None,
    "done": 0, "skipped": 0,
    # label -> {n, look, pools, last, detail}. A bare count cannot be acted
    # on; see _note_skip.
    "skips": {},
    "pools": {},            # pool -> {media_s, wall_s, rate, n}
    "media_done_s": 0.0,
    "eta_shown": None,
}
_EWMA_ALPHA = 0.25          # a new sample moves the rate by at most a quarter
_ETA_DAMP = 0.3             # the displayed ETA eases toward the computed one


def _pool_stat(pool: str) -> dict:
    return BATCH["pools"].setdefault(
        pool, {"media_s": 0.0, "wall_s": 0.0, "rate": None, "n": 0})


def _batch_note_finish(pool: str, started_at: float, media_s: float,
                       did_work: bool) -> None:
    """Fold one finished job into the batch throughput figures.

    `media_s` is the DURATION OF THE FILE processed, not how long it took.
    A skip counts toward completion but never toward the rate - it consumed no
    encoder time, and letting it into the average is what produced the nonsense
    estimate.
    """
    if BATCH["started_at"] is None:
        return
    BATCH["done"] += 1
    BATCH["media_done_s"] += max(0.0, media_s or 0.0)
    if not did_work:
        # No encoder ran, so this says nothing about throughput. The caller
        # decides whether it was a legitimate skip or a failure - conflating
        # the two hid 20 real failures inside a "skipped" count.
        return
    wall = max(0.001, time.time() - started_at)
    st = _pool_stat(pool or "encode")
    st["media_s"] += max(0.0, media_s or 0.0)
    st["wall_s"] += wall
    st["n"] += 1
    sample = max(0.0, media_s or 0.0) / wall      # media seconds per wall second
    if sample <= 0:
        return
    st["rate"] = sample if st["rate"] is None else (
        _EWMA_ALPHA * sample + (1 - _EWMA_ALPHA) * st["rate"])


def _batch_reset_if_idle(queued: int, running: int) -> None:
    if queued == 0 and running == 0:
        BATCH.update(started_at=None, done=0, skipped=0, failed=0, pools={},
                     skips={}, media_done_s=0.0, eta_shown=None)
    elif BATCH["started_at"] is None:
        BATCH.update(started_at=time.time(), done=0, skipped=0, failed=0,
                     pools={}, skips={}, media_done_s=0.0, eta_shown=None)


# --------------------------------------------------- why a job was skipped --
# A SKIP IS NOT A FAILURE AND IT IS NOT NOTHING EITHER, AND A BARE COUNT
# CANNOT TELL THE TWO APART.
#
# The run line has carried "skipped 41" for as long as it has existed. Forty
# one files that were already correct is the system working exactly as it
# should; forty one files that are not where nuarr thinks they are is a fault
# that will repeat every five minutes until somebody looks. The number is
# identical either way, which is why nobody ever looked.
#
# Measured on this box the first time this was asked for: of 30,000 skipped
# jobs, 29,101 had NO reason recorded at all - 18,667 of them subtitle jobs
# for 154 files the arrs had replaced months ago, handed back by the subtitle
# queue on every top-up, forever. That is what a number with no words next to
# it hides.
#
# So every skip is bucketed into one short phrase, the full note is kept for
# the hover, and the buckets that mean "look at this" say so. First needle to
# match wins, so the specific cases sit above the general ones.
_SKIP_WHY = (
    ("source replaced during the encode", "replaced while it ran", True),
    ("the file is not there",      "the file is not there",        True),
    ("not where nuarr thinks",     "the file is not there",        True),
    ("not on disk",                "the file is not there",        True),
    ("source is gone",             "the file is not there",        True),
    ("already carried out",        "already correct",              False),
    ("already matches",            "already correct",              False),
    ("nothing to change",          "already correct",              False),
    ("no-op",                      "already correct",              False),
    ("image sub to convert",       "no picture subtitles to read", False),
    ("rejected:",                  "the OCR was not good enough",  False),
    ("cues/min",                   "the OCR was not good enough",  False),
    ("cues recovered",             "the OCR was not good enough",  False),
    ("not ocr'd",                  "the OCR was not good enough",  False),
    ("no verdict",                 "no verdict yet - it is asked again", False),
    ("no reading",                 "nothing read yet - it is asked again", False),
    ("produced no srt",            "the OCR tool could not read it", True),
    ("extraction failed",          "the OCR tool could not read it", True),
    ("winerror",                   "the OCR tool could not read it", True),
    ("sharing violation",          "the file was open in something else", True),
    ("timed out",                  "it timed out",                 True),
    ("re-encode produced",         "re-encoding would not shrink it", False),
    ("beyond the ceiling",         "re-encoding would not shrink it", False),
    ("discarded",                  "re-encoding would not shrink it", False),
)
_SKIP_MAX = 24                 # buckets kept per run; the tail folds into +N


def _skip_bucket(text: str) -> tuple:
    """(short phrase, is it worth looking at) for one skip's note."""
    t = (text or "").strip().lower()
    if not t:
        # Deliberately alarming. Every path that skips a job can say why, so
        # this appearing at all is a call site that has not been given words.
        return "no reason recorded", True
    for needle, label, look in _SKIP_WHY:
        if needle in t:
            return label, look
    # An unbucketed note still beats a number: take its first clause.
    first = (text or "").split(" - ")[0].split(":")[0].strip()
    return (first[:48] or "no reason recorded"), False


def _note_skip(job: "Job", pool: str, text: str) -> None:
    """Fold one skipped job into this run's breakdown. Never raises."""
    try:
        label, look = _skip_bucket(text)
        skips = BATCH.setdefault("skips", {})
        d = skips.get(label)
        if d is None:
            if len(skips) >= _SKIP_MAX:
                return
            d = skips[label] = {"n": 0, "look": look, "pools": {},
                                "last": "", "detail": ""}
        d["n"] += 1
        who = pool or job.kind or "job"
        d["pools"][who] = d["pools"].get(who, 0) + 1
        d["last"] = job.title or os.path.basename(job.path or "")
        if text:
            d["detail"] = text[:200]
    except Exception:                                        # noqa: BLE001
        pass                    # telemetry must never be able to fail a job


def _skip_rows(limit: int = 6) -> list:
    """The breakdown the panel draws, biggest bucket first."""
    skips = BATCH.get("skips") or {}
    rows = sorted(skips.items(), key=lambda kv: -kv[1]["n"])
    return [{"why": k, "n": v["n"], "look": bool(v["look"]),
             "pools": sorted(v["pools"], key=lambda p: -v["pools"][p]),
             "last": v["last"], "detail": v["detail"]}
            for k, v in rows[:limit]]


def _forget_queue_row(job: "Job") -> None:
    r"""A vanished source voids the instruction, so drop the row that holds it.

    THE MEASURED CASE. A subs job whose file is gone finished 'skipped' and
    touched nothing else, so its sub_queue row stayed 'queued' and the next
    top-up handed it straight back - 18,667 skipped subtitle jobs over two
    days, all of them the same 154 files an arr had replaced with an upgrade.
    The row describes a file that does not exist; when the replacement is
    scanned, subplan writes a fresh row for the new file. Nothing is lost by
    forgetting this one, and a poll that cannot ever succeed is not work.
    """
    try:
        if job.kind == "subs":
            from . import subqueue
            subqueue.forget(int(job.file_id), "the file is no longer there")
        elif job.kind == "audio":
            from . import audqueue
            audqueue.forget(int(job.file_id), "the file is no longer there")
    except Exception as e:                                   # noqa: BLE001
        joblog.log(f"could not clear the queue row for a vanished file: "
                   f"{type(e).__name__}: {e}", "debug", job.id)


# ---------------------------------------------------- work for dead files --
# A QUEUE ENTRY IS A PROMISE ABOUT A FILE, AND THE FILE CAN LEAVE.
#
# Erik, watching 143 EyeShield episodes get imported under new names while
# the queue went on listing "listen to 1 track
# [DB]Eyeshield 21_-_126_(10bit_DVD480p_x265).mkv": "add logic in the queue
# so it can remove files that are no longer present and or replaced in real
# time".
#
# Until now the only thing that noticed was the dispatcher, at the moment it
# tried to start the job - which is honest but late. The row sits in the
# panel for however long the queue is deep, it is counted in "87 waiting" and
# in the GB pending, and every top-up hands the same dead path back. The run
# before this one finished 1,283 jobs whose entire outcome was "the file is
# not there".
#
# Two questions, two costs. "Has the row been retired or renamed" is a join
# and costs nothing, so it is asked of the whole queue. "Is the file still on
# disk" is a stat on a pool disk that may be asleep, so it is asked of the
# head of the queue - the rows about to run - and walks the rest over
# following passes rather than waking twelve spindles at once.
_REAP = {"at": 0.0, "from": 0}
REAP_EVERY_S = 20.0
REAP_STATS = 400          # how many paths to stat per pass


def drop_queued_for(file_ids, why: str) -> int:
    """Forget every queued job for these files, now. Nothing running is touched.

    Called the moment something else establishes the file is gone - the
    scanner's missing sweep, a replace - so the queue is right immediately
    rather than at the next sweep.
    """
    ids = [int(x) for x in (file_ids or [])]
    if not ids:
        return 0
    gone = []
    try:
        with cursor() as cur:
            qs = ",".join("?" * len(ids))
            rows = cur.execute(
                f"SELECT job_id, id, kind, file_id, title, path FROM jobs "
                f" WHERE state='queued' AND file_id IN ({qs})", ids).fetchall()
            gone = [dict(r) for r in rows]
            if gone:
                cur.execute(
                    "DELETE FROM jobs WHERE state='queued' AND id IN (%s)"
                    % ",".join(str(int(r["id"])) for r in gone))
    except Exception as e:                                       # noqa: BLE001
        joblog.log(f"queue reaper: {type(e).__name__}: {e}", "debug")
        return 0
    for r in gone:
        _forget_owner(r.get("kind") or "", int(r.get("file_id") or 0), why)
        joblog.log(f"dropped from the queue - {why}: "
                   f"{r.get('title') or r.get('path')}", "info",
                   r.get("job_id"))
    return len(gone)


def _forget_owner(kind: str, file_id: int, why: str) -> None:
    """The instruction behind the job goes too, or the feeder hands the same
    dead file back on the next top-up - see _forget_queue_row."""
    try:
        if kind == "subs":
            from . import subqueue
            subqueue.forget(file_id, why)
        elif kind == "audio":
            from . import audqueue
            audqueue.forget(file_id, why)
    except Exception:                                            # noqa: BLE001
        pass


def reap_gone(stats: int = REAP_STATS) -> dict:
    """Take out queue rows whose file is gone, retired or somewhere else.

    Returns what it removed, by reason, so the caller can log one line rather
    than one per row.
    """
    out = {"retired": 0, "moved": 0, "missing": 0, "checked": 0}
    # ---- the free half: what the files table already knows ------------------
    try:
        with cursor() as cur:
            rows = [dict(r) for r in cur.execute(
                "SELECT j.id, j.job_id, j.kind, j.file_id, j.title, j.path, "
                "       f.id fid, f.state fstate, f.path fpath "
                "  FROM jobs j LEFT JOIN files f ON f.id = j.file_id "
                " WHERE j.state='queued' AND j.file_id IS NOT NULL")]
    except Exception as e:                                       # noqa: BLE001
        joblog.log(f"queue reaper: {type(e).__name__}: {e}", "debug")
        return out
    dead: list = []
    for r in rows:
        if r["fid"] is None:
            dead.append((r, "retired", "its row is gone from the library"))
        elif str(r["fstate"] or "") in ("deleted", "missing", "duplicate"):
            dead.append((r, "retired",
                         f"the library has it as {r['fstate']}"))
        elif (r["path"] and r["fpath"]
              and os.path.normcase(str(r["path"]))
              != os.path.normcase(str(r["fpath"]))):
            # THE REPLACED CASE. Same file row, different path: an arr
            # imported over it or a rename moved it, so the instruction was
            # written about bytes that are no longer at that name.
            dead.append((r, "moved", "it has been replaced or renamed since"))
    if dead:
        try:
            with cursor() as cur:
                cur.execute("DELETE FROM jobs WHERE state='queued' AND id IN "
                            "(%s)" % ",".join(str(int(d[0]["id"]))
                                              for d in dead))
        except Exception as e:                                   # noqa: BLE001
            joblog.log(f"queue reaper: {type(e).__name__}: {e}", "debug")
            dead = []
    for r, kind_, why in dead:
        out[kind_] += 1
        _forget_owner(r.get("kind") or "", int(r.get("file_id") or 0), why)
        joblog.log(f"dropped from the queue - {why}: "
                   f"{r.get('title') or r.get('path')}", "info", r.get("job_id"))
    # ---- the paid half: is it actually on the disk --------------------------
    live = {int(d[0]["id"]) for d in dead}
    left = [r for r in rows if int(r["id"]) not in live and r["path"]]
    if not left:
        _REAP["from"] = 0
        return out
    start = _REAP["from"] % len(left)
    window = left[start:start + int(stats)]
    if len(window) < int(stats):
        window += left[:int(stats) - len(window)]
    _REAP["from"] = (start + len(window)) % max(1, len(left))
    missing = []
    for r in window:
        out["checked"] += 1
        try:
            if not os.path.exists(str(r["path"])):
                missing.append(r)
        except Exception:                                        # noqa: BLE001
            continue
    if missing:
        try:
            with cursor() as cur:
                cur.execute("DELETE FROM jobs WHERE state='queued' AND id IN "
                            "(%s)" % ",".join(str(int(r["id"]))
                                              for r in missing))
        except Exception as e:                                   # noqa: BLE001
            joblog.log(f"queue reaper: {type(e).__name__}: {e}", "debug")
            missing = []
    for r in missing:
        out["missing"] += 1
        _forget_owner(r.get("kind") or "", int(r.get("file_id") or 0),
                      "the file is no longer there")
        joblog.log(f"dropped from the queue - the file is no longer on disk: "
                   f"{r.get('title') or r.get('path')}", "info", r.get("job_id"))
    return out


_TYPICAL = {"at": 0.0, "d": 0.0}


def _queued_work() -> tuple[dict, float]:
    """Remaining media-seconds per pool, plus a fallback per-file duration.

    Files that have not been probed yet have no duration, so they are charged
    the average of what this library actually contains rather than treated as
    free - which would make the ETA collapse as soon as the queue is deep.
    """
    per_pool: dict[str, float] = {}
    with cursor() as cur:
        rows = cur.execute(
            "SELECT j.pool pool, "
            "       SUM(COALESCE(f.duration,0)) known_s, "
            "       SUM(CASE WHEN COALESCE(f.duration,0)<=0 THEN 1 ELSE 0 END) unknown "
            "FROM jobs j LEFT JOIN files f ON f.id=j.file_id "
            "WHERE j.state='queued' GROUP BY j.pool").fetchall()
        # the library's typical length barely moves: asked once in ten minutes,
        # not on every 2 s jobs poll (a full scan of files)
        if time.time() - _TYPICAL["at"] > 600:
            avg = cur.execute(
                "SELECT AVG(duration) d FROM files WHERE duration > 0").fetchone()
            _TYPICAL.update(at=time.time(), d=float((avg["d"] if avg else 0) or 0))
    typical = _TYPICAL["d"] or 1800.0     # 30 min default
    for r in rows:
        per_pool[r["pool"] or "encode"] = (float(r["known_s"] or 0)
                                           + float(r["unknown"] or 0) * typical)
    return per_pool, typical


def _ocr_device_of(w) -> str:
    """'gpu' | 'cpu' | '' for the OCR running on this worker.

    Tesseract is CPU-only, so it answers itself. PaddleOCR is whatever the
    install is set up for, and the probe cache is the only honest source -
    reading it rather than calling paddle_info() because this runs inside the
    job snapshot, which the dashboard polls, and a probe spawns a process.
    An empty cache means no claim, not a guess.
    """
    if not (w.pool == "subocr" or getattr(w, "sub_ocr_active", False)):
        return ""
    try:
        from . import subocr as _so
        eng = _so.engine("")
        if not _so.engine_worker(eng):
            return "cpu"                     # Tesseract, always
        # WHICHEVER WORKER ENGINE IT IS, and from the cache only - this runs
        # on a dashboard poll and must not start a child to draw a chip.
        # "not paddle means CPU" was true when Paddle was the only engine
        # with a card; RapidOCR has one too, when its runtime carries CUDA.
        data = _so.engine_cached(eng) or {}
        if not data:
            return ""
        return "gpu" if data.get("cuda") else "cpu"
    except Exception:                                        # noqa: BLE001
        return ""


def _overall(queued: int, workers: list["Worker"]) -> dict:
    running = len(workers)
    total = BATCH["done"] + running + queued
    if not total:
        return {"active": False}

    remaining, typical = _queued_work()

    # in-flight: only the part of each running file still left to do
    for w in workers:
        pool = w.pool or "encode"
        dur = w.duration or typical
        left = max(0.0, 1.0 - min(max(w.progress or 0.0, 0.0), 1.0)) * dur
        remaining[pool] = remaining.get(pool, 0.0) + left

    done_s = BATCH["media_done_s"] + sum(
        min(max(w.progress or 0.0, 0.0), 1.0) * (w.duration or typical)
        for w in workers)
    total_s = done_s + sum(remaining.values())
    fraction = (done_s / total_s) if total_s > 0 else 0.0
    # The media fraction under-reports when finished jobs contributed no
    # media_s (the subocr duration gap: 1,458 done rendered as "RUN 0.1%").
    # The count fraction is coarser but cannot be gaslit by a zero - take
    # whichever says more work has actually happened.
    fraction = max(fraction, BATCH["done"] / total if total else 0.0)

    # Pools drain in parallel, so the run ends when the SLOWEST one finishes.
    eta, per_pool_eta = None, {}
    for pool, left_s in remaining.items():
        rate = _pool_stat(pool)["rate"]
        if not rate or rate <= 0:
            continue
        per_pool_eta[pool] = left_s / (rate * max(1, _capacity(pool)))
    if per_pool_eta and len(per_pool_eta) == len([p for p, v in remaining.items() if v > 0]):
        eta = max(per_pool_eta.values())
    elif per_pool_eta:
        # some pool has no measured rate yet - show what we know, but it will
        # only rise as that pool reports, so flag it rather than pretend
        eta = max(per_pool_eta.values())
    elif workers and not queued:
        known = [w.eta_s for w in workers if w.eta_s]
        if known:
            eta = max(known)

    # STATISTICAL FALLBACK. "measuring throughput..." with 1,458 files done is
    # absurd: the batch's own history IS a throughput measurement. When no
    # pool has a media-seconds rate (a whole batch of jobs whose cost does not
    # track runtime, or a batch started before durations were recorded), fall
    # back to files-per-hour over the batch's own wall clock. Coarser than the
    # media rate - skips and monsters average together - but a real number
    # beats a shrug once enough files have finished to damp the noise.
    eta_basis = "media" if eta is not None else None
    if eta is None and BATCH["done"] >= 8 and BATCH["started_at"]:
        elapsed = time.time() - BATCH["started_at"]
        if elapsed > 60:
            files_per_s = BATCH["done"] / elapsed
            if files_per_s > 0:
                # running jobs count as half-done on average
                eta = (queued + running * 0.5) / files_per_s
                eta_basis = "files"

    # Ease the displayed value rather than snapping. One slow file should nudge
    # the estimate, not redraw it.
    if eta is not None:
        prev = BATCH["eta_shown"]
        BATCH["eta_shown"] = eta if prev is None else (
            _ETA_DAMP * eta + (1 - _ETA_DAMP) * prev)
        eta = BATCH["eta_shown"]

    rates = {p: round(s["rate"], 2) for p, s in BATCH["pools"].items()
             if s.get("rate")}
    return {"active": True, "done": BATCH["done"], "running": running,
            "queued": queued, "total": total,
            "skipped": BATCH.get("skipped", 0),
            "skips": _skip_rows(),
            "failed": BATCH.get("failed", 0),
            "fraction": round(min(1.0, max(0.0, fraction)), 4),
            "eta_s": round(eta) if eta is not None else None,
            "eta_basis": eta_basis,
            "remaining_media_s": round(sum(remaining.values())),
            "rates": rates,
            "started_at": BATCH["started_at"]}

_PROGRESS_RE = re.compile(
    r"frame=\s*(\d+).*?fps=\s*([\d.]+).*?(?:time=\s*(\d+:\d+:\d+\.\d+)).*?speed=\s*([\d.]+)x",
    re.S)
_TIME_RE = re.compile(r"time=\s*(\d+):(\d+):([\d.]+)")


@dataclass
class Job:
    id: str
    file_id: int
    path: str
    title: str
    kind: str = "transcode"        # transcode | remux | ocr_forced | repair
    priority: int = 100
    plan: object | None = None
    disk: str = ""                 # pool disk holding the source, from _claim
    created_at: float = field(default_factory=time.time)


# A FILE THAT IS WAITING TO BE PROCESSED OUTRANKS ONE THAT ALREADY HAS BEEN.
#
# Every feeder queues at its own fixed priority - subtitles 50, listening 80,
# the decode check 90, a transcode 100 - and none of them knows whether the
# file it is queuing is a fresh import or a file done in March being looked at
# again. So a new episode's decode check went in at 90 behind eighty-seven
# checks on old files, its listen at 80 behind forty-six, and the transcode
# that all of that was for waited for the lot. Erik: "push eligible files'
# priority up so they get processed before older existing files".
#
# One rule, at the one door every job comes through: a job on an 'eligible'
# file - past the settle hold, waiting for the processing system - is lifted
# to FRESH_PRIORITY whatever its kind. Below every feeder's band, above the
# promotion band, so a file something is standing still behind still leads
# and a person's move-to-front still wins.
FRESH_PRIORITY = 20
FRESH_STATES = ("eligible",)
# AND FOR A DAY AFTER IT LANDS, WHATEVER ITS STATE. 'eligible' ends the moment
# the transcode finishes, and the sub_ocr the sweep queues five minutes later
# - and any subs fix after that - went in at the backlog's priority (Erik,
# 2026-10-25: "an imported/upgraded file should be fully processed and
# watchable as soon as possible after it lands, subs and all"). first_seen is
# when nuarr took the file in and is never updated, so an upgrade - a new arr
# file id, a new row - is fresh again; a re-scan of an old file is not.
FRESH_S = 24 * 3600.0

# AND WITHIN THAT BAND, THE NEWEST ARRIVAL FIRST. Two files both waiting to
# be processed are not equal: the one that landed ten minutes ago is the one
# somebody is about to look for, and the one that has waited a day has, by
# definition, been waited for. So the tie inside the fresh band is broken by
# when nuarr first saw the file, newest first - and only there. Everything
# above the band keeps queue order, so the backlog is still worked in the
# order it was queued. Used by the dispatcher and by the queue panel's own
# sort, so what the panel shows is what the claimer does.
FRESH_TIEBREAK = (f"CASE WHEN j.priority <= {FRESH_PRIORITY} "
                  f"THEN -COALESCE(f.first_seen, 0) ELSE j.created_at END")


def _fresh_priority(state: str, priority: int, first_seen: float = 0.0) -> int:
    if (state or "") in FRESH_STATES or float(first_seen or 0) > time.time() - FRESH_S:
        return min(int(priority), FRESH_PRIORITY)
    return int(priority)


def lift_fresh() -> int:
    """Apply FRESH_PRIORITY to what is ALREADY queued. -> rows lifted.

    The rule is applied at enqueue, so on its own it would take effect one
    feeder pass at a time while everything queued before it kept the old
    order - measured at the restart that introduced it: 59 decode checks on
    eligible files still at 90. Run once at start-up; idempotent, one UPDATE.
    """
    try:
        with cursor() as cur:
            n = cur.execute(
                "UPDATE jobs SET priority=? WHERE state='queued' "
                "  AND priority > ? AND file_id IN "
                "  (SELECT id FROM files WHERE state IN "
                f"   ({','.join('?' * len(FRESH_STATES))}) "
                "   OR COALESCE(first_seen, 0) > ?)",
                (FRESH_PRIORITY, FRESH_PRIORITY, *FRESH_STATES,
                 time.time() - FRESH_S)).rowcount
        return int(n or 0)
    except Exception:                                        # noqa: BLE001
        return 0


class HeldForOrder(ValueError):
    """Not queued yet: an earlier system still has work owed on this file.
    See precedence.py. The feeder offers the file again next pass."""


class NothingToDo(ValueError):
    """The probe says this file needs no work, so no job was created.

    Subclasses ValueError because every existing caller already catches that
    for "could not queue this one" and counts it as skipped - which is exactly
    what this is. They keep working unchanged; only the reporting improves.
    """


# How many files the enqueue path has decided against queueing, for the UI.
SKIPPED_EARLY: dict = {"n": 0, "last": ""}


def _human_bytes(n) -> str:
    """1.4 GB, not 1503238553. Used wherever a raw count would reach a human."""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "— bytes"
    for unit, size in (("TB", 1 << 40), ("GB", 1 << 30), ("MB", 1 << 20),
                       ("KB", 1 << 10)):
        if n >= size:
            v = n / size
            # One decimal below 100 keeps it precise without being noisy; above
            # that the fraction is meaningless next to a moving counter.
            return f"{v:.1f} {unit}" if v < 100 else f"{v:.0f} {unit}"
    return f"{int(n)} B"


# WHAT EACH STEP RUNS ON - the Subtitle maker's, by the step names its card
# shows (submake.STEPS_MAKE / STEPS_DUB and "add the file's signs").
_STEP_USES = {"submake": {
    "prepare": {"tool": "ffmpeg", "hw": "CPU"},
    "listen": {"tool": "Whisper large-v3", "hw": "GPU"},
    "add the file's signs": {"tool": "mkvextract", "hw": "disk"},
    "read the picture": {"tool": "PaddleOCR", "hw": "GPU"},
    "translate": {"tool": "Qwen2.5-7B", "hw": "LLM \u00b7 GPU"},
    "write": {"tool": "nuarr", "hw": "CPU"},
    "put inside the file": {"tool": "mkvmerge", "hw": "disk"},
}}


def _submake_step(stage: str) -> str:
    try:
        from . import submake
        return submake._step_of(stage)
    except Exception:                                            # noqa: BLE001
        return ""


@dataclass
class Worker:
    job: Job
    pool: str                      # encode | passthrough
    started_at: float
    proc: object | None = None
    # True while this job is deliberately frozen because a viewer on
    # its spindle is short of buffer. Shown on the card so a stopped
    # progress bar reads as a decision rather than as a stall.
    paused_for_viewer: bool = False
    # True while auto priority has frozen it because other programs need the
    # machine right now (_freeze_for_others).
    paused_for_others: bool = False
    fps: float = 0.0
    speed: float = 0.0
    progress: float = 0.0          # 0..1
    eta_s: float | None = None
    duration: float = 0.0
    last_line: str = ""
    cancelled: bool = False
    # WHAT IS IT DOING RIGHT NOW.
    # ffmpeg reaching 100% is not the job finishing - the commit, verify, arr
    # refresh and rename all happen afterwards and can take longer than the
    # stream copy did. Without this the UI sat at "99.7% - ETA 0s" for minutes,
    # which reads as stuck rather than busy.
    stage: str = "starting"
    stage_at: float = 0.0
    _spd: float = 0.0                  # smoothed speed, for a stable ETA
    # DISK ACTIVITY. A stream copy is pure I/O, so bytes/second is the number
    # that explains its behaviour - "7.15x" means nothing on its own, but
    # "12 MB/s when this file normally moves at 200" says the pool is the
    # bottleneck. Tracked from ffmpeg's own total_size counter.
    out_bytes: int = 0
    est_out_bytes: int = 0
    src_bytes: int = 0                 # source size, for a shrink/grow read
    # WHICH POOL DISK the source lives on. With 12 letterless disks behind
    # DrivePool, an aggregate throughput figure cannot tell you whether four
    # jobs are spread across four spindles or all queued on one - and that is
    # the difference between a busy pool and a bottlenecked disk.
    disk: str = ""
    dest_disk: str = ""                # where DrivePool actually put the result
    # WHERE THE BYTES ARE READ FROM DURING THE COMMIT, which is not where the
    # original file lives. The encode is written to the cache - a different
    # physical drive - and the commit copies it from there into the pool. The
    # panel used to show "NU-DRIVE-0 -> DrivePool", naming the ORIGINAL
    # file's spindle as the source of a transfer it takes no part in.
    stage_device: str = ""             # the drive the encode is copied FROM
    # COMMIT PROGRESS. The commit is a full copy of the finished file onto the
    # pool - frequently the longest single step in a job - and it reported
    # nothing at all, so the card sat on "placing…" for minutes. These carry
    # the same three facts the encode already shows: where it is going, how
    # fast it is going there, and how long is left.
    commit_bytes: int = 0
    commit_total: int = 0
    commit_bps: float = 0.0
    commit_phase: str = ""             # staging | copying | verifying
    # SIDE OCR, running on a CPU thread beside ffmpeg. It has its own progress
    # and nothing was showing it: the row reported the encode while a second
    # piece of work ran invisibly, and only once ffmpeg exited did the wait
    # admit it existed. These two carry it for the whole job, so "why is this
    # one taking longer than the others" has an answer on the card.
    sub_ocr_frac: float = 0.0
    sub_ocr_stage: str = ""
    sub_ocr_active: bool = False       # holds one of the subocr pool's slots
    # SUBTITLE RESCUE - extracting the tracks ffmpeg could not read and turning
    # them into SRT. Separate from the OCR pair above on purpose: they are
    # different work with different failure modes, and a job can do both. Same
    # shape so the card can render them with the same strip.
    sub_fix_frac: float = 0.0
    sub_fix_stage: str = ""
    # THE QUALITY SEARCH before an encode (vmaftarget.py): a minute or four of
    # sample encodes and VMAF scoring that used to show as a full, motionless
    # bar. Its own strip, with the CQs tried so far.
    vmaf_frac: float = 0.0
    vmaf_stage: str = ""
    vmaf_at: float = 0.0
    vmaf_info: dict = field(default_factory=dict)
    # WHAT THE SEARCH DECIDED, kept for the rest of the job: the card shows it
    # while the encode runs, and it is written into the plan for Activity.
    vmaf_result: dict = field(default_factory=dict)
    _cm_bytes: int = 0
    _cm_at: float = 0.0
    # ffmpeg's out_time does not advance on every file - see read_progress().
    # When it stalls, progress is derived from bytes written instead, and this
    # says so, because a byte-derived percentage on a stream copy is an
    # estimate rather than a measurement and the UI should not pretend
    # otherwise.
    by_bytes: bool = False
    _last_done: float = 0.0
    _stuck: int = 0
    write_bps: float = 0.0             # smoothed, bytes/sec written
    read_bps: float = 0.0              # from the OS, per process
    _last_bytes: int = 0
    _last_bytes_at: float = 0.0
    _last_io: tuple = ()
    _last_io_pid: int = 0
    # BYTES MOVED BY THIS JOB SO FAR, across every process it has run. A rate
    # is a claim about now and decays; these only climb. They are what lets a
    # card say "read 1.4 GB so far" through a subtitle job that runs three
    # mkvextracts and an mkvmerge in turn - each a different pid.
    read_total: int = 0
    write_total: int = 0

    def set_stage(self, name: str) -> None:
        """Record which phase this job is in. Persisted, but never on the loop.

        The comment here used to say "about six per job". The loop guard
        measured 104 writes in 22 seconds: callers re-assert the current stage
        from the progress path, so almost every one of those UPDATEs was
        rewriting a value that had not changed. Two fixes, in order of value:

          1. Skip the no-ops. stage_at now means "when this stage BEGAN", which
             is what it was always read as anyway.
          2. Do the write on a single background thread. This is best-effort
             bookkeeping - the original swallowed every exception rather than
             disturb a running job - so it has no business blocking the event
             loop. One thread, not a pool, because stage transitions have to
             land in the order they happened.
        """
        if self.stage == name:
            return
        self.stage = name
        self.stage_at = time.time()
        # Persist it. This is what lets a restart tell "was still encoding"
        # from "encode finished, was mid-commit" - the difference between
        # redoing an hour of work and finishing a copy.
        jid = self.job.id

        def _persist() -> None:
            try:
                with cursor() as cur:
                    cur.execute("UPDATE jobs SET stage=? WHERE job_id=?",
                                (name, jid))
            except Exception:
                pass                # never let bookkeeping break a running job

        try:
            _STAGE_DB.submit(_persist)
        except Exception:
            pass

    def _decay_io(self) -> None:
        """Let the rates fall to zero when nothing is moving any more.

        A rate is a claim about NOW. Leaving the last value standing turns it
        into a claim about the past that never expires.
        """
        self.read_bps *= 0.5
        self.write_bps *= 0.5
        if self.read_bps < 200_000:
            self.read_bps = 0.0
        if self.write_bps < 200_000:
            self.write_bps = 0.0

    def sample_io(self) -> None:
        """Read this job's own disk counters, both halves, every poll.

        ffmpeg reports what it WROTE; only the OS knows what it READ. On a
        stream copy the read side is the larger half - the source is pulled off
        a pool disk in full - so without this the picture is half missing.
        Called from the snapshot path, which is already once per poll.

        BOTH RATES COME FROM HERE NOW, and that is the fix for a real bug.
        write_bps used to be differenced from ffmpeg's own total_size inside
        the progress loop, which only updates when the byte count GROWS - so
        the moment ffmpeg finished and the job moved on to an inline subtitle
        OCR, the last value froze and stayed on screen. Encanto sat at
        "read 207.5 MB/s write 202.4 MB/s" on a spindle the disk counters
        reported as 1% busy.
        #
        # That was not only wrong on the card. gate._our_bps_by_key() subtracts
        # these figures from each disk's measured throughput to work out how
        # much of the load is NOT nuarr's - so a phantom 410 MB/s would mask
        # real external activity and stop the busy check ever firing on that
        # spindle. One source of truth, and it decays on its own because the
        # instantaneous rate genuinely goes to zero.
        """
        proc = self.proc
        pid = getattr(proc, "pid", None)
        if not pid:
            # ffmpeg has exited - whatever it was moving, it is not moving it
            # now. This is the OCR case: the process is gone and the job lives
            # on doing CPU work.
            self._decay_io()
            return
        try:
            import psutil
            io = psutil.Process(pid).io_counters()
            now = time.time()
            # A NEW PROCESS HAS NEW COUNTERS. A subtitle job runs mkvextract,
            # then another, then mkvmerge - and differencing the second
            # process's counters against the first's produced either a
            # nonsense spike or a clamped zero for the first sample of each.
            if self._last_io and self._last_io_pid != pid:
                self._last_io = ()
            self._last_io_pid = pid
            if self._last_io:
                t0, r0, w0 = self._last_io
                dt = now - t0
                if dt >= 0.5:
                    self.read_total += max(0, io.read_bytes - r0)
                    self.write_total += max(0, io.write_bytes - w0)
                    ir = max(0.0, (io.read_bytes - r0) / dt)
                    iw = max(0.0, (io.write_bytes - w0) / dt)
                    # Same smoothing as before, but applied EVERY sample rather
                    # than only on the samples that moved - which is what makes
                    # it fall as well as rise.
                    self.read_bps = 0.3 * ir + 0.7 * (self.read_bps or ir)
                    self.write_bps = 0.3 * iw + 0.7 * (self.write_bps or iw)
                    if self.read_bps < 200_000:
                        self.read_bps = 0.0
                    if self.write_bps < 200_000:
                        self.write_bps = 0.0
                    self._last_io = (now, io.read_bytes, io.write_bytes)
            else:
                self._last_io = (now, io.read_bytes, io.write_bytes)
        except Exception:
            # the process may have exited between poll and read - not an error,
            # but the rates are no longer true either
            self._decay_io()

    def why_pool(self) -> str:
        """Plain-English reason this job is in the pool it is in."""
        if self.pool == "subocr":
            return ("Reading picture subtitles into text. Background work — it "
                    "waits behind everything else and stays off any disk "
                    "someone is watching from.")
        if self.pool == "listen":
            return ("Listening to this file's audio through Whisper to learn "
                    "what language each track is. GPU work in its own pool, "
                    "so it neither takes an encode slot nor waits behind one.")
        if self.pool == "verify":
            return ("The second opinion on a subtitle row the board is unsure "
                    "about: Whisper listens where the lines are, Qwen reads them, "
                    "the screen reader weighs in, and the votes settle it. GPU "
                    "work on the heavy lane, one at a time, fed at the pace set "
                    "on the Subtitle AI page.")
        if self.pool == "qwen":
            return ("The Qwen judge over the burned-in subtitle check's pictures "
                    "and the doubtful track titles: one batch a job, the model "
                    "loaded once for all of them. GPU work on the heavy lane.")
        if self.pool == "subtiming":
            return ("Lining up this file's text subtitles with the speech in "
                    "its audio: a track that is late, early or drifting is "
                    "corrected in place with mkvmerge. CPU work in its own "
                    "pool, fed at the hourly pace set on the Subtitles page.")
        if self.pool == "submake":
            return ("Making English subtitles for a file that has none: Whisper "
                    "listens to what is said, PaddleOCR reads what is written on "
                    "screen, Qwen translates - then the track goes inside the "
                    "file. GPU work on the heavy lane, one file at a time, after "
                    "the file's checks and its encode are done.")
        if self.pool == "subread":
            return ("Reading what this file's subtitles actually carry \u2014 "
                    "sampling the picture for burned-in words, or reading a "
                    "track's events to judge its title. A measurement, not a "
                    "change: nothing is written to the file.")
        if self.pool == "decode":
            return ("Checking this file still plays \u2014 five short windows, "
                    "90 seconds of it in all, taken from the start, the "
                    "middle and the end. Nothing is written and nothing is "
                    "kept: the only question is whether the frames come out. "
                    "Its own pool, lowest priority, and never on a disk "
                    "somebody is watching from.")
        if self.pool == "audio":
            return ("Correcting what this file's audio tracks SAY they are. "
                    "One header write each — the video is never touched — "
                    "so it has its own pool and can never take a slot a "
                    "transcode is waiting for.")
        if self.pool == "subs":
            return ("Settling this file's subtitles — taking in what is beside "
                    "it, removing what is inside twice, correcting a title. "
                    "Its own pool, so it can never take a slot a transcode is "
                    "waiting for.")
        if self.pool == "handler":
            return ("Repairing the file first, so it is not rebuilt and then "
                    "changed again underneath.")
        p = self.job.plan
        if self.pool == "encode":
            return ("Rebuilding the picture on the graphics card. This is the "
                    "slow kind of job, so only a few run at once.")
        bits = []
        if p is not None:
            if getattr(p, "strip_dv", False):
                bits.append("removing the Dolby Vision layer")
            ops = [o for o in getattr(p, "audio_ops", []) if o.get("to") != "copy"]
            if ops:
                bits.append(f"converting {len(ops)} audio track"
                            f"{'s' if len(ops) > 1 else ''}")
            if getattr(p, "keep_subs", None) is not None and p.clear_flags:
                bits.append("tidying subtitle settings")
        detail = ", ".join(bits) if bits else "changing tracks and settings only"
        return (f"The picture is untouched — {detail}. Copying at disk speed, "
                f"no quality lost.")

    def eta_now(self) -> tuple:
        r"""(seconds left, whose estimate it is) - (None, False) when neither.

        FOUR OF THE FIVE ROWS SAID "estimating..." FOREVER. eta_s is ffmpeg's
        own figure, and the rule here was "only while the stage is literally
        `encoding`" - which is a transcode stage. So a decode check at 80%, a
        listen on track 1 of 4 and a subtitle read on frame 3 of 4 all said
        they were still working it out, from the first second to the last,
        because the only kind of job that could ever have an answer was the
        one with an encoder in it.

        Nothing about those jobs is unknowable. They report progress - real
        progress, counted in windows, tracks and frames - and they have been
        running for a known time, and elapsed x (1-p)/p is the estimate
        anything else would make. It is worse than ffmpeg's, which is why the
        second half of the answer says which one you are looking at and the
        card marks ours with a `~`.

        WHAT IT REFUSES TO ANSWER, because a wrong number is worse than none:
          - under 5% or under three seconds in, where the extrapolation is
            mostly noise (a job that spends two seconds opening a file would
            claim an hour);
          - while the job is paused for a viewer or for load, because
            progress is not moving and an estimate from a stopped clock is a
            lie the card would keep telling;
          - past 99.9%, where "0s" beside a job still committing reads as the
            hang this rule was originally written to avoid.
        """
        if self.eta_s and self.stage == "encoding":
            return (round(self.eta_s), False)            # ffmpeg's own
        if getattr(self, "paused_for_viewer", False) \
                or getattr(self, "paused_for_load", False) \
                or getattr(self, "paused_for_others", False):
            return (None, False)
        try:
            p = float(self.progress or 0.0)
            el = time.time() - self.started_at
        except Exception:                                # noqa: BLE001
            return (None, False)
        if p < 0.05 or p >= 0.999 or el < 3.0:
            return (None, False)
        left = el * (1.0 - p) / p
        # "~0s left" IS NOT AN ESTIMATE, it is the stuck clock this rule was
        # written to avoid wearing a tilde. Seen live on a repack at 99.85%,
        # which the card rounds to 100%: under two seconds there is nothing
        # left to predict and "finishing" is the honest word.
        if left < 2.0 or left > 86400:
            return (None, False)
        return (round(left), True)

    def what_runs(self) -> dict:
        r"""Which tool is doing this job right now, and on which silicon.

        THE CARD SAID "encoding" AND LEFT THE REST TO BE INFERRED. Whether the
        encode was on the GPU or the CPU, whether the decode was too, whether
        a subtitle job was copying a container or writing a header - all of
        it was knowable from the plan and the stage, and none of it was said.
        Erik asked to see "what hardware and tool is doing the work", and the
        honest answer changes by STAGE, not by job: a sub_ocr job is Tesseract
        on the CPU for ten minutes and then mkvmerge on a disk for two, and a
        chip that said one of those for the whole job would be wrong half the
        time.

        So this reads the stage and the plan and says what is true at this
        moment. Where nothing is running yet it says so rather than guessing.
        """
        st = (self.stage or "").lower()
        kind = getattr(self.job, "kind", "") or ""
        p = self.job.plan
        fam = ((getattr(p, "venc", None) or {}).get("family") or "").lower()
        fam_word = {"nvenc": "GPU \u00b7 NVENC", "qsv": "GPU \u00b7 QuickSync",
                    "amf": "GPU \u00b7 AMF", "vaapi": "GPU \u00b7 VA-API",
                    "x264": "CPU \u00b7 x264", "x265": "CPU \u00b7 x265",
                    "cpu": "CPU"}.get(fam, ("GPU" if fam and fam != "cpu"
                                            else "CPU"))
        # STAGES THAT ARE THE SAME WHATEVER THE KIND.
        if not st or st in ("probing",):
            return {"tool": "ffprobe", "hw": "disk", "why": "reading the header"}
        if st.startswith("waiting"):
            return {"tool": "", "hw": "", "why": "waiting - nothing is running"}
        if st in ("committing", "done", "flags", "arr refresh / rename"):
            if st == "flags":
                return {"tool": "mkvpropedit", "hw": "disk",
                        "why": "writing header flags in place"}
            return {"tool": "file copy" if st == "committing" else "",
                    "hw": "disk" if st == "committing" else "",
                    "why": "moving the finished file into place"
                           if st == "committing" else st}
        if kind == "transcode":
            if st.startswith("finding quality"):
                return {"tool": "ffmpeg + VMAF", "hw": fam_word.split(" ")[0] + " + CPU",
                        "why": "short sample encodes at several quality settings, each scored "
                               "against the source on the processor"}
            if st == "encoding":
                if getattr(p, "encode", False):
                    # THE DECODE PATH IS WHATEVER build_ffmpeg DECIDED, not a
                    # sentence written here. It wrote it onto the plan when
                    # it built the command; before that there is no command
                    # and nothing to claim.
                    _dec = getattr(p, "decode_hw", "") or ""
                    return {"tool": "ffmpeg", "hw": fam_word,
                            "why": ((getattr(p, "venc", None) or {})
                                    .get("family_why") or
                                    ("re-encoding the video; " + _dec if _dec
                                     else "re-encoding the video"))}
                return {"tool": "ffmpeg", "hw": "disk \u00b7 stream copy",
                        "why": "no decode and no encode - the streams are "
                               "copied at disk speed"}
            if "subtitle" in st or "rescu" in st:
                return {"tool": "mkvmerge", "hw": "disk",
                        "why": "container copy - no decode"}
            return {"tool": "ffmpeg", "hw": fam_word if getattr(p, "encode",
                                                                False)
                    else "disk", "why": st}
        if kind == "sub_ocr":
            if st == "ocr":
                # WHICH ENGINE AND WHICH SILICON, ASKED. This said Tesseract
                # on the CPU with "no GPU path exists for this" written
                # underneath it, which was true when Tesseract was the only
                # reader and has been wrong since the engine became a
                # setting. On this machine that path reads a cue in 0.17s on
                # the card against 17.8s on the processor.
                eng, dev = "the OCR", "cpu"
                try:
                    from . import subocr as _so
                    which = _so.engine("")
                    eng = _so.engine_name(which)
                    dev = _so.device(which)
                except Exception:                        # noqa: BLE001
                    pass
                return {"tool": eng, "hw": dev.upper(),
                        "why": ("reading picture subtitles into text on the "
                                "card" if dev == "gpu" else
                                "reading picture subtitles into text, one "
                                "thread per job")}
            if "mux" in st or "embed" in st:
                return {"tool": "mkvmerge", "hw": "disk",
                        "why": "container copy - no decode"}
            return {"tool": "ffmpeg", "hw": "disk", "why": st}
        if kind == "subs":
            if "count" in st:
                return {"tool": "mkvextract", "hw": "disk",
                        "why": "pulling a track out to count its lines"}
            if "rebuild" in st or "marker" in st or st == "subtitles":
                return {"tool": "mkvmerge", "hw": "disk",
                        "why": "container copy - no decode"}
            if "title" in st:
                return {"tool": "mkvpropedit", "hw": "disk",
                        "why": "header write in place"}
            if "recycl" in st:
                return {"tool": "file move", "hw": "disk", "why": st}
            if "re-read" in st:
                return {"tool": "mkvmerge -J", "hw": "disk",
                        "why": "reading the rebuilt header back"}
            return {"tool": "mkvmerge", "hw": "disk", "why": st}
        if kind == "audio":
            return {"tool": "mkvpropedit", "hw": "disk",
                    "why": "header write in place - nothing decoded"}
        if kind == "listen":
            dev = ""
            try:
                from . import audiolang as _al
                dev = getattr(_al, "_MODEL_DEV", "") or ""
            except Exception:                            # noqa: BLE001
                pass
            # "loading", NOT A GUESS. _MODEL_DEV is set when the model has
            # actually landed on a device; until then the chip does not know
            # and says so, rather than printing GPU and being wrong on a
            # box whose card was busy.
            return {"tool": "Whisper",
                    "hw": ("GPU \u00b7 CUDA" if dev == "cuda"
                           else "CPU" if dev == "cpu" else "loading"),
                    "why": "the language identifier over five 30-second "
                           "windows; the audio is decoded by ffmpeg first"}
        if kind == "subread":
            # WHICH OCR, ASKED RATHER THAN TYPED. This said Tesseract while
            # the action line on the same card said PaddleOCR - two lines of
            # one card disagreeing about which program is running, because
            # the name was hardcoded here when Tesseract was the only one.
            if "sampl" in st or "frame" in st or "floor" in st:
                # AND WHICH SILICON, ASKED TOO. This said CPU on a machine
                # reading on an A5000, because the engine name was made a
                # question here and the hardware was left typed in on the
                # very next line. The `listen` branch above has read
                # audiolang's real model device since the day it was written.
                #
                # ONE STAGE, TWO PIECES OF SILICON: ffmpeg decodes the
                # frames on the CPU and the OCR reads the best of them on the
                # card, so a single word cannot be true. It names both - and
                # asks which engine and which device rather than saying, which
                # is the bug this line already had once.
                eng, dev = "the OCR", "cpu"
                try:
                    from . import hardsub as _hs, subocr as _so
                    which = _hs.ocr_engine()
                    eng = _so.engine_name(which)
                    dev = _so.device(which)
                except Exception:                        # noqa: BLE001
                    pass
                # WHICH HALF IS THE BIG ONE, said out loud. "GPU · reading"
                # next to a job sitting at nine cores reads as a broken
                # promise; the promise was only ever about the reading. Six
                # ffmpeg processes pull 24 frames (145 cpu-seconds on a 1080p
                # episode, measured) and the card sees only the crops that
                # pass the brightness floor - a fraction of a second each.
                hw = ("CPU \u00b7 frames, GPU \u00b7 reading" if dev == "gpu"
                      else "CPU")
                return {"tool": f"ffmpeg + {eng}", "hw": hw,
                        "why": f"frames decoded by ffmpeg on the CPU, and the "
                               f"bright text low in the picture shown to "
                               f"{eng} on the "
                               f"{'graphics card' if dev == 'gpu' else 'CPU'}"
                               + (" - the frames are nearly all of the work "
                                  "(six at a time, 24 in all), the reading is "
                                  "the small half" if dev == "gpu" else "")}
            if "verdict" in st:
                return {"tool": "sqlite", "hw": "disk",
                        "why": "writing what the frames said, and re-planning "
                               "the file if the answer moved"}
            return {"tool": "mkvextract", "hw": "disk",
                    "why": "pulling the track out to read its events"}
        if kind == "decode":
            return {"tool": "ffmpeg", "hw": "CPU \u00b7 software decode",
                    "why": "decoding real frames from five places in the file "
                           "and throwing them away - what they look like does "
                           "not matter, only that they decode. On the "
                           "processor on purpose: a graphics decoder glides "
                           "past the kind of damage this is hunting for"}
        # THE KINDS THAT CAME LATER AND SAID NOTHING. Subtitle timing, the
        # Subtitle maker, the second opinion and the judge all fell through to
        # the empty answer below, so their cards had no tool and no hardware
        # on them at all.
        if kind == "subtiming":
            if "putting it back" in st:
                return {"tool": "mkvmerge --sync", "hw": "disk",
                        "why": "container copy with the track's timestamps moved - nothing decoded"}
            if "rewriting the cue" in st:
                return {"tool": "nuarr", "hw": "CPU", "why": "rewriting each line's times"}
            if "method 3" in st:
                return {"tool": "Whisper large-v3 + subalign", "hw": "GPU · small on the CPU if the card is full",
                        "why": "hearing every word, then laying the track's own lines onto them"}
            if "method 2" in st or "word check" in st or "hearing" in st:
                return {"tool": "Whisper small", "hw": "GPU \u00b7 CPU if the card is full",
                        "why": "hearing the words and when each is said, to compare with the lines"}
            return {"tool": "Silero VAD + ffmpeg", "hw": "CPU",
                    "why": "finding where speech is in the audio and lining the track up against it"}
        if kind == "submake":
            u = _STEP_USES["submake"].get(_submake_step(st)) or {}
            return {"tool": u.get("tool", ""), "hw": u.get("hw", ""), "why": self.stage or ""}
        if kind == "verify":
            return {"tool": "Whisper + Qwen2.5-7B", "hw": "GPU \u00b7 LLM",
                    "why": "Whisper listens where the lines are; the model's vote is counted with the readers'"}
        if kind == "qwen":
            return {"tool": "Qwen2.5-7B", "hw": "LLM \u00b7 GPU", "why": "judging the lines read off the picture"}
        return {"tool": "", "hw": "", "why": st}

    def step_uses(self) -> dict:
        """{step name: {tool, hw}} for the card's step line - what each step
        of this job runs on, the ones already done and the ones to come."""
        kind = getattr(self.job, "kind", "") or ""
        if kind == "submake":
            return dict(_STEP_USES["submake"])
        if kind == "transcode":
            p = self.job.plan
            fam = ((getattr(p, "venc", None) or {}).get("family") or "").lower()
            enc_hw = {"nvenc": "GPU \u00b7 NVENC", "qsv": "GPU \u00b7 QuickSync", "amf": "GPU \u00b7 AMF",
                      "vaapi": "GPU \u00b7 VA-API", "x264": "CPU \u00b7 x264", "x265": "CPU \u00b7 x265",
                      "cpu": "CPU"}.get(fam, "GPU" if fam else "GPU")
            return {
                "probe": {"tool": "ffprobe", "hw": "disk"},
                "prepare": {"tool": "nuarr", "hw": "CPU"},
                "find quality": {"tool": "ffmpeg + VMAF", "hw": enc_hw.split(" ")[0] + " + CPU"},
                "encode": {"tool": "ffmpeg", "hw": enc_hw},
                "copy": {"tool": "ffmpeg / mkvmerge", "hw": "disk"},
                "move into the library": {"tool": "file copy", "hw": "disk"},
                "update Sonarr/Radarr": {"tool": "Sonarr/Radarr", "hw": "network"},
            }
        return {}

    def as_dict(self) -> dict:
        el = time.time() - self.started_at
        eta, eta_est = self.eta_now()          # asked once, reported twice
        p = self.job.plan
        return {
            # WHICH TOOL, ON WHICH SILICON, RIGHT NOW. Per stage, because a
            # job changes tools as it goes and a chip is only worth having if
            # it is true at the moment you read it.
            "doing": self.what_runs(),
            "job_id": self.job.id, "pool": self.pool, "title": self.job.title,
            "file": os.path.basename(self.job.path), "kind": self.job.kind,
            "path": self.job.path,
            "why_pool": self.why_pool(),
            # A SUBTITLE JOB HAS NO Plan OBJECT - its instruction was decided
            # by subplan long before the job existed - so without this the
            # card showed a file, a bar and nothing about what was being done
            # to it. The steps are stashed on the worker when it starts and
            # reported in the same shape a transcode's actions are, so the
            # card needs no special case to draw them.
            "actions": ([{"kind": "subtitle", "what": s, "why": why, "detail": ""}
                         for s, why in zip(getattr(self, "sub_steps", []),
                                           getattr(self, "sub_why", []))]
                        if getattr(self, "sub_steps", None)
                        else [{"kind": a.kind, "what": a.what, "why": a.why,
                               "detail": a.detail}
                              for a in getattr(p, "actions", [])]),
            "plan": (getattr(self, "sub_summary", "")
                     or (self.job.plan.summary() if self.job.plan else "")),
            # WHICH SILICON IS DOING THIS ONE. The encoder is a per-library
            # choice that can silently fall back, so the card has to say what
            # is really running rather than leave it to be inferred from the
            # settings page - those two can legitimately differ.
            "venc": ({"family": (getattr(p, "venc", None) or {}).get("family"),
                      "encoder": (getattr(p, "venc", None) or {}).get("encoder"),
                      "preset": (getattr(p, "venc", None) or {}).get("preset"),
                      "cq": (getattr(p, "venc", None) or {}).get("cq"),
                      "why": (getattr(p, "venc", None) or {}).get("family_why")}
                     if getattr(p, "encode", False) else None),
            "fps": round(self.fps, 1), "speed": round(self.speed, 2),
            "progress": round(self.progress, 4),
            # A frozen progress bar with no explanation reads as a hang, and
            # this one is deliberate - so it has to say so on the card.
            "paused_for_viewer": bool(getattr(self, "paused_for_viewer", False)),
            "paused_for_load": bool(getattr(self, "paused_for_load", False)
                                    or getattr(self, "paused_for_others", False)),
            "paused_for_others": bool(getattr(self, "paused_for_others", False)),
            "paused_for_cap": _FROZEN_KIND.get(getattr(getattr(self, "job", None), "id", ""), "") == "cap",
            "pace_factor": float(getattr(self, "pace_factor", 0.0) or 0.0),
            "pace_why": getattr(self, "pace_why", "") or "",
            # Only ffmpeg's OWN estimate while ffmpeg is running; ours from
            # progress for everything else. See eta_now().
            "eta_s": eta, "eta_est": eta_est,
            "elapsed_s": round(el), "last_line": self.last_line,
            "cancelled": self.cancelled,
            "stage": self.stage,
            "stage_s": round(time.time() - self.stage_at) if self.stage_at else 0,
            # THE JOB'S OWN LIST OF STEPS and where it is in it, for the card's
            # step line - set by the kinds that know their steps (submake).
            "steps": list(getattr(self, "steps", None) or []),
            "step_uses": self.step_uses(),
            "step": int(getattr(self, "step", -1)),
            "stage_note": getattr(self, "stage_note", "") or "",
            "out_bytes": self.out_bytes,
            "est_out_bytes": self.est_out_bytes,
            "src_bytes": self.src_bytes,
            # Whether growing is the POINT of this job. Some conversions trade
            # size for compatibility on purpose - an unplayable 8 GB file that
            # becomes a playable 9 GB one is a success - and without this the
            # card can only warn about every increase equally.
            "grow_ok": bool(getattr(p, "grow_ok", False)),
            "disk": self.disk,
            "dest_disk": self.dest_disk,
            "stage_device": self.stage_device,
            "write_bps": round(self.write_bps),
            "read_bps": round(self.read_bps),
            "io_bps": round(self.write_bps + self.read_bps),
            "read_total": int(self.read_total),
            "write_total": int(self.write_total),
            "commit_bytes": self.commit_bytes,
            "commit_total": self.commit_total,
            "commit_bps": round(self.commit_bps),
            "commit_phase": self.commit_phase,
            "sub_ocr_frac": round(self.sub_ocr_frac, 4),
            "sub_ocr_stage": self.sub_ocr_stage,
            # Whether an INLINE OCR is running on this job. The card needs to
            # distinguish "no disk rates because the phase is pure CPU" from
            # "no disk rates because something is wrong", and the pool alone
            # cannot say - this is a passthrough job doing OCR work, not a
            # member of the subocr pool.
            "sub_ocr_active": bool(self.sub_ocr_active),
            # WHICH PROCESSOR THE OCR IS ON, for the same reason `venc` is
            # here: the card should report what is running, not what the
            # settings imply. The stage line already carries it as text
            # ("PaddleOCR - GPU"), but text meant for reading is a poor
            # thing to parse, and the card was flatly calling GPU work CPU
            # work because the label predated there being a choice.
            "ocr_device": _ocr_device_of(self),
            "sub_fix_frac": round(self.sub_fix_frac, 4),
            "sub_fix_stage": self.sub_fix_stage,
            "vmaf_frac": round(self.vmaf_frac, 4),
            "vmaf_stage": self.vmaf_stage,
            "vmaf_at": self.vmaf_at,
            "vmaf_info": self.vmaf_info,
            "vmaf_result": self.vmaf_result,
            "by_bytes": self.by_bytes,
            # Seconds left on the commit copy, from the smoothed rate. Computed
            # here rather than in the browser so it cannot disagree with the
            # numbers beside it.
            "commit_eta_s": (
                round((self.commit_total - self.commit_bytes) / self.commit_bps)
                if self.commit_bps > 0 and self.commit_total > self.commit_bytes
                else None),
        }


# ------------------------------------------------------------- helpers -----
def _hms(t: str) -> float:
    m = _TIME_RE.search(t)
    if not m:
        return 0.0
    h, mi, s = m.groups()
    return int(h) * 3600 + int(mi) * 60 + float(s)


def _ffmpeg_exe() -> str:
    """nuarr's own ffmpeg if installed, else the configured fallback.

    Resolved per call rather than cached: a staged build is applied while the
    server runs, and a cached path would keep launching the old binary until a
    restart - which is exactly the sort of silent staleness this module exists
    to remove.
    """
    try:
        from . import ffmpeg_update
        return ffmpeg_update.installed_paths()[0]
    except Exception:
        return SETTINGS.ffmpeg


def _ffprobe_exe() -> str:
    try:
        from . import ffmpeg_update
        return ffmpeg_update.installed_paths()[1]
    except Exception:
        return SETTINGS.ffprobe


async def probe(path: str) -> dict | None:
    """ffprobe one file. Cached into the DB so a rescan does not re-probe."""
    # -show_chapters IS THE WHOLE OF IT.
    #
    # Matroska carries named chapters and release groups label them: Undead
    # Unluck S01E06 ships Prologue / Part A / OP / Part B / Part C / Part D /
    # ED / Preview. That is testimony about where the theme songs are, written
    # by somebody who had the episode in front of them - and no probe in this
    # codebase had ever asked for it, so nuarr could not see it.
    #
    # It is in the same header ffprobe is already reading, so it costs
    # nothing, and the whole dict is what gets stored in file_probes, so the
    # chapters reach the cache with no schema change. See chapters.py for what
    # reads them and how little it trusts them.
    proc = await asyncio.create_subprocess_exec(
        _ffprobe_exe(), "-v", "quiet", "-print_format", "json",
        "-show_streams", "-show_format", "-show_chapters", path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        creationflags=NO_WINDOW)
    out, _ = await proc.communicate()
    try:
        return json.loads(out.decode("utf-8", "replace"))
    except Exception:
        return None


def _library_of(file_id: int) -> str:
    r"""Which library a file belongs to, for the planner.

    WITHOUT THIS THE SETTINGS PAGE IS DECORATIVE. Every per-library rule -
    which subtitle languages to keep, whether a covered picture track is
    removed or merely switched off - is stored against a library name, and
    rules._policy() falls back to the SHIPPED DEFAULTS when it is not told
    which library it is planning for. The planner was never told. So a person
    could turn "remove the picture copy once the text exists" on for all six
    libraries, watch the page confirm it, and have every job quietly plan
    against a default of off.

    It surfaced as jobs finishing 'skipped' in the activity feed: the
    out-of-sync check asks the planner WITH the library and found 5,299 files
    that did not match, the queue asked WITHOUT it and found nothing to do, and
    both were faithfully reporting the answer to the question they asked.

    Cheap by construction - one indexed lookup per job, against a queue that
    spends minutes per file - and failure is the old behaviour, not an
    exception into the planning path.
    """
    try:
        with cursor() as cur:
            r = cur.execute("SELECT library FROM files WHERE id=?",
                            (int(file_id),)).fetchone()
        return (r["library"] or "") if r else ""
    except Exception:                                        # noqa: BLE001
        return ""


def cache_probe(file_id: int, data: dict, changed: bool = True) -> None:
    """Record a probe: useful fields on the row, raw output in a side table.

    The raw JSON used to be a column on `files`. At ~4.6 KB a row it had reached
    70 MB - over half the database - to store something nothing ever reads back;
    the decision logic in rules.decide() and handlers.suggest_kinds() runs off
    the live probe dict, not the stored copy. It is kept, separately, purely so
    a specific file can still be diagnosed after the fact, and it ages out on
    its own retention clock in maintenance.py.
    """
    v = next((s for s in data.get("streams", [])
              if s.get("codec_type") == "video"), {})
    fmt = data.get("format", {})
    now = time.time()
    # SAME LAYOUT, SAME VERDICTS. The invalidations below exist because a
    # REWRITE moves track numbers, and a verdict like "rel 0 is typeset"
    # describes a slot. But this function runs on every probe, and most probes
    # are of unchanged bytes - enqueue() probes before planning, the CLI
    # probes, a requeue probes. Wiping the measurements each time destroyed
    # exactly the evidence the plan was about to use: queueing a burn for a
    # typeset file probed it, the probe erased the typeset verdicts, the
    # planner then found no typeset tracks and concluded there was nothing to
    # do - and twenty-four files were marked done with their verdicts gone,
    # by the very code that meant to fix them.
    #
    # So the layout is compared first: the ordered list of (codec_type,
    # codec_name) per stream. Identical layout means the slots still mean what
    # they meant, and the verdicts stand. Any difference - a track dropped,
    # added, or transcoded - and both sets of verdicts are dropped exactly as
    # before. No old probe stored counts as changed, because there is nothing
    # to compare against and stale verdicts are the worse failure.
    def _layout(d: dict) -> list:
        return [(s.get("codec_type") or "", s.get("codec_name") or "")
                for s in (d.get("streams") or [])]
    layout_changed = True
    with cursor() as cur:
        old_row = cur.execute("SELECT json FROM file_probes WHERE file_id=?",
                              (file_id,)).fetchone()
    if old_row and old_row["json"]:
        try:
            layout_changed = _layout(json.loads(old_row["json"])) != _layout(data)
        except Exception:                                    # noqa: BLE001
            layout_changed = True
    with cursor() as cur:
        cur.execute(
            "UPDATE files SET probed_at=?, video_codec=?, height=?, "
            "duration=?, bitrate=?, audio_codecs=?, audio_langs=?, "
            "sub_langs=? WHERE id=?",
            (now, v.get("codec_name"),
             v.get("height"), float(fmt.get("duration") or 0) or None,
             int(fmt.get("bit_rate") or 0) or None,
             ",".join(sorted({s.get("codec_name", "") for s in data.get("streams", [])
                              if s.get("codec_type") == "audio"})),
             track_langs(data, "audio"), track_langs(data, "subtitle"),
             file_id))
        cur.execute(
            "INSERT INTO file_probes(file_id, json, at) VALUES(?,?,?) "
            "ON CONFLICT(file_id) DO UPDATE SET json=excluded.json, at=excluded.at",
            (file_id, json.dumps(data, separators=(",", ":")), now))
    # A NEW PROBE IS THE MOMENT THE "OLDER SUBTITLE RULES" LIST CAN CHANGE ITS
    # MIND ABOUT THIS FILE - a job just rewrote it, or a watcher saw it change
    # and the rescan re-read it. Asked here, once, rather than on the page's
    # next five-minute cache miss.
    try:
        if changed:
            from . import subocr as _so
            _so.gap_reconsider(file_id, data)
    except Exception:                                        # noqa: BLE001
        pass
    # AND THE SAME QUESTION FOR THE RULES THAT HAVE A REMEDY. Checked against
    # this probe now and parked; remedy.watch() acts on it inside a minute,
    # rather than whenever the nightly sample happens to pick the file.
    try:
        from . import remedy as _rm
        _rm.reconsider(file_id, data)
    except Exception:                                        # noqa: BLE001
        pass
    # AND WHETHER THE AUDIO IS WHAT IT SAYS IT IS. Parked, not listened to:
    # Whisper is seven seconds a track and store_probe is called from inside
    # the commit path, where seven seconds a file is seven seconds nobody
    # asked for. audiolang's own sweep drains the queue on its own clock; all
    # this does is put a freshly-landed file at the front of it, so a lie
    # arrives with the file rather than whenever a sweep of 39,000 reaches it.
    try:
        from . import audiolang as _alg
        _alg.queue_check(file_id)
    except Exception:                                        # noqa: BLE001
        pass
    # A NEW PROBE MEANS A NEW FILE, AND TRACK NUMBERS MOVE WHEN TRACKS ARE
    # DROPPED. Any language verdict recorded against the old layout now points
    # at a different track, so it is deleted rather than left to rot: seven
    # TaleSpin episodes were reported as mislabelled because a "track 0 is
    # Chinese" result survived a remux that removed sixteen tracks.
    if not layout_changed:
        # THE SAME LAYOUT STILL HAS A NEW FINGERPRINT. Nothing moved, so every
        # verdict still describes the track it names - but a flags-only edit
        # changes size and mtime, and size and mtime are what the freshness
        # test reads. Left alone, the cheapest possible rewrite sent the whole
        # file back to Whisper: #10253 was heard at 03:52, given a 0-second
        # transcode at 07:16, and heard again at 07:17 for the same answer.
        try:
            from . import audiolang as _alr
            _p = ((data.get("format") or {}).get("filename") or "")
            if not _p:
                with cursor() as cur:
                    _r = cur.execute("SELECT path FROM files WHERE id=?",
                                     (file_id,)).fetchone()
                _p = (_r["path"] if _r else "") or ""
            if _p:
                _alr.restamp(file_id, _p)
        except Exception:                                # noqa: BLE001
            pass
        return
    # THE ONES THAT PREDATE THIS FILE, not the ones written for it. A commit
    # carries its verdicts onto the rewritten file and stamps them with its
    # size and mtime (audiolang.carry); this probe arrives seconds later and
    # used to delete them anyway, so the listener heard the whole file again
    # for the answer already in the table. The fingerprint decides.
    try:
        from . import audiolang
        _ip = ((data.get("format") or {}).get("filename") or "")
        if not _ip:
            with cursor() as cur:
                _r = cur.execute("SELECT path FROM files WHERE id=?",
                                 (file_id,)).fetchone()
            _ip = (_r["path"] if _r else "") or ""
        if changed:
            # A SUBTITLE REWRITE'S OWN PROBE (2026-11-20 audit). A subs /
            # sub_ocr / submake job swaps the file in, and _finish restamps
            # the listen verdicts a few seconds later - but this probe lands
            # in between, saw verdicts stamped for the old bytes and deleted
            # them; the restamp then had nothing to stamp. Betterman S01E02:
            # swapped 04:24:55, finished 04:24:59, verdict gone - listened to
            # 3 times and then held as a loop, 13 files stuck in the queue.
            # Only subtitle tracks changed, so the verdicts are restamped here.
            with cursor() as cur:
                _subrw = cur.execute(
                    "SELECT 1 FROM jobs WHERE file_id=? AND kind IN ('subs','sub_ocr','submake') "
                    "   AND (state='running' OR (state='done' AND finished_at > ?)) LIMIT 1",
                    (file_id, time.time() - 120)).fetchone()
            if _subrw and _ip:
                audiolang.restamp(file_id, _ip)
            else:
                audiolang.invalidate(file_id, _ip)
    except Exception:                                    # noqa: BLE001
        pass

    # THE SUBTITLE SHAPE VERDICTS GO STALE FOR EXACTLY THE SAME REASON.
    # "rel 0 is typeset" describes a slot, not a track, so a rewrite that drops
    # a track makes it a lie - and a lie in this direction sends a dialogue
    # track to the burner. Dropped here; measured again only if this file is
    # ever picked for OCR.
    #
    # THE MEASURING DELIBERATELY DOES NOT HAPPEN HERE. It needs the track
    # demuxed, which means reading the whole container - ~15s for a 2 GB
    # episode off a cold spindle - and this runs once per file in the scan
    # loop. Paying it inline would put a day of reading on the critical path of
    # a full rescan to answer a question about five thousand files that nothing
    # will ask. subocr.screen_for_typeset() asks it for the handful of files
    # the OCR sweep is actually about to queue.
    #
    # AND ONLY WHEN THE FILE REALLY CHANGED. A probe fetched because the
    # cached one aged out - file_probes expires on its own clock - describes
    # the same file it described before, so nothing derived from it is stale.
    # Invalidating there cost the OCR sweep a full container read (~15s off a
    # cold spindle) to relearn what it already knew: measured, sub_shape fell
    # 195 -> 179 while the subtitle sweep worked through its backlog opening
    # files whose probes had expired.
    try:
        if changed:
            from . import subocr as _so_probe
            _so_probe.forget_shapes(file_id)
    except Exception:                                    # noqa: BLE001
        pass


# ------------------------------------------------------------ dispatch -----
def track_langs(d: dict, kind: str) -> str:
    r"""Language tag per track, IN TRACK ORDER, as one small string.

    Three screens wanted "which languages are in this library" and each
    answered it by SELECTing all 39,563 probe blobs and json.loads()-ing them -
    about 188 MB of JSON parsed per request, three times over. The answer is a
    few dozen bytes per file and only changes when the file is re-probed, so it
    belongs in a column, exactly as `audio_codecs` already is.

    Order is preserved and a blank tag is written as "-" rather than dropped:
    position IS the track number everywhere else in nuarr, and a missing tag is
    the single most important thing this string records.

    MODULE LEVEL, not nested in _store_probe, because three places re-probe a
    file and only one of them was updating the column. A header edit refreshed
    file_probes and left audio_langs saying "-" for a track that now had a
    tag - so the Audio language page kept reporting files it had just fixed as
    untagged. One writer, called from all of them.
    """
    out = []
    for s in d.get("streams", []):
        if s.get("codec_type") != kind:
            continue
        lg = ((s.get("tags") or {}).get("language") or "").strip().lower()[:3]
        out.append(lg if lg and lg not in ("und", "unk", "non") else "-")
    return ",".join(out)


def refresh_track_langs(file_id: int, data: dict) -> None:
    """Re-extract the language columns after a file has been re-probed."""
    try:
        with cursor() as cur:
            cur.execute("UPDATE files SET audio_langs=?, sub_langs=? WHERE id=?",
                        (track_langs(data, "audio"),
                         track_langs(data, "subtitle"), file_id))
    except Exception:                                    # noqa: BLE001
        pass


def _capacity_now(pool: str) -> int:
    """The lane's count as it stands this minute: halved (rounded up) in the
    'half' tier of low priority mode. What the dispatcher fills and what the
    strip shows, so the two agree."""
    c = _capacity(pool)
    try:
        if c > 1 and gate.low_tier() == "half":
            c = (c + 1) // 2
    except Exception:                                            # noqa: BLE001
        pass
    # THE SELF-TUNER'S HEADROOM BOOST (selftune.py): extra slots while the lane
    # is full, work waits and the box has room. Never on a lane set to 0.
    if c > 0:
        try:
            from . import selftune
            c += selftune.boost_for(pool)
        except Exception:                                        # noqa: BLE001
            pass
    return c


def _capacity(pool: str) -> int:
    # THE SWITCH BEATS THE DIAL. A paused pool has no capacity whatever its
    # count says; the count is kept so the switch can be flipped back.
    if pool in workers.paused():
        return 0
    w = workers.get()
    if pool == "encode":
        return w.encode_workers
    if pool == "subocr":
        # ITS OWN POOL, because its two phases pull in opposite directions:
        # OCR is single-threaded CPU with no disk at all, while the mux and
        # commit are pure pool I/O. Sharing the handler's cap meant the
        # CPU-bound half inherited a limit set for the I/O-bound one, and on a
        # 10-core box measured at 3% load that left nine cores idle while one
        # ground through 5,264 files.
        return max(1, getattr(w, "subocr_workers", 4))
    # THE THREE QUEUE-BORN POOLS READ THEIR OWN KNOB. They used to be derived
    # from passthrough_workers with a cap, which was a guess dressed as a rule
    # and could not be changed from the page that shows every other pool. The
    # reasoning behind each default is on the knob itself, in workers.LIMITS.
    if pool == "decode":
        return max(0, int(getattr(w, "decode_workers", 2)))
    if pool == "listen":
        return max(0, int(getattr(w, "listen_workers", 1)))
    if pool == "subread":
        return max(0, int(getattr(w, "subread_workers", 2)))
    if pool == "submake":
        return max(0, int(getattr(w, "submake_workers", 1)))
    if pool == "subtiming":
        return max(0, int(getattr(w, "subtiming_workers", 3)))
    if pool == "verify":
        return max(0, int(getattr(w, "verify_workers", 1)))
    if pool == "qwen":
        return max(0, int(getattr(w, "qwen_workers", 1)))
    if pool == "audio":
        return max(0, int(getattr(w, "audio_workers", 4)))
    if pool == "subs":
        return max(0, int(getattr(w, "subs_workers", 2)))
    if pool == "handler":
        # Repairs are mostly single-threaded CPU/disk work and several of them
        # rewrite files in place, so run them narrowly.
        return max(1, min(2, w.passthrough_workers))
    return w.passthrough_workers


def enqueue_many(rows: list, kind: str, priority: int = 50,
                 source: str = "manual") -> dict:
    r"""Queue many files of one kind in one transaction, off the loop.

    THE FEEDERS USED TO CALL enqueue() ONCE PER FILE. It is an async function
    that does its three queries synchronously - the duplicate check, the title
    lookup, the insert - so a hundred-and-twenty-row top-up was three hundred
    and sixty database calls made ON THE EVENT LOOP, and the diagnostics
    counted 479 of them in a few minutes. Here the duplicate check is one set,
    the titles one query, the inserts one executemany, and the caller runs
    the whole thing on a thread.

    Only for the kinds that need no probe and no plan of their own decided
    here - subs, audio, decode, listen, subread - each row bringing its
    plan_json. A transcode still goes through enqueue(), which probes.
    """
    from . import scanner as _sc
    from .db import display_label
    pool = {"subs": "subs", "audio": "audio", "decode": "decode",
            "listen": "listen", "subread": "subread", "submake": "submake",
            "subtiming": "subtiming", "verify": "verify", "qwen": "qwen"}.get(kind, "handler")
    if kind not in ("transcode", "decode", "listen", "subread", "submake", "subtiming", "verify", "qwen"):
        priority = min(priority, 50)
    want = [r for r in rows if r.get("file_id") and r.get("path")
            and not _sc.is_excluded(r["path"])]
    # THE ORDER THE SYSTEMS TAKE A FILE IN - see precedence.py. A row whose
    # file still has earlier work owed is not queued this pass; it stays
    # wherever its feeder keeps it and is offered again.
    held: dict = {}
    try:
        from . import precedence
        want, held = precedence.filter_rows(want, kind, source)
    except Exception:                                        # noqa: BLE001
        held = {}
    if not want:
        return {"made": 0, "skipped": len(rows), "held": held}
    ids = [int(r["file_id"]) for r in want]
    made = skipped = 0
    with cursor() as cur:
        live: set = set()
        for i in range(0, len(ids), 900):
            chunk = ids[i:i + 900]
            q = ",".join("?" * len(chunk))
            live |= {int(x["file_id"]) for x in cur.execute(
                f"SELECT file_id FROM jobs WHERE state IN ('queued','running') "
                f"  AND file_id IN ({q})", chunk)}
        titles: dict = {}
        states: dict = {}
        seen: dict = {}
        for i in range(0, len(ids), 900):
            chunk = ids[i:i + 900]
            q = ",".join("?" * len(chunk))
            for x in cur.execute(
                    f"SELECT id, title, season, episode, state, path, first_seen FROM files "
                    f" WHERE id IN ({q})", chunk):
                states[int(x["id"])] = x["state"] or ""
                seen[int(x["id"])] = float(x["first_seen"] or 0)
                if x["title"]:
                    titles[int(x["id"])] = display_label(
                        x["title"], x["season"], x["episode"], x["path"])
        now = time.time()
        batch = []
        for r in want:
            fid = int(r["file_id"])
            if fid in live:
                skipped += 1
                continue
            live.add(fid)
            batch.append((uuid.uuid4().hex[:12], fid, kind, "queued",
                          _fresh_priority(states.get(fid, ""), priority, seen.get(fid, 0.0)),
                          pool, r["path"],
                          titles.get(fid)
                          or (r.get("name") if not str(r.get("name") or "").startswith("(untitled)") else "")
                          or os.path.basename(r["path"]),
                          r.get("plan_json") or None, now, source))
        if batch:
            try:
                cur.executemany(
                    "INSERT INTO jobs(job_id,file_id,kind,state,priority,pool,"
                    "path,title,plan_json,created_at,source) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)", batch)
                made = len(batch)
            except sqlite3.IntegrityError:
                # A race with another queuer on one row: fall back to one at
                # a time so the rest still land.
                for b in batch:
                    try:
                        cur.execute(
                            "INSERT INTO jobs(job_id,file_id,kind,state,"
                            "priority,pool,path,title,plan_json,created_at,"
                            "source) VALUES(?,?,?,?,?,?,?,?,?,?,?)", b)
                        made += 1
                    except sqlite3.IntegrityError:
                        skipped += 1
    for b in batch[:made]:
        try:
            joblog.log(f"queued [{kind}]: {b[7]}", "info", b[0])
        except Exception:                                    # noqa: BLE001
            pass
    if held:
        try:
            from . import precedence
            joblog.log(f"[{kind}] {precedence.describe(held)}", "debug")
        except Exception:                                    # noqa: BLE001
            pass
    return {"made": made, "skipped": skipped, "held": held}


def _handlers_pending() -> bool:
    """Any handler work still queued or running?

    Kept because a database from before the handler subsystem was removed can
    still hold queued pool='handler' rows, and an encode must not start on a
    file one of them is about to rewrite. Those rows are retired the moment
    they reach a worker, so this drains to permanently False.
    """
    if any(w.pool == "handler" for w in RUNNING.values()):
        return True
    with cursor() as cur:
        return bool(cur.execute(
            "SELECT 1 FROM jobs WHERE state='queued' AND pool='handler' LIMIT 1"
        ).fetchone())


def _in_pool(pool: str) -> int:
    n = sum(1 for x in RUNNING.values() if x.pool == pool)
    if pool == "subocr":
        # OCR RUNNING INSIDE A TRANSCODE COUNTS AS OCR.
        #
        # The header read "SUBOCR 0/10" while a card below it showed an OCR at
        # 31%, because a side OCR runs on a thread owned by an encode or
        # passthrough worker and never joined the subocr pool. That was not
        # only a lying number: the cap was being exceeded. Four encode plus six
        # passthrough workers can each start one, so up to TEN tesseract
        # processes could run outside a pool whose limit is ten - twenty at
        # once on a box already sitting at 95% CPU. Counting them here makes
        # the display honest AND gives _side_ocr_allowed() something real to
        # check, so the number the user set is the number they get.
        n += sum(1 for x in RUNNING.values() if x.sub_ocr_active)
    return n


def _side_ocr_allowed() -> bool:
    """Is there room in the OCR budget for one more, started inline?

    Checked and acted on without awaiting in between, so two transcodes
    starting in the same tick cannot both see the last slot.
    """
    return _in_pool("subocr") < _capacity("subocr")


# ONE ENTRY FOR THE WHOLE CHECK.
#
# Erik: "everything before rewrite ... should be copied under and merged under
# a Check task for new files to nuarr which should show up in the activity
# panel ... and have detail info behind it showing what it found and what it
# will do according to the current rules".
#
# A file that lands is asked four questions before anything is decided - does
# it decode, what language is each track really, are the tags right, what are
# the subtitles - and each answer arrived in the activity panel as its own
# pill, four of them in a row, with the decision they fed into sitting
# somewhere else again. This is the moment they have all been answered: the
# precedence gate has just let the transcode through, and rules.decide() has
# just turned the four answers into a plan. So it is written down once, here,
# as one row - what was found, and what will be done about it - and the four
# pills fold under it on the panel.
#
# Once per landing. A file the arr replaces lands again and is checked again;
# a requeue after a rules change is not a new check of the file and does not
# write a second row.
_FACT_KINDS = ("decode", "listen", "audio", "subread")
_LANDING_EVENTS = ("imported", "upgraded")


def _note_checked(file_id: int, title: str, plan) -> bool:
    """Write the 'checked' row for this landing, if it has not been written."""
    if not file_id or plan is None:
        return False
    try:
        with cursor() as cur:
            since = cur.execute(
                "SELECT COALESCE(MAX(at), 0) a FROM history "
                " WHERE file_id=? AND event IN (?,?)",
                (file_id,) + _LANDING_EVENTS).fetchone()["a"] or 0.0
            if cur.execute("SELECT 1 FROM history WHERE file_id=? "
                           "  AND event='checked' AND at > ? LIMIT 1",
                           (file_id, since)).fetchone():
                return False
            rows = cur.execute(
                "SELECT event, detail FROM history "
                " WHERE file_id=? AND at > ? AND event IN (?,?,?,?) "
                " ORDER BY at", (file_id, since) + _FACT_KINDS).fetchall()
        found: dict = {}
        for r in rows:                      # the newest word from each system
            raw = (r["detail"] or "").strip()
            if re.match(r"^pass 2\b", raw, re.I):
                continue                    # the after-rewrite check is not intake
            d = re.sub(r"^pass \d\s*\u00b7\s*", "", raw)
            if d:
                found[r["event"]] = d
        bits = [found[k] for k in _FACT_KINDS if k in found]
        will = plan.summary() if plan is not None else ""
        detail = (" \u00b7 ".join(bits) if bits else "nothing on record yet") \
            + (f" \u2192 {will}" if will else "")
        log_event(file_id, "checked", detail[:600], label=title)
        try:
            from . import progress as _pg
            _pg.note(file_id, "plan", detail[:400])
        except Exception:                                    # noqa: BLE001
            pass
        return True
    except Exception:                                        # noqa: BLE001
        return False


async def enqueue(file_id: int, path: str, title: str = "",
                  kind: str = "transcode", priority: int = 100,
                  source: str = "manual", plan_json: str = "") -> Job:
    """Decide the plan now, then persist the job.

    THE QUEUE IS THE DATABASE. An earlier version kept it in a Python list,
    which meant a CLI enqueue built a queue inside a short-lived process and
    lost it on exit while the server's list stayed empty - six jobs queued and
    none ever ran. Persisting also means a restart resumes the queue.

    Planning at enqueue time (rather than at dispatch) has two payoffs: the pool
    is known up front so NVENC work is routed correctly instead of everything
    falling into passthrough, and the UI can show you what WILL happen before
    anything starts.
    """
    # Last line of defence. The scanner already filters exclusions, but a job
    # can also be raised from a webhook, a requeue or the CLI, and none of those
    # go through the scanner.
    from . import scanner as _sc
    if _sc.is_excluded(path):
        raise ValueError(f"path is excluded from nuarr: {path}")

    # THE FACTS BEFORE THE ORDER CHECK, because the order check reads them.
    #
    # The listener's oracle asks "does this file have audio tags nobody has
    # verified" from files.audio_langs - and that column is written by the
    # probe. A row the arr's webhook has just created has no probe yet, so
    # the column is empty, and an empty column reads as "nothing to hear":
    # the check passed, the rewrite was queued, and two lines further down
    # the probe ran and filled the tags in. From that instant the listener
    # was owed on a file whose rewrite was already in the queue.
    #
    # Measured on Cyborg 009 S01E09: imported at +0.0m, rewrite queued at
    # +6.2m with no listen job ever having existed, rewrite done at +34.2m,
    # first listen at +34.6m - promoted to the front by the very order rule
    # that should have held the rewrite, three passes to hear all four
    # windows. Every file in the batch, the same. Erik saw a grey LISTEN
    # beside a running rewrite and asked why; this is why.
    #
    # So for a rewrite the probe is taken first and cached, and the order
    # check runs against a row that knows what its tracks are tagged. Same
    # probe the plan needs anyway, taken a few lines earlier; nothing extra
    # is read.
    data = None
    if kind == "transcode" and file_id:
        data = await probe(path)
        if data:
            # OFF THE LOOP: cache_probe asks remedy and subneed about the file
            # (a 3.2 s event-loop stall measured in the 2026-12-01 audit)
            await asyncio.to_thread(cache_probe, file_id, data)

    # THE ORDER THE SYSTEMS TAKE A FILE IN - see precedence.py. A transcode
    # is not queued while the decode check or the listener still owe this
    # file an answer; subtitle OCR waits for the transcode. A person's own
    # click is never held. The feeder that asked offers the file again on
    # its next pass, so nothing is lost by saying no now.
    if file_id:
        try:
            from . import precedence
            ok, on = precedence.ready(int(file_id), kind, source)
        except Exception:                                    # noqa: BLE001
            ok, on = True, ""
        if not ok:
            raise HeldForOrder(f"not yet - {on} still has work owed on this "
                               f"file, and {kind} comes after it")

    # ONE LIVE JOB PER FILE. A bulk queue overlapping an earlier one, or a
    # webhook arriving while a file is already queued, produced two rows for
    # the same file - and the second could only ever fail, because the first
    # holds the file open. Reuse the existing job instead of stacking another.
    if file_id:
        with cursor() as cur:
            dup = cur.execute(
                "SELECT job_id, state FROM jobs WHERE file_id=? "
                "AND state IN ('queued','running') LIMIT 1", (file_id,)).fetchone()
        if dup:
            raise ValueError(
                f"already {dup['state']} as job {dup['job_id']}: {path}")
        # A FINISHED ENCODE WAITING TO BE SWAPPED IN is the same file's work
        # already done. Not counting it let the auto-queue plan the original
        # again every ten minutes while the swap retried: SHIROHIYO S01E12 was
        # encoded 21 times on 2026-11-01, 22 identical outputs in the cache.
        if kind == "transcode":
            with cursor() as cur:
                held = cur.execute(
                    "SELECT job_id FROM jobs WHERE file_id=? AND kind='transcode' "
                    "AND state='deferred' LIMIT 1", (file_id,)).fetchone()
            if held:
                raise ValueError(f"encode {held['job_id']} is finished and waiting "
                                 f"to be swapped in: {path}")

    job_id = uuid.uuid4().hex[:12]
    # Always derive the display name from the DB so it carries the episode.
    # Callers pass a bare series title, which produced "Naruto Shippuden" with
    # no episode in the finished list - useless when 500 episodes share it.
    if file_id:
        from .db import display_label
        with cursor() as cur:
            row = cur.execute("SELECT title, season, episode, path FROM files WHERE id=?",
                              (file_id,)).fetchone()
        if row and row["title"]:
            title = display_label(row["title"], row["season"], row["episode"], row["path"])
    # "(untitled)" IS NOT A TITLE. display_label() writes it for a file whose
    # arr title has not arrived yet, and callers that built a label that way
    # (the auto-queue does) passed it straight through - so a file imported a
    # minute earlier ran its transcode as "(untitled)" while the decode and
    # listen jobs queued beside it fell back to the file name. Same fallback
    # for all of them.
    if not title or title.startswith("(untitled)"):
        title = os.path.basename(path)

    # PRE-FLIGHT BEFORE ANY WORK.
    # We commit by replacing the file in place, so if the existing path is
    # already past the Windows limit the commit can never succeed. Found this
    # the expensive way: a job ran a full remux and only then failed with
    # "target path too long (266 chars)". Checking here turns a wasted encode
    # into an instant, explained skip - which matters because ~2,243 files in
    # Anime Shows are over the limit.
    if fileops.path_too_long(path, SETTINGS.max_path_length) \
            and not SETTINGS.allow_long_paths:
        reason = (f"path is {len(path)} chars, over the {SETTINGS.max_path_length} "
                  f"limit - shorten the naming format in Profilarr first")
        with cursor() as cur:
            cur.execute(
                "INSERT INTO jobs(job_id,file_id,kind,state,priority,pool,path,"
                "title,error,created_at,finished_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, file_id, kind, "blocked", priority, "none", path, title,
                 reason, time.time(), time.time()))
            cur.execute("UPDATE files SET state='blocked', state_reason=? WHERE id=?",
                        (reason, file_id))
        joblog.log(f"BLOCKED: {title} - {reason}", "warn", job_id)
        return Job(id=job_id, file_id=file_id, path=path, title=title, kind=kind)

    plan = None
    # Non-transcode work gets its own pool so it can be drained BEFORE any
    # encode starts, and a lower priority number so it sorts first.
    pool = ("passthrough" if kind == "transcode"
            else "subocr" if kind == "sub_ocr"
            else "subs" if kind == "subs"
            else "audio" if kind == "audio"
            else "decode" if kind == "decode"
            else "listen" if kind == "listen"
            else "subread" if kind == "subread"
            else "submake" if kind == "submake"
            else "subtiming" if kind == "subtiming"
            else "verify" if kind == "verify"
            else "qwen" if kind == "qwen" else "handler")
    if kind not in ("transcode", "decode", "listen", "subread", "submake", "subtiming", "verify", "qwen"):
        priority = min(priority, 50)
    # ...EXCEPT subtitle OCR, which is explicitly background work. The clamp
    # above exists because repairs and pool maps are quick and want to jump the
    # queue; sub_ocr is 5,264 files and ~10 TB of remuxing and must never
    # elbow a transcode aside. It keeps whatever (high) priority it was given
    # so it sorts LAST within the handler pool.
    if kind == "sub_ocr":
        priority = max(priority, 90)
    if kind == "transcode":
        if data is None:                  # no file_id above: probe here
            data = await probe(path)
            if data:
                await asyncio.to_thread(cache_probe, file_id, data)
        if data:
            anime = rules.is_anime(path)
            try:
                plan = rules.decide(data, anime=anime,
                                    filename=os.path.basename(path),
                                    size_bytes=os.path.getsize(path),
                                    orig_lang=await _orig_lang(file_id),
                                    library=_library_of(file_id),
                                    file_id=file_id)
                pool = "encode" if plan.encode else "passthrough"
            except Exception as e:
                joblog.log(f"planning failed: {e}", "error", job_id)

            # NOTHING TO DO? THEN DO NOT QUEUE IT.
            #
            # The probe has just answered the only question a job for this file
            # would ask. Queueing it anyway meant the worker claimed it, ran
            # ffprobe a SECOND time, re-planned, reached the same conclusion and
            # finished as 'skipped'.
            #
            # Measured on this library: 19,258 of 21,517 completed jobs -
            # 89.5% - were exactly that. Each cost a probe here plus ~1.6 s of
            # dispatch and a second probe there, and left a job row behind. Of
            # the 707 queued at the time, 515 (72.8%) were no-ops waiting to
            # discover they had no work.
            #
            # Marking the file done here is the same thing _finish() does for a
            # skipped job, so the file leaves the eligible pool exactly as
            # before - which also stops auto-queue from re-probing it forever
            # on every pass.
            if plan is not None and (plan.skip_reason or not plan.needed):
                why = plan.skip_reason or "no work needed"
                with cursor() as cur:
                    cur.execute("UPDATE files SET state='done', "
                                "state_reason=?, processed_at=? WHERE id=?",
                                (why, time.time(), file_id))
                # THE CHECK'S OWN ROW SAYS THIS, when it is the check that
                # found it. A requeue that finds the same answer again is a
                # skip, as before.
                if not _note_checked(file_id, title, plan):
                    log_event(file_id, "skipped", plan.summary(), label=title)
                SKIPPED_EARLY["n"] = SKIPPED_EARLY.get("n", 0) + 1
                SKIPPED_EARLY["last"] = title or os.path.basename(path)
                joblog.log(f"no work needed, not queued: {title} - "
                           f"{plan.summary()}", "debug")
                # the file is as it will stay: the subtitle question now
                try:
                    from . import subneed as _sn
                    asyncio.get_running_loop().create_task(_sn.fresh_followup(int(file_id)))
                except Exception:                                # noqa: BLE001
                    pass
                raise NothingToDo(f"{why}: {path}")

    try:
        with cursor() as cur:
            # See FRESH_PRIORITY: a file waiting to be processed goes ahead of
            # the backlog of files that already have been.
            try:
                _st = cur.execute("SELECT state, first_seen FROM files WHERE id=?",
                                  (file_id,)).fetchone()
                priority = _fresh_priority(_st["state"] if _st else "",
                                           priority, _st["first_seen"] if _st else 0.0)
            except Exception:                                # noqa: BLE001
                pass
            cur.execute(
                "INSERT INTO jobs(job_id,file_id,kind,state,priority,pool,path,"
                "title,plan_json,created_at,source) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, file_id, kind, "queued", priority, pool, path, title,
                 # A CALLER THAT ALREADY KNOWS WHAT WILL HAPPEN MAY SAY SO.
                 # Only the transcode path plans inside this function, so
                 # every other kind arrived with an empty Planned work column -
                 # a queue that lists work without saying what the work is.
                 # The subtitle system decides its instruction long before the
                 # job exists, and this is where it puts it.
                 (json.dumps(plan.to_dict()) if plan
                  else (plan_json or None)), time.time(),
                 source))
    except sqlite3.IntegrityError as e:
        # ux_jobs_live_file. Another caller queued this same file during the
        # seconds we spent probing and planning it - the check above passed and
        # was then overtaken. Report it exactly like the early duplicate check
        # so every caller keeps treating it as "already queued", not a failure.
        if "ux_jobs_live_file" in str(e) or "jobs.file_id" in str(e):
            raise ValueError(f"already queued by another pass: {path}") from None
        raise

    job = Job(id=job_id, file_id=file_id, path=path, title=title, kind=kind,
              priority=priority, plan=plan)
    joblog.log(f"queued [{pool}]: {title}"
               + (f" - {plan.summary()}" if plan else ""), "info", job_id)
    # The four facts are in and the decision is made: one row for the check.
    if kind == "transcode" and plan is not None:
        _note_checked(file_id, title, plan)
    # THE ONE DOOR EVERY REQUEUE COMES THROUGH.
    #
    # The shared hourly budget can only be honest if it sees every requeue, and
    # the alternative to noting it here was noting it at eight call sites -
    # which is the same thing until somebody adds a ninth. A check written next
    # year is counted because it enqueues, not because anybody remembered.
    # remedy skips the sources that already wrote their own, richer row.
    try:
        from . import remedy as _rm
        _rm.note_enqueue(file_id, source, path)
    except Exception:                                        # noqa: BLE001
        pass
    return job


# Why a worker slot is sitting idle, so "3/4 running" is explainable rather
# than looking like the dispatcher is stuck.
#
# WHAT IS STORED HERE IS THE *REASON*, NOT THE PROGRESS.
#
# `at` used to be a snapshot of the blocking job's percentage, taken at the
# instant a claim was refused and then never touched again - the entry is only
# rewritten if the dispatcher happens to try that disk once more. Note a wait
# while the job in the way has just started and the panel reads
#
#     WAITING NU-DRIVE-1 behind a job at 0% · starts at 85%
#
# for as long as that job runs, while the card two inches below it plainly
# shows 2.7% and climbing. Observed on NU-DRIVE-1 (said 0%, was 2.7%) and
# NU-DRIVE-0 (said 72%, was 74.8%) in the same frame.
#
# So the percentage is no longer stored. `need` is a threshold and does not
# move; `since` is when the wait began. The blocking job's progress is read
# live from RUNNING at the moment the snapshot is built - see _live_disk_waits.
DISK_WAIT: dict[str, dict] = {}


# WHICH POOLS ACTUALLY CONTEND FOR A SPINDLE.
#
# Module level, not nested inside _claim(). It was defined in there, and
# _live_disk_waits() below - which runs from the API snapshot, a completely
# different call path - referenced it and would have raised NameError the
# moment a wait existed, taking /api/jobs down with it. It read as working
# only because an empty DISK_WAIT never reaches the line.
#
# An encode is GPU-bound and barely touches the disk; a stream copy reads and
# writes the whole file at whatever the spindle allows. Only the second one
# makes a second job on the same disk crawl.
def _heavy(pool_name: str, plan_obj=None) -> bool:
    """Does this pool's work hammer a pool spindle?

    subocr belongs here as much as passthrough does. It reads the whole file
    to extract the subtitle, writes a full mkvmerge remux, and then commits it
    back - the same disk profile as a stream copy. Leaving it out meant the
    "one heavy job per spindle" rule did not apply to it, so several parallel
    OCR jobs could all land on the same disk and thrash it.
    """
    # subs is here too, and unconditionally.
    #
    # It is tempting to say a subtitle job is only heavy when it rewrites the
    # container - recycling a loose copy is a file move, correcting a title is
    # mkvpropedit writing a header, and neither reads the video. That was the
    # first version and it was wrong in practice for a dull reason: every
    # caller of this function passes a POOL NAME and nothing else, so the plan
    # it would have to consult is not in scope at any of them. A rule that
    # cannot see what it needs answers "not heavy" for everything, which is
    # the worst of the two mistakes - two full container copies landing on one
    # spindle. The other mistake costs a spindle a fifth of a second, because
    # that is how long a recycle takes before it releases it.
    # AUDIO IS NOT HERE, AND UNLIKE subs THAT IS A DECISION THIS FUNCTION CAN
    # ACTUALLY MAKE. The note above says subs has to be called heavy because a
    # pool name alone cannot tell a container copy from a title edit. For audio
    # the pool name IS enough: every step audplan can produce is mkvpropedit
    # editing a header in place, so there is no plan to consult and no case
    # where one of these reads a video stream. Calling it heavy would reserve a
    # whole spindle for a fifth of a second of work and keep a transcode off it
    # the entire time.
    # decode IS heavy, and knowably so: every decode job reads 45 seconds of
    # video sequentially off one pool disk, which is the spindle profile the
    # rule exists for, and the reason Erik wanted these "on non busy disks".
    # subread is heavy too: the picture sampler decodes frames from across the
    # whole file and the track reader pulls a track out of the whole container.
    # listen is NOT: five 30-second windows is a few hundred megabytes of
    # audio, and the cost is on the GPU rather than the spindle.
    return SPINDLE_WEIGHT.get(pool_name, 0) >= OCCUPIES_AT


# HOW MUCH OF A SPINDLE EACH POOL ACTUALLY TAKES.
#
# _heavy() was a yes or a no, and a spindle is not a yes or a no. The rule it
# drove - one heavy job per disk, everything else waits for it to reach 85% -
# is right for two full-container rewrites and wrong for two decode checks:
# a rewrite reads and writes the whole file and a decode check reads forty-five
# seconds of it, and calling both "heavy" made the cheap one wait behind
# nothing. Erik: "queue both non busy disks and workers that can work ok
# together if on the same disk".
#
# So each pool has a weight and a spindle has a budget. The weights are the
# measured shape of the work (see workers.COST, which rates the same jobs for
# the whole box):
#
#   3  reads a whole file AND writes a whole one - passthrough, subocr, subs
#   2  reads a whole file, or reads across it - subread, decode
#   1  reads at its own pace and mostly is not on the disk at all - encode,
#      listen
#   0  a header write or a stat - audio, probe, handlers
#
# BUDGET 4, so the twos may double up and a three may not share with anything
# that counts. And an incumbent only OCCUPIES the spindle from weight 2: an
# encode already on a disk never kept a copy off it, and making it do so now
# would be a tightening nobody asked for.
SPINDLE_WEIGHT = {"passthrough": 3, "subocr": 3, "subs": 3,
                  "subread": 2, "decode": 2, "submake": 2, "subtiming": 2, "verify": 1, "qwen": 0,
                  "encode": 1, "listen": 1,
                  "audio": 0, "probe": 0, "handler": 0}
SPINDLE_BUDGET = 4
OCCUPIES_AT = 2                    # below this, a job is not in anyone's way


def spindle_weight(pool_name: str) -> int:
    return SPINDLE_WEIGHT.get(pool_name or "", 1)


def _spindle_used(disk: str, running=None) -> int:
    """What is already on this spindle, counting only jobs heavy enough to be
    in the way - and not counting a subtitle OCR that has stopped reading."""
    total = 0
    for w in (RUNNING.values() if running is None else running):
        src = getattr(w, "disk", "")
        # A JOB IN THE OCR PHASE IS NOT ON THE DISK - the same test disk_load()
        # uses, for the same reason: ffmpeg has exited and what is left is
        # pictures being read into text at 1% of a spindle.
        ocr_idle = (getattr(w, "sub_ocr_active", False)
                    and getattr(w, "stage", "") != "committing"
                    and (getattr(w, "read_bps", 0) or 0)
                        + (getattr(w, "write_bps", 0) or 0) < 5_000_000)
        if src == disk and not ocr_idle:
            wt = spindle_weight(getattr(w, "pool", ""))
            if wt >= OCCUPIES_AT:
                total += wt
        # THE COMMIT IS A WHOLE FILE GOING BACK INTO THE POOL, and it lands on
        # the DESTINATION disk, which is very often not the one the job read
        # from - more so now that nuarr picks that disk itself. Counted
        # outside the source test, because a job reading D1 and committing to
        # D0 occupies D0 and the first version skipped it for not being a D0
        # job at all.
        if getattr(w, "stage", "") == "committing" \
                and (getattr(w, "dest_disk", "") or src) == disk:
            total += 3
    return total


# ------------------------------------------------- THE PROCESSOR BUDGET ---
#
# The spindle budget below stopped two whole-file rewrites from crawling over
# one disk. Nothing did the same for the processor, and the measurements that
# went with this comment say why it was needed: a picture read is nine cores
# while it runs, a decode check three, and the counts that were allowed at
# once added up to forty-five cores on a box with twenty threads. Nothing
# crashed - Windows time-slices it - but everything took longer than it should
# have, the encoder's feeder included, and a viewer felt it.
#
# So: one budget for the whole box (boxspec.budget - 80% of the threads,
# leaving Plex its fifth), each pool priced by what it was MEASURED to cost
# (boxspec.COST_CORES), and a job starts only if what is already running plus
# its own price fits. The same table sizes the recommendations on the
# Concurrency page, so the number you are shown and the number the pump
# enforces can never drift apart.
#
# THE CHEAP WORK IS NEVER HELD. A header write, an ffprobe, a listen - priced
# under half a core - is let through whatever the budget says, because making
# a language tag wait behind a subtitle read is all cost and no saving.
CPU_FREE_UNDER = 0.5

# ONE HEAVY START AT A TIME. After a restart, or when a batch lands, the pump
# claimed everything it could in one tick - 4 encodes, 6 remuxes, 6 OCRs -
# and every one of them opened its file, probed it and spun its disk up in
# the same second, which is the stall a viewer notices. A heavy job now
# starts no sooner than START_GAP_S after the last heavy start, so the box
# ramps instead of lurching; the cheap pools (a header edit, a title fix)
# are not held back by it.
START_GAP_S = 6.0
HEAVY_POOLS = frozenset({"encode", "passthrough", "subocr", "decode", "subread", "listen", "submake",
                         "subtiming", "verify", "qwen"})
_LAST_START = {"heavy": 0.0}
# AND THE WORK YOU CAN SEE KEEPS A CORNER OF THE BUDGET. The measurements
# that prompted this are all background work - checking files decode, reading
# subtitles, listening for a language - and background work is both the
# hungriest and the most patient. Without a reserve the first three decode
# checks would take nine of sixteen cores and the repack behind them would
# wait on a queue that never empties, because there is always another file to
# check. Two cores held back is one repack's audio conversion plus the
# encoder's feeder: enough that the visible half of nuarr never queues behind
# the invisible half.
BACKGROUND_POOLS = frozenset({"decode", "subread", "probe", "listen", "submake", "subtiming", "verify", "qwen"})
VIDEO_RESERVE = 2.0


def cpu_cost(pool_name: str, plan_json: str = "") -> float:
    """What one job of this pool is about to cost the processor, in cores."""
    try:
        from . import boxspec
    except Exception:                                        # noqa: BLE001
        return 0.0
    if pool_name == "subread":
        # TWO JOBS WEARING ONE NAME: sampling 24 frames through several
        # ffmpeg processes, or pulling one subtitle track out of a container.
        # Sixteen times the difference in price, so it is worth the parse.
        picture = True
        if plan_json:
            try:
                picture = (str(json.loads(plan_json).get("subread")
                               or "picture") == "picture")
            except Exception:                                # noqa: BLE001
                picture = True
        return boxspec.subread_cores(picture)
    return float(boxspec.COST_CORES.get(pool_name, 0.5))


def _outside_cores() -> float:
    """Cores the work OUTSIDE the queue is using right now. The VMAF search
    alone runs 6 threads per search inside an encode priced at half a core;
    with two searches that is 12 cores the budget never saw."""
    total = 0.0
    try:
        from . import vmaftarget as _vt
        n = int(_vt.active() or 0)
        if n:
            total += n * max(2, (os.cpu_count() or 8) // (_vt.searches() + 1))
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from . import subtiming as _st
        if _st.STATE.get("running"):
            total += 2.0                      # the voice detector + ffmpeg
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from . import groupscore as _gs
        if _gs.STATE.get("running"):
            total += 3.0                      # ffmpeg + libvmaf, 3 threads
    except Exception:                                            # noqa: BLE001
        pass
    return total


def cpu_used(running=None) -> float:
    """Cores nuarr already has in flight, by the same prices."""
    total = _outside_cores()
    for w in (RUNNING.values() if running is None else running):
        pool = getattr(w, "pool", "") or ""
        if pool == "subread":
            total += _subread_cores_of(w)
        else:
            try:
                from . import boxspec
                total += float(boxspec.COST_CORES.get(pool, 0.5))
            except Exception:                                # noqa: BLE001
                pass
    return round(total, 2)


def _subread_cores_of(w) -> float:
    """A running subtitle read costs what its CURRENT half costs."""
    try:
        from . import boxspec
        return (boxspec.subread_cores(True)
                if boxspec._sampling(getattr(w, "stage", ""))
                else boxspec.COST_CORES_SUBREAD_TRACK)
    except Exception:                                        # noqa: BLE001
        return 1.0


def cpu_has_room(pool_name: str, plan_json: str = "", running=None) -> bool:
    """May this pool start without the box being asked for more than it has?"""
    try:
        from . import boxspec
        need = cpu_cost(pool_name, plan_json)
        if need <= CPU_FREE_UNDER:
            return True
        used = cpu_used(running)
        budget = boxspec.budget()
        if pool_name in BACKGROUND_POOLS:
            budget = max(need, budget - VIDEO_RESERVE)
        if used + need <= budget:
            _clear_cpu_wait(pool_name)
            return True
        _note_cpu_wait(pool_name, need, used, budget)
        return False
    except Exception:                                        # noqa: BLE001
        return True                        # never let the budget stop work


def _cpu_budget() -> float:
    try:
        from . import boxspec
        return boxspec.budget()
    except Exception:                                        # noqa: BLE001
        return 0.0


CPU_WAIT: dict[str, dict] = {}


def _note_cpu_wait(pool: str, need: float, used: float, budget: float) -> None:
    prev = CPU_WAIT.get(pool, {})
    CPU_WAIT[pool] = {"pool": pool, "need": round(need, 1),
                      "used": round(used, 1), "budget": round(budget, 1),
                      "since": prev.get("since") or time.time()}


def _clear_cpu_wait(pool: str) -> None:
    CPU_WAIT.pop(pool, None)


def cpu_waits() -> list[dict]:
    """Pools held by the processor budget right now, freshest figures."""
    out = []
    for pool, d in list(CPU_WAIT.items()):
        out.append({**d, "used": cpu_used(), "for_s": round(
            time.time() - (d.get("since") or time.time()), 1)})
    return out


def disk_has_room(disk: str, pool_name: str, running=None) -> bool:
    """May this pool start on this spindle without the two of them crawling?"""
    wt = spindle_weight(pool_name)
    if wt < OCCUPIES_AT:
        return True                    # never in the way, never held back
    return _spindle_used(disk, running) + wt <= SPINDLE_BUDGET


def _note_disk_wait(disk: str, need_pct: float, why: str = "progress") -> None:
    """Record WHY this spindle is held, not how far along the job on it is.

    `why` separates the two very different holds that both landed here:
      progress - another heavy job is on this disk and has not reached the
                 threshold yet. A percentage is the right thing to show.
      viewer   - Plex is streaming from this disk. There is no threshold; it
                 clears when the viewer stops, and rendering that as
                 "starts at 100%" invited the reader to wait for a number that
                 was never going to arrive.
    """
    prev = DISK_WAIT.get(disk, {})
    DISK_WAIT[disk] = {"disk": disk, "need": round(need_pct, 1), "why": why,
                       "since": prev.get("since") or time.time()}


def _clear_disk_wait(disk: str) -> None:
    DISK_WAIT.pop(disk, None)


def _live_disk_waits(workers) -> list[dict]:
    """Waits, with the blocking job's progress read at snapshot time.

    Also self-correcting: a recorded wait is only reported if there is STILL a
    heavy job on that spindle short of the threshold. Previously an entry could
    outlive the condition - the dispatcher clears it on a successful claim, but
    nothing cleared it when the queue simply stopped offering that disk - and
    the panel kept advertising a wait that was over.
    """
    disks = {w.disk for w in workers}
    out = []
    for d in DISK_WAIT.values():
        disk = d["disk"]
        if disk not in disks:
            continue
        why = d.get("why") or "progress"
        if why == "viewer":
            # No job has to finish for this to clear - the viewer does. Report
            # it without a percentage rather than inventing one.
            if disk not in _plex_disks_safe():
                continue                  # viewer moved on; the hold is over
            out.append({"disk": disk, "why": why, "at": None,
                        "need": None, "since": d.get("since")})
            continue
        on = [w for w in RUNNING.values()
              if w.disk == disk and _heavy(w.pool)]
        if not on:
            continue                      # nothing is in the way any more
        at = min((w.progress or 0.0) for w in on) * 100.0
        need = d.get("need") or 0.0
        if need and at >= need:
            continue                      # threshold reached; the wait is over
        out.append({"disk": disk, "why": why, "at": round(at, 1), "need": need,
                    "since": d.get("since")})
    return out


# What a job costs the spindle it is on. A stream copy reads and writes a whole
# file at whatever the disk allows; an encode is GPU-bound - measured at ~4 MB/s
# aggregate against ~47 MB/s for passthrough - but still reads its source.
COPY_WEIGHT = 3
ENCODE_WEIGHT = 1


# ffmpeg's negative AVERROR codes, arriving as unsigned exit statuses.
#
# A failure read "ffmpeg exited 3199971767", which is a real answer rendered
# unusable. It is -1094995529 as a signed 32-bit int, and FFmpeg builds its
# error constants as FFERRTAG(a,b,c,d) = -MKTAG(...) - so that value spells
# 'INDA', AVERROR_INVALIDDATA. The number was carrying the reason the whole
# time; nobody could read it.
_AVERROR = {
    -1094995529: ("invalid data found while reading the source",
                  "the file is damaged, or has a stream ffmpeg cannot parse"),
    -1414092869: ("end of file reached unexpectedly",
                  "the source is truncated - the download or copy is incomplete"),
    -541478725:  ("end of file", "nothing left to read from the source"),
    -1163346256: ("stream not found", "the input has no stream matching the map"),
    -1179861752: ("decoder not found", "no decoder for a stream in this file"),
    -1128613112: ("encoder not found", "the requested encoder is unavailable"),
    -12:         ("out of memory", "the encode could not allocate memory"),
    -2:          ("no such file or directory", "the source moved or was deleted"),
    -13:         ("permission denied", "the file is locked or not readable"),
    -22:         ("invalid argument", "ffmpeg rejected the command nuarr built"),
    # AVERROR(ENOSYS). Almost always the muxer refusing a stream it has no
    # codec for - "Subtitle codec 0 is not supported" - which is a track
    # ffmpeg could not read on the way in, not anything wrong with the audio
    # the error appears to come from.
    -40:         ("a stream the output format cannot hold",
                  "usually a subtitle track ffmpeg could not read from the "
                  "source container"),
}


def _ffmpeg_exit(rc: int) -> str:
    """Turn an ffmpeg exit status into something a human can act on."""
    signed = rc - (1 << 32) if rc >= (1 << 31) else rc
    hit = _AVERROR.get(signed)
    if hit:
        return f"ffmpeg failed - {hit[0]} ({hit[1]}) [code {signed}]"
    # Unknown, but the FFERRTAG shape is still worth surfacing: four printable
    # characters means it IS an AVERROR, just not one listed above.
    tag = (-signed) & 0xFFFFFFFF
    chars = "".join(chr((tag >> (8 * i)) & 0xFF) for i in range(4))
    if signed < 0 and all(32 <= ord(c) < 127 for c in chars):
        return f"ffmpeg failed - AVERROR '{chars}' [code {signed}]"
    return f"ffmpeg exited {rc}"


def disk_load(running=None) -> dict[str, int]:
    """How contended each pool disk is right now, as a score per disk.

    Replaces a set of "busy" disks that counted passthrough jobs only. Two
    things were invisible to that:

      * an encode scored NOTHING, so a stream copy would start on the exact
        spindle an encode was already reading from - encode and passthrough
        both on NU-DRIVE-7 - and neither pool ever stepped around the other;
      * only the SOURCE disk counted, while the COMMIT writes a whole file back
        into the pool. That is the heaviest thing a job does and the scheduler
        could not see the disk it was landing on.

    A score rather than a flag because the right answer is an ordering, not a
    veto: an empty disk beats one carrying an encode, which beats one carrying
    a copy. Taken as a parameter so it can be tested without a live RUNNING.
    """
    running = RUNNING.values() if running is None else running
    load: dict[str, int] = {}

    def add(disk: str, n: int) -> None:
        if disk:
            load[disk] = load.get(disk, 0) + n

    for w in running:
        # By _heavy(), not by name. This said == "passthrough", so a subocr
        # job scored ENCODE_WEIGHT=1 - under the busy threshold of 3 - and its
        # spindle never counted as busy. Result, observed: two subocr jobs
        # grinding the same NU-DRIVE-11 while eleven disks sat idle. Not a
        # claim race - registration was already synchronous - the guard just
        # could not see the first job. _heavy() is the single definition of
        # "hammers its spindle" and already includes subocr.
        # A JOB IN THE OCR PHASE IS NOT ON THE DISK.
        #
        # _heavy() answers "does this POOL hammer a spindle", which is the
        # right question at claim time and the wrong one for a job already
        # running: an inline subtitle OCR has finished its copy, ffmpeg has
        # exited, and what is left is pure single-threaded CPU reading pictures
        # into text - measured at 1% busy on the spindle it was still scoring
        # as fully occupied. Holding a disk closed for the several minutes that
        # takes idles it for nothing.
        #
        # Detected from the MEASURED RATES, not from the stage string and not
        # from the process handle. Stages are free text and several of them
        # mean this; and w.proc is not None during the OCR either - it holds
        # the OCR's own process. What is unambiguous is that the job has
        # stopped moving bytes, which is the thing being decided about.
        # Reliable only because sample_io() now lets the rates fall; while
        # write_bps was frozen at its last ffmpeg value this test would have
        # been permanently false.
        ocr_only = (getattr(w, "sub_ocr_active", False)
                    and getattr(w, "stage", "") != "committing"
                    and (getattr(w, "read_bps", 0) or 0)
                        + (getattr(w, "write_bps", 0) or 0) < 5_000_000)
        # THE SAME WEIGHTS THE CLAIM GATE USES, so "which disk is quietest"
        # and "may I start here" cannot disagree - they did when this was a
        # binary heavy/not-heavy and the gate was about to become a budget.
        add(getattr(w, "disk", ""),
            0 if ocr_only else max(ENCODE_WEIGHT,
                                   spindle_weight(getattr(w, "pool", ""))))
        # The commit is a full-file copy INTO the pool, whatever the pool was.
        if getattr(w, "stage", "") == "committing":
            add(getattr(w, "dest_disk", "") or getattr(w, "disk", ""),
                COPY_WEIGHT)
    return load


_PLACEMENT_AT: dict[str, float] = {}


def _refresh_placement(cur, pool: str, hot: set, limit: int = 30) -> int:
    """Re-resolve the disk of queued files the table puts on a hot spindle.

    Returns how many turned out to have moved. The table is corrected so
    the panel and the next claim agree, and the move is logged once.
    """
    now = time.time()
    if now - _PLACEMENT_AT.get(pool, 0.0) < 60:
        return 0
    _PLACEMENT_AT[pool] = now
    try:
        from . import scanner
        qs = ",".join("?" * len(hot))
        rows = cur.execute(
            f"SELECT f.id, f.path, f.pool_disk FROM jobs j JOIN files f ON f.id=j.file_id "
            f" WHERE j.state='queued' AND j.pool=? AND f.pool_disk IN ({qs}) "
            f" ORDER BY j.priority DESC, j.id LIMIT ?",
            (pool, *sorted(hot), limit)).fetchall()
        moved = 0
        where: dict[str, int] = {}
        for r in rows:
            real = scanner.disk_of(r["path"])
            if real and real != r["pool_disk"]:
                cur.execute("UPDATE files SET pool_disk=? WHERE id=?", (real, r["id"]))
                moved += 1
                where[real] = where.get(real, 0) + 1
        if moved:
            joblog.log(f"{moved} queued file(s) have moved off "
                       f"{', '.join(sorted(hot))} since the last scan - "
                       f"following them to {', '.join(f'{d} ({n})' for d, n in sorted(where.items()))}",
                       "info")
        return moved
    except Exception:                                    # noqa: BLE001
        return 0


DRIVEPOOL_WAIT_MAX_S = 3 * 3600


PLEX_WAIT_MAX_S = 10 * 60


async def _wait_for_plex(w, job) -> None:
    """Hold a commit while Plex is analysing this very file (or its season).

    Plex cannot be asked to wait, so the commit does. An intro detection
    reads every episode of a season - a minute on average - and a file
    replaced under it fails the analysis with thousands of decode errors.
    Ten minutes at most, then the commit goes ahead: a long detection must
    not hold a finished encode in the cache."""
    try:
        from . import plexnotify
        with cursor() as cur:
            cur.execute("SELECT title, season, episode FROM files WHERE id = ?", (job.file_id,))
            r = cur.fetchone()
        if not r or not r["title"]:
            return
        title, season, episode = r["title"], r["season"], r["episode"]
    except Exception:                                    # noqa: BLE001
        return
    t0, said = time.time(), False
    while True:
        try:
            what = await asyncio.to_thread(plexnotify.busy_on, title, season, episode)
        except Exception:                                # noqa: BLE001
            return
        if not what:
            if said:
                w.stage_note = ""
                joblog.log(f"committing now - Plex has finished with it (waited {int(time.time() - t0)}s)",
                           "info", job.id)
            return
        if time.time() - t0 >= PLEX_WAIT_MAX_S:
            joblog.log(f"waited {PLEX_WAIT_MAX_S // 60} min for Plex ({what}) - committing anyway", "warn", job.id)
            w.stage_note = ""
            return
        if not said:
            said = True
            w.set_stage("waiting for Plex")
            joblog.log(f"holding the commit - Plex is reading this file: {what}", "info", job.id)
        # on the card's step line: what Plex is doing, and how long it may take
        left = max(0, int(PLEX_WAIT_MAX_S - (time.time() - t0)))
        w.stage_note = f"{what} - commits when Plex is done, or in {left // 60}m {left % 60:02d}s at the latest"
        await asyncio.sleep(5)


async def _wait_for_drivepool(w, job) -> None:
    """Hold a commit while DrivePool is moving data, if that hold is on -
    and then while Plex is analysing the file itself (_wait_for_plex)."""
    await _wait_for_drivepool_only(w, job)
    await _wait_for_plex(w, job)


async def _wait_for_drivepool_only(w, job) -> None:
    """Hold a commit while DrivePool is moving data, if that hold is on."""
    try:
        from . import drivepool as _dp
    except Exception:                                    # noqa: BLE001
        return
    t0 = time.time()
    said = False
    while True:
        try:
            held, why = _dp.hold_active("commits")
        except Exception:                                # noqa: BLE001
            return
        if not held:
            if said:
                joblog.log(f"committing now - {why or 'DrivePool finished'} "
                           f"(waited {int(time.time()-t0)}s)", "info", job.id)
            elif why:
                joblog.log(f"DrivePool is moving data but {why.split(' - ', 1)[-1]}",
                           "debug", job.id)
            return
        if time.time() - t0 >= DRIVEPOOL_WAIT_MAX_S:
            joblog.log(f"waited {DRIVEPOOL_WAIT_MAX_S//3600}h for DrivePool "
                       f"and it is still moving - committing anyway", "warn",
                       job.id)
            return
        if not said:
            said = True
            w.set_stage("waiting for DrivePool")
            joblog.log(f"holding the commit - {why}", "info", job.id)
        await asyncio.sleep(10)
    

def _viewer_disk_held(disk: str, share_pct: float, busy_now: dict) -> bool:
    r"""Should a job stay off this viewer's spindle right now?

    NO, if the thinnest viewer there has the full-speed lead banked: that is
    what viewer_pace measures, and it returns 0.0 only when every viewer on
    the disk is either buffered past the line or has the rest of their file.
    A copy started on that basis is then paced per chunk by the same number,
    so a lead that thins after the start slows and pauses the copy rather
    than being ignored.

    OTHERWISE the old head-room test: below viewer_share_pct busy the disk is
    shared and the job's I/O is demoted under the viewer's; above it, held.
    That branch is now only reached for a viewer with no lead measurement, or
    one whose lead is already inside the ramp.
    """
    try:
        if get_toggle_safe("gate.plex_io_throttle") and viewer_pace({disk}) == 0.0 \
                and (gate.viewer_lead(disk) is not None or gate.viewer_done(disk)):
            return False
    except Exception:                                    # noqa: BLE001
        pass
    return share_pct <= 0 or busy_now.get(disk, 100) >= share_pct


def busy_with(file_id: int) -> str:
    """Who in the queue has this file right now - '' when nobody.

    The Subtitle maker asks before it starts: a make takes minutes, an encode
    commits and renames the file under it, and the maker's sidecar lands
    under a name nothing is called any more (Beerus S01E03, 2026-10-25)."""
    try:
        fid = int(file_id)
    except (TypeError, ValueError):
        return ""
    for w in list(RUNNING.values()):
        try:
            if int(w.job.file_id or 0) == fid:
                return f"the {w.job.kind} job {w.job.id}"
        except Exception:                                        # noqa: BLE001
            continue
    return ""


# Checks that only read the file, and are how a question gets asked again.
HELD_OK_KINDS = ("listen", "decode", "verify", "subread")


def held_for_person(file_id: int) -> str:
    """Why nothing should work on this file until a person answers - '' when
    nothing is waiting. See hold.py; the read-only checks (HELD_OK_KINDS)
    still run."""
    try:
        from . import hold
        return hold.why(file_id)
    except Exception:                                            # noqa: BLE001
        return ""


def held_files() -> frozenset:
    try:
        from . import hold
        return hold.files()
    except Exception:                                            # noqa: BLE001
        return frozenset()


def _outside_files() -> set:
    """Files the systems outside the queue are rewriting this moment: the
    Subtitle maker (a sidecar, then an embed) and the timing fixer (mkvmerge
    in place). The queue does not start on one of these any more than on a
    file one of its own workers has."""
    out = set()
    for mod in ("submake", "subtiming"):
        try:
            m = __import__(f"app.{mod}", fromlist=["STATE"])
            st = getattr(m, "STATE", {}) or {}
            if st.get("running") and st.get("file_id"):
                out.add(int(st["file_id"]))
            # the timing fixer runs several files at once
            for s in (getattr(m, "SLOTS", None) or {}).copy().values():
                if s.get("file_id"):
                    out.add(int(s["file_id"]))
        except Exception:                                        # noqa: BLE001
            continue
    return out


def _low_order(pools: tuple) -> tuple:
    """The lanes in the order of their first queued job - the queue as the page lists it."""
    try:
        with cursor() as cur:
            # the queue panel's own order: priority, then FRESH_TIEBREAK
            cur.execute("SELECT j.pool FROM jobs j LEFT JOIN files f ON f.id = j.file_id "
                        "WHERE j.state='queued' AND COALESCE(j.not_before, 0) <= ? "
                        f"ORDER BY j.priority, {FRESH_TIEBREAK} LIMIT 400", (time.time(),))
            seen = []
            for r in cur.fetchall():
                if r[0] in pools and r[0] not in seen:
                    seen.append(r[0])
        return tuple(seen) + tuple(p for p in pools if p not in seen)
    except Exception:                                            # noqa: BLE001
        return pools


def _claim(pool: str) -> Job | None:
    """Atomically take the next queued job for a pool.

    The guarded UPDATE (state must still be 'queued') means two dispatchers can
    never run the same job, even though only the server pumps today.
    """
    # HOW BUSY IS EACH SPINDLE, as a number rather than a yes/no.
    #
    # This used to be a set of "busy" disks built from passthrough jobs only,
    # on the reasoning that an encode is GPU-bound (~4 MB/s measured) while a
    # stream copy is pure I/O (~47 MB/s), so encodes can share a disk happily.
    # Two things were wrong with it in practice:
    #
    #   * an encode counted for NOTHING, so a passthrough would start on the
    #     exact spindle an encode was already reading from - visible as encode
    #     and passthrough both on NU-DRIVE-7 - and neither pool would ever step
    #     around the other;
    #   * only the SOURCE disk counted. During its commit a job writes a whole
    #     file back into the pool, which is the most disk-heavy thing it does,
    #     and that target disk was invisible to the scheduler entirely.
    #
    # A score fixes both without over-constraining. A disk with an encode on it
    # is worse than an empty one but better than a disk with a stream copy, so
    # work spreads out in the right order instead of being either forbidden or
    # ignored.
    load = disk_load()
    # Kept for the wait decision below, which is still about genuine
    # copy-on-copy contention rather than mere occupancy.
    busy = {d for d, n in load.items() if n >= COPY_WEIGHT}

    # _heavy is module level now - see the note beside DISK_WAIT.

    # Disks a Plex viewer is reading from are excluded in the QUERY, not by
    # rejecting the row after it is chosen. The selector only ever fetches one
    # candidate, so a post-hoc rejection would stall the whole pool whenever
    # that single row happened to sit on the viewer's disk, while thousands of
    # queued files on the other eleven disks waited for nothing.
    with cursor() as cur:
        # NEVER claim a second job for a file already being processed.
        # A duplicate row (bulk enqueue overlapping an earlier one) got claimed
        # while its sibling was mid-encode, hit the lock check against its own
        # ffmpeg, deferred, and was re-claimed seconds later - a loop of
        # "deferred - file is in use by FFmpeg (pid N)" that never resolved
        # because the holder was us.
        # A SNAPSHOT, because _claim runs on a thread now and the loop adds
        # and removes workers while it does. list() of a dict's values is one
        # C call under the GIL; a comprehension over the live view is not.
        live_files = {w.job.file_id for w in list(RUNNING.values()) if w.job.file_id}
        live_files |= _outside_files()
        base = ("SELECT j.id,j.job_id,j.file_id,j.kind,j.priority,j.path,"
                "       j.title,j.plan_json, f.pool_disk AS pool_disk "
                "FROM jobs j LEFT JOIN files f ON f.id = j.file_id "
                "WHERE j.state='queued' AND j.pool=? "
                # A deferred job waits out its own not_before - see _defer().
                f"AND COALESCE(j.not_before, 0) <= {float(time.time())!r} ")
        if live_files:
            base += ("AND (j.file_id IS NULL OR j.file_id NOT IN ("
                     + ",".join(str(int(i)) for i in live_files) + ")) ")
        # AND NOT A FILE WAITING ON A PERSON - see held_for_person().
        held = held_files()
        if held:
            base += ("AND (j.file_id IS NULL OR j.kind IN ("
                     + ",".join(f"'{k}'" for k in HELD_OK_KINDS) + ") OR j.file_id NOT IN ("
                     + ",".join(str(int(i)) for i in held) + ")) ")
        # PICK THE LEAST-LOADED SPINDLE, THEN QUEUE ORDER.
        #
        # The old shape was two queries: "anything not on a busy disk" and, if
        # that found nothing, "anything at all". A hard filter followed by a
        # blind fallback - so a disk was either forbidden or invisible, with no
        # way to express "this one is free, that one already has an encode on
        # it, take the free one". With consecutive episodes of a series living
        # in one folder and DrivePool keeping them together, a run of queued
        # files shares a spindle, and the fallback fired constantly.
        #
        # One query instead, ordered by how loaded each candidate's disk
        # already is. It is still only a preference - if everything left is on
        # a loaded disk it takes the best available rather than idling a worker
        # - but now the preference has gradations instead of a cliff.
        #
        # A Plex viewer's disk stays a hard exclusion in the WHERE clause: that
        # is a correctness rule, not a scheduling preference.
        # SPINDLES SOMETHING ELSE IS HAMMERING, treated exactly like a
        # viewer's disk: excluded in the query rather than rejected after the
        # fact. This is the generic replacement for the DrivePool balance
        # hold - and it is strictly better, because a balance (or a backup,
        # or a parity check) that touches four disks now steers work onto the
        # other eight instead of stopping the queue outright.
        #
        # Never exclude EVERYTHING: if every disk is busy the gate has already
        # said so and holds globally, and an empty candidate set here would
        # just idle the workers for no extra benefit.
        # A VIEWER IS NOT AUTOMATICALLY A VETO ANY MORE.
        #
        # Excluding a viewer's spindle outright is right when the disk is the
        # bottleneck and wasteful when it is not - and measured here it usually
        # is not. One direct play pulls about 1.1 MB/s off a disk that does
        # 150+, leaving it at 1% busy while eleven other spindles carry the
        # whole queue. That is not caution, it is a disk sitting idle for no
        # reason.
        #
        # So the test becomes head room rather than presence. Below
        # viewer_share_pct the disk is shared - and anything running there is
        # demoted to Very Low I/O by io_priority_watch within a second, so the
        # viewer's reads overtake nuarr's rather than queueing behind them.
        # Above it, the old veto applies unchanged.
        #
        # Deliberately measured busy% and not the viewer's bitrate: what
        # matters is whether a read has to WAIT, and on a mechanical disk that
        # is a question about seeks and queue depth, not about megabytes.
        try:
            share_pct = float(workers.get().viewer_share_pct)
        except Exception:
            share_pct = 25.0
        busy_now = {}
        try:
            busy_now = {e["disk"]: (e.get("busy") or 0)
                        for e in (gate.disk_report().get("disks") or [])}
        except Exception:
            busy_now = {}
        # AND THE VIEWER'S OWN BUFFER OUTRANKS THE DISK'S BUSY FIGURE.
        #
        # Erik's screen, side by side: the session card said "266s buffered,
        # Nuarr at full speed" - the pacing rule that ramps a copy down as a
        # viewer's lead thins had measured this viewer and found nothing to
        # protect - while the queue said "waiting: viewer on NU-DRIVE-1" over
        # 369 files and started none of them. Two rules about one viewer,
        # disagreeing. This one only knew the disk's busy percentage, and a
        # spindle at 68% from the very seeks the viewer is making failed the
        # head-room test however much buffer that viewer had banked.
        #
        # So the lead is consulted first, through the same function the copy
        # loop paces itself by. A viewer with more than the full-speed line
        # banked can absorb a read starting on their disk - and if the lead
        # then thins, the copy that started is paced down and paused by the
        # rule that already does that, per chunk. The busy-percentage test
        # stays for the viewer nobody has a measurement for.
        watched = {d for d in gate.plex_disks()
                   if _viewer_disk_held(d, share_pct, busy_now)}
        # SPINDLES SOMETHING ELSE IS HAMMERING, steered around exactly like a
        # viewer's disk. This is the generic half of the old DrivePool balance
        # hold, and it is strictly better than one: a balance - or a backup, a
        # parity check, another app - that touches four disks now pushes work
        # onto the other eight instead of stopping the queue outright.
        try:
            hot = set(gate.busy_disks())
        except Exception:
            hot = set()
        # A STALLING OR LANDING VIEWER'S DISK is avoided the same way - the
        # pump no longer stops for them once the disk is known.
        try:
            hot |= set(gate.hold_disks() or ())
        except Exception:
            pass

        # MEASURED LOAD AS A TIE-BREAK, not just as a veto.
        #
        # `load` counts nuarr's OWN jobs per disk, which is the right first
        # question - do not stack two of our own streams on one spindle - but
        # it is blind to everything else. A disk at 60% from a backup and one
        # sitting idle looked identical, so the queue picked between them by
        # priority and creation order, which is to say arbitrarily.
        #
        # Ranked in tiers rather than added to anything: the exact percentage
        # is not worth ordering by, and a 3%-versus-6% difference should not
        # outrank a job's priority. Three bands is enough to say "prefer the
        # quiet one" without pretending to a precision the figure does not have.
        busy_rank: dict[str, int] = {}
        try:
            for e in (gate.disk_report().get("disks") or []):
                b = e.get("busy") or 0
                busy_rank[e["disk"]] = 0 if b < 25 else (1 if b < 60 else 2)
        except Exception:
            busy_rank = {}

        def _pick(excl: set[str]):
            params: list = [pool]
            where_extra = ""
            if excl:
                qs = ",".join("?" * len(excl))
                where_extra = (f"AND (f.pool_disk IS NULL OR "
                               f"f.pool_disk NOT IN ({qs})) ")
                params += list(excl)
            terms = []
            if load:
                cases = " ".join("WHEN ? THEN ?" for _ in load)
                terms.append(f"CASE f.pool_disk {cases} ELSE 0 END")
                for d, n in load.items():
                    params += [d, n]
            if busy_rank:
                cases = " ".join("WHEN ? THEN ?" for _ in busy_rank)
                terms.append(f"CASE f.pool_disk {cases} ELSE 0 END")
                for d, n in busy_rank.items():
                    params += [d, n]
            # A FRESH FILE IS NOT BALANCED AWAY. The disk terms spread the
            # backlog across spindles; a file that landed today goes first
            # whichever disk it landed on (capacity still caps the pool).
            ordr = ", ".join([f"CASE WHEN j.priority <= {FRESH_PRIORITY} THEN 0 ELSE 1 END"]
                             + terms + ["j.priority", FRESH_TIEBREAK])
            return cur.execute(base + where_extra + f"ORDER BY {ordr} LIMIT 1",
                               tuple(params)).fetchone()

        # SPINDLES WITH NO ROOM FOR THIS POOL, excluded before the query
        # rather than discovered after it. The old shape picked the best
        # candidate, found it was on an occupied disk and returned None - so
        # a pool with work waiting on eleven free disks sat idle because its
        # highest-priority file happened to live on the twelfth. Asking for a
        # file on a disk that HAS room is the same query with one more
        # exclusion, and it is the half of this Erik asked for: "queue both
        # non busy disks".
        full = set()
        try:
            if spindle_weight(pool) >= OCCUPIES_AT:
                for d in {getattr(w, "disk", "") for w in list(RUNNING.values())}:
                    if d and not disk_has_room(d, pool):
                        full.add(d)
        except Exception:                                # noqa: BLE001
            full = set()
        row = _pick(watched | hot | full)
        if row is None and full:
            row = _pick(watched | hot)     # nothing with room: the old order
        if row is None and hot:
            # BEFORE SETTLING FOR A HOT DISK, ASK WHERE THE FILES ARE NOW.
            # The placement in the table is from the last scan. The thing
            # making a disk hot is very often DrivePool moving files off it
            # - measured: NU-DRIVE-0 emptying at 200 GB/h under a 240 MB/s
            # balance - so the queued file the table puts on the hot disk
            # may already be sitting on a quiet one. Following it there is
            # a copy at full speed instead of one that crawls behind the
            # balance. Bounded and rate-limited: a few dozen lookups, no
            # more than once a minute.
            if _refresh_placement(cur, pool, hot):
                row = _pick(watched | hot)
        if row is None and hot:
            # Nothing left off the hot disks. Busy is a PREFERENCE, not a
            # veto: if every remaining candidate lives on a loaded spindle,
            # falling back beats idling, and the global hold in
            # gate.check_disk_activity already covers the case where the whole
            # array is pinned. Viewer disks stay excluded either way - those
            # are a real "do not touch".
            row = _pick(watched)
        if not row:
            return None

        # WAIT RATHER THAN THRASH.
        # Everything left is on a spindle already running disk-heavy work.
        # Starting now interleaves two streams across one disk and both crawl -
        # 63 MB/s shared versus 997 MB/s spread. Hold until the incumbent is
        # nearly done, so the disk stays saturated by ONE stream instead.
        cand_disk = (row["pool_disk"] if "pool_disk" in row.keys() else "") or ""

        # SAME SPINDLE AS A VIEWER.
        # A Plex transcode no longer holds passthrough globally (see
        # gate.check_plex), because a stream copy needs no GPU. It does still
        # need the DISK, though, and reading a file off the same spindle Plex
        # is pulling from is what turns a smooth stream into buffering. So the
        # hold is narrowed from "every passthrough job" to "passthrough jobs on
        # the one disk in use".
        # Same head-room test as the exclusion above, applied to whatever the
        # query actually returned. Kept as a second check because the disk can
        # get busier between the two, and because a job claimed on a viewer's
        # disk is the one case where being a second late genuinely shows.
        if cand_disk and cand_disk in gate.plex_disks() \
                and _viewer_disk_held(cand_disk, share_pct, busy_now):
            _note_disk_wait(cand_disk, 0.0, why="viewer")
            return None

        # AND THE SAME BUDGET, ASKED OF WHATEVER THE QUERY RETURNED. The
        # exclusion above is a preference the fallbacks may overrule, and a
        # disk can fill between the two; this is the decision.
        if cand_disk and not disk_has_room(cand_disk, pool):
            try:
                wait_pct = float(workers.get().disk_wait_pct)
            except Exception:
                wait_pct = 85.0
            if wait_pct > 0:
                # SAME EXCLUSION AS disk_load(). A job whose ffmpeg has exited
                # and is grinding through an OCR is not competing for this
                # spindle, so waiting for its overall percentage to reach 85 -
                # a percentage that now advances at OCR speed, not disk speed -
                # holds the disk closed for minutes over work that finished.
                on_disk = [w for w in list(RUNNING.values())
                           if w.disk == cand_disk
                           and spindle_weight(w.pool) >= OCCUPIES_AT
                           and not (getattr(w, "sub_ocr_active", False)
                                    and w.stage != "committing"
                                    and (w.read_bps or 0) + (w.write_bps or 0)
                                        < 5_000_000)]
                # let it through once the slowest job there is close to done
                nearly = all((w.progress or 0.0) * 100.0 >= wait_pct
                             for w in on_disk)
                if on_disk and not nearly:
                    _note_disk_wait(cand_disk, wait_pct, why="progress")
                    return None
        # AND THE BOX ITSELF HAS A BUDGET, asked last because it is the one
        # that is about the whole machine rather than about this disk. A
        # subtitle read priced at five cores does not start on top of three
        # decode checks priced at three each; it waits the few seconds one of
        # them takes to finish, and the page says so rather than looking
        # stalled. The cheap pools never reach this test (CPU_FREE_UNDER).
        pj = (row["plan_json"] if "plan_json" in row.keys() else "") or ""
        if not cpu_has_room(pool, pj):
            return None
        cur.execute("UPDATE jobs SET state='running', worker=?, started_at=? "
                    "WHERE id=? AND state='queued'",
                    (pool, time.time(), row["id"]))
        if cur.rowcount != 1:
            return None                      # someone else took it
    # we are claiming it, so any hold on that disk is over
    _clear_disk_wait((row["pool_disk"] if "pool_disk" in row.keys() else "") or "")
    plan = None
    if row["plan_json"]:
        try:
            plan = rules.plan_from_dict(json.loads(row["plan_json"]))
        except Exception:
            plan = None
    return Job(id=row["job_id"], file_id=row["file_id"], path=row["path"] or "",
               title=row["title"] or "", kind=row["kind"],
               priority=row["priority"], plan=plan,
               # carried so the Worker knows its spindle from the moment it is
               # registered - the busy set above is read before _run() starts,
               # so setting it later would leave a window where a claimed job
               # is invisible to the next claim.
               disk=(row["pool_disk"] or "") if "pool_disk" in row.keys() else "")


def queue_depth() -> int:
    with cursor() as cur:
        return cur.execute(
            "SELECT COUNT(*) n FROM jobs WHERE state='queued'").fetchone()["n"]


# Stages at which the ENCODE IS FINISHED and only the handover remains. A job
# killed here has a complete output sitting in the cache; requeuing it throws
# that away and redoes the expensive half for nothing.
_DONE_ENCODING = ("committing", "arr refresh / rename", "done")


def _cache_output(job_id: str) -> str:
    return os.path.join(SETTINGS.cache_dir, f"{job_id}.mkv")


def _finished_output(job_id: str, expect_size: int) -> tuple[bool, str]:
    r"""Is the cached output the COMPLETE encode we recorded?

    Completeness is not re-derived here, it is REMEMBERED. The stage only ever
    becomes 'committing' after ffmpeg has exited 0 and the output has passed
    the existing size checks, so reaching that stage is itself the proof that
    the encode finished. All this has to confirm is that the file still on disk
    is the same one - hence the exact byte match against the size recorded at
    that moment.

    The obvious alternative - probe the file and compare durations - was tried
    and does not work: on this library ffprobe reports duration=0 even for a
    correctly finalised remux, because the DV sources it copies from carry the
    broken timestamps that also stall ffmpeg's out_time. A completeness test
    that returns 0 for good files would have rejected every resume and quietly
    made this whole feature a no-op.
    """
    out = _cache_output(job_id)
    if not os.path.exists(out):
        return False, "no cached output"
    try:
        have = os.path.getsize(out)
    except OSError as e:
        return False, f"cannot stat cached output: {e}"
    if not have:
        return False, "cached output is empty"
    if not expect_size:
        return False, "no recorded output size to check against"
    if have != expect_size:
        return False, (f"cached output is {_human_bytes(have)}, expected "
                       f"{_human_bytes(expect_size)} - not the finished encode")
    return True, _human_bytes(have)


def _requeue_all() -> int:
    with cursor() as cur:
        cur.execute("UPDATE jobs SET state='queued', worker=NULL, started_at=NULL "
                    "WHERE state='running'")
        return cur.rowcount


def recover_interrupted() -> int:
    """Anything left 'running' from a previous process was interrupted.

    Most of them are requeued: an interrupted encode changed nothing in the
    library, so redoing it is safe.

    But a job killed DURING THE COMMIT has already finished the expensive part.
    The encode is complete and sitting in the cache; all that was left was
    copying it into place. Requeuing that re-encoded a 60 GB remux from scratch
    to produce a file that already existed. Those are handed to the commit
    queue instead, which is the machinery that already exists for exactly this
    - a finished output waiting for a swap that could not happen yet.
    """
    from . import commitqueue
    # This runs from jobs.start(), which is BEFORE web.py calls
    # commitqueue.init() - so the table may not exist yet. It also has to run
    # before purge_stale_cache(), because that sweep only spares cache files
    # the commit queue knows about; enqueueing later would mean the output was
    # already deleted.
    try:
        commitqueue.init()
    except Exception:
        return _requeue_all()

    resumed = 0
    with cursor() as cur:
        rows = [dict(r) for r in cur.execute(
            "SELECT job_id, file_id, path, stage, size_before, size_after "
            "FROM jobs WHERE state='running'")]

    for r in rows:
        jid, stage = r["job_id"], (r["stage"] or "")
        if stage not in _DONE_ENCODING or not jid or not r["path"]:
            continue
        ok, why = _finished_output(jid, r["size_after"] or 0)
        if not ok:
            joblog.log(f"interrupted mid-{stage}, but the cached output is not "
                       f"usable ({why}) - re-running the job", "warn", jid)
            continue
        if not os.path.exists(r["path"]):
            joblog.log("interrupted mid-commit and the original is gone - the "
                       "swap may already have happened; re-running the job",
                       "warn", jid)
            continue
        # retry_now: nothing is holding this file, it was simply interrupted.
        # The default back-off is for locked targets and would leave a finished
        # encode idle in the cache for five minutes.
        commitqueue.enqueue(jid, r["file_id"], r["path"], _cache_output(jid),
                            r["size_before"] or 0, r["size_after"] or 0,
                            "interrupted by a restart during the commit",
                            retry_now=True)
        with cursor() as cur:
            cur.execute("UPDATE jobs SET state='deferred', worker=NULL "
                        "WHERE job_id=?", (jid,))
        joblog.log(f"encode was already complete ({why}) - resuming at the "
                   f"commit instead of re-encoding", "ok", jid)
        resumed += 1

    with cursor() as cur:
        cur.execute("UPDATE jobs SET state='queued', worker=NULL, started_at=NULL "
                    "WHERE state='running'")
        requeued = cur.rowcount
    if resumed:
        joblog.log(f"{resumed} interrupted commit(s) resumed without "
                   f"re-encoding", "ok")
    return requeued


async def pump() -> None:
    """Dispatch loop. Runs forever; cheap when idle."""
    global PAUSED_REASON
    while True:
        try:
            # A pending restart/shutdown stops new work at once, so the queue
            # drains instead of refilling while we wait for idle - otherwise a
            # "wait for idle" stop would never arrive.
            from . import lifecycle
            if lifecycle.PENDING["action"]:
                PAUSED_REASON = (f"{lifecycle.PENDING['action']} pending - "
                                 f"finishing {len(RUNNING)} running job(s)")
                await asyncio.sleep(3)
                continue

            # OBSERVER MODE HOLDS THE QUEUE HERE, at the one door every job
            # leaves through. Jobs are still discovered and listed - the panels
            # keep describing what WOULD run - but nothing is claimed. Found
            # the hard way: a sandbox nuarr on the host's pool had queued five
            # transcodes and seven OCRs against files the host had already
            # processed. See observer.py for the whole argument.
            from . import observer
            if observer.observing():
                st_o = observer.state()
                PAUSED_REASON = ("observing - " + st_o["why"]
                                 + f" · {queue_depth()} job(s) would run")
                await asyncio.sleep(10)
                continue

            # THE QUEUE IS CHECKED BEFORE IT IS DISPATCHED FROM, every
            # REAP_EVERY_S seconds, off the loop. See reap_gone: rows about
            # files that have been retired, renamed or deleted are taken out
            # here rather than discovered by the worker that tries to open
            # them.
            if time.time() - _REAP["at"] >= REAP_EVERY_S:
                _REAP["at"] = time.time()
                try:
                    r_ = await asyncio.to_thread(reap_gone)
                    n_ = r_["retired"] + r_["moved"] + r_["missing"]
                    if n_:
                        joblog.log(
                            f"queue: dropped {n_} row(s) for files that are no "
                            f"longer there - {r_['retired']} retired, "
                            f"{r_['moved']} replaced or renamed, "
                            f"{r_['missing']} gone from disk", "ok")
                except Exception as e:                           # noqa: BLE001
                    joblog.log(f"queue reaper: {type(e).__name__}: {e}",
                               "debug")

            if queue_depth():
                st = await gate.status()
                PAUSED_REASON = None if st.open else st.why()
                # PER-POOL gating. This used to be a single `if st.open`, so a
                # Plex transcode - which only contends for the GPU - stopped
                # stream copies as well, and the queue sat idle through an
                # entire film for no reason. Each pool now asks whether anything
                # holds IT specifically.
                if any(st.open_for(p) for p in
                       ("handler", "encode", "passthrough", "subocr",
                        "subs", "audio", "decode", "listen", "subread",
                        "submake", "subtiming", "verify", "qwen")):
                    async with _lock:
                        # HANDLERS FIRST. OCR, repairs and flag fixes must finish
                        # before a transcode touches the same library, otherwise
                        # we burn GPU time encoding a file that is about to be
                        # rewritten by a repair - and the repair then collides
                        # with the encode's commit.
                        blocked = _handlers_pending()
                        # subocr goes LAST on purpose. It is the only pool here
                        # that is pure background: 5,264 files of work that must
                        # never delay an encode or a repair. It is also exempt
                        # from the handler block, because unlike a repair it
                        # does not race a transcode - _sub_ocr hands off to one
                        # when both apply.
                        # SUBTITLES GO WITH THE HANDLERS, FIRST AND EXEMPT.
                        # Same argument the comment above makes about repairs:
                        # a subtitle instruction rewrites the container, so
                        # encoding a file that is about to be rewritten burns
                        # GPU time and then collides on the commit. And it is
                        # exempt from the handler block for subocr's reason -
                        # it cannot race a transcode, because enqueue refuses
                        # a second live job for a file, so a transcode that is
                        # already queued simply keeps the subtitle row waiting
                        # for the next top-up.
                        order = ("handler", "subs", "audio", "encode",
                                 "passthrough", "subocr", "decode",
                                 "listen", "subread", "submake", "subtiming",
                                 "verify", "qwen")
                        # LOW PRIORITY MODE RUNS THE LIST AS IT IS SHOWN. With
                        # one job at a time, the lane order above decided
                        # everything: encode came before decode, so the encodes
                        # ran one after another while spot 1 on the page, a
                        # decode, never started. The lanes are now tried in the
                        # order their first queued job stands in the queue.
                        # (and with two at a time, while there is room for one)
                        _lim = gate.low_limit()
                        if _lim and len(RUNNING) < _lim:
                            order = await asyncio.to_thread(_low_order, order)
                        for pool in order:
                            if pool not in ("handler", "subs", "audio",
                                            "subocr", "decode", "listen",
                                            "subread", "submake", "subtiming",
                                            "verify", "qwen") and blocked:
                                continue
                            if not st.open_for(pool):
                                continue
                            while _in_pool(pool) < _capacity_now(pool):
                                # LOW PRIORITY MODE: one job at a time (or
                                # two), any lane. What a job runs inside
                                # itself is not a second job and is not held.
                                # The 'half' tier has no such limit - it is in
                                # _capacity_now.
                                if _lim and len(RUNNING) >= _lim:
                                    break
                                if pool in HEAVY_POOLS and \
                                        time.time() - _LAST_START["heavy"] < START_GAP_S:
                                    break                    # next tick
                                # OFF THE LOOP. _claim is a handful of queries
                                # plus disk_report, and it was the single
                                # biggest on-loop database caller in the
                                # diagnostics (490 calls). The lock above is
                                # an asyncio lock, so nothing else claims
                                # while this thread does.
                                job = await asyncio.to_thread(_claim, pool)
                                if not job:
                                    break
                                # Register the worker HERE, synchronously.
                                # _run() used to add it to RUNNING itself, but
                                # create_task only schedules - the coroutine had
                                # not executed yet, so _in_pool() still read 0
                                # and this loop kept claiming. Result: 24
                                # concurrent jobs against a limit of 4.
                                RUNNING[job.id] = Worker(job=job, pool=pool,
                                                         started_at=time.time(),
                                                         disk=job.disk)
                                asyncio.create_task(_run(job, pool))
                                if pool in HEAVY_POOLS:
                                    _LAST_START["heavy"] = time.time()
            else:
                PAUSED_REASON = None
        except Exception as e:
            joblog.log(f"dispatch error: {type(e).__name__}: {e}", "error")
        # Poll faster when there is work to dispatch, slower while held - the
        # re-check interval only needs to be long when nothing can start anyway.
        try:
            nap = float(workers.get().gate_recheck_s) if PAUSED_REASON else 3.0
        except Exception:
            nap = 3.0
        await asyncio.sleep(max(1.0, nap))


# EVERY TOOL NUARR SPAWNS, NOT JUST FFMPEG.
#
# The first version of this reaper knew about ffmpeg. Measured at the audit,
# three days after it was written: 21 orphaned children were alive on this box
# - twelve mkvextract, seven ffmpeg, two mkvmerge - the oldest three days old,
# holding 600 MB of memory and, worse, holding cache files open. That is why
# the stray sweep reported "kept 3, removed 0" over two abandoned subtitle
# rewrites it had itself just said it would remove: os.remove failed because a
# dead job's mkvmerge still had the handle.
#
# Plex's transcoder is "Plex Transcoder.exe" and is not in this list. Anything
# that IS in it still has to be working on one of our own paths before it is
# touched.
_CHILD_TOOLS = ("ffmpeg.exe", "ffprobe.exe", "mkvmerge.exe", "mkvextract.exe",
                "mkvpropedit.exe", "ffmpeg", "ffprobe", "mkvmerge",
                "mkvextract", "mkvpropedit")
# Never touch a child younger than this. A job that has just started has a
# parent, and a parent lookup that is momentarily unlucky must not be able to
# kill live work.
ORPHAN_GRACE_S = 20 * 60


def _our_roots() -> list:
    roots = [os.path.normcase(os.path.abspath(SETTINGS.cache_dir))]
    try:
        for l in (SETTINGS.libraries or []):
            p = getattr(l, "path", None) or (l.get("path") if isinstance(l, dict)
                                             else None)
            if p:
                roots.append(os.path.normcase(os.path.abspath(str(p))))
    except Exception:                                        # noqa: BLE001
        pass
    return roots


def reap_orphan_encoders(dry: bool = False) -> dict:
    r"""Kill the tool processes left behind by a previous nuarr process.

    When the server dies or is restarted mid-job, its children keep running:
    Windows does not reap them. They hold a handle on the source file (so the
    lock check defers that job forever - a log full of "deferred - file is in
    use by FFmpeg command-line tools (pid N)"), they hold their output in the
    cache (so the stray sweep cannot delete it), and they hold their memory.

    THREE TESTS, ALL OF WHICH MUST PASS, because this kills things:
      the name   is one of the tools nuarr spawns
      the paths  it is working on the cache or inside one of our libraries
      the parent is not a live nuarr. Not "the ppid exists" - Windows recycles
                 pids, and an orphan adopted by an unrelated process looked
                 owned - but "the process at that pid is a nuarr older than
                 this child".
    """
    import psutil

    roots = _our_roots()
    killed, skipped, kept = [], 0, 0
    me = psutil.Process()
    my_pid, my_name = me.pid, (me.name() or "").lower()
    now = time.time()
    for p in psutil.process_iter(["pid", "name", "ppid", "cmdline",
                                  "create_time"]):
        try:
            if (p.info["name"] or "").lower() not in _CHILD_TOOLS:
                continue
            cmd = p.info["cmdline"] or []
            if not any(any(r in os.path.normcase(str(a)) for r in roots)
                       for a in cmd):
                skipped += 1
                continue          # not ours - never touch it
            ppid = p.info["ppid"]
            if ppid == my_pid:
                kept += 1
                continue          # ours, and we are alive
            alive = False
            parent_gone = False
            try:
                par = psutil.Process(ppid)
                alive = ((par.name() or "").lower() == my_name
                         and par.create_time() <= float(p.info["create_time"]))
            except psutil.NoSuchProcess:
                # NO PROCESS AT THAT PID AT ALL. That is not "adopted by
                # something else" - it is a child whose parent died, and no
                # age is too young for that verdict: a live nuarr's child
                # always has a live nuarr above it. The grace below exists
                # for the ambiguous cases, and this is not one.
                parent_gone = True
            except psutil.AccessDenied:
                alive = False
            if not parent_gone and \
                    now - float(p.info["create_time"] or now) < ORPHAN_GRACE_S:
                kept += 1
                continue          # too young to judge
            if alive:
                kept += 1
                continue          # a live nuarr owns it
            if dry:
                killed.append(p.info["pid"])
                continue
            out = next((a for a in reversed(cmd)
                        if roots[0] in os.path.normcase(str(a))), None)
            p.kill()
            killed.append(p.info["pid"])
            if out and os.path.exists(out):
                try:
                    os.remove(out)      # partial output, nothing will finish it
                except OSError:
                    pass
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    if killed and not dry:
        joblog.log(f"reaped {len(killed)} orphaned tool process(es) left by an "
                   f"earlier run (pids {', '.join(map(str, killed))}) - they "
                   f"were holding files open", "warn")
    return {"killed": killed, "left_alone": skipped, "still_working": kept}


async def reap_orphans_forever() -> None:
    """And keep doing it. A restart is not the only way one gets away.

    The reaper ran at boot only, which catches the orphans a restart makes and
    none of the ones a cancelled or timed-out job makes while the server keeps
    running - and those were most of the twenty-one found at the audit.
    """
    # AT BOOT FIRST. A restart is exactly when an orphan is made - the old
    # nuarr's ffmpeg keeps encoding with nobody to collect the result - and
    # waiting fifteen minutes to look meant fifteen minutes of a job deferring
    # against a lock the previous nuarr left behind. A short pause so the
    # process table has settled and the restart's own children are visible as
    # ours.
    await asyncio.sleep(20)
    while True:
        try:
            r = await asyncio.to_thread(reap_orphan_encoders)
            _ = r
        except Exception as e:                               # noqa: BLE001
            joblog.log(f"orphan reaper: {type(e).__name__}: {e}", "debug")
        await asyncio.sleep(3600)


# Set once the slow disk recovery below has finished. pump() is gated behind it,
# so nothing can claim a job while a half-committed file is still on the pool.
RECOVERED = asyncio.Event()
# WHAT THE GATE IS DOING, not just that it is closed. This step blocks the job
# queue and, on a library this size, spends minutes walking disks without a
# word - which looks exactly like a hang. Everything the boot pill needs to
# show progress lives here and is updated from the walk itself.
RECOVERY: dict = {
    "state": "pending",     # pending | running | done
    "note": "",             # the one-line summary, once there is one
    "phase": "",            # commit sweep | cache sweep
    "root": "",             # library root currently being walked
    "root_i": 0, "roots": 0,
    "where": "",            # folder within that root
    "dirs": 0, "files": 0, "found": 0,
    "started": 0.0, "elapsed": 0.0,
    "fixed": [],            # names of files actually restored
}


async def _recover_then_pump() -> None:
    """The slow half of startup, off the critical path.

    It used to run INSIDE start(), which uvicorn awaits before it binds the
    port - so the dashboard was unreachable for the whole of it and a restart
    looked identical to a crash. Nothing here needs to block HTTP: it needs to
    block JOBS, which is a much smaller promise, kept by RECOVERED below.

    Two phases, for a reason worth stating plainly. Walking the library through
    the POOL was measured at 8.3 directories/second against 1,560 on a member
    volume - an aggregate has to merge each listing across every disk. At that
    rate the full walk took over an hour and blocked the queue for all of it,
    on every restart, to conclude nothing was wrong. So the read-only question
    "is there anything to fix?" is now answered against the disks in seconds,
    and the repair walk only runs when the answer is yes.
    """
    t0 = time.time()
    try:
        # A kill during the final swap leaves the real file missing with both
        # halves beside it. Put it back before anything else runs.
        try:
            roots = [l.path for l in SETTINGS.libraries if l.enabled]
            RECOVERY.update(state="running", phase="commit sweep",
                            roots=len(roots), started=t0)

            # Ordinals are resolved from the root path rather than counted in
            # the callback: os.walk visits a root many times, so incrementing
            # per call would race past the end of the list.
            order = {p: i + 1 for i, p in enumerate(roots)}

            def _prog(p: dict) -> None:
                root = p.get("root") or ""
                RECOVERY.update(
                    root=os.path.basename(root.rstrip("\\/")) or root,
                    root_i=order.get(root, 0),
                    where=p.get("where") or "",
                    dirs=p.get("dirs") or 0,
                    files=p.get("files") or 0,
                    found=p.get("found") or 0,
                    elapsed=p.get("elapsed") or 0.0)

            # FAST PROBE FIRST, on the disks rather than the aggregate view.
            # See fileops.probe_for_bak() for the measurement. Only meaningful
            # when the library actually sits on an aggregate: if a root already
            # resolves to one physical disk there is nothing faster to walk,
            # and the probe is skipped rather than duplicating the work.
            needed = True
            try:
                from . import diskload, scanner
                vols = sorted(set((scanner.media_roots() or {}).values()))
                # AN AGGREGATE IS A ROOT WHOSE DISK IS NOT ONE OF THE DISKS
                # THE FILES ARE ACTUALLY ON.
                #
                # The obvious test - "does the root resolve to a physical
                # disk?" - does not work: DrivePool publishes P: as a virtual
                # disk and Windows gives it a perf counter like any other, so
                # the root resolved to "16 P:" and the pool looked like plain
                # storage. Comparing the SETS is what distinguishes them.
                # P: is disk 16, its members are disks 0-11, and disjoint sets
                # mean the members are a different and faster place to look.
                # On a single disk or a plain set of drives the two overlap,
                # there is nothing faster to walk, and the probe is skipped.
                # off the loop: the first call samples the WMI disk counters
                # (0.5 s at boot - audit 2026-12-01)
                def _keys(ps):
                    return {diskload.key_for_path(x) for x in ps if x}
                root_keys = await asyncio.to_thread(_keys, list(roots))
                vol_keys = await asyncio.to_thread(_keys, vols)
                root_keys.discard(None)
                vol_keys.discard(None)
                aggregate = bool(vol_keys) and not (root_keys & vol_keys)
                if aggregate and vols:
                    RECOVERY.update(phase="probe", roots=len(vols))

                    def _pprog(p: dict) -> None:
                        RECOVERY.update(dirs=p.get("dirs") or 0,
                                        files=p.get("files") or 0,
                                        elapsed=p.get("elapsed") or 0.0,
                                        where="", root="checking every disk")

                    # The library FOLDER NAMES, so the probe can ignore the
                    # rest of each disk. A member volume here carries 191,445
                    # directories against 39,445 media files; the difference
                    # is artwork and metadata, and nothing commits there.
                    lib_names = {os.path.basename(r.rstrip("\\/"))
                                 for r in roots if r}
                    needed = await asyncio.to_thread(
                        fileops.probe_for_bak, vols, lib_names, _pprog)
                    if not needed:
                        joblog.log(
                            f"pool recovery: nothing left mid-commit "
                            f"({RECOVERY['files']:,} files checked in "
                            f"{RECOVERY['elapsed']:.0f}s) — skipped the full "
                            f"pool walk", "ok")
            except Exception as e:
                joblog.log(f"recovery probe failed, doing full walk: {e}",
                           "debug")
                needed = True

            if not needed:
                # The probe reached the end of every disk and saw no .nuarr-bak
                # at all. There is nothing for the full walk to find, so it is
                # skipped outright - this is the normal path after a clean
                # shutdown, which is to say almost every start.
                RECOVERY["fixed"] = []
                RECOVERY["note"] = (
                    f"{RECOVERY['files']:,} files checked across "
                    f"{RECOVERY['roots']} disks in "
                    f"{RECOVERY['elapsed']:.0f}s — nothing left mid-commit")
            else:
                RECOVERY.update(phase="commit sweep", roots=len(roots),
                                dirs=0, files=0, elapsed=0.0)
                fixed = await asyncio.to_thread(
                    fileops.recover_interrupted_commits, roots, _prog)
                for f in fixed:
                    joblog.log(
                        f"recovered interrupted commit: {os.path.basename(f)}",
                        "warn")
                RECOVERY["fixed"] = [os.path.basename(f) for f in fixed[:20]]
                if fixed:
                    joblog.log(f"restored {len(fixed)} file(s) left mid-commit",
                               "ok")
                    RECOVERY["note"] = f"restored {len(fixed)} mid-commit file(s)"
                else:
                    # SAY SO WHEN THERE WAS NOTHING TO DO. A blank note after a
                    # long step reads as "no idea what happened"; the walk
                    # having found the library clean is a real result.
                    RECOVERY["note"] = (
                        f"{RECOVERY['files']:,} files across {len(roots)} "
                        f"librar{'y' if len(roots) == 1 else 'ies'} — nothing "
                        f"left mid-commit")
        except Exception as e:
            joblog.log(f"commit recovery failed: {e}", "error")
            RECOVERY["note"] = f"commit recovery failed: {e}"
        try:
            RECOVERY.update(phase="cache sweep", where="", root="")
            n, gb = purge_stale_cache()
            if n:
                joblog.log(f"cleared {n} stale cache file(s), freed {gb:.2f} GB",
                           "ok")
                RECOVERY["note"] += f"; cleared {n} stale cache file(s)"
        except Exception as e:
            joblog.log(f"cache sweep failed: {e}", "warn")
    finally:
        RECOVERY["elapsed"] = time.time() - t0
        RECOVERY["phase"] = ""
        # Even if recovery threw, release the gate - a permanently closed one
        # would silently stop the queue forever, which is far worse than
        # running with one unrepaired file.
        RECOVERY["state"] = "done"
        RECOVERED.set()
    await pump()


# --- yielding the disk to a viewer ------------------------------------------
# Avoiding the spindle a viewer is on solves the problem when there is
# somewhere else to go. Often there is not: measured here, all 15 queued files
# sat on the two disks already in use, so the queue either waits or shares.
#
# Sharing is fine IF nuarr goes second. Windows I/O priority does exactly that
# - a Very Low request yields to Normal ones at the storage stack rather than
# interleaving with them - so a background remux keeps whatever bandwidth the
# viewer is not using and gets out of the way the instant they need it. This is
# not a bandwidth cap; a job runs at full speed again the moment playback
# stops.
#
# Applied to the ffmpeg CHILDREN, not to nuarr: nuarr's own I/O is a few
# SQLite pages, while ffmpeg is the process moving gigabytes.
IO_THROTTLED: dict = {"on": False, "procs": 0, "changed_at": 0.0,
                      # Which spindles a viewer is on, whether a balance is
                      # running, and the sentence explaining it. The panel used
                      # to get a bare boolean and had to guess at the cause.
                      "disks": [], "reason": ""}


def _drivepool_yield(watched: set | None = None,
                     everything: bool = False,
                     live: set | None = None,
                     nxt: set | None = None) -> None:
    r"""Ask DrivePool's housekeeping to step aside, or let it back up.

    THE SAME LEVER, POINTED THE OTHER WAY. This loop has spent years demoting
    nuarr's own ffmpeg children so a viewer gets their spindle - and doing
    nothing at all about the one process that is far more likely to be in that
    viewer's way, because DrivePool is somebody else's program and there was
    no command to ask it with. There still is not: dpcmd has no priority
    command. But psutil's ionice works on any process nuarr has rights to, and
    a balance is background work by definition.

    Demote when somebody is watching a pool disk, or when nuarr's own queue is
    being held for a move - which is the case where waiting is the whole cost.
    Restore the moment neither is true, so DrivePool is never left slow.
    """
    try:
        from . import drivepool as dp
    except Exception:                                            # noqa: BLE001
        return
    try:
        if not dp.get_toggle("drivepool.yield"):
            # Never leave it demoted after the switch is turned off.
            if (dp._PRIO or {}).get("low"):
                dp.set_priority(False)
            return
        why, on = "", []
        if watched:
            # WHICH OF THESE IS A VIEWER, AND WHICH IS SOMETHING ELSE.
            #
            # `watched` is the set of spindles nuarr is yielding, and three
            # different facts get a disk into it: somebody is watching from it
            # AND is short enough of buffer to need it; the NEXT episode is on
            # it, so it is pre-yielded before the rollover; or a viewer left it
            # within the hold and it is still sticky. One sentence for all
            # three said "somebody is watching NU-DRIVE-6" about a disk nobody
            # was watching - it was where the next episode lived - while the
            # panel two inches away drew the viewer on NU-DRIVE-1. Two places
            # describing the same instant have to agree, and the one that was
            # wrong is the one that had thrown the distinction away.
            now_l = set(live or ())
            nxt_l = set(nxt or ()) - now_l
            held_l = set(watched) - now_l - nxt_l
            bits = []
            if now_l:
                bits.append("somebody is watching " + ", ".join(sorted(now_l)[:3]))
            if nxt_l:
                bits.append("the next episode is on "
                            + ", ".join(sorted(nxt_l)[:3]))
            if held_l and not bits:
                # THE HELD ONES KEEP THEIR OWN REASONS. A disk still inside
                # the ninety-second hold was either being watched or was where
                # the next episode was going to be read from, and saying the
                # first about the second is the whole of the bug this fixes.
                was_v = sorted(d for d in held_l
                               if _IO_WHY.get(d) == "viewer")
                was_n = sorted(d for d in held_l
                               if _IO_WHY.get(d) == "next")
                # AND NO DEFAULT OF "VIEWER" FOR A DISK WHOSE REASON WAS
                # NEVER RECORDED. Guessing the more alarming of two answers is
                # how the wrong one gets printed confidently; a disk nuarr is
                # yielding for a reason it has forgotten is described as
                # exactly that.
                rest = sorted(set(held_l) - set(was_v) - set(was_n))
                if was_v:
                    bits.append("somebody has just been watching "
                                + ", ".join(was_v[:3]))
                if was_n:
                    bits.append("the next episode is on "
                                + ", ".join(was_n[:3]))
                if rest:
                    bits.append("nuarr is still yielding "
                                + ", ".join(rest[:3]))
            on = sorted(now_l | nxt_l | held_l)[:4]
            why = " and ".join(bits) or ("nuarr is yielding "
                                         + ", ".join(sorted(watched)[:3]))
        elif everything:
            why = "nuarr's own work is being held for a move"
        else:
            held, hw = dp.hold_active("jobs")
            if held:
                why = hw or "the queue is held for a move"
        if why and not dp.moving():
            # Nothing is actually moving, so there is nothing to step aside.
            why, on = "", []
        want = bool(why)
        low = bool((dp._PRIO or {}).get("low"))
        now = time.time()
        if want:
            dp._PRIO["clear_at"] = 0.0
            # RESTATED EVERY TIME THE REASON MOVES. The viewer changes disk,
            # the balance changes phase, the hold changes owner - and the
            # sentence on the panel has to follow, or it names whichever disk
            # happened to be involved when this started.
            if not low or why != (dp._PRIO or {}).get("why"):
                dp.set_priority(True, why, on)
        elif low:
            # SLOW TO TAKE IT BACK. See drivepool.DP_LINGER_S: the gap between
            # two episodes is not the end of a viewing session, and treating
            # it as one is what made the next episode buffer.
            if not dp._PRIO.get("clear_at"):
                dp._PRIO["clear_at"] = now
            elif now - dp._PRIO["clear_at"] >= dp.DP_LINGER_S:
                dp._PRIO["clear_at"] = 0.0
                dp.set_priority(False)
    except Exception:                                            # noqa: BLE001
        pass


def _set_io_priority(watched: set | None = None,
                     everything: bool = False) -> int:
    """Demote the jobs that are actually in someone's way. Restore the rest.

    THIS USED TO BE ALL-OR-NOTHING, and that was wrong for the common case.
    One viewer occupies exactly ONE spindle. Windows arbitrates I/O priority
    per device, so demoting a job reading NU-DRIVE-7 does nothing for a viewer
    on NU-DRIVE-1 - it just makes that job slower for no one's benefit. With
    twelve disks and one stream, eleven of the twelve demotions were pure loss.

    Two different shapes of contention, so two rules:

      A VIEWER  - occupies one spindle. Demote only the jobs touching it.
                  "Touching" means SOURCE OR DESTINATION: a commit reads from
                  the cache and writes back into the pool, and DrivePool may
                  well place that write on the disk being watched, so keying on
                  the source alone would miss the half doing the writing.

      A BALANCE - reads and writes across every pool disk at once. There is no
                  "somewhere else" to be, so everything is demoted. A real
                  balance already blocks the gate, so this only reaches jobs
                  that were in flight when it started - and letting it finish
                  sooner is what reopens the queue.

    Returns the number of processes left at LOW priority.
    """
    try:
        import psutil
    except Exception:
        return 0
    watched = watched or set()
    lowered = 0
    for w in list(RUNNING.values()):
        p = getattr(w, "proc", None)
        pid = getattr(p, "pid", None)
        if not pid:
            continue
        touches = {getattr(w, "disk", "") or "",
                   getattr(w, "dest_disk", "") or ""} - {""}
        low = bool(everything or (touches & watched))
        # Record it on the worker so the card can state the truth per job
        # instead of the panel implying every job is throttled.
        try:
            w.io_low = low
        except Exception:
            pass
        want_io = psutil.IOPRIO_VERYLOW if low else psutil.IOPRIO_NORMAL
        # IDLE CPU EITHER WAY since 2026-12-03 (svcnurse.set_priority says
        # why). This used to hand jobs back NORMAL here every second while a
        # viewer was on, undoing the standing sweep - two loops fighting.
        want_cpu = psutil.IDLE_PRIORITY_CLASS
        try:
            pr = psutil.Process(pid)
            # ffmpeg is the direct child here, but handlers run PowerShell which
            # spawns its own work - walk the tree so nothing is missed.
            for t in [pr] + pr.children(recursive=True):
                try:
                    t.ionice(want_io)
                    t.nice(want_cpu)
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            if low:
                lowered += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return lowered


# HOW LONG A DISK STAYS YIELDED AFTER THE VIEWER LEAVES IT.
#
# This is what stops the throttle flapping across an episode boundary. Plex
# closes one file and opens the next, and for a second or two in between there
# is no session on that disk at all - so the old loop restored full priority,
# let a remux spin up, and then demoted it again once the next episode
# registered. The viewer pays for that gap twice: once for the burst of
# competing I/O, and once for the seek storm when it is throttled back.
#
# Asymmetric on purpose: fast to yield, slow to take back. Being wrong about
# yielding costs a little background throughput; being wrong about taking it
# back costs somebody's playback.
IO_HOLD_S = 90.0
# Tick fast while anybody is watching, idle otherwise. The Plex read behind
# this is separately cached at ~2 s and costs a local round trip, so a 1 s
# loop adds nothing measurable - and it is the difference between reacting to
# a new disk in up to 7 s and reacting in under 3.
IO_FAST_S = 1.0
IO_IDLE_S = 5.0
# disk -> when a viewer was last on it
_IO_SEEN: dict[str, float] = {}
# ...AND WHY IT GOT IN. Two very different facts put a disk in that set - a
# viewer who needs it, and the disk the NEXT episode sits on, pre-yielded
# before the rollover - and once they are both in there the reason for each is
# gone. Which is how the DrivePool panel came to say "somebody is watching
# NU-DRIVE-6" about a disk nobody was watching: it was where the next episode
# lived. Keeping the reason costs one dict.
_IO_WHY: dict[str, str] = {}


_SUSPENDED: dict[str, float] = {}      # job id -> when it was suspended
_SUSPENDED_PID: dict[str, int] = {}    # job id -> the pid we froze, for rescue
_CAPPED: set[str] = set()              # job ids that already served the max hold


def _suspend_for_viewers() -> None:
    r"""Freeze any encode reading a spindle whose viewer is short of buffer.

    RESUMING IS THE PART THAT MATTERS. A suspended process that is never woken
    is a hung job, so every path out of this function un-suspends: the buffer
    recovering, the viewer stopping, the setting being turned off, the job
    finishing, and the safety cap below. The state lives in _SUSPENDED rather
    than on the worker so a worker object that disappears cannot strand one.

    Windows has no SIGSTOP. psutil.suspend() uses NtSuspendProcess, which stops
    every thread in the process - ffmpeg included - and resume() reverses it.
    The process keeps its handles and its memory, so an encode picks up exactly
    where it stopped with no re-read and no lost work.
    """
    try:
        cap = float(fileops.PAUSE_CAP_S)
    except Exception:                                    # noqa: BLE001
        cap = 300.0
    now = time.time()
    live_ids = set()

    for w in list(RUNNING.values()):
        jid = getattr(getattr(w, "job", None), "id", "") or ""
        if not jid:
            continue
        # LIVENESS IS ABOUT THE JOB, NOT ABOUT THIS INSTANT'S PROCESS.
        #
        # This used to `continue` before the id was recorded whenever w.proc
        # was None, which it briefly is between ffmpeg invocations. The job
        # then looked finished to the cleanup at the bottom, which dropped its
        # _SUSPENDED entry - so the next tick saw an unsuspended job, called
        # suspend() again and logged "paused" again. The log filled with
        # repeated pauses that had no matching resume, and the bookkeeping
        # that is supposed to guarantee a wake-up had been thrown away.
        live_ids.add(jid)
        proc = getattr(w, "proc", None)
        if proc is None:
            continue                     # nothing to suspend or resume yet
        src = getattr(w, "disk", "") or ""
        dst = getattr(w, "dest_disk", "") or ""
        disks = {d for d in (src, dst) if d}

        # A BUFFERING VIEWER FREEZES EVERY JOB, whichever disk it is on.
        # The per-spindle test below is the everyday rule; this is the
        # one for the moment it has already failed. See gate.buffer_hold.
        buf_hold, hold_why = _buffer_hold_on()
        # ...ON THE DISKS THE HOLD PROTECTS. Only when nuarr cannot tell
        # which disk the viewer reads is every job frozen.
        if buf_hold:
            try:
                from . import gate as _g
                _hd = _g.hold_disks()
            except Exception:                                    # noqa: BLE001
                _hd = None
            if _hd is not None and not (disks & _hd):
                buf_hold = False
        want_stop = buf_hold or (bool(disks) and _viewer_starving(disks))
        # NEVER hold one past the cap. A viewer stuck under the threshold for
        # minutes is a different problem, and a permanently frozen encode
        # holding a worker slot and cache space is not the answer to it.
        #
        # AND ONCE RELEASED, STAY RELEASED. Simply clearing want_stop for one
        # tick resumed the job and then re-suspended it on the next, because
        # the disk is still starving - a 300s sawtooth that let the encode run
        # for a single tick every five minutes, which is worse than either
        # honest answer. _CAPPED remembers that this job has already served
        # its maximum hold; it runs (at Very Low I/O) until the disk actually
        # recovers, which is what clears the flag.
        if want_stop and jid in _SUSPENDED and now - _SUSPENDED[jid] > cap:
            want_stop = False
            _CAPPED.add(jid)
        elif not want_stop:
            _CAPPED.discard(jid)
        elif jid in _CAPPED:
            want_stop = False

        if want_stop and jid not in _SUSPENDED:
            try:
                psutil.Process(proc.pid).suspend()
                _SUSPENDED[jid] = now
                _SUSPENDED_PID[jid] = proc.pid
                w.paused_for_viewer = True
                joblog.log(f"paused — {hold_why}; everything holds"
                           if buf_hold else
                           "paused — a viewer on this spindle is low on buffer",
                           "info", jid)
            except Exception:                            # noqa: BLE001
                _SUSPENDED.pop(jid, None)
                _SUSPENDED_PID.pop(jid, None)
        elif not want_stop and jid in _SUSPENDED:
            try:
                psutil.Process(proc.pid).resume()
            except Exception:                            # noqa: BLE001
                pass
            held = now - _SUSPENDED.pop(jid, now)
            _SUSPENDED_PID.pop(jid, None)
            w.paused_for_viewer = False
            joblog.log(
                f"resumed after {held:.0f}s — "
                + ("held the maximum; running at Very Low I/O from here"
                   if jid in _CAPPED else "the viewer has buffer again"),
                "info", jid)

    # A job that ended while suspended cannot resume itself. Its process is
    # gone, so this only tidies the bookkeeping - but leaving the id behind
    # would make a later job reusing it look permanently paused.
    # WAKE IT BEFORE FORGETTING IT. Dropping the entry for a job that is no
    # longer in RUNNING is right, but only after making sure we are not
    # abandoning a frozen process: if the pid is still alive and still
    # suspended, nothing else in nuarr will ever resume it, and it would sit
    # holding its cache file and its handles until the box restarted.
    for jid in [j for j in _SUSPENDED if j not in live_ids]:
        _SUSPENDED.pop(jid, None)
        pid = _SUSPENDED_PID.pop(jid, None)
        if not pid:
            continue
        try:
            p = psutil.Process(pid)
            if p.status() == psutil.STATUS_STOPPED:
                p.resume()
                joblog.log(f"resumed a stranded process (pid {pid}) whose job "
                           f"had already left the running set", "warn", jid)
        except Exception:                                # noqa: BLE001
            pass                                         # already gone: fine
    _CAPPED.intersection_update(live_ids)


# FROZEN FOR OTHER PROGRAMS (Erik, 2026-12-03: "actually pause processes
# instead of just reducing the lanes"). Auto priority's lane cut only stops
# NEW jobs; the ones running keep going until they finish, minutes later.
# This freezes running jobs within seconds of other programs needing the
# machine and thaws them ~10 s after it calms (autoprio.FREEZE decides).
#   level 1  the newest half of the running jobs   level 2  all of them
# Newest first: an old job is nearer its end and has more to lose.
# The whole process tree is frozen (a worker's own ffmpeg too). Separate
# bookkeeping from the viewer pause: NtSuspendProcess counts, so each side
# undoes only its own suspend and the two cannot release each other.
# A job is held at most autoprio.FREEZE_CAP_S, then runs again (at idle
# priority, with the lane cut in force) until the episode ends.
_FROZEN: dict[str, tuple[float, list]] = {}   # job id -> (since, pids frozen)
_FROZEN_CAPPED: set[str] = set()
# CAP FREEZE (Erik, 2026-12-05: "when auto mode steps down and workers are over
# the cap it pauses enough to match the cap"). A step-down used to stop only
# NEW jobs, so a drop to "two at a time" with five running stayed at five until
# three finished. Now the newest running jobs over the cap are frozen as well;
# frozen jobs keep their slot, so nothing new starts in their place, and as an
# active job ends the newest frozen one is thawed to fill it. A cap freeze may
# last CAP_FREEZE_MAX_S (the tier can hold for many minutes), the load freeze
# above keeps its 5 minutes.
CAP_FREEZE_MAX_S = 1800.0
_FROZEN_KIND: dict[str, str] = {}             # job id -> "load" | "cap"


def _thaw(jid: str, now: float, capped: bool, live: dict) -> None:
    since, pids = _FROZEN.pop(jid, (now, []))
    kind = _FROZEN_KIND.pop(jid, "load")
    for pid in pids:
        try:
            psutil.Process(pid).resume()
        except Exception:                                # noqa: BLE001
            pass
    w = live.get(jid)
    if w is not None:
        w.paused_for_others = False
        joblog.log(f"resumed after {now - since:.0f}s - "
                   + ("held the longest it may; it runs on at idle priority while auto "
                      "priority keeps new jobs back" if capped else
                      "auto priority has room for it again" if kind == "cap" else
                      "other programs have calmed down"),
                   "info", jid)


def _cap_targets(live: dict) -> tuple[list, str]:
    """([job ids], why): the running jobs over auto priority's present cap,
    newest first, that should be frozen so the running count matches it.
    Only while auto priority is on and has stepped down. Viewer-paused jobs
    are not running and are left out; frozen ones still count, so the same
    jobs stay picked from tick to tick."""
    try:
        from . import autoprio
        if not autoprio.STATE.get("on"):
            return [], ""
        tier = gate.low_tier()
        if not tier:
            return [], ""
        lim = gate.low_limit()
        name = autoprio.NAMES.get(tier, tier)
        words = gate.LOW_WORDS.get(tier, "")
        cause = autoprio.STATE.get("held_by") or ""
    except Exception:                                    # noqa: BLE001
        return [], ""
    rows = [w for j, w in live.items() if j not in _SUSPENDED]
    rows.sort(key=lambda w: float(getattr(w, "started_at", 0) or 0), reverse=True)

    def pick(group: list, keep: int) -> list:
        out, excess = [], len(group) - max(0, keep)
        for w in group:
            if excess <= 0:
                break
            j = w.job.id
            if j in _FROZEN_CAPPED:
                continue                                 # served its time; counts, cannot be picked
            if getattr(w, "proc", None) is None and j not in _FROZEN:
                continue                                 # work inside nuarr itself: nothing to freeze
            out.append(j)
            excess -= 1
        return out
    if lim:
        got = pick(rows, lim)
    else:                                                # 'half': each lane at half its count
        by: dict = {}
        for w in rows:
            by.setdefault(getattr(w, "pool", "") or "encode", []).append(w)
        got = []
        for pool, group in by.items():
            try:
                got += pick(group, _capacity_now(pool))
            except Exception:                            # noqa: BLE001
                pass
    why = (f"auto priority stepped down to {name} ({words})"
           + (f" because {cause}" if cause else ""))
    return got, why


def _freeze_for_others() -> None:
    try:
        from . import autoprio
        lvl = int(autoprio.FREEZE.get("level") or 0)
        why = autoprio.FREEZE.get("why") or "other programs need the machine"
        cap = float(autoprio.FREEZE_CAP_S)
    except Exception:                                    # noqa: BLE001
        lvl, why, cap = 0, "", 300.0
    now = time.time()
    live = {}
    for w in list(RUNNING.values()):
        jid = getattr(getattr(w, "job", None), "id", "") or ""
        if jid:
            live[jid] = w
    cand = [w for j, w in live.items()
            if getattr(w, "proc", None) is not None or j in _FROZEN]
    cand.sort(key=lambda w: float(getattr(w, "started_at", 0) or 0), reverse=True)
    n = len(cand) if lvl >= 2 else ((len(cand) + 1) // 2 if lvl == 1 else 0)
    # job id -> (kind, why): the load freeze first, then the cap freeze
    want = {w.job.id: ("load", why) for w in cand[:n]}
    cap_ids, cap_why = _cap_targets(live)
    for j in cap_ids:
        want.setdefault(j, ("cap", cap_why))
    if not lvl and not cap_ids:
        _FROZEN_CAPPED.clear()
    for jid in list(_FROZEN):
        if jid in want:
            _FROZEN_KIND[jid] = want[jid][0]             # load -> cap when the load calms but the tier holds
        limit = CAP_FREEZE_MAX_S if _FROZEN_KIND.get(jid) == "cap" else cap
        capped = now - _FROZEN[jid][0] > limit
        if jid in want and not capped:
            continue
        if capped:
            _FROZEN_CAPPED.add(jid)
        _thaw(jid, now, capped, live)
    for jid, (kind, jwhy) in want.items():
        if jid in _FROZEN or jid in _FROZEN_CAPPED:
            continue
        w = live[jid]
        proc = getattr(w, "proc", None)
        try:
            root = psutil.Process(proc.pid)
            tree = [root] + root.children(recursive=True)
        except Exception:                                # noqa: BLE001
            continue
        pids = []
        for t in tree:
            try:
                t.suspend()
                pids.append(t.pid)
            except Exception:                            # noqa: BLE001
                pass
        if pids:
            _FROZEN[jid] = (now, pids)
            _FROZEN_KIND[jid] = kind
            w.paused_for_others = True
            joblog.log(f"paused - {jwhy}", "info", jid)
    _FROZEN_CAPPED.intersection_update(live)


def _thaw_all() -> None:
    """Never leave a frozen process behind when nuarr exits."""
    for jid in list(_FROZEN):
        for pid in _FROZEN.pop(jid, (0, []))[1]:
            try:
                psutil.Process(pid).resume()
            except Exception:                            # noqa: BLE001
                pass


import atexit as _atexit                                 # noqa: E402
_atexit.register(_thaw_all)


def frozen_jobs() -> dict:
    return {j: v[0] for j, v in _FROZEN.items()}


def frozen_by_kind() -> dict:
    """{"load": n, "cap": n} - how many jobs each freeze holds now."""
    out = {"load": 0, "cap": 0}
    for j in _FROZEN:
        out[_FROZEN_KIND.get(j, "load")] = out.get(_FROZEN_KIND.get(j, "load"), 0) + 1
    return out


def _buffer_hold_read() -> tuple[bool, str]:
    """The hold as last computed - no refresh, safe on the event loop."""
    try:
        from . import gate as _g
        on, why, _left = _g.global_hold()
        return bool(on), why
    except Exception:                                    # noqa: BLE001
        return False, ""


def _buffer_hold_on() -> tuple[bool, str]:
    """Is the buffering hold on - and keep its clock ticking while jobs run.

    The hold's state machine only advances inside check_plex(), which the
    dispatcher asks for while the queue has depth and the dashboard asks for
    while someone is looking. With running jobs, an empty queue and no
    browser open, nothing would ask - so a hold could neither begin nor end.
    This runs on the I/O watch's thread every tick; the check is cached at
    ~2 s and the session list behind it at 1.5 s, so it costs nothing extra.
    """
    try:
        from . import gate as _g
        if RUNNING:
            _g._cached("plex", _g.check_plex)
        on, why, _left = _g.global_hold()
        return bool(on), why
    except Exception:                                    # noqa: BLE001
        return False, ""


def suspended_jobs() -> dict:
    return dict(_SUSPENDED)


async def io_priority_watch() -> None:
    """Keep disk priority in step with who is competing for which spindle."""
    from . import gate
    while True:
        playing = False
        try:
            # KEEP THE RATES HONEST WITHOUT A BROWSER.
            #
            # sample_io() was only ever called from the snapshot the dashboard
            # polls, so with nothing open the figures froze at their last
            # value - and gate._our_bps_by_key() subtracts them from each
            # disk's measured throughput to decide what is NOT nuarr's load.
            # A stale 400 MB/s there would mask real external activity and stop
            # the busy check firing on that spindle, on exactly the unattended
            # server where nobody would notice. This loop already runs every
            # 1-5 s whatever else is happening.
            for w in list(RUNNING.values()):
                try:
                    w.sample_io()
                except Exception:
                    pass
            # A viewer demotes only the spindle they are on...
            watched = set()
            live: set = set()
            nxt: set = set()
            if get_toggle_safe("gate.plex_io_throttle") and gate.plex_playing():
                playing = True
                # ...AND ONLY IF THAT VIEWER STILL NEEDS THE SPINDLE.
                #
                # This was the last place still asking the old binary question:
                # "is anybody playing off this disk", full stop. Every other
                # mechanism learned to ask how MUCH buffer they have - the copy
                # ramp goes to full speed at VIEWER_FULL_SPEED_MULT, the gate
                # releases a parked transcode on the same line - but the I/O
                # demotion kept demoting on presence alone. So a viewer sitting
                # on four minutes against a thirty-second floor, who could not
                # be made to stutter by anything nuarr did, still pinned every
                # job on their spindle to Very Low I/O for the whole film.
                #
                # Same line as the ramp, deliberately: one threshold, so a job
                # cannot be told it is at full speed and be running at idle
                # priority at the same time.
                live = {d for d in _plex_disks_safe() if _viewer_needs_disk(d)}
                # ...plus the one the NEXT episode is on, so a rollover finds
                # it already yielded rather than racing to catch up. See
                # gate.plex_next_disks().
                try:
                    nxt = set(gate.plex_next_disks()) - live
                except Exception:
                    nxt = set()
                live = live | nxt
            now = time.time()
            for d in live:
                _IO_SEEN[d] = now
                if d not in nxt:
                    _IO_WHY[d] = "viewer"
                else:
                    _IO_WHY.setdefault(d, "next")
            # STICKY. A disk stays in the set for IO_HOLD_S after the last time
            # a viewer was on it, so the gap between two episodes never reads
            # as "nobody is watching".
            for d, t in list(_IO_SEEN.items()):
                if now - t > IO_HOLD_S:
                    _IO_SEEN.pop(d, None)
                    _IO_WHY.pop(d, None)
            watched = set(_IO_SEEN)
            # ...and so does anything ELSE that owns a spindle. This used to
            # ask DrivePool whether it was balancing and, if so, demote every
            # job on every disk. Two things were wrong with that: it only knew
            # about one product, and it was indiscriminate — a balance touching
            # three disks slowed jobs on the other nine for nobody's benefit.
            # Measuring instead covers a backup, a parity check, a rebuild or a
            # copy, and demotes exactly the spindles under pressure.
            busy = set()
            try:
                busy = set(gate.busy_disks())
            except Exception:
                pass
            # A VIEWER YIELDS THE DISK. OTHER ACTIVITY SHARES IT.
            #
            # Both used to demote to Very Low I/O, and on this box Very Low
            # under a sustained load does not share - it starves. Measured:
            # two passthroughs on NU-DRIVE-0, demoted because a balancer was
            # pushing 103 MB/s through the same spindle, read at 441 KB/s -
            # the copy could never reach the 85% hand-off, and sixty-six
            # files queued behind it for as long as the balance ran. That is
            # the right trade for a viewer, whose stutter is the worst thing
            # nuarr can cause. It is the wrong trade for a balance or a
            # backup, which merely slows a little if nuarr competes at normal
            # priority - and DrivePool will finish either way. So only the
            # viewer's disks are demoted; the busy ones are steered around by
            # the dispatcher (which already prefers quiet spindles) and, when
            # they are all that is left, worked at normal priority.
            yielded = set(watched)                  # viewers, live and held
            watched |= busy                         # for the reason text

            want = bool(yielded)
            # NAME THE REASONS SEPARATELY. They are all "yield the disk", but
            # they answer different questions when you are reading the log
            # afterwards trying to work out why a job ran slowly - and "a
            # viewer is on NU-DRIVE-7" would be a lie about a disk nobody has
            # touched for a minute.
            if watched:
                now_on = (live - nxt) & watched
                held = watched - live - busy
                bits = []
                if now_on:
                    bits.append(f"a viewer is on {', '.join(sorted(now_on))}")
                if nxt & watched:
                    bits.append(f"next episode is on {', '.join(sorted(nxt & watched))}")
                if held:
                    bits.append(f"still yielding {', '.join(sorted(held))}")
                if busy - yielded:
                    bits.append(f"other activity is on "
                                f"{', '.join(sorted(busy - yielded))} - "
                                f"jobs there run at normal priority and share")
                reason = "; ".join(bits)
            else:
                reason = ""
            # Re-apply while ON even if the state has not flipped: jobs start
            # and finish constantly, and a worker that began after the throttle
            # engaged would otherwise run at full priority against the viewer.
            # It also has to re-run when the WATCHED SET changes - moving to the
            # next episode can move the viewer to a different spindle.
            # SUSPEND, not just deprioritise, when a viewer is running dry.
            #
            # Very Low I/O priority makes nuarr's reads yield per request; it
            # does not stop them being issued, and a 4-worker encode pulling
            # from the same spindle still costs seeks the viewer has to queue
            # behind. Below viewer_pause_lead_s the honest move is to stop the
            # process outright and give the disk back, then resume when the
            # buffer recovers - a suspended ffmpeg costs nothing but RAM.
            try:
                await asyncio.to_thread(_suspend_for_viewers)
            except Exception:                            # noqa: BLE001
                pass
            # ...AND FOR OTHER PROGRAMS, when auto priority says so.
            try:
                await asyncio.to_thread(_freeze_for_others)
            except Exception:                            # noqa: BLE001
                pass

            changed = (IO_THROTTLED["on"] != want
                       or IO_THROTTLED.get("disks") != sorted(watched))
            if want or changed:
                n = await asyncio.to_thread(_set_io_priority, yielded, False)
                IO_THROTTLED["procs"] = n
                if changed:
                    IO_THROTTLED.update(on=want, disks=sorted(watched),
                                        reason=reason, changed_at=time.time())
                    joblog.log(
                        (f"disk priority lowered on {n} job(s) — {reason}"
                         if want else "disk priority restored — nothing is "
                                      "competing for the pool"),
                        "debug")
            # ASKED EVERY CYCLE, because the case that must not be missed
            # is DrivePool left demoted after the reason for it has gone.
            await asyncio.to_thread(_drivepool_yield, watched, False,
                                    live, nxt)
        except Exception as e:
            playing = False
            joblog.log(f"io priority: {type(e).__name__}: {e}", "debug")
        # Fast while somebody is watching OR while a disk is still inside its
        # hold - the hold has to expire promptly once it is genuinely over, or
        # the throttle would linger a whole idle tick past its own deadline.
        await asyncio.sleep(IO_FAST_S if (playing or _IO_SEEN) else IO_IDLE_S)


def get_toggle_safe(key: str) -> bool:
    from . import gate
    try:
        return gate.get_toggle(key)
    except Exception:
        return True


def _plex_disks_safe() -> set:
    from . import gate
    try:
        return gate.plex_disks()
    except Exception:
        return set()


def _disk_load_safe() -> dict:
    """Never let a counter problem break the 2 s poll the whole UI rides on."""
    from . import gate
    try:
        return gate.disk_report()
    except Exception as e:
        return {"disks": [], "error": f"{type(e).__name__}: {e}"}


def _plex_disk_detail_safe() -> dict:
    from . import gate
    try:
        return gate.plex_disk_detail()
    except Exception:
        return {}


async def start() -> None:
    global _pump_task
    if _pump_task is None or _pump_task.done():
        # BEFORE requeuing anything: kill encoders orphaned by the previous
        # process. recover_interrupted() is about to put those exact jobs back
        # in the queue, and if their old ffmpeg is still holding the source
        # file, every one of them will just defer on the lock check.
        try:
            await asyncio.to_thread(reap_orphan_encoders)
        except Exception as e:
            joblog.log(f"orphan reaper failed (continuing): "
                       f"{type(e).__name__}: {e}", "warn")
        n = recover_interrupted()
        if n:
            joblog.log(f"requeued {n} job(s) interrupted by a restart", "warn")
        # The queue as it stands obeys the fresh-file rule, not just what is
        # queued from here on. See lift_fresh.
        try:
            lifted = lift_fresh()
            if lifted:
                joblog.log(f"[order] moved {lifted} queued job(s) on eligible "
                           f"files ahead of the backlog", "info")
        except Exception:                                    # noqa: BLE001
            pass
        RECOVERED.clear()
        RECOVERY.update(state="pending", note="")
        _pump_task = asyncio.create_task(_recover_then_pump())


# ----------------------------------------------------------------- run -----
async def _orig_lang(file_id: int | None) -> str:
    r"""The language this title was made in, for the audio policy.

    Stored value first, one small arr request if we have never seen the title,
    and "" on any failure - which rules.decide() reads as "unknown" and answers
    by falling back to the old folder-based logic. A metadata lookup must never
    be able to stop a file being processed.
    """
    if not file_id:
        return ""
    try:
        from . import origlang
        return await origlang.for_file(int(file_id))
    except Exception as e:
        joblog.log(f"original-language lookup failed, using the older audio "
                   f"rules for this file: {type(e).__name__}", "debug")
        return ""


async def _run(job: Job, pool: str) -> None:
    # the dispatcher already placed this worker in RUNNING so the pool count is
    # correct the instant the job is claimed
    w = RUNNING.get(job.id) or Worker(job=job, pool=pool, started_at=time.time())
    RUNNING[job.id] = w
    joblog.banner(job.id, f"START [{pool}] {job.title}")
    joblog.log(f"source: {job.path}", "debug", job.id)

    try:
        # Only transcodes exist now; the PowerShell handler kinds were removed
        # with their subsystem. A stale handler job left in the queue from
        # before that is caught below and retired, so it can never sit at the
        # head of the queue forever.
        if not os.path.exists(job.path):
            # A SOURCE THAT VANISHED IS NOT A FAILURE.
            #
            # Between enqueue and dispatch the arr can upgrade the file, rename
            # it, or DrivePool can move it - all normal operation, and all leave
            # this path pointing at nothing. Raising here recorded a hard
            # "failed" job whose entire error text was a file path, which then
            # sat in the panel forever looking like a real fault. Two of the
            # seven failures on this box were exactly that, and both files had
            # in fact been upgraded and processed successfully minutes later.
            #
            # Report it as skipped and say why. The scan and the missing-healer
            # already own deciding what the file's real state is.
            joblog.log(f"source is gone - the arr has replaced or moved it "
                       f"since this job was queued: {job.path}", "warn", job.id)
            # And the instruction that pointed at it goes too, or the feeder
            # hands the same dead file back every top-up - see the docstring.
            _forget_queue_row(job)
            _finish(job, "skipped", 0, 0,
                    note="the file is not there - the arr replaced or moved "
                         "it after this job was queued")
            return

        # IS ANYONE USING THIS FILE RIGHT NOW?
        # The hold timer is a blunt guess - 30 hours of quiet does not prove a
        # file is free, and 30 hours of waiting on a file nobody has touched is
        # wasted. An actual lock check is the real answer: if Plex is streaming
        # it or the OCR hook has it open, defer and let something else run.
        # `needs_file` used to guard this: the pool-wide handlers took no file
        # at all, so locking a path they never opened was meaningless. Every
        # remaining job kind works on one file, so the path itself is the only
        # condition left.
        if job.path:
            if await asyncio.to_thread(fileops.is_locked, job.path):
                who = await asyncio.to_thread(fileops.who_locks, job.path)
                whom = ", ".join(who) if who else "another process"
                joblog.log(f"deferred - file is in use by {whom}", "warn", job.id)
                _defer(job, f"in use by {whom}")
                return

        # THE FIRST OF TWO DISPATCH SITES. Patching only the other one made
        # every sub_ocr job fail with "unknown handler 'sub_ocr'" - it never
        # reached the native branch because this one caught it first. Both are
        # guarded now; a third would be a reason to collapse them.
        # SUBTITLES ARE SETTLED HERE TOO, AND BEFORE THE PROBE. The whole
        # instruction was decided from the facts table before this job existed
        # (see subplan) and the worker re-reads the live container itself, so
        # an ffprobe at this point would be a subprocess whose answer nothing
        # reads. Guarded at BOTH dispatch sites for the reason the comment
        # below sub_ocr gives.
        if job.kind == "subs":
            await _subs_job(w)
            return

        # AND AUDIO FOR THE SAME REASON, ALSO BEFORE THE PROBE. The whole
        # instruction was decided from the audio_lang table before this job
        # existed (see audplan) and the worker re-reads the live container
        # itself, so an ffprobe here would be a subprocess whose answer nothing
        # reads.
        if job.kind == "audio":
            await _audio_job(w)
            return

        if job.kind == "decode":
            await _decode_job(w)
            return

        if job.kind in ("listen", "subread"):
            await _reader_job(w)
            return

        if job.kind == "submake":
            await _submake_job(w)
            return

        if job.kind == "subtiming":
            await _subtiming_job(w)
            return

        if job.kind == "verify":
            await _verify_job(w)
            return

        if job.kind == "qwen":
            await _qwen_job(w)
            return

        if job.kind == "sub_ocr":
            data = await probe(job.path)
            if not data:
                joblog.log("could not probe the file", "error", job.id)
                _finish(job, "failed", 0, 0, "probe returned nothing")
                return
            # Duration feeds the batch throughput figures. This dispatch site
            # skipped it, so every subocr finish reported media_s=0, the rate
            # sample bailed at zero, the pool never earned a rate - and the
            # header said "measuring throughput..." with 1,458 files done.
            w.duration = float((data.get("format") or {}).get("duration") or 0)
            await _sub_ocr(w, data)
            return

        if job.kind != "transcode":
            # A JOB FROM BEFORE THE HANDLERS WERE REMOVED. Retired rather than
            # failed: nothing is wrong with the file, the kind of work simply
            # no longer exists. Failing it would put it in the Errors tile and
            # invite someone to retry something that cannot run.
            _retire_handler_job(job)
            return

        # _claim already carried the disk over; only look it up if it did not
        # (a job resumed from an older row, say).
        if not w.disk:
            try:
                with cursor() as cur:
                    r = cur.execute("SELECT pool_disk FROM files WHERE id=?",
                                    (job.file_id,)).fetchone()
                w.disk = (r["pool_disk"] if r else "") or ""
            except Exception:
                w.disk = ""

        w.set_stage("probing")
        data = await probe(job.path)
        if not data:
            raise RuntimeError("ffprobe returned nothing")
        await asyncio.to_thread(cache_probe, job.file_id, data)
        w.duration = float((data.get("format") or {}).get("duration") or 0)
        joblog.log(f"probe ok: {len(data.get('streams', []))} streams, "
                   f"{w.duration/60:.1f} min", "ok", job.id)

        # A PLAN FOR BYTES THAT NO LONGER EXIST MUST NOT RUN.
        #
        # The plan is decided at enqueue and persisted, and a queued job can
        # wait hours. In that window an arr upgrade can land a DIFFERENT file
        # at the SAME path - the vanished-source check above never fires, and
        # the stored plan's track indices, burn target and audio ops all
        # describe the old release. Executing it against the new bytes maps
        # the wrong tracks at best. The fresh probe is already in hand, so a
        # size mismatch simply throws the stale plan away and re-decides.
        try:
            _cur_size = os.path.getsize(job.path)
        except OSError:
            _cur_size = 0
        _plan_size = int(getattr(job.plan, "src_size", 0) or 0) \
            if job.plan is not None else 0
        if job.plan is not None and _plan_size and _cur_size != _plan_size:
            joblog.log(f"source changed since this job was queued "
                       f"({_plan_size/2**20:.0f} MB -> {_cur_size/2**20:.0f} MB"
                       f" - an arr upgrade, most likely); discarding the "
                       f"stored plan and re-deciding from the live probe",
                       "warn", job.id)
            job.plan = None

        # MARKED "DON'T ENCODE" AFTER THIS WAS QUEUED: the stored plan predates
        # the mark, so it goes and the file is planned again without the encode.
        try:
            from . import noencode as _ne
            if job.plan is not None and job.plan.encode and _ne.has(job.file_id):
                joblog.log("this file is marked Don't encode - dropping the queued encode "
                           "and planning again", "warn", job.id)
                job.plan = None
        except Exception:                                        # noqa: BLE001
            pass

        if job.plan is None:
            # rules.is_anime, not a second hand-rolled test - see its docstring.
            anime = rules.is_anime(job.path, job.title or "")
            job.plan = rules.decide(data, anime=anime,
                                    filename=os.path.basename(job.path),
                                    size_bytes=os.path.getsize(job.path),
                                    orig_lang=await _orig_lang(job.file_id),
                                    library=_library_of(job.file_id),
                                    file_id=job.file_id)
        joblog.log("PIPELINE: probe -> plan -> encode -> commit -> "
                   "arr refresh -> rename", "info", job.id)

        # WHAT THE ORDER CHECK SAYS NOW, not only when this was queued.
        #
        # precedence.ready() is asked once, at enqueue, against the facts as
        # they stood then - and a fact can arrive afterwards. A file whose
        # audio languages are read AFTER its rewrite is queued owes the
        # listener an answer that the plan has already been built without,
        # and the only sign of it was a grey LISTEN bubble sitting beside a
        # running rewrite. Erik spotted exactly that: "the listen bubble
        # doesn't get processed yet it finishes".
        #
        # Not a reason to abandon a job that is already under way - the work
        # is right for the facts that exist, and every one of the 39,871
        # finished files in this library has been listened to eventually. It
        # IS a reason to leave a record, so the next one can be explained
        # from the transcript instead of guessed at from a bubble.
        try:
            from . import precedence as _pre
            _owed = _pre.owed_before(job.file_id, "transcode")
            if _owed:
                joblog.log(f"the {_owed} check still owes this file an answer "
                           f"- it was not owed when this rewrite was queued, "
                           f"so the plan is built without it", "warn", job.id)
        except Exception:                                        # noqa: BLE001
            pass

        # The pre-encode repair stage is gone with the PowerShell handlers it
        # ran. Its purpose - fix the source before planning from it - is now
        # served by the rules themselves: a broken container or an unplayable
        # track is a reason to rebuild, planned from what ffprobe actually
        # reports rather than patched beforehand by a separate script.
        if False:
            changed = await _run_inline_handlers(job, data)
            if changed:
                joblog.log("re-probing - a handler modified the file", "info", job.id)
                data = await probe(job.path) or data
                await asyncio.to_thread(cache_probe, job.file_id, data)
                anime = "\\Anime" in job.path
                job.plan = rules.decide(data, anime=anime,
                                        filename=os.path.basename(job.path),
                                        size_bytes=os.path.getsize(job.path))

        # BACKFILL FACTS THE STORED PLAN PREDATES.
        #
        # A plan is persisted as JSON at enqueue and replayed here, so a job
        # queued before a field existed arrives without it. sub_codecs is
        # exactly that case: jobs already in the queue had no record of which
        # subtitles were mov_text, so build_ffmpeg fell back to `copy` and they
        # failed against Matroska all over again - the fix appeared not to work
        # when it was simply not present in those rows.
        #
        # The live probe is right here and knows the answer, so fill it in
        # rather than making the fix depend on when a job happened to be
        # queued.
        try:
            if job.plan is not None and not getattr(job.plan, "sub_codecs", None):
                job.plan.sub_codecs = [
                    (s.get("codec_name") or "").lower()
                    for s in (data.get("streams") or [])
                    if s.get("codec_type") == "subtitle"]
        except Exception:
            pass

        joblog.log_plan(job.id, job.plan)

        # Subtitle OCR is NATIVE, not a script, because it rewrites the file.
        # Everything below this line - the Plex gate, the paced commit, the
        # DrivePool-aware replace, the deferred-commit retry - exists to make
        # rewriting a library file safe, and 9.95 TB of remuxing has no
        # business going round it. Checked before the handler branch so it can
        # never fall through to the shell-out path.
        if job.kind == "subs":
            await _subs_job(w)
            return

        if job.kind == "audio":
            await _audio_job(w)
            return

        if job.kind == "decode":
            await _decode_job(w)
            return

        if job.kind in ("listen", "subread"):
            await _reader_job(w)
            return

        if job.kind == "submake":
            await _submake_job(w)
            return

        if job.kind == "subtiming":
            await _subtiming_job(w)
            return

        if job.kind == "verify":
            await _verify_job(w)
            return

        if job.kind == "qwen":
            await _qwen_job(w)
            return

        if job.kind == "sub_ocr":
            await _sub_ocr(w, data)
            return

        # see _retire_handler_job - the PowerShell kinds no longer exist
        if job.kind != "transcode":
            _retire_handler_job(job)
            return

        if job.plan.skip_reason or not job.plan.needed:
            why = job.plan.skip_reason or "it already matches the rules"
            joblog.log(f"nothing to do - file left untouched ({why})",
                       "ok", job.id)
            _finish(job, "skipped", 0, 0, note=f"nothing to do - {why}")
            return

        await _transcode(w, data)

    except asyncio.CancelledError:
        joblog.log("cancelled", "warn", job.id)
        _finish(job, "cancelled", 0, 0)
    except Exception as e:
        joblog.log(f"FAILED: {type(e).__name__}: {e}", "error", job.id)
        _finish(job, "failed", 0, 0, str(e))
    finally:
        # Clear this job's scratch files - a cancel or crash used to leave a
        # part-written file on E:, which is how Tdarr accumulated 150 GB.
        # EXCEPT when a commit was deferred: that output is finished work being
        # held for retry, and purging it here would undo the whole point.
        deferred = False
        try:
            from . import commitqueue
            deferred = any(job.id == r["job_id"]
                           for r in commitqueue.stats()["rows"])
        except Exception:
            pass
        if not deferred:
            _purge_job_cache(job.id)
        el = time.time() - w.started_at
        joblog.banner(job.id, f"END   {job.title}  ({el:.0f}s)", "info")
        RUNNING.pop(job.id, None)
        joblog.release(job.id)


async def _current_path(job: Job) -> str | None:
    """Where does the arr say this file lives right now?

    Returns None if it cannot be determined, in which case the caller keeps the
    path it already has - a failed lookup must never redirect a commit.
    """
    from .arr import shared_client

    # Every step here was on the event loop: a SQLite read, an httpx client
    # construction (which builds an SSL context), and an existence check on the
    # pool. This runs once per commit, so with twelve workers it fired
    # constantly - py-spy caught the loop parked in it.
    def _row():
        with cursor() as cur:
            return cur.execute(
                "SELECT arr_name, arr_file_id FROM files WHERE id=?",
                (job.file_id,)).fetchone()

    row = await asyncio.to_thread(_row)
    if not row or not row["arr_name"] or not row["arr_file_id"]:
        return None
    cfg = next((c for c in SETTINGS.arrs if c.name == row["arr_name"]), None)
    if not cfg:
        return None
    # Shared and not closed - see arr.shared_client.
    client = shared_client(cfg)
    try:
        rec = await client.file_record(row["arr_file_id"])
        path = (rec or {}).get("path")
        # Only trust it if the file is actually there. If the arr is mid-rename
        # it can report a path that does not exist yet, and committing to that
        # would create a stray file.
        if not path:
            return None
        return path if await asyncio.to_thread(os.path.exists, path) else None
    except Exception as e:
        joblog.log(f"could not re-check the path with {cfg.name}: {e}",
                   "debug", job.id)
        return None


# HOW FAR THE BUFFER MUST CLIMB BACK before the disk is handed to nuarr again,
# as a multiple of the pause floor. One threshold for both directions is what
# made this flap: a viewer sitting at the floor crosses it several times a
# minute on measurement noise alone. Worse, the feedback loop is positive -
# pausing the encode is *what makes the buffer recover*, so the moment it ticks
# one second over the line nuarr resumes, the disk gets busy, and it falls
# straight back under. Resuming at 1.5x means the buffer has to have genuinely
# recovered, not merely touched the line.
VIEWER_RESUME_MULT = 1.5
# ...AND IT MUST STAY THERE. A single good sample is noise; two polls' worth of
# sustained recovery is a trend.
VIEWER_RECOVER_S = 20.0
# ...AND NOT BEFORE THIS. A floor is a floor, but a viewer who just ran dry is
# about to want a lot of disk, and a pause that lasts four seconds costs the
# spin-up without buying the buffer. Once stopped, stay stopped for a bit.
VIEWER_MIN_HOLD_S = 45.0

# per-disk pause state: disk -> {"since": t, "ok_since": t|None}
# Presence in this dict IS the paused state; absence is running.
_STARVE: dict[str, dict] = {}


def _disk_starving(disk: str, floor: float, now: float) -> bool:
    r"""Should nuarr keep off this spindle right now? Hysteretic and sticky.

    Two thresholds, not one. Falling below `floor` stops work; only climbing
    back to `floor * VIEWER_RESUME_MULT` starts it again, and even then only
    after the recovery has held for VIEWER_RECOVER_S and the pause has lasted
    at least VIEWER_MIN_HOLD_S. The gap between the two lines is what stops
    the oscillation - inside it the answer is simply "whatever it was".

    UNMEASURED IS NOT STARVING. gate.viewer_lead() answers None when nobody is
    watching that spindle or the lead could not be read, and reading None as
    zero would pause the queue every time Plex went quiet or a measurement
    slipped - the failure that looks exactly like nuarr having stopped working.
    A viewer who stops watching entirely releases the disk immediately; there
    is no one left to protect and no reason to serve out the hold.
    """
    from . import gate as _g
    lead = _g.viewer_lead(disk)
    st = _STARVE.get(disk)

    if lead is None:                       # nobody there, or unreadable
        _STARVE.pop(disk, None)
        return False

    if st is None:                         # running - does it need to stop?
        if lead < floor:
            _STARVE[disk] = {"since": now, "ok_since": None}
            return True
        return False

    # paused - every clause below is a reason to stay that way
    if lead < floor * VIEWER_RESUME_MULT:
        st["ok_since"] = None              # back under; recovery clock resets
        return True
    if st["ok_since"] is None:
        st["ok_since"] = now
    if now - st["since"] < VIEWER_MIN_HOLD_S:
        return True
    if now - st["ok_since"] < VIEWER_RECOVER_S:
        return True
    _STARVE.pop(disk, None)                # recovered, held, and served its time
    return False


def _viewer_starving(disks) -> bool:
    r"""Is any viewer on these spindles short of buffer?

    The threshold is a floor, not a target: above it nuarr still throttles to
    a quarter speed on a viewer's disk, it just does not stop. Below it, the
    disk is handed back entirely until the buffer recovers - see
    _disk_starving for what "recovers" has to mean before work resumes.
    """
    try:
        base = float(workers.get().viewer_pause_lead_s)
    except Exception:                                    # noqa: BLE001
        base = 0.0
    if base <= 0:
        _STARVE.clear()                                  # feature switched off
        return False
    now = time.time()
    hit = False
    try:
        from . import gate as _g
        for d in disks:
            # THE FLOOR IS PER DISK NOW, because it is per session: a stream
            # buffered to the end publishes none at all, a 4K remux publishes
            # a larger one than an SD episode, and a transcode's is capped
            # under Plex's own throttle buffer. Absent means nothing on that
            # spindle needs protecting.
            floor = _g.viewer_floor(d)
            if not floor or floor <= 0:
                _STARVE.pop(d, None)
                continue
            # not short-circuited: every disk's state machine needs the tick,
            # or a disk that is only ever asked about alongside a starving one
            # never advances its own recovery clock
            if _disk_starving(d, floor, now):
                hit = True
    except Exception:                                    # noqa: BLE001
        pass
    return hit


def starving_disks() -> dict:
    r"""What is paused, since when, and what it is waiting for - for the UI."""
    try:
        from . import gate as _g
        floors = _g.viewer_floors()
    except Exception:                                    # noqa: BLE001
        floors = {}
    now = time.time()
    out = {}
    for d, st in list(_STARVE.items()):
        floor = float(floors.get(d) or 0.0)
        held = now - st["since"]
        ok = st.get("ok_since")
        out[d] = {
            "since": st["since"],
            "held_s": round(held, 1),
            "resume_at_s": round(floor * VIEWER_RESUME_MULT, 1),
            # seconds still to serve on the two clocks, whichever bites last
            "hold_left_s": round(max(0.0, VIEWER_MIN_HOLD_S - held), 1),
            "recover_left_s": (None if ok is None
                               else round(max(0.0, VIEWER_RECOVER_S - (now - ok)), 1)),
        }
    return out


# AT THIS MULTIPLE OF THE FLOOR, STOP THROTTLING ALTOGETHER.
#
# Quarter speed was applied to anyone with a viewer on their spindle, flat,
# regardless of how far ahead that viewer was - so a stream sitting on 187s
# against a 46s floor was slowed exactly as hard as one on 47s. The second is
# a minute from trouble; the first could not stutter if nuarr tried.
VIEWER_FULL_SPEED_MULT = 3.0
# The hardest throttle, applied at the floor itself: sleep 3x the time the
# chunk took, i.e. roughly quarter speed.
VIEWER_THROTTLE_MAX = 3.0


def _viewer_needs_disk(d: str) -> bool:
    r"""Is the viewer on this spindle close enough to still need it yielded?

    The same test viewer_pace applies per disk, split out so the I/O-priority
    loop can ask it about ONE spindle without computing a pace it does not use.
    Unmeasured keeps the old caution: a viewer nuarr cannot cost is a viewer it
    does not get to gamble with.
    """
    try:
        from . import gate as _g
        if _g.viewer_done(d):
            return False              # has the rest of the file already
        fl, ld = _g.viewer_floor(d), _g.viewer_lead(d)
        if not fl or fl <= 0 or ld is None:
            return True
        return ld < fl * VIEWER_FULL_SPEED_MULT
    except Exception:                                    # noqa: BLE001
        return True


def viewer_pace(disks) -> float:
    r"""How hard to throttle a copy touching `disks`. -1 pauses, 0 is full speed.

    A RAMP, NOT A SWITCH - and deliberately continuous, because the last thing
    this code learned the hard way is that a threshold with work on one side
    and rest on the other oscillates. There is no state here to flip: as the
    buffer drains the sleep grows smoothly, and the loop settles at whatever
    speed keeps the viewer level instead of hunting between two extremes.

        lead >= 3x floor   full speed, nothing to protect against
        lead == 1x floor   quarter speed
        lead <  1x floor   paused (handled by _viewer_starving)
    """
    if _viewer_starving(disks):
        return -1.0
    try:
        from . import gate as _g
        worst = None
        for d in disks:
            if _g.viewer_done(d):
                continue          # everyone here has the rest of their file
            fl, ld = _g.viewer_floor(d), _g.viewer_lead(d)
            if not fl or fl <= 0 or ld is None:
                # A viewer nuarr cannot cost: keep the old caution rather than
                # inventing headroom that has not been measured.
                worst = 1.0 if worst is None else min(worst, 1.0)
                continue
            r = ld / fl
            worst = r if worst is None else min(worst, r)
        if worst is None:
            return 0.0            # nobody left to protect on these spindles
        if worst >= VIEWER_FULL_SPEED_MULT:
            return 0.0
        span = VIEWER_FULL_SPEED_MULT - 1.0
        frac = max(0.0, (VIEWER_FULL_SPEED_MULT - worst) / span)
        return round(VIEWER_THROTTLE_MAX * min(1.0, frac), 2)
    except Exception:                                    # noqa: BLE001
        return VIEWER_THROTTLE_MAX


def disk_pace(w) -> float:
    r"""The one number a copy consults per chunk: -1 pause, 0 full, up to 3.

    Two ramps, combined by taking the harder of the two:
      viewer_pace  - how thin a viewer's buffer is on the spindles touched
      gate.load_pace - how hard anyone else is using them (DrivePool, a
                       backup, a scan), measured from the disk counters
    A pause from either pauses. The reason is kept on the worker so the card
    and the log can say which it was.
    """
    dest = getattr(w, "dest_disk", "") or ""
    src_disk = getattr(w, "disk", "") or ""
    mine = ({dest, src_disk} - {""})
    fv, fl, why_v, why_l = 0.0, 0.0, "", ""
    try:
        if get_toggle_safe("gate.plex_io_throttle"):
            watched = _plex_disks_safe()
            hit = mine & watched if watched else set()
            if hit:
                fv = viewer_pace(hit)
                why_v = ("a viewer is short of buffer on " if fv < 0 else "a viewer is on ") + ", ".join(sorted(hit))
                # THE COPY BACK FROM THE CACHE WAITS, IT DOES NOT SHARE.
                # Slowing to a quarter is the right answer for a read on
                # a viewer's spindle; a commit WRITING gigabytes onto the
                # disk they are watching from, while their buffer is still
                # short of the full-speed line, is not something to do
                # slowly - it is something to do later. The pause is
                # capped by fileops.PAUSE_CAP_S like every other.
                if 0 < fv and dest and dest in hit:
                    fv = -1.0
                    why_v = (f"a viewer on {dest} is not yet at full-speed "
                             f"buffer - the commit waits")
    except Exception:                                    # noqa: BLE001
        fv = 0.0
    try:
        from . import gate as _g
        fl, why_l = _g.load_pace(mine)
    except Exception:                                    # noqa: BLE001
        fl = 0.0
    w.paused_for_viewer = (fv < 0)
    w.paused_for_load = (fl < 0)
    if fv < 0 or fl < 0:
        f = -1.0
    else:
        f = max(fv, fl)
    w.pace_why = (why_v if (fv < 0 or (fv >= fl and fv > 0)) else why_l) if f else ""
    w.pace_factor = f
    return f


def _commit_pace(w: Worker):
    r"""Shared throttle for any commit that copies a library file.

    Lifted out of _transcode so subtitle OCR gets the identical behaviour
    rather than a second, subtly different copy of it. The destination disk is
    unknown when the copy starts - DrivePool decides placement - so this is
    re-evaluated live per chunk rather than fixed up front.
    """
    def pace():
        try:
            return disk_pace(w)
        except Exception:
            return 0.0
    return pace


# COMMITS MADE OUTSIDE THE QUEUE, while they copy. The gate reads their copy
# rate here the way it reads a worker's, so a hardsub mark landing on a
# viewer's disk is nuarr's own I/O and not "somebody else's".
OUTSIDE_COMMITS: dict[int, object] = {}


def outside_commit(path: str, system: str = "") -> dict:
    r"""on_stage + pace for a safe_replace that has no Worker behind it.

    hardsub, subdupe, submake and subtiming each committed a full container
    copy over a library file at full speed, with no viewer check and no load
    check - the one copy in the system the throttle did not govern. This
    gives them the identical behaviour the queue's commits have, through the
    same two callbacks: `fileops.safe_replace(path, tmp, **outside_commit(path))`.
    """
    import types
    ns = types.SimpleNamespace(disk="", dest_disk="", commit_phase="", commit_total=0,
                               commit_bytes=0, commit_bps=0.0, _cm_at=0.0, _cm_bytes=0,
                               pace_factor=0.0, pace_why="", paused_for_viewer=False,
                               paused_for_load=False, system=system, path=path,
                               at=time.time())
    try:
        from . import scanner as _sc
        ns.disk = _sc.disk_of(path) or ""
    except Exception:                                        # noqa: BLE001
        pass
    key = id(ns)
    OUTSIDE_COMMITS[key] = ns
    stage = _commit_stage_cb(ns)

    def _on_stage(phase, staged, copied, total):
        stage(phase, staged, copied, total)
        if phase == "verifying":
            OUTSIDE_COMMITS.pop(key, None)

    def _pace():
        try:
            return disk_pace(ns)
        except Exception:                                    # noqa: BLE001
            return 0.0
    # a same-volume commit never calls on_stage: anything two hours old is gone
    for k, o in list(OUTSIDE_COMMITS.items()):
        if time.time() - float(getattr(o, "at", 0) or 0) > 7200:
            OUTSIDE_COMMITS.pop(k, None)
    return {"on_stage": _on_stage, "pace": _pace}


def paced_disks() -> set[str]:
    r"""Spindles that currently have a copy on them the ramp can actually slow.

    A THROTTLE IS ONLY A FACT WHEN THERE IS WORK TO SLOW. The session card
    computed a percentage from the buffer level alone and printed it whenever
    the buffer was under the full-speed line - including on a spindle where
    nuarr had nothing running, and including where the only nuarr work was an
    encode, which this ramp does not govern at all (encodes are stopped and
    started outright by _suspend_for_viewers). "nuarr at 44% speed" was a
    statement about a mechanism that was not in play.

    Only the commit copy is paced, so only a worker in its commit phase counts.
    """
    out: set[str] = set()
    try:
        if not get_toggle_safe("gate.plex_io_throttle"):
            return out
        for w in list(RUNNING.values()):
            if not getattr(w, "commit_phase", ""):
                continue        # not copying yet; nothing is being held back
            for d in (getattr(w, "dest_disk", ""), getattr(w, "disk", "")):
                if d:
                    out.add(d)
    except Exception:                                    # noqa: BLE001
        return set()
    return out


def _commit_stage_cb(w: Worker):
    """The progress callback every commit hands to safe_replace.

    Shared for the same reason as _commit_pace: _sub_ocr grew its own
    single-argument version, safe_replace calls with four - so every call
    raised TypeError into a swallow, and subocr commits showed no phase, no
    destination disk and no copy progress while the transcode next to them
    showed all three. One callback, used by both, cannot drift like that.

    Resolving the destination HERE is the point: the staging file is already
    at its final pool location, so DrivePool has picked the spindle before the
    first byte is copied.
    """
    def _on_stage(phase: str, staged_path: str, copied: int, total: int) -> None:
        w.commit_phase = phase
        if total:
            w.commit_total = total
        if phase == "copying":
            now_t = time.time()
            w.commit_bytes = copied
            if w._cm_at and now_t > w._cm_at:
                inst = (copied - w._cm_bytes) / (now_t - w._cm_at)
                w.commit_bps = 0.3 * inst + 0.7 * (w.commit_bps or inst)
            w._cm_bytes, w._cm_at = copied, now_t
        if not w.dest_disk and staged_path:
            try:
                from . import scanner as _sc
                w.dest_disk = _sc.disk_of(staged_path) or ""
            except Exception:
                pass
    return _on_stage


async def _subs_job(w: Worker) -> None:
    r"""Carry out one file's subtitle instruction, inside a job.

    WHY IT IS A JOB AND NOT A BACKGROUND SWEEP ANY MORE. It used to be both:
    the sidecar work, the duplicate work and the marking each ran on their own
    schedule off to one side, so "what is nuarr doing" had two answers
    depending on which page you were looking at. A subtitle rewrite is a full
    container copy committed over a library file - exactly what the queue, the
    gate, the spindle rule and the commit path exist for - so it belongs in
    them rather than beside them.

    THE INSTRUCTION IS NOT RE-DECIDED HERE. subplan wrote it, subqueue holds
    it, and this runs it; the worker re-reads the live container to join the
    plan's ordinals to mkvmerge's own numbers, and abandons the job rather
    than guessing if the file has changed since. What the queue shows you
    before it starts is what runs.
    """
    from . import subqueue
    job = w.job
    w.set_stage("subtitles")
    before = os.path.getsize(job.path) if os.path.exists(job.path) else 0
    if not getattr(w, "disk", ""):
        try:
            with cursor() as cur:
                r = cur.execute("SELECT pool_disk FROM files WHERE id=?",
                                (job.file_id,)).fetchone()
            w.disk = (r["pool_disk"] if r else "") or ""
        except Exception:                                # noqa: BLE001
            w.disk = ""

    row = await asyncio.to_thread(subqueue.row_for, int(job.file_id))
    if not row:
        joblog.log("nothing left to do to this file's subtitles", "ok", job.id)
        _finish(job, "skipped", 0, 0,
                note="the instruction was already carried out")
        return

    # THE CARD GETS WHAT A PASSTHROUGH CARD GETS. Its three figures were all
    # dashes: no size, because nothing set src_bytes; no read or write rate,
    # because nothing told the worker which process to measure; and one stage
    # word for the whole job however many different things it was doing. All
    # three are knowable and none of them were being said.
    w.src_bytes = before

    class _Pid:
        """Just enough of a process for Worker._sample_io to count its bytes."""
        __slots__ = ("pid",)

        def __init__(self, pid):
            self.pid = pid

    def _prog(pct):
        try:
            w.progress = max(0.0, min(1.0, float(pct) / 100.0))
        except (TypeError, ValueError):
            pass
    # The reporter doubles as the handle the rewrite hangs its own reporting
    # on - see subqueue.do_one, which reads .task off it to join the shared
    # ledger. There is no ledger entry here: the job IS the entry.
    _prog.task = None
    _prog.on_pid = lambda pid: setattr(w, "proc", _Pid(pid))
    _prog.on_stage = lambda name: w.set_stage(str(name)[:60])

    w.sub_steps = list((row.get("plan") or {}).get("steps") or [])
    w.sub_why = list((row.get("plan") or {}).get("why") or [])
    w.sub_summary = row.get("why") or ""
    for a in w.sub_steps:
        joblog.log(f"will {a}", "info", job.id)
    res = await in_work(subqueue.do_one, row, _prog, False)
    w.proc = None
    after = os.path.getsize(job.path) if os.path.exists(job.path) else 0
    w.out_bytes = after
    await asyncio.to_thread(subqueue.note_result, int(job.file_id), res)
    if res.get("ok"):
        joblog.log(row.get("why") or "subtitles settled", "ok", job.id)
        _finish(job, "done", before, after,
                note=(row.get("why") or "subtitles settled")[:300])
    else:
        why = str(res.get("why") or "the instruction could not be carried out")
        joblog.log(f"FAILED: {why}", "error", job.id)
        _finish(job, "failed", before, after, why[:400])


async def _audio_job(w: Worker) -> None:
    r"""Correct one file's audio language tags, inside a job.

    WHY IT IS A JOB. Not because it is expensive - it is the cheapest thing
    nuarr does to a library file - but because "what is nuarr doing to my
    files" should have one answer. The audio page used to run its own pass on
    its own schedule, so a tag being corrected appeared nowhere the transcodes
    appeared, and a file could be picked up by both at once. It goes through
    the queue, the gate and the spindle rules now, like everything else.

    THE INSTRUCTION IS NOT RE-DECIDED HERE. audplan wrote it, audqueue holds
    it, and this runs it. What the queue shows you before it starts is what
    runs.
    """
    from . import audqueue
    job = w.job
    w.set_stage("audio languages")
    before = os.path.getsize(job.path) if os.path.exists(job.path) else 0
    if not getattr(w, "disk", ""):
        try:
            with cursor() as cur:
                r = cur.execute("SELECT pool_disk FROM files WHERE id=?",
                                (job.file_id,)).fetchone()
            w.disk = (r["pool_disk"] if r else "") or ""
        except Exception:                                # noqa: BLE001
            w.disk = ""

    row = await asyncio.to_thread(audqueue.row_for, int(job.file_id))
    if not row:
        joblog.log("nothing left to correct on this file's audio tracks",
                   "ok", job.id)
        _finish(job, "skipped", 0, 0,
                note="the instruction was already carried out")
        return

    # THE CARD GETS WHAT A PASSTHROUGH CARD GETS - the same three figures, for
    # the reason the subtitle path gives. There is no size change to report
    # here (a header edit leaves the file the length it was, give or take the
    # padding), and that is itself worth showing rather than leaving blank.
    w.src_bytes = before

    def _prog(pct):
        try:
            w.progress = max(0.0, min(1.0, float(pct) / 100.0))
        except (TypeError, ValueError):
            pass
    _prog.task = None
    _prog.on_pid = lambda pid: None
    _prog.on_stage = lambda name: w.set_stage(str(name)[:60])

    w.sub_steps = list((row.get("plan") or {}).get("steps") or [])
    w.sub_why = list((row.get("plan") or {}).get("why") or [])
    w.sub_summary = row.get("why") or ""
    for a in w.sub_steps:
        joblog.log(f"will {a}", "info", job.id)
    res = await in_work(audqueue.do_one, row, _prog, False)
    after = os.path.getsize(job.path) if os.path.exists(job.path) else 0
    w.out_bytes = after
    await asyncio.to_thread(audqueue.note_result, int(job.file_id), res)
    if res.get("ok"):
        # The steps and their reasons, as the card already shows them. Several
        # tracks on one file become several clauses rather than one vague word.
        _st = list((row.get("plan") or {}).get("steps") or [])
        _wy = list((row.get("plan") or {}).get("why") or [])
        _wy += [""] * max(0, len(_st) - len(_wy))
        _did = " \u00b7 ".join(
            (str(a) + (f" \u2014 {w}" if w else ""))
            for a, w in zip(_st, _wy) if a)
        _note = _did or row.get("why") or "audio languages settled"
        joblog.log(_note, "ok", job.id)
        _finish(job, "done", before, after, note=_note[:300])
    else:
        why = str(res.get("why") or "the instruction could not be carried out")
        joblog.log(f"FAILED: {why}", "error", job.id)
        _finish(job, "failed", before, after, why[:400])


async def _decode_job(w: Worker) -> None:
    r"""Decode both ends of one file to nowhere, inside a job.

    WHY IT IS A JOB. The check used to run on the shared idle runner - a second
    scheduler beside the queue, with a second idea of what the box could spare
    - and Erik asked for it under the main queue, spread across disks that are
    not busy. Here the dispatcher does that for it, the same way it does for a
    transcode: it prefers the quietest spindle, refuses a viewer's, and never
    starts a second heavy read on a disk that already has one.

    NOTHING IS WRITTEN TO THE FILE. The only output is a verdict row, and a
    corrupt one goes to the remedy, where "file/corrupt" is one of the four
    findings auto mode may act on - which is why the decoder's word is not
    trusted until it matches the fatal list in integrity.py.
    """
    from . import integrity
    job = w.job
    w.set_stage("decoding")
    before = os.path.getsize(job.path) if os.path.exists(job.path) else 0
    w.src_bytes = before
    def _facts():
        d, dur = "", 0.0
        try:
            with cursor() as cur:
                r = cur.execute("SELECT pool_disk, duration FROM files WHERE id=?",
                                (job.file_id,)).fetchone()
            d = (r["pool_disk"] if r else "") or ""
            dur = float((r["duration"] if r else 0) or 0)
        except Exception:                                # noqa: BLE001
            pass
        return d, dur
    _d, dur = await asyncio.to_thread(_facts)
    if not getattr(w, "disk", ""):
        w.disk = _d

    class _Pid:
        __slots__ = ("pid",)

        def __init__(self, pid):
            self.pid = pid

    def _on_pid(pid):
        w.proc = _Pid(pid)

    def _on_stage(name, pct):
        w.set_stage(str(name)[:60])
        try:
            w.progress = max(0.0, min(1.0, float(pct) / 100.0))
        except (TypeError, ValueError):
            pass

    # THE CARD SAYS WHICH PASS, because the feeder worked it out and wrote it
    # into the plan. The hardcoded pair below is the fallback for a job queued
    # before this existed, or by hand.
    _plan = {}
    try:
        with cursor() as cur:
            _pr = cur.execute("SELECT plan_json FROM jobs WHERE job_id=?",
                              (job.id,)).fetchone()
        _plan = json.loads((_pr["plan_json"] if _pr else "") or "{}") or {}
    except Exception:                                    # noqa: BLE001
        _plan = {}
    _acts = _plan.get("actions") or []
    if _acts:
        w.sub_steps = [a.get("what") or "" for a in _acts]
        w.sub_why = [a.get("why") or "" for a in _acts]
    else:
        # FROM THE SAME FUNCTION THAT DECIDES THE WINDOWS, so the card
        # cannot list two when the check reads five.
        _wins = integrity.windows(dur)
        w.sub_steps = [f"decode {lbl} to null" for _ss, _sec, lbl in _wins]
        w.sub_why = [integrity.window_why(lbl) for _ss, _sec, lbl in _wins]
    _plbl = str(_plan.get("pass_label") or "")
    w.sub_summary = (f"{_plbl} · does it actually decode?" if _plbl
                     else "does it actually decode?")
    res = await integrity.job_one(
        {"file_id": job.file_id, "path": job.path, "duration": dur},
        on_pid=_on_pid, on_stage=_on_stage)
    w.proc = None
    w.progress = 1.0
    if res.get("skipped"):
        _finish(job, "skipped", 0, 0, note=res.get("why") or "not on disk")
        return
    if res.get("ok"):
        v = res.get("verdict") or ""
        # THREE VERDICTS, THREE WORDS. "CORRUPT - ..." was printed for
        # everything that was not OK, which would have called a file nuarr
        # simply has no decoder for a broken one. And an OK verdict whose
        # ffmpeg exited badly no longer gets to claim it decoded cleanly -
        # see integrity.test_one, which now reports that instead of dropping
        # the return code on the floor.
        word = ("CORRUPT - " + (res.get("detail") or "")
                if v == integrity.CORRUPT else
                "cannot be read - " + (res.get("detail") or "")
                if v == integrity.UNREADABLE else
                "decodes cleanly at both ends" if res.get("clean", True)
                else (res.get("detail") or "the decode did not end cleanly"))
        # AND THE RECORD SAYS WHICH PASS IT WAS. Two checks of one file are
        # two different questions - can this be read at all, and is what nuarr
        # wrote still readable - and the history said "decode" both times.
        if _plbl:
            word = f"{_plbl} · {word}"
            if _plan.get("after") and _plan.get("pass") == 2:
                word += f" after {_plan['after']}"
        joblog.log(word,
                   "ok" if v == integrity.OK and res.get("clean", True)
                   else "warn" if v == integrity.UNREADABLE else "error",
                   job.id)
        _finish(job, "done", before, before, note=word[:300])
    else:
        why = str(res.get("why") or "no verdict")
        joblog.log(f"no verdict: {why}", "warn", job.id)
        # A DECODE THAT NEVER FINISHED IS NOT A VERDICT, so this is not a
        # failure of the file - the row stays untested and the feeder offers
        # it again another day.
        _finish(job, "skipped", before, before, note=f"no verdict - {why}"[:300])


async def _submake_job(w: Worker) -> None:
    r"""One file through the Subtitle maker, inside a job.

    The maker used to run its own queue beside this one, and the two met on
    the same file (Beerus S01E03: a make across an encode and its rename).
    As a job it is one more thing the queue schedules: never on a file
    another worker has, held by precedence until the file's facts and its
    transcode are done, staggered with the rest, shown on the same card.
    The GPU lane is still claimed, because the second opinion and the
    restyle run outside the queue and share the card with it."""
    from . import submake, heavy
    from . import gpubudget as _gb
    job = w.job
    if submake.paused():
        _defer(job, "the Subtitle maker is paused")
        return
    got, holder = heavy.claim(submake.LANE, ttl=4 * 3600)
    if not got:
        _defer(job, f"{holder} has the GPU lane")
        return
    before = os.path.getsize(job.path) if os.path.exists(job.path) else 0
    try:
        ok, why = await asyncio.to_thread(_gb.make_room, _gb.COST_GB["submake"], "submake", 300)
        if not ok:
            _defer(job, f"GPU memory - {why}")
            return
        if not getattr(w, "disk", ""):
            try:
                with cursor() as cur:
                    r = cur.execute("SELECT pool_disk FROM files WHERE id=?",
                                    (job.file_id,)).fetchone()
                w.disk = (r["pool_disk"] if r else "") or ""
            except Exception:                                # noqa: BLE001
                w.disk = ""
        try:
            with cursor() as cur:
                r = cur.execute("SELECT plan_json FROM jobs WHERE job_id=?", (job.id,)).fetchone()
            plan = json.loads((r["plan_json"] if r else "") or "{}")
        except Exception:                                    # noqa: BLE001
            plan = {}
        w.set_stage("starting")
        res = await submake.make_job(w, int(job.file_id), bool(plan.get("overwrite")),
                                     str(plan.get("by") or "you"), bool(plan.get("dub")),
                                     bool(plan.get("retime")))
    finally:
        heavy.release(submake.LANE)
        from . import nugpu
        nugpu.done("submake")
    after = os.path.getsize(job.path) if os.path.exists(job.path) else before
    why = str(res.get("why") or "")[:200]
    if res.get("retry"):
        # MADE, NOT YET INSIDE. The baton waits in subs-pending; this job
        # goes back on the queue (backing off to ten minutes) and the next
        # pass only embeds. Six tries - over an hour - and it is left to the
        # Pending panel: a transcode carries it in, or Collect does.
        if _DEFERS.get(job.id, 0) < 6:
            _defer(job, why)
            # TO THE FRONT, NOT THE BACK. _defer adds 5 to the priority each
            # time, which is right for a job that would cost the lane minutes
            # again - and exactly wrong here: the subtitles are MADE, what is
            # owed is a few seconds of putting them in, and it was waiting
            # behind a hundred full makes (a day of GPU) to try.
            try:
                with cursor() as cur:
                    cur.execute("UPDATE jobs SET priority=1 WHERE job_id=?", (job.id,))
            except Exception:                                    # noqa: BLE001
                pass
            return
        _finish(job, "failed", before, after,
                why + " - left in subs-pending for the next rewrite of the file, or Collect")
        return
    if res.get("ok"):
        _finish(job, "done", before, after, note=why)
    elif res.get("skipped"):
        _finish(job, "skipped", before, after, note=why)
    else:
        _finish(job, "failed", before, after, why or "the Subtitle maker failed")


async def _verify_job(w: Worker) -> None:
    r"""The second opinion on one unsure board row, inside a job.

    It ran beside the queue on its own tick; as a pool it is fed at the
    Subtitle AI page's pace, newest files first, one at a time on the heavy
    lane, and the fresh-file follow-up puts a just-landed file's row at the
    front instead of running it inline. The row is read from the board as
    it is now; a row no longer unsure is a skip, not a failure."""
    from . import subverify, heavy
    from . import gpubudget as _gb
    job = w.job
    if subverify.paused():
        _defer(job, "the second opinion is paused")
        return
    if subverify.mode() == "off":
        _finish(job, "skipped", 0, 0, note="the second opinion is switched off")
        return
    try:
        with cursor() as cur:
            r = cur.execute("SELECT plan_json FROM jobs WHERE job_id=?", (job.id,)).fetchone()
        plan = json.loads((r["plan_json"] if r else "") or "{}")
    except Exception:                                        # noqa: BLE001
        plan = {}
    got, holder = heavy.claim(subverify.LANE, ttl=1800)
    if not got:
        _defer(job, f"{holder} has the GPU lane")
        return
    res: dict = {}
    try:
        ok, why = await asyncio.to_thread(_gb.make_room, subverify.room_gb(plan.get("source")), "verify", 300)
        if not ok:
            _defer(job, f"GPU memory - {why}")
            return
        w.sub_summary = "the second opinion: Whisper, Qwen and the screen reader vote"
        w.set_stage("starting")
        try:
            res = await asyncio.to_thread(subverify.verify_job, w, int(job.file_id),
                                          str(plan.get("source") or ""))
        except Exception as e:                               # noqa: BLE001
            _finish(job, "failed", 0, 0, f"{type(e).__name__}: {e}"[:200])
            return
    finally:
        heavy.release(subverify.LANE)
    if res.get("none"):
        _finish(job, "skipped", 0, 0, note="the board is no longer unsure about it")
    else:
        _finish(job, "done", 0, 0,
                note=f"{res.get('kind') or res.get('verdict') or 'undecided'} "
                     f"({int(res.get('confidence') or 0)}%) - {res.get('action') or ''}"[:200])
    if plan.get("fresh"):
        try:
            from . import subneed as _sn
            asyncio.get_running_loop().create_task(_sn.fresh_followup(int(job.file_id), job.id, after_verify=True))
        except Exception:                                    # noqa: BLE001
            pass


async def _qwen_job(w: Worker) -> None:
    r"""One batch of the Qwen judge, inside a job. The job carries the first
    pending file's name; the run reads every pending picture and track."""
    from . import qwenjudge
    job = w.job
    if qwenjudge.paused():
        _defer(job, "the Qwen judge is paused")
        return
    try:
        with cursor() as cur:
            r = cur.execute("SELECT plan_json FROM jobs WHERE job_id=?", (job.id,)).fetchone()
        plan = json.loads((r["plan_json"] if r else "") or "{}")
    except Exception:                                        # noqa: BLE001
        plan = {}
    w.sub_summary = plan.get("summary") or "the Qwen judge over the pending pictures and tracks"
    w.set_stage("starting")
    try:
        res = await qwenjudge.run_job(w)
    except Exception as e:                                   # noqa: BLE001
        _finish(job, "failed", 0, 0, f"{type(e).__name__}: {e}"[:200])
        return
    if str(res).startswith("waiting"):
        _defer(job, str(res))
        return
    _finish(job, "done", 0, 0, note=str(res)[:200])


async def _subtiming_job(w: Worker) -> None:
    r"""One file's subtitle timing check, inside a job.

    The timing fixer ran beside the queue with its own tick and worker
    count; as a pool it is fed at the hourly pace from the Subtitles page,
    widened on the Concurrency page, and gets the queue's disk budget, start
    stagger, holds and precedence (after the rewrite, after the subtitle
    fixes) like everything else. subtiming.check_one does the work and
    keeps its own table; the Worker's card follows it."""
    from . import subtiming
    job = w.job
    if subtiming.paused():
        _defer(job, "subtitle timing is paused")
        return
    if subtiming.mode() == "off":
        _finish(job, "skipped", 0, 0, note="subtitle timing is switched off")
        return
    before = os.path.getsize(job.path) if os.path.exists(job.path) else 0
    w.src_bytes = before
    if not getattr(w, "disk", ""):
        try:
            with cursor() as cur:
                r = cur.execute("SELECT pool_disk FROM files WHERE id=?",
                                (job.file_id,)).fetchone()
            w.disk = (r["pool_disk"] if r else "") or ""
        except Exception:                                    # noqa: BLE001
            w.disk = ""
    try:
        with cursor() as cur:
            r = cur.execute("SELECT plan_json FROM jobs WHERE job_id=?", (job.id,)).fetchone()
        plan = json.loads((r["plan_json"] if r else "") or "{}")
    except Exception:                                        # noqa: BLE001
        plan = {}
    w.sub_summary = "subtitle timing against the speech"
    w.set_stage("listening for speech")
    act = bool(plan.get("act")) if "act" in plan else None
    try:
        res = await asyncio.to_thread(subtiming.check_job, w, int(job.file_id), act)
    except Exception as e:                                   # noqa: BLE001
        _finish(job, "failed", before, before, f"{type(e).__name__}: {e}"[:200])
        return
    after = os.path.getsize(job.path) if os.path.exists(job.path) else before
    verdict, action, note = res.get("verdict") or "", res.get("action") or "", res.get("note") or ""
    if verdict == "failed":
        _finish(job, "failed", before, after, note or "the measurement failed")
    elif verdict == "skipped" or action.startswith("not "):
        _finish(job, "skipped", before, after, note=action)
    else:
        _finish(job, "done", before, after, note=f"{verdict} - {action}")


async def _reader_job(w: Worker) -> None:
    r"""One reader's measurement of one file, inside a job.

    listen: every unheard track in the file through Whisper; subread: one
    picture sample or one track read. See readers.py for why each is the unit
    it is. The plan the feeder wrote carries what the worker needs, so nothing
    is re-queried here; the worker reports stage and progress to its own card
    and the reader modules keep their tables exactly as before.
    """
    from . import readers
    job = w.job
    w.set_stage("listening" if job.kind == "listen" else "reading")
    before = os.path.getsize(job.path) if os.path.exists(job.path) else 0
    w.src_bytes = before
    if not getattr(w, "disk", ""):
        try:
            with cursor() as cur:
                r = cur.execute("SELECT pool_disk FROM files WHERE id=?",
                                (job.file_id,)).fetchone()
            w.disk = (r["pool_disk"] if r else "") or ""
        except Exception:                                # noqa: BLE001
            w.disk = ""
    # THE FEEDER'S PLAN, READ BACK AS IT WAS WRITTEN. _claim parses plan_json
    # through rules.plan_from_dict for the transcode shape; these plans are a
    # different shape, so the row is read again here rather than trusting
    # what that parse made of it.
    try:
        with cursor() as cur:
            r = cur.execute("SELECT plan_json FROM jobs WHERE job_id=?",
                            (job.id,)).fetchone()
        plan = json.loads((r["plan_json"] if r else "") or "{}")
    except Exception:                                    # noqa: BLE001
        plan = {}

    def _on_stage(name, pct):
        w.set_stage(str(name)[:60])
        try:
            w.progress = max(0.0, min(1.0, float(pct) / 100.0))
        except (TypeError, ValueError):
            pass

    w.sub_steps = [a.get("what") or "" for a in (plan.get("actions") or [])]
    w.sub_why = [a.get("why") or "" for a in (plan.get("actions") or [])]
    w.sub_summary = plan.get("summary") or ""
    if not os.path.exists(job.path):
        _finish(job, "skipped", 0, 0, note="not on disk")
        return
    try:
        if job.kind == "listen":
            # THE PLAN IS RE-JUDGED HERE, not taken on trust. It may have
            # been written before the probe filled in what languages this
            # file carries - see readers.replan_listen. It can only shrink.
            _tr, _sp = readers.replan_listen(
                int(job.file_id), list(plan.get("tracks") or []),
                list(plan.get("spare") or []))
            if len(_tr) != len(plan.get("tracks") or []):
                _n = len(_tr)
                _g = sum(1 for t in _tr if not t.get("tagged"))
                w.sub_summary = (
                    f"listen to {_n} track{'s' if _n != 1 else ''}"
                    + (f" - {_g} with no tag" if _g else "")
                    + (f", {len(_sp)} left for the rewrite to delete"
                       if _sp else ""))
                w.sub_steps = [
                    (f"listen to track {t['track'] + 1}"
                     + (" and write the tag it has none of" if not t.get("tagged")
                        else f" and check the tag ({t['tagged']})"))
                    for t in _tr]
                w.sub_why = ["five 30-second windows through Whisper's "
                             "language identifier; the confident windows "
                             "have to agree"] * len(_tr)
            res = await in_work(
                readers.listen_one, int(job.file_id), job.path,
                _tr, bool(plan.get("jumped")), _on_stage, _sp)
        else:
            res = await in_work(
                readers.subread_one, str(plan.get("subread") or "picture"),
                dict(plan.get("row") or {"file_id": job.file_id,
                                         "path": job.path}), _on_stage)
    except Exception as e:                               # noqa: BLE001
        res = {"ok": False, "why": f"{type(e).__name__}: {e}"[:200]}
    w.progress = 1.0
    if res.get("ok"):
        joblog.log(res.get("why") or "read", "ok", job.id)
        _finish(job, "done", before, before,
                note=(res.get("why") or "read")[:300])
    else:
        why = str(res.get("why") or "could not read it")
        joblog.log(f"no reading: {why}", "warn", job.id)
        # A READING THAT DID NOT HAPPEN IS NOT A FAULT OF THE FILE. The row
        # stays unread and the feeder offers it again another day.
        _finish(job, "skipped", before, before, note=f"no reading - {why}"[:300])


async def _sub_ocr(w: Worker, probe_data: dict) -> None:
    r"""OCR image subtitles to SRT and mux them in, through the commit path.

    subocr produces a NEW file and returns it; the replace happens here, using
    the same paced, DrivePool-aware, retry-on-lock machinery as a transcode.
    That split is the point: the module that knows about subtitles knows
    nothing about when it is safe to touch the pool, and vice versa.
    """
    from . import subocr

    job = w.job
    os.makedirs(SETTINGS.cache_dir, exist_ok=True)
    w.set_stage("ocr")
    if not w.duration:            # belt for whichever dispatch path got here
        try:
            w.duration = float((probe_data.get("format") or {})
                               .get("duration") or 0)
        except (TypeError, ValueError):
            pass
    size_before = os.path.getsize(job.path) if os.path.exists(job.path) else 0
    # Report the source spindle the way a transcode does, so this appears in
    # the disk panel and counts toward the per-disk contention rules instead of
    # looking like work happening nowhere. Same lookup the transcode path uses;
    # the early dispatch site can reach here before that code runs.
    if not getattr(w, "disk", ""):
        try:
            with cursor() as cur:
                r = cur.execute("SELECT pool_disk FROM files WHERE id=?",
                                (job.file_id,)).fetchone()
            w.disk = (r["pool_disk"] if r else "") or ""
        except Exception:
            w.disk = ""

    # subocr runs on a worker thread, so progress arrives off the loop. Setting
    # the plain attributes is safe (set_stage already defers its own DB write);
    # what must NOT happen here is any awaiting or DB work from that thread.
    def _prog(frac: float, stage: str):
        w.progress = frac
        if stage:
            w.set_stage(stage)

    # ALREADY-PREPARED SUBTITLES FIRST. If a previous handoff produced SRTs
    # and the transcode they were meant for skipped, was cancelled, or was
    # dequeued, this job is the safety net: it embeds the prepared tracks
    # without paying the OCR again.
    pend = subocr.pending_for(job.file_id, SETTINGS.cache_dir)
    if pend:
        w.set_stage("muxing prepared subtitles")
        joblog.log(f"found {len(pend)} previously prepared subtitle track(s) "
                   f"- embedding without re-running the OCR", "info", job.id)

        def _mux_pend():
            import tempfile
            wk = tempfile.mkdtemp(prefix="subocr_", dir=SETTINGS.cache_dir)
            o = os.path.join(wk, "out.mkv")
            subocr.embed(job.path,
                         [(p["srt"], p.get("name") or "English")
                          for p in pend], o,
                         drop_image_covered=bool(subocr._s(
                             "subocr_remove_image", False,
                             _library_of_file(job.file_id))))
            return wk, o
        try:
            wk, o = await asyncio.to_thread(_mux_pend)
            res = {"ok": True, "out": o, "work": wk, "tracks": len(pend),
                   "notes": []}
        except Exception as e:
            _finish(job, "failed", 0, 0,
                    f"embed of prepared subtitles failed: {e}")
            return
    else:
        # OCR FIRST, MUX LATER - and only if nobody else is going to rewrite
        # this file anyway. A transcode already produces a new file, so it can
        # carry the subtitles in for free; doing it here as well would rewrite
        # the same file twice for one outcome. Checked BEFORE the OCR so the
        # decision is made on the queue as it stands, not as it was several
        # minutes ago. The consume side lives in _transcode (search for
        # pending_for), and the pending-subs branch above is the safety net
        # for a transcode that never comes.
        handoff = False
        try:
            with cursor() as cur:
                handoff = bool(cur.execute(
                    "SELECT 1 FROM jobs WHERE file_id=? AND kind='transcode' "
                    "AND state IN ('queued','running','deferred') LIMIT 1",
                    (job.file_id,)).fetchone())
        except Exception:
            handoff = False

        if handoff:
            joblog.log("a transcode is already queued for this file - "
                       "preparing the subtitles for it to carry in, not "
                       "rewriting here", "info", job.id)
            res = await asyncio.to_thread(subocr.produce, job.path, probe_data,
                                          job.file_id, SETTINGS.cache_dir,
                                          _prog, _library_of_file(job.file_id))
            for n in res.get("notes", []):
                joblog.log(n, "info", job.id)
            if res.get("ok"):
                joblog.log(f"{res['tracks']} subtitle(s) prepared and waiting",
                           "ok", job.id)
                _finish(job, "done", 0, 0,
                        note=f"subtitle OCR: {res['tracks']} track(s) "
                             f"prepared for the queued transcode to carry in")
            else:
                joblog.log(f"nothing prepared: {res.get('why')}",
                           "warn", job.id)
                _finish(job, "skipped", 0, 0,
                        note=f"subtitle OCR skipped: {res.get('why')}"[:300])
            return

        # file_id LAST AND NOT OPTIONAL IN PRACTICE. run_one() defaults it to 0
        # so the CLI can call it on a loose path, but a job always knows which
        # row it is working on, and record_shape() writes nothing without it -
        # omit it here and every typeset verdict this run measures is thrown
        # away silently, which is exactly what happened the first time.
        res = await asyncio.to_thread(subocr.run_one, job.path, probe_data,
                                      SETTINGS.cache_dir, _prog, True,
                                      lambda p: setattr(w, "proc", p),
                                      _library_of_file(job.file_id),
                                      job.file_id)
        w.proc = None
    for n in res.get("notes", []):
        joblog.log(n, "info", job.id)
    if not res.get("ok"):
        # Not a failure worth alarming about: "no eligible track" and "the OCR
        # was too sparse to be dialogue" are both correct outcomes, and the
        # file is untouched either way.
        why = str(res.get("why") or "")
        # PERMANENT vs TRANSIENT decides whether a retry could ever help.
        # The pipeline is deterministic: the same bytes through the same OCR
        # produce the same verdict, so content-based rejections are marked
        # 'rejected' and never re-attempted. But a locked file, a timeout or a
        # tool crash says nothing about the content - marking those rejected
        # (as this originally did) permanently banned files whose only crime
        # was being open in Plex at the wrong moment.
        transient = any(t in why.lower() for t in
                        ("extraction failed", "timed out", "produced no srt",
                         "no usable python", "winerror", "sharing violation"))
        joblog.log(f"nothing embedded: {why}", "warn", job.id)
        # _finish FIRST: its skipped branch writes state_reason='no work
        # needed', which used to land AFTER the detailed reason below and
        # clobber it - every rejected file read "no work needed" in the drill
        # panel while the real reason sat only in the job log.
        _finish(job, "skipped", 0, 0,
                note=f"subtitle OCR skipped: {why}"[:300])
        if transient:
            joblog.log("transient cause - the file stays eligible for a "
                       "later subtitle pass", "info", job.id)
            return
        # REMEMBER content rejections. The cheap eligibility filter reads the
        # stored probe and cannot know the OCR will reject the result, so
        # without this the queue picks the same file every run and burns the
        # OCR again to reach the same answer. Observed on 'DC Showcase: Adam
        # Strange', chosen three times in a row.
        try:
            with cursor() as cur:
                cur.execute("UPDATE files SET subocr_state=?, state_reason=? "
                            "WHERE id=?",
                            ("rejected", f"subtitle OCR: {why}"[:400],
                             job.file_id))
        except Exception as e:
            joblog.log(f"could not record the skip: {type(e).__name__}: {e}",
                       "warn", job.id)
        return

    out = res["out"]
    size_after = os.path.getsize(out)
    joblog.log(f"embedded {res['tracks']} OCR subtitle track(s); "
               f"{size_before/2**20:.1f} MB -> {size_after/2**20:.1f} MB",
               "ok", job.id)

    w.progress = 0.92
    w.set_stage("committing")
    try:
        from . import scanner as _sc_stage
        w.stage_device = await asyncio.to_thread(_sc_stage.disk_of,
                                                 out) or ""
    except Exception:                                        # noqa: BLE001
        w.stage_device = ""
    r = await asyncio.to_thread(fileops.safe_replace, job.path, out,
                                on_stage=_commit_stage_cb(w),
                                pace=_commit_pace(w))
    w.commit_phase = ""
    if not r.ok:
        # Same reasoning as a transcode: the expensive half is done, so the
        # output is kept and the swap retried rather than thrown away into the
        # same lock it just hit.
        from . import commitqueue
        commitqueue.enqueue(job.id, job.file_id, job.path, out,
                            size_before, size_after, r.detail)
        _finish(job, "deferred", size_before, size_after,
                f"commit deferred: {r.detail}")
        return
    await asyncio.to_thread(_rm, out)
    # The .sup and .srt live in a temp dir beside the output. Left behind they
    # refill E: exactly the way abandoned cache files did.
    try:
        import shutil
        shutil.rmtree(res.get("work") or "", ignore_errors=True)
    except Exception:
        pass
    # Whether these subtitles were freshly OCR'd or picked up from the pending
    # area, they are IN the file now - the pending copies are spent.
    try:
        subocr.clear_pending(job.file_id, SETTINGS.cache_dir)
    except Exception:
        pass
    _finish(job, "done", size_before, size_after,
            note=f"subtitle OCR: {res['tracks']} PGS track(s) -> SRT, "
                 f"embedded first; image subs kept, demoted",
            event="subtitled")


# WHAT FFMPEG'S STDERR ACTUALLY MEANS. Its stream is three things braided
# together: the banner and stream maps (information), timestamp and buffer
# grumbles on a stream copy (warnings - the job still succeeds), and the
# lines that name a real fault. The old rule was "any line with the word
# invalid is an error", which made "Invalid DTS ... replacing by guess" the
# most common ERROR in the log on a day when nothing failed.
_FF_META = re.compile(r"^\s*[\w\-/ ]+?\s{2,}:\s")      # "title           : ..."
_FF_WARN = re.compile(
    r"invalid (dts|pts)|replacing by guess|non-monoton|increasing reorder buffer|"
    r"deprecated|guessed channel layout|timestamps are unset|queue input is backward|"
    r"past duration|application provided invalid|\bwarning\b", re.I)
# NOT AN ERROR, WHATEVER WORDS IT USES. ffmpeg cannot describe an attachment
# stream - a font, a cover image - because there is nothing to describe, and
# it says so once per attachment while probing. On a fansubbed file with
# twenty fonts that is twenty ERROR lines per probe, and they were every
# single ERROR in the log: 200-odd of them, none of them a fault, sitting on
# top of the one line that was. An error nobody can act on trains you to stop
# reading errors.
_FF_ATTACH = re.compile(r"could not find codec parameters for stream \d+ "
                        r"\(attachment", re.I)
_FF_ERR = re.compile(
    r"\berror\b|\bfailed\b|\bunable\b|could not|no such file|permission denied|"
    r"invalid data found|not supported|conversion failed|\bcannot\b|\bcorrupt|"
    r"decode block|invalid argument|error while decoding", re.I)


def _ffmpeg_level(line: str) -> str:
    # A metadata line is context whatever words the title happens to contain:
    # "title : Terrorist Bombing" was an ERROR under the substring rule.
    if _FF_META.match(line):
        return "debug"
    if _FF_ATTACH.search(line):
        return "debug"
    if _FF_WARN.search(line):
        return "warn"
    if _FF_ERR.search(line):
        return "error"
    return "debug"


# ------------------------------------------------ flags without a rewrite --
# 106.6 GB QUEUED TO FLIP SOME BITS.
#
# "fix track flags" is the label a plan gets when the only thing it changes is
# which subtitle track carries default and forced. Sixteen of them were sitting
# in the queue at once - Outlander, 7-8 GB apiece - every one about to copy a
# whole container through ffmpeg so that a handful of header bytes could come
# out different at the other end. Each one also had to wait for the viewer to
# stop watching that spindle, because a full read of an 8 GB file is exactly
# the thing the gate exists to hold back.
#
# mkvpropedit writes those bytes where they are. No copy, no cache, no commit,
# no second file on the pool - the same tool the subtitle-title and
# audio-language correctors have always used for the same kind of edit.
#
# THE TEST IS DELIBERATELY NARROW. Anything that changes what is IN the file -
# an encode, a dropped track, a burn, a DV strip, an audio conversion, an OCR
# handoff - is not this, and falls through to the path that rewrites. Only a
# plan whose entire effect is disposition bits on tracks that are all being
# kept qualifies.
def flags_only(plan, probe: dict) -> bool:
    """Is every change this plan makes a disposition bit?"""
    try:
        if getattr(plan, "encode", False):
            return False
        if getattr(plan, "burn_index", None) is not None:
            return False
        if getattr(plan, "strip_dv", False) or getattr(plan, "burn_image", False):
            return False
        # AN AUDIO OP THAT SAYS "copy" IS NOT WORK. Every kept track gets an
        # entry in audio_ops whether or not anything happens to it, so the
        # list being non-empty says nothing - Outlander S02E05 carries
        # [{'idx': 0, 'to': 'copy'}] and changes no audio at all. What counts
        # is an op that converts, downmixes or re-rates.
        for op in (getattr(plan, "audio_ops", None) or []):
            if str((op or {}).get("to") or "copy").lower() != "copy":
                return False
            if (op or {}).get("ch") or (op or {}).get("br"):
                return False
        if getattr(plan, "audio_lang_tags", None):
            return False
        streams = (probe or {}).get("streams") or []
        n_aud = len([x for x in streams if x.get("codec_type") == "audio"])
        n_sub = len([x for x in streams if x.get("codec_type") == "subtitle"])
        # Every track survives: nothing is being dropped, so nothing needs a
        # new container.
        if len(getattr(plan, "keep_audio", []) or []) != n_aud:
            return False
        if len(getattr(plan, "keep_subs", []) or []) != n_sub:
            return False
        # And there IS a flag change to make.
        return bool(getattr(plan, "clear_flags", None)
                    or getattr(plan, "default_sub", None) is not None
                    or getattr(plan, "forced_sub", None) is not None)
    except Exception:                                            # noqa: BLE001
        return False


def _flag_edits(plan, probe: dict) -> list:
    r"""mkvpropedit arguments for exactly the bits this plan wants changed.

    ONE-BASED AND PER TYPE. mkvpropedit addresses `s1`, `s2` ... within the
    subtitle tracks, which is the same ordinal the plan uses - one higher.
    Every kept subtitle is stated explicitly rather than left as it is, for the
    reason build_ffmpeg gives: a flag nobody asserts is a flag some muxer is
    free to invent.
    """
    args: list = []
    clear = set(getattr(plan, "clear_flags", None) or [])
    dflt = getattr(plan, "default_sub", None)
    forced = getattr(plan, "forced_sub", None)
    for n, i in enumerate(getattr(plan, "keep_subs", []) or [], start=1):
        if i in clear:
            d, f = "0", "0"
        elif i == forced:
            d, f = "1", "1"
        elif i == dflt:
            d, f = "1", "0"
        else:
            continue
        args += ["--edit", f"track:s{n}",
                 "--set", f"flag-default={d}",
                 "--set", f"flag-forced={f}"]
    return args


async def _flags_in_place(w: Worker, probe_data: dict) -> bool:
    """Set the flags with mkvpropedit. True if it did the whole job."""
    from . import fileops
    job = w.job
    edits = _flag_edits(job.plan, probe_data)
    if not edits:
        return False
    exe = str(getattr(SETTINGS, "mkvpropedit", "") or "")
    if not exe or not os.path.exists(exe):
        return False
    w.set_stage("flags")
    before = os.path.getsize(job.path) if os.path.exists(job.path) else 0
    if fileops.is_locked(job.path):
        return False
    t0 = time.time()
    try:
        r = await asyncio.to_thread(
            subprocess.run, [exe, job.path] + edits,
            **{"capture_output": True, "text": True, "timeout": 600,
               "creationflags": NO_WINDOW, "startupinfo": hidden_si()})
    except Exception as e:                                       # noqa: BLE001
        joblog.log(f"could not set the flags in place ({type(e).__name__}) - "
                   f"falling back to a rewrite", "warn", job.id)
        return False
    if r.returncode >= 2:
        joblog.log("mkvpropedit refused this file - falling back to a "
                   "rewrite: " + (r.stderr or r.stdout or "")[:200],
                   "warn", job.id)
        return False
    after = os.path.getsize(job.path) if os.path.exists(job.path) else 0
    w.progress = 1.0
    w.est_out_bytes = after or before
    joblog.log(f"set the track flags in place - {len(edits) // 5} track(s), "
               f"{time.time() - t0:.1f}s, nothing copied "
               f"({before / 1024 ** 3:.1f} GB left where it was)", "ok", job.id)

    # AND THEN THE WHOLE TAIL A COMMIT WOULD HAVE DONE. Skipping the rewrite
    # is not permission to skip the bookkeeping: the file on disk is different
    # now, so the probe, the size, the job's own outcome, Plex and the arrs all
    # have to be told exactly as they would be after a remux. The layout is
    # unchanged - only bits moved - so cache_probe keeps every reading that was
    # taken from this file rather than dropping them.
    try:
        data = await probe(job.path)
        if data:
            await asyncio.to_thread(cache_probe, job.file_id, data)
    except Exception:                                            # noqa: BLE001
        pass
    try:
        with cursor() as cur:
            cur.execute("UPDATE files SET size=?, mtime=?, updated_at=? "
                        " WHERE id=?",
                        (after, os.path.getmtime(job.path), time.time(),
                         job.file_id))
    except Exception:                                            # noqa: BLE001
        pass
    _finish(job, "done", before, after,
            note="set the track flags in place - nothing was copied",
            event="transcoded")
    w.set_stage("arr refresh / rename")
    await _post_commit(job)
    w.set_stage("done")
    return True


async def _transcode(w: Worker, probe_data: dict) -> None:
    job = w.job
    # NOTHING TO COPY IF NOTHING IS CHANGING BUT THE FLAGS.
    if (os.path.splitext(job.path)[1].lower() == ".mkv"
            and flags_only(job.plan, probe_data)):
        if await _flags_in_place(w, probe_data):
            return
    os.makedirs(SETTINGS.cache_dir, exist_ok=True)
    out = os.path.join(SETTINGS.cache_dir, f"{job.id}.mkv")
    size_before = os.path.getsize(job.path)
    w.src_bytes = size_before
    # Identity of the bytes this encode is about to read, checked again before
    # the commit. NTFS preserves mtime across a rename, so this pair survives
    # the arr renaming the file mid-encode (handled below) but changes the
    # moment an upgrade REPLACES it - which is the case that must not commit.
    try:
        _src_stamp = (size_before, os.path.getmtime(job.path))
    except OSError:
        _src_stamp = (size_before, 0.0)

    # SUBTITLE OCR RUNS ALONGSIDE THE ENCODE, not after it. If this file also
    # needs its PGS dialogue converted, produce the SRTs on a CPU thread while
    # ffmpeg owns the GPU and the disks - the two phases do not compete - and
    # the pickup below embeds them into the output before the single commit.
    # One pool rewrite carries both changes.
    #
    # This is what replaced the queued-handoff idea: enqueue() enforces one
    # job per file, so "a transcode and a sub_ocr both queued" cannot exist,
    # and a handoff keyed on that state was dead on arrival. Running the OCR
    # inside the transcode needs no queue coordination at all.
    _sub_task = None
    # The OCR reports its own progress, but nothing was listening: produce()
    # was called without a callback, so once the encode finished the row sat on
    # "waiting for subtitle OCR" with a stopwatch and no percentage - the same
    # "is it hung?" that the sub_ocr pool's own ticker was built to answer.
    # Stash the latest reading here; the wait below spends it.
    def _sub_tick(frac: float, stage: str) -> None:
        # Called from the OCR thread. Plain assignment only - no awaiting and
        # no DB work off the loop (the same rule _prog follows in _sub_ocr).
        w.sub_ocr_frac = frac
        if stage:
            w.sub_ocr_stage = stage

    # DO NOT OCR THE TRACK THIS JOB IS BURNING IN. When the plan burns a
    # typeset track, that track is about to become part of the picture and its
    # separate copy is dropped - so reading it into text produces an SRT with
    # nowhere to go. The waste is not free either: produce() still extracts the
    # whole PGS and measures it before track_shape() says "typeset, skip", so
    # every burn encode was paying for an extraction it could never use.
    _burn_rel = None
    try:
        _ks = list(job.plan.keep_subs or [])
        if job.plan.burn_image and job.plan.burn_index is not None and _ks:
            _burn_rel = _ks[job.plan.burn_index]
    except Exception:                                        # noqa: BLE001
        _burn_rel = None

    try:
        from . import subocr as _so_pre
        _targets = [t for t in (_so_pre.select_targets(probe_data) or [])
                    if _burn_rel is None or t.get("rel") != _burn_rel]
        if _burn_rel is not None and not _targets:
            joblog.log(f"not reading subtitle track {_burn_rel} into text - "
                       f"this job is burning it into the picture", "info",
                       job.id)
        if (not _so_pre.pending_for(job.file_id, SETTINGS.cache_dir)
                and _targets):
            if not _side_ocr_allowed():
                # Not a failure and not worth queueing behind: the subtitle
                # backlog already owns this file and will reach it. Better a
                # second rewrite later than twenty tesseracts now.
                joblog.log("this file also needs subtitle OCR, but the OCR "
                           "budget is full - leaving it to the subtitle "
                           "queue rather than oversubscribing the CPU",
                           "info", job.id)
            else:
                joblog.log("this file also needs subtitle OCR - running it "
                           "alongside the encode so one rewrite carries both",
                           "info", job.id)
                w.sub_ocr_active = True      # claims a subocr slot from here
                _sub_task = asyncio.create_task(asyncio.to_thread(
                    _so_pre.produce, job.path, probe_data, job.file_id,
                    SETTINGS.cache_dir, _sub_tick,
                    _library_of_file(job.file_id),
                    {_burn_rel} if _burn_rel is not None else None))
    except Exception as e:
        joblog.log(f"could not start the side OCR (continuing without): "
                   f"{type(e).__name__}: {e}", "warn", job.id)
        _sub_task = None

    # THE CQ THIS FILE NEEDS, MEASURED - see vmaftarget.py. Samples are
    # encoded with the plan's own settings and scored against the source
    # with VMAF; the real encode then runs at the highest CQ that still meets
    # the target. Anything it cannot judge (burned subtitle, HDR, short) or a
    # failure keeps the library's CQ, exactly as before.
    if job.plan.encode:
        try:
            from . import vmaftarget as _vt
            _skip = _vt.skip_reason(job.plan, probe_data, w.duration)
            if _vt.cfg()["on"] and not _skip:
                w.stage, w.stage_at = "finding quality (VMAF)", time.time()

                w.vmaf_at, w.vmaf_frac, w.vmaf_stage, w.vmaf_info = time.time(), 0.0, "starting", {}

                def _vtick(line, frac, info=None):
                    w.vmaf_stage, w.vmaf_frac = line, float(frac or 0)
                    if info is not None:
                        w.vmaf_info = info
                _vr = await asyncio.to_thread(
                    _vt.choose, job.id, job.file_id, job.path, job.plan, probe_data, w.duration,
                    _library_of_file(job.file_id), os.path.join(SETTINGS.cache_dir, "vmaf"), _vtick)
                if _vr.get("refuse"):
                    # the search found the encode would band at every CQ and
                    # this is a size job: nothing is written, the original stays
                    joblog.log(f"quality search refused the encode: {_vr['refuse']}", "warn", job.id)
                    try:
                        _vt.discard(SETTINGS.cache_dir, job.id)
                    except Exception:                    # noqa: BLE001
                        pass
                    _finish(job, "skipped", 0, 0, note=f"quality search: {_vr['refuse']}")
                    return
                if _vr.get("cq") is not None:
                    _fixed = int((job.plan.venc or {}).get("cq") or 0)
                    job.plan.venc = dict(job.plan.venc or {}, cq=int(_vr["cq"]), cq_fixed=_fixed,
                                         vmaf=_vr.get("vmaf"), vmaf_worst=_vr.get("worst"),
                                         cambi=_vr.get("cambi"), vmaf_saved=_vr.get("saved"))
                    _sv = _vr.get("saved")
                    _svt = ("" if _sv is None else
                            f"samples {_sv:.0f}% smaller than at CQ {_fixed}" if _sv >= 0
                            else f"samples {-_sv:.0f}% larger than at CQ {_fixed}")
                    _tried = " · ".join(f"CQ {t['cq']} {'✓' if t['ok'] else '✗'} {t['vmaf']}"
                                        + (f" (SSIMULACRA2 {t['ssimu']})" if t.get("ssimu") is not None else "")
                                        for t in (_vr.get("tried") or []))
                    _s2t = ("" if _vr.get("ssimu") is None else
                            f", SSIMULACRA2 {_vr['ssimu']}"
                            + (f" (floor {_vr['ssimu_floor']:g})" if _vr.get("ssimu_floor") else ""))
                    w.vmaf_result = {"cq": int(_vr["cq"]), "fixed": _fixed, "vmaf": _vr.get("vmaf"),
                                     "worst": _vr.get("worst"), "cambi": _vr.get("cambi"),
                                     "saved": _sv, "probes": _vr.get("probes"), "secs": _vr.get("secs"),
                                     "src_cambi": _vr.get("src_cambi"), "dark": _vr.get("dark"),
                                     "ssimu": _vr.get("ssimu"), "ssimu_floor": _vr.get("ssimu_floor"),
                                     "note": _vr.get("note"), "tried": _vr.get("tried") or []}
                    joblog.log(f"VMAF target: CQ {_vr['cq']} chosen instead of the library's {_fixed} - "
                               f"VMAF {_vr['vmaf']} (worst sample {_vr['worst']}), banding {_vr.get('cambi')}"
                               + (f" (the source's own {_vr.get('src_cambi')})" if _vr.get("src_cambi") is not None else "")
                               + ", "
                               + (_svt or "no size comparison")
                               + f"; {_vr['probes']} probes in {_vr['secs']:.0f}s ({_vr['note']})"
                               + (f" - tried {_tried}" if _tried else ""),
                               "info", job.id)
                    # INTO THE PLAN, AND THE PLAN BACK ONTO THE JOB ROW, so the
                    # Activity panel shows what was chosen after the job ends -
                    # it reads plan_json, which was otherwise written once at
                    # enqueue and never again.
                    try:
                        job.plan.add("video", f"quality search chose CQ {_vr['cq']} (the library's is {_fixed})",
                                     f"VMAF {_vr['vmaf']}, worst sample {_vr['worst']}, banding {_vr.get('cambi')}"
                                     + (f" (source {_vr.get('src_cambi')})" if _vr.get("src_cambi") is not None else "")
                                     + _s2t
                                     + (f", {_svt}" if _svt else ""),
                                     _tried)
                        with cursor() as _cur:
                            _cur.execute("UPDATE jobs SET plan_json=? WHERE job_id=?",
                                         (json.dumps(job.plan.to_dict()), job.id))
                    except Exception:                    # noqa: BLE001
                        pass
                else:
                    w.vmaf_result = {"cq": None, "note": _vr.get("note") or "",
                                     "fixed": int((job.plan.venc or {}).get("cq") or 0)}
                w.vmaf_stage, w.vmaf_frac, w.vmaf_info = "", 0.0, {}
            elif _vt.cfg()["on"] and _skip and _skip != "no encode":
                joblog.log(f"VMAF target skipped: {_skip} - library CQ kept", "info", job.id)
                w.vmaf_result = {"cq": None, "note": _skip,
                                 "fixed": int((job.plan.venc or {}).get("cq") or 0)}
        except Exception as _ve:                             # noqa: BLE001
            joblog.log(f"VMAF target unavailable ({type(_ve).__name__}) - library CQ kept", "warn", job.id)

    cmd = build_ffmpeg(job.path, out, job.plan, w.duration, probe_data)
    joblog.log("ffmpeg " + " ".join(shlex.quote(c) for c in cmd[1:]), "debug", job.id)

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, creationflags=NO_WINDOW)
    w.proc = proc

    async def read_progress() -> None:
        """Parse ffmpeg -progress key=value output."""
        assert proc.stdout
        cur: dict[str, str] = {}
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if "=" not in line:
                continue
            k, _, v = line.partition("=")
            cur[k] = v
            if k != "progress":          # 'progress' terminates each block
                continue
            # ffmpeg reports elapsed output time three different ways and any
            # of them can be "N/A" depending on the input. Taking only the
            # first left one job sitting at 0% while its byte count climbed.
            done = 0.0
            for k in ("out_time_us", "out_time_ms"):
                v = cur.get(k, "")
                if v and v != "N/A":
                    try:
                        done = int(v) / 1_000_000   # both are microseconds
                        break
                    except ValueError:
                        pass
            if not done:
                done = _hms("time=" + cur.get("out_time", ""))
            try:
                w.fps = float(cur.get("fps") or 0)
            except ValueError:
                pass
            try:
                w.speed = float(str(cur.get("speed", "0")).rstrip("x") or 0)
            except ValueError:
                pass
            if w.stage != "encoding":
                w.set_stage("encoding")

            # --- IS out_time ACTUALLY MOVING? --------------------------------
            # On some files it is not, and everything derived from it is then a
            # lie. Measured on a Dolby Vision remux: total_size climbed from
            # 487 MB to 2.75 GB while out_time_us stayed pinned at 64000 - i.e.
            # 0.064 SECONDS of reported output for 2.75 GB written. The card
            # showed "0.0%", "ETA —" and "0.00x" for a job that was copying at
            # 139 MB/s and would finish fine.
            #
            # ffmpeg derives out_time from the muxed packet timestamps, and
            # this file's DV enhancement-layer BlockAdditions confuse that (the
            # matroska demuxer warns about exactly those blocks). It is not
            # something nuarr can fix in ffmpeg, so the job here is to notice
            # and stop trusting the number.
            if done > w._last_done + 0.001:
                w._last_done = done
                w._stuck = 0
            elif w.out_bytes:                 # only counts while bytes DO move
                w._stuck += 1
            cur_bytes = 0
            try:
                cur_bytes = int(cur.get("total_size") or 0)
            except (TypeError, ValueError):
                pass
            # Three consecutive blocks with bytes moving and the clock frozen is
            # not a slow section, it is a broken timestamp.
            timeline_ok = w._stuck < 3

            if w.duration and done and timeline_ok:
                w.progress = min(done / w.duration, 1.0)
                # Smooth the ETA. ffmpeg's instantaneous speed swings hard on a
                # stream copy - 169x one second, 4000x the next - so a raw
                # remaining/speed jumped between "3s" and "4m" every refresh.
                # A running average of recent speed gives a figure that settles.
                if w.speed > 0:
                    w._spd = (0.3 * w.speed + 0.7 * (w._spd or w.speed))
                    w.eta_s = max((w.duration - done) / max(w._spd, 0.01), 0)
            elif not timeline_ok and cur_bytes and w.src_bytes:
                # FALL BACK TO BYTES. For a stream copy the output is within a
                # percent or two of the input - this one only strips NAL 62 -
                # so bytes-written over source-size is an honest progress
                # figure, and far better than a permanent 0%. It is explicitly
                # NOT used for a real encode, where output size bears no fixed
                # relation to input.
                w.by_bytes = True
                w.progress = min(cur_bytes / w.src_bytes, 0.999)
                if w.write_bps > 0:
                    left = max(w.src_bytes - cur_bytes, 0)
                    w.eta_s = left / max(w.write_bps, 1.0)
                # The x-multiplier is derived from out_time too, so it reads
                # 0.00x while the copy runs flat out. Blank it rather than
                # print a number that is wrong.
                w.speed = 0.0
            # --- disk throughput -------------------------------------------
            # ffmpeg's total_size is bytes written so far. Differencing it over
            # wall time gives real write throughput, which for a copy job is
            # the only thing that matters.
            try:
                w.out_bytes = int(cur.get("total_size") or 0)
            except (TypeError, ValueError):
                w.out_bytes = w.out_bytes
            now_t = time.time()
            # out_bytes is kept for the SIZE readout; the write RATE is no
            # longer derived here. Differencing total_size only produced a
            # value when the count grew, so it could rise and never fall -
            # see sample_io(), which now owns both rates and lets them decay.
            if w._last_bytes_at is None or w.out_bytes > w._last_bytes:
                w._last_bytes, w._last_bytes_at = w.out_bytes, now_t
            # Projected final size, so "1.6 of ~3.4 GB" is possible.
            #
            # NOT WHILE PROGRESS IS BYTE-DERIVED. The projection is
            # out_bytes / progress, and the byte fallback above sets progress to
            # out_bytes / src_bytes - so the two cancel and the "estimate" comes
            # out as EXACTLY the source size, every time. The card then reported
            # "about the same size" for a file that finished 55% smaller, and
            # flickered between that and the true projection each time ffmpeg's
            # out_time started and stopped advancing.
            #
            # A circular estimate is worse than no estimate: this leaves the
            # last timeline-derived value standing, and shows nothing at all on
            # a file that never reports a timeline.
            if w.progress > 0.02 and w.out_bytes and not w.by_bytes:
                w.est_out_bytes = int(w.out_bytes / w.progress)

            # "67648098627 bytes" is not a number anybody can read at a glance,
            # and it sat right under the progress bar where the eye lands.
            # Format it here so every consumer - UI, log, API - gets it right.
            if w.by_bytes:
                # Don't print "0.0/91.4 min ... 0.00x" when neither figure is
                # real. Say what is actually known: bytes out of the source
                # size, and the write rate.
                w.last_line = (
                    f"{_human_bytes(cur_bytes)} of ~{_human_bytes(w.src_bytes)}  "
                    f"{w.fps:.0f} fps  "
                    f"{_human_bytes(w.write_bps)}/s  "
                    f"(ffmpeg reports no output timeline for this file)")
            else:
                w.last_line = (f"{done/60:.1f}/{w.duration/60:.1f} min  "
                               f"{w.fps:.0f} fps  {w.speed:.2f}x  "
                               f"{_human_bytes(cur.get('total_size'))}")
            cur.clear()

    # KEEP THE LAST LINES WHATEVER THEY SAY.
    #
    # The keyword filter below is right for the live log - a healthy encode
    # writes hundreds of harmless stderr lines - but it was also the only thing
    # retained, and the lines that actually explain a failure often match none
    # of those words. The WebVTT failure said:
    #
    #   [matroska] Subtitle codec 0 is not supported.
    #   [out#0/matroska] Could not write header ...: Function not implemented
    #
    # Neither contains "error", "invalid", "failed" or "unable", so the job
    # recorded a bare exit code and the reason had to be recovered by running
    # the command again by hand. The tail is kept unconditionally and attached
    # to the failure; on success it costs one small deque and is discarded.
    tail: collections.deque[str] = collections.deque(maxlen=12)

    async def read_errors() -> None:
        assert proc.stderr
        while True:
            raw = await proc.stderr.readline()
            if not raw:
                break
            line = raw.decode("utf-8", "replace").strip()
            if not line:
                continue
            tail.append(line)
            joblog.log(line, _ffmpeg_level(line), job.id)

    await asyncio.gather(read_progress(), read_errors())
    rc = await proc.wait()
    if w.cancelled:
        await asyncio.to_thread(_rm, out)
        raise asyncio.CancelledError()
    if rc != 0:
        await asyncio.to_thread(_rm, out)
        # THE TAIL IS EVIDENCE, NOT TWELVE ERRORS. It was written at ERROR
        # line for line - "Stream mapping:", "Input #0, matroska", the
        # title metadata - so one failed job put a dozen ERROR rows in the
        # log and the count stopped meaning anything. The lines that say
        # what went wrong keep their level; the rest go in as the context
        # they are, and the FAILED line below is the one to search for.
        for line in tail:
            lvl = _ffmpeg_level(line)
            joblog.log(line, lvl if lvl != "debug" else "info", job.id)
        # The most specific line ffmpeg produced, next to nuarr's reading of
        # the exit code, so the stored error is self-explanatory.
        # THE GPU ENCODER FAULTING IS NOT THE FILE (2026-12-18). Four Detective
        # Conan encodes died mid-way with "[hevc_nvenc] Failed locking bitstream
        # buffer: invalid param", three in the same minute; the exit code read
        # "invalid argument (ffmpeg rejected the command nuarr built)" and the
        # Errors tile refused to guess. Named here so refetch calls it transient
        # and errorretry tries again.
        gpu = next((l for l in tail if re.search(r"failed locking bitstream|nvenc.*(invalid param|"
                                                    r"out of memory|device lost)|cuda_error", l, re.I)), "")
        if gpu:
            raise RuntimeError(_ffmpeg_exit(rc) + f" — the GPU encoder faulted mid-encode ({gpu[:160]})")
        why = next((l for l in reversed(tail)
                    if "not supported" in l.lower()
                    or "could not" in l.lower()
                    or "no such" in l.lower()), "")
        raise RuntimeError(_ffmpeg_exit(rc) + (f" — {why}" if why else ""))

    if not os.path.exists(out) or os.path.getsize(out) == 0:
        await asyncio.to_thread(_rm, out)
        raise RuntimeError("output missing or 0 bytes")

    # FINISH THE DOLBY VISION STRIP.
    #
    # -bsf:v filter_units=remove_types=62 removes the RPU from the BITSTREAM,
    # and it does work - 722 NALs to zero on a measured Profile 8 file. But DV
    # is signalled twice, and the second place is a dvvC record in the
    # container's BlockAdditionMapping, which ffmpeg's Matroska muxer writes
    # from the stream's side data no matter what the bitstream filter did.
    #
    # So every "stripped" file still reported dv_profile=8, rpu_present_flag=1.
    # Plex reads the container, so it kept treating them as Dolby Vision while
    # the DV layer was gone - the strip cost a full rewrite and changed nothing
    # that mattered. 388 files were made that way before this was caught.
    #
    # The patch is ~70 bytes of header written in place, so it costs nothing
    # next to the remux that has just finished. Failure is logged and ignored:
    # a file that keeps its DV record is exactly what we had before, and is not
    # worth failing a completed encode over.
    if getattr(job.plan, "strip_dv", False):
        try:
            changed, msg = await asyncio.to_thread(
                dvfix.strip_container_dv, out)
            joblog.log(msg, "ok" if changed else "warn", job.id)
        except Exception as e:
            joblog.log(f"container DV strip failed: {type(e).__name__}: {e}",
                       "warn", job.id)

    size_after = os.path.getsize(out)
    ratio = size_after / size_before
    joblog.log(f"encoded ok: {size_before/1024**2:.0f} MB -> {size_after/1024**2:.0f} MB "
               f"({ratio*100:.0f}%)", "ok", job.id)

    # SIZE GATE - but only where size is the point.
    #
    # This exists because "shrink" jobs that came out 30-50% LARGER were being
    # written over the original, and a shrink that grows the file is a failed
    # shrink. That reasoning is sound and stays.
    #
    # It does NOT apply to a compatibility conversion. Re-encoding AV1 to HEVC
    # makes the file bigger by design - AV1 is the more efficient codec, so the
    # same picture costs more bits in HEVC. Measured across 55 of them: none
    # shrank, median 101%, max 140%, every one discarded. The GPU time was
    # spent, the result thrown away, and the file left in the very codec the
    # conversion existed to remove. The gate was asking "did this save space"
    # when the question was "does this play".
    #
    # So a plan that is encoding for compatibility (plan.grow_ok) is judged
    # against a sanity ceiling instead. The bitrate is already capped at
    # maxrateFactor x source, so a healthy conversion lands near that; anything
    # far beyond it means something went wrong and is still discarded.
    grow_ok = bool(getattr(job.plan, "grow_ok", False))
    # A LIBRARY CONVERSION (hevcconvert.py) must save its own, larger share -
    # a burn riding along does not make it a compatibility encode.
    _conv_min = float(((getattr(job.plan, "venc", None) or {}).get("min_saving")) or 0)
    if _conv_min:
        grow_ok = False
    # THE BURN HAS TO HAPPEN ANYWAY (2026-11-20 audit). A plan that burns
    # subtitles in re-encodes the picture whatever the size comes to; when a
    # library conversion rode along it was held to the conversion's 20 %, so
    # the encode was thrown away, the file marked done with nothing burned in,
    # and the burn encoded a second time as plain H.264: 439 discarded burns,
    # 75 encoder-hours, in one week. Not a free pass - a burn + conversion that
    # comes out LARGER than the source is still discarded and falls back to
    # that path - but one that does not grow is kept: the same burn, one
    # encode, and a better codec.
    _burning = getattr(job.plan, "burn_index", None) is not None
    _need = 0.0 if (_conv_min and _burning) else max(MIN_SAVING, _conv_min)
    if grow_ok:
        limit, how = growth_allowance(job.plan, size_before)
    else:
        limit, how = (1.0 - _need), "a shrink has to shrink"
    if job.plan.encode and ratio > limit:
        await asyncio.to_thread(_rm, out)
        if grow_ok:
            src_mbps = float(getattr(job.plan, "source_mbps", 0) or 0)
            out_mbps = ratio * src_mbps
            msg = (f"discarded: re-encode produced {ratio*100:.0f}% of the "
                   f"original ({size_before/1024**2:.0f} MB -> "
                   f"{size_after/1024**2:.0f} MB)"
                   + (f" — {out_mbps:.1f} Mbps, and {how}"
                      if src_mbps else f", past the {limit*100:.0f}% ceiling")
                   + " - the encode looks wrong, not merely larger")
            reason = "compatibility re-encode grew beyond the ceiling"
        else:
            msg = (f"discarded: re-encode produced {ratio*100:.0f}% of the "
                   f"original ({size_before/1024**2:.0f} MB -> "
                   f"{size_after/1024**2:.0f} MB); "
                   + (f"needs to save at least {_need*100:.0f}% to be worth keeping" if _need
                      else "a burn with a conversion must not come out larger than the source"))
            reason = "re-encode would not shrink it"
        joblog.log(msg, "warn", job.id)
        with cursor() as cur:
            cur.execute("UPDATE files SET state='done', state_reason=? "
                        "WHERE id=?", (reason, job.file_id))
        _finish(job, "skipped", size_before, size_after, msg)
        return
    if grow_ok and ratio > 1.0:
        joblog.log(f"kept at {ratio*100:.0f}% of the original - this conversion "
                   f"is for playback compatibility, not to save space",
                   "info", job.id)

    # CARRY PREPARED SUBTITLES IN. If a subocr job produced SRTs for this file
    # (the handoff in _sub_ocr), embed them into the cache output NOW, between
    # encode and commit - a cache-local mkvmerge pass measured in seconds,
    # against the alternative of rewriting the whole file onto the pool a
    # second time. Text subs land first, image subs get demoted, exactly as
    # the standalone path does, because it IS the standalone path's embed.
    #
    # Deliberately NOT part of build_ffmpeg: splicing extra inputs into the
    # encode command means re-deriving map indices and dispositions inside the
    # most intricate command builder in the system, and a mistake there breaks
    # every job. Failure here is non-fatal - the pending subs stay on disk and
    # the subocr safety net embeds them on its next pass.
    # If the side OCR is still grinding (a movie-length track against a short
    # remux), wait for it - even ten minutes here is cheaper than the second
    # full pool rewrite it saves. A failure or timeout is non-fatal: the
    # subocr backlog remains the safety net for this file.
    if _sub_task is not None:
        # Poll the OCR's own reading into the stage line instead of waiting
        # blind. The encode is finished by now, so w.progress is free to carry
        # the OCR's fraction - which is the only work still happening.
        async def _mirror_ocr() -> None:
            while True:
                st = w.sub_ocr_stage or "working"
                w.set_stage(f"waiting for subtitle OCR - {st}")
                w.progress = w.sub_ocr_frac
                await asyncio.sleep(2)

        _mirror = asyncio.create_task(_mirror_ocr())
        try:
            r = await asyncio.wait_for(_sub_task, timeout=3600)
            if r.get("ok"):
                joblog.log(f"side OCR finished: {r['tracks']} track(s) "
                           f"prepared", "ok", job.id)
            else:
                joblog.log(f"side OCR produced nothing: {r.get('why')}",
                           "info", job.id)
        except Exception as e:
            joblog.log(f"side OCR did not finish ({type(e).__name__}); "
                       f"the subtitle queue will cover this file later",
                       "warn", job.id)
        finally:
            # An orphaned mirror would keep rewriting the stage of a job that
            # has moved on to committing.
            _mirror.cancel()
            w.sub_ocr_stage = ""       # the row stops claiming OCR is running
            w.sub_ocr_frac = 0.0
            # RELEASE THE SLOT HERE, in the finally, because every way out of
            # the wait above ends here - success, "produced nothing", timeout
            # and cancellation alike. A slot leaked on the failure path would
            # shrink the OCR budget for the life of the process, one file at a
            # time, and the only symptom would be side OCR quietly stopping.
            w.sub_ocr_active = False
    try:
        from . import subocr as _so
        _pend = _so.pending_for(job.file_id, SETTINGS.cache_dir)
    except Exception:
        _pend = []
    # Subtitles ffmpeg could not read out of the container join the same embed.
    # They were excluded from the encode command precisely so it would not die
    # on them; this is where they come back.
    if unreadable_subs(job.plan):
        w.set_stage("rescuing subtitles ffmpeg could not read")

        def _fix_progress(frac: float, stage: str) -> None:
            w.sub_fix_frac = frac
            w.sub_fix_stage = stage

        try:
            _pend = _pend + await asyncio.to_thread(
                rescue_subs, job.path, job.plan, SETTINGS.cache_dir, job.id,
                _fix_progress)
        except Exception as e:
            joblog.log(f"subtitle rescue step failed ({type(e).__name__}); "
                       f"continuing without those tracks", "warn", job.id)
        finally:
            # The strip disappears when the work does. Left set, a finished
            # rescue would keep a full bar on the card through the commit.
            w.sub_fix_stage = ""
            w.sub_fix_frac = 0.0
    # AND THE SIDECARS, IN THE SAME PASS. This file is about to be written
    # out anyway; a subtitle sitting beside it can ride along for the cost of
    # the track. Doing it separately meant the same 8 GB container copied
    # twice, hours apart - once by the planner and once by the sidecar sweep.
    # The sweep skips anything already queued here for exactly this reason.
    _side: list = []
    try:
        from . import subembed as _se
        _side = _se.for_rebuild(job.file_id)
        if _side:
            joblog.log(f"{len(_side)} subtitle file(s) beside this one will "
                       f"come in with this rewrite rather than costing a "
                       f"second one", "info", job.id)
            _pend = list(_pend) + [
                {"srt": t["sidecar"],
                 "name": (t.get("role") or "").upper() or "Subtitles",
                 "lang": t.get("lang") or "eng", "sidecar": True}
                for t in _side]
    except Exception as e:                                       # noqa: BLE001
        joblog.log(f"could not look for sidecars ({type(e).__name__}); "
                   f"the sweep will pick them up later", "warn", job.id)
        _side = []
    _pend_used = False
    if _pend:
        w.set_stage("embedding subtitles")
        joblog.log(f"picking up {len(_pend)} prepared OCR subtitle track(s) "
                   f"before the commit", "info", job.id)

        def _mux_into_out():
            # Via a sibling temp name, then back onto the canonical cache
            # path: restart recovery and the deferred-commit queue both key on
            # <job_id>.mkv, and a differently-named output would be invisible
            # to them.
            tmp = out + ".subs"
            _so.embed(out, [(p["srt"], p.get("name") or "English",
                             p.get("lang") or "eng")
                            for p in _pend], tmp,
                      drop_image_covered=bool(_so._s(
                          "subocr_remove_image", False,
                          _library_of_file(job.file_id))))
            os.remove(out)
            os.replace(tmp, out)
        try:
            await asyncio.to_thread(_mux_into_out)
            size_after = os.path.getsize(out)
            _pend_used = True
            joblog.log(f"subtitles embedded; output is now "
                       f"{size_after/2**20:.1f} MB", "ok", job.id)
        except Exception as e:
            # ERROR, NOT WARN. This step is non-fatal on purpose - the encode
            # is good and the commit goes ahead - and that is exactly why it
            # has to be loud. Sixty jobs went past with the same ValueError
            # before anyone saw it, each leaving an SRT in subs-pending and a
            # file in the library without the subtitles it had just paid to
            # read. Needs attention collects errors; a warn in one job's
            # transcript is not a thing anybody reads.
            joblog.log(f"could not embed the {len(_pend)} prepared subtitle "
                       f"track(s) - the file commits WITHOUT them and the "
                       f"SRTs stay in subs-pending for the next pass: "
                       f"{type(e).__name__}: {e}", "error", job.id)

    # RE-RESOLVE THE TARGET BEFORE COMMITTING.
    # job.path was captured at enqueue, and an encode can run for an hour. If
    # Radarr or Sonarr renames the file in that window - a rename triggered by
    # an edited naming format, or by the post-commit rename of a sibling - the
    # path we started with no longer exists. Committing to it would resurrect
    # the old filename and leave the arr tracking a file nobody wrote to.
    # The whole point of keying on (arr_name, arr_file_id) is that the path is
    # a mutable attribute, so ask the arr where the file lives NOW.
    target = await _current_path(job)
    if target and os.path.normcase(target) != os.path.normcase(job.path):
        joblog.log(f"file was renamed during the encode -> committing to "
                   f"{os.path.basename(target)}", "warn", job.id)
        job.path = target
        _relabel(job)

    # THE BYTES MUST STILL BE THE BYTES WE READ.
    #
    # The rename guard above covers a MOVED file, because the arr still tracks
    # its id. An UPGRADE is invisible to it: the old arr_file_id is deleted
    # with the old file, _current_path finds nothing, and the commit would
    # proceed against whatever now sits at the path - overwriting the better
    # release the arr just imported with a transcode of the file it replaced,
    # and then deleting the backup. Compare size+mtime against the stamp taken
    # when the encode started: unchanged across a rename, changed by any
    # replacement. On mismatch the output is worthless by definition - it was
    # made from bytes that are gone - so discard it and let the new file be
    # planned on its own merits.
    try:
        _now_stamp = (os.path.getsize(job.path), os.path.getmtime(job.path))
    except OSError:
        _now_stamp = None
    if _now_stamp != _src_stamp:
        joblog.log("the source was replaced while this encode ran (an arr "
                   "upgrade landed) - discarding the output rather than "
                   "overwriting the new file with a transcode of the old one",
                   "warn", job.id)
        await asyncio.to_thread(_rm, out)
        try:
            from . import subocr as _so_stale
            # Any subtitles OCR'd alongside came from the old bytes too.
            _so_stale.clear_pending(job.file_id, SETTINGS.cache_dir)
        except Exception:
            pass
        try:
            with cursor() as cur:
                cur.execute("UPDATE files SET state='eligible', "
                            "state_reason=NULL WHERE id=?", (job.file_id,))
        except Exception:
            pass
        _finish(job, "skipped", size_before, 0,
                "source replaced during the encode - output discarded, the "
                "new file will be planned fresh")
        return

    # THE FINAL FILE AGAINST THE SAMPLES IT WAS PROMISED FROM - see
    # vmaftarget.verify_final. Only when the search ran for this job (it left
    # its reference cuts behind); a minute or so of scoring, before the
    # original is touched, so the number recorded is for the file that ships.
    if job.plan.encode and (job.plan.venc or {}).get("vmaf") is not None:
        try:
            from . import vmaftarget as _vt2
            if _vt2.cfg().get("verify"):
                w.set_stage("checking the result (VMAF)")

                def _vtick2(line, frac, info=None):
                    w.vmaf_stage, w.vmaf_frac = line, float(frac or 0)
                _fv = await asyncio.to_thread(_vt2.verify_final, job.id, out, SETTINGS.cache_dir, _vtick2)
                if _fv and _fv.get("vmaf") is not None:
                    w.vmaf_result = dict(w.vmaf_result or {}, final=_fv)
                    job.plan.venc = dict(job.plan.venc or {}, final_vmaf=_fv["vmaf"], final_worst=_fv["worst"],
                                         final_cambi=_fv["cambi"])
                    _pv, _pc = _fv.get("sample_vmaf"), _fv.get("sample_cambi")
                    _short = (" - BELOW the target" if _fv["vmaf"] < float(_vt2.cfg()["target"]) else "")
                    joblog.log(f"final file checked against the kept samples: VMAF {_fv['vmaf']} "
                               f"(worst {_fv['worst']}), banding {_fv['cambi']}"
                               + (f" - the samples predicted {_pv}, banding {_pc}" if _pv is not None else "")
                               + f"; {_fv['note']} in {_fv['secs']:.0f}s{_short}",
                               "warn" if _short else "ok", job.id)
                    # HELD, NOT SHIPPED: a final this far under is either a
                    # ruined encode or a measurement worth a person's eyes,
                    # and neither should replace a good original. 2026-11-11:
                    # a SmackDown conversion scored 63 and was committed.
                    if _fv["vmaf"] < _vt2.HOLD_BELOW:
                        # PARKED, not deleted: Accept anyway on the dashboard
                        # swaps it in through the deferred-commit queue.
                        from . import vmafhold as _vh
                        _parked = await asyncio.to_thread(
                            _vh.park, job.id, job.file_id, job.path, job.title or "", out, _fv,
                            size_before, size_after, SETTINGS.cache_dir)
                        if not _parked:
                            await asyncio.to_thread(_rm, out)
                        msg = (f"held: the final file scored VMAF {_fv['vmaf']} (worst {_fv['worst']}) against "
                               f"its samples, under the {_vt2.HOLD_BELOW:.0f} hold line - the original is kept"
                               + (f"; the samples predicted {_pv}" if _pv is not None else "")
                               + ("; the encode is held for review (Accept anyway on the dashboard)" if _parked else "")
                               + ("; cuts and scores kept in vmaf-low to look at" if _fv.get("kept") else ""))
                        joblog.log(msg, "warn", job.id)
                        with cursor() as cur:
                            cur.execute("UPDATE files SET state='done', state_reason=? WHERE id=?",
                                        ("held: final VMAF under the hold line", job.file_id))
                        _finish(job, "skipped", size_before, size_after, msg)
                        return
                    try:
                        job.plan.add("video", f"final file checked: VMAF {_fv['vmaf']}, worst sample {_fv['worst']}, banding {_fv['cambi']}",
                                     (f"the samples predicted VMAF {_pv}, banding {_pc}; " if _pv is not None else "") + _fv["note"])
                        with cursor() as cur:
                            cur.execute("UPDATE jobs SET plan_json=? WHERE job_id=?",
                                        (json.dumps(job.plan.to_dict()), job.id))
                    except Exception:                        # noqa: BLE001
                        pass
                elif _fv:
                    joblog.log(f"could not check the final file: {_fv.get('note')}", "warn", job.id)
            else:
                _vt2.discard(SETTINGS.cache_dir, job.id)
        except Exception as e:                               # noqa: BLE001
            joblog.log(f"final-file check skipped ({type(e).__name__}: {e})", "warn", job.id)

    # Commit through fileops: waits for locks, verifies, can roll back. The
    # original is never removed until the replacement is verified in place.
    # Commit can outlast the encode on a big remux: it waits for locks, stages
    # across volumes and verifies. Name the stage so the panel stops reading
    # "100% - ETA 0s" while this is still working.
    # Record the VERIFIED output size before the commit starts. This is the
    # only moment we know for certain that the encode is complete - ffmpeg has
    # exited 0 and the size gate has passed - and a restart during the copy
    # that follows has no other way to tell a finished output from a partial
    # one. See _finished_output().
    try:
        with cursor() as cur:
            cur.execute("UPDATE jobs SET size_before=?, size_after=? "
                        "WHERE job_id=?", (size_before, size_after, job.id))
    except Exception:
        pass
    w.set_stage("committing")
    # NOT WHILE DRIVEPOOL IS MOVING FILES. The encode is done and safe in the
    # cache; the only thing at risk is the swap into the pool landing on a
    # file the balancer is mid-move. Waiting costs a worker slot for the
    # length of the move; not waiting is how a file goes missing. Bounded,
    # so a balance that runs all night cannot pin a worker forever.
    await _wait_for_drivepool(w, job)
    joblog.log("committing to the library...", "info", job.id)

    # Shared with _sub_ocr - see _commit_stage_cb for why one copy exists.
    _on_stage = _commit_stage_cb(w)

    def _pace():
        r"""How hard to hold the commit back, checked per 8 MB chunk.

        The destination disk is not known when the copy starts - DrivePool
        decides placement - so this is re-evaluated live rather than fixed up
        front. _on_stage fills in w.dest_disk within the first chunk or two.

        3.0 means "sleep three times as long as the chunk took", i.e. roughly a
        quarter speed. Enough to stay out of a viewer's way on a spindle they
        are streaming from, without turning a 20 GB commit into an overnight
        job. Returns 0 - full speed - whenever nothing is competing.
        """
        try:
            return disk_pace(w)
        except Exception:
            return 0.0

    # One lookup, off the event loop: which drive the encode is about to be
    # copied from. It is the cache drive on every normal install, but it is
    # asked rather than assumed - the cache can be moved, and a label that
    # states the configuration back to you is worth nothing when it is wrong.
    try:
        from . import scanner as _sc_stage
        w.stage_device = await asyncio.to_thread(_sc_stage.disk_of, out) or ""
    except Exception:                                        # noqa: BLE001
        w.stage_device = ""

    # AND AGAIN AT THE DOOR (2026-11-20). The stamp test above runs before the
    # final VMAF check and the wait for DrivePool - a minute or more - and an
    # arr upgrade can land in exactly that gap: Sonarr deleted 9-1-1 S10E06's
    # Kitsune copy at 06:30 for an NTb upgrade, and at 06:31 this commit wrote
    # the encode back to the deleted path. The arr no longer tracked it, Plex
    # listed two versions, and the stray was the one that got played. Same
    # test, same outcome: the output was made from bytes that are gone.
    try:
        _door_stamp = (os.path.getsize(job.path), os.path.getmtime(job.path))
    except OSError:
        _door_stamp = None
    if _door_stamp != _src_stamp and (_door_stamp is None or _src_stamp[1]):
        joblog.log("the source was replaced or removed between the last check and the commit "
                   "(an arr upgrade landed) - discarding the output rather than writing a file "
                   "the arr no longer tracks", "warn", job.id)
        await asyncio.to_thread(_rm, out)
        try:
            from . import subocr as _so_door
            _so_door.clear_pending(job.file_id, SETTINGS.cache_dir)
        except Exception:                                        # noqa: BLE001
            pass
        if _door_stamp is not None:
            try:
                with cursor() as cur:
                    cur.execute("UPDATE files SET state='eligible', state_reason=NULL WHERE id=?",
                                (job.file_id,))
            except Exception:                                    # noqa: BLE001
                pass
        _finish(job, "skipped", size_before, 0,
                "source replaced during the encode - output discarded, the "
                "new file will be planned fresh")
        return
    res = await asyncio.to_thread(fileops.safe_replace, job.path, out,
                                  on_stage=_on_stage, pace=_pace)
    w.commit_phase = ""
    if not res.ok:
        # DO NOT throw the encode away. safe_replace already exhausted its own
        # retries, which means a long-lived lock - Plex streaming it, a backup,
        # an AV scan. Deleting the output here meant re-encoding the file from
        # scratch later, straight back into the same lock. Keep it and retry
        # the swap on a timer; the expensive half is already done.
        from . import commitqueue
        commitqueue.enqueue(job.id, job.file_id, job.path, out,
                            size_before, size_after, res.detail)
        # Embedded subs travel WITH the deferred output, so the pending copies
        # are spent even though the commit has not landed yet.
        if _pend_used:
            try:
                from . import subocr as _so2
                _so2.clear_pending(job.file_id, SETTINGS.cache_dir)
            except Exception:
                pass
        _finish(job, "deferred", size_before, size_after,
                f"commit deferred: {res.detail}")
        return
    # THE OUTPUT IS ALWAYS MATROSKA, SO THE NAME MUST SAY SO.
    #
    # Not conditional on the plan carrying a "repackage" action: the cache file
    # is <job_id>.mkv for every job, passthrough included, so any source that
    # was not already .mkv now holds Matroska. Deriving it from the extension
    # cannot drift from what was actually written; a plan flag could.
    if os.path.splitext(job.path)[1].lower() != ".mkv":
        rr = await asyncio.to_thread(fileops.fix_container_extension, job.path)
        if rr.ok and rr.detail.lower().endswith(".mkv"):
            old, job.path = job.path, rr.detail
            with cursor() as cur:
                cur.execute("UPDATE files SET path=? WHERE id=?",
                            (job.path, job.file_id))
            _relabel(job)
            joblog.log(f"renamed to match its container: "
                       f"{os.path.basename(old)} -> {os.path.basename(job.path)}",
                       "ok", job.id)
        elif not rr.ok:
            # Worth saying, not worth failing over: the file is correct, only
            # its name is wrong, which is exactly where it was a moment ago.
            joblog.log(f"could not rename to .mkv ({rr.detail}); the file is "
                       f"Matroska but keeps its {os.path.splitext(job.path)[1]} "
                       f"name", "warn", job.id)

    # The commit STAGES across volumes rather than moving, so the cache copy is
    # still there afterwards. Left alone it silently refills E: - which is the
    # same way Tdarr accumulated 150 GB of abandoned cache files.
    await asyncio.to_thread(_rm, out)
    if _pend_used:
        try:
            from . import subocr as _so2
            _so2.clear_pending(job.file_id, SETTINGS.cache_dir)
        except Exception:
            pass
    # WHERE DID IT LAND?
    # safe_replace moves the original aside and writes the new file, so
    # DrivePool re-places it - often on a different spindle than the source.
    # Two reasons to resolve that now rather than wait for a scan:
    #   * files.pool_disk would otherwise be stale, and disk-aware claiming
    #     reads exactly that column to decide what to run next;
    #   * "moved NU-DRIVE-1 -> NU-DRIVE-4" is worth seeing in the activity feed.
    try:
        from . import scanner as _sc
        dest = await asyncio.to_thread(_sc.disk_of, job.path) or ""
    except Exception:
        dest = ""
    w.dest_disk = dest
    moved = bool(dest and w.disk and dest != w.disk)
    if dest:
        with cursor() as cur:
            cur.execute("UPDATE files SET pool_disk=? WHERE id=?",
                        (dest, job.file_id))
    # A MOVE NUARR ASKED FOR IS NOT A SURPRISE.
    #
    # This warning was written when DrivePool chose the spindle: a file that
    # came back on a different disk than it left on was the pool having done
    # something behind us, and worth flagging in amber. Nuarr picks the disk
    # itself now, so the warning fired on EVERY deliberate placement - "file
    # moved disk: NU-DRIVE-1 -> NU-DRIVE-4", one line under the note saying
    # it had just been placed on NU-DRIVE-4 on purpose, and one page away
    # from a panel stating that DrivePool is told nothing and moves nothing.
    # Two lines about one intention, the louder of them reading as a fault,
    # which is a fair way to conclude that the pool is fighting the feature.
    #
    # The surprise is still worth a warning, and it is a SHARPER one now:
    # landing somewhere other than the disk that was chosen is DrivePool
    # overriding the placement, which is the thing actually worth knowing.
    # THE LANGUAGE VERDICTS FOLLOW THE AUDIO THROUGH THE REWRITE.
    #
    # The one place that knows both halves: the file that is now on disk, and
    # the plan that built it. enumerate(plan.keep_audio) is the same mapping
    # the muxer wrote its -map arguments from, so source track N is output
    # track amap[N] by construction rather than by inference - and a source
    # track that is not in it was dropped, so its verdict goes too.
    #
    # Without this, the commit changed size and mtime, every verdict for the
    # file read as stale, and the listener heard the whole thing again for the
    # same answer. Erik: "whisper should not waste time on listening to tracks
    # that will be removed" - and it should not re-listen to the ones that
    # survived either.
    try:
        from . import audiolang as _alc
        _keep = list(getattr(job.plan, "keep_audio", None) or [])
        _amap = {int(src): out for out, src in enumerate(_keep)}
        if _amap:
            _kept = _alc.carry(job.file_id, job.path, _amap)
            if _kept:
                joblog.log(f"carried {_kept} language verdict(s) onto the "
                           f"rewritten file", "debug", job.id)
    except Exception:                                            # noqa: BLE001
        pass
    # THE SAME STATEMENT, IN THE LEDGER. The rewrite bumped the rev, so every
    # stage is stale by default - which is right for the decode check and the
    # subtitle read, and wrong for these two. Said once, here, rather than
    # left for each reader to work out.
    try:
        from . import progress as _pg2
        _pg2.carry(job.file_id, _pg2.SURVIVES_REWRITE, _pg2.rev_of(job.file_id))
    except Exception:                                            # noqa: BLE001
        pass
    # AND THE ROW DESCRIBES THE NEW FILE NOW, NOT WHENEVER A SCAN GETS HERE.
    #
    # The commit updated size, mtime and the disk, and left audio_langs, the
    # codecs and the stored probe describing the file that was just replaced.
    # For the minutes until something else happened to probe it, every reader
    # of the row worked from the old track list: Always a Catch! S01E12 was
    # remuxed down to one audio track at 20:49:22 and the listener, reading a
    # two-track row, queued "listen to 2 tracks" at 20:51:33 and heard the
    # ghost of the second. The flags-only path already probes here; the remux
    # path is the one that actually changes the layout and did not. The
    # verdicts were carried a moment ago and stamped with this file, so the
    # probe's layout-changed branch keeps them (audiolang.invalidate(path)).
    try:
        _nd = await probe(job.path)
        if _nd:
            cache_probe(job.file_id, _nd)
    except Exception as _pe:                                     # noqa: BLE001
        joblog.log(f"post-commit probe: {type(_pe).__name__}: {_pe}",
                   "debug", job.id)
    chose = getattr(res, "placed_on", "") or ""
    if chose and dest and dest != chose:
        joblog.log(f"placed on {chose}, but it is on {dest} now - something "
                   f"moved it after the commit", "warn", job.id)
    elif moved and chose:
        joblog.log(f"onto {dest} as chosen, from {w.disk}", "ok", job.id)
    elif moved:
        joblog.log(f"file moved disk: {w.disk} -> {dest}", "warn", job.id)
    elif dest:
        joblog.log(f"stayed on {dest}", "debug", job.id)

    joblog.log(f"committed: {res.detail}", "ok", job.id)
    # Recorded against the file so Recent activity can show the move - as
    # _finish's own row rather than a second one after it.
    try:
        pct = ((size_after - size_before) / size_before * 100) if size_before else 0
        where = (f"moved {w.disk} -> {dest}" if moved
                 else (f"on {dest}" if dest else ""))
        _note = (f"{job.plan.summary() if job.plan else 'processed'} · "
                 f"{pct:+.1f}% size" + (f" · {where}" if where else ""))
    except Exception:
        _note = ""
    _finish(job, "done", size_before, size_after,
            note=_note, event="transcoded" if _note else "")
    # An arr refresh waits on RefreshSeries, which on a large series is the
    # slowest thing in the whole job. It is still work, so keep it visible.
    # THE SIDECARS THIS REWRITE CARRIED IN, now that it is committed. Same
    # proof the sweep demands and in the same order: the language has to be in
    # the file that is on disk before the loose copy goes to the bin.
    if _side:
        try:
            from . import subembed as _se2
            r = await asyncio.to_thread(_se2.after_rebuild, job.file_id,
                                        job.path, _side)
            if r.get("recycled"):
                joblog.log(f"recycled {r['recycled']} subtitle file(s) this "
                           f"rewrite carried in", "ok", job.id)
            if r.get("kept"):
                joblog.log(f"left {len(r['kept'])} subtitle file(s) where they "
                           f"were - the rebuilt file does not carry them",
                           "warn", job.id)
        except Exception as e:                                   # noqa: BLE001
            joblog.log(f"could not tidy the sidecars ({type(e).__name__}) - "
                       f"they stay where they are", "warn", job.id)
    w.set_stage("arr refresh / rename")
    await _post_commit(job)
    w.set_stage("done")


# THE STEP AFTER THE WORKER HAS LEFT. _post_commit hands the arr its part and
# returns at once (see its docstring), so a card's "update Sonarr/Radarr" step
# lasted milliseconds and the card said done before the arr had been asked
# anything. Erik: "it never hit the arrs bubble, it just said done and went
# away". What happens to the hand-off is kept here per job for a few minutes,
# and the finished card follows it until the arr has answered.
AFTERCARE: dict[str, dict] = {}


def _aftercare(job_id: str, state: str, note: str = "", arr: str = "") -> None:
    """state: asking (still going) | told | queued | none | failed."""
    now = time.time()
    a = AFTERCARE.setdefault(job_id, {"t0": now})
    a.update(state=state, note=note, at=now)
    if arr:
        a["arr"] = arr
    if state != "asking":
        a["end"] = now
    for k in [k for k, v in AFTERCARE.items() if now - v.get("t0", now) > 600]:
        AFTERCARE.pop(k, None)


async def _post_commit(job: Job) -> None:
    """Hand the file off to the arr WITHOUT holding a worker slot.

    This used to refresh the arr and wait for the command to finish, then plan
    and apply the rename - all inline. Measured, that parked every worker in
    "updating Sonarr/Radarr" for ~2 minutes while the encodes themselves took
    seconds, because:

      * the arrs execute commands SERIALLY, so four finishing workers queue
        behind each other;
      * _refresh_lock then serialises them a second time on our side;
      * wait_command polls for up to 300 s.

    A worker slot is the scarce resource - it gates GPU throughput - and none
    of that waiting needs one. rename_queue already does exactly this work on
    its own loop, with a FORCED refresh (no debounce) and backoff, so the
    correct move is to record the intent and return immediately.

    The refresh is still fired here, just not awaited, so a single file that
    finishes alone still updates promptly.
    """
    from . import renamequeue

    # PLEX FIRST, AND UNCONDITIONALLY. It is told here rather than inside the
    # arr branch below for two reasons: that branch is debounced per SERIES,
    # which is the wrong unit for a per-folder scan, and it returns early for a
    # file no arr manages - a file nuarr has just rewritten and Plex is still
    # describing from memory. Plex gets its own debounce, per folder, inside.
    #
    # This is the gap Erik found on Redline: the remux had dropped both picture
    # subtitle tracks, ffprobe showed one SRT left, and Plex went on offering
    # "English (PGS)" twice - because nothing in nuarr had ever asked Plex to
    # look, and the library sits on a DrivePool volume where Plex's own
    # filesystem watching cannot be relied on.
    try:
        from . import plexqueue
        plexqueue.enqueue(job.file_id, job.path, why="nuarr rewrote this file")
    except Exception:                                        # noqa: BLE001
        pass

    with cursor() as cur:
        # arr_file_id is here for the language correction below. It was not,
        # and the correction asked for it anyway - see the call site.
        row = cur.execute("SELECT arr_name, arr_parent_id, arr_file_id "
                          "  FROM files WHERE id=?",
                          (job.file_id,)).fetchone()
    if not row or not row["arr_name"] or not row["arr_parent_id"]:
        joblog.log("no arr record for this file - skipping refresh/rename",
                   "debug", job.id)
        _aftercare(job.id, "none", "no arr manages this file - nothing to tell")
        return

    cfg = next((c for c in SETTINGS.arrs if c.name == row["arr_name"]), None)
    if not cfg:
        _aftercare(job.id, "none", f"{row['arr_name']} is not set up here - nothing to tell")
        return

    # Fire the refresh and move on. Debounced per parent so a finishing season
    # does not trigger one full RefreshSeries per episode - the storm that
    # drove 6,249 folder scans a day here before.
    pkey = (cfg.name, row["arr_parent_id"])
    async with _refresh_lock:
        now = time.time()
        # Same dead-entry sweep as audiolang's _ARR_TOLD: past the debounce
        # window an entry cannot change any answer, so it is pure residue.
        # Done under the lock that already serialises this map.
        if len(_LAST_REFRESH) > 256:
            for k in [k for k, t in _LAST_REFRESH.items()
                      if now - t > REFRESH_DEBOUNCE_S]:
                _LAST_REFRESH.pop(k, None)
        age = now - _LAST_REFRESH.get(pkey, 0.0)
        due = age >= REFRESH_DEBOUNCE_S
        if due:
            _LAST_REFRESH[pkey] = time.time()

    if due:
        async def _kick() -> None:
            # Imported here, not at module scope: arr pulls in config which
            # comes back through this module. Without it the whole coroutine
            # died on NameError and the arr was never told the file changed -
            # silently, because a stray task exception only reaches the log.
            from .arr import ArrClient
            client = ArrClient(cfg)
            try:
                # notify_file_changed sends Rescan*, not Refresh* - the file
                # changed on disk, the show's metadata did not.
                await client.notify_file_changed(row["arr_parent_id"])
                _aftercare(job.id, "told", f"{cfg.name} is re-reading the file \u00b7 rename queued")
            except Exception as e:
                joblog.log(f"refresh kick failed (rename queue will retry): {e}",
                           "debug", job.id)
                _aftercare(job.id, "failed", f"{cfg.name} did not answer - the rename queue will retry")
            finally:
                await client.close()
            # A RESCAN DOES NOT FIX THE LANGUAGE FIELD. It re-reads mediaInfo,
            # but `languages` is set at import and left alone forever after -
            # which is how 1,127 records came to list audio tracks this very
            # code had removed. The job that drops a track is the one that
            # knows, so it says so, and the drift never accumulates again.
            try:
                # row["..."], NOT row.get(...): this is a sqlite3.Row, which
                # has no .get, so the old line raised AttributeError before
                # fix_one was ever entered - and it asked for a column the
                # SELECT above did not fetch. The correction has therefore
                # never run from here since it was written; the daily sweep
                # has been doing all of it, which is precisely the arrangement
                # the comment above says it should not have to.
                #
                # It surfaced only tonight because a job has to REWRITE a file
                # to get this far, and until the planner was told which library
                # a file belongs to, the jobs that would have rewritten these
                # files all finished as 'skipped'.
                from . import arrlang
                await arrlang.fix_one(cfg, row["arr_file_id"], job.file_id)
            except Exception as e:                           # noqa: BLE001
                # THE MESSAGE, NOT JUST THE CLASS. "AttributeError" names the
                # kind of mistake and nothing else; the sentence after the
                # colon is what identifies which one, and leaving it out is
                # how a line that has been failing every time went unread.
                joblog.log(f"could not correct the arr's language field: "
                           f"{type(e).__name__}: {e}", "debug", job.id)
        _aftercare(job.id, "asking", f"asking {cfg.name} to re-read the file", cfg.name)
        asyncio.create_task(_kick())
        joblog.log(f"asked {cfg.name} to re-read this file; rename handled by "
                   f"the retry queue", "info", job.id)
    else:
        joblog.log(f"{cfg.name} refreshed this title {age:.0f}s ago - rename "
                   f"queued", "debug", job.id)
        _aftercare(job.id, "queued", f"{cfg.name} re-read this title {age:.0f}s ago \u00b7 rename queued",
                   cfg.name)

    # The queue owns the rename from here: it forces its own refresh before
    # planning, so it can never ask against stale mediainfo.
    renamequeue.enqueue(job.file_id, cfg.name, row["arr_parent_id"],
                        job.path, "post-transcode")


async def _run_inline_handlers(job: Job, data: dict) -> bool:
    """No longer runs anything. Kept as the single call site it always was.

    This used to pick which of the PowerShell handlers a file qualified for
    and run each in turn after a transcode. Every one of those handlers was
    audited and removed: none had ever run, and the conditions they fixed all
    measure zero across the library - subocr.py and the strip_dv rule do that
    work inline now. Returning False means "nothing changed the file", which
    is exactly true.
    """
    return False


def _retire_handler_job(job) -> None:
    """Close out a queued job whose handler kind no longer exists.

    Retired, not failed. The file is fine; the KIND of work was removed. A
    failure would land it in the Errors tile and invite a retry of something
    that cannot run.
    """
    joblog.log(f"'{job.kind}' was a PowerShell handler; that subsystem was "
               f"removed after an audit found none had ever run and every "
               f"condition they fixed now measures zero. Retiring this job - "
               f"the file is untouched.", "warn", job.id)
    _finish(job, "done", 0, 0, None)


# How long a deferred job waits before it may be claimed again: a minute
# the first time, doubling to ten minutes. A lock that was there three seconds
# ago is almost always still there; a viewer takes an episode's length to let
# go and an orphaned tool never does. Retrying every dispatch cycle proved
# nothing and wrote twenty lines a minute into the transcript.
DEFER_FIRST_S = 60.0
DEFER_MAX_S = 600.0
_DEFERS: dict = {}            # job_id -> how many times it has been put back


def _defer(job: Job, why: str) -> None:
    """Put a job back on the queue because the file is busy right now.

    Deliberately NOT a failure: nothing is wrong with the file, someone is just
    watching it. It goes to the back of its pool so other work proceeds, and is
    retried later - LATER, not next: "the back of its pool" was the whole of
    the delay, and with one job in the pool the back is also the front. The
    Water Magician S01E06 was claimed, deferred against an orphaned ffmpeg,
    and claimed again every three seconds for twenty-five minutes.

    The wait doubles on every deferral, so a file that stays locked costs one
    line a minute, then one every two, up to one every ten.
    """
    now = time.time()
    # How many times this job has been put back, kept in memory: a restart
    # forgets it, and a restart is also what reaps the orphan that was most
    # likely holding the file, so starting again from a minute is right.
    times = _DEFERS.get(job.id, 0)
    # A job that has finished will never be deferred again, and its count is
    # dead weight; a process that runs for weeks would keep one entry per job
    # it ever put back. Cheap to bound: the live queue is hundreds, not
    # thousands, so anything past that is certainly finished.
    if len(_DEFERS) > 1000:
        _DEFERS.clear()
    _DEFERS[job.id] = times + 1
    wait = min(DEFER_MAX_S, DEFER_FIRST_S * (2 ** min(times, 4)))
    with cursor() as cur:
        cur.execute("UPDATE jobs SET state='queued', worker=NULL, started_at=NULL, "
                    "error=?, priority=priority+5, not_before=? WHERE job_id=?",
                    (why, now + wait, job.id))
    try:
        joblog.log(f"will try again in {int(wait)}s", "info", job.id)
    except Exception:                                        # noqa: BLE001
        pass


def _purge_job_cache(job_id: str) -> int:
    """Remove every scratch file belonging to one job."""
    import glob as _g
    n = 0
    for f in _g.glob(os.path.join(SETTINGS.cache_dir, f"{job_id}*")):
        try:
            os.remove(f)
            n += 1
        except OSError:
            pass
    return n


def purge_stale_cache(max_age_h: float = 6.0) -> tuple[int, float]:
    """Sweep cache files that belong to no running job.

    Called at start-up. Anything left behind by a kill or a power cut is dead
    weight - the job that owned it is gone and will never come back for it.
    """
    import glob as _g
    live = set(RUNNING.keys())
    # A deferred commit is holding a finished encode in the cache waiting for
    # the target to unlock. Purging it would destroy the very output the retry
    # exists to preserve - and this runs at STARTUP, exactly when a pending
    # commit from before the restart is most likely to be sitting there.
    try:
        from . import commitqueue
        commitqueue.init()
        keep = commitqueue.pending_cache_paths()
    except Exception:
        keep = set()
    freed = 0.0
    n = 0
    cutoff = time.time() - max_age_h * 3600
    for f in _g.glob(os.path.join(SETTINGS.cache_dir, "*")):
        stem = os.path.splitext(os.path.basename(f))[0].split(".")[0]
        if stem in live or os.path.normcase(f) in keep:
            continue
        try:
            st = os.stat(f)
            if st.st_mtime > cutoff and stem in live:
                continue
            freed += st.st_size
            os.remove(f)
            n += 1
        except OSError:
            pass
    return n, freed / 1024 ** 3


def _rm(p: str) -> None:
    """Delete a staged file. Callers in _transcode MUST await this in a thread.

    The staged output is a full copy of the media - routinely tens of GB - and
    os.remove() on a file that size, on a cache disk the encoders are hammering,
    is not instant. Called bare from a coroutine it stopped the web server dead
    for the duration; py-spy caught the loop inside it.
    """
    try:
        if os.path.exists(p):
            os.remove(p)
    except OSError:
        pass


# HOW EACH JOB ACTUALLY ENDED, remembered in memory for the fast poll.
#
# The worker cards are driven by live_snapshot(), which deliberately carries no
# Finished list - that is the whole reason it is fast. But the panel leaves a
# ghost card behind when a job disappears, and it stamped that ghost from the
# Finished list it did not have. With nothing to read, every ghost fell back to
# a green "done", including jobs that were deferred, skipped, cancelled or
# failed.
#
# "deferred" is the one that matters: the encode finished, the swap could not
# happen, and the file is still sitting in the cache waiting for the commit
# queue. Calling that "done" says the file has been placed when it has not.
#
# A dict of the last few outcomes costs nothing and travels with the fast poll.
FATE: dict[str, str] = {}
_FATE_MAX = 60


# AND WHY, for the endings that are not "done": the card of a cancelled or
# discarded job says what happened to it while it leaves, in the words the
# Activity row will carry.
FATE_WHY: dict[str, str] = {}


def _remember_fate(job_id: str, state: str, why: str = "") -> None:
    FATE[job_id] = state
    if why and state != "done":
        FATE_WHY[job_id] = str(why)[:300]
    if len(FATE) > _FATE_MAX:
        for k in list(FATE)[:len(FATE) - _FATE_MAX]:
            FATE.pop(k, None)
            FATE_WHY.pop(k, None)


# THE STAGE A FINISHED JOB SHOULD BE LEFT SITTING IN.
#
# _transcode walks itself all the way to set_stage("done"), so its cards settle
# on "done" and the ghost the panel leaves behind agrees with the stamp. No
# other job kind does. _sub_ocr's last set_stage is "committing" (it has its own
# commit block and returns straight after _finish), so every OCR card froze on
# "committing - placing..." while the ghost stamped a green "done" over the top
# of it - two different claims about the same job in the same card. Measured
# over the last 400 finished jobs: 8 of 8 subocr rows ended stage='committing'.
#
# Setting it here rather than at each call site means the guarantee holds for
# every kind and every exit path, including the ones that return early
# (skipped, rejected, deferred) and any added later. _transcode still sets
# "arr refresh / rename" AFTER this and settles on "done" itself; that is a
# real stage with real waiting behind it, so it is allowed to override.
_END_STAGE = {
    "done": "done",
    "failed": "failed",
    "skipped": "skipped",
    "deferred": "waiting to commit",
    "cancelled": "cancelled",
}


# The job kinds whose outcome IS the file's outcome. Everything else on the
# queue is a reading or a header write that leaves the file's place in the
# pipeline exactly where it was.
FILE_STATE_KINDS = ("transcode", "sub_ocr")


def _finish_stage(job_id: str, state: str) -> None:
    try:
        w = RUNNING.get(job_id)
        if w is not None:
            w.set_stage(_END_STAGE.get(state, state))
    except Exception:
        pass                    # bookkeeping must never fail a job


def _finish(job: Job, state: str, before: int, after: int,
            error: str | None = None, note: str = "",
            event: str = "") -> None:
    # A SOURCE THAT VANISHED MID-JOB IS NOT A FAILURE EITHER - the same rule
    # as the dispatch check above (`if not os.path.exists(job.path)`), for the
    # window after dispatch. Sonarr renamed The Healer S01E04 ([x264] ->
    # [h264]) at 03:48 on 2026-11-17 and upgraded Nia Liston S01E07 at 05:25,
    # each minutes into its encode; ffmpeg lost its input (code -2) and both
    # were counted failed while the new files were already done. Only when
    # the error says the input is missing AND the path really is gone - a
    # missing file that is still there is a real fault.
    if (state == "failed" and job.path and not os.path.exists(job.path)
            and any(k in (error or "").lower() for k in
                    ("no such file or directory", "error opening input",
                     "the source moved or was deleted", "the file is not there"))):
        joblog.log(f"source is gone - the arr replaced or moved it while this "
                   f"job ran ({(error or '')[:160]}): {job.path}", "warn", job.id)
        try:
            _forget_queue_row(job)
        except Exception:                                        # noqa: BLE001
            pass
        state, error = "skipped", None
        # worded to land in the existing "replaced while it ran" skip bucket
        note = ("source replaced during the encode - the arr renamed, "
                "upgraded or moved it while this job ran; the new file is "
                "planned on its own")
    _remember_fate(job.id, state, error or note or "")
    _finish_stage(job.id, state)
    if job.kind == "transcode":
        try:
            from . import vmaftarget as _vtd
            _vtd.discard(SETTINGS.cache_dir, job.id)
        except Exception:                                        # noqa: BLE001
            pass
    if state == "done" and job.kind in ("subs", "sub_ocr") and job.file_id:
        # A SUBTITLE REWRITE LEAVES THE AUDIO AND THE PICTURE AS THEY WERE,
        # in the same order - only subtitle tracks come and go. The listen
        # and decode verdicts follow the new bytes instead of being earned
        # again (a 17 s listen ran after a dropped duplicate track; the
        # subtitle facts are not carried, those tracks did change).
        try:
            from . import audiolang as _al, integrity as _integ
            _al.restamp(int(job.file_id), job.path)
            _integ.carry(int(job.file_id), job.path)
        except Exception:                                        # noqa: BLE001
            pass
    if state == "done" and job.kind == "transcode" and job.file_id:
        # A STREAM COPY KEEPS ITS DECODE VERDICT - see integrity.carry.
        try:
            if (RUNNING.get(job.id).pool if RUNNING.get(job.id) else "") == "passthrough":
                from . import integrity as _integ
                _integ.carry(int(job.file_id), job.path)
        except Exception:                                        # noqa: BLE001
            pass
        # AND THE SUBTITLE QUESTION IS ASKED NOW - see subneed.fresh_followup.
        try:
            from . import subneed as _sn
            asyncio.get_running_loop().create_task(_sn.fresh_followup(int(job.file_id), job.id))
        except Exception:                                        # noqa: BLE001
            pass
    # Count every outcome toward completion, but only jobs that actually ran an
    # encoder contribute to the RATE. 'skipped' means nothing was transcoded, so
    # its near-zero wall time says nothing about how fast the queue drains.
    # Telemetry must never be able to fail a job. An earlier version read
    # job.pool - which does not exist, pool lives on the Worker - and because
    # this runs inside the job's try block it turned 20 healthy files into
    # "'Job' object has no attribute 'pool'" failures. Guard it.
    try:
        w = RUNNING.get(job.id)
        if state != "cancelled":
            did_work = state == "done" and bool(before or after)
            _batch_note_finish(w.pool if w else "encode",
                               w.started_at if w else time.time(),
                               (w.duration if w else 0.0) or 0.0, did_work)
            if state == "failed":
                BATCH["failed"] = BATCH.get("failed", 0) + 1
            elif state == "skipped":
                BATCH["skipped"] = BATCH.get("skipped", 0) + 1
                # `error` because two call sites put their words there.
                _note_skip(job, w.pool if w else "", note or error or "")
    except Exception as e:
        joblog.log(f"batch telemetry error (ignored): {type(e).__name__}: {e}",
                   "debug", job.id)
    with cursor() as cur:
        # The note is persisted on the JOB ROW, not only sent to history. The
        # Finished panel derives its detail line from plan_json, which a
        # plan-less job does not have - so subocr entries rendered blank while
        # the history row quietly carried the text. result_json was an unused
        # column (zero writers, verified by grep before adopting it).
        cur.execute(
            "UPDATE jobs SET state=?, finished_at=?, size_before=?, size_after=?, "
            "error=?, result_json=COALESCE(?, result_json) WHERE job_id=?",
            (state, time.time(), before or None, after or None, error,
             json.dumps({"summary": note}) if note else None, job.id))
        # DID THAT ROW EXIST? A job resolved out from under its own worker -
        # autoqueue._resolve_nowork deletes queued jobs whose plans say there
        # is nothing to do - leaves the worker to finish a job that is no
        # longer there. The UPDATE hits nothing and the history row below is
        # written anyway, which is how two files came to carry a 'failed'
        # entry at 14:23:29 with no job of any kind beside it. An outcome for
        # a job that does not exist is not an outcome.
        _row_existed = (cur.rowcount or 0) > 0
        # ONLY THE KINDS THAT PROCESS THE FILE MAY SAY THE FILE IS DONE.
        #
        # This used to run for every kind. When the checks joined the queue
        # - listen, decode, subread, audio, subs - each finished job wrote
        # state='done' on the FILE, and a file that had never been planned
        # left the eligible pool the moment Whisper finished listening to
        # it. WWE SmackDown 1412, sixteen audio tracks in fourteen
        # languages the library does not keep, was "done" at 09:47:57 -
        # the second its listen job ended - and never transcoded. A
        # check answers a question about the file; the file's state is the
        # transcoder's to change.
        if job.kind in FILE_STATE_KINDS:
            if state == "done":
                cur.execute("UPDATE files SET state='done', processed_at=? WHERE id=?",
                            (time.time(), job.file_id))
            elif state == "failed":
                cur.execute("UPDATE files SET state='error', state_reason=? WHERE id=?",
                            (error, job.file_id))
            elif state == "skipped":
                cur.execute("UPDATE files SET state='done', state_reason='no work needed' "
                            "WHERE id=?", (job.file_id,))
    # A MOMENTARY FAILURE SHOULD TRY AGAIN BY ITSELF. Outside the cursor block
    # above so a bookkeeping error here can never roll back the job's own
    # result - the outcome is recorded, the retry is a bonus on top.
    try:
        from . import errorretry
        if state == "failed":
            errorretry.note_failure(job.file_id, error)
        elif state in ("done", "skipped"):
            errorretry.forget(job.file_id)   # it worked; clear any backoff
    except Exception as e:                                    # noqa: BLE001
        joblog.log(f"error-retry bookkeeping: {type(e).__name__}: {e}",
                   "debug", job.id)
    # `note` gives plan-less jobs a real detail line. A transcode's Finished
    # entry says what it did ("remux (stream copy): track 0: aac -> E-AC3");
    # a sub_ocr job has no plan, so its entry said nothing at all and the
    # Recent-activity row was just a bare "done".
    #
    # `event` lets a job kind name its own history event the way transcodes
    # already do with 'transcoded' - a wall of generic 'done' rows cannot be
    # filtered by process, and the events dropdown stocks itself from what
    # exists here.
    # AND THE EVENT IS NAMED AFTER WHO DID IT, not after the fact that it
    # ended. `state` is 'done' for every kind that succeeds, so a decode, a
    # listen and a subtitle read all wrote a history row called 'done' - a
    # green pill saying nothing above a line saying "decodes cleanly at both
    # ends". The kind is the honest name and it is already here; the state is
    # on the job row, where anyone asking "did it succeed" will look.
    #
    # Only for 'done'. failed, skipped and cancelled ARE the event - what
    # happened to that job is the whole of what a reader wants from the pill.
    _ev = event or (job.kind if state == "done" and job.kind else state)
    # A FAILURE DOES NOT BORROW THE PLAN'S SENTENCE.
    #
    # Erik: "failed bubble should not be for already setup". The detail fell
    # back to plan.summary() for every state, so a job that failed with no
    # message of its own - _finish(job, "failed", 0, 0, str(e)) where the
    # exception carries no text - printed a red `failed` bubble over the words
    # "already set up correctly", which is the plan's description of what
    # nuarr had decided NOT to do. The most misleading line the panel could
    # have produced, and it read as the no-op itself having failed.
    #
    # The plan is what was intended; it can only speak for the states where
    # the intention was carried out. A failure says what went wrong, or says
    # that nothing was recorded.
    _bad = state in ("failed", "error", "cancelled")
    _detail = (note or (error or "").strip()
               or (f"{state} with no reason recorded" if _bad else "")) if _bad \
        else (note or (job.plan.summary() if job.plan else ""))
    if _row_existed:
        log_event(job.file_id, _ev, _detail, label=job.title)
    else:
        joblog.log(f"finished a job that was no longer in the queue "
                   f"({state}) - no history written", "debug", job.id)
    # AND THE LEDGER LEARNS WHAT WAS DONE. Only a success: a failed or skipped
    # job has not answered its question, and recording it as done at this rev
    # would stop the feeder ever offering the file again. See progress.py.
    if state == "done" and job.file_id:
        try:
            from . import progress as _pg
            _stage = {"transcode": "rewrite", "sub_ocr": "subocr"}.get(
                job.kind, job.kind)
            if _stage in _pg.STAGES:
                _pg.note(job.file_id, _stage, _detail)
        except Exception:                                    # noqa: BLE001
            pass


async def cancel_and_requeue(reason: str, timeout_s: float = 90.0) -> dict:
    """Stop everything in flight and put the work back on the queue.

    For the case where the MACHINE changed underneath a running encode - a GPU
    driver swap being the one that prompted this. ffmpeg holds the encoder open
    for the life of the process, so a job that started on the old driver is
    still talking to it: at best the encode finishes against a driver nothing
    else is using any more, at worst it dies mid-stream and lands in `error`
    with a message that blames the file rather than the driver.

    Two things it deliberately does NOT do:

      * It does not touch a job past the encode. `_DONE_ENCODING` stages mean
        the expensive part is finished and the output is sitting in the cache
        waiting to be moved into place - killing that throws away hours of
        real work to redo it identically. Same reasoning as
        recover_interrupted(), which is the sibling of this function for the
        restart case.

      * It does not mark anything `error`. The files go back to `eligible` and
        are re-planned from scratch, because a plan made under the old driver
        may have chosen an encoder that no longer exists.
    """
    victims = [(jid, w) for jid, w in list(RUNNING.items())
               if (w.stage or "") not in _DONE_ENCODING]
    spared = len(RUNNING) - len(victims)
    if not victims:
        return {"cancelled": 0, "requeued": 0, "spared": spared,
                "message": "nothing was running that needed interrupting"}

    joblog.log(f"{reason}: stopping {len(victims)} running "
               f"{'job' if len(victims) == 1 else 'jobs'} and requeuing them"
               + (f" ({spared} already past the encode, left alone)"
                  if spared else ""), "warn")

    # Take path/title from the Job we already hold rather than re-reading the
    # files table: the row is about to be rewritten, and these are the exact
    # values the job was running with.
    work = [(w.job.file_id, w.job.path, w.job.title or "")
            for _, w in victims if getattr(w.job, "file_id", None)]
    file_ids = [f for f, _p, _t in work]
    for jid, _w in victims:
        try:
            await cancel(jid)
        except Exception as e:                                  # noqa: BLE001
            joblog.log(f"could not cancel {jid}: {type(e).__name__}: {e}",
                       "debug")

    # Let the workers notice the kill and run their own cleanup - temp files,
    # the cache entry, the `cancelled` row. Requeuing before that finishes
    # would race the _finish() write and leave the job row in the wrong state.
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if not any(jid in RUNNING for jid, _ in victims):
            break
        await asyncio.sleep(0.5)

    def _reset() -> int:
        if not file_ids:
            return 0
        ph = ",".join("?" * len(file_ids))
        with cursor() as cur:
            # Drop any queued plan for these files too: it was made under the
            # old conditions, which is the whole reason we are here.
            cur.execute(f"DELETE FROM jobs WHERE state='queued' "
                        f"AND file_id IN ({ph})", tuple(file_ids))
            cur.execute(
                f"UPDATE files SET state='eligible', state_reason=? "
                f"WHERE id IN ({ph}) AND state!='deleted'",
                (f"requeued: {reason}", *file_ids))
            return cur.rowcount or 0

    await asyncio.to_thread(_reset)

    requeued = 0
    for fid, path, title in work:
        try:
            await enqueue(fid, path, title, source="driver-change")
            requeued += 1
        except NothingToDo:
            # Re-planned and found nothing to do - a legitimate outcome, not a
            # failure. The file stays where the planner put it.
            pass
        except ValueError:
            # "already queued or running" - something beat us to it.
            pass
        except Exception as e:                                  # noqa: BLE001
            joblog.log(f"requeue failed for {path}: "
                       f"{type(e).__name__}: {e}", "debug")

    joblog.log(f"{len(victims)} stopped, {requeued} requeued", "ok")
    return {"cancelled": len(victims), "requeued": requeued, "spared": spared}


async def cancel(job_id: str) -> bool:
    w = RUNNING.get(job_id)
    if not w:
        with cursor() as cur:
            cur.execute("UPDATE jobs SET state='cancelled', finished_at=? "
                        "WHERE job_id=? AND state='queued'", (time.time(), job_id))
            if cur.rowcount:
                joblog.log("removed from queue", "warn", job_id)
                return True
        return False
    w.cancelled = True
    joblog.log("cancel requested - killing ffmpeg", "warn", job_id)
    try:
        if w.proc:
            w.proc.kill()
    except Exception:
        pass
    return True


# --------------------------------------------- subtitles ffmpeg cannot read ---
# A SUBTITLE STREAM WITH NO CODEC NAME AT ALL.
#
# Not the same problem as mov_text below, though it produces the identical
# error. mov_text is a codec ffmpeg reads perfectly and Matroska cannot store,
# so converting it to srt is enough. These tracks are ones ffmpeg's MATROSKA
# DEMUXER does not map on the way IN: ffprobe reports codec_name null and
# codec_tag [0][0][0][0], and the muxer then refuses with
#
#   [matroska] Subtitle codec 0 is not supported.
#   [out#0/matroska] Could not write header: Function not implemented
#
# which exits -40 and kills the whole graph before a frame is written.
#
# Found on this library as S_TEXT/WEBVTT, which mkvmerge reads happily and
# ffmpeg does not. Two files, four tracks - but one of them was the ONLY
# English subtitle on a Cantonese film, so dropping the track is a real loss
# and rescue is worth the extra step. mkvextract writes the track out as a
# standalone .vtt, and ffmpeg reads THAT without complaint; it is only the
# in-container mapping that is missing.
def unreadable_subs(plan) -> set[int]:
    """Kept subtitle indices whose codec ffmpeg did not recognise."""
    codecs = getattr(plan, "sub_codecs", None) or []
    return {i for i in getattr(plan, "keep_subs", []) or []
            if i != getattr(plan, "burn_index", None)
            and i < len(codecs) and not (codecs[i] or "").strip()}


def _mkvextract_exe() -> str:
    for p in (r"C:\Program Files\MKVToolNix\mkvextract.exe",
              r"C:\Program Files (x86)\MKVToolNix\mkvextract.exe"):
        if os.path.exists(p):
            return p
    return "mkvextract"


def _mkvextract_progress(cmd: list[str], on_frac) -> None:
    """Run mkvextract, reporting its own percentage as it goes.

    mkvextract writes "Progress: 42%" lines, so the bar on the card is the
    tool's real position rather than a spinner pretending to be one. It has to
    read the whole container to find the track, so on a 4 GB source this is
    seconds of apparently-nothing otherwise.
    """
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
                         bufsize=1,
            startupinfo=hidden_si())
    tail: collections.deque[str] = collections.deque(maxlen=8)
    try:
        for line in p.stdout or ():
            line = line.strip()
            if not line:
                continue
            tail.append(line)
            m = re.search(r"Progress:\s*(\d+)%", line)
            if m and on_frac:
                on_frac(int(m.group(1)) / 100.0)
    finally:
        rc = p.wait()
    if rc != 0:
        raise RuntimeError(f"mkvextract exited {rc}: {' | '.join(tail)[:200]}")


def rescue_subs(src: str, plan, workdir: str, job_id: str = "",
                on_progress=None) -> list[dict]:
    """Pull out the tracks ffmpeg cannot read and convert them to SRT.

    Returns [{"srt": path, "name": label}] shaped for subocr.embed(), so these
    ride the SAME post-encode mkvmerge pass the OCR subtitles use rather than
    being spliced into the encode command. That is a deliberate reuse: the
    comment on that embed explains why extra ffmpeg inputs are not welcome in
    build_ffmpeg, and the reasoning applies here unchanged.

    Never raises. A rescue that fails costs the subtitle track; a rescue that
    throws would cost the whole job, and the job is the more valuable of the
    two.
    """
    want = sorted(unreadable_subs(plan))
    if not want:
        return []
    # The plan records sub_codecs but not languages, and a rescued track with
    # no language tag is one Plex will not offer to anybody. mkvmerge is being
    # asked for the track table anyway, and it has both.
    table = _mkv_sub_tracks(src)
    out: list[dict] = []

    # Progress is reported across ALL the tracks being rescued, not per track,
    # so a file with three of them shows one bar going to 100% once rather than
    # three bars each racing to 100%.
    def _report(done: int, frac: float, stage: str) -> None:
        if on_progress:
            on_progress((done + max(0.0, min(1.0, frac))) / len(want), stage)

    for n, i in enumerate(want):
        stem = os.path.join(workdir, f"{job_id or 'rescue'}.s{i}")
        vtt, srt = stem + ".vtt", stem + ".srt"
        info = table[i] if i < len(table) else {}
        lang = info.get("lang") or "und"
        label = info.get("name") or f"Subtitles ({lang})"
        try:
            # mkvextract counts ALL tracks together, not subtitles separately,
            # so the subtitle-relative index has to be resolved against the
            # file's own track table rather than assumed.
            tid = info.get("id")
            if tid is None:
                raise RuntimeError("no matching subtitle track in the container")
            _report(n, 0.0, f"extracting the {lang} subtitle track")
            _mkvextract_progress(
                [_mkvextract_exe(), src, "tracks", f"{tid}:{vtt}"],
                lambda f, _n=n: _report(_n, f * 0.9,
                                        f"extracting the {lang} subtitle track"))
            # The conversion is a text pass over a file measured in kilobytes -
            # it finishes faster than a poll, so it gets the last tenth of the
            # bar rather than a percentage of its own.
            _report(n, 0.9, f"converting the {lang} subtitle to SRT")
            subprocess.run([_ffmpeg_exe(), "-hide_banner", "-y", "-nostdin",
                            "-i", vtt, "-c:s", "srt", srt],
                           capture_output=True, timeout=600,
                           creationflags=NO_WINDOW, check=True,
            startupinfo=hidden_si())
            _report(n, 1.0, f"converting the {lang} subtitle to SRT")
            if os.path.getsize(srt) > 0:
                out.append({"srt": srt, "name": label, "lang": lang})
                joblog.log(f"rescued subtitle {i} ({lang}) — ffmpeg cannot read "
                           f"it from the container, so it was extracted and "
                           f"converted to SRT", "ok", job_id)
        except Exception as e:
            joblog.log(f"could not rescue subtitle {i} ({lang}): "
                       f"{type(e).__name__}: {e}. The file will be processed "
                       f"without that track rather than failing.", "warn", job_id)
        finally:
            if os.path.exists(vtt):
                try:
                    os.remove(vtt)
                except OSError:
                    pass
    return out


def _mkv_sub_tracks(src: str) -> list[dict]:
    """Subtitle tracks in ffmpeg's order, with the container id, lang and name.

    ffprobe's `s:N` index and mkvextract's track id are different numbers -
    mkvextract counts video and audio in the same sequence - so extracting
    "track 2" because ffmpeg called it subtitle 2 would pull out the wrong
    stream, or an audio track.
    """
    try:
        pr = subprocess.run([_mkvextract_exe().replace("mkvextract", "mkvmerge"),
                             "-J", src], capture_output=True, text=True, encoding="utf-8",
                            timeout=120, creationflags=NO_WINDOW, errors="replace",
            startupinfo=hidden_si())
        tracks = json.loads(pr.stdout).get("tracks") or []
    except Exception:
        return []
    out = []
    for t in tracks:
        if t.get("type") != "subtitles":
            continue
        p = t.get("properties") or {}
        out.append({"id": t.get("id"), "lang": p.get("language") or "",
                    "name": p.get("track_name") or ""})
    return out


def _library_of_file(file_id: int) -> str | None:
    """Which library a job's file belongs to.

    The subtitle settings are per library and the job row does not carry the
    name, so it is looked up once per OCR job - a single indexed read against
    a decision that then governs the whole pass.
    """
    if not file_id:
        return None
    try:
        with cursor() as cur:
            r = cur.execute("SELECT library FROM files WHERE id=?",
                            (file_id,)).fetchone()
        return (r["library"] if r else None) or None
    except Exception:                                    # noqa: BLE001
        return None


# ---------------------------------------------------------------- ffmpeg ---
def _filter_path(path: str) -> str:
    r"""A file path as a filter option value, escaped for BOTH parsers.

    QUOTING IS NOT ENOUGH. This was subtitles='P\:/...', which breaks on the
    first apostrophe in the path - "Doesn't", "Adventurer's" - closing the quote
    early; 13 shrink jobs failed on exactly that on 2026-10-21. ffmpeg reads a
    -vf value twice: the filtergraph parser (specials \ ' [ ] , ;) and then
    the filter's option parser (specials \ ' :). Escaping each layer in turn,
    with no quotes, survives any of those characters - measured on the
    failing file.
    """
    def esc(s: str, chars: str) -> str:
        return "".join("\\" + c if c in chars else c for c in s)
    return esc(esc(path.replace("\\", "/"), "\\':"), "\\'[],;")


def venc_tail(plan, tgt: dict, fam: str) -> list:
    r"""The bitrate cap and the NVENC extras: what follows the quality flags.

    ONE PLACE, BECAUSE THE SAMPLES MUST BE THE SAME ENCODE AS THE FILE. The
    quality search used to encode its samples with the quality flags alone,
    while the job added B-frames, spatial and temporal AQ and a 20-frame
    lookahead. Measured on ZENSHU S01E03 (2026-11-14): the samples came out at
    1.2 Mbps at CQ 27 and the file at 2.5 - the search was scoring, and
    sizing, an encode nobody ran.
    """
    a: list = []
    C = rules.CONFIG
    src_mbps = getattr(plan, "source_mbps", 0) or 0
    mf = float(tgt.get("maxrate_factor", C["maxrateFactor"]) or 0)
    mfl = float(tgt.get("maxrate_floor_mbps", C["maxrateFloorMbps"]) or 0)
    if mf > 0 and src_mbps > 0:
        cap = max(src_mbps * mf, mfl)
        a += ["-maxrate:v", f"{cap:.1f}M", "-bufsize", f"{cap * 2:.1f}M"]
    # NVENC-ONLY EXTRAS. -b_ref_mode, -spatial-aq and -rc-lookahead are
    # NVENC option names; libx265 rejects them outright and the encode
    # dies before the first frame. They only ever meant "tune NVENC", so
    # they only ever go to NVENC.
    extra = tgt.get("extra") or C["nvencExtra"].get(plan.target or "h264", "")
    if extra and fam == "nvenc":
        a += shlex.split(extra)
    return a


def build_ffmpeg(src: str, dst: str, plan, duration: float,
                 probe: dict | None = None) -> list[str]:
    """Translate a plan into an ffmpeg command.

    Deliberately explicit rather than clever: the exact command is written to
    the job log, so when an encode looks wrong you can copy the line and run it
    by hand.
    """
    C = rules.CONFIG
    # -progress writes key=value lines terminated by NEWLINE to stdout.
    # The default stats line ends with a CARRIAGE RETURN, so readline() blocks
    # until the process exits - which is why progress sat at 0% for minutes on
    # a long remux. -nostats silences the unparseable version.
    a: list[str] = [_ffmpeg_exe(), "-hide_banner", "-y", "-nostdin",
                    "-nostats", "-progress", "pipe:1"]

    # Hardware DECODE only makes sense when something is being encoded. On a
    # stream copy there is no decode step at all, so -hwaccel cuda just
    # initialises a CUDA context per process, costs startup time, and holds
    # driver resources the encode pool could be using. Copy jobs were carrying
    # it for no benefit.
    # CAN THE FRAMES STAY ON THE CARD FOR THE WHOLE JOB?
    #
    # Three things have to be true, and every one of them is checkable here
    # rather than hopeful:
    #
    #   nothing filters   burning signs uses overlay/scale2ref or libass, and
    #                     all of those need a frame the CPU can address. Hand
    #                     them a CUDA surface and ffmpeg stops with "Function
    #                     not implemented" before the first packet.
    #   the depth matches the encoder cannot convert 8-bit surfaces into a
    #                     10-bit encode without somewhere to do the
    #                     conversion. The planner only asks for 10-bit on a
    #                     10-bit source, but the codecs page's manual
    #                     re-encode can ask by hand.
    #   somebody measured it
    #                     encoders.FAMILIES carries a zero-copy format only
    #                     for the family it has been measured on.
    #
    # When they are, this is -76% to -85% of the CPU an encode costs, with
    # the output identical - see encoders.decode_args.
    _burn = getattr(plan, "burn_index", None)
    _on_card = False
    _upconv = False
    # A TEXT BURN ON AN 8-BIT SOURCE GOING TO 10-BIT: libass still needs the
    # frame in system memory, but the widening after it does not. It used to
    # be format=yuv420p10le on the CPU, then a second conversion to p010le for
    # the encoder; now the burned 8-bit frame is sent up once and scale_cuda
    # widens it on the card. Measured 2026-11-16 on 90 s of a 1080p episode
    # (Yuri on Ice, signs track): 39.9 cpu-s -> 25.9 (-35 %), same bytes out,
    # wall the same or a little better (the shared NVENC was the limit).
    _burn_widen = False
    if plan.encode and (C["hwDecode"] if "hwDecode" in C else True):
        # THE DECODER MUST MATCH THE ENCODER'S FAMILY. Handing CUDA frames to
        # an AMF or QuickSync encoder forces a download and re-upload of every
        # frame, which is slower than never accelerating the decode at all -
        # and a CPU encode wants no hardware decode surface in the first place.
        _fam = (getattr(plan, "venc", None) or {}).get("family") or "nvenc"
        _src10 = False
        _vs: dict = {}
        try:
            _vs = next((x for x in (probe or {}).get("streams", [])
                        if x.get("codec_type") == "video"), None) or {}
            _src10 = ("10" in (_vs.get("pix_fmt") or "")
                      or str(_vs.get("bits_per_raw_sample") or "") == "10")
        except Exception:                                # noqa: BLE001
            _src10 = False
        # AN 8-BIT SOURCE GOING TO 10-BIT USED TO BE THE EXCEPTION, and it is
        # the common case: every anime HEVC conversion is 8-bit H.264 in,
        # 10-bit HEVC out, and each one pulled every frame back to system
        # memory for the CPU to widen. scale_cuda=format=p010le widens it on
        # the card instead. Measured, 90 s of a 1080p episode, same output
        # bytes: 16.1 cpu-s -> 2.6 (-84%), wall unchanged. Only ever for the
        # nvenc family - decode_args declines the on-card flag for the others
        # and _on_card is cleared below when it did.
        _upconv = (_burn is None and bool(getattr(plan, "ten_bit", False))
                   and not _src10 and _fam == "nvenc")
        _on_card = (_burn is None
                    and (bool(getattr(plan, "ten_bit", False)) == _src10 or _upconv))
        try:
            from . import encoders as _enc
            a += _enc.decode_args(_fam, True, _on_card)
            # It is only on the card if the family actually had a format for
            # it - decode_args silently declines for the unmeasured ones, and
            # video_args below must not then drop -pix_fmt.
            _on_card = _on_card and "-hwaccel_output_format" in a
        except Exception:                                # noqa: BLE001
            a += ["-hwaccel", "cuda"]
            _on_card = False
        _upconv = _upconv and _on_card
        _burn_widen = (_burn is not None and not getattr(plan, "burn_image", False)
                       and bool(getattr(plan, "ten_bit", False)) and not _src10
                       and _fam == "nvenc" and "-hwaccel" in a)
        if _burn_widen:
            a += ["-init_hw_device", "cuda=nuarrcu", "-filter_hw_device", "nuarrcu"]
        # SAY WHICH OF THE FOUR DECODE PATHS THIS IS, on the plan, for the
        # card. The chip's sentence used to claim the decode was on the same
        # silicon as the encode for every one of them; only this function
        # knows which it actually is.
        try:
            _can, _why_not = _enc.nvdec_can(_vs) if _vs else (True, "")
            if not _can:
                plan.decode_hw = f"decoded in software - {_why_not}"
            elif _on_card and _upconv:
                plan.decode_hw = ("decoded on the card, widened to 10-bit "
                                  "there - nothing crosses to system memory")
            elif _on_card:
                plan.decode_hw = ("decoded on the card, and the frames stay "
                                  "there - nothing crosses to system memory")
            else:
                plan.decode_hw = ("decoded on the card, pulled back to system "
                                  "memory for the filter, sent up again to "
                                  "encode")
        except Exception:                                # noqa: BLE001
            pass
    elif plan.encode:
        try:
            plan.decode_hw = "decoded in software - hardware decode is off"
        except Exception:                                # noqa: BLE001
            pass
    a += ["-i", src]

    if plan.encode:
        # THE PLAN'S OWN SETTINGS, not a fresh lookup. Codec settings are per
        # library now, and this function has a source path and a plan - it does
        # not know which library the file belongs to. decide() stamped what it
        # decided with, so the command cannot disagree with the plan that was
        # shown in the queue. A plan stored before venc existed has none, and
        # falls back to the global constants so old queued jobs still run.
        tgt = dict(C["videoTargets"][plan.target or "h264"])
        tgt.update(getattr(plan, "venc", None) or {})
        # BURN THE SIGNS/FORCED TRACK INTO THE PICTURE.
        # This was planned but never emitted: the chosen subtitle was simply
        # dropped from the output, so a "burn" plan silently DELETED the forced
        # track instead of painting it in. Image subs go through overlay (with
        # scale2ref so a 1080p PGS over a 720p encode fits); text subs use the
        # subtitles filter.
        burn = _burn
        # KEEP 10-BIT ALL THE WAY THROUGH THE CHAIN.
        #
        # Asking the encoder for p010le is not enough on its own. If a filter
        # has already converted to 8-bit, the encoder just pads what it was
        # handed and writes a 10-bit file carrying 8-bit information - the
        # banding is already baked in and the tag is a lie. The depth has to
        # survive the FILTERS, which is where it was being lost: overlay
        # defaults to 8-bit, and burning a signs/songs track is routine on
        # anime, which is exactly where the library showed it.
        ten = bool(getattr(plan, "ten_bit", False))
        if burn is not None:
            if getattr(plan, "burn_image", False):
                ov = "overlay=format=yuv420p10" if ten else "overlay"
                fc = (f"[0:s:{burn}][0:v:0]scale2ref[sp][vp];[vp][sp]{ov}[v]"
                      if C["scalePgsToVideo"] else
                      f"[0:v:0][0:s:{burn}]{ov}[v]")
                a += ["-filter_complex", fc, "-map", "[v]"]
            else:
                vf = f"subtitles={_filter_path(src)}:si={burn}"
                if _burn_widen:
                    # see _burn_widen above: widen on the card, not the CPU
                    vf += ",hwupload_cuda,scale_cuda=format=p010le"
                elif ten:
                    # libass composites in 8-bit RGB regardless, so this cannot
                    # make the SUBTITLE 10-bit - it puts the picture back into
                    # 10-bit before the encoder so the video itself is
                    # quantised at 10-bit precision rather than 8.
                    vf += ",format=yuv420p10le"
                a += ["-map", "0:v:0", "-vf", vf]
        else:
            a += ["-map", "0:v:0"]
            if _upconv:
                # the widening the CPU used to do - see _upconv above
                a += ["-vf", "scale_cuda=format=p010le"]
        # THE QUALITY FLAGS ARE NOT PORTABLE. -rc vbr -cq is NVENC's spelling;
        # libx265 wants -crf, QuickSync -global_quality, AMF -rc cqp with a
        # quantiser per frame type. And 10-bit is p010le on the hardware
        # encoders but yuv420p10le in software. encoders.video_args owns that
        # table so this builder does not grow a branch per family.
        _fam = tgt.get("family") or "nvenc"
        _codec = "hevc" if (plan.target or "h264") == "h265" else "h264"
        try:
            from . import encoders as _enc
            a += _enc.video_args(_fam, _codec, int(tgt["cq"]),
                                 str(tgt["preset"]), ten, _on_card or _burn_widen)
        except Exception:                                # noqa: BLE001
            a += ["-c:v", tgt["encoder"], "-preset", tgt["preset"],
                  "-rc", "vbr", "-cq", str(tgt["cq"])]
            if ten:
                a += ["-pix_fmt", "p010le", "-profile:v", "main10"]
        # HDR SURVIVES THE ENCODE - it just has to be told to. Without these
        # the output carries PQ pixels under BT.709 tags and every player
        # renders it washed out, which is what "re-encoding loses the HDR"
        # always actually meant. See encoders.hdr_args.
        try:
            from . import encoders as _enc2
            vs = next((s for s in (probe or {}).get("streams", [])
                       if s.get("codec_type") == "video"), None)
            if vs:
                a += _enc2.hdr_args(vs, _fam)
        except Exception:                                # noqa: BLE001
            pass
        # CAP THE BITRATE AGAINST THE SOURCE.
        # The plugin does this and I had omitted it: a CQ encode of an already
        # efficient source balloons, because NVENC needs more bits than x264 for
        # the same CQ. The source is the quality ceiling anyway - bits above
        # ~1.5x add nothing. Without this, "shrink" jobs came out 30-50% LARGER.
        # ... and the NVENC extras - see venc_tail, which the quality search's
        # sample encodes use too, so both are the same encode.
        a += venc_tail(plan, tgt, _fam)
    else:
        a += ["-map", "0:v:0", "-c:v", "copy"]
        # Remove the Dolby Vision RPU NAL so it direct-plays as HDR10. This is
        # noqa: the DV comment continues below
        # a bitstream filter on a COPIED stream - no re-encode, no quality loss.
        # Without it the plan claimed to strip DV while the command was a plain
        # copy, so an 85 GB file was rewritten to achieve nothing.
        if getattr(plan, "strip_dv", False):
            a += ["-bsf:v", f"filter_units=remove_types={C['dvRemoveNalTypes']}"]
            if C["dvRetagHvc1"]:
                a += ["-tag:v", "hvc1"]

    # Audio: honour the per-track decisions instead of blanket -c:a copy.
    ops = {o["idx"]: o for o in getattr(plan, "audio_ops", [])}
    lang_tags = getattr(plan, "audio_lang_tags", None) or {}
    for out_i, src_i in enumerate(plan.keep_audio):
        a += ["-map", f"0:a:{src_i}?"]
        # NAME THE LANGUAGE ON A TRACK THAT HAS NONE. Container metadata, so it
        # rides along with whatever this job was doing anyway - a stream copy
        # stays a stream copy. Keyed on the SOURCE index because that is what
        # the planner saw; the output index is whatever it lands at here.
        if src_i in lang_tags:
            a += [f"-metadata:s:a:{out_i}", f"language={lang_tags[src_i]}"]
        op = ops.get(src_i, {"to": "copy"})
        if op["to"] == "copy":
            a += [f"-c:a:{out_i}", "copy"]
        else:
            # WHICHEVER AAC ENCODER THIS BUILD HAS. libfdk_aac when it is
            # there, with its low-pass moved up to 20 kHz - measured better
            # on dialogue, smaller, and 43% cheaper on the CPU, which is 94%
            # of what a repack costs. See encoders.aac_encoder.
            #
            # NO CHANNEL CONVERSION HAPPENS HERE, and that matters: libfdk
            # only takes s16, and ffmpeg's 5.1-to-stereo downmix applies its
            # clip-protection scaling (-7.66 dB) on the s16 path and not on
            # the float one. The AAC path is only ever reached for a source
            # of two channels or fewer, so there is no downmix to normalise -
            # if that ever changes, this is where it will go quiet.
            if op["to"] == "eac3":
                a += [f"-c:a:{out_i}", "eac3",
                      f"-b:a:{out_i}", f"{op.get('br', 640)}k"]
            else:
                from . import encoders as _enc_a
                _aenc, _aextra = _enc_a.aac_encoder()
                a += [f"-c:a:{out_i}", _aenc,
                      f"-b:a:{out_i}", f"{op.get('br', 640)}k"]
                # Per stream, so a file with one AAC track and one copied
                # does not hand the flag to the copy.
                for _i in range(0, len(_aextra), 2):
                    a += [f"{_aextra[_i]}:a:{out_i}", _aextra[_i + 1]]
            # SAY WHAT THE TRACK BECOMES, not what it was. The planner works
            # out the wording and refuses to touch a title carrying anything
            # it cannot regenerate - see rules.audio_title(). Container
            # metadata, so it costs nothing on a job already rewriting this
            # stream.
            if op.get("title"):
                a += [f"-metadata:s:a:{out_i}", f"title={op['title']}"]
            if op.get("ch"):
                # -ac:a:N, NOT -ac:N. This one character destroyed surround
                # audio, silently, on every re-encode that kept a 5.1 track.
                #
                # ffmpeg stream specifiers come in two forms: `a:N` means "the
                # Nth AUDIO stream", while a bare `N` means "output stream N",
                # counting the video. -c:a: and -b:a: above use the first form.
                # -ac used the second, so the indices were off by one stream:
                #
                #   -ac:0 6   -> output stream 0 = the VIDEO, silently ignored
                #   -ac:1 2   -> output stream 1 = the FIRST AUDIO track
                #
                # so the 5.1 track received the stereo setting intended for the
                # track after it, and the last track received nothing. Verified
                # on S01E09: planned "truehd 6ch -> E-AC3", ffprobe of the
                # committed file reported `eac3, 2, stereo` at 640 kbps - the
                # bitrate for 5.1 (correctly applied, because -b:a: has the
                # qualifier) spent on a downmixed stereo track, which is the
                # tell that the two option families disagreed.
                #
                # ffmpeg reports none of this as an error: an unused option on
                # a video stream is not a warning, and a downmix is a legal
                # request. The only visible trace was Sonarr renaming the file
                # from [TrueHD 5.1] to [EAC3 2.0] afterwards.
                a += [f"-ac:a:{out_i}", str(op["ch"])]

    out_sub = 0
    for i in plan.keep_subs:
        if i == plan.burn_index:
            continue                       # it is painted into the picture now
        if i in unreadable_subs(plan):
            continue                       # ffmpeg cannot read it; rescued later
        a += ["-map", f"0:s:{i}?"]
        # DISPOSITION FLAGS. Also planned but never emitted before.
        # A default/forced IMAGE sub makes Plex burn it on the CPU at playback,
        # which is the transcode we are trying to avoid - so clear those. And
        # when no English audio survives, the chosen dialogue sub has to be
        # flagged default or Plex shows nothing over the Japanese track.
        if i in getattr(plan, "clear_flags", []):
            a += [f"-disposition:s:{out_sub}", "0"]
        elif i == getattr(plan, "default_sub", None):
            a += [f"-disposition:s:{out_sub}", "default"]
        elif i == getattr(plan, "forced_sub", None):
            # forced+default together: 'forced' is what the track IS, 'default'
            # is what makes Plex show it without being asked. Either alone
            # leaves signs and foreign lines waiting for someone to go and
            # select them, which defeats the point of a forced track.
            a += [f"-disposition:s:{out_sub}", "forced+default"]
        else:
            # EVERY kept subtitle gets its flags stated EXPLICITLY, not merely
            # copied. The Jellyfin ffmpeg build was caught inventing default=1
            # on the first subtitle of a remux regardless of -default_mode
            # (verified: source subs carried no default, output did) - which
            # planted the exact "sub auto-shows over English audio" violation
            # on the pipeline's own output, and a second full pass then ran
            # only to clear it. Asserting the source's flags per stream is the
            # one thing the muxer cannot override. Plans stored before
            # sub_disps existed fall through to the old copy behaviour.
            disps = getattr(plan, "sub_disps", None) or []
            if i < len(disps) and disps[i]:
                a += [f"-disposition:s:{out_sub}", disps[i]]
        out_sub += 1

    # SUBTITLE CODEC: copy, EXCEPT the ones Matroska cannot hold.
    #
    # mov_text is an MP4-only format. Copying it into MKV fails outright with
    # "Subtitle codec 94213 is not supported", and because that kills the muxer
    # the whole filter graph collapses - which surfaced as a completely
    # unrelated-looking AUDIO error:
    #
    #   [af#0:1] Error sending frames to consumers: Function not implemented
    #   Task finished with error code: -40
    #
    # so the job read as an audio-conversion fault when the audio was fine.
    # Every mp4 source with embedded soft subs hits this; the plan for these is
    # "remux to mkv", so it is a guaranteed failure for that whole class.
    #
    # Both formats are plain timed text, so srt carries the same content. Only
    # the text formats are converted - image subs (PGS, VobSub) copy fine into
    # Matroska and must NOT be sent through a text encoder.
    _MP4_ONLY_TEXT = {"mov_text", "text", "tx3g"}
    codecs = getattr(plan, "sub_codecs", None) or []
    kept = [i for i in plan.keep_subs
            if i != plan.burn_index and i not in unreadable_subs(plan)]
    if not kept:
        a += ["-c:s", "copy"]
    else:
        for out_pos, i in enumerate(kept):
            name = codecs[i] if i < len(codecs) else ""
            # srt for the MP4-only text formats, copy for everything else.
            # Image subs (PGS, VobSub) go into Matroska untouched and must NOT
            # be handed to a text encoder.
            a += [f"-c:s:{out_pos}", "srt" if name in _MP4_ONLY_TEXT else "copy"]

    # Cap runtime so a runaway far-future frame cannot produce the 1193-hour
    # duration corruption seen on PGS-burn re-encodes.
    if plan.encode and C["trimToRealDuration"] and duration:
        a += ["-t", str(round(duration + C["trimBufferSec"], 3))]

    a += ["-map_metadata", "0", "-map_chapters", "0", dst]
    return a


def _bg_io() -> tuple:
    """(read, write) the background fixers are moving right now.

    THE POOL LINE HAS THE SAME PROBLEM THE DISK ROWS HAD. It sums the workers,
    which is every byte nuarr moves THROUGH THE QUEUE - so a sweep rewriting
    four hundred files showed the pool as doing nothing on nuarr's behalf
    while it did exactly that.
    """
    try:
        from . import idle as _idle
        ts = _idle.tasks()
        return (sum(t["read_bps"] for t in ts),
                sum(t["write_bps"] for t in ts))
    except Exception:                                            # noqa: BLE001
        return (0.0, 0.0)


def _io_by_disk(workers: list["Worker"]) -> list[dict]:
    """Group live throughput by pool disk, busiest first."""
    agg: dict[str, dict] = {}
    for w in workers:
        d = w.disk or "?"
        e = agg.setdefault(d, {"disk": d, "jobs": 0, "read_bps": 0.0,
                               "write_bps": 0.0})
        e["jobs"] += 1
        e["read_bps"] += w.read_bps
        e["write_bps"] += w.write_bps
        # WHAT EACH JOB IS DOING, for the disk row's hover. A count says a
        # spindle has a job; it does not say the job has been waiting on
        # DrivePool for half an hour, which is the thing worth knowing.
        e.setdefault("jobs_detail", []).append({
            "job_id": w.job.id,
            "title": w.job.title or os.path.basename(w.job.path),
            "file": os.path.basename(w.job.path),
            "pool": w.pool, "stage": w.stage,
            "stage_s": round(time.time() - w.stage_at) if w.stage_at else 0,
            "elapsed_s": round(time.time() - w.started_at),
            "progress": round(w.progress or 0.0, 3),
            "paused_for_viewer": bool(getattr(w, "paused_for_viewer", False)),
            "paused_for_load": bool(getattr(w, "paused_for_load", False)
                                    or getattr(w, "paused_for_others", False)),
            "paused_for_others": bool(getattr(w, "paused_for_others", False)),
            "paused_for_cap": _FROZEN_KIND.get(getattr(getattr(w, "job", None), "id", ""), "") == "cap",
            "pace_factor": float(getattr(w, "pace_factor", 0.0) or 0.0),
            "pace_why": getattr(w, "pace_why", "") or "",
            "dest_disk": w.dest_disk, "stage_device": w.stage_device,
            "read_bps": round(w.read_bps), "write_bps": round(w.write_bps),
            "fps": round(w.fps, 1), "speed": round(w.speed, 2),
            **dict(zip(("eta_s", "eta_est"), w.eta_now())),
            "src_bytes": w.src_bytes, "out_bytes": w.out_bytes,
            "est_out_bytes": w.est_out_bytes,
            "commit_bytes": w.commit_bytes,
            "commit_total": getattr(w, "commit_total", None),
            "plan": w.job.plan.summary() if w.job.plan else "",
        })
    # THE QUEUE IS NOT THE ONLY THING NUARR RUNS. A background remux reads and
    # writes exactly like a job does, and the panel this feeds has one column
    # for "us" and one for "not us" - so leaving them out did not merely omit
    # them, it filed them under somebody else. They arrive in the same shape,
    # measured the same way, and merge into the same rows.
    try:
        from . import idle as _idle
        for disk, e2 in (_idle.by_disk() or {}).items():
            e = agg.setdefault(disk, {"disk": disk, "jobs": 0,
                                      "read_bps": 0.0, "write_bps": 0.0})
            e["jobs"] += int(e2.get("jobs") or 0)
            e["read_bps"] += float(e2.get("read_bps") or 0)
            e["write_bps"] += float(e2.get("write_bps") or 0)
            e.setdefault("jobs_detail", []).extend(e2.get("jobs_detail") or [])
    except Exception:                                            # noqa: BLE001
        pass
    out = []
    for e in agg.values():
        e["total_bps"] = round(e["read_bps"] + e["write_bps"])
        e["read_bps"] = round(e["read_bps"])
        e["write_bps"] = round(e["write_bps"])
        out.append(e)
    return sorted(out, key=lambda x: -x["total_bps"])


def _why_idle(workers, depth: int) -> dict:
    """What the Processing System panel should say when it is not moving.

    Only computed while the two processing pools are empty: a busy panel needs
    no explanation, and this walks the eligible files.
    """
    if any(getattr(w, "pool", "") in ("encode", "passthrough") for w in workers):
        return {}
    out: dict = {}
    try:
        from . import workers as _wcfg
        out["paused"] = sorted(set(_wcfg.paused()) & {"encode", "passthrough"})
    except Exception:                                        # noqa: BLE001
        out["paused"] = []
    out["hold"] = PAUSED_REASON or ""
    try:
        from . import precedence
        b = precedence.eligible_breakdown()
        out.update(eligible=int(b.get("total") or 0),
                   ready=int(b.get("ready") or 0),
                   waiting=dict(b.get("by") or {}),
                   queued_here=int(b.get("queued") or 0))
    except Exception as e:                                   # noqa: BLE001
        out["error"] = f"{type(e).__name__}"
    # THE OTHER POOLS ARE WORKING, and saying so matters: an idle processing
    # panel beside a busy box reads as a fault otherwise.
    els = {p: sum(1 for w in workers if getattr(w, "pool", "") == p)
           for p in ("subs", "subocr", "decode", "listen", "audio", "subread", "subtiming", "verify", "qwen")}
    out["elsewhere"] = {k: v for k, v in els.items() if v}
    out["queued_all"] = int(depth or 0)
    return out


def _relabel(job) -> None:
    """The job's name and path, brought up to date after a rename - on the
    worker card now and in the jobs row the Finished list reads later."""
    try:
        from .db import label_for
        t = label_for(file_id=job.file_id, path=job.path) or job.title
        job.title = t
        with cursor() as cur:
            cur.execute("UPDATE jobs SET title=?, path=? WHERE job_id=?", (t, job.path, job.id))
    except Exception:                                            # noqa: BLE001
        pass


def _oldest_first(rows: list) -> list:
    """LONGEST-RUNNING FIRST, NEW ONES BELOW. The Subtitle maker's card was
    appended after the queue's workers, so every encode or decode that started
    while a 20-minute subtitle run was going pushed it down the panel - the
    long item jumped every time something short began. Ordered by how long
    each has been running, a card keeps its place and newcomers join the end."""
    return sorted(rows, key=lambda w: -float(w.get("elapsed_s") or 0))


def _attach_qwenvl(rows: list) -> list:
    """THE VISION READER IS A STEP OF SOMEBODY'S OCR, not a job. While it is
    reading, its card folds into the job it reads for - the one whose file it
    names, else the one carrying an OCR - as a sub-row like the inline OCR's
    (Erik: "shouldn't QWENVL be a sub task just like SUBOCR"). Loaded and
    idle it has no parent and keeps its own small card, which is the only
    place the memory it still holds is shown."""
    vl = [r for r in rows if r.get("pool") == "qwenvl"]
    if not vl or (vl[0].get("doing") or {}).get("why") != "reading":
        return rows
    card = vl[0]
    fname = os.path.basename(str(card.get("file") or ""))
    parent = None
    for r in rows:
        if r is card or r.get("pool") == "qwenvl":
            continue
        if fname and os.path.basename(str(r.get("path") or r.get("file") or "")) == fname:
            parent = r
            break
    if parent is None:
        for r in rows:
            if r is not card and (r.get("sub_ocr_active") or r.get("pool") in ("subocr", "subread", "submake")):
                parent = r
                break
    if parent is None:
        return rows
    parent["qwenvl"] = {"stage": card.get("stage") or "", "progress": float(card.get("progress") or 0),
                        "rate": card.get("rate"), "rate_unit": card.get("rate_unit"),
                        "tool": (card.get("doing") or {}).get("tool") or ""}
    return [r for r in rows if r is not card]


def _submake_running() -> list:
    """The Subtitle maker runs outside this queue; it is shown beside it."""
    out = []
    try:
        from . import submake
        out += submake.as_running()
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from . import qwenjudge
        out += qwenjudge.as_running()
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from . import subverify
        out += subverify.as_running()
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from . import subtiming
        out += subtiming.as_running()
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from . import groupscore
        out += groupscore.as_running()
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from . import qwenvl
        out += qwenvl.as_running()
    except Exception:                                            # noqa: BLE001
        pass
    # THE QUIET FIXERS, AS CARDS. Sidecar embeds, settling rewrites and the
    # rest were drawn only in the disk pop-ups; they move real bytes and
    # belong beside everything else that does.
    try:
        from . import idle as _idle
        for t in _idle.tasks():
            t = dict(t)
            t.setdefault("kind", "background")
            t.setdefault("fps", 0.0)
            t.setdefault("speed", 0.0)
            t.setdefault("io_bps", (t.get("read_bps") or 0) + (t.get("write_bps") or 0))
            t.setdefault("why_pool", f"{t.get('system') or 'background'} - a quiet fixer outside the queue")
            t.setdefault("doing", {"tool": t.get("system") or "", "hw": "disk", "why": t.get("stage") or ""})
            el = float(t.get("elapsed_s") or 0)
            pr = float(t.get("progress") or 0)
            t.setdefault("eta_s", round(el / pr - el) if 0.03 < pr < 1 else None)
            t.setdefault("eta_est", True)
            out.append(t)
    except Exception:                                            # noqa: BLE001
        pass
    return out


def live_snapshot() -> dict:
    """Just the moving parts, cheap enough to poll several times a second.

    snapshot() carries the Finished list - sixty rows, each with its plan
    unpacked into an actions array - plus the queue preview. None of that
    changes between two frames of a progress bar, and dragging it along was
    what kept the worker cards on a two-second heartbeat: the bar stepped
    rather than moved, and a job that finished mid-interval sat at a stale
    percentage until the next poll.

    This returns the running workers and the few counters drawn beside them.
    One COUNT against an indexed column is the whole database cost.
    """
    workers = list(RUNNING.values())
    for w in workers:
        w.sample_io()
    with cursor() as cur:
        depth = cur.execute(
            "SELECT COUNT(*) n FROM jobs WHERE state='queued'").fetchone()["n"]
    return {
        "running": _oldest_first(_attach_qwenvl([w.as_dict() for w in workers] + _submake_running())),
        "queued": depth,
        "overall": _overall(depth, workers),
        "io": {
            "read_bps": round(sum(w.read_bps for w in workers)
                              + _bg_io()[0]),
            "write_bps": round(sum(w.write_bps for w in workers)
                               + _bg_io()[1]),
            "total_bps": round(sum(w.read_bps + w.write_bps for w in workers)
                               + sum(_bg_io())),
            "by_disk": _io_by_disk(workers),
        },
        # WHY NOTHING IS BEING PROCESSED, asked only while nothing is. Five
        # different causes used to look identical - an empty panel - and the
        # newest one matters most: files that ARE eligible and are waiting on
        # a fact the plan needs. See precedence.py.
        "why_idle": _why_idle(workers, depth),
        "disk_waits": _live_disk_waits(workers),
        # HELD BY THE BOX RATHER THAN BY A DISK. Same shape, different
        # reason: the processor budget is full and this pool's next job is
        # priced above what is left.
        "cpu_waits": cpu_waits(),
        "cpu_budget": {"used": cpu_used(workers), "budget": _cpu_budget()},
        "io_throttled": bool(IO_THROTTLED.get("on")),
        "io_reason": IO_THROTTLED.get("reason") or "",
        # The disks still yielded - live viewers plus the IO_HOLD_S tail
        # after one leaves - so the strip can name a disk during the gap
        # between episodes instead of saying "unknown disk".
        "io_disks": sorted(_IO_SEEN),
        "buffer_hold": _buffer_hold_read()[0],
        "hold_why": _buffer_hold_read()[1],
        "io_low_jobs": [w.job.id for w in workers
                        if getattr(w, "io_low", False)],
        "plex_disks": sorted(_plex_disks_safe()),
        # Who is on each of those disks and what they are pulling, so the
        # panel can say how heavily a spindle is spoken for rather than just
        # that it is. See gate.plex_disk_detail().
        "plex_disk_detail": _plex_disk_detail_safe(),
        # PHYSICAL disk load, which is a different question from the "io" block
        # above. That one is nuarr's own per-job byte counters; this is what the
        # spindle itself is doing, including everything nuarr has no visibility
        # of - a viewer, a backup, a rebuild, another app. Carried on the 2 s
        # poll rather than its own, because the panel showing it repaints here.
        # A background ticker already keeps the samples fresh, so this only
        # reads them.
        "disk_load": _disk_load_safe(),
        "paused_reason": PAUSED_REASON,
        "capacity": {"encode": _capacity_now("encode"),
                     "passthrough": _capacity_now("passthrough"),
                     "subocr": _capacity_now("subocr"),
                     "subs": _capacity_now("subs"),
                     "audio": _capacity_now("audio"),
                     "decode": _capacity_now("decode"),
                     "listen": _capacity_now("listen"),
                     "subread": _capacity_now("subread"),
                     "submake": _capacity_now("submake"),
                     "subtiming": _capacity_now("subtiming"),
                     "verify": _capacity_now("verify"),
                     "qwen": _capacity_now("qwen")},
        "in_use": {"encode": _in_pool("encode"),
                   "passthrough": _in_pool("passthrough"),
                   "subocr": _in_pool("subocr"),
                   "subs": _in_pool("subs"),
                   "audio": _in_pool("audio"),
                   "decode": _in_pool("decode"),
                   "listen": _in_pool("listen"),
                   "subread": _in_pool("subread"),
                   "submake": _in_pool("submake"),
                   "subtiming": _in_pool("subtiming"),
                   "verify": _in_pool("verify"),
                   "qwen": _in_pool("qwen")},
        "paused": sorted(_wcfg.paused()),
        "subocr_inline": sum(1 for w in workers if w.sub_ocr_active),
        # How the recently-finished jobs ended, so a ghost card can say what
        # actually happened instead of assuming success. See FATE.
        "fate": dict(FATE), "fate_why": dict(FATE_WHY),
        "aftercare": {k: v for k, v in AFTERCARE.items() if time.time() - v.get("t0", 0) < 300},
        "live": True,          # tells the painter there is no recent/queue here
    }


def describe_row(r: dict) -> dict:
    """Give a finished job row its sentence, its actions and its pass.

    LIFTED OUT OF snapshot() SO THE HISTORY FEED CAN USE IT. The live feed
    read "Keeping the picture as-is - audio 0 (jpn): convert eac3 to AAC
    stereo ..." on a passthrough row while the history feed read "done" on
    the very same job, because only the live reader ever ran this. Erik's
    screenshot had both words on one screen. One reader, two callers.
    """
    # unpack the plan so the UI can explain WHY, not just what
    try:
        p = json.loads(r.pop("plan_json") or "{}")
        r["actions"] = p.get("actions") or []
    except Exception:
        p, r["actions"] = {}, []
    # WHAT HAPPENED FIRST, WHAT WAS INTENDED SECOND. A finished job knows
    # its own outcome - "decodes cleanly at both ends", "heard 2 of 2" -
    # and that is the sentence worth showing; the plan is the fallback for
    # a job whose handler records no summary.
    try:
        r["summary"] = (json.loads(r.get("result_json") or "{}")
                        .get("summary") or "")
    except Exception:
        r["summary"] = ""
    if not r["summary"]:
        # ONLY A TRANSCODE PLAN GOES THROUGH THE TRANSCODE READER. Keyed
        # on the shape - a summary of its own, and none of the three keys
        # only a rewrite plan carries - so the next reader pool is right
        # without anyone remembering to come back here. See
        # web._work_summary, which learned this first.
        _rewrite = ("needed" in p) or ("encode" in p) or ("audio_ops" in p)
        try:
            r["summary"] = (p.get("summary") or "") if (p and not _rewrite) \
                else (rules.plan_from_dict(p).summary() if p else "")
        except Exception:
            r["summary"] = p.get("summary") or ""
    # WHICH PASS THIS WAS, for the pill. See integrity._job_plan.
    if p.get("pass"):
        r["pass"] = int(p.get("pass") or 1)
        r["pass_label"] = p.get("pass_label") or ""
    r.pop("result_json", None)
    return r


def snapshot(recent_limit: int = 60) -> dict:
    """Live queue state.

    `recent_limit` is a parameter because this is polled every 2 s and the
    finished list was fixed at 300 rows - 160 KB per poll, most of it a history
    that had not changed. The Finished panel asks for the long list on demand.
    """
    with cursor() as cur:
        # file_id rides along so the Activity feed can tell a file that is
        # finished from one with work still queued against it - see the
        # `settled` test in renderDone.
        upcoming = [dict(r) for r in cur.execute(
            "SELECT job_id,file_id,title,kind,pool FROM jobs "
            " WHERE state='queued' ORDER BY priority, created_at LIMIT 25")]
        depth = cur.execute(
            "SELECT COUNT(*) n FROM jobs WHERE state='queued'").fetchone()["n"]
        # 'deferred' belongs in this list: the encode is over and the swap is
        # queued, but excluding the state made the job VANISH from the feed
        # for however long the commit waited - finished work with no row
        # anywhere. And the files join carries the CURRENT size, because a
        # skipped or cancelled job deliberately records no before/after
        # (nothing was transcoded) yet the file still has a size worth
        # showing instead of a dash.
        recent_done = [dict(r) for r in cur.execute(
            "SELECT j.job_id,j.file_id,j.title,j.state,j.size_before,j.size_after,"
            "j.error,j.finished_at,j.path,j.kind,j.pool,j.plan_json,"
            "j.result_json,f.size AS file_size,f.pool_disk,"
            "(SELECT event FROM history WHERE file_id=j.file_id "
            "   AND event IN ('imported','upgraded') "
            " ORDER BY at DESC LIMIT 1) AS landed FROM jobs j "
            "LEFT JOIN files f ON f.id=j.file_id "
            # +j.state: KEEP THE STATE INDEX OUT OF THIS. The planner, told
            # the six finished states average 56,000 rows each, gathered all
            # 166,000 of them through ix_jobs_state and sorted - 470 ms of
            # every dashboard poll. Walking ix_jobs_finished newest-first and
            # stopping at the limit is 0.5 ms; the unary plus is how SQLite is
            # told a column's index must not be used for that term.
            "WHERE +j.state IN ('done','failed','skipped','cancelled',"
            "'blocked','deferred') "
            "ORDER BY j.finished_at DESC LIMIT ?", (recent_limit,))]
    for r in recent_done:
        describe_row(r)
    workers = list(RUNNING.values())
    for w in workers:                  # refresh per-process read counters
        w.sample_io()
    _batch_reset_if_idle(depth, len(workers))
    return {
        "running": _oldest_first(_attach_qwenvl([w.as_dict() for w in workers] + _submake_running())),
        "queued": depth,
        "queue": upcoming,
        "recent": recent_done,
        "overall": _overall(depth, workers),
        # Pool-wide disk load. The per-job rates only make sense against the
        # total: four copies at 12 MB/s each is a saturated pool, not four slow
        # jobs, and that distinction decides whether adding workers helps.
        "io": {
            "read_bps": round(sum(w.read_bps for w in workers)
                              + _bg_io()[0]),
            "write_bps": round(sum(w.write_bps for w in workers)
                               + _bg_io()[1]),
            "total_bps": round(sum(w.read_bps + w.write_bps for w in workers)
                               + sum(_bg_io())),
            # PER DISK. Two jobs at 8 MB/s each on the same spindle is a
            # contended disk; the same two on different spindles is a pool
            # nowhere near its limit. The totals cannot distinguish them.
            "by_disk": _io_by_disk(workers),
        },
        # WHY NOTHING IS BEING PROCESSED - in the full snapshot as well as the
        # live one. The dashboard paints this panel from BOTH (the fast poll
        # hands over to the full one whenever a job starts or ends, which on
        # short jobs is nearly every second), so a field only one of them
        # carries is a field that blinks out.
        "why_idle": _why_idle(workers, depth),
        # Spindles where a queued job is deliberately held back. Built live so
        # the percentage matches the worker card for the job it names.
        "disk_waits": _live_disk_waits(workers),
        # HELD BY THE BOX RATHER THAN BY A DISK. Same shape, different
        # reason: the processor budget is full and this pool's next job is
        # priced above what is left.
        "cpu_waits": cpu_waits(),
        "cpu_budget": {"used": cpu_used(workers), "budget": _cpu_budget()},
        # Whether encoders are currently yielding the disk to a viewer, and
        # which spindles a viewer is on. Both belong here rather than only in
        # the gate: the gate answers "may jobs start", this answers "why is
        # this running job slower than usual", which is a different question
        # asked from a different panel.
        "io_throttled": bool(IO_THROTTLED.get("on")),
        "io_reason": IO_THROTTLED.get("reason") or "",
        # The disks still yielded - live viewers plus the IO_HOLD_S tail
        # after one leaves - so the strip can name a disk during the gap
        # between episodes instead of saying "unknown disk".
        "io_disks": sorted(_IO_SEEN),
        "buffer_hold": _buffer_hold_read()[0],
        "hold_why": _buffer_hold_read()[1],
        "io_low_jobs": [w.job.id for w in RUNNING.values()
                        if getattr(w, "io_low", False)],
        "plex_disks": sorted(_plex_disks_safe()),
        # Who is on each of those disks and what they are pulling, so the
        # panel can say how heavily a spindle is spoken for rather than just
        # that it is. See gate.plex_disk_detail().
        "plex_disk_detail": _plex_disk_detail_safe(),
        # ALSO HERE, not just in live_snapshot(). The fast poll only runs while
        # there is something to watch; an idle dashboard is driven entirely by
        # this one, which is exactly when the disks are most worth showing -
        # nothing of nuarr's is running, so anything the panel reports is
        # somebody else's load. Sending it from only one of the two left the
        # column reading "idle" on twelve genuinely busy disks.
        "disk_load": _disk_load_safe(),
        "paused_reason": PAUSED_REASON,
        "capacity": {"encode": _capacity_now("encode"),
                     "passthrough": _capacity_now("passthrough"),
                     "subocr": _capacity_now("subocr"),
                     "subs": _capacity_now("subs"),
                     "audio": _capacity_now("audio"),
                     "decode": _capacity_now("decode"),
                     "listen": _capacity_now("listen"),
                     "subread": _capacity_now("subread"),
                     "submake": _capacity_now("submake"),
                     "subtiming": _capacity_now("subtiming"),
                     "verify": _capacity_now("verify"),
                     "qwen": _capacity_now("qwen")},
        "in_use": {"encode": _in_pool("encode"),
                   "passthrough": _in_pool("passthrough"),
                   "subocr": _in_pool("subocr"),
                   "subs": _in_pool("subs"),
                   "audio": _in_pool("audio"),
                   "decode": _in_pool("decode"),
                   "listen": _in_pool("listen"),
                   "subread": _in_pool("subread"),
                   "submake": _in_pool("submake"),
                   "subtiming": _in_pool("subtiming"),
                   "verify": _in_pool("verify"),
                   "qwen": _in_pool("qwen")},
        "paused": sorted(_wcfg.paused()),
        # How much of the subocr figure above is running INSIDE a transcode
        # rather than as a job of its own. Same budget, different home, and the
        # header says so instead of leaving you to wonder why the count moves
        # with no subocr card on screen.
        "subocr_inline": sum(1 for w in RUNNING.values() if w.sub_ocr_active),
    }
