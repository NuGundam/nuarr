r"""Give many of nuarr's own subtitle tracks new times, a few at a time.

THE WORDS STAY. The first version made the tracks again from the audio, which
also changed what they said (Goblet of Fire, 2026-12-16); submake._retime only
moves the lines.

THE QUEUE TAKES ONE JOB PER FILE, so a thousand remakes queued at once would
keep those thousand files out of their encodes, checks and fixes for weeks.
The list is kept in kv instead and only AHEAD jobs of it are in the queue.

Every file is looked at again when its turn comes, because the list is old by
then: one made again since `since`, replaced by a release with its own
subtitles, or gone, is dropped. Only a track named "English (nuarr)" is ever
replaced. A file busy with other work goes to the back of the line.
"""
from __future__ import annotations

import asyncio
import json
import os
import time

from . import joblog
from .db import cursor, kv_get, kv_set

KV = "submake.redo"
BY = "retime (library)"
# ENOUGH TO HAVE ONE ON EVERY DISK. The queue picks the least loaded disk
# before it looks at priority. With three ahead, all from one folder on a disk
# four encodes were reading, 15 files went through in 75 minutes (2026-12-17).
AHEAD = 16                # jobs of this list in the queue at once
PER_DISK = 2              # and of those, on one disk
# AHEAD OF the old files that have no English subtitles at all (80), behind
# files that landed today (20). New times or real subtitles take a minute or
# two a file; a make takes five to twenty, and that backlog tops itself up
# (at 100 none of 951 was reached in five hours, 2026-12-16).
PRIORITY = 70
TRIES = 3


def _load() -> dict:
    try:
        d = json.loads(kv_get(KV) or "{}")
    except Exception:                                            # noqa: BLE001
        d = {}
    for k, v in (("todo", []), ("out", {}), ("tries", {}), ("dropped", {}),
                 ("done", 0), ("total", 0), ("since", 0.0)):
        d.setdefault(k, v)
    return d


def _save(d: dict) -> None:
    kv_set(KV, json.dumps(d))


def add(ids: list, since: float) -> dict:
    """Put files at the end of the list. since: a track made after this is good."""
    d = _load()
    have = set(d["todo"]) | {int(x) for x in d["out"]}
    new = [i for i in dict.fromkeys(int(x) for x in ids) if i not in have]
    d["todo"] += new
    d["total"] += len(new)
    d["since"] = max(float(d["since"] or 0), float(since or 0))
    _save(d)
    return {"ok": True, "added": len(new), "waiting": len(d["todo"])}


def clear() -> dict:
    d = _load()
    n = len(d["todo"])
    for fid in d["out"]:
        from . import submake
        submake.cancel(int(fid))
    d = {}
    _save(d)
    return {"ok": True, "removed": n}


def status() -> dict:
    d = _load()
    return {"total": d["total"], "done": d["done"], "waiting": len(d["todo"]),
            "queued": [int(x) for x in d["out"]], "dropped": d["dropped"]}


def _made_at(fid: int) -> float:
    with cursor() as cur:
        r = cur.execute("SELECT made_at FROM learn_orig WHERE file_id=? AND tool='submake'", (fid,)).fetchone()
    return float((r["made_at"] if r else 0) or 0)


def _live(fid: int) -> bool:
    with cursor() as cur:
        return bool(cur.execute("SELECT 1 FROM jobs WHERE file_id=? AND state IN ('queued','running') LIMIT 1",
                                (fid,)).fetchone())


def _why_not(fid: int, since: float) -> str:
    """'' when the file still has an old track of nuarr's to remake."""
    from . import submake
    r = submake._row(fid)
    if not r or not os.path.exists(r["path"]):
        return "no longer in the library"
    if _made_at(fid) > since:
        return "already done"
    names = [(t.get("properties") or {}).get("track_name") for t in submake._mkvj(r["path"]).get("tracks", [])
             if t.get("type") == "subtitles"]
    return "" if submake.TRACK_NAME in names else "no longer has nuarr's track"


def _disks(ids: list) -> dict:
    out: dict = {}
    with cursor() as cur:
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            for r in cur.execute(f"SELECT id, pool_disk FROM files WHERE id IN ({','.join('?' * len(part))})", part):
                out[int(r["id"])] = r["pool_disk"] or ""
    return out


def _next(todo: list, out: list, disks: dict) -> int | None:
    """Place in `todo` of the first file whose disk has room, the list's order kept."""
    on: dict = {}
    for f in out:
        on[disks.get(int(f), "")] = on.get(disks.get(int(f), ""), 0) + 1
    return next((i for i, f in enumerate(todo) if on.get(disks.get(int(f), ""), 0) < PER_DISK), None)


def _keep_place() -> None:
    """A deferred job drops 5 places each time; these take their place back."""
    with cursor() as cur:
        cur.execute("UPDATE jobs SET priority=? WHERE kind='submake' AND state='queued' AND priority>? "
                    "AND plan_json LIKE ?", (PRIORITY, PRIORITY, f'%"{BY}"%'))


def step() -> None:
    """One pass: count what finished, then top the queue up."""
    from . import submake
    _keep_place()
    d = _load()
    if not d["todo"] and not d["out"]:
        return
    for k in list(d["out"]):
        fid = int(k)
        if _live(fid):
            continue
        del d["out"][k]
        try:
            ready = bool(_why_not(fid, float(d["since"])))       # new times, or real subtitles now
        except Exception:                                        # noqa: BLE001
            ready = _made_at(fid) > d["since"]
        if ready:
            d["done"] += 1
            continue
        d["tries"][k] = int(d["tries"].get(k, 0)) + 1
        if d["tries"][k] >= TRIES:
            d["dropped"][k] = f"failed {TRIES} times"
        else:
            d["todo"].append(fid)
    looked = 0
    disks = _disks([int(x) for x in d["todo"]] + [int(x) for x in d["out"]])
    while d["todo"] and len(d["out"]) < AHEAD and looked < 24 and not submake.paused():
        looked += 1
        at = _next(d["todo"], list(d["out"]), disks)
        if at is None:
            break
        fid = d["todo"].pop(at)
        if _live(fid):
            d["todo"].append(fid)
            continue
        try:
            why = _why_not(fid, float(d["since"]))
        except Exception:                                        # noqa: BLE001
            d["todo"].append(fid)          # could not be looked at now - later
            continue
        if why:
            d["dropped"][str(fid)] = why
            continue
        got = submake.enqueue([fid], overwrite=True, by=BY, priority=PRIORITY, retime=True)
        if got.get("added"):
            d["out"][str(fid)] = time.time()
        else:
            d["todo"].append(fid)          # earlier work on the file is owed first
    _save(d)
    if not d["todo"] and not d["out"]:
        joblog.log(f"subtitle remakes: the list is finished - {d['done']} made again, "
                   f"{len(d['dropped'])} left alone", "ok")


async def watch() -> None:
    await asyncio.sleep(120)
    while True:
        try:
            await asyncio.to_thread(step)
        except Exception as e:                                   # noqa: BLE001
            joblog.log(f"subtitle remakes: {type(e).__name__}: {e}", "warn")
        await asyncio.sleep(20)
