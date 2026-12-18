r"""The services nurse: Prowlarr, its Cloudflare proxy, and Docker - watched,
and put right when they fall over.

WHY. On 2026-10-19 at 00:26 a Claude desktop update reinstalled its service and
restarted WSL; Docker Desktop's VM died with it and never came back. Byparr
(the FlareSolverr proxy Prowlarr sends Cloudflare-protected sites through)
lives in Docker, so from that minute every indexer that met a Cloudflare
challenge failed - "No connection could be made because the target machine
actively refused it" from 127.0.0.1:8192 - and both arrs raised
IndexerLongTermStatusCheck for 1337x. The Attention tile said "2" for two
days; nothing said WHY, and nothing could fix it, because the fault was two
layers below anything nuarr looked at.

The arrs' health checks report symptoms. This looks at the causes, in order:

    Prowlarr reachable?  ->  its proxies answering on their ports?  ->  if
    not: is the Docker engine up at all?  ->  if not: start Docker Desktop
    (a scheduled task in the interactive session, which is where it must
    run)  ->  if Docker is up but the container is not: `docker start` it
    ->  once the port answers: test the proxy and every indexer Prowlarr
    had marked down, so the arrs' warnings clear now rather than at their
    next scheduled look.

An indexer that keeps failing while the proxy is fine is a different matter -
a public tracker that changed its domain, went behind a new wall or died. It
cannot be fixed here, so after DISABLE_AFTER_DAYS of continuous failure it is
switched off in Prowlarr (the arrs stop warning, searches stop waiting on it)
and tested once a day; the day it answers again it is switched back on. Every
outage is remembered per indexer, so the card can say "down 4 times this
month" - the record that tells you which sources are worth keeping.

AUTO OR MANUAL, like every other correction system: in manual mode it finds
and names, and the buttons on the card do what auto would have done.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import socket
import subprocess
import time
import urllib.error
import urllib.request

from . import joblog
from .db import kv_get, kv_set

POLL_S = 300.0
KV_MODE = "nurse.mode"
KV_URL = "nurse.prowlarr_url"
KV_KEY = "nurse.prowlarr_key"
KV_STATE = "nurse.state"
PROWLARR_DEFAULT = "http://localhost:9696"
PROWLARR_CONFIG = r"C:\ProgramData\Prowlarr\config.xml"
DOCKER_PIPE = r"\\.\pipe\dockerDesktopLinuxEngine"
DOCKER_TASK = "Docker Desktop"          # scheduled task, interactive session
DISABLE_AFTER_DAYS = 3.0
SEARCH_FAILS = 3                        # this many real searches failed in a row = its search is broken
SEARCH_OFF_FAILS = 6                    # and at least this many, over DISABLE_AFTER_DAYS, before switching it off
SEARCH_PROBE_S = 3600.0                 # a broken one is tried with a real search this often
CF_RETRY_S = 86400.0                    # the Cloudflare proxy is offered to an indexer once a day
RETEST_EVERY_S = 86400.0
DOCKER_COOLDOWN_S = 3600.0              # one Docker start an hour, at most
CONTAINER_COOLDOWN_S = 1800.0
PORT_WAIT_S = 300.0                     # how long a started Docker gets
DOCKER_VERSION_FILE = r"C:\Program Files\Docker\Docker\resources\componentsVersion.json"
DOCKER_UPDATER_NAMES = ("docker desktop installer", "docker desktop updater")
FAST_POLL_S = 60.0                      # while Docker updates, and right after
CONFIRM_WAIT_S = 60.0                   # a hung engine must fail twice, this far apart

NO_WINDOW = 0x08000000
# 2026-11-16: Docker and its containers are NuSentry's (app/dockernurse.py
# there). nuarr reads its state, and holds its jobs when NuSentry asks for room
# (POST /api/nurse/room -> room()).
NUSENTRY_URL = "http://127.0.0.1:8790"
RELIEF_HOLD_S = 600.0                   # keep new jobs held this long after Docker answers
PRIORITY_EVERY_S = 2.0                  # standing idle sweep of nuarr's child processes - 2 s
                                        # since 2026-12-03: at 15 s most short ffmpeg runs lived out
                                        # their whole life at normal priority before a sweep saw them

STATE: dict = {"running": False, "at": 0.0, "checked": 0, "findings": [], "actions": [],
               "prowlarr": {}, "proxies": [], "docker": None, "indexers": {}, "stage": "",
               "containers": [], "load": {}}
# THE HOLD the job gate reads (gate.check_nurse): set while Docker is being
# given room, {"since", "until", "why", "idle"}; empty = no hold.
HOLD: dict = {}


# ------------------------------------------------------------ settings ----
def mode() -> str:
    return "manual" if str(kv_get(KV_MODE) or "auto") == "manual" else "auto"


def set_mode(m: str) -> None:
    kv_set(KV_MODE, "manual" if m == "manual" else "auto")


def prowlarr_url() -> str:
    return (kv_get(KV_URL) or PROWLARR_DEFAULT).rstrip("/")


def prowlarr_key() -> str:
    k = kv_get(KV_KEY) or ""
    if k:
        return k
    # A local Prowlarr keeps its key in its own config; read it rather than
    # asking a person to copy it across.
    try:
        m = re.search(r"<ApiKey>([^<]+)</ApiKey>", open(PROWLARR_CONFIG, encoding="utf-8").read())
        return m.group(1).strip() if m else ""
    except OSError:
        return ""


def set_prowlarr(url: str = "", key: str = "") -> None:
    if url is not None:
        kv_set(KV_URL, (url or "").strip().rstrip("/") or PROWLARR_DEFAULT)
    if key is not None:
        kv_set(KV_KEY, (key or "").strip())


def _memory() -> dict:
    try:
        return json.loads(kv_get(KV_STATE) or "{}") or {}
    except Exception:                                    # noqa: BLE001
        return {}


def _remember(d: dict) -> None:
    kv_set(KV_STATE, json.dumps(d))


# ------------------------------------------------------------- helpers ----
def _api(path: str, method: str = "GET", body=None, timeout: float = 30.0):
    req = urllib.request.Request(
        prowlarr_url() + "/api/v1" + path,
        data=(json.dumps(body).encode("utf-8") if body is not None else None),
        headers={"X-Api-Key": prowlarr_key(), "Content-Type": "application/json"}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8")) if raw else None


def _port_open(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _host_port(url: str) -> tuple[str, int]:
    m = re.match(r"https?://([^/:]+)(?::(\d+))?", url or "")
    if not m:
        return "", 0
    return m.group(1), int(m.group(2) or (443 if url.startswith("https") else 80))


def _local(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1", "host.docker.internal") or host == socket.gethostname().lower()


def docker_state(confirm: bool = False) -> str:
    """'up', 'wedged' or 'down'.

    NOT os.path.exists(pipe): a named pipe whose instances are all busy - the
    engine hung - reads as absent, which is how a wedged Docker showed up as
    "not running" for three days. The pipe being LISTED says Docker Desktop is
    there; the engine answering `docker version` says it works.

    confirm=True (the nurse's own check): a failed probe is repeated after
    CONFIRM_WAIT_S, and only two failures in a row read as 'wedged' - one slow
    answer while the host is busy is not worth killing every container for.
    Status pages call it without confirm so they never wait a minute."""
    st = _probe_docker()
    if st == "wedged" and confirm:
        time.sleep(CONFIRM_WAIT_S)
        st = _probe_docker()
    return st


def _probe_docker(timeout: float = 25.0) -> str:
    try:
        listed = os.path.basename(DOCKER_PIPE).lower() in {p.lower() for p in os.listdir("\\\\.\\pipe\\")}
    except OSError:
        listed = os.path.exists(DOCKER_PIPE)
    if not listed:
        return "down"
    rc, out = _run(["docker", "version", "--format", "{{.Server.Version}}"], timeout=timeout)
    return "up" if rc == 0 and out.strip() and "error" not in out.lower() else "wedged"


# ------------------------------------------------- nuarr's own load ----
# Erik's question, 2026-11-16: is nuarr itself starving Docker? These answer it
# with a number at every hang (kept in nurse.state "hangs") and act on it.
# The hypervisor runs the core scheduler (type 0x3), so host priorities do not
# reach Docker's Linux VM - but its Windows side (backend, the CLI pipe relay,
# where the 11-14 stalls sat) runs on the host and does gain from them.
def _nuarr_procs() -> list:
    import psutil
    try:
        return psutil.Process(os.getpid()).children(recursive=True)
    except Exception:                                    # noqa: BLE001
        return []

def set_priority(level: str) -> int:
    """'idle' (standing since 2026-12-03) or 'below' on every process nuarr
    started - ffmpeg, vship, the AI tools. nuarr's own process keeps normal
    priority so the web UI and the job loop stay quick.

    IDLE IS NOW THE STANDING LEVEL (Erik, 2026-12-03: the box "bogs down"
    once the queue runs its full counts). Idle class means Windows gives the
    processor to anything else the moment it asks - the most real-time way
    to step aside there is - and costs nothing while the box is quiet. The
    old worry, an idle job starved outright, is covered by Windows itself:
    the balance-set manager boosts any thread kept waiting ~4 s, so a job
    slows to a crawl under a flat-out box but never stops. Longer spikes are
    auto priority's to handle (it freezes jobs outright, then cuts lanes).
    Returns how many processes were changed."""
    import psutil
    want = psutil.IDLE_PRIORITY_CLASS if level == "idle" else psutil.BELOW_NORMAL_PRIORITY_CLASS
    n = 0
    for p in _nuarr_procs():
        try:
            if p.nice() == want:
                continue
            p.nice(want)
            n += 1
        except Exception:                                # noqa: BLE001
            pass
    return n


# BORN IDLE (2026-12-03). The sweep above only reaches a process that lives
# long enough to be seen: a VMAF search starts dozens of ffmpeg / FFVship runs
# of a few seconds each, and sampled live half of them were still at normal
# priority. So the heavy tools are STARTED at idle - one flag on
# CreateProcess, inherited by whatever they start in turn. Only these: the
# small control tools (nvidia-smi, powershell, git, the arr helpers) keep
# normal so the dashboard's own reads are never kept waiting.
_IDLE_EXES = {"ffmpeg.exe", "ffprobe.exe", "ffvship.exe", "vship.exe", "mkvmerge.exe",
              "mkvextract.exe", "mkvpropedit.exe", "dovi_tool.exe", "hdr10plus_tool.exe",
              "mediainfo.exe", "ab-av1.exe", "whisper.exe", "whisper-faster.exe",
              "faster-whisper-xxl.exe", "subtitleedit.exe", "tesseract.exe"}
_PRIO_BITS = 0x20 | 0x40 | 0x80 | 0x100 | 0x4000 | 0x8000
SPAWN_IDLE: dict = {"installed": False, "count": 0}


def _spawn_is_heavy(args) -> bool:
    try:
        if isinstance(args, (str, bytes)):
            a = args.decode() if isinstance(args, bytes) else args
            a = a.strip()
            first = a[1:a.index('"', 1)] if a.startswith('"') else a.split(" ", 1)[0]
            rest = a
        else:
            lst = [str(x) for x in args]
            first, rest = (lst[0] if lst else ""), " ".join(lst[1:4])
        name = os.path.basename(first).lower()
        if name and not name.endswith(".exe"):
            name += ".exe"
        if name in _IDLE_EXES:
            return True
        # nuarr's own worker scripts (submake / paddle / whisper workers)
        if name in ("nuarr.exe", "python.exe", "pythonw.exe") and "-m app." in rest:
            return True
    except Exception:                                    # noqa: BLE001
        pass
    return False


def install_spawn_priority() -> None:
    if os.name != "nt" or SPAWN_IDLE["installed"]:
        return
    orig = subprocess.Popen.__init__

    def _init(self, args, *a, **k):
        try:
            if not (int(k.get("creationflags") or 0) & _PRIO_BITS) and _spawn_is_heavy(args):
                k["creationflags"] = int(k.get("creationflags") or 0) | 0x40   # IDLE_PRIORITY_CLASS
                SPAWN_IDLE["count"] += 1
        except Exception:                                # noqa: BLE001
            pass
        # NO TEXT READER MAY DIE ON A BYTE (2026-12-05). text=True without
        # errors= decodes with the locale's cp1252 and strict errors; one byte
        # it has no character for (0x81, 0x9d - UTF-8 track titles from
        # ffprobe) killed the reader thread and the caller got empty output.
        # Hundreds of those tracebacks sat in server.out. The known callers now
        # say encoding="utf-8"; this catches any caller that does not.
        try:
            if not a and (k.get("text") or k.get("universal_newlines") or k.get("encoding")) \
                    and not k.get("errors"):
                k["errors"] = "replace"
        except Exception:                                # noqa: BLE001
            pass
        orig(self, args, *a, **k)

    subprocess.Popen.__init__ = _init
    SPAWN_IDLE["installed"] = True


async def priority_loop() -> None:
    """Standing rule: nuarr's worker processes run at idle priority, so Docker's
    Windows side, Plex, the arrs and the desktop win the CPU the moment they
    want it (below normal until 2026-12-03)."""
    install_spawn_priority()
    while True:
        try:
            await asyncio.to_thread(set_priority, "idle")
        except Exception:                                # noqa: BLE001
            pass
        await asyncio.sleep(PRIORITY_EVERY_S)


def hold_active() -> dict:
    if HOLD and time.time() < float(HOLD.get("until") or 0):
        return HOLD
    HOLD.clear()
    return {}


def _hold(why: str, secs: float, idle: bool) -> None:
    now = time.time()
    since = HOLD.get("since") or now
    HOLD.clear()
    HOLD.update(since=since, until=now + secs, why=why, idle=idle)
    set_priority("idle")


def _settle(secs: float = RELIEF_HOLD_S, why: str = "") -> None:
    """Docker answers again: keep new jobs back a few minutes, priorities back to below normal."""
    if HOLD:
        _hold(why or "Docker answers again - keeping new jobs back a few minutes while it settles", secs, False)


def room(on: bool, secs: float = 0.0, why: str = "") -> dict:
    """NuSentry's request (POST /api/nurse/room): on = Docker stopped answering
    on a busy machine, hold new jobs and run nuarr's workers at idle; off =
    Docker answers again (or was restarted), settle back after `secs`."""
    if on:
        _hold(why or "NuSentry asked for room for Docker", max(60.0, min(float(secs or 1800), 3600.0)), True)
        joblog.log(f"services nurse: NuSentry asked for room - {why or 'Docker is slow'}; new jobs held, workers at idle",
                   "warn", system="nurse")
    else:
        _settle(max(0.0, min(float(secs or RELIEF_HOLD_S), 3600.0)),
                f"{why} - keeping new jobs back a few minutes" if why else "")
        joblog.log(f"services nurse: NuSentry released the room ({why or 'Docker answers'})", "ok", system="nurse")
    return {"ok": True, "hold": dict(hold_active())}


def nusentry_docker() -> dict:
    """NuSentry's view of Docker (GET /api/docker), or {} when it does not answer."""
    try:
        with urllib.request.urlopen(f"{NUSENTRY_URL}/api/docker", timeout=8) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:                                    # noqa: BLE001
        return {}


def docker_up() -> bool:
    return docker_state() == "up"


def docker_version() -> str:
    """Docker Desktop's own version ('4.98.0.245422'), read from its install -
    it changes the moment an update lands, whether the engine runs or not."""
    try:
        d = json.load(open(DOCKER_VERSION_FILE, encoding="utf-8"))
        v = str(d.get("appVersion") or "")
        return f"{v}.{d['buildNumber']}" if v and d.get("buildNumber") else v
    except Exception:                                    # noqa: BLE001
        return ""


def docker_updating() -> bool:
    """Docker Desktop's installer/updater is running. 2026-11-12 07:43 it
    updated itself to 4.98: the engine pipe vanished, Byparr's port stayed
    bound by wslrelay but closed every connection, and 1337x failed until a
    person re-tested it. Restarting Docker in the middle of that would fight
    the installer."""
    try:
        import psutil
        for p in psutil.process_iter(["name"]):
            n = (p.info.get("name") or "").lower()
            if n.startswith(DOCKER_UPDATER_NAMES):
                return True
    except Exception:                                    # noqa: BLE001
        pass
    return False


def _http_answers(url: str, timeout: float = 8.0) -> bool:
    """A proxy is up when it ANSWERS, not when its port is open: wslrelay
    keeps a container's port bound while the engine behind it is gone."""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=timeout):
            return True
    except urllib.error.HTTPError:
        return True                                      # any HTTP reply is a live server
    except Exception:                                    # noqa: BLE001
        return False

def _run(args: list, timeout: float = 60.0) -> tuple[int, str]:
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                           creationflags=NO_WINDOW, encoding="utf-8", errors="replace")
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:                               # noqa: BLE001
        return 1, f"{type(e).__name__}: {e}"


def _container_for_port(port: int) -> tuple[str, str]:
    """(container name, status) publishing this host port, or ('', '')."""
    rc, out = _run(["docker", "ps", "-a", "--format", "{{.Names}}|{{.Status}}|{{.Ports}}"])
    if rc:
        return "", ""
    for line in out.splitlines():
        parts = line.split("|", 2)
        if len(parts) == 3 and re.search(rf":{port}->", parts[2]):
            return parts[0], parts[1]
    return "", ""

def _act(what: str, ok: bool = True) -> None:
    STATE["actions"] = ([{"at": time.time(), "what": what, "ok": ok}] + STATE["actions"])[:30]
    joblog.log(f"services nurse: {what}", "ok" if ok else "warn", system="nurse")


async def _notify(title: str, text: str) -> None:
    try:
        from . import pushover
        if pushover.configured() and pushover.enabled():
            await pushover.send(title, text, url=pushover._link() + "/settings#indexers", url_title="open nuarr")
    except Exception:                                    # noqa: BLE001
        pass


# ---------------------------------------------------------------- check ----
async def check(act: bool | None = None) -> dict:
    """One pass: look, and in auto mode put right what can be put right."""
    if STATE["running"]:
        return snapshot()
    STATE.update(running=True, stage="asking Prowlarr")
    act = (mode() == "auto") if act is None else act
    findings: list[dict] = []
    mem = _memory()
    mem.setdefault("indexers", {})
    mem.setdefault("cool", {})
    now = time.time()
    try:
        # 1. PROWLARR ITSELF
        try:
            st = await asyncio.to_thread(_api, "/system/status")
            health = await asyncio.to_thread(_api, "/health")
            STATE["prowlarr"] = {"ok": True, "version": st.get("version"), "url": prowlarr_url(),
                                 "health": [{"type": h.get("type"), "message": (h.get("message") or "")[:200]}
                                            for h in (health or [])]}
        except Exception as e:                           # noqa: BLE001
            STATE["prowlarr"] = {"ok": False, "error": f"{type(e).__name__}", "url": prowlarr_url(),
                                 "key": bool(prowlarr_key())}
            findings.append({"what": "Prowlarr does not answer", "detail": f"{prowlarr_url()} - {type(e).__name__}"
                             + ("" if prowlarr_key() else "; no API key - set it on the card"),
                             "fix": "", "level": "error"})
            return snapshot()
        # 2. THE PROXIES AND THEIR PORTS
        STATE["stage"] = "probing proxies"
        proxies = await asyncio.to_thread(_api, "/indexerproxy") or []
        prows = []
        down = []
        for p in proxies:
            host_url = next((f.get("value") for f in p.get("fields") or [] if f.get("name") == "host"), "") or ""
            host, port = _host_port(str(host_url))
            up = bool(host) and await asyncio.to_thread(_port_open, host, port)
            if up and str(host_url).startswith("http"):
                up = await asyncio.to_thread(_http_answers, str(host_url))
            row = {"name": p.get("name"), "impl": p.get("implementation"), "host": host_url, "up": up,
                   "local": _local(host), "port": port, "tags": list(p.get("tags") or [])}
            prows.append(row)
            if not up:
                down.append(row)
        STATE["proxies"] = prows
        # 3. WHY A PROXY IS DOWN, and the fix in order: Docker, then the container
        # 3-. DOCKER DESKTOP UPDATING ITSELF: hands off until the installer
        # is gone; then (step 4b) wait for the proxy and re-test what uses it.
        # A version change seen with no updater caught running (it finished
        # between two passes) counts the same.
        dk = mem.setdefault("docker", {})
        updating = await asyncio.to_thread(docker_updating)
        ver = await asyncio.to_thread(docker_version)
        if updating:
            dstate = "updating"
            if not dk.get("updating_since"):
                dk["updating_since"] = now
                dk["from"] = dk.get("version") or ver
                _remember(mem)
                _act(f"Docker Desktop is updating itself (from {dk['from'] or '?'}) - leaving it alone until it finishes")
            findings.append({"what": "Docker Desktop is updating itself",
                             "detail": f"since {time.strftime('%H:%M', time.localtime(float(dk['updating_since'])))}; "
                                       "its proxy and every Cloudflare-protected indexer are down until it is back - "
                                       "the nurse re-tests them when it is", "fix": "", "level": "info"})
        else:
            # 2026-11-16: Docker and its containers belong to NuSentry now
            # (app/dockernurse.py there). nuarr only reads the state - it is
            # the box's biggest load, the wrong judge of whether Docker hangs,
            # and while it was restarting nothing watched Docker at all.
            ns = await asyncio.to_thread(nusentry_docker)
            if ns:
                dstate = ns.get("state") or "unknown"
                if ns.get("running") and ns.get("stage"):
                    STATE["stage"] = "NuSentry: " + str(ns["stage"])
            else:
                dstate = await asyncio.to_thread(_probe_docker)
                findings.append({"what": "NuSentry is not answering",
                                 "detail": f"{NUSENTRY_URL} - nothing is watching Docker or its containers until it is back "
                                           f"(Docker reads {dstate} from here)", "fix": "", "level": "warn"})
        if ver and not dk.get("version"):
            dk["version"] = ver
        post_update = (not updating and dstate == "up" and bool(ver)
                       and (bool(dk.get("updating_since")) or ver != dk.get("version")))
        STATE["docker"] = dstate == "up"
        STATE["docker_state"] = dstate
        STATE["docker_version"] = ver
        # A PROXY THAT CAME BACK since the last pass (NuSentry fixed Docker or
        # the container, or it recovered by itself) - re-test what was down.
        was_down = set(mem.get("proxies_down") or [])
        now_down = {r["name"] for r in down}
        fixed_proxy = bool(was_down - now_down) and not updating
        mem["proxies_down"] = sorted(now_down)
        for row in down:
            if updating:
                break
            why = {"wedged": "Docker's engine is not answering", "down": "Docker Desktop is not running",
                   "updating": "Docker Desktop is updating"}.get(dstate, "its container is not answering")
            findings.append({"what": f"proxy {row['name']} is not answering",
                             "detail": f"{row['host']} - {why}; NuSentry repairs Docker and its containers "
                                       "(NuSentry > Settings > Docker), and the indexers are re-tested here once it answers",
                             "fix": "", "level": "error"})
        proxies_fine = not [r for r in STATE["proxies"] if not r["up"]] or fixed_proxy
        # 4. THE INDEXERS PROWLARR HAS MARKED DOWN
        STATE["stage"] = "reading indexer status"
        idx = await asyncio.to_thread(_api, "/indexer") or []
        by_id = {i["id"]: i for i in idx}
        status = await asyncio.to_thread(_api, "/indexerstatus") or []
        failing = {}
        for s in status:
            i = by_id.get(s.get("indexerId"))
            if not i:
                continue
            since = _ts(s.get("initialFailure")) or _ts(s.get("mostRecentFailure")) or now
            failing[i["name"]] = {"id": i["id"], "since": since, "till": s.get("disabledTill") or ""}
        # the memory: outages begin and end here
        for name, r in failing.items():
            m = mem["indexers"].setdefault(name, {"outages": 0, "down_s": 0.0, "first_seen": now})
            if not m.get("down_since"):
                m["down_since"] = r["since"]
                m["outages"] = int(m.get("outages") or 0) + 1
        for name, m in mem["indexers"].items():
            if m.get("down_since") and name not in failing and not m.get("off_by_nurse"):
                m["down_s"] = float(m.get("down_s") or 0) + max(0.0, now - float(m["down_since"]))
                m["last_ok"] = now
                m["down_since"] = 0
        # 4b. AFTER A DOCKER UPDATE: wait for the local proxies to answer,
        # then test every indexer that goes through them - in Prowlarr (the
        # ones it marked down) and on the arrs (all of them, so marks the arrs
        # took during the outage clear now, not hours later).
        if post_update:
            await _after_docker_update(mem, dk, ver, prows, idx, failing)
        # 5. AFTER A PROXY FIX, TEST WHAT WAS DOWN so the arrs clear now
        if fixed_proxy and failing:
            STATE["stage"] = "re-testing indexers"
            back = []
            for name, r in failing.items():
                ok = await asyncio.to_thread(_test_indexer, by_id[r["id"]])
                if ok:
                    back.append(name)
            if back:
                _act(f"after the proxy came back, {len(back)} indexer(s) answered again: {', '.join(back)}")
                await _retest_arrs(back)
                for name in back:
                    failing.pop(name, None)
        # 5a. DO ITS SEARCHES WORK, whatever its test says - see _check_searches
        broken = STATE.get("search_broken") or {}
        if proxies_fine and not updating:
            try:
                broken = await _check_searches(mem, idx, act)
            except Exception as e:                       # noqa: BLE001
                joblog.log(f"services nurse: could not read how searches went: {type(e).__name__}", "warn", system="nurse")
            STATE["search_broken"] = broken
        # 5b. STALE MARKS ON THE ARRS. Prowlarr may have cleared an indexer
        # (the proxy was fixed by a person, or came back by itself) while
        # Sonarr and Radarr still hold "unavailable for more than 6 hours"
        # until their own next look. Ask them to test it now.
        if proxies_fine and act:
            try:
                from . import arrhealth
                stale = set()
                for row in arrhealth.STATE.get("arrs") or []:
                    for h in row.get("health") or []:
                        if "Indexer" in str(h.get("type") or ""):
                            for n in re.findall(r"([^,:]+?)\s*\(Prowlarr\)", h.get("message") or ""):
                                n = n.strip()
                                if n and n not in failing and n not in broken:
                                    stale.add(n)
                if stale:
                    STATE["stage"] = "clearing stale marks on the arrs"
                    await _retest_arrs(sorted(stale))
                    _act(f"asked the arrs to re-test {', '.join(sorted(stale))} - Prowlarr no longer has them down")
            except Exception:                            # noqa: BLE001
                pass
        # 6. AN INDEXER THAT KEEPS FAILING WHILE THE PROXY IS FINE
        if proxies_fine:
            for name, r in failing.items():
                days = (now - r["since"]) / 86400
                m = mem["indexers"][name]
                if days >= DISABLE_AFTER_DAYS:
                    f = {"what": f"indexer {name} has failed for {days:.1f} days with the proxy fine",
                         "detail": "a tracker that moved, went behind a new wall or died - nothing here can fix it",
                         "fix": "switch it off in Prowlarr and test it daily", "level": "warn"}
                    findings.append(f)
                    if act and not m.get("off_by_nurse"):
                        if await asyncio.to_thread(_enable, by_id[r["id"]], False):
                            m["off_by_nurse"] = now
                            m["last_test"] = now
                            f["fixed"] = True
                            _act(f"switched {name} off in Prowlarr after {days:.1f} days of failure; it is tested daily and comes back by itself")
                            await _notify("nuarr switched an indexer off",
                                          f"<b>{name}</b> failed for {days:.1f} days while the proxy was fine. Off in Prowlarr; tested daily.")
                else:
                    findings.append({"what": f"indexer {name} is failing ({days * 24:.0f} h so far)",
                                     "detail": f"Prowlarr retries it until {r['till'][:16].replace('T', ' ')}; switched off by the nurse after {DISABLE_AFTER_DAYS:g} days",
                                     "fix": "", "level": "info"})
            for name, b in list(broken.items()):
                if name in failing:
                    continue                             # already counted above
                days = (now - float(b["since"])) / 86400
                m = mem["indexers"][name]
                f = {"what": f"indexer {name}: {b['why']}", "level": "info", "fix": "",
                     "detail": f"{b['fails']} searches in a row failed over {days * 24:.0f} h; "
                               f"searched again every hour, switched off after {DISABLE_AFTER_DAYS:g} days"}
                findings.append(f)
                if days >= DISABLE_AFTER_DAYS and b["fails"] >= SEARCH_OFF_FAILS:
                    f.update(level="warn", fix="switch it off in Prowlarr and search it daily")
                    i = next((x for x in idx if x["name"] == name), None)
                    if act and i and await asyncio.to_thread(_enable, i, False):
                        i["enable"] = False
                        m.update(off_by_nurse=now, last_test=now, off_why="search", search_query=b["query"])
                        f["fixed"] = True
                        broken.pop(name, None)
                        _act(f"switched {name} off in Prowlarr: no search has worked for {days:.1f} days; "
                             "it is searched daily and comes back by itself")
                        await _notify("nuarr switched an indexer off",
                                      f"<b>{name}</b>: no search has worked for {days:.1f} days. Off in Prowlarr; tried daily.")
        # 7. THE ONES THE NURSE SWITCHED OFF: a test a day, back on when it passes
        for name, m in mem["indexers"].items():
            if not m.get("off_by_nurse"):
                continue
            i = next((x for x in idx if x["name"] == name), None)
            if i is None:
                m["off_by_nurse"] = 0
                continue
            if i.get("enable"):
                m["off_by_nurse"] = 0            # a person switched it back on
                continue
            if now - float(m.get("last_test") or 0) >= RETEST_EVERY_S:
                m["last_test"] = now
                STATE["stage"] = f"daily test of {name}"
                good = await asyncio.to_thread(_test_indexer, i)
                by_search = m.get("off_why") == "search"
                if good and by_search:
                    # its test always passed; only a search says anything, and
                    # Prowlarr searches an indexer only while it is on
                    good = (await asyncio.to_thread(_enable, i, True)
                            and await asyncio.to_thread(_probe_search, i, m.get("search_query") or ""))
                    if not good:
                        await asyncio.to_thread(_enable, i, False)
                if good:
                    if by_search or await asyncio.to_thread(_enable, i, True):
                        m["off_by_nurse"] = 0
                        m.pop("off_why", None)
                        m["down_s"] = float(m.get("down_s") or 0) + max(0.0, now - float(m.get("down_since") or now))
                        m["down_since"] = 0
                        m["last_ok"] = now
                        _act(f"{name} answers again - switched back on in Prowlarr")
                        await _notify("nuarr switched an indexer back on", f"<b>{name}</b> answered its daily test.")
                        continue
            findings.append({"what": f"indexer {name} is switched off by the nurse", "detail":
                             f"since {time.strftime('%Y-%m-%d', time.localtime(float(m['off_by_nurse'])))} · tested daily",
                             "fix": "", "level": "info", "off": True, "name": name})
        STATE["indexers"] = mem["indexers"]
        _remember(mem)
        if fixed_proxy:
            await _notify("nuarr fixed the indexer proxy",
                          "\n".join(f"{f['what']} - {f['fix']}" for f in findings if f.get("fixed")) or "the proxy answers again")
    except Exception as e:                               # noqa: BLE001
        findings.append({"what": "the nurse could not finish", "detail": f"{type(e).__name__}: {e}"[:200], "fix": "", "level": "warn"})
        joblog.log(f"services nurse: {type(e).__name__}: {e}", "warn", system="nurse")
    finally:
        STATE.update(running=False, at=time.time(), checked=STATE["checked"] + 1, findings=findings, stage="")
    return snapshot()


async def _after_docker_update(mem: dict, dk: dict, ver: str, prows: list, idx: list, failing: dict) -> None:
    frm = dk.get("from") or dk.get("version") or "?"
    local = [r for r in prows if r.get("local") and str(r.get("host") or "").startswith("http")]
    answering = []
    for r in local:
        t0 = time.time()
        while time.time() - t0 < PORT_WAIT_S:
            STATE["stage"] = f"Docker updated - waiting for {r['name']} ({int(time.time() - t0)}s)"
            if await asyncio.to_thread(_http_answers, str(r["host"])):
                answering.append(r)
                r["up"] = True
                break
            await asyncio.sleep(10)
    if local and not answering:
        _act(f"Docker Desktop updated {frm} -> {ver}, but "
             f"{', '.join(r['name'] for r in local)} did not answer within {int(PORT_WAIT_S / 60)} minutes", ok=False)
        return                                           # stays pending: tried again next pass
    tags = {t for r in answering for t in r.get("tags") or []}
    users = [i for i in idx if i.get("enable") and (not tags or tags & set(i.get("tags") or []))]
    STATE["stage"] = "Docker updated - re-testing indexers"
    back, still = [], []
    for i in users:
        if i["name"] not in failing:
            continue
        if await asyncio.to_thread(_test_indexer, i):
            back.append(i["name"])
            failing.pop(i["name"], None)
        else:
            still.append(i["name"])
    if users:
        await _retest_arrs([i["name"] for i in users])
    dk.update(version=ver, updating_since=0, last_update={"at": time.time(), "from": frm, "to": ver})
    dk.pop("from", None)
    _remember(mem)
    _act(f"Docker Desktop updated {frm} -> {ver}; "
         + (", ".join(r["name"] for r in answering) + " answers; " if answering else "")
         + f"re-tested {len(users)} indexer(s) on the arrs"
         + (f"; back in Prowlarr: {', '.join(back)}" if back else "")
         + (f"; still failing: {', '.join(still)}" if still else ""), ok=not still)


async def _wait_port(host: str, port: int, limit: float = PORT_WAIT_S) -> bool:
    t0 = time.time()
    while time.time() - t0 < limit:
        STATE["stage"] = f"waiting for {host}:{port} ({int(time.time() - t0)}s)"
        if await asyncio.to_thread(_port_open, host, port):
            return True
        await asyncio.sleep(10)
    return False


def _ts(s) -> float:
    if not s:
        return 0.0
    try:
        from datetime import datetime, timezone
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
    except Exception:                                    # noqa: BLE001
        return 0.0


def _test_indexer(i: dict) -> bool:
    try:
        _api("/indexer/test", "POST", i, timeout=120)
        return True
    except Exception:                                    # noqa: BLE001
        return False


# ---- THE SEARCH, NOT THE TEST (2026-12-18) -----------------------------------
# "Indexers unavailable for more than 6 hours: TorrentDownload" came back every
# half hour, each time after nuarr logged "working again". Prowlarr's Test asks
# a tracker for its latest releases, and that page answered; every real SEARCH
# was refused by Cloudflare - 12 of 12 in a day, with 15 of 15 feed reads fine.
# So an indexer is judged by what its searches did, from Prowlarr's own history.
def _search_streak(i: dict) -> dict:
    """The searches that failed in a row, newest first, up to the last one that worked."""
    recs = (_api("/history?page=1&pageSize=40&sortKey=date&sortDirection=descending"
                 f"&indexerIds={int(i['id'])}&eventType=2") or {}).get("records") or []
    bad = []
    for r in recs:
        if r.get("successful"):
            break
        bad.append(r)
    return {"fails": len(bad), "since": _ts(bad[-1].get("date")) if bad else 0.0,
            "last": _ts(bad[0].get("date")) if bad else 0.0,
            "query": next((str((r.get("data") or {}).get("query") or "") for r in bad
                           if (r.get("data") or {}).get("query")), "")}


def _cloudflare_blocked() -> set:
    """Names of indexers Prowlarr's log says Cloudflare turned away in the last day."""
    out = set()
    for x in (_api("/log?page=1&pageSize=200&sortKey=time&sortDirection=descending&level=error") or {}).get("records") or []:
        if time.time() - _ts(x.get("time")) > 86400:
            break
        m = re.search(r"cloudflare[^\[]*\[([^\]]+)\]", x.get("message") or "", re.I)
        if m:
            out.add(m.group(1).strip())
    return out


def _probe_search(i: dict, query: str):
    """One real search. True / False from Prowlarr's record of it; None when it made none."""
    import urllib.parse
    t0 = time.time() - 2
    q = query or "the"
    try:
        _api("/search?" + urllib.parse.urlencode({"query": q, "indexerIds": int(i["id"]), "type": "search"}), timeout=150)
    except Exception:                                    # noqa: BLE001
        pass
    recs = (_api("/history?page=1&pageSize=5&sortKey=date&sortDirection=descending"
                 f"&indexerIds={int(i['id'])}&eventType=2") or {}).get("records") or []
    for r in recs:
        if _ts(r.get("date")) >= t0 and str((r.get("data") or {}).get("query") or "") == q:
            return bool(r.get("successful"))
    return None


def _set_tags(i: dict, tags: list) -> bool:
    try:
        _api(f"/indexer/{i['id']}?forceSave=true", "PUT", dict(i, tags=sorted(set(tags))), timeout=120)
        return True
    except Exception as e:                               # noqa: BLE001
        joblog.log(f"services nurse: could not change the tags of {i.get('name')}: {type(e).__name__}", "warn", system="nurse")
        return False


async def _check_searches(mem: dict, idx: list, act: bool) -> dict:
    """Which enabled indexers refuse every search, and what can be done about
    it. -> {name: {fails, since, why}} for the ones still broken afterwards."""
    STATE["stage"] = "reading how searches went"
    now = time.time()
    broken: dict = {}
    for i in idx:
        if not i.get("enable"):
            continue
        m = mem["indexers"].setdefault(i["name"], {"outages": 0, "down_s": 0.0, "first_seen": now})
        s = await asyncio.to_thread(_search_streak, i)
        if s["fails"] < SEARCH_FAILS or now - s["last"] > 3 * 86400:
            m.pop("search_since", None)
            m.pop("search_why", None)
            continue
        # the history read is 40 long: the start of a longer streak is remembered
        m["search_since"] = min(float(m.get("search_since") or s["since"]), s["since"])
        broken[i["name"]] = {**s, "since": m["search_since"], "why": m.get("search_why") or ""}
    if not broken:
        return broken
    cf = await asyncio.to_thread(_cloudflare_blocked)
    proxy = next((p for p in STATE.get("proxies") or [] if p.get("up") and p.get("tags")
                  and "flaresolverr" in str(p.get("impl") or "").lower()), None)
    for i in idx:
        b = broken.get(i["name"])
        if not b:
            continue
        m = mem["indexers"][i["name"]]
        blocked = i["name"] in cf
        routed = bool(proxy and set(proxy["tags"]) & set(i.get("tags") or []))
        b["why"] = m["search_why"] = ("Cloudflare refuses its searches" if blocked else "every search fails")
        if not act:
            continue
        if blocked and proxy and not routed and now - float(m.get("cf_tried") or 0) >= CF_RETRY_S:
            # NOT SENT THROUGH THE PROXY AT ALL: tag it, search once, and take
            # the tag off again if that changed nothing.
            STATE["stage"] = f"sending {i['name']} through {proxy['name']}"
            m["cf_tried"] = m["search_tried"] = time.time()
            old = list(i.get("tags") or [])
            if await asyncio.to_thread(_set_tags, i, old + list(proxy["tags"])):
                ok = await asyncio.to_thread(_probe_search, i, b["query"])
                if ok:
                    i["tags"] = sorted(set(old + list(proxy["tags"])))
                    m["proxied_by_nurse"] = time.time()
                    b["fixed"] = True
                    _act(f"{i['name']}: Cloudflare was refusing its searches - now sent through {proxy['name']}, and a real search answers")
                else:
                    put_back = await asyncio.to_thread(_set_tags, i, old)
                    _act(f"{i['name']}: tried through {proxy['name']}, its search "
                         + ("still fails" if ok is False else "could not be tested")
                         + (" - put back as it was" if put_back else " - and the tag could not be taken off again"), ok=False)
        elif now - float(m.get("search_tried") or 0) >= SEARCH_PROBE_S:
            STATE["stage"] = f"searching {i['name']}"
            m["search_tried"] = time.time()
            if await asyncio.to_thread(_probe_search, i, b["query"]):
                b["fixed"] = True
                _act(f"{i['name']} answers searches again")
        if b.get("fixed"):
            m.pop("search_since", None)
            m.pop("search_why", None)
    back = [n for n, b in broken.items() if b.get("fixed")]
    if back:
        await _retest_arrs(back)
    return {n: b for n, b in broken.items() if not b.get("fixed")}


def why_down(name: str) -> str:
    """What is known about an indexer an arr complains of, for the Attention panel."""
    b = (STATE.get("search_broken") or {}).get(name)
    if not b:
        return ""
    if mode() != "auto":
        return f"{b['why']} ({b['fails']} in a row). The services nurse is on manual, so nothing is being done about it."
    m = (STATE.get("indexers") or {}).get(name) or {}
    nxt = max(0, int((float(m.get("search_tried") or 0) + SEARCH_PROBE_S - time.time()) / 60))
    off = max(0.0, DISABLE_AFTER_DAYS - (time.time() - float(b["since"])) / 86400)
    return (f"{b['why']} ({b['fails']} in a row). nuarr searches it again in about {nxt} min, and "
            f"switches it off if it stays this way for {off:.1f} more days.")


def _enable(i: dict, on: bool) -> bool:
    try:
        body = dict(i, enable=bool(on))
        _api(f"/indexer/{i['id']}", "PUT", body, timeout=60)
        return True
    except Exception as e:                               # noqa: BLE001
        joblog.log(f"services nurse: could not set {i.get('name')} {'on' if on else 'off'}: {type(e).__name__}", "warn", system="nurse")
        return False


async def _retest_arrs(names: list) -> None:
    """Ask Sonarr and Radarr to test their copies of these indexers, so their
    own 'unavailable' marks clear now instead of at the next RSS pass."""
    from . import arrqueue as q
    from .config import SETTINGS
    want = {n.lower() for n in names}
    for a in SETTINGS.arrs:
        if not a.enabled or a.kind not in ("sonarr", "radarr"):
            continue
        try:
            for i in await asyncio.to_thread(q._call, a, "/api/v3/indexer", "GET", None, 30) or []:
                base = re.sub(r"\s*\(prowlarr\)\s*$", "", i.get("name") or "", flags=re.I).lower()
                if base in want:
                    try:
                        await asyncio.to_thread(q._call, a, "/api/v3/indexer/test", "POST", i, 120)
                    except Exception:                    # noqa: BLE001
                        pass
            await asyncio.to_thread(q._call, a, "/api/v3/command", "POST", {"name": "CheckHealth"}, 30)
        except Exception:                                # noqa: BLE001
            pass


def indexer_set(name: str, on: bool) -> dict:
    """The card's own switch: on or off in Prowlarr, and the nurse's note."""
    idx = _api("/indexer") or []
    i = next((x for x in idx if x["name"] == name), None)
    if not i:
        return {"ok": False, "why": "no such indexer"}
    ok = _enable(i, on)
    mem = _memory()
    m = mem.setdefault("indexers", {}).setdefault(name, {})
    m["off_by_nurse"] = 0 if on else time.time()
    m["last_test"] = time.time()
    _remember(mem)
    _act(f"{name} switched {'on' if on else 'off'} in Prowlarr by hand")
    return {"ok": ok}


def snapshot() -> dict:
    d = {k: STATE[k] for k in ("running", "at", "checked", "findings", "actions", "prowlarr", "proxies", "docker", "stage")}
    d["mode"] = mode()
    d["docker_state"] = STATE.get("docker_state") or ""
    d["docker_version"] = STATE.get("docker_version") or ""
    d["docker_last_update"] = (_memory().get("docker") or {}).get("last_update")
    d["hold"] = dict(hold_active())
    d["docker_by"] = NUSENTRY_URL + "/settings#docker"
    d["prowlarr_url"] = prowlarr_url()
    d["has_key"] = bool(prowlarr_key())
    d["key_from_config"] = not (kv_get(KV_KEY) or "") and bool(prowlarr_key())
    d["indexers"] = STATE.get("indexers") or _memory().get("indexers") or {}
    d["open"] = len([f for f in STATE["findings"] if f.get("level") in ("error", "warn") and not f.get("fixed")])
    d["disable_after_days"] = DISABLE_AFTER_DAYS
    d["poll_s"] = POLL_S
    return d


async def watch() -> None:
    from . import schedules
    schedules.register(
        "svcnurse", "Services nurse", "Integrations", POLL_S,
        what="Looks below the arrs' health warnings: is Prowlarr up, do its proxies answer, is Docker "
             "running - and starts what is stopped. Switches off an indexer that has failed for days "
             "with the proxy fine, tests it daily and switches it back on.")
    await asyncio.sleep(60)
    while True:
        try:
            schedules.beat("svcnurse")
            r = await check()
            schedules.REG["svcnurse"]["last_result"] = (f"{r['open']} open" if r["open"] else "all up")
        except Exception as e:                           # noqa: BLE001
            joblog.log(f"services nurse: {type(e).__name__}: {e}", "warn", system="nurse")
        # a minute at a time while Docker updates (or its re-test is still
        # pending), so the indexers come back within a minute of Docker
        dk = (_memory().get("docker") or {})
        await asyncio.sleep(FAST_POLL_S if (STATE.get("docker_state") == "updating" or dk.get("updating_since"))
                            else POLL_S)


# ------------------------------------------------- the indexers page ----
# MANAGING AND TRACKING, on one page. Prowlarr knows each indexer's totals
# since it was added; nuarr keeps a snapshot of them once a day, so the page
# can say what each one did THIS WEEK - the figure that tells a dead source
# from a quiet one - and the nurse's outage record sits beside it.
SNAP_KEEP_DAYS = 35


def _snap_daily(stats: list) -> None:
    mem = _memory()
    day = time.strftime("%Y-%m-%d")
    daily = mem.setdefault("daily", {})
    if day in daily:
        return
    daily[day] = {s["indexerName"]: [int(s.get("numberOfQueries") or 0), int(s.get("numberOfGrabs") or 0),
                                     int(s.get("numberOfFailedQueries") or 0), int(s.get("numberOfFailedGrabs") or 0)]
                  for s in stats or []}
    for d in sorted(daily)[:-SNAP_KEEP_DAYS]:
        daily.pop(d, None)
    _remember(mem)


def _since(daily: dict, name: str, cur: list, days: int):
    """What an indexer did over the last `days`, from the oldest snapshot in
    range - None until a snapshot that old exists."""
    cut = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * 86400))
    old = [d for d in sorted(daily) if d <= cut]
    base = daily[old[-1]].get(name) if old else None
    if base is None:
        return None
    return [max(0, c - b) for c, b in zip(cur, base)]


def indexers_view() -> dict:
    """Every Prowlarr indexer with its status, totals, recent activity and record."""
    idx = _api("/indexer") or []
    status = {s["indexerId"]: s for s in (_api("/indexerstatus") or [])}
    stats = {s["indexerId"]: s for s in ((_api("/indexerstats") or {}).get("indexers") or [])}
    tags = {t["id"]: t["label"] for t in (_api("/tag") or [])}
    apps = _api("/applications") or []
    try:
        _snap_daily(list(stats.values()))
    except Exception:                                    # noqa: BLE001
        pass
    mem = _memory()
    daily = mem.get("daily") or {}
    rec = mem.get("indexers") or {}
    rows = []
    for i in sorted(idx, key=lambda x: (x.get("priority") or 25, x["name"].lower())):
        st = stats.get(i["id"]) or {}
        cur = [int(st.get("numberOfQueries") or 0), int(st.get("numberOfGrabs") or 0),
               int(st.get("numberOfFailedQueries") or 0), int(st.get("numberOfFailedGrabs") or 0)]
        s = status.get(i["id"]) or {}
        itags = [tags.get(t, str(t)) for t in i.get("tags") or []]
        to = [a["name"] for a in apps if not a.get("tags") or set(a["tags"]) & set(i.get("tags") or [])]
        m = rec.get(i["name"]) or {}
        rows.append({
            "id": i["id"], "name": i["name"], "enabled": bool(i.get("enable")), "protocol": i.get("protocol"),
            "privacy": i.get("privacy"), "priority": i.get("priority"), "tags": itags, "to": to,
            "proxy": "cloudflare" in [t.lower() for t in itags],
            "down": bool(s), "down_since": _ts(s.get("initialFailure")) if s else 0,
            "retry_at": _ts(s.get("disabledTill")) if s else 0,
            "queries": cur[0], "grabs": cur[1], "failed_q": cur[2], "failed_g": cur[3],
            "avg_ms": int(st.get("averageResponseTime") or 0),
            "week": _since(daily, i["name"], cur, 7), "month": _since(daily, i["name"], cur, 30),
            "outages": int(m.get("outages") or 0), "down_h": round(float(m.get("down_s") or 0) / 3600, 1),
            "off_by_nurse": float(m.get("off_by_nurse") or 0),
        })
    return {"indexers": rows, "apps": [{"name": a["name"], "sync": a.get("syncLevel"),
                                         "tags": [tags.get(t, str(t)) for t in a.get("tags") or []]} for a in apps],
            "tracked_since": min(daily) if daily else "", "url": prowlarr_url()}


def indexer_test(name: str) -> dict:
    idx = _api("/indexer") or []
    i = next((x for x in idx if x["name"] == name), None)
    if not i:
        return {"ok": False, "why": "no such indexer"}
    t0 = time.time()
    try:
        _api("/indexer/test", "POST", i, timeout=120)
        ok, why = True, ""
    except urllib.error.HTTPError as e:
        ok = False
        try:
            why = (json.loads(e.read().decode("utf-8")) or [{}])[0].get("errorMessage", "")[:200]
        except Exception:                                # noqa: BLE001
            why = f"HTTP {e.code}"
    except Exception as e:                               # noqa: BLE001
        ok, why = False, f"{type(e).__name__}"
    _act(f"tested {name}: {'answers' if ok else 'failed - ' + why}", ok=ok)
    return {"ok": ok, "why": why, "secs": round(time.time() - t0, 1)}


def sync_apps() -> dict:
    """Push Prowlarr's indexers to Sonarr and Radarr now."""
    try:
        _api("/command", "POST", {"name": "ApplicationIndexerSync"})
        _act("asked Prowlarr to sync its indexers to the arrs")
        return {"ok": True}
    except Exception as e:                               # noqa: BLE001
        return {"ok": False, "why": f"{type(e).__name__}"}


def containers() -> list:
    rc, out = _run(["docker", "ps", "-a", "--format", "{{.Names}}|{{.Status}}|{{.Ports}}|{{.Image}}"])
    if rc:
        return []
    rows = []
    for line in out.splitlines():
        p = line.split("|", 3)
        if len(p) == 4:
            rows.append({"name": p[0], "status": p[1], "up": p[1].startswith("Up"),
                         "ports": ", ".join(sorted(set(re.findall(r":(\d+)->", p[2])))), "image": p[3]})
    return rows


def container_op(name: str, op: str) -> dict:
    if op not in ("start", "restart", "stop"):
        return {"ok": False, "why": "start, restart or stop"}
    if name not in {c["name"] for c in containers()}:
        return {"ok": False, "why": "no such container"}
    rc, out = _run(["docker", op, name], timeout=120)
    _act(f"docker {op} {name}" + ("" if not rc else f" failed: {out.strip()[:120]}"), ok=not rc)
    return {"ok": not rc, "why": out.strip()[:200] if rc else ""}
