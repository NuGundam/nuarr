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
                    "why": f"could not put the rebuilt file in place: {getattr(rep, 'detail', '') or getattr(rep, 'why', '')}"}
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


# ------------------------------------------------- the release, fetched again --
# A FILE THAT LOST ITS RELEASE TRACK. The duplicate rule kept nuarr's made
# track over the release's own (see subplan) and the original bytes are gone -
# safe_replace does not keep the file it replaces. The only way back to the
# release's subtitles is the release.
#
# NOT refetch.run: that blocklists the grab and bans the release, which is
# right for a bad file and exactly wrong here - the release was fine, nuarr
# damaged its copy, and the same release is the one wanted back. This deletes
# the arr's file (into the arr's recycle bin - refused if it has none, so the
# file can always be put back) and searches for that one episode or film.
REFETCH: dict = {"running": False, "done": 0, "total": 0, "last": []}
KV_REFETCH = "subunmake.refetch"


async def refetch_one(file_id: int) -> dict:
    from . import refetch, submake
    from .arr import shared_client
    row = refetch._file_row(int(file_id))
    if not row or (row.get("state") or "") in ("deleted", "duplicate"):
        return {"ok": False, "why": "no such file, or already gone"}
    label = submake.display_label(row["title"], row["season"], row["episode"], row["path"])
    out = {"file_id": int(file_id), "label": label}
    if not os.path.exists(row["path"]):
        return {**out, "ok": False, "why": "the file is not on disk"}
    fr = submake._row(int(file_id)) or {}
    other = await asyncio.to_thread(submake.english_inside, row["path"], float(fr.get("duration") or 0) / 60.0)
    if other:
        return {**out, "ok": False, "why": f"it has the release's English track now ({other}) - left alone"}
    cfg = refetch._arr_for(row.get("library") or "")
    if not cfg or not row.get("arr_file_id") or not row.get("arr_parent_id"):
        return {**out, "ok": False, "why": "no arr record for this file"}
    try:
        from . import jobs as _jobs
        who = _jobs.busy_with(int(file_id))
    except Exception:                                            # noqa: BLE001
        who = ""
    if who:
        return {**out, "ok": False, "why": f"busy: {who}"}
    c = shared_client(cfg)
    pid, afid = int(row["arr_parent_id"]), int(row["arr_file_id"])
    try:
        bin_ = str((await c._get("/config/mediamanagement")).get("recycleBin") or "")
        if not bin_:
            return {**out, "ok": False, "why": f"{cfg.name} has no recycle bin set - the file could not be put back"}
        eps = None
        if cfg.kind == "sonarr":
            eps = [e["id"] for e in await c._get("/episode", seriesId=pid) if e.get("episodeFileId") == afid]
            if not eps:
                return {**out, "ok": False, "why": f"{cfg.name} has no episode on this file record"}
        await c.delete_file(afid)
        await c.search_for(pid, eps)
    except Exception as e:                                       # noqa: BLE001
        return {**out, "ok": False, "why": f"{type(e).__name__}: {e}"[:200]}
    story = (f"fetched again: nuarr's duplicate cleanup removed the release's own English subtitles; "
             f"the file went to {cfg.name}'s recycle bin and {cfg.name} was asked to search")
    now = time.time()
    with cursor() as cur:
        cur.execute("UPDATE files SET state='deleted', state_reason=?, updated_at=? WHERE id=?",
                    (story[:300], now, int(file_id)))
        cur.execute("INSERT INTO history(file_id,event,detail,at) VALUES(?,?,?,?)",
                    (int(file_id), "deleted", story[:600], now))
    try:
        from . import plexqueue
        plexqueue.enqueue(int(file_id), row.get("path") or "", why="the file is being fetched again")
    except Exception:                                            # noqa: BLE001
        pass
    joblog.log(f"REFETCH {label}: {story}", "warn")
    return {**out, "ok": True, "why": f"in {cfg.name}'s recycle bin; search asked",
            "arr": cfg.name, "parent": pid, "episodes": eps or []}


async def refetch_many(ids: list) -> dict:
    if REFETCH["running"]:
        return {"ok": False, "why": "already running"}
    REFETCH.update(running=True, done=0, total=len(ids), last=[])
    try:
        for fid in ids:
            try:
                r = await refetch_one(int(fid))
            except Exception as e:                               # noqa: BLE001
                r = {"file_id": int(fid), "ok": False, "why": f"{type(e).__name__}: {e}"[:200]}
            r["at"] = time.time()
            REFETCH["last"].append(r)
            REFETCH["done"] += 1
            await asyncio.sleep(20 if r.get("ok") else 1)      # easy on the indexers
    finally:
        REFETCH["running"] = False
        try:
            kv_set(KV_REFETCH, json.dumps(REFETCH["last"][-200:]))
        except Exception:                                        # noqa: BLE001
            pass
    return {"ok": True}
