r"""nuarr - subtitle timing: find text subtitles that do not keep time with the speech, and fix them.

WHY. A subtitle can be the right words for the right episode and still be
wrong: every line two seconds late, or in step for the first scene and three
seconds behind by the end. Nothing else in nuarr looks at WHEN a line shows,
only at what it says and what it is for. Blue Skies S01E01 (NoRBiT WEB) had
both English tracks drifting 1 part in 1001 - timed against a 24 fps copy
of an episode that plays at 23.976 - so by minute 50 every line came 2.8 s
after it was spoken.

HOW IT MEASURES - see subtiming_worker. Speech is found in the audio with the
voice detector that ships with faster-whisper (CPU, about 15 s an episode),
each text track's spoken lines are lined up against it, every known
frame-rate mismatch and every offset up to 30 s is tried, and the file is
then checked five minutes at a time, before and after the correction.

WHAT IT DOES WITH THE ANSWER
  ok       in step - recorded, not looked at again until the file changes
  offset   every line early or late by the same amount
  drift    a frame-rate mismatch - further out each minute
  piecewise timed to another cut - one offset per stretch of the episode,
           found by hearing the whole file (subtiming_worker.pw_stage) and
           applied by rewriting the cue times (fix_piecewise)
           both are FIXED in auto: mkvmerge --sync moves (and stretches) that
           track's timestamps; nothing is converted, the track keeps its
           codec, its title, its flags. The rebuilt file is measured again and
           only replaces the original if every fixed track is now in step.
  messy    out of step but no single correction fixes it - another cut, a
           missing scene. Left alone and shown on the page.
  unsure   too little speech to tell (music, silence, a raw with signs only)

Picture tracks (PGS, VobSub) are not measured; forced and signs-only tracks
are skipped - they are not meant to follow the dialogue.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import threading
import time

from . import joblog
from .config import DATA_DIR, NO_WINDOW, hidden_si
from .db import cursor, kv_get, kv_set

KV_MODE = "subtiming.mode"          # off | advise | auto
KV_PER_HOUR = "subtiming.per_hour"
KV_PAUSED = "subtiming.paused"
KV_WORKERS = "subtiming.workers"
DEFAULT_WORKERS = 3
DEFAULT_MODE = "auto"
DEFAULT_PER_HOUR = 60
TICK_S = 120.0
# NEW FILES AT FULL PACE, THE REST AS A BACKLOG (2026-11-21). A sweep of 2,309
# older "in step" files found 10 with damaged timing (0.4%) for most of a day of
# queue time, so the old library is not swept at the hourly budget any more.
# A file that arrived - or was rewritten, which changes its mtime - within
# FRESH_DAYS is checked at the full rate, ahead of everything; older unchecked
# files trickle at KV_BACKLOG per hour at a priority under every other job.
FRESH_DAYS = 3.0
KV_BACKLOG = "subtiming.backlog_per_hour"
DEFAULT_BACKLOG = 10
PRIO_FRESH, PRIO_BACKLOG = 80, 10
WORKER_TIMEOUT = 1800
TEXT_LIKE = tuple(f'%"codec_name":"{c}"%' for c in ("subrip", "ass", "ssa", "webvtt", "mov_text"))
_READY = False
_LOCK = threading.Lock()
STATE: dict = {"running": False, "file_id": 0, "label": "", "stage": "", "pct": 0.0, "started": 0.0,
               "last_run": 0.0, "last_result": "", "next_run": 0.0, "hour_count": 0, "hour_start": 0.0}
_STOP = {"flag": False}
# ONE STATE PER WORKER. STATE keeps the totals and mirrors the first worker
# for the old single-file readers; SLOTS holds every file being checked.
SLOTS: dict = {}                 # slot -> {"file_id","label","stage","pct","started"}
_SLOT_LOCK = threading.Lock()
_T = threading.local()


def _st() -> dict:
    return getattr(_T, "st", None) or STATE


def _key() -> str:
    return getattr(_T, "key", None) or "subtiming"


def _mirror() -> None:
    first = next(iter(SLOTS.values()), None)
    if first:
        STATE.update(running=True, file_id=first["file_id"], label=first["label"],
                     stage=first["stage"], pct=first["pct"], started=first["started"])
    else:
        STATE.update(running=False, file_id=0, stage="", pct=0.0)


def slots() -> list:
    with _SLOT_LOCK:
        return [dict(v, slot=k) for k, v in sorted(SLOTS.items())]


class _WorkerState(dict):
    """A check's state dict that also drives a queue Worker's card: the
    stage and the percentage go to the card as they are set here."""
    def __init__(self, w, **kw):
        super().__init__(**kw)
        self.w = w

    def __setitem__(self, k, v):
        super().__setitem__(k, v)
        self._push(k, v)

    def update(self, *a, **kw):
        super().update(*a, **kw)
        for k, v in dict(*a, **kw).items():
            self._push(k, v)

    def _push(self, k, v):
        try:
            if k == "stage":
                self.w.set_stage(str(v)[:60])
            elif k == "pct":
                self.w.progress = max(0.0, min(1.0, float(v or 0) / 100.0))
        except Exception:                                        # noqa: BLE001
            pass
_WAIT: dict = {"at": 0.0, "n": -1}


def init() -> None:
    global _READY
    if _READY:
        return
    with cursor() as cur:
        cur.execute("""CREATE TABLE IF NOT EXISTS subtiming(
            file_id INTEGER PRIMARY KEY, at REAL NOT NULL, mtime REAL NOT NULL DEFAULT 0,
            path TEXT NOT NULL DEFAULT '', label TEXT NOT NULL DEFAULT '',
            verdict TEXT NOT NULL DEFAULT '', action TEXT NOT NULL DEFAULT '',
            note TEXT NOT NULL DEFAULT '', tracks TEXT NOT NULL DEFAULT '[]', secs REAL NOT NULL DEFAULT 0)""")
        cur.execute("CREATE INDEX IF NOT EXISTS ix_subtiming_at ON subtiming(at)")
    _READY = True


def mode() -> str:
    m = str(kv_get(KV_MODE) or DEFAULT_MODE)
    return m if m in ("off", "advise", "auto") else DEFAULT_MODE


def set_mode(m: str) -> str:
    if m not in ("off", "advise", "auto"):
        raise ValueError("mode is off, advise or auto")
    kv_set(KV_MODE, m)
    return m


def per_hour() -> int:
    try:
        return max(1, min(600, int(kv_get(KV_PER_HOUR) or DEFAULT_PER_HOUR)))
    except Exception:                                            # noqa: BLE001
        return DEFAULT_PER_HOUR


def set_per_hour(n: int) -> int:
    kv_set(KV_PER_HOUR, str(max(1, min(600, int(n)))))
    return per_hour()


def workers() -> int:
    try:
        return max(1, min(8, int(kv_get(KV_WORKERS) or DEFAULT_WORKERS)))
    except Exception:                                            # noqa: BLE001
        return DEFAULT_WORKERS


def set_workers(n: int) -> int:
    kv_set(KV_WORKERS, str(max(1, min(8, int(n)))))
    return workers()


def _pool_width() -> int:
    """How many run at once - the queue pool's knob (Concurrency page)."""
    try:
        from . import jobs as _jobs
        return int(_jobs._capacity("subtiming"))
    except Exception:                                            # noqa: BLE001
        return workers()


def paused() -> bool:
    return str(kv_get(KV_PAUSED) or "0") == "1"


def set_paused(on: bool) -> None:
    kv_set(KV_PAUSED, "1" if on else "0")


def _label(path: str) -> str:
    try:
        from .db import label_for
        with cursor() as cur:
            r = cur.execute("SELECT id FROM files WHERE path=?", (path,)).fetchone()
        return label_for(path=path, file_id=(r["id"] if r else None))
    except Exception:                                            # noqa: BLE001
        b = os.path.splitext(os.path.basename(path))[0]
        return b.split(" [")[0][:90]


# ------------------------------------------------------------------ queue ----
# NOT "LEFT JOIN subtiming ... (t.file_id IS NULL OR ABS(...) > 2)": for that
# shape the planner nested a full scan of subtiming inside the files loop -
# minutes a tick, every two minutes, so the checker managed 35 an hour
# against a cap of 200. NOT EXISTS is a key lookup per file: 3.4 s.
# LEFT ALONE BEFORE 2026-11-28 = OFFERED ONCE MORE. The script alignment
# (subalign) can save tracks the old line-by-line repair gave up on; a file
# left alone or whose fix failed before it existed is checked again, once -
# the new row's "at" is after ALIGN_AT, so it is not offered a third time.
ALIGN_AT = 1795933200
_UNCHECKED = ("NOT EXISTS (SELECT 1 FROM subtiming t WHERE t.file_id=f.id AND ABS(t.mtime - f.mtime) <= 2 "
              f"AND NOT (t.at < {ALIGN_AT} AND (t.verdict IN ('uneven','messy') OR t.action LIKE 'fix failed%')))")


def backlog_per_hour() -> int:
    try:
        return max(0, int(kv_get(KV_BACKLOG) or DEFAULT_BACKLOG))
    except (TypeError, ValueError):
        return DEFAULT_BACKLOG


def set_backlog_per_hour(n: int) -> int:
    kv_set(KV_BACKLOG, str(max(0, int(n))))
    return backlog_per_hour()


def _fresh_since() -> float:
    return time.time() - FRESH_DAYS * 86400


def candidates(limit: int = 20, skip_disks: set | None = None, fresh: bool | None = None) -> list:
    """Files with a text subtitle track, not yet checked as they are now -
    newest first, so what was just imported is looked at within minutes.
    skip_disks: hot disks left out in the query itself - the newest files
    mostly land on one disk, and slicing after the fact left one or two."""
    init()
    like = " OR ".join(["p.json LIKE ?"] * len(TEXT_LIKE))
    skip = sorted(d for d in (skip_disks or set()) if d)
    skip_sql = f"AND COALESCE(f.pool_disk,'') NOT IN ({','.join('?' * len(skip))}) " if skip else ""
    try:
        from .jobs import held_files
        held = held_files()
    except Exception:                                            # noqa: BLE001
        held = frozenset()
    if held:                        # waiting on you - see jobs.held_for_person
        skip_sql += f"AND f.id NOT IN ({','.join(str(int(i)) for i in held)}) "
    if fresh is not None:           # new (or rewritten) files vs the backlog
        since = float(_fresh_since())
        cond = f"(COALESCE(f.first_seen, 0) >= {since} OR f.mtime >= {since})"
        skip_sql += f"AND {cond} " if fresh else f"AND NOT {cond} "
    with cursor() as cur:
        rows = cur.execute(
            f"SELECT f.id, f.path, f.mtime, f.pool_disk, f.duration FROM files f JOIN file_probes p ON p.file_id=f.id "
            f"WHERE f.state NOT IN ('deleted','duplicate') AND f.duration > 300 {skip_sql}"
            f"AND {_UNCHECKED} "
            f"AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.file_id=f.id AND j.state IN ('queued','running','pending')) "
            f"AND ({like}) "
            f"ORDER BY COALESCE(f.first_seen, 0) DESC LIMIT ?", (*skip, *TEXT_LIKE, int(limit))).fetchall()
    return [dict(r) for r in rows]


def waiting() -> int:
    """How many are left - counted at most every ten minutes (a LIKE over every probe)."""
    if time.time() - _WAIT["at"] < 600 and _WAIT["n"] >= 0:
        return _WAIT["n"]
    init()
    like = " OR ".join(["p.json LIKE ?"] * len(TEXT_LIKE))
    with cursor() as cur:
        n = cur.execute(
            f"SELECT COUNT(*) n FROM files f JOIN file_probes p ON p.file_id=f.id "
            f"WHERE f.state NOT IN ('deleted','duplicate') AND f.duration > 300 AND {_UNCHECKED} "
            f"AND ({like})", TEXT_LIKE).fetchone()["n"]
    _WAIT.update(at=time.time(), n=int(n))
    return _WAIT["n"]


# ---------------------------------------------------------------- measure ----
def _measure(path: str, tracks: str = "", check_only: bool = False, words_always: bool = False,
             words_check: bool = False) -> dict:
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    py = sys.executable
    if py.lower().endswith("pythonw.exe"):
        py = py[:-5] + ".exe" if os.path.exists(py[:-5] + ".exe") else py
    cmd = [py, "-m", "app.subtiming_worker", "--src", path]
    if tracks:
        cmd += ["--tracks", tracks]
    if check_only:
        cmd += ["--check-only"]
    from . import outside as _out
    st, key = _st(), _key()      # the reader thread below is not this worker's thread
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                         errors="replace", cwd=root, creationflags=NO_WINDOW | 0x00004000,   # below normal
                         startupinfo=hidden_si(), stdin=subprocess.DEVNULL,
                         env=(dict(os.environ, **({"NUARR_WORDS_ALWAYS": "1", "NUARR_WORDS_BIG": "1"} if words_always else {}),
                                   **({"NUARR_WORDS_CHECK": "1"} if words_check else {}))
                              if (words_always or words_check) else None))
    _out.set_pid(key, p.pid)
    # PROGRESS AS IT GOES: the worker says "PROG i/n what" on stderr per piece
    base, span = (82.0, 8.0) if check_only else (5.0, 30.0)
    errs = []

    def _err():
        try:
            for ln in p.stderr:
                if ln.startswith("PROG "):
                    try:
                        i, n = ln.split()[1].split("/")
                        st["pct"] = base + span * int(i) / max(1, int(n))
                        if ln.count(" ") >= 2:
                            # WHICH METHOD IS RUNNING is in the worker's own words
                            # (method 1 / 2 / 3); the same passes run again to test
                            # a rebuilt file, and say so.
                            st["stage"] = (("checking the result \u00b7 " if (check_only or words_always) else "")
                                           + ln.split(" ", 2)[2].strip())
                    except Exception:                                # noqa: BLE001
                        pass
                else:
                    errs.append(ln)
                    del errs[:-20]
        except (ValueError, OSError):    # pipe closed under us (worker killed): nothing more to read
            pass
    th = threading.Thread(target=_err, daemon=True)
    th.start()
    out = ""
    try:
        for ln in p.stdout:
            out += ln
        p.wait(timeout=WORKER_TIMEOUT)
    except subprocess.TimeoutExpired:
        p.kill()
    th.join(5)
    try:
        return json.loads((out or "").strip().splitlines()[-1])
    except Exception:                                            # noqa: BLE001
        return {"ok": False, "why": ([e.strip() for e in errs if e.strip()] or ["the measurement said nothing"])[-1][:300]}


def _retime(path: str, ords: list) -> dict:
    """{ord: {"text", stats...}} - each named track rewritten line by line onto
    its words (subtiming_worker.retime_words). Nothing is changed here."""
    import tempfile
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    py = sys.executable
    if py.lower().endswith("pythonw.exe"):
        py = py[:-5] + ".exe" if os.path.exists(py[:-5] + ".exe") else py
    out: dict = {}
    st, key = _st(), _key()
    from . import outside as _out
    # large-v3 when the card can make room for it within a minute, else small
    small = []
    try:
        from . import gpubudget as _gb
        st["stage"] = "method 3 \u00b7 making room on the card for Whisper large-v3"
        if not _gb.make_room(_gb.COST_GB["whisper"], "subtiming", 60)[0]:
            small = ["--small"]
    except Exception:                                            # noqa: BLE001
        pass
    with tempfile.TemporaryDirectory(prefix="nuarr_retime_") as td:
        p = subprocess.Popen([py, "-m", "app.subtiming_worker", "--src", path, "--tracks",
                              ",".join(str(o) for o in ords), "--retime-out", td] + small,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
                             errors="replace", cwd=root, creationflags=NO_WINDOW | 0x00004000,
                             startupinfo=hidden_si(), stdin=subprocess.DEVNULL)
        _out.set_pid(key, p.pid)

        def _err():
            try:
                for ln in p.stderr:
                    if ln.startswith("PROG "):
                        try:
                            i, n = ln.split()[1].split("/")
                            st["pct"] = 36.0 + 40.0 * int(i) / max(1, int(n))
                            st["stage"] = ln.split(" ", 2)[2].strip() if len(ln.split(" ", 2)) > 2 \
                                else "method 3 · hearing every word"
                        except Exception:                            # noqa: BLE001
                            pass
            except (ValueError, OSError):    # pipe closed under us: nothing more to read
                pass
        # STDOUT ON ITS OWN THREAD, NOT communicate(). communicate() reads
        # stderr too, so it raced _err for the PROG lines and closed the pipe
        # under it - "I/O operation on closed file" in server.out (2026-12-05).
        so_buf: list = []

        def _so():
            try:
                so_buf.append(p.stdout.read())
            except (ValueError, OSError):
                pass
        th = threading.Thread(target=_err, daemon=True)
        th.start()
        tho = threading.Thread(target=_so, daemon=True)
        tho.start()
        try:
            p.wait(timeout=WORKER_TIMEOUT * 2)
        except subprocess.TimeoutExpired:
            p.kill()
            return {}
        tho.join(10)
        th.join(5)
        so = "".join(so_buf)
        try:
            res = json.loads((so or "").strip().splitlines()[-1])
        except Exception:                                        # noqa: BLE001
            return {}
        for t in res.get("tracks") or []:
            if t.get("ok") and os.path.exists(t.get("file") or ""):
                t["text"] = io.open(t["file"], encoding="utf-8", newline="").read()
                out[int(t["ord"])] = t
    return out


def _ratio(k: float) -> str:
    """mkvmerge's o/p for a factor - exact for the mismatches we know."""
    from fractions import Fraction
    return str(Fraction(k).limit_denominator(100000)).replace(" ", "") if k != 1.0 else ""


# -------------------------------------------------------------------- fix ----
def fix(file_id: int, path: str, tracks: list) -> dict:
    """Rewrite the file with each named track's timing corrected; measure the
    result; replace the original only if every one is now in step."""
    from . import fileops
    from .subembed import _mkvmerge, have_mkvmerge, _live_sub_tracks, _run_reporting, _plain, _size
    if os.path.splitext(path)[1].lower() != ".mkv":
        return {"ok": False, "why": "not a Matroska file - mkvmerge cannot rewrite it in place"}
    if not have_mkvmerge():
        return {"ok": False, "why": "mkvmerge is not installed"}
    if fileops.is_locked(path):
        return {"ok": False, "why": "the file is in use"}
    live = {t["ord"]: t for t in _live_sub_tracks(path)}
    cmd_sync = []
    for t in tracks:
        m = live.get(t["ord"])
        if m is None:
            return {"ok": False, "why": f"subtitle track {t['ord'] + 1} is not where it was measured"}
        spec = f"{m['id']}:{int(round(t['offset'] * 1000))}"
        if t["rate"] != 1.0:
            spec += "," + _ratio(t["rate"])
        cmd_sync += ["--sync", spec]
    ok_room, why_room = fileops.cache_room(_size(path))
    if not ok_room:
        return {"ok": False, "why": why_room}
    tmp = fileops.cache_temp(".mkv", "subtiming")
    with fileops.cache_reserve(_size(path)):
        st, key = _st(), _key()

        def _rep(p):
            st["pct"] = 40 + 0.4 * float(p or 0)
        st["stage"] = "fixing \u00b7 shifting the track (one offset or frame rate)"
        from . import outside as _out
        r = _run_reporting([_mkvmerge(), "-o", tmp] + cmd_sync + [path], _rep,
                           on_pid=lambda pid: _out.set_pid(key, pid))
        if r.returncode >= 2 or not os.path.exists(tmp):
            fileops._quiet_remove(tmp)
            return {"ok": False, "why": (r.stderr or r.stdout or "mkvmerge failed").strip()[:300]}
        # EXIT 0 IS NOT PROOF: measure the rebuilt file the same way.
        st.update(stage="checking the result", pct=82)
        # a shift the words found is judged by the words too - see
        # "A SHIFT FOUND BY THE WORDS" in subtiming_worker
        by_words = any((t.get("words") or {}).get("median") is not None for t in tracks)
        chk = _measure(tmp, ",".join(str(t["ord"]) for t in tracks), check_only=True, words_check=by_words)
        bad = [t for t in (chk.get("tracks") or []) if t.get("verdict") != "ok"]
        if not chk.get("ok") or bad or len(chk.get("tracks") or []) != len(tracks):
            fileops._quiet_remove(tmp)
            why = "; ".join(f"track {t['ord'] + 1}: {t.get('why', '')}" for t in bad) or chk.get("why") or "the check failed"
            return {"ok": False, "why": "the corrected file still is not in step - nothing was changed (" + why + ")"}
        st.update(stage="fixing \u00b7 putting it back", pct=90)
        from .jobs import outside_commit as _oc
        res = fileops.safe_replace(path, tmp, **_oc(path, "subtiming"))
        fileops._quiet_remove(tmp)
        if not getattr(res, "ok", False):
            return {"ok": False, "why": f"could not put the rebuilt file in place: {getattr(res, 'detail', '') or getattr(res, 'why', '')}"}
    # a different file now: re-probe, new size and mtime
    try:
        from . import jobs as _jobs
        _r = _plain([_jobs._ffprobe_exe(), "-v", "quiet", "-print_format", "json", "-show_streams",
                     "-show_format", path], 180)
        _d = json.loads(_r[1] or "{}")
        if _d.get("streams"):
            _jobs.cache_probe(int(file_id), _d)
    except Exception:                                            # noqa: BLE001
        pass
    mt = os.path.getmtime(path)
    with cursor() as cur:
        cur.execute("UPDATE files SET size=?, mtime=?, updated_at=? WHERE id=?",
                    (_size(path), mt, time.time(), int(file_id)))
    return {"ok": True, "mtime": mt, "after": chk.get("tracks")}


# ------------------------------------------------------- piecewise fix ----
def _mkv_tracks(path: str) -> list:
    """Every track in file order with mkvmerge's own id and the subtitle
    flags the rebuilt track has to carry."""
    from .subembed import _mkvmerge
    r = subprocess.run([_mkvmerge(), "-J", path], capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=180, creationflags=NO_WINDOW, startupinfo=hidden_si())
    d = json.loads(r.stdout or "{}")
    out, n = [], 0
    for t in d.get("tracks") or []:
        p = t.get("properties") or {}
        row = {"id": t.get("id"), "type": t.get("type"), "ord": None}
        if t.get("type") == "subtitles":
            row.update(ord=n, lang=p.get("language") or "und", name=p.get("track_name") or "",
                       default=bool(p.get("default_track")), forced=bool(p.get("forced_track")),
                       hi=bool(p.get("flag_hearing_impaired")), codec=str(p.get("codec_id") or ""))
            n += 1
        out.append(row)
    return out


def _pw_piece(t: float, pieces: list) -> dict:
    """The piece a cue belongs to - by its START; its end goes with it, or a
    line across a break would be stretched or folded."""
    return next((p for p in pieces if p["to"] is None or t < p["to"]), pieces[-1])


def _retime_text(txt: str, ass: bool, pieces: list, drops: list) -> tuple[str, int, int]:
    """The subtitle file with every cue moved by the piece its start falls
    in; cues in `drops` (by original start) left out. A cue that would start
    before the one ahead of it ends is held back to just after it - the same
    rule the worker proved the map with. Returns (text, moved, dropped)."""
    dset = {round(float(x), 3) for x in drops or []}
    moved = dropped = 0
    prev_end = [-1e9]

    def _map(a: float, b: float):
        p = _pw_piece(a, pieces)
        na, nb = a * p["k"] + p["d"], b * p["k"] + p["d"]
        if na < prev_end[0] + 0.001:
            na = prev_end[0] + 0.001
        nb = max(nb, na + 0.3)
        prev_end[0] = nb
        return max(0.0, na), max(0.0, nb)

    if ass:
        def _ts(s):
            h, m, rest = s.strip().split(":")
            return int(h) * 3600 + int(m) * 60 + float(rest)

        def _fmt(t):
            h, t = divmod(max(0.0, t), 3600)
            m, s = divmod(t, 60)
            return f"{int(h)}:{int(m):02d}:{s:05.2f}"
        out, fmt = [], None
        for line in txt.split("\n"):
            raw = line.rstrip("\r")
            if raw.startswith("Format:") and "Start" in raw and "End" in raw:
                fmt = [x.strip().lower() for x in raw[7:].split(",")]
            if fmt and (raw.startswith("Dialogue:") or raw.startswith("Comment:")):
                head, body = raw.split(":", 1)
                parts = body.split(",", len(fmt) - 1)
                if len(parts) == len(fmt):
                    si, ei = fmt.index("start"), fmt.index("end")
                    try:
                        a, b = _ts(parts[si]), _ts(parts[ei])
                    except ValueError:
                        out.append(line)
                        continue
                    if round(a, 3) in dset:
                        dropped += 1
                        continue
                    na, nb = _map(a, b)
                    parts[si], parts[ei] = _fmt(na), _fmt(nb)
                    moved += 1
                    out.append(head + ":" + ",".join(parts) + ("\r" if line.endswith("\r") else ""))
                    continue
            out.append(line)
        return "\n".join(out), moved, dropped
    # SRT
    import re as _re
    tre = _re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)(.*)$")

    def _fmt(t):
        ms = int(round(max(0.0, t) * 1000))
        h, ms = divmod(ms, 3600000)
        m, ms = divmod(ms, 60000)
        s, ms = divmod(ms, 1000)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"
    blocks, out = _re.split(r"(\r?\n\s*\r?\n)", txt), []
    for blk in blocks:
        lines = blk.split("\n")
        hit = next((i for i, l in enumerate(lines[:3]) if tre.match(l.strip())), None)
        if hit is None:
            out.append(blk)
            continue
        m = tre.match(lines[hit].strip())
        g = m.groups()
        a = int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3]) / (1000 if len(g[3]) == 3 else 100)
        b = int(g[4]) * 3600 + int(g[5]) * 60 + int(g[6]) + int(g[7]) / (1000 if len(g[7]) == 3 else 100)
        if round(a, 3) in dset:
            dropped += 1
            # the separator that followed this block goes too, or two stack up
            if out and _re.fullmatch(r"\r?\n\s*\r?\n", out[-1]):
                out.pop()
            continue
        na, nb = _map(a, b)
        lines[hit] = f"{_fmt(na)} --> {_fmt(nb)}{g[8]}" + ("\r" if lines[hit].endswith("\r") else "")
        moved += 1
        out.append("\n".join(lines))
    return "".join(out), moved, dropped


def _av_len(path: str) -> float:
    """Where the picture and the sound end - not the container's length, which
    a subtitle running past the end makes longer (Halo S01E06: 3 minutes)."""
    from .subembed import _plain
    from .jobs import _ffprobe_exe
    d = json.loads(_plain([_ffprobe_exe(), "-v", "quiet", "-print_format", "json", "-show_streams", "-show_format", path], 180)[1] or "{}")
    best = 0.0
    for s in d.get("streams") or []:
        if s.get("codec_type") not in ("video", "audio"):
            continue
        tg = next((v for k, v in (s.get("tags") or {}).items() if k.upper().startswith("DURATION")), "")
        try:
            h, m, x = tg.split(":")
            best = max(best, int(h) * 3600 + int(m) * 60 + float(x))
        except ValueError:
            best = max(best, float(s.get("duration") or 0))
    return best or float((d.get("format") or {}).get("duration") or 0)


def fix_piecewise(file_id: int, path: str, tracks: list) -> dict:
    """Rewrite each named track's cue times with its piecewise map (a plain
    offset/rate is a one-piece map), remux the file with the retimed tracks
    in their original places and flags, measure the result, and replace the
    original only when every one is now in step.
    tracks: [{"ord", "pieces": [{"to","k","d"}], "drops": [starts]}]"""
    from . import fileops
    from .subembed import _mkvmerge, have_mkvmerge, _run_reporting, _plain, _size
    from .jobs import _ffmpeg_exe
    if os.path.splitext(path)[1].lower() != ".mkv":
        return {"ok": False, "why": "not a Matroska file - mkvmerge cannot rewrite it in place"}
    if not have_mkvmerge():
        return {"ok": False, "why": "mkvmerge is not installed"}
    if fileops.is_locked(path):
        return {"ok": False, "why": "the file is in use"}
    live = _mkv_tracks(path)
    subs = {t["ord"]: t for t in live if t["type"] == "subtitles"}
    for t in tracks:
        if t["ord"] not in subs:
            return {"ok": False, "why": f"subtitle track {t['ord'] + 1} is not where it was measured"}
    ok_room, why_room = fileops.cache_room(_size(path))
    if not ok_room:
        return {"ok": False, "why": why_room}
    st, key = _st(), _key()
    from . import outside as _out
    tmp = fileops.cache_temp(".mkv", "subtiming")
    side: list = []
    try:
        with fileops.cache_reserve(_size(path)):
            # 1. each track out of the container as it is (codec copy keeps the
            #    ASS styles), retimed, written beside the temp file
            st.update(stage="fixing \u00b7 rewriting the cue times", pct=40)
            ff = _ffmpeg_exe()
            for i, t in enumerate(tracks):
                m = subs[t["ord"]]
                ass = "ASS" in m["codec"].upper() or "SSA" in m["codec"].upper()
                srt = "UTF8" in m["codec"].upper() or "SRT" in m["codec"].upper()
                ext = "ass" if ass else "srt"
                raw = tmp[:-4] + f".t{i}.{ext}"
                side.append(raw)
                r = _plain([ff, "-v", "error", "-nostdin", "-y", "-i", path, "-map", f"0:s:{t['ord']}",
                            "-c:s", "copy" if (ass or srt) else "srt", "-f", ext, raw], 900)
                if r[0] != 0 or not os.path.exists(raw):
                    return {"ok": False, "why": f"could not read track {t['ord'] + 1} out: {(r[2] or '').strip()[:200]}"}
                txt = io.open(raw, encoding="utf-8", errors="replace").read()
                if t.get("was_key") and cue_key(txt) != t["was_key"]:
                    return {"ok": False, "why": f"track {t['ord'] + 1} no longer holds the same lines"}
                pieces = t.get("pieces") or [{"to": None, "k": float(t.get("rate", 1.0)), "d": float(t.get("offset", 0.0))}]
                if t.get("text") is not None:
                    # rewritten line by line onto its words already - see _retime
                    new, moved, dropped = t["text"], int(t.get("moved_n") or 0) + int(t.get("longer_n") or 0), 0
                else:
                    new, moved, dropped = _retime_text(txt, ass, pieces, t.get("drops") or [])
                if moved < 10:
                    return {"ok": False, "why": f"track {t['ord'] + 1}: only {moved} cues could be retimed - not touched"}
                io.open(raw, "w", encoding="utf-8", newline="").write(new)
                t["moved"], t["dropped"] = moved, dropped
            # 2. the container again: everything as it was, less those tracks,
            #    plus the retimed files - put back in the same order with the
            #    same language, name and flags, so nothing else moves
            drop_ids = [str(subs[t["ord"]]["id"]) for t in tracks]
            cmd = [_mkvmerge(), "-o", tmp, "--subtitle-tracks", "!" + ",".join(drop_ids), path]
            order = []
            for row in live:
                hit = next((i for i, t in enumerate(tracks) if row["type"] == "subtitles" and t["ord"] == row["ord"]), None)
                if hit is None:
                    order.append(f"0:{row['id']}")
                else:
                    order.append(f"{hit + 1}:0")
            for i, t in enumerate(tracks):
                m = subs[t["ord"]]
                cmd += ["--language", f"0:{m['lang']}", "--track-name", f"0:{m['name']}",
                        "--default-track-flag", f"0:{'yes' if m['default'] else 'no'}",
                        "--forced-display-flag", f"0:{'yes' if m['forced'] else 'no'}",
                        "--hearing-impaired-flag", f"0:{'yes' if m['hi'] else 'no'}", side[i]]
            cmd += ["--track-order", ",".join(order)]

            def _rep(p):
                st["pct"] = 45 + 0.35 * float(p or 0)
            st["stage"] = "fixing \u00b7 rebuilding the file"
            r = _run_reporting(cmd, _rep, on_pid=lambda pid: _out.set_pid(key, pid))
            if r.returncode >= 2 or not os.path.exists(tmp):
                return {"ok": False, "why": (r.stderr or r.stdout or "mkvmerge failed").strip()[:300]}
            # 3. EXIT 0 IS NOT PROOF: measure the rebuilt file the same way
            st.update(stage="checking the result", pct=82)
            by_words = any(t.get("text") is not None for t in tracks)
            if all(t.get("judged") for t in tracks):
                # A second speech model has judged the times already; what is
                # left to prove is the container: same tracks, same length.
                now_ = _mkv_tracks(tmp)
                same = [(a["type"], a.get("lang"), a.get("name"), a.get("codec")) for a in now_] == \
                       [(a["type"], a.get("lang"), a.get("name"), a.get("codec")) for a in live]
                was_s, now_s = _av_len(path), _av_len(tmp)
                chk = {"ok": same and was_s > 0 and abs(was_s - now_s) < 1.0, "tracks": [{"ord": t["ord"], "verdict": "ok"} for t in tracks],
                       "why": f"the rebuilt file is not the same (tracks {'match' if same else 'differ'}, {was_s:.1f} s -> {now_s:.1f} s)"}
            elif by_words:
                # A LINE-BY-LINE REWRITE IS JUDGED BY THE WORDS. The pattern
                # match is what could not read this track in the first place.
                chk = _measure(tmp, ",".join(str(t["ord"]) for t in tracks), words_always=True)
                for t in (chk.get("tracks") or []):
                    wd = t.get("words") or {}
                    if wd.get("n", 0) >= 15 and (wd.get("near") or 0) >= 0.85 and -0.6 <= (wd.get("median") or 9) <= 0.3:
                        t["verdict"] = "ok"
                    elif t.get("verdict") == "ok" and "median" not in wd:
                        pass                    # the pattern match alone calls it in step
                    else:
                        t["verdict"] = t.get("verdict") if t.get("verdict") != "ok" else "uneven"
                        t["why"] = (f"by the words {int(round((wd.get('near') or 0) * 100))}% of lines are within 0.8s "
                                    f"(median {wd.get('median')}s)") if "median" in wd else (t.get("why") or "")
            else:
                chk = _measure(tmp, ",".join(str(t["ord"]) for t in tracks), check_only=True)
            bad = [t for t in (chk.get("tracks") or []) if t.get("verdict") != "ok"]
            if not chk.get("ok") or bad or len(chk.get("tracks") or []) != len(tracks):
                why = "; ".join(f"track {t['ord'] + 1}: {t.get('why', '')}" for t in bad) or chk.get("why") or "the check failed"
                return {"ok": False, "why": "the corrected file still is not in step - nothing was changed (" + why + ")"}
            st.update(stage="fixing \u00b7 putting it back", pct=90)
            from .jobs import outside_commit as _oc
            res = fileops.safe_replace(path, tmp, **_oc(path, "subtiming"))
            if not getattr(res, "ok", False):
                return {"ok": False, "why": f"could not put the rebuilt file in place: {getattr(res, 'detail', '') or getattr(res, 'why', '')}"}
    finally:
        fileops._quiet_remove(tmp)
        for s in side:
            fileops._quiet_remove(s)
    try:
        from . import jobs as _jobs
        _r = _plain([_jobs._ffprobe_exe(), "-v", "quiet", "-print_format", "json", "-show_streams",
                     "-show_format", path], 180)
        _d = json.loads(_r[1] or "{}")
        if _d.get("streams"):
            _jobs.cache_probe(int(file_id), _d)
    except Exception:                                            # noqa: BLE001
        pass
    mt = os.path.getmtime(path)
    with cursor() as cur:
        cur.execute("UPDATE files SET size=?, mtime=?, updated_at=? WHERE id=?",
                    (_size(path), mt, time.time(), int(file_id)))
    return {"ok": True, "mtime": mt, "after": chk.get("tracks"),
            "moved": {t["ord"]: (t.get("moved", 0), t.get("dropped", 0)) for t in tracks}}


# ----------------------------------------------------------------- one file --
# ------------------------------------------------ times worked out elsewhere --
# A LIBRARY PASS HEARS THE WHOLE FILE (2026-12-17). The files this system left
# alone were gone over by a script that writes down everything said, finds each
# line by its words anywhere in the file, and scores the result with a SECOND
# speech model. What that model called clearly better waits here as
# <file id>.json: {"duration", "note", "tracks": [{"ord","text","was","moved"}]}.
# The words are the track's own; only the times differ.
READY_DIR = os.path.join(str(DATA_DIR), "subtiming-ready")


def cue_key(txt: str) -> str:
    """What a subtitle file says, without when: to know it is still the same one."""
    import hashlib
    import re
    body = re.sub(r"(?m)^((?:Dialogue|Comment):[^,]*),[^,]*,[^,]*,", r"\1,", txt.replace("\r", ""))
    body = re.sub(r"(?m)^\d+:\d+:\d+[,.]\d+\s*-->.*$", "-->", body)
    return hashlib.sha1("\n".join(x.strip() for x in body.split("\n") if x.strip()).encode("utf-8")).hexdigest()


def _ready(fid: int) -> str:
    f = os.path.join(READY_DIR, f"{int(fid)}.json")
    return f if os.path.exists(f) else ""


def _fix_ready(fid: int, path: str, f: str) -> tuple:
    """Put the waiting times into the file. -> (verdict, action, note, mtime)"""
    d = json.loads(io.open(f, encoding="utf-8").read())
    got = fix_piecewise(fid, path, [{"ord": int(t["ord"]), "text": t["text"], "was_key": cue_key(t["was"]),
                                     "moved_n": int(t.get("moved") or 0), "judged": True} for t in d["tracks"]])
    to = os.path.join(READY_DIR, "done" if got.get("ok") else "refused")
    os.makedirs(to, exist_ok=True)
    os.replace(f, os.path.join(to, os.path.basename(f)))      # the old times stay in it ("was")
    if not got.get("ok"):
        joblog.log(f"subtitle timing: {_label(path)} - prepared times not used: {got.get('why')}", "warn")
        return "messy", "fix failed", got.get("why") or "", 0.0
    joblog.log(f"subtitle timing: fixed {len(d['tracks'])} track(s) in {_label(path)} - {d.get('note')}", "ok")
    try:
        from . import plexqueue
        plexqueue.enqueue(int(fid), path, why=plexqueue.SUBS_REPLACED)
    except Exception:                                            # noqa: BLE001
        pass
    return "piecewise", f"fixed {len(d['tracks'])} track(s)", d.get("note") or "", float(got["mtime"])


def feed_ready() -> int:
    """Queue the files whose new times are waiting."""
    from . import jobs as _jobs
    if not os.path.isdir(READY_DIR) or mode() != "auto" or paused():
        return 0
    ids = [int(x[:-5]) for x in os.listdir(READY_DIR) if x.endswith(".json") and x[:-5].isdigit()][:40]
    rows = []
    with cursor() as cur:
        for i in ids:
            r = cur.execute("SELECT id, path FROM files WHERE id=? AND state NOT IN ('deleted','duplicate')", (i,)).fetchone()
            if r:
                rows.append({"file_id": i, "path": r["path"],
                             "plan_json": json.dumps({"act": True, "summary": "new subtitle times, worked out line by line"})})
    return int(_jobs.enqueue_many(rows, "subtiming", priority=40, source="subtiming").get("made") or 0) if rows else 0


def check_one(row: dict, act: bool | None = None, w=None) -> dict:
    """Measure one file, fix what can be fixed (auto), record it.
    w: the queue Worker whose card follows; without one the check takes a
    slot of its own (the hand-run path)."""
    init()
    fid, path = int(row["id"]), row["path"]
    act = (mode() == "auto") if act is None else act
    t0 = time.time()
    from . import outside as _out
    fields = {"file_id": fid, "label": _label(path), "stage": "method 1 · pattern check - listening for speech", "pct": 2.0, "started": t0}
    slot = None
    if w is not None:
        st = _WorkerState(w, **fields)
        key = f"subtiming:j{fid}"
    else:
        st = fields
        with _SLOT_LOCK:
            slot = next(i for i in range(64) if i not in SLOTS)
            SLOTS[slot] = st
            _mirror()
        key = "subtiming" if slot == 0 else f"subtiming:{slot}"
    _T.st, _T.key = st, key
    _out.start(key, fid)
    try:
        if not os.path.exists(path):
            # RENAMED SINCE THE BATCH WAS PICKED - an encode committing, the
            # Subtitle maker embedding. Ask by id; the files row follows renames.
            with cursor() as cur:
                r = cur.execute("SELECT path, mtime FROM files WHERE id=? AND state NOT IN ('deleted','duplicate')",
                                (fid,)).fetchone()
            if r and r["path"] != path and os.path.exists(r["path"]):
                path = r["path"]
                row["mtime"] = r["mtime"]
                st["label"] = _label(path)
        if not os.path.exists(path):
            # NOT RECORDED: a "failed" row with the file's mtime would never be
            # offered again, and eleven of the first twelve such files were
            # back under a new name within the hour. The scan marks a file that
            # is really gone as deleted, and candidates() leaves those out.
            joblog.log(f"subtitle timing: {_label(path)} - not on disk, left for the next scan", "info")
            STATE.update(last_run=time.time(), last_result=f"{_label(path)}: not on disk - left for the next scan")
            return {"file_id": fid, "verdict": "skipped", "action": "not on disk", "note": "", "secs": 0}
        ready = _ready(fid) if act else ""
        res = {"ok": True} if ready else _measure(path)
        tracks = res.get("tracks") or []
        verdict, action, note = "", "", ""
        if ready:
            verdict, action, note, _m = _fix_ready(fid, path, ready)
            row["mtime"] = _m or row.get("mtime")
        elif not res.get("ok"):
            verdict, action, note = "failed", "not measured", res.get("why") or ""
        else:
            kinds = [t.get("verdict") for t in tracks]
            fixable = [t for t in tracks if t.get("verdict") in ("offset", "drift", "piecewise")]
            # LINE BY LINE, WHERE NOTHING ELSE FITS (2026-11-20, Erik: "the goal
            # is to fix as many files as possible"). A track still uneven or
            # messy that the worker says can be read against its words is
            # rewritten one line at a time; fix_piecewise then keeps it only if
            # the rebuilt track is in step by those words.
            wordy = [t for t in tracks if t.get("retime_ok")] if act else []
            if wordy:
                st.update(stage="method 3 · line-by-line retime - hearing every line", pct=36)
                got = _retime(path, [t["ord"] for t in wordy])
                for t in wordy:
                    g = got.get(int(t["ord"]))
                    if not g or not g.get("text"):
                        continue
                    spoken = max(1, int(g.get("spoken") or 0))
                    t["retime"] = {k_: g.get(k_) for k_ in ("cues", "found", "moved", "rode", "longer", "spoken",
                                                            "device", "median_move", "was_off")}
                    if (g.get("found") or 0) < 0.5 * spoken or (int(g.get("moved") or 0) + int(g.get("longer") or 0)) < 10:
                        continue               # too little of it could be found in the speech
                    t.update(text=g["text"], moved_n=g.get("moved"), longer_n=g.get("longer"), was=t["verdict"],
                             verdict="piecewise",
                             why=(f"timed line by line onto the spoken words: {g.get('moved')} of {g.get('cues')} lines "
                                  f"moved, {g.get('longer')} given long enough to read"))
                    fixable.append(t)
                kinds = [t.get("verdict") for t in tracks]
            verdict = ("piecewise" if "piecewise" in kinds else "drift" if "drift" in kinds
                       else "offset" if "offset" in kinds else "messy" if "messy" in kinds
                       else "uneven" if "uneven" in kinds
                       else "ok" if "ok" in kinds else "unsure" if "unsure" in kinds else "skipped")
            if fixable and act:
                # ONE REMUX. A piecewise track needs its cue times rewritten;
                # when there is one, every fixable track goes that way (an
                # offset or a rate is a one-piece map). Otherwise mkvmerge's
                # --sync does the whole job without touching the text.
                if any(t.get("pieces") or t.get("text") is not None for t in fixable):
                    f = fix_piecewise(fid, path, [{"ord": t["ord"], "pieces": t.get("pieces"), "drops": t.get("drops"),
                                                   "offset": float(t.get("offset") or 0.0),
                                                   "rate": float(t.get("rate") or 1.0), "text": t.get("text"),
                                                   "moved_n": t.get("moved_n"), "longer_n": t.get("longer_n")}
                                                  for t in fixable])
                else:
                    # words kept: fix() judges a word-found shift by the words
                    f = fix(fid, path, [{"ord": t["ord"], "offset": float(t["offset"]), "rate": float(t["rate"]),
                                         "words": t.get("words")}
                                        for t in fixable])
                if f.get("ok"):
                    action = f"fixed {len(fixable)} track(s)"
                    row["mtime"] = f["mtime"]
                    after = {t["ord"]: t for t in (f.get("after") or [])}
                    for t in fixable:
                        t["fixed"] = True
                        t["check"] = (after.get(t["ord"]) or {}).get("before") or []
                        if t["ord"] in (f.get("moved") or {}):
                            t["moved"], t["dropped"] = f["moved"][t["ord"]]
                    joblog.log(f"subtitle timing: fixed {len(fixable)} track(s) in {_label(path)} - "
                               + "; ".join(f"track {t['ord'] + 1} {t['why']}" for t in fixable), "ok")
                else:
                    action, note = "fix failed", f.get("why") or ""
                    for t in fixable:          # a rewrite that was not kept goes back to what it was
                        if t.get("was"):
                            t["verdict"] = t.pop("was")
                    joblog.log(f"subtitle timing: {_label(path)} - could not fix: {note}", "warn")
            elif fixable:
                action = "found - waiting for you (advise mode)"
            elif verdict == "uneven":
                action = "left alone - lines mistimed one by one"
            elif verdict == "messy":
                action = "left alone"
                joblog.log(f"subtitle timing: {_label(path)} is out of step in a way one correction cannot fix", "warn")
            else:
                action = "nothing to do"
        for t in tracks:
            t.pop("text", None)
        mt = float(row.get("mtime") or (os.path.getmtime(path) if os.path.exists(path) else 0))
        secs = round(time.time() - t0, 1)
        with cursor() as cur:
            cur.execute("INSERT OR REPLACE INTO subtiming(file_id, at, mtime, path, label, verdict, action, note, tracks, secs) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (fid, time.time(), mt, path, _label(path), verdict, action, note, json.dumps(tracks), secs))
        STATE.update(last_run=time.time(), last_result=f"{_label(path)}: {verdict} - {action}")
        return {"file_id": fid, "verdict": verdict, "action": action, "note": note, "secs": secs}
    finally:
        if slot is not None:
            with _SLOT_LOCK:
                SLOTS.pop(slot, None)
                _mirror()
        _T.st = _T.key = None
        _out.stop(key)


def check_job(w, file_id: int, act: bool | None = None) -> dict:
    """One file inside a queue job - the Worker's card follows the check."""
    with cursor() as cur:
        r = cur.execute("SELECT id, path, mtime, pool_disk FROM files WHERE id=?", (int(file_id),)).fetchone()
    if not r:
        return {"file_id": int(file_id), "verdict": "skipped", "action": "not in the library", "note": "", "secs": 0}
    return check_one(dict(r), act, w)


def _spread(rows: list) -> list:
    """Round-robin by disk, so a batch reads many spindles, not one."""
    by: dict = {}
    for r in rows:
        by.setdefault(r.get("pool_disk") or "", []).append(r)
    order: list = []
    while any(by.values()):
        for k in list(by):
            if by[k]:
                order.append(by[k].pop(0))
    return order


def in_queue() -> int:
    try:
        with cursor() as cur:
            return int(cur.execute("SELECT COUNT(*) n FROM jobs WHERE kind='subtiming' "
                                   "AND state IN ('queued','pending','running')").fetchone()["n"])
    except Exception:                                            # noqa: BLE001
        return 0


def feed(n: int | None = None, manual: bool = False) -> dict:
    """Top the queue up with the next files to check. The hourly budget
    paces the feeder; how many run at once is the pool's knob on the
    Concurrency page. A tick's worth waits in the queue, no more, so a
    fresh import is not behind a long line."""
    from . import jobs as _jobs
    if mode() == "off":
        return {"queued": 0, "why": "switched off"}
    if paused():
        return {"queued": 0, "why": "paused"}
    now = time.time()
    if now - STATE["hour_start"] > 3600:
        STATE.update(hour_start=now, hour_count=0)
    if n is None:
        room = per_hour() - STATE["hour_count"]
        if room <= 0:
            return {"queued": 0, "why": "this hour's budget is spent"}
        n = max(1, min(room, int(per_hour() * TICK_S / 3600 + 0.999)))
    inq = in_queue()
    want = n if manual else n - inq
    if want <= 0:
        return {"queued": 0, "why": f"{inq} already waiting"}
    busy = busy_disks()
    if manual:
        rows, back = _spread(candidates(max(want * 10, 150), busy))[:want], []
    else:
        rows = _spread(candidates(max(want * 10, 150), busy, fresh=True))[:want]
        # the backlog only fills what new files left, at its own hourly budget
        if now - STATE.get("bl_start", 0) > 3600:
            STATE.update(bl_start=now, bl_count=0)
        bl_room = min(want - len(rows), backlog_per_hour() - STATE.get("bl_count", 0))
        back = _spread(candidates(max(bl_room * 10, 50), busy, fresh=False))[:bl_room] if bl_room > 0 else []
    if not rows and not back:
        return {"queued": 0, "why": "nothing new to check" if not manual else "nothing left to check"}
    mk = lambda rs: [{"file_id": r["id"], "path": r["path"],
                      "plan_json": json.dumps({"act": mode() == "auto", "summary": "subtitle timing against the speech"})}
                     for r in rs]
    made = 0
    g = {}
    if rows:
        g = _jobs.enqueue_many(mk(rows), "subtiming", priority=40 if manual else PRIO_FRESH,
                               source="ui" if manual else "subtiming")
        made += int(g.get("made") or 0)
    if back:
        gb = _jobs.enqueue_many(mk(back), "subtiming", priority=PRIO_BACKLOG, source="subtiming backlog")
        nb = int(gb.get("made") or 0)
        STATE["bl_count"] = STATE.get("bl_count", 0) + nb
        made += nb
    STATE["hour_count"] += made
    if made and _WAIT["n"] > 0:
        _WAIT["n"] = max(0, _WAIT["n"] - made)
    return {"queued": made, "held": g.get("held") or {}, "skipped": int(g.get("skipped") or 0)}


def busy_disks() -> set:
    try:
        from . import gate
        return set(gate.plex_disks()) | set(gate.busy_disks())
    except Exception:                                            # noqa: BLE001
        return set()


def run_batch(n: int, file_id: int = 0) -> dict:
    if not _LOCK.acquire(blocking=False):
        return {"busy": True}
    try:
        if file_id:
            with cursor() as cur:
                r = cur.execute("SELECT id, path, mtime, pool_disk FROM files WHERE id=?", (int(file_id),)).fetchone()
            rows = [dict(r)] if r else []
        else:
            # A WIDE POOL, THEN SPREAD: the newest n were one season on one
            # disk (Cold Case S03, three workers on one spindle). Ten times n
            # costs the same query time and reaches most disks.
            rows = candidates(max(n * 10, 150), busy_disks())
        order = _spread(rows)
        if not file_id:
            order = order[:n]
        done = []
        n_w = 1 if file_id else min(workers(), max(1, len(order)))
        if n_w == 1:
            for r in order:
                if _STOP["flag"]:
                    break
                done.append(check_one(r))
        else:
            from concurrent.futures import ThreadPoolExecutor
            left = list(order)
            it_lock = threading.Lock()
            reading: dict = {}               # disk -> workers on it

            def _worker():
                out = []
                while not _STOP["flag"]:
                    # A DISK NOBODY ELSE IS READING, if the batch still has one
                    with it_lock:
                        if not left:
                            break
                        r = next((x for x in left if not reading.get(x.get("pool_disk") or "")), left[0])
                        left.remove(r)
                        d = r.get("pool_disk") or ""
                        reading[d] = reading.get(d, 0) + 1
                    try:
                        out.append(check_one(r))
                    finally:
                        with it_lock:
                            reading[d] -= 1
                return out
            with ThreadPoolExecutor(n_w, thread_name_prefix="subtiming") as ex:
                for f in [ex.submit(_worker) for _ in range(n_w)]:
                    done += f.result()
        if done:
            _WAIT["n"] = max(0, _WAIT["n"] - len(done)) if _WAIT["n"] > 0 else _WAIT["n"]
        return {"done": len(done), "fixed": sum(1 for d in done if d["action"].startswith("fixed")), "results": done}
    finally:
        _STOP["flag"] = False
        _LOCK.release()


def stop() -> bool:
    _STOP["flag"] = True
    return True


def file_by_path(path: str) -> int:
    with cursor() as cur:
        r = cur.execute("SELECT id FROM files WHERE path=?", (path,)).fetchone()
    return int(r["id"]) if r else 0


async def watch() -> None:
    await asyncio.sleep(90)
    try:
        await asyncio.to_thread(waiting)
    except Exception:                                            # noqa: BLE001
        pass
    await asyncio.sleep(330)
    while True:
        t_tick = time.time()
        STATE["next_run"] = t_tick + TICK_S
        try:
            await asyncio.to_thread(waiting)
        except Exception:                                        # noqa: BLE001
            pass
        try:
            # THE QUEUE DOES THE WORK NOW: this tick only tops it up at the
            # hourly pace; the pool's knob says how many run side by side.
            await asyncio.to_thread(feed_ready)
            await asyncio.to_thread(feed)
        except Exception as e:                                   # noqa: BLE001
            joblog.log(f"subtitle timing: {type(e).__name__}: {e}", "error")
        # THE TICK IS START TO START. Sleeping a full TICK_S after the batch
        # added the batch's own time to every cycle: at 200/hour, 7 files
        # (~80 s) + 120 s = 200 s a cycle, which is 126 an hour, not 200.
        await asyncio.sleep(max(10.0, TICK_S - (time.time() - t_tick)))


def as_running() -> list:
    from . import outside as _out
    out = []
    for s in slots():
        el = time.time() - float(s.get("started") or time.time())
        pct = max(0.0, min(1.0, float(s["pct"] or 0) / 100.0))
        key = "subtiming" if s["slot"] == 0 else f"subtiming:{s['slot']}"
        out.append({"job_id": f"subtiming-{s['file_id']}", "pool": "subtiming", "kind": "subtiming",
                    "title": s["label"], "file": s["label"], "stage": s["stage"], "progress": pct,
                    "elapsed_s": round(el), "eta_s": None, "eta_est": True,
                    "plan": "subtitle timing: the speech in the audio against each text track's lines",
                    "why_pool": "CPU - the voice detector, then mkvmerge if a track needs moving",
                    "doing": {"tool": "Silero VAD + ffmpeg" if pct < 0.4 else "mkvmerge --sync", "hw": "CPU",
                              "why": s["stage"]},
                    "disk": _out.disk_of(s["file_id"]), "dest_disk": "", "fps": 0.0, "speed": 0.0,
                    "paused_for_viewer": False, "paused_for_load": False, "cancelled": False, "by_bytes": False,
                    **_out.fields(key, pct)})
    return out


def snapshot() -> dict:
    init()
    with cursor() as cur:
        # THE LIVE PATH: the files row follows renames; the logged path stays
        # only when the file is gone (same as the second opinion's rows).
        rows = [dict(r) for r in cur.execute(
            "SELECT s.*, f.path live_path FROM subtiming s "
            "LEFT JOIN files f ON f.id=s.file_id AND f.state NOT IN ('deleted','duplicate') "
            "WHERE s.verdict NOT IN ('ok','skipped','unsure') OR s.action LIKE 'fixed%' "
            "ORDER BY s.at DESC LIMIT 60")]
        recent = [dict(r) for r in cur.execute("SELECT file_id, at, label, verdict, action, secs FROM subtiming "
                                                "ORDER BY at DESC LIMIT 15")]
        tot = {r["verdict"]: r["n"] for r in cur.execute("SELECT verdict, COUNT(*) n FROM subtiming GROUP BY verdict")}
        fixed = cur.execute("SELECT COUNT(*) n FROM subtiming WHERE action LIKE 'fixed%'").fetchone()["n"]
        last = [float(r["secs"] or 0) for r in cur.execute("SELECT secs FROM subtiming WHERE secs>0 ORDER BY at DESC LIMIT 20")]
        hour_n = cur.execute("SELECT COUNT(*) n FROM subtiming WHERE at > ?", (time.time() - 3600,)).fetchone()["n"]
    for r in rows:
        live = r.pop("live_path", None)
        if live and live != r["path"]:
            r["path"] = live
            r["label"] = _label(live)
        try:
            r["tracks"] = json.loads(r["tracks"] or "[]")
        except Exception:                                        # noqa: BLE001
            r["tracks"] = []
        # THE PAGE DRAWS THE SLICES, NOT THE SEARCH. The sums, every slice's
        # match figures and the search's bookkeeping made 60 rows 232 KB on
        # a poll every 30 s; what is drawn is the lag per slice and the words.
        for t in r["tracks"]:
            for k in ("before_sum", "after_sum", "r_before", "r_after", "cues_extra"):
                t.pop(k, None)
            for key in ("before", "after", "check"):
                if isinstance(t.get(key), list):
                    t[key] = [{"t": s.get("t"), "late": s.get("late"), "r": s.get("r")} for s in t[key]]
    wait = _WAIT["n"]          # counted by watch(), never on the page's request
    avg = sum(last) / len(last) if last else 0.0
    eta = 0.0
    if wait > 0 and mode() != "off":
        # THE SLOWER OF TWO LIMITS: the hourly budget, or what the pool can
        # actually get through with its lanes running side by side. The old
        # form multiplied the queue by the per-file time as if files ran one
        # after another, and said 38.8 h for a queue the 400/h cap drains in
        # 22.8 (Erik, 2026-11-01: "should calculate for 400").
        lanes = max(1, int(_pool_width() or 1))
        can = min(float(per_hour()), lanes * 3600.0 / (avg or 15.0))
        eta = wait / max(1.0, can) * 3600
    el = (time.time() - float(STATE["started"] or time.time())) if STATE.get("running") else 0.0
    now = time.time()
    return {"mode": mode(), "per_hour": per_hour(), "paused": paused(), "rows": rows, "recent": recent,
            "workers": _pool_width(), "in_queue": in_queue(),
            "slots": [{"label": s["label"], "stage": s["stage"], "pct": round(float(s["pct"] or 0), 1),
                       "elapsed_s": round(now - float(s["started"] or now))} for s in slots()],
            "total": sum(tot.values()), "by": tot, "fixed": int(fixed), "waiting": wait,
            "avg_secs": round(avg, 1), "hour_n": int(hour_n), "eta_s": round(eta), "elapsed_s": round(el),
            **{k: STATE[k] for k in ("running", "label", "stage", "pct", "last_run", "last_result", "next_run")}}
