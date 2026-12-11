r"""The downloader watch: are the arrs' download clients up, and moving?

WHY. Erik, 2026-12-11: SABnzbd sat at 0 B/s for eight hours. It was running,
its page answered, its queue said "Downloading" - and it was opening and
dropping connections to the news server three times a second without
fetching one article. Nothing warned: the arrs saw a client that answered,
the queue janitor saw downloads that were "downloading". A restart cured it.

WHAT IT WATCHES, every minute, per client the arrs use (read from the arrs'
own download-client settings - the same list the queue janitor sweeps):

  * DOES IT ANSWER. A client that stops answering for DOWN_MIN minutes is
    started (SABnzbd on this machine, when its program is not running) or
    restarted (a container on another host, over ssh).
  * IS IT MOVING. SABnzbd counts every byte it has ever fetched; when that
    number has not moved for HUNG_MIN minutes while the queue has a job it
    calls Downloading and nothing is paused, the client is hung. First a
    pause and resume (it rebuilds its connections), and if RESTART_MIN
    minutes pass with still nothing, SABnzbd's own restart. Never more than
    one restart per FIX_COOL_S.
  * IS ONE DOWNLOAD GOING NOWHERE. A SABnzbd job that is the one being
    downloaded and has not lost a megabyte in JOB_STALL_H hours is handed to
    the queue janitor (arrqueue._stalled), which removes it through the arr,
    blocklists it, and the arr searches again - what it already did for
    torrents qBittorrent calls stalled.

A client paused by a person, or by SABnzbd itself for a full disk, is
reported and left alone.

AUTO OR NOT. The watching never stops; the toggle (arrs.download_watch) is
whether it may act. Off, it names what it would have done.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
import urllib.parse

from . import joblog
from .db import kv_get, kv_set

POLL_S = 60.0
DOWN_MIN = 3.0          # not answering this long -> start / restart
FROZEN_MIN = 10.0       # SABnzbd running but its page silent this long -> kill and start
HUNG_MIN = 10.0         # work waiting, nothing fetched this long -> pause + resume
RESTART_MIN = 20.0      # still nothing -> restart the client
FIX_COOL_S = 1800.0     # one restart per client per half hour
JOB_STALL_H = 2.0       # one usenet job with no progress -> blocklist and search again
TELL_AFTER = 3          # restarts that did not help before a Pushover
KV_STATE = "dlwatch.state"
KV_EVENTS = "dlwatch.events"
KV_SSH = "dlwatch.ssh"   # {"host or ip": "ssh target"} for clients on another machine
SSH_DEFAULT = {"192.168.0.97": "nu-docker"}
SAB_EXE = r"C:\Program Files\SABnzbd\SABnzbd.exe"
EVENTS_KEEP = 40
NO_WINDOW = 0x08000000

STATS: dict = {"last_run": 0.0, "last_result": "", "next_run": 0.0, "running": False, "detail": []}
CLIENTS: dict = {}       # name -> the row the card shows
_MEM: dict = {}          # name -> what is remembered between looks
_JOBS: dict = {}         # NZO ID (upper) -> {"left": mb, "since": epoch}
_LOADED = False


def _load() -> None:
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    try:
        d = json.loads(kv_get(KV_STATE) or "{}")
        _MEM.update(d.get("mem") or {})
        _JOBS.update(d.get("jobs") or {})
    except Exception:                                            # noqa: BLE001
        pass


def _save() -> None:
    try:
        kv_set(KV_STATE, json.dumps({"mem": _MEM, "jobs": _JOBS}))
    except Exception:                                            # noqa: BLE001
        pass


def events() -> list:
    try:
        return json.loads(kv_get(KV_EVENTS) or "[]")
    except Exception:                                            # noqa: BLE001
        return []


def _event(client: str, what: str, ok: bool = True) -> None:
    rows = [{"at": time.time(), "client": client, "what": what, "ok": ok}] + events()
    try:
        kv_set(KV_EVENTS, json.dumps(rows[:EVENTS_KEEP]))
    except Exception:                                            # noqa: BLE001
        pass
    joblog.log(f"downloader watch: {client}: {what}", "ok" if ok else "warn")


def _auto() -> bool:
    from .gate import get_toggle
    return get_toggle("arrs.download_watch")


def _ssh_target(host: str) -> str:
    try:
        m = dict(SSH_DEFAULT, **json.loads(kv_get(KV_SSH) or "{}"))
    except Exception:                                            # noqa: BLE001
        m = dict(SSH_DEFAULT)
    return str(m.get(str(host or "").lower()) or "")


def _run(args: list, timeout: float = 60.0) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                           creationflags=NO_WINDOW, stdin=subprocess.DEVNULL)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:                                       # noqa: BLE001
        return 1, f"{type(e).__name__}: {e}"


def _sab_pids() -> list:
    rc, out = _run(["tasklist", "/FI", "IMAGENAME eq SABnzbd.exe", "/NH", "/FO", "CSV"], 20)
    pids = []
    for ln in out.splitlines() if rc == 0 else []:
        f = [x.strip('"') for x in ln.split('","')]
        if len(f) > 1 and f[0].lower().strip('"') == "sabnzbd.exe" and f[1].isdigit():
            pids.append(int(f[1]))
    return pids


def _sab_running() -> bool:
    return bool(_sab_pids())


def _kill_start_sab() -> tuple[bool, str]:
    """SABnzbd is running and silent: end exactly its processes, start it again."""
    pids = _sab_pids()
    for pid in pids:
        _run(["taskkill", "/PID", str(pid), "/F"], 30)
    for _ in range(20):
        if not _sab_pids():
            break
        time.sleep(1)
    if _sab_pids():
        return False, "SABnzbd was frozen and could not be ended"
    time.sleep(3)
    ok, what = _start_sab()
    return ok, ("SABnzbd was frozen - ended it and started it again" if ok else "SABnzbd was frozen and ended, but " + what)


# ------------------------------------------------------------- reading -----
def _read_sab(c: dict) -> dict:
    from .arrqueue import _Sab
    s = _Sab(c)
    q = s._get(mode="queue", limit=500).get("queue") or {}
    slots = q.get("slots") or []
    try:
        total = int((s._get(mode="server_stats") or {}).get("total") or 0)
    except Exception:                                            # noqa: BLE001
        total = -1
    active = [x for x in slots if str(x.get("status") or "") == "Downloading"]
    return {"paused": bool(q.get("paused")), "speed": float(q.get("kbpersec") or 0) * 1024,
            "jobs": int(q.get("noofslots_total") or len(slots)), "active": len(active),
            "left": float(q.get("mbleft") or 0) * 1048576, "total": total,
            "free": float(q.get("diskspace1") or 0) * 1073741824,
            "slots": [{"id": str(x.get("nzo_id") or "").upper(), "status": str(x.get("status") or ""),
                       "left": float(x.get("mbleft") or 0), "name": x.get("filename") or ""} for x in slots],
            "sab": s}


def _read_qbit(c: dict) -> dict:
    from .arrqueue import _QBit
    q = _QBit(c)
    if not q.login():
        raise RuntimeError("login refused")
    info = json.loads(q._req("/transfer/info") or "{}")
    rows = json.loads(q._req("/torrents/info") or "[]")
    dl = [t for t in rows if float(t.get("progress") or 0) < 1.0]
    active = [t for t in dl if t.get("state") in ("downloading", "forcedDL", "stalledDL", "metaDL", "forcedMetaDL")]
    return {"paused": False, "speed": float(info.get("dl_info_speed") or 0),
            "jobs": len(dl), "active": len(active),
            "left": float(sum(t.get("amount_left") or 0 for t in dl)),
            "total": int(info.get("dl_info_data") or 0), "free": -1.0,
            "seeding": sum(1 for t in rows if t.get("state") in ("uploading", "stalledUP", "forcedUP", "queuedUP")),
            "net": str(info.get("connection_status") or ""), "slots": []}


# -------------------------------------------------------------- fixing -----
def _restart_container(c: dict) -> tuple[bool, str]:
    tgt = _ssh_target(c["host"])
    if not tgt:
        return False, "it runs on another machine and no ssh target is set for it"
    rc, out = _run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", tgt,
                    "docker ps -a --filter publish=%d --format '{{.Names}}'" % int(c["port"] or 0)], 40)
    name = (out.strip().splitlines() or [""])[0].strip() if rc == 0 else ""
    if not name or " " in name:
        return False, f"could not find its container on {tgt}"
    rc, out = _run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", tgt, "docker", "restart", name], 120)
    return rc == 0, f"restarted the container {name} on {tgt}" if rc == 0 else f"docker restart {name} failed: {out.strip()[:120]}"


def _start_sab() -> tuple[bool, str]:
    if not os.path.isfile(SAB_EXE):
        return False, "SABnzbd's program was not found to start it"
    try:
        subprocess.Popen([SAB_EXE], cwd=os.path.dirname(SAB_EXE), close_fds=True,
                         creationflags=0x00000008 | 0x00000200, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, "SABnzbd was not running - started it"
    except Exception as e:                                       # noqa: BLE001
        return False, f"could not start SABnzbd: {type(e).__name__}: {e}"


def _fix_down(c: dict, m: dict, mins: float) -> str:
    """The client does not answer. Returns what was done (or would be)."""
    now = time.time()
    if now - float(m.get("fix_at") or 0) < FIX_COOL_S:
        return ""
    from .arrqueue import _sab_key_local
    local = bool(_sab_key_local(c["host"])) if c["impl"] == "Sabnzbd" else False
    if c["impl"] == "Sabnzbd" and local:
        if _sab_running():
            # FROZEN, NOT STOPPED (Erik, 2026-12-11: "add the kill and restart").
            # A busy SABnzbd can miss a few looks; ten silent minutes is not busy.
            if mins < FROZEN_MIN:
                return f"its program is running but its page does not answer - ended and restarted at {FROZEN_MIN:.0f} min"
            if not _auto():
                return "would end the frozen SABnzbd and start it again"
            ok, what = _kill_start_sab()
        else:
            if not _auto():
                return "would start SABnzbd"
            ok, what = _start_sab()
    else:
        if not _auto():
            return "would restart its container"
        ok, what = _restart_container(c)
    m["fix_at"] = now
    m["fixes"] = int(m.get("fixes") or 0) + 1
    _event(c["name"], f"did not answer for {mins:.0f} min - {what}", ok)
    return what


def _fix_hung(c: dict, r: dict, m: dict, mins: float) -> str:
    """It answers, has work, and nothing has arrived for `mins` minutes."""
    now = time.time()
    if c["impl"] != "Sabnzbd":
        return ""
    s = r["sab"]
    if mins >= RESTART_MIN and float(m.get("nudged_at") or 0) and now - float(m.get("fix_at") or 0) >= FIX_COOL_S:
        if not _auto():
            return "would restart SABnzbd"
        try:
            s._get(mode="restart")
            ok, what = True, "restarted SABnzbd"
        except Exception as e:                                   # noqa: BLE001
            # the restart drops the connection it was asked over - that is success
            ok, what = True, "restarted SABnzbd"
            if "refused" in str(e).lower():
                ok, what = False, f"restart refused: {e}"
        m["fix_at"] = now
        m["fixes"] = int(m.get("fixes") or 0) + 1
        _event(c["name"], f"nothing downloaded for {mins:.0f} min with work waiting - {what}", ok)
        return what
    if mins >= HUNG_MIN and not float(m.get("nudged_at") or 0):
        if not _auto():
            return "would pause and resume SABnzbd"
        try:
            s._get(mode="pause")
            time.sleep(5)
            s._get(mode="resume")
            ok, what = True, "paused and resumed it to rebuild its connections"
        except Exception as e:                                   # noqa: BLE001
            ok, what = False, f"pause/resume failed: {type(e).__name__}: {e}"
        m["nudged_at"] = now
        _event(c["name"], f"nothing downloaded for {mins:.0f} min with work waiting - {what}", ok)
        return what
    return ""


# ---------------------------------------------------------------- pass -----
def _job_stalls(r: dict, moving_ok: bool) -> None:
    """Remember, per SABnzbd job being downloaded, when it last lost a megabyte."""
    now = time.time()
    seen = set()
    # SABnzbd calls every job in its queue "Downloading"; the one it is
    # really fetching is the first that is not paused. Only that one's clock
    # runs - a job waiting its turn is not a stalled job.
    top = next((x for x in r["slots"] if x["status"] == "Downloading" and x["id"]), None)
    for x in ([top] if top else []):
        seen.add(x["id"])
        j = _JOBS.get(x["id"])
        # a paused or unreachable client is not a stalled download: the clock
        # only runs while the client itself is free to fetch
        if not j or x["left"] < float(j.get("left") or 0) - 0.5 or not moving_ok:
            _JOBS[x["id"]] = {"left": x["left"], "since": now, "name": x["name"]}
    for k in [k for k in _JOBS if k not in seen]:
        _JOBS.pop(k, None)


def sab_stalled(ids: set) -> dict:
    """{download id: hours} for SABnzbd jobs with no progress for JOB_STALL_H.
    Called by the queue janitor, which removes, blocklists and re-searches."""
    now = time.time()
    return {k: (now - float(j.get("since") or now)) / 3600 for k, j in _JOBS.items()
            if k in ids and now - float(j.get("since") or now) >= JOB_STALL_H * 3600}


def _pass() -> str:
    from .config import SETTINGS
    from . import arrqueue
    _load()
    arrs = [a for a in SETTINGS.arrs if a.enabled and a.kind in ("sonarr", "radarr")]
    now = time.time()
    notes: list = []
    seen: set = set()
    tell: list = []
    for c in arrqueue._clients(arrs):
        name = c["name"]
        seen.add(name)
        m = _MEM.setdefault(name, {})
        row = {"name": name, "impl": c["impl"], "host": f"{c['host']}:{c['port']}", "arrs": sorted(c["arrs"]),
               "state": "ok", "say": "", "did": "", "checked": now}
        try:
            r = _read_sab(c) if c["impl"] == "Sabnzbd" else _read_qbit(c) if c["impl"] == "QBittorrent" else None
        except Exception as e:                                   # noqa: BLE001
            r = None
            m.setdefault("down_since", now)
            mins = (now - float(m["down_since"])) / 60
            row.update(state="down", say=f"not answering for {mins:.0f} min ({type(e).__name__})")
            if mins >= DOWN_MIN:
                row["did"] = _fix_down(c, m, mins)
            notes.append(f"{name} is not answering")
            CLIENTS[name] = dict(CLIENTS.get(name) or {}, **row)
            if int(m.get("fixes") or 0) >= TELL_AFTER and not m.get("told"):
                m["told"] = now
                tell.append((name, f"{name} has not answered for {mins:.0f} minutes and {m['fixes']} restarts did not help."))
            continue
        if r is None:
            row.update(state="idle", say="a client type this does not read")
            CLIENTS[name] = row
            continue
        if m.pop("down_since", None):
            _event(name, "answering again")
        row.update(speed=r["speed"], jobs=r["jobs"], active=r["active"], left=r["left"], free=r["free"],
                   seeding=r.get("seeding", 0))
        working = r["active"] > 0 and not r["paused"]
        moved = r["total"] != m.get("total") or r["speed"] > 0
        if moved or not working or "total" not in m:
            m["moved_at"] = now
            if moved and working and (m.get("nudged_at") or m.get("fixes")):
                if m.get("nudged_at"):
                    _event(name, "downloading again")
                m.pop("nudged_at", None)
                m.pop("fixes", None)
                m.pop("told", None)
        m["total"] = r["total"]
        still = (now - float(m.get("moved_at") or now)) / 60
        if r["paused"]:
            row.update(state="paused", say="paused" + (f" with {r['jobs']} waiting" if r["jobs"] else ""))
        elif not r["jobs"]:
            row.update(state="idle", say="nothing to download")
        elif c["impl"] == "Sabnzbd" and working and still >= HUNG_MIN:
            row.update(state="hung", say=f"nothing downloaded for {still:.0f} min with {r['jobs']} waiting")
            row["did"] = _fix_hung(c, r, m, still)
            notes.append(f"{name} is hung")
            if int(m.get("fixes") or 0) >= TELL_AFTER and not m.get("told"):
                m["told"] = now
                tell.append((name, f"{name} has downloaded nothing for {still:.0f} minutes and {m['fixes']} restarts did not help."))
        elif r.get("net") == "disconnected":
            row.update(state="hung", say="qBittorrent reports no connection to the internet")
            notes.append(f"{name} has no connection")
        else:
            row["say"] = "downloading" if r["speed"] > 0 else "waiting on peers" if r["active"] else "queued"
        if c["impl"] == "Sabnzbd":
            _job_stalls(r, working and still < HUNG_MIN)
            late = [j for j in _JOBS.values() if now - float(j.get("since") or now) >= JOB_STALL_H * 3600]
            if late:
                row["stalled"] = [str(j.get("name") or "")[:80] for j in late][:5]
        CLIENTS[name] = row
    for k in [k for k in CLIENTS if k not in seen]:
        CLIENTS.pop(k, None)
    _save()
    STATS["tell"] = tell
    return "; ".join(notes) or (f"{len(seen)} client(s) answering" if seen else "the arrs list no download client")


async def run() -> str:
    if STATS["running"]:
        return STATS["last_result"]
    STATS["running"] = True
    try:
        res = await asyncio.to_thread(_pass)
    except Exception as e:                                       # noqa: BLE001
        res = f"{type(e).__name__}: {e}"[:200]
    finally:
        STATS["running"] = False
    STATS["last_run"] = time.time()
    STATS["last_result"] = res
    for name, text in STATS.pop("tell", None) or []:
        try:
            from . import pushover
            await pushover.send("nuarr: download client needs you", text)
        except Exception:                                        # noqa: BLE001
            pass
    return res


async def watch() -> None:
    STATS["next_run"] = time.time() + 240
    await asyncio.sleep(240)             # never compete with startup
    while True:
        try:
            await run()
        except Exception as e:                                   # noqa: BLE001
            joblog.log(f"downloader watch: {type(e).__name__}: {e}", "error")
        STATS["next_run"] = time.time() + POLL_S
        await asyncio.sleep(POLL_S)


def snapshot() -> dict:
    return {"stats": {k: v for k, v in STATS.items() if k != "tell"},
            "clients": sorted(CLIENTS.values(), key=lambda r: r["name"]),
            "events": events()[:EVENTS_KEEP], "auto": _auto(),
            "marks": {"frozen": FROZEN_MIN, "down": DOWN_MIN, "hung": HUNG_MIN, "restart": RESTART_MIN, "job_h": JOB_STALL_H}}
