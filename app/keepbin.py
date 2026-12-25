r"""nuarr - the holding folder: what fileops.recycle removes waits here first.

NOT here: the old version safe_replace swaps out, scratch files, and what the
arrs replace.

WHY (2026-12-24). Duplicates, download leftovers and old sidecars go through fileops.recycle, which
used to hand the file to the Windows Recycle Bin. The Bin is shared with
everything else on the machine: emptying it by hand to free space wipes what
nuarr put there too, and a file bigger than the Bin's quota is deleted for
good without ever being in it. So nuarr keeps its own.

HOW.
  - One hidden folder per drive, <drive>:\.nuarr-keep. A removal is a rename
    within the same drive: instant, any size, long paths included (\\?\).
  - Each item gets its own folder, <day>\<id>\<name>, plus a .keepbin.json
    beside it naming where it came from - the table is the index, the JSON is
    the spare if the table is ever lost.
  - Restore puts it back at the exact path it came from, refusing if
    something else is there now.
  - After DAYS (30, kv keepbin.days) the sweep deletes it for good. Nothing
    else in nuarr deletes from here, and nothing here is deleted early.
  - A drive this cannot use (a network path, a failed rename) falls back to
    the Windows Recycle Bin exactly as before.

Never walked by the library scans: the folder sits at the drive root, the
libraries are folders under it.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import threading
import time

from . import joblog

ROOT_NAME = ".nuarr-keep"
KV_DAYS = "keepbin.days"
KV_ON = "keepbin.on"
DAYS_DEFAULT = 30
SWEEP_S = 6 * 3600
STATE: dict = {"swept_at": 0.0, "purged": 0, "purged_bytes": 0, "error": ""}

SCHEMA = """
CREATE TABLE IF NOT EXISTS keepbin (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    orig TEXT NOT NULL,
    held TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    is_dir INTEGER NOT NULL DEFAULT 0,
    at REAL NOT NULL,
    who TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'held',
    done_at REAL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS keepbin_state ON keepbin(state, at);
"""
_INIT = [False]


def _cur():
    from .db import cursor
    if not _INIT[0]:
        with cursor() as c:
            c.executescript(SCHEMA)
        _INIT[0] = True
    return cursor()


def days() -> int:
    from .db import kv_get
    try:
        return max(1, min(365, int(kv_get(KV_DAYS, str(DAYS_DEFAULT)) or DAYS_DEFAULT)))
    except (TypeError, ValueError):
        return DAYS_DEFAULT


def enabled() -> bool:
    from .db import kv_get
    return (kv_get(KV_ON, "1") or "1") != "0"


def set_days(n: int) -> int:
    from .db import kv_set
    n = max(1, min(365, int(n)))
    kv_set(KV_DAYS, str(n))
    return n


def set_on(on: bool) -> bool:
    from .db import kv_set
    kv_set(KV_ON, "1" if on else "0")
    return on


def root_for(path: str) -> str:
    """<drive>:\\.nuarr-keep for a local drive path, '' for anything else."""
    p = os.path.abspath(path)
    if p.startswith("\\\\?\\") and not p.startswith("\\\\?\\UNC"):
        p = p[4:]
    drive, _ = os.path.splitdrive(p)
    if len(drive) != 2 or drive[1] != ":":
        return ""
    return drive.upper() + "\\" + ROOT_NAME


def _hide(p: str) -> None:
    try:
        import ctypes
        ctypes.windll.kernel32.SetFileAttributesW(p, 0x2)       # HIDDEN
    except Exception:                                            # noqa: BLE001
        pass


def _size(p: str) -> tuple[int, bool]:
    from .fileops import long_path
    lp = long_path(p)
    if os.path.isdir(lp):
        n = 0
        for r, _d, fs in os.walk(lp):
            for f in fs:
                try:
                    n += os.path.getsize(os.path.join(r, f))
                except OSError:
                    pass
        return n, True
    return os.path.getsize(lp), False


def _who() -> str:
    """The first caller outside fileops/keepbin - which part of nuarr removed it."""
    import inspect
    for fr in inspect.stack()[2:12]:
        mod = os.path.splitext(os.path.basename(fr.filename))[0]
        if mod not in ("fileops", "keepbin", "threading", "thread", "events", "base_events"):
            return f"{mod}.{fr.function}"
    return ""


def put(path: str):
    """Move path into the holding folder. An OpResult on success, None when the
    caller should fall back to the Recycle Bin (off, network path, rename
    refused). Never deletes anything."""
    from .fileops import OpResult, long_path
    if not enabled():
        return None
    root = root_for(path)
    if not root:
        return None
    if ROOT_NAME in os.path.normpath(path).split(os.sep):
        return None                       # already in the holding folder
    src = long_path(path)
    if not os.path.exists(src):
        return None
    try:
        size, is_dir = _size(path)
    except OSError:
        size, is_dir = 0, os.path.isdir(src)
    now = time.time()
    name = os.path.basename(os.path.normpath(path))
    orig = os.path.abspath(path[4:] if path.startswith("\\\\?\\") else path)
    with _cur() as c:
        c.execute("INSERT INTO keepbin(orig, name, size, is_dir, at, who, state) VALUES(?,?,?,?,?,?, 'moving')",
                  (orig, name, size, int(is_dir), now, _who()))
        rid = c.lastrowid
    box = os.path.join(root, time.strftime("%Y-%m-%d", time.localtime(now)), str(rid))
    held = os.path.join(box, name)
    try:
        new_root = not os.path.isdir(long_path(root))
        os.makedirs(long_path(box), exist_ok=True)
        if new_root:
            _hide(long_path(root))
        os.rename(src, long_path(held))
    except OSError as e:
        try:
            os.rmdir(long_path(box))
        except OSError:
            pass
        with _cur() as c:
            c.execute("DELETE FROM keepbin WHERE id=?", (rid,))
        joblog.log(f"holding folder refused {orig}: {type(e).__name__}: {e} - using the Recycle Bin", "warn",
                   system="keepbin")
        return None
    try:
        with open(long_path(os.path.join(box, ".keepbin.json")), "w", encoding="utf-8") as f:
            json.dump({"id": rid, "orig": orig, "at": now, "size": size, "is_dir": is_dir}, f)
    except OSError:
        pass
    with _cur() as c:
        c.execute("UPDATE keepbin SET held=?, state='held' WHERE id=?", (held, rid))
    return OpResult(True, "recycle", f"moved to the holding folder ({root}), kept {days()} days")


def restore(rid: int) -> dict:
    from .fileops import long_path
    with _cur() as c:
        r = c.execute("SELECT * FROM keepbin WHERE id=?", (rid,)).fetchone()
    if not r:
        return {"ok": False, "why": "no such item"}
    if r["state"] != "held":
        return {"ok": False, "why": f"it is {r['state']}, not held"}
    if not os.path.exists(long_path(r["held"])):
        _mark(rid, "gone", "no longer in the holding folder")
        return {"ok": False, "why": "it is no longer in the holding folder"}
    if os.path.exists(long_path(r["orig"])):
        return {"ok": False, "why": "something else is at the original path now - move it first"}
    try:
        os.makedirs(long_path(os.path.dirname(r["orig"])), exist_ok=True)
        os.rename(long_path(r["held"]), long_path(r["orig"]))
    except OSError as e:
        return {"ok": False, "why": f"{type(e).__name__}: {e}"}
    _drop_box(r["held"])
    _mark(rid, "restored", "put back by hand")
    joblog.log(f"holding folder: restored {r['orig']}", "ok", system="keepbin")
    return {"ok": True, "path": r["orig"]}


def _mark(rid: int, state: str, note: str = "") -> None:
    with _cur() as c:
        c.execute("UPDATE keepbin SET state=?, done_at=?, note=? WHERE id=?", (state, time.time(), note, rid))


def _drop_box(held: str) -> None:
    """Remove the item's own folder (its .keepbin.json) and an emptied day folder."""
    from .fileops import long_path
    box = os.path.dirname(held)
    try:
        j = os.path.join(box, ".keepbin.json")
        if os.path.exists(long_path(j)):
            os.remove(long_path(j))
        os.rmdir(long_path(box))
        os.rmdir(long_path(os.path.dirname(box)))
    except OSError:
        pass


def _delete(held: str) -> None:
    from .fileops import long_path
    lp = long_path(held)
    if os.path.isdir(lp):
        shutil.rmtree(lp)
    elif os.path.exists(lp):
        os.remove(lp)
    _drop_box(held)


def purge(rid: int, why: str = "deleted by hand") -> dict:
    with _cur() as c:
        r = c.execute("SELECT * FROM keepbin WHERE id=?", (rid,)).fetchone()
    if not r or r["state"] != "held":
        return {"ok": False, "why": "not held"}
    try:
        _delete(r["held"])
    except OSError as e:
        return {"ok": False, "why": f"{type(e).__name__}: {e}"}
    _mark(rid, "purged", why)
    joblog.log(f"holding folder: deleted {r['orig']} ({why})", "info", system="keepbin")
    return {"ok": True}


def sweep() -> dict:
    """Delete for good what has been held longer than days(); mark vanished items."""
    from .fileops import long_path
    cut = time.time() - days() * 86400
    out = {"purged": 0, "bytes": 0, "gone": 0, "failed": 0}
    with _cur() as c:
        rows = c.execute("SELECT * FROM keepbin WHERE state IN ('held','moving')").fetchall()
    for r in rows:
        if r["state"] == "moving":
            # put() died between the row and the rename: keep the row honest
            if r["at"] < time.time() - 3600:
                _mark(r["id"], "gone" if not r["held"] else "held", "move never finished")
            continue
        if not os.path.exists(long_path(r["held"])):
            _mark(r["id"], "gone", "no longer in the holding folder")
            out["gone"] += 1
            continue
        if r["at"] >= cut:
            continue
        try:
            _delete(r["held"])
            _mark(r["id"], "purged", f"held {days()} days")
            out["purged"] += 1
            out["bytes"] += r["size"] or 0
        except OSError as e:
            out["failed"] += 1
            joblog.log(f"holding folder: could not delete {r['held']}: {e}", "warn", system="keepbin")
    if out["purged"]:
        joblog.log(f"holding folder: deleted {out['purged']} item(s) held over {days()} days, "
                   f"{out['bytes'] / 2**30:.2f} GB", "ok", system="keepbin")
    STATE.update(swept_at=time.time(), purged=STATE["purged"] + out["purged"],
                 purged_bytes=STATE["purged_bytes"] + out["bytes"], error="")
    return out


def snapshot(limit: int = 400) -> dict:
    with _cur() as c:
        held = [dict(r) for r in c.execute(
            "SELECT * FROM keepbin WHERE state='held' ORDER BY at DESC LIMIT ?", (limit,))]
        done = [dict(r) for r in c.execute(
            "SELECT * FROM keepbin WHERE state IN ('restored','purged','gone') ORDER BY done_at DESC LIMIT 40")]
        tot = c.execute("SELECT count(*), coalesce(sum(size),0) FROM keepbin WHERE state='held'").fetchone()
    d = days()
    drives: dict = {}
    for r in held:
        r["root"] = root_for(r["orig"])
        r["left_d"] = round(d - (time.time() - r["at"]) / 86400, 1)
        k = r["root"][:2]
        x = drives.setdefault(k, {"n": 0, "size": 0})
        x["n"] += 1
        x["size"] += r["size"] or 0
    return {"on": enabled(), "days": d, "n": tot[0], "size": tot[1], "drives": drives,
            "held": held, "done": done, **STATE}


# ---- what Sonarr and Radarr are keeping ------------------------------------
# They have a recycle folder of their own, emptied on their own schedule. nuarr
# only reads it, so the page can show what is in there and for how long.
_VID = (".mkv", ".mp4", ".avi", ".m4v", ".ts", ".webm")
_ARR_TTL = 300
_ARR: dict = {"at": 0.0, "data": None}
_ARR_LOCK = threading.Lock()


def _eps(name: str) -> set:
    m = re.search(r"S(\d+)((?:-?E\d+)+)", name, re.I)
    return {(int(m[1]), int(e)) for e in re.findall(r"E(\d+)", m[2], re.I)} if m else set()


def _ts(iso: str) -> float:
    from datetime import datetime
    try:
        return datetime.fromisoformat((iso or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _library(titles: set) -> dict:
    """{title folder: [(file name, size, episodes)]} for the titles asked for."""
    from .db import cursor
    out: dict = {}
    with cursor() as c:
        rows = c.execute("SELECT path, size FROM files WHERE state != 'deleted'").fetchall()
    for r in rows:
        parts = (r["path"] or "").split("\\")
        t = next((p.lower() for p in parts[1:-1] if p.lower() in titles), "")
        if t:
            out.setdefault(t, []).append((parts[-1], r["size"] or 0, _eps(parts[-1])))
    return out


def arr_bins(fresh: bool = False) -> dict:
    """What is in the arrs' recycle folders, by title. Read-only, cached 5 min."""
    with _ARR_LOCK:
        if not fresh and _ARR["data"] and time.time() - _ARR["at"] < _ARR_TTL:
            return _ARR["data"]
        d = _arr_scan()
        _ARR.update(at=time.time(), data=d)
        return d


def _arr_scan() -> dict:
    from datetime import datetime, timedelta, timezone
    from .arrimport import _arr_call
    from .config import SETTINGS
    from .fileops import long_path
    arrs, why, bins = [], {}, {}
    for a in SETTINGS.arrs:
        x = {"name": a.name, "kind": a.kind, "path": "", "days": 0, "next": 0.0, "n": 0, "size": 0, "error": ""}
        arrs.append(x)
        try:
            mm = _arr_call(a, "/api/v3/config/mediamanagement") or {}
            x["path"], x["days"] = mm.get("recycleBin") or "", int(mm.get("recycleBinCleanupDays") or 0)
            for t in _arr_call(a, "/api/v3/system/task") or []:
                if t.get("taskName") == "CleanUpRecycleBin":
                    x["next"] = _ts(t.get("nextExecution"))
            since = (datetime.now(timezone.utc) - timedelta(days=max(x["days"], 7) + 3)).strftime("%Y-%m-%dT%H:%M:%SZ")
            ev = "episodeFileDeleted" if a.kind == "sonarr" else "movieFileDeleted"
            for h in _arr_call(a, f"/api/v3/history/since?date={since}&eventType={ev}") or []:
                if h.get("eventType") == ev:
                    was = (h.get("sourceTitle") or "").replace("/", "\\")
                    why[os.path.basename(was).lower()] = ((h.get("data") or {}).get("reason") or "", os.path.dirname(was))
        except Exception as e:                                   # noqa: BLE001
            x["error"] = f"{type(e).__name__}: {e}"[:160]
        if x["path"]:
            bins.setdefault(os.path.normcase(os.path.normpath(x["path"])), x["path"])
    by_kind = {x["kind"]: x for x in arrs}
    titles: dict = {}
    for b in bins.values():
        try:
            tops = [e for e in os.scandir(b) if e.is_dir() and not e.name.upper().startswith("S-1-")]
        except OSError as e:
            for x in arrs:
                if x["path"] == b and not x["error"]:
                    x["error"] = f"{type(e).__name__}: {e}"[:160]
            continue
        for top in tops:
            kind = "radarr" if "{tmdb-" in top.name else "sonarr"
            x = by_kind.get(kind) or {"name": "", "days": 0, "n": 0, "size": 0}
            t = {"title": top.name, "arr": x["name"], "days": x["days"], "n": 0, "size": 0, "files": []}
            for r, _d, fs in os.walk(top.path):
                for f in fs:
                    try:
                        st = os.stat(long_path(os.path.join(r, f)))
                    except OSError:
                        continue
                    # the arr stamps a file with the time it was binned
                    t["files"].append({"name": f, "size": st.st_size, "at": st.st_mtime,
                                       "video": f.lower().endswith(_VID)})
                    t["size"] += st.st_size
            if not t["files"]:
                continue
            t["n"] = len(t["files"])
            x["n"] += t["n"]
            x["size"] += t["size"]
            titles[top.name.lower()] = t
    lib = _library(set(titles)) if titles else {}
    nocopy = 0
    for k, t in titles.items():
        for f in t["files"]:
            if not f["video"]:
                continue
            f["why"], home = why.get(f["name"].lower(), ("", ""))
            e = _eps(f["name"])
            have = [x for x in lib.get(k, []) if (e and e <= x[2]) or (not e and t["arr"] == "Radarr")]
            if not have and home:                                # a folder nuarr does not index
                try:
                    have = [(x.name, x.stat().st_size, None) for x in os.scandir(home)
                            if x.name.lower().endswith(_VID) and ((e and e <= _eps(x.name)) or (not e and t["arr"] == "Radarr"))]
                except OSError:
                    pass
            if have:
                f["now"], f["now_size"] = have[0][0], have[0][1]
            else:
                nocopy += 1
                t["nocopy"] = t.get("nocopy", 0) + 1
        t["files"].sort(key=lambda f: -f["at"])
        t["newest"], t["oldest"] = t["files"][0]["at"], t["files"][-1]["at"]
    out = sorted(titles.values(), key=lambda t: -t["size"])
    return {"at": time.time(), "arrs": arrs, "titles": out, "n": sum(t["n"] for t in out),
            "size": sum(t["size"] for t in out), "nocopy": nocopy}


async def watch() -> None:
    from . import schedules
    schedules.register(
        "keepbin", "Holding folder", "System", SWEEP_S,
        what="Deletes for good what nuarr removed more than the holding period ago "
             "(30 days unless changed on the Holding folder page).")
    await asyncio.sleep(900)
    while True:
        try:
            await asyncio.to_thread(sweep)
        except Exception as e:                                   # noqa: BLE001
            STATE["error"] = f"{type(e).__name__}: {e}"
            joblog.log(f"holding folder sweep: {STATE['error']}", "warn", system="keepbin")
        schedules.beat("keepbin")
        await asyncio.sleep(SWEEP_S)
