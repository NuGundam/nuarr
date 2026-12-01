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
    add("subfacts", "Subtitle facts", _subfacts, goto="/settings#subtitles")

    def _hs():
        from . import hardsub
        return hardsub.untested()
    add("picture", "Burned-in picture reader", _hs, goto="/settings#hardsub")

    def _qj():
        from . import qwenjudge
        return qwenjudge.waiting()
    add("qwen", "Qwen judge", _qj, "pictures", "/settings#qwen")

    add("submake", "Subtitle maker queue", lambda: jobs.get("submake", 0))

    def _st():
        from . import subtiming
        n = subtiming._WAIT["n"]
        return None if n < 0 else n
    add("subtiming", "Subtitle timing", _st, goto="/settings#subtiming")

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
        if k not in ("transcode", "submake", "decode") and v:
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
