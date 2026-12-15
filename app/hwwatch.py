r"""What nuarr runs on - every device and program it depends on, watched for change.

WHY (Erik, 2026-12-14). nuarr sizes itself from the machine it is on: worker
counts from threads, disks and the card (boxspec), memory marks from the
amount of memory (autoprio.retune, selftune.retune_ram), encoders from what
actually opens (encoders.probe), Whisper's device from what CTranslate2 sees.
Each of those answers is worked out once and cached, which is right while
nothing changes and wrong the day something does - a RAM upgrade, a new card,
a newer ffmpeg, Sonarr updating itself, a download client moved to another
machine. "Make it dynamic to whatever system it is on ... check if changed
whenever nuarr restarts ... a soft poll to check if anything changes for all
devices that nuarr depends on, then if there is change a hard poll on the
device or software so the system uses it correctly."

TWO LEVELS.

  soft   a fingerprint per item that costs next to nothing: a registry value,
         psutil totals, one nvidia-smi line, an exe's size and date, one
         version call to each service. At start (so a change made while nuarr
         was down is seen on the first pass) and every SOFT_S after.
  hard   only for an item whose fingerprint moved: the real check for that
         thing (encode test bars through every encoder family, `ffmpeg
         -version`, the service's health list, ...) and then the re-sizing
         that depends on it - forget the cached answers, re-read the box,
         re-set the marks - so the next job is planned for the machine as it
         now is. Logged as one line per change.

Fingerprints live in kv (KV_FP), so they survive restarts: that is what makes
"the RAM went from 64 to 128 GB while I was off" a change and not a first look.
A service that does not answer is NOT a change - the downloader watch and the
services nurse deal with outages; this only compares what was answered.
The first pass on a new install writes the baseline without acting on it.
"""
from __future__ import annotations

import asyncio
import json
import os
import platform
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from .db import kv_get, kv_set

SOFT_S = 600.0
FIRST_S = 45.0
KV_FP = "hwwatch.fp"
KV_EVENTS = "hwwatch.events"
EVENTS_KEEP = 60
NO_WINDOW = 0x08000000

STATE: dict = {"at": 0.0, "running": False, "last": "", "took_s": 0.0, "passes": 0}
_LOCK = threading.Lock()


# ------------------------------------------------------------- readers --

def _run(args: list, timeout: float = 20.0) -> str:
    try:
        from .config import hidden_si
        p = subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout, creationflags=NO_WINDOW,
                           startupinfo=hidden_si())
        return (p.stdout or "") + (p.stderr or "")
    except Exception:                                            # noqa: BLE001
        return ""


def _http_json(url: str, headers: dict | None = None, timeout: float = 10.0):
    req = urllib.request.Request(url, headers={"Accept": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        t = r.read().decode("utf-8", "replace")
    try:
        return json.loads(t)
    except ValueError:
        return t.strip()


def _file_sig(path: str) -> dict:
    try:
        st = os.stat(path)
        return {"path": path, "size": st.st_size, "date": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime))}
    except OSError:
        return {}


_GPU_Q = {"at": 0.0, "rows": []}


def _gpus() -> list:
    """[{name, vram_gb, driver}] - one nvidia-smi per pass, shared by two items."""
    if time.time() - _GPU_Q["at"] < 30 and _GPU_Q["rows"]:
        return _GPU_Q["rows"]
    rows = []
    out = _run(["nvidia-smi", "--query-gpu=name,memory.total,driver_version",
                "--format=csv,noheader,nounits"])
    for line in out.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) >= 3 and p[1].replace(".", "").isdigit():
            rows.append({"name": p[0], "vram_gb": round(float(p[1]) / 1024, 1), "driver": p[2]})
    _GPU_Q.update(at=time.time(), rows=rows)
    return rows


def _cpu_name() -> str:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as k:
            return str(winreg.QueryValueEx(k, "ProcessorNameString")[0]).strip()
    except Exception:                                            # noqa: BLE001
        return platform.processor() or ""


# Each soft() returns a small dict (the fingerprint), or None when the thing
# could not be asked this time (no change is drawn from a None).

def _soft_cpu():
    import psutil
    return {"name": _cpu_name(), "threads": int(psutil.cpu_count(True) or 0),
            "cores": int(psutil.cpu_count(False) or 0)}


def _soft_memory():
    import psutil
    return {"gb": round(psutil.virtual_memory().total / 2 ** 30)}


def _soft_gpu():
    g = _gpus()
    return {"cards": [{"name": x["name"], "vram_gb": x["vram_gb"]} for x in g]}


def _soft_driver():
    g = _gpus()
    return {"driver": g[0]["driver"]} if g else {"driver": ""}


def _soft_disks():
    import psutil
    from . import scanner
    roots = scanner.media_roots() or {}
    if not roots:
        return None                       # not walked yet - ask again next pass
    out = {}
    for label, path in sorted(roots.items()):
        try:
            out[label] = round(psutil.disk_usage(path).total / 1e12, 1)
        except OSError:
            out[label] = None
    return {"disks": out, "count": len(out)}


def _soft_os():
    return {"windows": platform.version(), "release": platform.release()}


def _ffmpeg_path() -> str:
    from . import jobs
    return jobs._ffmpeg_exe()


def _soft_ffmpeg():
    return _file_sig(_ffmpeg_path()) or None


def _mkv_path() -> str:
    try:
        from . import toolsupd
        p = os.path.join(toolsupd.MKV_DIR, "mkvmerge.exe")
        if os.path.exists(p):
            return p
    except Exception:                                            # noqa: BLE001
        pass
    for p in (r"C:\Program Files\MKVToolNix\mkvmerge.exe",
              r"C:\Program Files (x86)\MKVToolNix\mkvmerge.exe"):
        if os.path.exists(p):
            return p
    return ""


def _soft_mkv():
    p = _mkv_path()
    return _file_sig(p) if p else None


def _soft_ollama():
    from . import qwenvl
    v = _http_json(qwenvl.OLLAMA.rstrip("/") + "/api/version", timeout=5)
    return {"version": v.get("version") if isinstance(v, dict) else ""}


PY_LIBS = ("faster-whisper", "ctranslate2", "torch", "paddleocr", "paddlepaddle-gpu",
           "paddlepaddle", "onnxruntime-gpu", "onnxruntime", "psutil")


def _soft_pylibs():
    from importlib import metadata
    out = {}
    for n in PY_LIBS:
        try:
            out[n] = metadata.version(n)
        except Exception:                                        # noqa: BLE001
            pass
    return out


def _arrs():
    from .config import SETTINGS
    return [a for a in SETTINGS.arrs if a.enabled and a.kind in ("sonarr", "radarr") and a.api_key]


def _arr_status(a) -> dict:
    v = _http_json(a.url.rstrip("/") + "/api/v3/system/status", {"X-Api-Key": a.api_key})
    return {"version": v.get("version", "")} if isinstance(v, dict) else None


def _soft_prowlarr():
    from . import svcnurse
    url, key = svcnurse.prowlarr_url(), svcnurse.prowlarr_key()
    if not url or not key:
        return None
    v = _http_json(url.rstrip("/") + "/api/v1/system/status", {"X-Api-Key": key})
    return {"version": v.get("version", "")} if isinstance(v, dict) else None


def _soft_plex():
    from .config import SETTINGS
    if not (SETTINGS.plex_url and SETTINGS.plex_token):
        return None
    v = _http_json(SETTINGS.plex_url.rstrip("/") + "/identity", {"X-Plex-Token": SETTINGS.plex_token})
    mc = v.get("MediaContainer", {}) if isinstance(v, dict) else {}
    return {"version": mc.get("version", "")} if mc else None


def _client_version(c: dict) -> str:
    from . import arrqueue
    try:
        if c["impl"] == "Sabnzbd":
            return str(arrqueue._Sab(c)._get(mode="version").get("version") or "")
        if c["impl"] == "QBittorrent":
            u = arrqueue._url(c) + "/api/v2/app/version"
            with urllib.request.urlopen(u, timeout=10) as r:
                return r.read().decode().strip()
    except Exception:                                            # noqa: BLE001
        return ""
    return ""


def _soft_downloaders():
    from . import arrqueue
    arrs = _arrs()
    if not arrs:
        return None
    cl = arrqueue._clients(arrs)
    if not cl:
        return None
    out = []
    for c in sorted(cl, key=lambda c: (c["impl"], str(c["host"]), str(c["port"]))):
        out.append({"client": c["impl"], "at": f"{c['host']}:{c['port']}",
                    "categories": sorted(c["cats"]), "version": _client_version(c)})
    return {"clients": out}


# -------------------------------------------------------- hard + apply --
# Each hard() does the real check for that thing and puts right whatever
# nuarr had worked out from the old answer. Returns (detail, [what was done]).

def _hard_box(_new) -> tuple[dict, list]:
    from . import boxspec
    s = boxspec.spec(refresh=True)
    done = [f"box re-read: {boxspec.sentence()}, budget {s.get('budget')} cores"]
    return {"spec": {k: s.get(k) for k in ("threads", "cores", "ram_gb", "gpu", "vram_gb", "spindles", "budget")}}, done


def _hard_memory(new) -> tuple[dict, list]:
    from . import autoprio, selftune
    d, done = _hard_box(new)
    gb = float(d["spec"].get("ram_gb") or new.get("gb") or 0)
    done.append(autoprio.retune(gb))
    done.append(selftune.retune_ram(gb))
    return d, [x for x in done if x]


def _hard_gpu(new) -> tuple[dict, list]:
    from . import encoders
    done = []
    try:
        from . import ffmpeg_update
        ffmpeg_update._forget_gpu_caches()
        done.append("cached GPU answers dropped")
    except Exception:                                            # noqa: BLE001
        pass
    encoders._DEVICES.clear()
    try:
        from . import audiolang
        audiolang._CUDA_N.update(n=None, why="")
        audiolang._PROBE.clear()
        done.append("Whisper device check reset")
    except Exception:                                            # noqa: BLE001
        pass
    p = encoders.probe(force=True)
    ok = [encoders.FAMILIES[f]["label"] for f, v in p.items() if v.get("ok")]
    done.append("encoders re-tested: " + (", ".join(ok) or "none work"))
    d, more = _hard_box(new)
    d["encoders"] = {f: bool(v.get("ok")) for f, v in p.items()}
    return d, done + more


def _hard_ffmpeg(new) -> tuple[dict, list]:
    from . import encoders
    first = (_run([_ffmpeg_path(), "-hide_banner", "-version"]).splitlines() or [""])[0]
    encoders._AAC.update(at=0.0, name="", why="")
    p = encoders.probe(force=True)
    ok = [encoders.FAMILIES[f]["label"] for f, v in p.items() if v.get("ok")]
    return ({"version": first[:120], "encoders": {f: bool(v.get("ok")) for f, v in p.items()}},
            [first[:80], "encoders re-tested: " + (", ".join(ok) or "none work"), "AAC encoder re-read"])


def _hard_mkv(new) -> tuple[dict, list]:
    out = _run([_mkv_path(), "--version"]).strip().splitlines()
    return {"version": (out or [""])[0][:100]}, [(out or ["mkvmerge did not answer"])[0][:80]]


def _hard_pylibs(new) -> tuple[dict, list]:
    try:
        from . import audiolang
        audiolang._CUDA_N.update(n=None, why="")
        audiolang._PROBE.clear()
        n, why = audiolang._cuda_devices()
        return {"cuda_devices": n}, [f"Whisper sees {n} CUDA device(s)" + (f" ({why})" if why else "")]
    except Exception as e:                                       # noqa: BLE001
        return {}, [f"Whisper check failed: {type(e).__name__}"]


def _hard_arr(a):
    def h(new):
        hl = _http_json(a.url.rstrip("/") + "/api/v3/health", {"X-Api-Key": a.api_key}, timeout=30)
        msgs = [x.get("message", "")[:90] for x in hl] if isinstance(hl, list) else []
        return {"health": msgs}, [f"{len(msgs)} health warning(s)" + (": " + msgs[0] if msgs else "")]
    return h


def _hard_prowlarr(new):
    from . import svcnurse
    url, key = svcnurse.prowlarr_url(), svcnurse.prowlarr_key()
    hl = _http_json(url.rstrip("/") + "/api/v1/health", {"X-Api-Key": key}, timeout=30)
    msgs = [x.get("message", "")[:90] for x in hl] if isinstance(hl, list) else []
    return {"health": msgs}, [f"{len(msgs)} health warning(s)" + (": " + msgs[0] if msgs else "")]


def _hard_downloaders(new):
    from . import dlwatch
    r = dlwatch._pass()
    return {}, ["downloader watch re-read the clients: " + str(r or "ok")[:100]]


def _hard_none(new):
    return {}, []


def _items() -> list:
    """(key, group, name, soft, hard). Rebuilt each pass so arrs added or
    removed in settings are picked up."""
    it = [
        ("cpu", "Hardware", "Processor", _soft_cpu, _hard_box),
        ("memory", "Hardware", "Memory", _soft_memory, _hard_memory),
        ("gpu", "Hardware", "Graphics card", _soft_gpu, _hard_gpu),
        ("driver", "Hardware", "NVIDIA driver", _soft_driver, _hard_gpu),
        ("disks", "Hardware", "Library disks", _soft_disks, _hard_box),
        ("os", "Hardware", "Windows", _soft_os, _hard_none),
        ("ffmpeg", "Tools", "ffmpeg", _soft_ffmpeg, _hard_ffmpeg),
        ("mkv", "Tools", "MKVToolNix", _soft_mkv, _hard_mkv),
        ("ollama", "Tools", "Ollama", _soft_ollama, _hard_none),
        ("pylibs", "Tools", "Whisper / OCR libraries", _soft_pylibs, _hard_pylibs),
    ]
    for a in _arrs():
        it.append((f"arr:{a.name}", "Services", a.name, (lambda a=a: _arr_status(a)), _hard_arr(a)))
    it += [
        ("prowlarr", "Services", "Prowlarr", _soft_prowlarr, _hard_prowlarr),
        ("plex", "Services", "Plex", _soft_plex, _hard_none),
        ("downloaders", "Services", "Download clients", _soft_downloaders, _hard_downloaders),
    ]
    return it


# ----------------------------------------------------------------- pass --

def _fp() -> dict:
    try:
        return json.loads(kv_get(KV_FP) or "{}")
    except ValueError:
        return {}


def events() -> list:
    try:
        return json.loads(kv_get(KV_EVENTS) or "[]")
    except ValueError:
        return []


def _event(e: dict) -> None:
    ev = events()
    ev.insert(0, e)
    kv_set(KV_EVENTS, json.dumps(ev[:EVENTS_KEEP]))


def _short(sig) -> str:
    if not isinstance(sig, dict):
        return str(sig)
    if "cards" in sig:
        return ", ".join(f"{c['name']} {c['vram_gb']:g} GB" for c in sig["cards"]) or "no card"
    if "clients" in sig:
        return ", ".join(f"{c['client']} {c['version'] or '?'} at {c['at']}" for c in sig["clients"])
    if "disks" in sig:
        return f"{sig['count']} disks, " + ", ".join(f"{k} {v} TB" for k, v in sig["disks"].items())
    if "gb" in sig:
        return f"{sig['gb']} GB"
    if "threads" in sig:
        return f"{sig['name']}, {sig['threads']} threads"
    if "version" in sig and len(sig) == 1:
        return sig["version"] or "?"
    if "driver" in sig:
        return sig["driver"] or "none"
    if "path" in sig:
        return f"{os.path.basename(sig['path'])} {sig['size'] / 1e6:.0f} MB, {sig['date']}"
    return ", ".join(f"{k} {v}" for k, v in sig.items())


def _diff(old, new) -> str:
    if isinstance(old, dict) and isinstance(new, dict) and "cards" not in new and "clients" not in new \
            and "disks" not in new:
        ch = [f"{k} {old.get(k)} -> {new.get(k)}" for k in sorted(set(old) | set(new))
              if old.get(k) != new.get(k)]
        if ch:
            return "; ".join(ch)
    return f"{_short(old)} -> {_short(new)}"


def run_pass(hard_all: bool = False) -> dict:
    """One soft pass over everything; a hard check for whatever moved."""
    from . import joblog
    if not _LOCK.acquire(blocking=False):
        return {"busy": True}
    t0 = time.time()
    STATE["running"] = True
    changed = []
    try:
        fp = _fp()
        first = not fp
        hard_done: set = set()
        for key, group, name, soft, hard in _items():
            row = fp.get(key) or {}
            try:
                new = soft()
            except Exception as e:                               # noqa: BLE001
                row.update(group=group, name=name, answer=False,
                           error=f"{type(e).__name__}: {e}"[:120], checked=t0)
                fp[key] = row
                continue
            if new is None:
                row.update(group=group, name=name, answer=False, error="not answering", checked=t0)
                fp[key] = row
                continue
            old = row.get("sig")
            row.update(group=group, name=name, answer=True, error="", checked=t0, now=_short(new))
            moved = old is not None and old != new
            if moved or (hard_all and not first):
                why = _diff(old, new) if moved else "hard check asked for"
                # Two items that share a hard check (card and driver) run it once.
                hk = getattr(hard, "__name__", key) + (key if hard.__name__ in ("h",) else "")
                detail, done = {}, []
                if hard is _hard_none:
                    pass
                elif hk not in hard_done:
                    try:
                        detail, done = hard(new)
                    except Exception as e:                       # noqa: BLE001
                        done = [f"hard check failed: {type(e).__name__}: {e}"[:140]]
                    hard_done.add(hk)
                else:
                    done = ["handled with the item above"]
                row.update(hard=detail, hard_at=time.time(), done=done)
                if moved:
                    row["changed"] = t0
                    row["was"] = _short(old)
                    changed.append(name)
                    _event({"at": t0, "key": key, "name": name, "what": why, "done": done})
                    joblog.log(f"what nuarr runs on: {name} changed - {why}. "
                               + "; ".join(done), "info")
            if old is None:
                row["first"] = t0
            row["sig"] = new
            fp[key] = row
        if first:
            joblog.log("what nuarr runs on: baseline recorded for " + str(len(fp)) + " items", "info")
        kv_set(KV_FP, json.dumps(fp))
        STATE.update(at=t0, took_s=round(time.time() - t0, 1), passes=STATE["passes"] + 1,
                     last=("changed: " + ", ".join(changed)) if changed else
                     ("baseline recorded" if first else "nothing changed"))
        return {"changed": changed, "first": first}
    finally:
        STATE["running"] = False
        _LOCK.release()


async def watch() -> None:
    from . import schedules
    schedules.register(
        "hwwatch", "What nuarr runs on", "System", SOFT_S,
        what="A cheap look at every device and program nuarr depends on - processor, memory, card, "
             "driver, library disks, ffmpeg, MKVToolNix, Ollama, the Whisper/OCR libraries, the arrs, "
             "Prowlarr, Plex and the download clients. Anything that changed (also while nuarr was off) "
             "gets a full check and nuarr re-sizes itself for it.")
    await asyncio.sleep(FIRST_S)
    while True:
        try:
            r = await asyncio.to_thread(run_pass)
            schedules.beat("hwwatch", STATE.get("last") or "")
        except Exception:                                        # noqa: BLE001
            pass
        await asyncio.sleep(SOFT_S)


def snapshot() -> dict:
    fp = _fp()
    rows = []
    for key, r in fp.items():
        rows.append({"key": key, "group": r.get("group", ""), "name": r.get("name", key),
                     "now": r.get("now", ""), "answer": r.get("answer", False),
                     "error": r.get("error", ""), "checked": r.get("checked", 0),
                     "changed": r.get("changed", 0), "was": r.get("was", ""),
                     "done": r.get("done", []), "hard_at": r.get("hard_at", 0)})
    order = {"Hardware": 0, "Tools": 1, "Services": 2}
    rows.sort(key=lambda x: (order.get(x["group"], 9)))
    return {"state": dict(STATE), "rows": rows, "events": events()[:15], "soft_s": SOFT_S}
