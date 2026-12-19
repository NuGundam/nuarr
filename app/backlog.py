r"""nuarr - how much each system still has to do, in one list.

Erik (2026-11-30): "show how many files left to be processed across all
systems" - for the library popover. Every system already keeps its own count
of what is left, most of them cached for their own panels; this only gathers
them. Nothing here scans the library itself: a count a system does not keep
is left out rather than computed on the page's request.

Each row: key, name, n, unit, goto. `n` is None when the system is paused or
its count is not known yet - shown as such, never as 0.
"""
from __future__ import annotations

import threading
import time

from .db import cursor

TTL_S = 60.0
_CACHE: dict = {"at": 0.0, "rows": [], "secs": 0.0}
_LOCK = threading.Lock()
DUB_TTL_S = 900.0
_DUB: dict = {"at": 0.0, "n": None}


def _jobs() -> dict:
    with cursor() as cur:
        rows = cur.execute(
            "SELECT kind, COUNT(*) n FROM jobs WHERE state IN ('queued','running') "
            "GROUP BY kind").fetchall()
    return {r["kind"]: int(r["n"]) for r in rows}


def _gather() -> list[dict]:
    rows: list[dict] = []

    def add(key, name, fn, unit="files", goto=""):
        try:
            n = fn()
            n = None if n is None else int(n)
        except Exception:                                        # noqa: BLE001
            return
        rows.append({"key": key, "name": name, "n": n, "unit": unit, "goto": goto})

    jobs = {}
    try:
        jobs = _jobs()
    except Exception:                                            # noqa: BLE001
        pass
    with cursor() as cur:
        eligible = int(cur.execute(
            "SELECT COUNT(*) n FROM files WHERE state='eligible'").fetchone()["n"])
    add("look", "First look (decode, listen, plan)", lambda: eligible)
    add("encode", "Encode / remux queue", lambda: jobs.get("transcode", 0))

    # THE CHECKER'S OWN COUNT, not the progress ledger: the ledger called
    # 2,825 files owed a decode that the checker does not consider owed.
    def _dec():
        from . import integrity
        return int(integrity.untested() or 0) + jobs.get("decode", 0)
    add("decode", "Decode check", _dec, goto="/settings#integrity")

    def _al():
        from . import audiolang
        return audiolang.pending_count()
    add("audiolang", "Audio listen (language)", _al, "tracks", "/settings#audiolang")

    def _subfacts():
        from . import subscan
        return (subscan.counts() or {}).get("left")
    add("subfacts", "Subtitle facts", _subfacts, goto="/settings#lang")

    def _hs():
        from . import hardsub
        return hardsub.untested()
    add("picture", "Burned-in picture reader", _hs, goto="/settings#hardsub")

    def _qj():
        from . import qwenjudge
        return qwenjudge.waiting()
    add("qwen", "Qwen judge", _qj, "pictures", "/settings#qwen")

    # THE WHOLE LIBRARY, NOT THE QUEUE (Erik, 2026-12-06: "overall, which I
    # would prefer"). The maker's queue is topped up six at a time, so the
    # queue count said 16 while 1,835 files still wanted English subtitles
    # made and ~13,400 wanted a dub track. Same selection the two library
    # switches feed from (subneed.make_missing / dub_count), counted whole.
    qn = jobs.get("submake", 0)

    def _sm():
        from . import subneed, submake
        libs = subneed.makers()
        if not libs:
            return 0
        qs = ",".join("?" * len(libs))
        with cursor() as cur:
            ids = [int(r["file_id"]) for r in cur.execute(
                "SELECT n.file_id FROM sub_need n JOIN files f ON f.id=n.file_id "
                f" WHERE n.library IN ({qs}) AND n.lang='eng' AND n.state IN (?, ?) "
                "   AND f.state NOT IN ('deleted','duplicate')",
                (*libs, subneed.MISSING, subneed.WANT))]
        g = submake.gate_many(ids)
        return sum(1 for v in g.values() if v in ("none", "pending"))
    add("submake", "Subtitle maker (missing English)", _sm,
        f"files · {qn} in its queue" if qn else "files", "/settings#subai")

    def _dub():
        # 10 s of probe reading - kept 15 minutes, apart from the minute cache
        now = time.time()
        if now - _DUB["at"] > DUB_TTL_S:
            from . import subneed
            if not subneed.dubbers():
                return 0
            _DUB.update(n=sum(subneed.dub_count().values()), at=now)
        return _DUB["n"]
    add("dub", "Subtitle maker (dub / CC)", _dub, goto="/settings#subai")

    sq = jobs.get("subtiming", 0)

    def _st():
        from . import subtiming
        n = subtiming._WAIT["n"]
        # ITS OWN JOBS COUNT TOO (Erik, 2026-12-18: "I see sub timing going
        # but the drop down say done"). _WAIT is only the files never checked;
        # a re-check queued after a track was made again is work left as well,
        # and it sat on a separate "subtiming jobs" line under a "done" row.
        # max, not the sum: a fresh count of _WAIT includes the files whose
        # check is already queued, and queueing takes them off it again.
        return (sq or None) if n < 0 else max(n, sq)
    add("subtiming", "Subtitle timing", _st,
        f"files \u00b7 {sq} in its queue" if sq else "files", "/settings#subai")

    # THE RETIME LIST (submake_redo): tracks nuarr made that are owed new
    # times. Its files go through the maker's queue a few at a time, so the
    # list itself was counted nowhere.
    def _redo():
        from . import submake_redo
        d = submake_redo.status()
        return int(d.get("waiting") or 0) + len(d.get("queued") or [])
    add("retime", "Subtitle retiming (made tracks)", _redo, goto="/settings#subai")

    def _same():
        from . import samecheck
        return samecheck._LEFT["n"] if samecheck._LEFT["at"] else None
    add("samecheck", "Same-episode check", _same)

    def _fb():
        from . import foreignburn
        return foreignburn._LEFT["n"] if foreignburn._LEFT["at"] else None
    add("foreignburn", "Foreign burn-in check", _fb)

    def _gs():
        from . import groupscore
        return groupscore.STATE.get("left")
    add("groupscore", "Release-group scorecard", _gs)

    def _hevc():
        from . import hevcconvert
        return len(hevcconvert.STATE.get("cands") or []) if hevcconvert.STATE.get("cand_at") else None
    add("hevc", "HEVC conversion", _hevc)

    for k, v in sorted(jobs.items()):
        if k not in ("transcode", "submake", "decode", "subtiming") and v:
            rows.append({"key": "job:" + k, "name": f"{k} jobs", "n": v, "unit": "jobs", "goto": ""})
    return rows


def get() -> dict:
    """The list, at most a minute old. The first caller pays for it."""
    now = time.time()
    if now - _CACHE["at"] < TTL_S and _CACHE["rows"]:
        return dict(_CACHE)
    with _LOCK:
        if time.time() - _CACHE["at"] < TTL_S and _CACHE["rows"]:
            return dict(_CACHE)
        t0 = time.time()
        rows = _gather()
        _CACHE.update(at=time.time(), rows=rows, secs=round(time.time() - t0, 2))
    return dict(_CACHE)
