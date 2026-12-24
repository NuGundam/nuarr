r"""nuarr - the subtitle maker: English subtitles for a file that has none.

WHY. A raw - a film spoken in a language nobody here follows, with nothing to
read - had one remedy: blocklist it and hope another release has subtitles.
For a film only ever released one way there is no other release. Erik,
2026-10-14, on Sumikko Gurashi (one AMZN WEB-DL, no subtitles anywhere): make
them. submake_worker.py does the listening, reading and translating; this
module queues the work, runs one file at a time, and decides what happens to
the result.

THE RESULT FOLLOWS THE SUBTITLE RULES, NOT ITS OWN. The worker writes an
English sidecar beside the file - "<name>.en.srt", which Plex offers as
English straight away. Whether it then goes INSIDE the file is the library's
"embed sidecars" rule, the same switch every other sidecar answers to: on, and
subembed.embed_one takes it in with all its own guards (the language must be
one the library keeps, the file must be Matroska and not in use, the new file
is read back before the sidecar is recycled); off, and it stays a sidecar.

ONE AT A TIME, ON THE HEAVY LANE. Whisper large-v3, PaddleOCR and a 7B
language model are each gigabytes of GPU memory, loaded one after another in
one child process. Two of those at once, or one beside a Whisper install, is
how a box runs out of memory - heavy.py exists for exactly that, and a run
waits its turn there.

AN EXISTING ENGLISH SIDECAR IS NOT OVERWRITTEN unless asked: somebody may
have put a better one there by hand.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time

from . import heavy, joblog
from .config import DATA_DIR, NO_WINDOW
from .db import cursor, display_label, kv_get, kv_set

KV_QUEUE = "submake.queue"
KV_RECENT = "submake.recent"
KV_TRIED = "submake.tried"     # file_id -> {"ok", "skipped", "at", "why"}, kept for good
RECENT_KEEP = 40
LANE = "Subtitle maker"
RETRY_S = 6 * 3600          # a crashed run is offered again after this

STATE: dict = {"running": False, "file_id": None, "label": "", "stage": "", "pct": 0.0,
               "note": "", "started": 0.0, "waiting_for": ""}
_TASK: asyncio.Task | None = None
_PROC = None                   # the worker process while one runs
_STOPPED = False


def stop() -> bool:
    """Stop the file being made: the worker and anything it started."""
    global _STOPPED
    p = _PROC
    if p is None or p.returncode is not None:
        return False
    _STOPPED = True
    try:
        import subprocess
        subprocess.run(["taskkill", "/PID", str(p.pid), "/T", "/F"],
                       capture_output=True, creationflags=NO_WINDOW)
    except Exception:                                            # noqa: BLE001
        try:
            p.kill()
        except Exception:                                        # noqa: BLE001
            return False
    return True


def _queue() -> list:
    """What is waiting, read off the job queue (kind submake). The maker's
    own kv list is gone: a second queue beside the real one was how a make
    ran across an encode of the same file."""
    try:
        with cursor() as cur:
            rows = cur.execute("SELECT job_id, file_id, plan_json, created_at FROM jobs "
                               "WHERE kind='submake' AND state='queued' "
                               "ORDER BY priority, created_at").fetchall()
    except Exception:                                            # noqa: BLE001
        return []
    out = []
    for r in rows:
        try:
            pj = json.loads(r["plan_json"] or "{}")
        except Exception:                                        # noqa: BLE001
            pj = {}
        out.append({"file_id": int(r["file_id"] or 0), "overwrite": bool(pj.get("overwrite")),
                    "at": float(r["created_at"] or 0), "by": pj.get("by") or "you", "job_id": r["job_id"]})
    return out


def _save_queue(q: list) -> None:
    """Kept for the callers that still hand a list back; the rows live in the
    jobs table, so only removals mean anything here."""
    keep = {int(x["file_id"]) for x in q}
    for x in _queue():
        if int(x["file_id"]) not in keep:
            cancel(int(x["file_id"]))


def _recent() -> list:
    try:
        return json.loads(kv_get(KV_RECENT) or "[]")
    except Exception:                                            # noqa: BLE001
        return []


def _tried() -> dict:
    try:
        return json.loads(kv_get(KV_TRIED) or "{}")
    except Exception:                                            # noqa: BLE001
        return {}


# DUB SUBTITLES. Erik, 2026-11-18, on a Starbez JA+EN release that carries
# Crunchyroll's "Closed Caption" track: most anime subtitles are translated
# from the Japanese script, so with the English dub playing they do not line
# up with what is said. A dub make listens to the file's ENGLISH audio track
# and writes what the dub actor says, as a second track beside the release's
# own - never replacing it, never the default.
#
# THE NAME CARRIES "CC" ON PURPOSE. subembed sorts tracks into full / forced /
# SDH / marker by title, and subdupe removes the shorter of two tracks of the
# same language and kind. Named plainly, the dub track would be a "full"
# English twin of the release's translated track and one of them would be
# dropped; rules.SDH_TITLE_RE reads "CC" as the SDH kind, which is what the
# Crunchyroll dub caption tracks are too. Selection (subneed.dub_missing) only
# picks files with no SDH/CC/dub track already, so it has no twin there either.
DUB_TRACK = "English Dub CC (nuarr)"


def _tkey(file_id: int, dub: bool = False) -> str:
    return ("dub:" if dub else "") + str(int(file_id))


def dub_gate_many(file_ids: list) -> dict:
    """gate_many() for dub makes: 'none' | 'pending' | 'ok' | 'failed' | 'retry'."""
    q = {int(x["file_id"]) for x in _queue()}
    t = _tried()
    now = time.time()
    out = {}
    for fid in file_ids:
        fid = int(fid)
        if STATE.get("file_id") == fid or fid in q:
            out[fid] = "pending"
            continue
        tr = t.get(_tkey(fid, True))
        if not tr:
            out[fid] = "none"
        elif tr.get("ok"):
            out[fid] = "ok"
        elif tr.get("error"):
            out[fid] = "none" if now - float(tr.get("at") or 0) > RETRY_S else "retry"
        else:
            out[fid] = "failed"
    return out


def english_audio(path: str) -> int | None:
    """The ordinal (0:a:N) of the file's English dialogue track, or None."""
    import subprocess
    from .jobs import _ffprobe_exe
    try:
        raw = subprocess.run([_ffprobe_exe(), "-v", "error", "-select_streams", "a",
                              "-show_entries", "stream=index:stream_tags=language,title",
                              "-of", "json", path], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                             creationflags=NO_WINDOW).stdout
        streams = json.loads(raw or "{}").get("streams") or []
    except Exception:                                            # noqa: BLE001
        return None
    for i, st in enumerate(streams):
        tg = st.get("tags") or {}
        if str(tg.get("language") or "").lower() in ("eng", "en") \
                and "commentary" not in str(tg.get("title") or "").lower():
            return i
    return None


def _remember(row: dict) -> None:
    kv_set(KV_RECENT, json.dumps(([row] + _recent())[:RECENT_KEEP]))
    # THE OUTCOME PER FILE, KEPT FOR GOOD. The list above is the last forty;
    # the Raws check asks "has this file been tried, and how did it go"
    # about any file, at any age, before it may delete one.
    if row.get("file_id"):
        t = _tried()
        t[_tkey(row["file_id"], bool(row.get("dub")))] = {
            "ok": bool(row.get("ok")), "at": row.get("at") or time.time(),
            "skipped": "burned into the picture" in str(row.get("why") or ""),
            # A CRASH IS NOT AN ANSWER. Only "nothing was spoken or written"
            # says the file cannot be helped; a worker that died (WinError
            # 127, a missing model, an exception) says nothing about the file
            # and must never be what lets the Raws check delete it.
            "error": (not row.get("ok")
                      and "burned into the picture" not in str(row.get("why") or "")
                      and not str(row.get("why") or "").startswith("nothing was spoken")),
            "why": str(row.get("why") or "")[:200]}
        kv_set(KV_TRIED, json.dumps(t))


def gate_many(file_ids: list) -> dict:
    """gate() for a list, with the queue and the tried-record read once."""
    q = {int(x["file_id"]) for x in _queue()}
    t = _tried()
    now = time.time()
    out = {}
    for fid in file_ids:
        fid = int(fid)
        if STATE.get("file_id") == fid or fid in q:
            out[fid] = "pending"
            continue
        tr = t.get(str(fid))
        if not tr:
            out[fid] = "none"
        elif tr.get("ok"):
            out[fid] = "ok"
        elif tr.get("skipped"):
            out[fid] = "skipped"
        elif tr.get("error"):
            out[fid] = "none" if now - float(tr.get("at") or 0) > RETRY_S else "retry"
        else:
            out[fid] = "failed"
    return out


def gate(file_id: int) -> str:
    """Where the maker stands on this file, for a check that would delete it.

    'none'    never tried       'pending'  queued or being made now
    'ok'      subtitles made    'skipped'  English already burned in
    'failed'  tried, and there was nothing to make subtitles from
    'retry'   the worker itself failed - not a fact about the file; it is
              offered again ('none') once RETRY_S has passed
    """
    fid = int(file_id)
    if STATE.get("file_id") == fid or any(int(x["file_id"]) == fid for x in _queue()):
        return "pending"
    t = _tried().get(str(fid))
    if not t:
        return "none"
    if t.get("ok"):
        return "ok"
    if t.get("skipped"):
        return "skipped"
    if t.get("error"):
        return "none" if time.time() - float(t.get("at") or 0) > RETRY_S else "retry"
    return "failed"


def _row(file_id: int) -> dict | None:
    with cursor() as cur:
        r = cur.execute("SELECT id, path, library, title, season, episode, duration, "
                        "audio_langs FROM files WHERE id=?", (int(file_id),)).fetchone()
    return dict(r) if r else None


def _sidecar(path: str, ext: str = ".srt") -> str:
    return os.path.splitext(path)[0] + ".en" + ext


def _have_sidecar(path: str) -> bool:
    return any(os.path.exists(_sidecar(path, e)) for e in (".srt", ".ass"))


_TEXT_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text", "microdvd"}
_NOT_DIALOGUE = ("sign", "song", "forced", "karaoke", "op/ed", "commentary")


def _lname(code: str) -> str:
    try:
        from .submake_worker import lang_plan
        return lang_plan(code)["name"]
    except Exception:                                            # noqa: BLE001
        return code


def text_source(r: dict) -> dict | None:
    """A subtitle track in another language this file already has, as text.
    -> {"spec": "stream:N" | "file:path", "lang", "what"} or None.

    Inside the file first (ffprobe's stream index, which ffmpeg -map takes),
    then files beside it. Picture tracks are not text; tracks titled signs,
    songs or forced are not the dialogue; English and untagged are skipped -
    English needs nothing, and untagged could be anything."""
    import subprocess
    from .jobs import _ffprobe_exe
    try:
        raw = subprocess.run([_ffprobe_exe(), "-v", "error", "-select_streams", "s",
                              "-show_entries", "stream=index,codec_name:stream_tags=language,title:"
                              "stream_disposition=forced", "-of", "json", r["path"]],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                             creationflags=NO_WINDOW).stdout
        streams = json.loads(raw or "{}").get("streams") or []
    except Exception:                                            # noqa: BLE001
        streams = []
    best = None
    for st in streams:
        lang = str((st.get("tags") or {}).get("language") or "").lower()
        title = str((st.get("tags") or {}).get("title") or "").lower()
        if (st.get("codec_name") or "").lower() not in _TEXT_CODECS:
            continue
        if lang in ("", "und", "eng", "en") or (st.get("disposition") or {}).get("forced"):
            continue
        if any(w in title for w in _NOT_DIALOGUE):
            continue
        best = best or {"spec": f"stream:{int(st['index'])}", "lang": lang,
                        "what": f"the {_lname(lang)} subtitle track inside the file"}
    if best:
        return best
    try:
        from . import subembed
        for side in subembed.sidecars_for(r["path"], fresh=True):
            if not side.lower().endswith((".srt", ".ass", ".ssa", ".vtt")):
                continue
            nm = subembed.read_sidecar_name(r["path"], side)
            lang = str(nm.get("lang") or "").lower()
            if not nm.get("ok") or lang in ("", "und", "eng", "en"):
                continue
            if any(w in str(nm.get("role") or "").lower() for w in ("forced", "sdh")):
                continue
            return {"spec": f"file:{side}", "lang": lang,
                    "what": f"the {_lname(lang)} subtitle file beside it ({os.path.basename(side)})"}
    except Exception:                                            # noqa: BLE001
        pass
    return None


def signs_source(r: dict) -> dict | None:
    """The file's own English signs/songs track, as text - so the maker has
    only the dialogue to do. -> {"spec": "stream:N", "what"} or None.
    English, text (a picture track cannot be merged), titled signs/songs or
    flagged forced, and not one of nuarr's own."""
    import subprocess
    from . import rules
    from .jobs import _ffprobe_exe
    try:
        raw = subprocess.run([_ffprobe_exe(), "-v", "error", "-select_streams", "s",
                              "-show_entries", "stream=index,codec_name:stream_tags=language,title:"
                              "stream_disposition=forced", "-of", "json", r["path"]],
                             capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                             creationflags=NO_WINDOW).stdout
        streams = json.loads(raw or "{}").get("streams") or []
    except Exception:                                            # noqa: BLE001
        return None
    for st in streams:
        tags = st.get("tags") or {}
        lang = str(tags.get("language") or "").lower()
        title = str(tags.get("title") or "")
        if lang not in ("eng", "en") or (st.get("codec_name") or "").lower() not in _TEXT_CODECS:
            continue
        if "(nuarr)" in title.lower():
            continue
        forced = bool((st.get("disposition") or {}).get("forced"))
        if rules.is_signs_title(title) or forced:
            return {"spec": f"stream:{int(st['index'])}",
                    "what": f'the file\'s own "{title or "forced"}" track'}
    return None


# WHERE THE TIME GOES. Every stage the worker reports is timed, per file, and
# the last 600 files are kept - so "which step is slow" is a measurement and
# not a reading of the code. See /api/submake/timing.
KV_TIMES = "submake.timings"
_T: dict = {"stage": "", "at": 0.0, "by": {}}


def _time_stage(stage: str) -> None:
    now = time.time()
    if _T["stage"]:
        _T["by"][_T["stage"]] = _T["by"].get(_T["stage"], 0.0) + (now - _T["at"])
    _T["stage"], _T["at"] = stage, now


def _times_keep(row: dict) -> None:
    try:
        rows = json.loads(kv_get(KV_TIMES) or "[]")
    except Exception:                                            # noqa: BLE001
        rows = []
    kv_set(KV_TIMES, json.dumps(([row] + rows)[:600]))


def timing() -> dict:
    """Per stage: how many files had it, the middle file's seconds, and its
    share of all the time spent - split by kind of make."""
    try:
        rows = json.loads(kv_get(KV_TIMES) or "[]")
    except Exception:                                            # noqa: BLE001
        rows = []
    out = {}
    for kind in ("make", "make with the file's signs", "dub", "translate"):
        mine = [r for r in rows if r.get("kind") == kind]
        if not mine:
            continue
        total = sum(sum((r.get("stages") or {}).values()) for r in mine) or 1.0
        st: dict = {}
        for r in mine:
            for k, v in (r.get("stages") or {}).items():
                st.setdefault(k, []).append(float(v))
        secs = sorted(float(r.get("secs") or 0) for r in mine)
        out[kind] = {"files": len(mine), "median_s": round(secs[len(secs) // 2]),
                     "video_min": round(sum(float(r.get("duration") or 0) for r in mine) / 60 / len(mine), 1),
                     "stages": sorted(({"stage": k, "files": len(v), "median_s": round(sorted(v)[len(v) // 2], 1),
                                        "share": round(sum(v) / total, 3)} for k, v in st.items()),
                                      key=lambda x: -x["share"])}
    return {"since": min((r.get("at") or 0 for r in rows), default=0), "n": len(rows), "kinds": out}


def _lang_of(r: dict) -> str:
    langs = [x.strip() for x in str(r.get("audio_langs") or "").split(",") if x.strip()]
    for x in langs:
        if x not in ("eng", "en", "und", "un"):
            return x
    return langs[0] if langs else "jpn"


def enqueue(file_ids: list, overwrite: bool = False, by: str = "you",
            priority: int | None = None, dub: bool = False, retime: bool = False) -> dict:
    q = _queue()
    have = {int(x["file_id"]) for x in q}
    added, skipped = 0, []
    for fid in [int(x) for x in file_ids or []]:
        r = _row(fid)
        if not r:
            skipped.append(f"{fid}: not in the library"); continue
        if fid in have or STATE.get("file_id") == fid:
            skipped.append(f"{display_label(r['title'], r['season'], r['episode'], r['path'])}: already queued"); continue
        if not dub and _have_sidecar(r["path"]) and not overwrite:
            skipped.append(f"{display_label(r['title'], r['season'], r['episode'], r['path'])}: "
                           "already has an English subtitle beside it"); continue
        q.append({"file_id": fid, "overwrite": bool(overwrite), "at": time.time(), "by": by,
                  "dub": bool(dub), "retime": bool(retime),
                  "path": r["path"], "name": display_label(r["title"], r["season"], r["episode"], r["path"])})
        have.add(fid)
        added += 1
    new = [x for x in q if "path" in x]
    if new:
        from . import jobs as _jobs
        rows = [{"file_id": x["file_id"], "path": x["path"], "name": x["name"],
                 "plan_json": json.dumps({"overwrite": bool(x["overwrite"]), "by": x["by"],
                                          "dub": bool(x.get("dub")),
                                          **({"retime": True} if x.get("retime") else {})})} for x in new]
        # A PERSON'S CLICK IS NOT HELD by precedence; the Raws check's
        # automatic make waits until the file's checks and its encode are done.
        # A FILE THAT LANDED TODAY GOES FIRST - the fresh band the rest of
        # the queue uses, so its subtitles are made before the backlog's.
        try:
            with cursor() as cur:
                fresh = {int(x["id"]) for x in cur.execute(
                    f"SELECT id FROM files WHERE id IN ({','.join('?' * len(rows))}) "
                    "AND COALESCE(first_seen, 0) > ?",
                    (*[r["file_id"] for r in rows], time.time() - 24 * 3600.0))}
        except Exception:                                        # noqa: BLE001
            fresh = set()
        if dub:
            fresh = set()    # DUB MAKES ARE ALWAYS BACKGROUND, however new the file
        got = {"made": 0, "held": {}}
        for part, prio in ((lambda r: r["file_id"] in fresh, _jobs.FRESH_PRIORITY),
                           (lambda r: r["file_id"] not in fresh,
                            60 if priority is None else int(priority))):
            sub = [r for r in rows if part(r)]
            if sub:
                g = _jobs.enqueue_many(sub, "submake", priority=prio,
                                       source="ui" if by == "you" else "subneed")
                got["made"] += int(g.get("made") or 0)
                for k, v in (g.get("held") or {}).items():
                    got["held"][k] = got["held"].get(k, 0) + v
                # THE QUEUE TAKES ONE JOB PER FILE AT A TIME. A file with a
                # decode check or an encode still queued is skipped here, and
                # the raws sweep offers it again on its next pass - said so,
                # rather than "added 0" with no reason.
                if int(g.get("skipped") or 0):
                    skipped.append(f"{g['skipped']} file(s) have another job queued or running - "
                                   "the maker is offered them again when that is done")
        added = int(got.get("made") or 0)
        held = got.get("held") or {}
        if held:
            skipped.append("held until earlier work on the file is done: "
                           + ", ".join(f"{k} x{v}" for k, v in held.items()))
    return {"added": added, "skipped": skipped, "queued": len(_queue())}


def cancel(file_id: int) -> bool:
    with cursor() as cur:
        cur.execute("UPDATE jobs SET state='cancelled', finished_at=? "
                    "WHERE kind='submake' AND state='queued' AND file_id=?",
                    (time.time(), int(file_id)))
        return bool(cur.rowcount)


KV_PAUSED = "submake.paused"


def paused() -> bool:
    return str(kv_get(KV_PAUSED) or "0") == "1"


def set_paused(on: bool) -> None:
    kv_set(KV_PAUSED, "1" if on else "0")
    if not on:
        kick()


def cost() -> dict:
    """For the Concurrency page: what one file costs, and how long one took."""
    secs = sorted(int(r.get("secs") or 0) for r in _recent() if r.get("ok") and r.get("secs"))
    return {"cpu": 2, "gpu": 3, "ram": 2, "disk": 1, "lead": "gpu",
            "why": ("THREE MODELS, ONE AFTER ANOTHER, ALL ON THE CARD. Whisper large-v3 listens to "
                    "every stretch of speech (about 3 GB of video memory), PaddleOCR reads two "
                    "frames a second off the picture, and Qwen2.5-7B translates what it read (about "
                    "8 GB). ffmpeg decodes the audio and the frames on the processor. Measured: a "
                    "22-minute episode takes 7-8 minutes."),
            "measured": ({"jobs": len(_tried()), "secs": secs[len(secs) // 2]} if secs else None)}


def forget(ats: list) -> int:
    """Take finished rows off the list, by their time. Nothing on disk changes."""
    want = {round(float(x), 3) for x in ats or []}
    rows = _recent()
    keep = [r for r in rows if round(float(r.get("at") or 0), 3) not in want]
    kv_set(KV_RECENT, json.dumps(keep))
    return len(rows) - len(keep)


def kick() -> None:
    """The job queue's pump claims submake jobs; nothing to start here."""
    return None


_W: list = [None]            # the queue Worker whose card mirrors STATE


# THE STEPS A FILE GOES THROUGH, for the job card's step line: which one it
# is on, which are behind it, which are still to come. A stage the worker
# reports ("loading Whisper large-v3", "listening again in the gaps") belongs
# to one of them.
STEPS_MAKE = ["prepare", "listen", "read the picture", "translate", "write", "put inside the file"]
STEPS_DUB = ["prepare", "listen", "write", "put inside the file"]


def _step_of(stage: str) -> str:
    s = (stage or "").lower()
    if "inside the file" in s:
        return "put inside the file"
    if "signs and songs track" in s:
        return "add the file's signs"
    if "translat" in s:
        return "translate"
    if "ocr" in s or "reading the picture" in s:
        return "read the picture"
    if "whisper" in s or "listening" in s or "reading the audio" in s:
        return "listen"
    if s.startswith("writing"):
        return "write"
    return "prepare"


def _st(**kw) -> None:
    """STATE for the Subtitles page, and the same stage/progress on the job card."""
    STATE.update(**kw)
    w = _W[0]
    if w is not None:
        try:
            if "stage" in kw:
                _time_stage(re.sub(r"(loading Whisper) .*", r"\1", str(kw["stage"]))[:60])
                steps = getattr(w, "steps", None) or []
                name = _step_of(str(kw["stage"]))
                if name in steps:
                    w.step = max(int(getattr(w, "step", 0) or 0), steps.index(name))
                w.stage_note = str(kw.get("note") or "")[:120]
                w.set_stage(str(kw["stage"])[:60])
            if "pct" in kw:
                w.progress = max(0.0, min(1.0, float(kw["pct"] or 0) / 100.0))
        except Exception:                                        # noqa: BLE001
            pass


def _words(srt_text: str) -> list:
    from . import substyle
    return sorted(__import__("re").findall(
        r"\w+", " ".join(__import__("re").sub(r"<[^>]+>|\{[^}]*\}", "", b)
                         for _a, _z, b in substyle.srt_cues(srt_text)).lower()))


def _own_track_text(path: str) -> tuple:
    """(srt text, style) of nuarr's own track inside the file, or ('', '')."""
    from .jobs import _ffmpeg_exe
    from .config import quiet_run
    from . import substyle
    subs = [t for t in _mkvj(path).get("tracks", []) if t.get("type") == "subtitles"]
    k = next((i for i, t in enumerate(subs)
              if (t.get("properties") or {}).get("track_name") == TRACK_NAME), None)
    if k is None:
        return "", ""
    srt = "SubRip" in (subs[k].get("codec") or "")
    raw = quiet_run([_ffmpeg_exe(), "-v", "error", "-i", path, "-map", f"0:s:{k}", "-f", "srt" if srt else "ass", "-"],
                    capture_output=True, timeout=_read_time(path)).stdout.decode("utf-8", "replace")
    if srt:
        return raw, "plain"
    m = __import__("re").search(r"; nuarr style: (\w+)", raw[:3000])
    return substyle.ass_to_srt(raw), (m.group(1) if m else "")


REAL_DIR = os.path.join(str(DATA_DIR), "real-subs-from-bin", "prepared")


def real_waiting(file_id: int) -> list:
    """Release subtitles lined up for this file: [{file, name, sdh, forced}]."""
    d = os.path.join(REAL_DIR, str(int(file_id)))
    try:
        with open(os.path.join(d, "meta.json"), encoding="utf-8") as f:
            return [dict(x, file=os.path.join(d, x["file"])) for x in json.load(f)["tracks"]]
    except Exception:                                            # noqa: BLE001
        return []


def put_real(file_id: int) -> dict:
    """REAL SUBTITLES IN PLACE OF NUARR'S OWN (2026-12-16). An upgrade to a
    release without English subtitles had thrown away a copy that had them;
    they came back from the recycle bin, moved to this file's clock. nuarr's
    track is kept in subs-before-retime and leaves the file in the same pass."""
    from . import fileops, subembed
    from .config import quiet_run
    r = _row(file_id)
    tracks = real_waiting(file_id)
    if not r or not os.path.exists(r["path"]) or not tracks:
        return {"ok": False, "why": "nothing to put in"}
    path = r["path"]
    if not path.lower().endswith(".mkv"):
        return {"ok": False, "why": "not .mkv"}
    if fileops.is_locked(path):
        return {"ok": False, "busy": True, "why": "the file is in use"}
    j = _mkvj(path)
    kinds = lambda d, ty: [t for t in d.get("tracks", []) if t.get("type") == ty]
    own = [t for t in kinds(j, "subtitles") if (t.get("properties") or {}).get("track_name") == TRACK_NAME]
    if len(own) != 1:
        return {"ok": False, "why": "nuarr's own track is not in the file any more"}
    dur = float((j.get("container") or {}).get("properties", {}).get("duration") or 0) / 1e9
    with open(os.path.join(os.path.dirname(tracks[0]["file"]), "meta.json"), encoding="utf-8") as f:
        want = float(json.load(f).get("duration") or 0)
    if want and abs(want - dur) > 0.5:
        return {"ok": False, "why": "the file was replaced since its subtitles were lined up"}
    was, _style = _own_track_text(path)
    if was:
        keep = os.path.join(str(DATA_DIR), "subs-before-retime")
        os.makedirs(keep, exist_ok=True)
        with open(os.path.join(keep, f"{file_id}.srt"), "w", encoding="utf-8") as f:
            f.write(was)
    ok_room, why_room = fileops.cache_room(os.path.getsize(path))
    if not ok_room:
        return {"ok": False, "busy": True, "why": why_room}
    tmp = fileops.cache_temp(".mkv", "realsubs")
    cmd = [subembed._mkvmerge(), "-o", tmp, "--subtitle-tracks", "!" + str(own[0]["id"]), path]
    # none switches itself on: the file rules would take that off again, in a
    # second rewrite of the whole file (Goblet of Fire, 2026-12-16)
    for t in tracks:
        cmd += ["--language", "0:eng", "--track-name", "0:" + t["name"],
                "--default-track-flag", "0:no",
                "--hearing-impaired-flag", "0:" + ("yes" if t.get("sdh") else "no"),
                "--sub-charset", "0:UTF-8", t["file"]]
    try:
        res = quiet_run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3600)
        if res.returncode not in (0, 1):
            return {"ok": False, "why": f"mkvmerge said: {(res.stdout or '')[-200:]}"}
        k = _mkvj(tmp)
        names = [(t.get("properties") or {}).get("track_name") for t in kinds(k, "subtitles")]
        d1 = float((k.get("container") or {}).get("properties", {}).get("duration") or 0) / 1e9
        if len(kinds(k, "video")) != len(kinds(j, "video")) or len(kinds(k, "audio")) != len(kinds(j, "audio")) \
                or len(names) != len(kinds(j, "subtitles")) - 1 + len(tracks) or TRACK_NAME in names \
                or any(t["name"] not in names for t in tracks) or (dur and abs(dur - d1) > 2):
            return {"ok": False, "why": "the rebuilt file does not have the tracks it should - nothing was replaced"}
        from .jobs import outside_commit as _oc
        rep = fileops.safe_replace(path, tmp, **_oc(path, "submake"))
        if not getattr(rep, "ok", False):
            return {"ok": False, "busy": True, "why": f"could not put the rebuilt file in place: {getattr(rep, 'detail', '') or getattr(rep, 'why', '')}"}
        try:
            from . import audiolang as _al, integrity as _integ
            _al.restamp(int(file_id), path)
            _integ.carry(int(file_id), path)
        except Exception:                                        # noqa: BLE001
            pass
    finally:
        fileops._quiet_remove(tmp)
    try:
        from . import jobs as _jobs
        pr = quiet_run([_jobs._ffprobe_exe(), "-v", "quiet", "-print_format", "json", "-show_streams",
                        "-show_format", path], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=180)
        data = json.loads(pr.stdout or "{}")
        if data.get("streams"):
            _jobs.cache_probe(int(file_id), data)
        # PLEX HAS TO BE TOLD. It went on listing "English (nuarr)" after the
        # swap: the catch-up only looks at files it is handed.
        from . import plexqueue
        plexqueue.enqueue(int(file_id), path, why=plexqueue.SUBS_REPLACED)
        # nuarr has no made track here any more: nothing to learn edits from
        with cursor() as cur:
            cur.execute("DELETE FROM learn_orig WHERE file_id=? AND tool='submake'", (int(file_id),))
    except Exception:                                            # noqa: BLE001
        pass
    return {"ok": True, "n": len(tracks)}


async def _retime(file_id: int, by: str) -> dict:
    """NEW TIMES FOR THE WORDS THE FILE ALREADY HAS - your edits included.

    The track is read out of the file, every line is found in the audio again,
    and it goes back only when its words are exactly the same. The track as it
    was is kept in subs-before-retime."""
    global _PROC, _STOPPED
    from .jobs import _ffmpeg_exe
    from . import sublearn, substyle
    r = _row(file_id)
    if not r or not os.path.exists(r["path"]):
        return {"ok": False, "why": "the file is gone from the library"}
    label = display_label(r["title"], r["season"], r["episode"], r["path"])
    lang, t0 = _lang_of(r), time.time()
    STATE.update(running=True, file_id=file_id, label=label, stage="reading the track", pct=0.0,
                 duration=float(r["duration"] or 0), note="", started=t0, library=r["library"] or "",
                 file=os.path.basename(r["path"]), lang=lang)
    row = {"at": t0, "file_id": file_id, "label": label, "lang": lang, "dub": False, "by": by,
           "library": r["library"] or "", "file": os.path.basename(r["path"])}

    def no(why):
        row.update(at=time.time(), ok=False, why=why, secs=round(time.time() - t0))
        _remember(row)
        joblog.log(f"subtitle timing: {label} - not changed: {why}", "warn")
        return {"ok": False, "why": why}

    if real_waiting(file_id):
        _st(stage="putting the release's own subtitles in", pct=50)
        try:
            res = await asyncio.to_thread(put_real, file_id)
        except Exception as e:                                   # noqa: BLE001
            res = {"ok": False, "why": f"{type(e).__name__}: {e}"}
        if res.get("ok"):
            row.update(at=time.time(), ok=True, where="embedded", secs=round(time.time() - t0),
                       why=f"real English subtitles ({res['n']}) in place of nuarr's track")
            _remember(row)
            joblog.log(f"subtitle timing: {label} - {row['why']}", "ok")
            return {"ok": True, "why": row["why"]}
        if res.get("busy"):
            return no(f"real subtitles are ready, but {res.get('why')}")
        joblog.log(f"subtitle timing: {label} - real subtitles not used: {res.get('why')}; "
                   "nuarr's own get new times instead", "warn")
    was, style = await asyncio.to_thread(_own_track_text, r["path"])
    if len(substyle.srt_cues(was)) < 3:
        return no("nuarr's own track is not in the file, or could not be read")
    style = style or substyle.for_library(r["library"] or "")
    keep = os.path.join(str(DATA_DIR), "subs-before-retime")
    os.makedirs(keep, exist_ok=True)
    src = os.path.join(keep, f"{file_id}.srt")
    if os.path.exists(src):
        # the first copy is the original: with the same words, start from that
        try:
            with open(src, encoding="utf-8") as f:
                first = f.read()
            if _words(first) == _words(was):
                was = first
        except OSError:
            pass
        src = os.path.join(keep, f"{file_id}.{int(t0)}.srt")
    with open(src, "w", encoding="utf-8") as f:
        f.write(was)
    tmp = os.path.join(str(DATA_DIR), "submake.retime.srt")
    try:
        os.remove(tmp)
    except OSError:
        pass
    _STOPPED = False
    p = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "app.submake_worker", "--src", r["path"], "--out", tmp, "--lang", lang,
        "--retime", src, "--data", str(DATA_DIR), "--ffmpeg", _ffmpeg_exe(),
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, creationflags=NO_WINDOW)
    _PROC = p
    if _W[0] is not None:
        _W[0].proc = p
    end: dict = {}
    while True:
        ln = await p.stdout.readline()
        if not ln:
            break
        try:
            d = json.loads(ln.decode("utf-8", "replace"))
        except Exception:                                        # noqa: BLE001
            continue
        if "stage" in d:
            _st(stage=d["stage"], pct=float(d.get("pct") or 0), note=d.get("note") or "")
        if d.get("done") or d.get("error"):
            end = d
    await p.wait()
    _PROC = None
    if _W[0] is not None:
        _W[0].proc = None
    if not end.get("done") or not os.path.exists(tmp):
        return no("stopped by you" if _STOPPED else end.get("error") or f"the worker stopped (exit {p.returncode})")
    with open(tmp, encoding="utf-8") as f:
        new = f.read()
    os.remove(tmp)
    if _words(new) != _words(was):
        return no("the retimed track does not have the same words")
    item = await asyncio.to_thread(keep_pending, file_id, new, style, label, False)
    row["sidecar"] = os.path.basename(item["srt"])
    _st(stage="putting it inside the file", pct=97)
    try:
        res = await asyncio.to_thread(embed_pending, file_id, False)
    except Exception as e:                                       # noqa: BLE001
        res = {"ok": False, "why": f"{type(e).__name__}: {e}"}
    sublearn.remember_made(file_id, r["path"], new, "submake")
    row.update(at=time.time(), secs=round(time.time() - t0), style=style)
    if not res.get("ok"):
        why = "retimed - waiting to go inside the file: " + str(res.get("why") or "")[:140]
        row.update(ok=True, where="pending", pending=True, why=why)
        _remember(row)
        return {"ok": False, "retry": True, "why": why}
    row.update(ok=True, where="embedded", why="the same words at their own times")
    _remember(row)
    joblog.log(f"subtitle timing: {label} - {end.get('cues')} lines put where they are said, words unchanged "
               f"({row['secs']} s)", "ok")
    return {"ok": True, "why": row["why"]}


async def make_job(w, file_id: int, overwrite: bool, by: str = "you", dub: bool = False,
                   retime: bool = False) -> dict:
    """_one() for the job queue: the Worker's card follows, and the outcome
    the maker remembered for this file comes back as {ok, skipped, why}."""
    _W[0] = w
    t0 = time.time()
    try:
        # what the card says is being done, in place of the transcode plan's
        # "already set up correctly" - which is about a different question
        w.sub_summary = ("English subtitles from the English audio track - what is said in the dub" if dub
                         else "English subtitles from what is said and what is written on screen")
        w.steps, w.step, w.stage_note = list(STEPS_DUB if dub else STEPS_MAKE), 0, ""
    except Exception:                                            # noqa: BLE001
        pass
    try:
        it = pending_item(int(file_id), dub)
        if it:
            try:
                w.steps, w.step = ["put inside the file"], 0
            except Exception:                                    # noqa: BLE001
                pass
            # MADE ALREADY, NOT YET INSIDE: only the embed is owed.
            r = _row(int(file_id))
            label = display_label(r["title"], r["season"], r["episode"], r["path"]) if r else str(file_id)
            STATE.update(running=True, file_id=int(file_id), label=label, started=t0)
            _st(stage="putting the subtitles made earlier inside the file", pct=95)
            try:
                res = await asyncio.to_thread(embed_pending, int(file_id), dub)
            except Exception as e:                               # noqa: BLE001
                res = {"ok": False, "why": f"{type(e).__name__}: {e}"}
            if res.get("ok"):
                _remember({"at": time.time(), "file_id": int(file_id), "label": label, "ok": True,
                           "dub": bool(dub),
                           "where": "embedded", "by": by, "style": it.get("style") or "",
                           "why": "embedded in the file - made earlier, carried in on a later pass"})
                joblog.log(f"subtitle maker: {label} - the subtitles made earlier are in the file now", "ok")
                return {"ok": True, "why": "made earlier, now inside the file"}
            return {"ok": False, "retry": True,
                    "why": "still waiting to go inside the file: " + str(res.get("why") or "")[:160]}
        if retime:
            try:
                w.sub_summary = "New times for the subtitles already made - the words stay as they are"
                w.steps, w.step = ["listen", "put inside the file"], 0
            except Exception:                                    # noqa: BLE001
                pass
            return await _retime(int(file_id), by)
        await _one(int(file_id), bool(overwrite), by, dub)
    finally:
        _W[0] = None
        STATE.update(running=False, file_id=None, label="", stage="", pct=0.0, note="")
    for x in _recent():
        if int(x.get("file_id") or 0) == int(file_id) and float(x.get("at") or 0) >= t0 - 1 \
                and bool(x.get("dub")) == bool(dub):
            why = str(x.get("why") or "")
            if x.get("where") == "pending":
                return {"ok": False, "retry": True, "why": why}
            return {"ok": bool(x.get("ok")), "why": why,
                    "skipped": (not x.get("ok")) and ("already" in why or "burned into the picture" in why)}
    return {"ok": False, "skipped": True, "why": "nothing to do - the file is gone or already has English subtitles"}


async def _runner() -> None:
    while _queue():
        if paused():
            STATE["waiting_for"] = "paused on the Concurrency page"
            await asyncio.sleep(30)
            continue
        got, holder = heavy.claim(LANE, ttl=4 * 3600)
        if not got:
            STATE["waiting_for"] = holder
            await asyncio.sleep(60)
            continue
        # Whisper and Qwen both load in the maker's worker; room for the bigger.
        from . import gpubudget as _gb
        _ok, _why = await asyncio.to_thread(_gb.make_room, _gb.COST_GB["submake"], "submake", 300)
        if not _ok:
            heavy.release(LANE)
            STATE["waiting_for"] = f"GPU memory - {_why}"
            await asyncio.sleep(60)
            continue
        STATE["waiting_for"] = ""
        try:
            q = _queue()
            if not q:
                break
            job = q[0]
            # NOT WHILE THE QUEUE HAS IT. The job commits a new file and the
            # arr renames it; a make running across that writes beside a
            # name that no longer exists. Behind the others it goes, and
            # the lane is given back meanwhile.
            try:
                from . import jobs as _jobs
                who = _jobs.busy_with(int(job["file_id"]))
                held = "" if who else _jobs.held_for_person(int(job["file_id"]))
            except Exception:                                    # noqa: BLE001
                who = held = ""
            if who or held:
                STATE["waiting_for"] = (f"{who} has this file - the maker waits for it" if who
                                        else f"{held} - the maker waits for your answer")
                if len(q) > 1:
                    _save_queue(q[1:] + [job])
                await asyncio.sleep(60)
                continue
            try:
                await _one(int(job["file_id"]), bool(job.get("overwrite")), job.get("by") or "you",
                           bool(job.get("dub")))
            except Exception as e:                               # noqa: BLE001
                joblog.log(f"subtitle maker: {type(e).__name__}: {e}", "error")
                _remember({"at": time.time(), "file_id": int(job["file_id"]),
                           "label": STATE.get("label") or str(job["file_id"]), "ok": False,
                           "why": f"{type(e).__name__}: {e}"[:200]})
            _save_queue([x for x in _queue() if int(x["file_id"]) != int(job["file_id"])])
        finally:
            heavy.release(LANE)
            STATE.update(running=False, file_id=None, label="", stage="", pct=0.0, note="")


def english_inside(path: str, minutes: float) -> str:
    """The English dialogue subtitle track this file ALREADY carries, in
    words - or ''. Asked of the file itself, not of what nuarr has on record.

    WHY THE FILE AND NOT THE RECORD. The need check (subneed) answers "wants
    subtitles" for an English-audio file whose tracks have not been READ yet -
    a file replaced a minute ago - and the library switch queues it for the
    maker straight away. The tracks are read two minutes later and the
    verdict goes back to fine, but the job is already queued, and the maker
    spent ten minutes of GPU making a track for a file with two English
    tracks inside (The Blacklist S01E22, 2026-11-28; 41 files in all). One
    mkvmerge -J before the work is the check that cannot be stale.

    Counted: English, text, not nuarr's own, not signs/forced/marker by title,
    and - where the container says how many lines it has - at least 4 a
    minute, which is dialogue and not a signs track with a plain name."""
    if not path.lower().endswith(".mkv"):
        return ""
    try:
        from . import subembed
        for t in _mkvj(path).get("tracks", []):
            if t.get("type") != "subtitles":
                continue
            pr = t.get("properties") or {}
            name = str(pr.get("track_name") or "")
            if pr.get("language") not in ("eng", "en") or "nuarr" in name.lower():
                continue
            if not any(k in (t.get("codec") or "") for k in ("SubRip", "SubStationAlpha", "SSA", "ASS")):
                continue
            if subembed._track_class(name, bool(pr.get("forced_track"))) not in ("full", "sdh"):
                continue
            n = int(pr.get("tag_number_of_frames") or pr.get("num_index_entries") or 0)
            if n and minutes > 1 and n / minutes >= 4:
                return f'"{name or "English"}", {n:,} lines'
    except Exception:                                            # noqa: BLE001
        pass
    return ""


async def _one(file_id: int, overwrite: bool, by: str = "you", dub: bool = False) -> None:
    from .jobs import _ffmpeg_exe
    r = _row(file_id)
    if not r or not os.path.exists(r["path"]):
        return
    label = display_label(r["title"], r["season"], r["episode"], r["path"])
    # THE LOOK FOLLOWS THE KIND OF MEDIA - see substyle. Plain is an .srt;
    # every other style is an .ass with the fonts attached when it goes in.
    from . import substyle
    style = substyle.for_library(r["library"] or "")
    side = _sidecar(r["path"], ".srt" if style == "plain" else ".ass")
    aidx = 0
    if dub:
        # DUB: the English audio track, inside an mkv only (the track goes in
        # beside the release's own; a sidecar would be a second .en file).
        if not r["path"].lower().endswith(".mkv"):
            _remember({"at": time.time(), "file_id": file_id, "label": label, "ok": False, "dub": True,
                       "why": "dub subtitles go inside an mkv - this file is not one"})
            return
        got_a = await asyncio.to_thread(english_audio, r["path"])
        if got_a is None:
            _remember({"at": time.time(), "file_id": file_id, "label": label, "ok": False, "dub": True,
                       "why": "nothing was spoken in English - the file has no English audio track"})
            return
        aidx = int(got_a)
    elif _have_sidecar(r["path"]) and not overwrite:
        _remember({"at": time.time(), "file_id": file_id, "label": label, "ok": False,
                   "why": "an English subtitle is already beside it"})
        return
    if not dub and not overwrite:
        got_e = await asyncio.to_thread(english_inside, r["path"], float(r["duration"] or 0) / 60.0)
        if got_e:
            _remember({"at": time.time(), "file_id": file_id, "label": label, "ok": False, "by": by,
                       "why": f"already has English subtitles inside - {got_e}; nothing was made"})
            joblog.log(f"subtitle maker: {label} - already carries English subtitles ({got_e}); "
                       "nothing was made", "info")
            # the need check judged it before its tracks were read: read them, judge again
            try:
                from . import subscan, subneed
                await asyncio.to_thread(subscan.scan_one, int(file_id))
                await asyncio.to_thread(subneed.check_one, int(file_id))
            except Exception:                                    # noqa: BLE001
                pass
            return
    lang = "eng" if dub else _lang_of(r)
    from . import outside as _out
    _out.start("submake", file_id)
    STATE.update(running=True, file_id=file_id, label=label, stage="starting", pct=0.0,
                 duration=float(r["duration"] or 0),
                 note="", started=time.time(), library=r["library"] or "",
                 file=os.path.basename(r["path"]), lang=lang)
    joblog.log(f"subtitle maker: {label} "
               + (f"(dub subtitles from English audio track {aidx + 1})" if dub else f"({lang} -> English)"),
               "info")
    tmp = os.path.join(str(DATA_DIR), "submake.tmp.srt")
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    film = r["title"] or os.path.splitext(os.path.basename(r["path"]))[0]
    cmd = [sys.executable, "-m", "app.submake_worker", "--src", r["path"], "--out", tmp,
           "--lang", lang, "--title", film, "--duration", str(float(r["duration"] or 0)),
           "--data", str(DATA_DIR), "--ffmpeg", _ffmpeg_exe()] + (["--force"] if overwrite or dub else [])
    if dub:
        # The burned-in check is for raws; a dub track goes in whatever the
        # picture carries, and English audio has nothing on screen to read.
        cmd += ["--audio", str(aidx), "--no-ocr"]
    # WHAT THIS SHOW HAS TAUGHT US - see sublearn. The show's names (gathered
    # once from the English subtitles already in its folder) go to Whisper as
    # a prompt and to Qwen as spellings to keep; its corrections are applied
    # to what comes back.
    from . import sublearn
    show = sublearn.show_of(r["path"])
    learn = os.path.join(str(DATA_DIR), "submake.learn.json")
    try:
        _st(stage="gathering the show's names", pct=1)
        await asyncio.wait_for(asyncio.to_thread(sublearn.build_names, show), timeout=600)
    except Exception:                                            # noqa: BLE001
        pass
    try:
        fx = sublearn.fixes(show, "whisper")
        fx += [p for p in sublearn.fixes(show, "qwen") if p not in fx]
        with open(learn, "w", encoding="utf-8") as f:
            json.dump({"names": sublearn.names(show), "fixes": fx}, f)
        cmd += ["--learn", learn]
    except Exception:                                            # noqa: BLE001
        pass
    # TRANSLATE WHAT IS WRITTEN BEFORE LISTENING TO WHAT IS SAID. A text track
    # in another language is a person's timing and a person's words; Whisper
    # is the fallback for a file that has none.
    src = None if dub else await asyncio.to_thread(text_source, r)
    if dub:
        STATE["note"] = "dub subtitles - writing down what the English dub says"
    # THE FILE'S OWN SIGNS AND SONGS, when it has them in English: they go in
    # as they are, and the maker has only the dialogue to do.
    signs = None if src else await asyncio.to_thread(signs_source, r)
    if signs:
        cmd += ["--signs", signs["spec"]]
        STATE["note"] = (STATE.get("note") or "") + (" - " if STATE.get("note") else "") + \
            "signs and songs from " + signs["what"]
        joblog.log(f"subtitle maker: {label} - signs and songs taken from {signs['what']}; "
                   "only the dialogue is made", "info")
        try:
            if _W[0] is not None:
                _W[0].steps = ["prepare", "listen", "add the file's signs", "write", "put inside the file"]
        except Exception:                                        # noqa: BLE001
            pass
    _T.update(stage="", at=0.0, by={})
    _time_stage("starting")
    if src:
        cmd += ["--from-subs", src["spec"], "--sub-lang", src["lang"]]
        STATE["note"] = "translating " + src["what"]
        joblog.log(f"subtitle maker: {label} - translating {src['what']}", "info")
    global _PROC, _STOPPED
    _STOPPED = False
    p = await asyncio.create_subprocess_exec(*cmd, cwd=root, stdout=asyncio.subprocess.PIPE,
                                             stderr=asyncio.subprocess.DEVNULL,
                                             creationflags=NO_WINDOW)
    _PROC = p
    if _W[0] is not None:
        _W[0].proc = p           # the card's R/W and Cancel follow the worker
    _out.set_pid("submake", p.pid)
    end: dict = {}
    while True:
        ln = await p.stdout.readline()
        if not ln:
            break
        try:
            d = json.loads(ln.decode("utf-8", "replace"))
        except Exception:                                        # noqa: BLE001
            continue                                             # a library printing to stdout
        if "stage" in d:
            _st(stage=d["stage"], pct=float(d.get("pct") or 0), note=d.get("note") or "")
        if d.get("done") or d.get("error"):
            end = d
    await p.wait()
    _PROC = None
    if _W[0] is not None:
        _W[0].proc = None
    if _STOPPED and not end.get("done"):
        end = {"error": "stopped by you"}
    row = {"at": time.time(), "file_id": file_id, "label": label, "lang": lang, "dub": bool(dub),
           "library": r["library"] or "", "file": os.path.basename(r["path"]),
           "secs": round(time.time() - STATE["started"]), "by": by}
    if not end.get("done") or not os.path.exists(tmp):
        row.update(ok=False, why=end.get("error") or f"the worker stopped (exit {p.returncode})")
        _remember(row)
        joblog.log(f"subtitle maker: {label} failed - {row['why']}", "warn")
        return
    # THE FILE MAY HAVE MOVED WHILE THE MAKER WORKED - an encode that
    # committed and was renamed under it. The sidecar is named after the
    # file as it is NOW, not as it was when the make began; written under
    # the old name it was never found again.
    cur_r = _row(file_id)
    if not cur_r or not os.path.exists(cur_r["path"]):
        row.update(ok=False, why="the file is gone from the library")
        _remember(row)
        try:
            os.remove(tmp)
        except OSError:
            pass
        return
    if cur_r["path"] != r["path"]:
        joblog.log(f"subtitle maker: {label} - the file was renamed while the subtitles were made; "
                   f"following it to {os.path.basename(cur_r['path'])}", "info")
        r = cur_r
        side = _sidecar(r["path"], os.path.splitext(side)[1])
        row["file"] = os.path.basename(r["path"])
    try:
        made_text = open(tmp, encoding="utf-8", errors="replace").read()
    except OSError:
        made_text = ""
    try:
        os.remove(tmp)
    except OSError:
        pass
    is_mkv = r["path"].lower().endswith(".mkv")
    from . import subembed
    if not dub and not (is_mkv and subembed.have_mkvmerge()):
        # NOT AN MKV (or no mkvmerge): beside the file is the only place.
        # ACROSS DRIVES IS A COPY - the copy lands under a temporary name
        # and is renamed there.
        body = made_text if style == "plain" else substyle.to_ass(made_text, style, label,
                                                                     override=sublearn.style_for(show),
                                                                     top=_top(file_id))
        with open(side + ".part", "w", encoding="utf-8" if style == "plain" else "utf-8-sig") as f:
            f.write(body)
        os.replace(side + ".part", side)
        for other in (".srt", ".ass"):
            o = _sidecar(r["path"], other)
            if o != side and os.path.exists(o) and overwrite:
                try:
                    os.remove(o)
                except OSError:
                    pass

    def _learnt():
        # kept as written, to learn later from what you change in it
        try:
            sublearn.remember_made(file_id, r["path"], made_text, "submake")
            sublearn.note_applied(show, end.get("applied") or {})
        except Exception:                                        # noqa: BLE001
            pass
    row.update(ok=True, narration=end.get("narration", 0), onscreen=end.get("onscreen", 0),
               translated=end.get("translated", 0), source=(src or {}).get("what", ""),
               style=style, signs=end.get("signs", 0), retranslated=end.get("retranslated", 0))
    # HOW IT READS, measured from the text - see subquality.
    try:
        from . import subquality
        qual = subquality.score(made_text, float(r["duration"] or 0))
        row["quality"] = qual["grade"]
        row["quality_flags"] = qual["flags"]
        subquality.record(file_id, label, qual, dub)
    except Exception:                                            # noqa: BLE001
        qual = {}
    try:
        subembed.forget_sidecars(r["path"])
    except Exception:                                            # noqa: BLE001
        pass
    if is_mkv and subembed.have_mkvmerge():
        # ALWAYS INSIDE. The made text goes to the baton area first, then
        # into the file; if that cannot be done now (the file in use, a
        # viewer on its disk, mkvmerge unhappy) the baton stays and the job
        # tries the embed again later without re-running the models - and a
        # transcode that rewrites the file meanwhile carries it in.
        item = await asyncio.to_thread(keep_pending, file_id, made_text, style, label, dub)
        row["sidecar"] = os.path.basename(item["srt"])
        _st(stage="putting it inside the file", pct=98)
        try:
            res = await asyncio.to_thread(embed_pending, file_id, dub)
        except Exception as e:                                   # noqa: BLE001
            res = {"ok": False, "why": f"{type(e).__name__}: {e}"}
        if res.get("ok"):
            row.update(where="embedded",
                       why=("embedded in the file as " + DUB_TRACK if dub else "embedded in the file")
                           + (" - nuarr's earlier track replaced"
                                                    if res.get("was") not in (None, "none") else ""))
        else:
            row.update(where="pending", pending=True,
                       why="made - waiting to go inside the file: " + str(res.get("why") or "")[:140]
                           + ". Kept in subs-pending; the embed is retried, or the next rewrite carries it in")
    elif dub:
        row.update(ok=False, why="mkvmerge is not installed - dub subtitles only go inside the file")
    elif not is_mkv:
        row.update(where="sidecar", sidecar=os.path.basename(side),
                   why="kept beside the file - only an mkv can take a subtitle track")
    else:
        row.update(where="sidecar", sidecar=os.path.basename(side),
                   why="kept beside the file - mkvmerge is not installed")
    if not dub:
        _learnt()        # sublearn follows the "English (nuarr)" track only
    try:
        _time_stage("")
        kind = ("translate" if src else "dub" if dub
                else "make with the file's signs" if row.get("signs") else "make")
        row["stages"] = {k: round(v, 1) for k, v in _T["by"].items() if v >= 0.05}
        _times_keep({"at": time.time(), "file_id": file_id, "kind": kind, "secs": row.get("secs"),
                     "duration": float(r["duration"] or 0), "stages": row["stages"]})
    except Exception:                                            # noqa: BLE001
        pass
    _remember(row)
    joblog.log(f"subtitle maker: {label} - "
               + (f"{row['translated']} line(s) translated from {row['source']}" if row.get("translated")
                  else f"{row['narration']} spoken + {row['onscreen']} on-screen line(s)")
               + (f" ({row['signs']} of them from the file's own signs track)" if row.get("signs") else "")
               + f", {row['why']}"
               + (f" - reads {qual['grade']}" + (": " + "; ".join(qual["flags"]) if qual.get("flags") else "")
                  if qual else ""), "ok")
    try:
        from . import pushover
        # NOT FOR THE TRICKLES. The library switches feed thousands of files,
        # a few at a time; a phone alert per file is noise.
        if pushover.enabled() and not dub and "(library)" not in str(by):
            await pushover.send("nuarr · subtitles made",
                                f"<b>{pushover._esc(label)}</b>\n{row['narration']} spoken + "
                                f"{row['onscreen']} on-screen lines\n{pushover._esc(row['why'])}")
    except Exception:                                            # noqa: BLE001
        pass


# ------------------------------------------------------------ restyle --
# A STYLE CHOSEN AFTER THE FACT. The subtitles already made keep the look they
# were made with until this rewrites them: a sidecar is rewritten in place; a
# track inside the file is swapped for the restyled one in one mkvmerge pass
# (fonts attached), read back, and committed through fileops.safe_replace -
# the same road every other rewrite takes. Only nuarr's own track is touched:
# the one named "English (nuarr)", or - for files made before tracks were
# named - the file's only English text track, on a file the maker's own
# history says it embedded into.
TRACK_NAME = "English (nuarr)"


def _mkvj(path: str) -> dict:
    from .subembed import _mkvmerge
    from .config import quiet_run
    r = quiet_run([_mkvmerge(), "-J", path], capture_output=True, text=True,
                  encoding="utf-8", errors="replace", timeout=120)
    return json.loads(r.stdout or "{}")


def _read_time(path: str) -> int:
    """Seconds allowed for reading one track out of a file. ffmpeg reads the
    WHOLE file to get at a subtitle: a 20 GB film on a busy disk ran past a
    fixed 300 s (Goblet of Fire, 2026-12-16). 20 MB/s is a disk at its worst."""
    try:
        return max(300, int(os.path.getsize(path) / 20e6))
    except OSError:
        return 300


def _style_of_track(path: str, t: dict, sub_ord: int) -> str:
    from .jobs import _ffmpeg_exe
    from .config import quiet_run
    from . import substyle
    if "SubRip" in (t.get("codec") or ""):
        return "plain"
    r = quiet_run([_ffmpeg_exe(), "-v", "error", "-i", path, "-map", f"0:s:{sub_ord}", "-f", "ass", "-"],
                  capture_output=True, timeout=_read_time(path))
    m = __import__("re").search(r"; nuarr style: (\w+)", r.stdout.decode("utf-8", "replace")[:3000])
    return m.group(1) if m else "?"


# ------------------------------------------------------------ the baton --
# THE RESULT WAITS WHERE A PREPARED OCR SUBTITLE WAITS. Minutes of GPU work
# used to end as a loose .en.ass beside the file when the embed could not
# be done - the one place the arrs lose things - or be thrown away with the
# failed run. Now the made text (and its styled .ass) goes into subocr's
# subs-pending/<file_id>/ under the same manifest, so everything that
# already knows that area knows this too: the Pending panel lists it, a
# transcode that rewrites the file carries it in, Collect queues a job for
# it, the sweep keeps it a day, and the submake job itself retries the embed
# from here without running the models again.

def pending_item(file_id: int, dub: bool | None = None) -> dict | None:
    """The maker's baton for this file, if one is waiting (dub None = either)."""
    from . import subocr
    from .config import SETTINGS
    for it in subocr.pending_for(int(file_id), SETTINGS.cache_dir):
        if it.get("maker") and (dub is None or bool(it.get("dub")) == bool(dub)):
            return it
    return None


def _write_manifest(d: str, items: list) -> None:
    with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(items, f)


def keep_pending(file_id: int, srt_text: str, style: str, label: str, dub: bool = False) -> dict:
    """Put the made text in the baton area; returns the manifest item."""
    from . import subocr, substyle
    from .config import SETTINGS
    d = subocr.pending_dir(int(file_id), SETTINGS.cache_dir)
    os.makedirs(d, exist_ok=True)
    stem = "nuarr.dub.en" if dub else "nuarr.en"
    srt_path = os.path.join(d, stem + ".srt")
    with open(srt_path, "w", encoding="utf-8") as f:
        f.write(srt_text)
    track = srt_path
    if style != "plain":
        track = os.path.join(d, stem + ".ass")
        with open(track, "w", encoding="utf-8-sig") as f:
            f.write(substyle.to_ass(srt_text, style, label, top=_top(file_id)))
    man = os.path.join(d, "manifest.json")
    try:
        with open(man, encoding="utf-8") as f:
            items = [x for x in json.load(f)
                     if not (x.get("maker") and bool(x.get("dub")) == bool(dub))]
    except Exception:                                            # noqa: BLE001
        items = []
    # "srt" is what the OCR carry-in muxes (it takes any text subtitle
    # mkvmerge reads); "text" is the plain SRT the maker re-styles from.
    item = {"srt": track, "text": srt_path, "name": DUB_TRACK if dub else TRACK_NAME, "lang": "eng",
            "maker": True, "dub": bool(dub), "style": style, "at": time.time()}
    items.append(item)
    _write_manifest(d, items)
    return item


def drop_pending(file_id: int, dub: bool | None = None) -> None:
    """The maker's baton is spent: remove its files, leave any OCR items."""
    from . import subocr
    from .config import SETTINGS
    d = subocr.pending_dir(int(file_id), SETTINGS.cache_dir)
    man = os.path.join(d, "manifest.json")
    try:
        with open(man, encoding="utf-8") as f:
            items = json.load(f)
    except Exception:                                            # noqa: BLE001
        return
    mine = lambda x: x.get("maker") and (dub is None or bool(x.get("dub")) == bool(dub))  # noqa: E731
    keep = [x for x in items if not mine(x)]
    for x in items:
        if mine(x):
            for k in ("srt", "text"):
                try:
                    os.remove(x.get(k) or "")
                except OSError:
                    pass
    if keep:
        _write_manifest(d, keep)
    else:
        subocr.clear_pending(int(file_id), SETTINGS.cache_dir)


def embed_pending(file_id: int, dub: bool | None = None) -> dict:
    """Put the waiting baton inside the file: nuarr's track added, or
    replaced if the file already has one. {ok, why, was}."""
    it = pending_item(int(file_id), dub)
    if not it:
        return {"ok": False, "why": "nothing is waiting for this file"}
    try:
        with open(it.get("text") or it["srt"], encoding="utf-8-sig", errors="replace") as f:
            text = f.read()
    except OSError as e:
        return {"ok": False, "why": f"the waiting subtitle could not be read: {e}"}
    is_dub = bool(it.get("dub"))
    res = restyle_one(int(file_id), it.get("style") or "", text, add=True,
                      track=DUB_TRACK if is_dub else TRACK_NAME, default=not is_dub)
    if res.get("ok"):
        drop_pending(int(file_id), is_dub)
        if is_dub:
            return res
        # THE FILE IS NOT A RAW ANY MORE. The Raws verdict is only redone by
        # the 15-minute sweep, so Needs attention kept offering "blocklist or
        # keep" for a file that had just been given its English track. The
        # verdict goes now; the next sweep judges the file afresh from facts.
        try:
            from .db import cursor as _cur
            with _cur() as cur:
                cur.execute("DELETE FROM sub_need WHERE file_id=? AND state='missing'", (int(file_id),))
        except Exception:                                        # noqa: BLE001
            pass
    return res


def _top(file_id) -> bool:
    """Subtitles for a file with foreign captions burned in go at the top."""
    try:
        from . import foreignburn
        return foreignburn.burned(int(file_id))
    except Exception:                                            # noqa: BLE001
        return False


def _fit_to_length(srt: str, dur: float) -> tuple:
    """No subtitle line outlives the picture. -> (srt, lines changed).

    A line that ends after the last frame makes mkvmerge write a file that
    RUNS LONGER than the original, and the read-back before the swap refuses
    a rebuilt file more than 2 s off - rightly, that check is what catches a
    truncated copy. Three made tracks sat in Pending for ten days on exactly
    that: a last line ending 2-3 s past the end, refused on every retry. A
    line that starts at or after the end is dropped; one that only runs over
    is cut at the end."""
    from . import substyle
    if not dur or dur < 60:
        return srt, 0

    def secs(t):
        h, m, s = t.replace(",", ".").split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)

    def stamp(x):
        ms = int(round(x * 1000))
        return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)

    out, changed = [], 0
    for a, z, body in substyle.srt_cues(srt):
        try:
            s, e = secs(a), secs(z)
        except Exception:                                        # noqa: BLE001
            out.append((a, z, body))
            continue
        if s >= dur - 0.3:
            changed += 1
            continue
        if e > dur - 0.05:
            z = stamp(dur - 0.05)
            changed += 1
        out.append((a, z, body))
    if not changed or not out:
        return srt, 0
    return "\n\n".join(f"{i}\n{a} --> {z}\n{b}" for i, (a, z, b) in enumerate(out, 1)) + "\n", changed


def restyle_one(file_id: int, style: str = "", srt_text: str = "", add: bool = False,
                track: str = TRACK_NAME, default: bool = True, force: bool = False) -> dict:
    """Rewrite one made subtitle in the style its group has now. With
    srt_text, the track inside the file is REPLACED by that text - a remake
    with overwrite, which the sidecar embed would otherwise throw away as a
    second copy of a language the file already has."""
    import re
    import shutil
    from . import fileops, substyle, subembed
    from .jobs import _ffmpeg_exe
    from .config import quiet_run
    r = _row(file_id)
    if not r or not os.path.exists(r["path"]):
        return {"ok": False, "why": "the file is not on disk"}
    path = r["path"]
    style = style or substyle.for_library(r["library"] or "")
    label = display_label(r["title"], r["season"], r["episode"], path)
    # A SIDECAR: rewritten beside the file, in place.
    for ext in (() if srt_text else (".srt", ".ass")):
        side = _sidecar(path, ext)
        if os.path.exists(side):
            text = open(side, encoding="utf-8-sig", errors="replace").read()
            was = "plain" if ext == ".srt" else (substyle.preset_of_ass(side) or "?")
            if was == style and not force:
                return {"ok": True, "same": True, "why": "already in that style"}
            srt = text if ext == ".srt" else substyle.ass_to_srt(text)
            new = _sidecar(path, ".srt" if style == "plain" else ".ass")
            body = srt if style == "plain" else substyle.to_ass(srt, style, label, top=_top(file_id))
            with open(new + ".part", "w", encoding="utf-8" if style == "plain" else "utf-8-sig") as f:
                f.write(body)
            os.replace(new + ".part", new)
            if new != side:
                os.remove(side)
            return {"ok": True, "where": "sidecar", "was": was, "now": style}
    # INSIDE THE FILE.
    if not path.lower().endswith(".mkv"):
        return {"ok": False, "why": "not .mkv"}
    if fileops.is_locked(path):
        return {"ok": False, "why": "the file is in use"}
    j = _mkvj(path)
    subs = [t for t in j.get("tracks", []) if t.get("type") == "subtitles"]
    eng_text = [(i, t) for i, t in enumerate(subs)
                if (t.get("properties") or {}).get("language") in ("eng", "en")
                and any(k in (t.get("codec") or "") for k in ("SubRip", "SubStationAlpha", "SSA", "ASS"))]
    named = [(i, t) for i, t in eng_text if (t.get("properties") or {}).get("track_name") == track]
    made_here = track == TRACK_NAME and any(
        x.get("file_id") == int(file_id) and x.get("ok") and x.get("where") == "embedded"
        and not x.get("dub") for x in _recent())
    pick = named[0] if named else (eng_text[0] if len(eng_text) == 1 and made_here else None)
    if not pick and not (srt_text and add):
        return {"ok": False, "why": "cannot tell which English track is the one nuarr made - left alone"}
    if pick:
        ordn, t = pick
        # WITH NEW TEXT IN HAND the old track is only thrown away, so it is not
        # read: that was the whole file read twice for nothing.
        was = "earlier" if srt_text else _style_of_track(path, t, ordn)
        if was == style and not srt_text and not force:
            return {"ok": True, "same": True, "why": "already in that style"}
        fmt = "srt" if "SubRip" in (t.get("codec") or "") else "ass"
        raw = "" if srt_text else quiet_run(
            [_ffmpeg_exe(), "-v", "error", "-i", path, "-map", f"0:s:{ordn}", "-f", fmt, "-"],
            capture_output=True, timeout=_read_time(path)).stdout.decode("utf-8", "replace")
        srt = srt_text or (raw if fmt == "srt" else substyle.ass_to_srt(raw))
    else:
        # ADDING, not replacing: the file has no track of nuarr's yet
        t, was, srt = None, "none", srt_text
    if len(substyle.srt_cues(srt)) < (1 if srt_text else 3):
        return {"ok": False, "why": "could not read the track back out"}
    try:
        _dur = float((j.get("container") or {}).get("properties", {}).get("duration") or 0) / 1e9
        srt, _cut = _fit_to_length(srt, _dur)
        if _cut:
            joblog.log(f"subtitle maker: {label} - {_cut} line(s) ran past the end of the picture; "
                       "cut to fit so the file keeps its length", "info")
    except Exception:                                            # noqa: BLE001
        pass
    work = os.path.join(str(DATA_DIR), f"restyle.{file_id}" + (".srt" if style == "plain" else ".ass"))
    with open(work, "w", encoding="utf-8" if style == "plain" else "utf-8-sig") as f:
        f.write(srt if style == "plain" else substyle.to_ass(srt, style, label, top=_top(file_id)))
    ok_room, why_room = fileops.cache_room(os.path.getsize(path))
    if not ok_room:
        return {"ok": False, "why": why_room}
    tmp = fileops.cache_temp(".mkv", "restyle")
    have = {(a.get("file_name") or "").lower() for a in j.get("attachments", [])}
    cmd = ([subembed._mkvmerge(), "-o", tmp]
           + (["--subtitle-tracks", "!" + str(t["id"])] if t else []) + [path,
           "--language", "0:eng", "--track-name", f"0:{track}",
           "--default-track-flag", "0:" + ("yes" if default else "no"), work])
    for fp in ([] if style == "plain" else substyle.font_paths(style)):
        if os.path.basename(fp).lower() not in have:
            cmd += ["--attachment-mime-type", "application/x-truetype-font", "--attach-file", fp]
    try:
        res = quiet_run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3600)
        if res.returncode not in (0, 1):
            return {"ok": False, "why": f"mkvmerge said: {(res.stdout or '')[-200:]}"}
        # READ IT BACK before anything replaces the original.
        k = _mkvj(tmp)
        kinds = lambda d, ty: sum(1 for x in d.get("tracks", []) if x.get("type") == ty)
        if kinds(k, "video") != kinds(j, "video") or kinds(k, "audio") != kinds(j, "audio") \
                or kinds(k, "subtitles") != kinds(j, "subtitles") + (0 if t else 1):
            return {"ok": False, "why": "the rebuilt file does not have the same tracks - nothing was replaced"}
        new = [x for x in k.get("tracks", []) if (x.get("properties") or {}).get("track_name") == track]
        want = "SubRip" if style == "plain" else "SubStationAlpha"
        if not new or want not in (new[0].get("codec") or ""):
            return {"ok": False, "why": "the restyled track is not in the rebuilt file - nothing was replaced"}
        d0 = float((j.get("container") or {}).get("properties", {}).get("duration") or 0) / 1e9
        d1 = float((k.get("container") or {}).get("properties", {}).get("duration") or 0) / 1e9
        if d0 and abs(d0 - d1) > 2:
            return {"ok": False, "why": f"the rebuilt file runs {d1:.0f}s against {d0:.0f}s - nothing was replaced"}
        from .jobs import outside_commit as _oc
        rep = fileops.safe_replace(path, tmp, **_oc(path, "submake"))
        if not getattr(rep, "ok", False):
            return {"ok": False, "why": f"could not put the rebuilt file in place: {getattr(rep, 'detail', '') or getattr(rep, 'why', '')}"}
        # THE FILE'S FACTS FOLLOW IT. Only a subtitle track was added or
        # swapped; the audio and the picture are the same streams in the
        # same order, so the listen verdicts and the decode verdict are
        # re-keyed to the new bytes rather than earned again (a 9 s listen
        # and a decode check ran after the first embed, for nothing). The
        # subtitle facts are NOT carried: those tracks did change.
        try:
            from . import audiolang as _al, integrity as _integ
            _al.restamp(int(file_id), path)
            _integ.carry(int(file_id), path)
        except Exception:                                        # noqa: BLE001
            pass
    finally:
        fileops._quiet_remove(tmp)
        try:
            os.remove(work)
        except OSError:
            pass
    try:
        from . import jobs as _jobs
        pr = quiet_run([_jobs._ffprobe_exe(), "-v", "quiet", "-print_format", "json", "-show_streams",
                        "-show_format", path], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=180)
        data = json.loads(pr.stdout or "{}")
        if data.get("streams"):
            _jobs.cache_probe(int(file_id), data)
            from . import plexqueue
            plexqueue.enqueue(int(file_id), path, why=plexqueue.SUBS_REPLACED)
    except Exception:                                            # noqa: BLE001
        pass
    if was == "none":
        joblog.log(f"subtitle maker: {label} - nuarr's track added to the file ({style})", "ok")
    else:
        joblog.log(f"subtitle maker: {label} restyled {was} -> {style}", "ok")
    return {"ok": True, "where": "embedded", "was": was, "now": style}


RESTYLE: dict = {"running": False, "done": 0, "total": 0, "last": [], "at": 0.0}


def _set_style(file_id: int, style: str) -> None:
    rows = _recent()
    for x in rows:
        if x.get("file_id") == file_id and x.get("ok"):
            x["style"] = style
    kv_set(KV_RECENT, json.dumps(rows))


def style_counts() -> dict:
    """{group: {"made": n, "other": n}} - made ones not in the group's style
    now (a row from before styles existed was plain SRT)."""
    from . import substyle
    ch = substyle.chosen()
    out = {g: {"made": 0, "other": 0} for g in ch}
    seen = set()
    for x in _recent():
        if not x.get("ok") or x.get("file_id") in seen:
            continue
        seen.add(x.get("file_id"))
        g = substyle.group_of(x.get("library") or "")
        out[g]["made"] += 1
        out[g]["other"] += int((x.get("style") or "plain") != ch[g])
    return out


def restyle_all(group: str = "") -> dict:
    """Every subtitle the maker has made, in its group's style now."""
    from . import heavy as _heavy, substyle
    rows = [x for x in _recent() if x.get("ok") and x.get("file_id")]
    seen, todo = set(), []
    for x in rows:
        if x["file_id"] in seen:
            continue
        seen.add(x["file_id"])
        if not group or substyle.group_of(x.get("library") or "") == group:
            todo.append(x)
    got, holder = _heavy.claim("Subtitle restyle", ttl=3600)
    if not got:
        return {"ok": False, "why": f"{holder} has the lane - try again when it is done"}
    RESTYLE.update(running=True, done=0, total=len(todo), last=[], at=time.time())
    try:
        for x in todo:
            try:
                res = restyle_one(int(x["file_id"]))
            except Exception as e:                               # noqa: BLE001
                res = {"ok": False, "why": f"{type(e).__name__}: {e}"[:160]}
            RESTYLE["last"].append({"label": x.get("label"), **res})
            if res.get("ok") and res.get("now"):
                _set_style(int(x["file_id"]), res["now"])
            RESTYLE["done"] += 1
    finally:
        RESTYLE["running"] = False
        _heavy.release("Subtitle restyle")
    return {"ok": True, "results": RESTYLE["last"]}


def as_running() -> list:
    """The maker as a worker card, for the job feed the dashboard and the
    Processing System draw from - so a file being given subtitles shows where
    every other piece of running work does, not only on the Subtitles page.
    Empty when nothing is being made."""
    return []                    # the maker is a queue job now; its card comes from RUNNING
    if not STATE.get("running"):
        return []
    from . import outside as _out
    fid = STATE.get("file_id")
    el = time.time() - float(STATE.get("started") or time.time())
    pct = max(0.0, min(1.0, float(STATE.get("pct") or 0) / 100.0))
    eta = round(el / pct - el) if 0.05 < pct < 1 else None
    stage = STATE.get("stage") or "starting"
    return [{
        "job_id": f"submake-{fid}", "pool": "submake", "kind": "submake",
        "title": STATE.get("label") or "", "file": STATE.get("file") or "",
        "path": "", "stage": stage + (f" - {STATE['note']}" if STATE.get("note") else ""),
        "progress": pct, "elapsed_s": round(el), "eta_s": eta, "eta_est": True,
        "plan": "make English subtitles - Whisper for what is said, OCR and Qwen for what is written",
        "why_pool": ("The Subtitle maker: English subtitles for a file that has none. One file "
                     "at a time on the heavy lane; it runs outside the job queue, in its own "
                     "process, and follows the library's sidecar rule when it is done."),
        "doing": {"tool": "Whisper large-v3 + PaddleOCR + Qwen2.5-7B", "hw": "GPU",
                  "why": stage},
        "actions": [{"kind": "subtitle", "what": "make English subtitles",
                     "why": "the file has no subtitles anyone here can read", "detail": ""}],
        "venc": None, "fps": 0.0, "speed": 0.0, "paused_for_viewer": False,
        "paused_for_load": False, "pace_factor": 0.0, "pace_why": "", "cancelled": False,
        "by_bytes": False, "disk": _out.disk_of(fid), "dest_disk": "", "lang": STATE.get("lang") or "",
        "library": STATE.get("library") or "", "file_id": fid,
        **{k: v for k, v in _out.fields("submake", pct, media_s=float(STATE.get("duration") or 0)).items()
           if v is not None or k != "eta_s"},
    }]


# ------------------------------------------------------------- the models --
LLM_REPO = "jncraton/Qwen2.5-7B-Instruct-ct2-int8"
LLM_DIR = os.path.join(str(DATA_DIR), "llm", "qwen2.5-7b-instruct-ct2-int8")
WHISPER_LARGE_DIR = os.path.join(str(DATA_DIR), "whisper", "models--Systran--faster-whisper-large-v3")
# NLLB-200 was tried first and could not read hiragana (see submake_worker's
# docstring). Its download stayed behind; it is offered for removal, never used.
NLLB_DIR = os.path.join(str(DATA_DIR), "nllb")
LLM_STATE: dict = {"busy": "", "result": None, "error": "", "at": 0.0}


def _dir_size(p: str) -> int:
    # Each file once: the Hugging Face cache links the same blob under both
    # blobs/ and snapshots/, and adding both doubled large-v3 to 6.2 GB.
    n, seen = 0, set()
    for root, _d, files in os.walk(p):
        for f in files:
            try:
                st = os.stat(os.path.join(root, f))
            except OSError:
                continue
            key = (st.st_dev, st.st_ino)
            if st.st_ino and key in seen:
                continue
            seen.add(key)
            n += st.st_size
    return n


def _last_use(kind: str) -> float:
    """When a made file last used this model: Whisper for any made file,
    Qwen only for one that had on-screen text to translate."""
    for r in _recent():
        if r.get("ok") and (kind == "whisper" or (r.get("onscreen") or 0) > 0):
            return float(r.get("at") or 0)
    return 0.0


def models_info() -> dict:
    try:
        import ctranslate2
        ct2, cuda = ctranslate2.__version__, ctranslate2.get_cuda_device_count()
    except Exception as e:                                       # noqa: BLE001
        ct2, cuda = f"not importable: {type(e).__name__}", 0
    llm_ok = os.path.exists(os.path.join(LLM_DIR, "model.bin"))
    wl_ok = os.path.isdir(WHISPER_LARGE_DIR)
    return {
        "llm": {"repo": LLM_REPO, "name": "Qwen2.5-7B-Instruct", "quant": "int8 (CTranslate2)",
                "path": LLM_DIR, "present": llm_ok,
                "size": _dir_size(LLM_DIR) if llm_ok else 0,
                "tokenizer": os.path.exists(os.path.join(LLM_DIR, "tokenizer.json")),
                "ctranslate2": ct2, "cuda_devices": cuda,
                "compute": "int8_float16 on the GPU" if cuda else "int8 on the CPU",
                "last_used": _last_use("llm")},
        "whisper_large": {"name": "large-v3", "path": WHISPER_LARGE_DIR, "present": wl_ok,
                          "size": _dir_size(WHISPER_LARGE_DIR) if wl_ok else 0,
                          "last_used": _last_use("whisper")},
        "nllb": {"path": NLLB_DIR, "present": os.path.isdir(NLLB_DIR),
                 "size": _dir_size(NLLB_DIR) if os.path.isdir(NLLB_DIR) else 0},
        "languages": languages(),
        "state": dict(LLM_STATE),
        "lane": heavy.state(),
    }


def languages() -> list:
    """Every audio language the library holds, and what the Subtitle maker
    can do for it - worked out from the library each time, so a language that
    shows up tomorrow is on this list tomorrow with nothing to add."""
    from . import langpolicy
    from .submake_worker import lang_plan
    tot: dict = {}
    libs: dict = {}
    for lib, sides in (langpolicy.library_languages() or {}).items():
        for code, n in ((sides or {}).get("audio") or {}).items():
            tot[code] = tot.get(code, 0) + int(n or 0)
            libs.setdefault(code, []).append(lib)
    out = []
    for code, n in sorted(tot.items(), key=lambda x: -x[1]):
        p = lang_plan(code)
        out.append({"code": code, "name": p["name"], "tracks": n, "libraries": libs[code],
                    "english": p["a2"] == "en", "untagged": code in ("und", "un", "zxx", "mis", ""),
                    "speech": bool(p["whisper"]), "picture": p["ocr"] or "",
                    "translate": p["a2"] != "en"})
    return out


def remove_nllb() -> dict:
    import shutil
    if not os.path.isdir(NLLB_DIR):
        return {"ok": True, "freed": 0}
    n = _dir_size(NLLB_DIR)
    shutil.rmtree(NLLB_DIR, ignore_errors=True)
    joblog.log(f"removed the unused NLLB translation model ({n / 1e9:.1f} GB)", "info")
    return {"ok": not os.path.isdir(NLLB_DIR), "freed": n}


async def llm_job(what: str) -> None:
    """'test' translates a few lines; 'fetch' downloads the model. Both in a
    worker process, on the heavy lane, so neither can collide with a run."""
    got, holder = heavy.claim(f"Qwen {what}", ttl=3600)
    if not got:
        LLM_STATE.update(error=f"{holder} is using the GPU lane - try when it finishes", busy="")
        return
    LLM_STATE.update(busy=what, result=None, error="", at=time.time())
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        p = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.submake_worker", "--src", "-", "--out", "-",
            "--data", str(DATA_DIR), "--ffmpeg", "-", f"--llm-{what}", cwd=root,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            creationflags=NO_WINDOW)
        out, _ = await p.communicate()
        for ln in out.decode("utf-8", "replace").splitlines():
            try:
                d = json.loads(ln)
            except Exception:                                    # noqa: BLE001
                continue
            if "llm" in d:
                LLM_STATE["result"] = d["llm"]
            if d.get("error"):
                LLM_STATE["error"] = d["error"]
        if p.returncode and not LLM_STATE["result"] and not LLM_STATE["error"]:
            LLM_STATE["error"] = f"the worker stopped (exit {p.returncode})"
    finally:
        LLM_STATE["busy"] = ""
        heavy.release(f"Qwen {what}")


def snapshot() -> dict:
    q = _queue()
    rows = []
    for x in q:
        r = _row(int(x["file_id"]))
        if r:
            rows.append({"file_id": r["id"], "label": display_label(r["title"], r["season"], r["episode"], r["path"]),
                         "library": r["library"] or "", "file": os.path.basename(r["path"]),
                         "lang": _lang_of(r), "at": x.get("at")})
    return {"state": dict(STATE), "queue": rows, "recent": _where_now(_recent()), "lane": heavy.state()}


def _where_now(recent: list) -> list:
    """WHERE THE SUBTITLES ARE NOW, not where they were put. A row said
    "beside it" for a file whose loose copy had since been taken inside (the
    Maoyu six), or for a file that was deleted and downloaded again, or for a
    make whose track the duplicate rule later dropped in favour of the
    release's own. Read off the stored probe, so it is cheap."""
    out = []
    try:
        ids = list({int(x["file_id"]) for x in recent if x.get("ok") and x.get("file_id")})
        probes: dict = {}
        files: dict = {}
        with cursor() as cur:
            for i in range(0, len(ids), 400):
                chunk = ids[i:i + 400]
                q = ",".join("?" * len(chunk))
                for r in cur.execute(f"SELECT file_id, json FROM file_probes WHERE file_id IN ({q})", chunk):
                    probes[int(r["file_id"])] = r["json"] or ""
                for r in cur.execute(f"SELECT id, path, state FROM files WHERE id IN ({q})", chunk):
                    files[int(r["id"])] = (r["path"] or "", r["state"] or "")
    except Exception:                                            # noqa: BLE001
        return recent
    for x in recent:
        x = dict(x)
        fid = int(x.get("file_id") or 0)
        if x.get("ok") and fid:
            path, st = files.get(fid, ("", ""))
            now, why = "", ""
            if not path or st in ("deleted", "duplicate") or not os.path.exists(path):
                now, why = "gone", "the file is no longer in the library"
            else:
                ours = other_eng = False
                try:
                    for s_ in (json.loads(probes.get(fid) or "{}").get("streams") or []):
                        if s_.get("codec_type") != "subtitle":
                            continue
                        t = s_.get("tags") or {}
                        if (t.get("title") or "") == TRACK_NAME:
                            ours = True
                        elif (t.get("language") or "").lower() in ("eng", "en"):
                            other_eng = True
                except Exception:                                # noqa: BLE001
                    pass
                if ours:
                    now, why = "in the file", f"inside the file as the track {TRACK_NAME}"
                elif _have_sidecar(path):
                    now, why = "beside it", "a loose .en file beside the video"
                elif pending_item(fid):
                    now, why = "waiting to go in", "made; in subs-pending until it is embedded"
                elif other_eng:
                    now, why = "replaced", "the file carries the release's own English track; nuarr's was dropped as the lesser duplicate"
                else:
                    now, why = "gone", "neither inside the file nor beside it any more"
            x["now"], x["now_why"] = now, why
        out.append(x)
    return out


async def watch() -> None:
    """The queue resumes its own rows after a restart; nothing to do."""
    return None
