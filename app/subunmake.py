"""Take nuarr's made track back out of files that never needed one.

The Subtitle maker was queued for files whose tracks had not been read yet
(see submake.english_inside), and made "English (nuarr)" for files that
already carried the release's own English subtitles - 41 of them by
2026-11-28, with nuarr's track set as the default ahead of the real one.
This removes that track again: one mkvmerge copy without it, read back, and
swapped in the way every other outside rewrite is.

Only a file that passes BOTH tests is touched: it carries a track named
exactly submake.TRACK_NAME (never the dub track), and submake.english_inside
finds another English dialogue track in the file as it is on disk now.
A raw whose only English is nuarr's keeps it.
"""
from __future__ import annotations

import asyncio
import json
import os
import time

from . import joblog
from .db import cursor, kv_get, kv_set

KV_LOG = "subunmake.log"
STATE: dict = {"running": False, "done": 0, "total": 0, "removed": 0, "skipped": 0,
               "failed": 0, "now": "", "at": 0.0, "last": []}


def candidates() -> list:
    """File ids whose stored probe or subtitle facts mention a nuarr track."""
    ids = set()
    with cursor() as cur:
        for r in cur.execute("SELECT s.file_id FROM sub_facts s JOIN files f ON f.id=s.file_id "
                             "WHERE s.tracks LIKE '%nuarr%' AND f.state NOT IN ('deleted','duplicate')"):
            ids.add(int(r["file_id"]))
        for r in cur.execute("SELECT p.file_id FROM file_probes p JOIN files f ON f.id=p.file_id "
                             "WHERE p.json LIKE '%English (nuarr)%' AND f.state NOT IN ('deleted','duplicate')"):
            ids.add(int(r["file_id"]))
    return sorted(ids)


def remove_one(file_id: int) -> dict:
    """-> {ok, removed, why, label}. removed False with ok True = left alone, rightly."""
    from . import fileops, submake, subembed
    from .config import quiet_run
    r = submake._row(int(file_id))
    if not r or not os.path.exists(r["path"]):
        return {"ok": True, "removed": False, "why": "the file is not on disk"}
    path = r["path"]
    label = submake.display_label(r["title"], r["season"], r["episode"], path)
    if not path.lower().endswith(".mkv"):
        return {"ok": True, "removed": False, "why": "not .mkv", "label": label}
    j = submake._mkvj(path)
    mine = [t for t in j.get("tracks", []) if t.get("type") == "subtitles"
            and (t.get("properties") or {}).get("track_name") == submake.TRACK_NAME]
    if not mine:
        return {"ok": True, "removed": False, "why": "no nuarr track inside", "label": label}
    other = submake.english_inside(path, float(r["duration"] or 0) / 60.0)
    if not other:
        return {"ok": True, "removed": False, "label": label,
                "why": "nuarr's track is the only English dialogue track - kept"}
    try:
        from . import jobs as _jobs
        who = _jobs.busy_with(int(file_id))
    except Exception:                                            # noqa: BLE001
        who = ""
    if who:
        return {"ok": False, "removed": False, "why": f"busy: {who}", "label": label, "retry": True}
    if fileops.is_locked(path):
        return {"ok": False, "removed": False, "why": "the file is in use", "label": label, "retry": True}
    ok_room, why_room = fileops.cache_room(os.path.getsize(path))
    if not ok_room:
        return {"ok": False, "removed": False, "why": why_room, "label": label, "retry": True}
    tmp = fileops.cache_temp(".mkv", "unmake")
    drop = ",".join(str(t["id"]) for t in mine)
    try:
        res = quiet_run([subembed._mkvmerge(), "-o", tmp, "--subtitle-tracks", "!" + drop, path],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3600)
        if res.returncode not in (0, 1):
            return {"ok": False, "removed": False, "label": label,
                    "why": f"mkvmerge said: {(res.stdout or '')[-200:]}"}
        k = submake._mkvj(tmp)
        kinds = lambda d, ty: sum(1 for x in d.get("tracks", []) if x.get("type") == ty)   # noqa: E731
        if kinds(k, "video") != kinds(j, "video") or kinds(k, "audio") != kinds(j, "audio") \
                or kinds(k, "subtitles") != kinds(j, "subtitles") - len(mine):
            return {"ok": False, "removed": False, "label": label,
                    "why": "the rebuilt file does not have the expected tracks - nothing was replaced"}
        if any((x.get("properties") or {}).get("track_name") == submake.TRACK_NAME for x in k.get("tracks", [])):
            return {"ok": False, "removed": False, "label": label,
                    "why": "nuarr's track is still in the rebuilt file - nothing was replaced"}
        d0 = float((j.get("container") or {}).get("properties", {}).get("duration") or 0) / 1e9
        d1 = float((k.get("container") or {}).get("properties", {}).get("duration") or 0) / 1e9
        if d0 and abs(d0 - d1) > 3:
            return {"ok": False, "removed": False, "label": label,
                    "why": f"the rebuilt file runs {d1:.0f}s against {d0:.0f}s - nothing was replaced"}
        from .jobs import outside_commit as _oc
        rep = fileops.safe_replace(path, tmp, **_oc(path, "submake"))
        if not getattr(rep, "ok", False):
            return {"ok": False, "removed": False, "label": label, "retry": True,
                    "why": f"could not put the rebuilt file in place: {getattr(rep, 'why', '')}"}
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
        with cursor() as cur:
            cur.execute("UPDATE files SET size=?, mtime=?, updated_at=? WHERE id=?",
                        (os.path.getsize(path), os.path.getmtime(path), time.time(), int(file_id)))
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from . import subscan, subneed, subquality, plexqueue
        subscan.scan_one(int(file_id))
        subneed.check_one(int(file_id))
        subquality.forget(int(file_id), False)
        plexqueue.enqueue(int(file_id), path, why="nuarr took its unneeded subtitle track out")
    except Exception:                                            # noqa: BLE001
        pass
    joblog.log(f"subtitle maker: {label} - nuarr's track removed; the file already had {other}", "ok")
    return {"ok": True, "removed": True, "label": label, "why": f"removed - the file already had {other}"}


async def run() -> dict:
    if STATE["running"]:
        return {"ok": False, "why": "already running"}
    ids = await asyncio.to_thread(candidates)
    STATE.update(running=True, done=0, total=len(ids), removed=0, skipped=0, failed=0, now="",
                 at=time.time(), last=[])
    log = []
    try:
        again = []
        for rnd in (0, 1):
            for fid in (ids if rnd == 0 else again):
                STATE["now"] = str(fid)
                try:
                    res = await asyncio.to_thread(remove_one, fid)
                except Exception as e:                           # noqa: BLE001
                    res = {"ok": False, "removed": False, "why": f"{type(e).__name__}: {e}"}
                if res.get("retry") and rnd == 0:
                    again.append(fid)
                    continue
                if rnd == 0:
                    STATE["done"] += 1
                if res.get("removed"):
                    STATE["removed"] += 1
                elif res.get("ok"):
                    STATE["skipped"] += 1
                else:
                    STATE["failed"] += 1
                if res.get("removed") or not res.get("ok"):
                    row = {"at": time.time(), "file_id": fid, "label": res.get("label") or str(fid),
                           "removed": bool(res.get("removed")), "why": str(res.get("why") or "")[:200]}
                    log.append(row)
                    STATE["last"] = log[-60:]
                    await asyncio.sleep(2)
            if rnd == 0 and again:
                await asyncio.sleep(300)
    finally:
        STATE.update(running=False, now="")
        try:
            kv_set(KV_LOG, json.dumps(log[-200:]))
        except Exception:                                        # noqa: BLE001
            pass
    joblog.log(f"subtitle maker: unneeded tracks - {STATE['removed']} removed, "
               f"{STATE['failed']} could not be, {STATE['skipped']} files rightly keep theirs", "info")
    return {"ok": True}


def status() -> dict:
    d = dict(STATE)
    if not d["last"]:
        try:
            d["last"] = json.loads(kv_get(KV_LOG) or "[]")[-60:]
        except Exception:                                        # noqa: BLE001
            pass
    return d
