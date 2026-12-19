r"""The GPU broker's shadow client: ask, write both answers down, change nothing.

WHY. Two programs can each see the same free gigabytes and both load into them;
nothing nuarr does today can see that coming. NuGPU (C:\nugpu, its own task)
watches the card once a second and answers "is there room, counting what others
have been promised?". For a week (from 2026-12-19) nuarr asks it beside its own
gpubudget.make_room and logs where the two differ. That week decides whether it
should ever be obeyed.

IT NEVER DECIDES AND NEVER DELAYS. make_room has already answered when this is
called, and everything here runs on a thread of its own. Broker down, slow or
wrong: nothing happens. Off switch: POST /api/gpu/nugpu?on=false.

THE LEASE FOLLOWS THE PROCESS. make_room's callers never say when they are done,
so this finds the child that the answer was for, gives the broker its pid, and
lets the lease go when that process ends.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request

URL = os.environ.get("NUARR_NUGPU_URL", "http://127.0.0.1:8792")
KV_ON = "nugpu.on"
FIND_S = 90.0            # how long a child may take to appear after the answer
RENEW_S = 60.0
NO_PID_S = 90.0          # a model Ollama holds has no child of ours to follow

# make_room's `who` -> (the broker's name for it, what the child's command line
# carries, what it must not carry). No child: the model lives in Ollama.
WHAT = {
    "submake": ("submake", "app.submake_worker", "--verify"),
    "qwen": ("qwen", "app.qwenjudge", ""),
    "subtiming": ("whisper", "app.subtiming_worker", ""),
    "verify": ("whisper", "--verify", ""),
    "audio language ID": ("whisper_small", "whisper_worker.py", ""),
    "paddle": ("paddle", "paddle_worker.py", ""),
    "which episode": ("qwenvl", "", ""),
}

_LOCK = threading.Lock()
_LEASES: dict = {}       # broker id -> {who, what, at, pid, start, renewed}
_THREAD = None
STATS = {"asked": 0, "agree": 0, "differ": 0, "errors": 0, "since": time.time(), "last": []}
_ON = {"at": 0.0, "v": True}


def on() -> bool:
    if time.time() - _ON["at"] > 30:
        try:
            from .db import kv_get
            _ON.update(v=str(kv_get(KV_ON) or "1") == "1", at=time.time())
        except Exception:                                    # noqa: BLE001
            _ON.update(at=time.time())
        os.environ["NUARR_NUGPU"] = "1" if _ON["v"] else "0"      # children inherit it
    return _ON["v"]


def set_on(flag: bool) -> bool:
    from .db import kv_set
    kv_set(KV_ON, "1" if flag else "0")
    _ON["at"] = 0.0
    return on()


_OPEN = urllib.request.build_opener(urllib.request.ProxyHandler({})).open    # localhost: never a proxy
_QUIET = {"until": 0.0}  # after an error the broker is left alone for a minute
_NO: dict = {}           # who -> when a "no" was last reported


def _post(path: str, body: dict) -> dict:
    if time.time() < _QUIET["until"]:
        raise OSError("left alone after an error")
    try:
        return _send(path, body)
    except urllib.error.HTTPError as e:
        # AN ANSWER, NOT A BROKEN BROKER. 404 = it restarted and no longer
        # knows this lease (it keeps none across a restart): forget it too.
        e.close()
        if e.code == 404 and path.startswith("/lease/"):
            with _LOCK:
                _LEASES.pop(path.split("/")[2], None)
            return {}
        _QUIET["until"] = time.time() + 60
        raise
    except Exception:
        _QUIET["until"] = time.time() + 60
        raise


def _send(path: str, body: dict) -> dict:
    req = urllib.request.Request(URL + path, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with _OPEN(req, timeout=3) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def _log(row: dict) -> None:
    from .config import DATA_DIR
    p = os.path.join(str(DATA_DIR), "nugpu_shadow.jsonl")
    try:
        if os.path.exists(p) and os.path.getsize(p) > 5_000_000:
            os.replace(p, p + ".1")
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    except OSError:
        pass


def asked(who: str, need_gb: float, ok: bool, free: float | None, waited: float) -> None:
    """make_room has answered. Tell the broker, on a thread, and go."""
    try:
        if who not in WHAT or not on():
            return
        # a "raw" second opinion loads nothing itself: the language model asks
        # for its own room when it has to start
        if who == "verify" and need_gb < 2:
            return
        if not ok:                   # a job that keeps retrying is one question a minute
            if time.time() - _NO.get(who, 0) < 60:
                return
            _NO[who] = time.time()
        threading.Thread(target=_ask, args=(who, need_gb, ok, free, waited),
                         name="nugpu-ask", daemon=True).start()
    except Exception:                                        # noqa: BLE001
        pass


def _ask(who: str, need_gb: float, ok: bool, free, waited: float) -> None:
    global _THREAD
    what = WHAT[who][0]
    now = time.time()
    try:
        d = _post("/lease", {"who": "nuarr", "what": what, "pid": 0, "pid_start": 0,
                             "asked_gib": round(float(need_gb), 2)})
        would = bool(d.get("would_grant"))
    except Exception as e:                                   # noqa: BLE001
        with _LOCK:
            STATS["errors"] += 1
            STATS["error"] = f"{type(e).__name__}: {e}"[:120]
        return
    row = {"at": round(now, 1), "who": who, "what": what, "need": need_gb, "nuarr": ok,
           "free": None if free is None else round(free, 2), "waited": round(waited, 1), "broker": would,
           "available": d.get("available"), "reason": str(d.get("reason") or "")[:120]}
    with _LOCK:
        STATS["asked"] += 1
        STATS["agree" if would == ok else "differ"] += 1
        STATS["last"] = ([row] + STATS["last"])[:20]
    _log(row)
    lid = d.get("id")
    if not lid:
        return
    if not ok:                                               # nothing is being loaded
        _release(lid)
        return
    with _LOCK:
        _LEASES[lid] = {"who": who, "what": what, "at": now, "pid": 0, "start": 0.0, "renewed": now}
        if _THREAD is None or not _THREAD.is_alive():
            _THREAD = threading.Thread(target=_follow, name="nugpu-follow", daemon=True)
            _THREAD.start()


def _release(lid) -> None:
    with _LOCK:
        _LEASES.pop(lid, None)
    try:
        _post(f"/lease/{lid}/release", {})
    except Exception:                                        # noqa: BLE001
        pass                                                 # it lapses by itself


def done(who: str) -> None:
    """The job behind `who` ended, whether or not it ever started a process."""
    with _LOCK:
        ids = [i for i, l in _LEASES.items() if l["who"] == who]
    for i in ids:
        threading.Thread(target=_release, args=(i,), daemon=True).start()


def _find(leases: dict) -> dict:
    """{lease id: (pid, start)} for children that have appeared."""
    import psutil
    kids = []
    for p in psutil.Process().children(recursive=True):
        try:
            kids.append((p.create_time(), p.pid, " ".join(p.cmdline())))
        except Exception:                                    # noqa: BLE001
            continue
    kids.sort()                                              # the parent before its own children
    out = {}
    for i, l in leases.items():
        _w, want, never = WHAT[l["who"]]
        for t, pid, cl in kids:
            if want in cl and not (never and never in cl) and t >= l["at"] - 5:
                out[i] = (pid, t)
                break
    return out


def _alive(pid: int, start: float) -> bool:
    import psutil
    try:
        return abs(psutil.Process(pid).create_time() - start) < 1.0
    except Exception:                                        # noqa: BLE001
        return False


def _follow() -> None:
    """One thread for every open lease; it ends with the last of them."""
    global _THREAD
    while True:
        time.sleep(3)
        with _LOCK:
            cur = {i: dict(l) for i, l in _LEASES.items()}
            if not cur:
                _THREAD = None
                return
        try:
            now = time.time()
            for i, (pid, t) in _find({i: l for i, l in cur.items()
                                      if not l["pid"] and WHAT[l["who"]][1]}).items():
                with _LOCK:
                    if i in _LEASES:
                        _LEASES[i].update(pid=pid, start=t)
                cur[i].update(pid=pid, start=t)
                _post(f"/lease/{i}/pid", {"pid": pid, "pid_start": t})
            for i, l in cur.items():
                if l["pid"]:
                    if not _alive(l["pid"], l["start"]):
                        _release(i)
                        continue
                elif now - l["at"] > (FIND_S if WHAT[l["who"]][1] else NO_PID_S):
                    _release(i)
                    continue
                if now - l["renewed"] >= RENEW_S:
                    with _LOCK:
                        if i in _LEASES:
                            _LEASES[i]["renewed"] = now
                    _post(f"/lease/{i}/renew", {})
        except Exception as e:                               # noqa: BLE001
            with _LOCK:
                STATS["errors"] += 1
                STATS["error"] = f"{type(e).__name__}: {e}"[:120]


def snapshot() -> dict:
    with _LOCK:
        return {"on": _ON["v"], "url": URL, "mode": "watch only - nuarr decides by itself", **STATS,
                "open": [{k: l[k] for k in ("who", "what", "at", "pid")} for l in _LEASES.values()]}
