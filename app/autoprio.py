"""Auto priority: the low priority tier follows what the REST of the machine wants.

The disk side of nuarr already does this - a job steps aside on the spindle
somebody else is reading and comes back when they are done. This is the same
idea for the processor, the graphics card and memory: measure what everything
that is NOT nuarr is using, and pick how much nuarr runs at once from that.

WHAT IS MEASURED (only what is not nuarr's own):
  cpu   every process outside nuarr's tree, added up one by one, as a share
        of all threads, averaged over the last 30 s
  gpu   the busiest engine (NVENC, NVDEC, CUDA, 3D) summed over every process
        outside nuarr's tree, from Windows' per-process GPU counters, averaged
        over the last 30 s. Ollama is left out: it is the model nuarr itself
        asks (the Qwen-VL reader), and counting it would have nuarr slowing
        down for its own work.
  ram   memory still available on the box, in percent

WHAT IT PICKS - the strictest tier any one of them asks for:
            other cpu   other gpu   ram free
  half        >= 35 %     >= 25 %    < 20 %
  two         >= 55 %     >= 50 %    < 16 %
  one         >= 75 %     >= 75 %    < 13 %

  The processor marks were 20/40/60 until 2026-12-03. Sonarr's own bursts
  (RSS sync, refresh) reach about 28 % of this 20-thread box, and with a Plex
  transcode on top about 45 %, so the queue kept dropping a tier for work
  that leaves most of the box free. Erik asked for Sonarr not to throttle it.

HOW IT MOVES - quick to give way, slow to take back, like the disk yield:
  tighter  as soon as the stricter tier has been asked for 15 s running; it
           goes straight there, however many tiers that is
  looser   one tier at a time, and only after 3 minutes in which every input
           stayed under 80 % of the mark that holds the current tier - so a
           load sitting right on a mark does not flap the queue

A tier narrows what STARTS, and since 2026-12-05 it also freezes the newest
running jobs over its cap until the count matches (jobs._cap_targets; a job is
held at most 30 minutes). Frozen jobs keep their slot and take over, oldest
first, as the active ones finish.

NOT SEEN: load inside the Hyper-V machines (the host's counters do not carry
it), and video memory per process (the driver does not report it here).
"""
from __future__ import annotations

import asyncio
import time

from .db import kv_get, kv_set

KEY = "gate.low_auto"
TICK_S = 5.0
WINDOW_S = 30.0
TIGHTEN_S = 15.0
RELAX_S = 180.0
RELAX_BAND = 0.8
ORDER = ["", "half", "two", "one"]                # loosest to strictest
#            cpu other, gpu other, ram free below
# RAM, 2026-12-10: Erik sees the box bog down at or near 55 of 64 GB used
# (about 14 % free), and the old marks (10 / 6 / 3 % free) only began there.
# Now Half under 20 % free (51 GB used), Two under 16 % (53.5 GB), One under
# 13 % (55.4 GB) - the strictest tier is in force by the point it bogs.
MARKS = {"half": (35.0, 25.0, 20.0), "two": (55.0, 50.0, 16.0), "one": (75.0, 75.0, 13.0)}
# MEMORY MARKS FOLLOW THE BOX (Erik, 2026-12-14). The percentages above were
# tuned on 64 GB, where 20 / 16 / 13 % free is 12.8 / 10.2 / 8.3 GB. What
# bogs a machine is running out of an amount of memory, not a share of it, so
# each mark is the smaller of its percentage and that amount: a 16 GB box
# keeps the percentages (3.2 / 2.6 / 2.1 GB), a 128 GB box keeps the amounts
# (10 / 8 / 6.5 % free). hwwatch calls retune() when the memory changes.
RAM_MARKS = {"half": (20.0, 12.8), "two": (16.0, 10.2), "one": (13.0, 8.3)}   # % free, GB free
RAM_TOTAL_GB = 0.0


def retune(total_gb: float | None = None) -> str:
    """Set the memory column of MARKS for this much memory. Returns a line."""
    global RAM_TOTAL_GB
    if not total_gb:
        try:
            import psutil
            total_gb = psutil.virtual_memory().total / 2 ** 30
        except Exception:                                        # noqa: BLE001
            return ""
    RAM_TOTAL_GB = float(total_gb)
    bits = []
    for t, (pct, gb) in RAM_MARKS.items():
        v = round(min(pct, gb / RAM_TOTAL_GB * 100.0), 1)
        c, g, _r = MARKS[t]
        MARKS[t] = (c, g, v)
        bits.append(f"{NAMES_SHORT[t]} under {v:g} % ({v * RAM_TOTAL_GB / 100:.1f} GB)")
    return f"memory marks for {RAM_TOTAL_GB:.0f} GB: " + ", ".join(bits)


NAMES_SHORT = {"half": "Half", "two": "Two", "one": "One"}
retune()
NAMES = {"": "Normal", "half": "Half", "two": "Two", "one": "One"}
_SKIP_GPU = ("ollama", "llama-server")

STATE: dict = {"on": False, "tier": "", "want": "", "why": "", "cause": "",
               "cpu": 0.0, "gpu": 0.0, "ram_free": 100.0, "gpu_seen": True,
               "tighten_since": 0.0, "relax_since": 0.0, "relax_in": 0, "at": 0.0,
               "changed_at": 0.0, "calm": False,
               # who is behind the figure now, and who the last step-down was for
               "who": "", "held_by": "", "held_at": 0.0}
_WHO: dict = {"gpu": []}

# REAL-TIME FREEZE (Erik, 2026-12-03). The tiers above move slowly on
# purpose (30 s averages, 15 s to tighten, 3 min to relax) and only stop new
# jobs. On top of them, every tick looks at the figures as they are NOW and
# asks jobs._freeze_for_others to freeze running jobs:
#   level 2 (all)          outside processor or graphics card at the "one" mark
#   level 1 (newest half)  outside graphics card at the "two" mark, or
#                          outside processor at the "two" mark with the box
#                          itself at 90 %+ (with nuarr at idle priority,
#                          busy-but-not-full costs the others nothing)
# Up at once; back down after FREEZE_CALM_S under RELAX_BAND of the mark.
FREEZE_CALM_S = 10.0
FREEZE_CAP_S = 300.0
FREEZE: dict = {"level": 0, "why": "", "since": 0.0, "calm_since": 0.0}
_GPU_RING: list = []                              # (at, percent)
_PNAME: dict = {}


def enabled() -> bool:
    return str(kv_get(KEY) or "0") == "1"


def set_enabled(on: bool) -> None:
    kv_set(KEY, "1" if on else "0")
    STATE.update(on=bool(on), tighten_since=0.0, relax_since=0.0, relax_in=0)
    if on:
        # PRESSING AUTO ASKS FOR AUTO'S ANSWER NOW, not for the tier that was
        # in force to be walked back three minutes a step: it starts at what
        # the figures of the last half minute ask for.
        from . import gate
        STATE["tier"] = STATE.get("want") or ""
        gate.set_low_tier(STATE["tier"])


def _pname(pid: int) -> str:
    n = _PNAME.get(pid)
    if n is None:
        try:
            import psutil
            n = psutil.Process(pid).name().lower()
        except Exception:                                        # noqa: BLE001
            n = ""
        if len(_PNAME) > 2000:
            _PNAME.clear()
        _PNAME[pid] = n
    return n


def _gpu_other(latest: dict) -> tuple[float, bool]:
    """(busiest engine among everything outside nuarr's tree, was it measurable)."""
    from . import system
    own = {int(p.get("pid") or 0) for p in ((latest.get("nuarr") or {}).get("proc_list") or [])}
    by = system.gpu_by_pid()
    if system._PDH.get("dead"):
        # No per-process counters: the card's figure is somebody else's only
        # while nuarr has no work on it at all - the header chip's own rule.
        # nuarr's own encodes count as work on the card too: they are child
        # processes with a GPU on their command line, not engines in this
        # process, and leaving them out read the whole card - nuarr's own
        # four encodes - as somebody else's 100 % (2026-12-03).
        g = latest.get("gpu") or {}
        try:
            busy = any((w.get("n") or 0) > 0 for w in system._gpu_work() if w.get("device") == "gpu") \
                or any(p.get("gpu") and not p.get("self")
                       for p in ((latest.get("nuarr") or {}).get("proc_list") or []))
        except Exception:                                        # noqa: BLE001
            busy = True
        if busy:
            return 0.0, False
        return max(float(g.get("gpu_pct") or 0), float(g.get("encoder_pct") or 0),
                   float(g.get("decoder_pct") or 0)), True
    eng: dict = {}
    names: dict = {}
    for pid, d in by.items():
        if pid in own or _pname(pid).startswith(_SKIP_GPU):
            continue
        if d:
            names[_pname(pid) or f"pid {pid}"] = names.get(_pname(pid) or f"pid {pid}", 0.0) \
                + max(float(v) for v in d.values())
    _WHO["gpu"] = [(k, round(v, 1)) for k, v in
                   sorted(names.items(), key=lambda kv: -kv[1])[:3] if v >= 2.0]
    for pid, d in by.items():
        if pid in own or _pname(pid).startswith(_SKIP_GPU):
            continue
        for lab, v in d.items():
            eng[lab] = eng.get(lab, 0.0) + float(v)
    return min(100.0, max(eng.values(), default=0.0)), True


def measure() -> dict:
    """The three figures the choice is made from."""
    from . import system
    now = time.time()
    rows = [r for r in system._HIST[-int(WINDOW_S) - 5:] if now - float(r.get("at") or 0) <= WINDOW_S]
    # Outside processes summed one by one (system.EXT_CPU) - "the box minus
    # nuarr" charged nuarr's own short-lived tools to other programs. The
    # subtraction stays only for rows from before the first per-process pass.
    cpu = (sum((r["cpu_ext"] if r.get("cpu_ext") is not None
                else max(0.0, r["cpu_all"] - r["cpu"])) for r in rows) / len(rows)) if rows else 0.0
    ram_free = 100.0 - ((sum(r["ram_all_pct"] for r in rows) / len(rows)) if rows else 0.0)
    g, seen = _gpu_other(system._LATEST or {})
    _GPU_RING.append((now, g))
    while _GPU_RING and now - _GPU_RING[0][0] > WINDOW_S:
        _GPU_RING.pop(0)
    gpu = sum(v for _, v in _GPU_RING) / len(_GPU_RING)
    return {"cpu": round(cpu, 1), "gpu": round(gpu, 1), "ram_free": round(ram_free, 1), "gpu_seen": seen}


def _short(name: str) -> str:
    n = str(name or "?")
    return n[:-4] if n.lower().endswith(".exe") else n


def who(cause: str) -> str:
    """The programs behind a figure, biggest first - 'Sonarr.Console 28 %,
    Plex Transcoder 17 %'. '' when nothing stands out or it is not known."""
    try:
        from . import system
        if cause == "processor":
            return ", ".join(f"{_short(k)} {v:.0f} %" for k, v in (system.EXT_CPU.get("top") or []))
        if cause == "graphics card":
            return ", ".join(f"{_short(k)} {v:.0f} %" for k, v in _WHO["gpu"])
        if cause == "memory":
            # Hyper-V machines count too: their memory is in no process
            # (system.vm_memory), and they are usually the biggest holders.
            rows = [(_short(k), v) for k, v in (system.EXT_CPU.get("top_ram") or [])]
            try:
                rows += [(f"VM {k}", v) for k, v in system.vm_memory()]
            except Exception:                                    # noqa: BLE001
                pass
            return ", ".join(f"{k} {v / 1024:.1f} GB"
                             for k, v in sorted(rows, key=lambda kv: -kv[1])[:3])
    except Exception:                                            # noqa: BLE001
        pass
    return ""


def tier_for(m: dict, band: float = 1.0) -> tuple[str, str, str]:
    """(tier, cause, sentence) these figures ask for. band < 1 lowers every
    mark - used on the way back, so leaving a tier takes a clear margin."""
    for t in ("one", "two", "half"):
        c, g, r = MARKS[t]
        if m["cpu"] >= c * band:
            return t, "processor", f"other programs are using {m['cpu']:.0f} % of the processor"
        if m["gpu"] >= g * band:
            return t, "graphics card", f"other programs are using {m['gpu']:.0f} % of the graphics card"
        if m["ram_free"] < r / band:
            return t, "memory", f"only {m['ram_free']:.0f} % of memory is free"
    return "", "", "nothing else is asking for the machine"


def step(m: dict, now: float | None = None) -> str | None:
    """One decision. Returns the new tier when it changes, else None. Pure
    apart from STATE, so it can be run against made-up figures."""
    now = time.time() if now is None else now
    cur = STATE["tier"]
    want, cause, why = tier_for(m)
    STATE.update(want=want, cause=cause, why=why, at=now, who=who(cause) if cause else "", **m)
    ci, wi = ORDER.index(cur), ORDER.index(want)
    if wi > ci:                                   # asked to give way
        STATE["calm"] = False
        STATE["relax_since"] = 0.0
        STATE["relax_in"] = 0
        if not STATE["tighten_since"]:
            STATE["tighten_since"] = now
        if now - STATE["tighten_since"] >= TIGHTEN_S:
            STATE.update(tier=want, tighten_since=0.0, changed_at=now,
                         held_by=why + (f" ({STATE['who']})" if STATE["who"] else ""),
                         held_at=now)
            return want
        return None
    STATE["tighten_since"] = 0.0
    if ci == 0:
        STATE["calm"] = False
        STATE["relax_since"] = 0.0
        STATE["relax_in"] = 0
        return None
    # may it take a tier back? only with every input clear of the current mark
    calm = ORDER.index(tier_for(m, RELAX_BAND)[0]) < ci
    STATE["calm"] = calm
    if not calm:
        STATE["relax_since"] = 0.0
        STATE["relax_in"] = int(RELAX_S)
        return None
    if not STATE["relax_since"]:
        STATE["relax_since"] = now
    STATE["relax_in"] = max(0, int(RELAX_S - (now - STATE["relax_since"])))
    if now - STATE["relax_since"] >= RELAX_S:
        new = ORDER[ci - 1]
        STATE.update(tier=new, relax_since=0.0, changed_at=now, relax_in=0)
        if not new:
            STATE.update(held_by="", held_at=0.0)
        return new
    return None


def _freeze_level(band: float) -> tuple[int, str, str]:
    from . import system
    now = time.time()
    ext = system.EXT_CPU
    cpu = float(ext.get("pct") or 0.0) if now - float(ext.get("at") or 0) < 15 else 0.0
    box = float((system._LATEST or {}).get("cpu_pct") or 0.0)
    gpu = float(_GPU_RING[-1][1]) if _GPU_RING else 0.0
    seen = bool(STATE.get("gpu_seen"))
    c = f"other programs are using {cpu:.0f} % of the processor"
    g = f"other programs are using {gpu:.0f} % of the graphics card"
    if cpu >= MARKS["one"][0] * band:
        return 2, c, "processor"
    if seen and gpu >= MARKS["one"][1] * band:
        return 2, g, "graphics card"
    if seen and gpu >= MARKS["two"][1] * band:
        return 1, g, "graphics card"
    if cpu >= MARKS["two"][0] * band and box >= 90.0 * band:
        return 1, c + f" and the machine is at {box:.0f} %", "processor"
    return 0, "", ""


def freeze_tick(now: float | None = None) -> None:
    now = now or time.time()
    if not STATE.get("on"):
        FREEZE.update(level=0, why="", since=0.0, calm_since=0.0)
        return
    want, why, cause = _freeze_level(1.0)
    cur = int(FREEZE["level"])
    if want and want >= cur:
        w = who(cause)
        FREEZE.update(level=want, why=why + (f" ({w})" if w else ""), calm_since=0.0,
                      since=FREEZE["since"] or now)
        return
    hold = _freeze_level(RELAX_BAND)[0]
    if hold >= cur:
        FREEZE["calm_since"] = 0.0
        return
    if not FREEZE["calm_since"]:
        FREEZE["calm_since"] = now
        return
    if now - FREEZE["calm_since"] >= FREEZE_CALM_S:
        new = max(want, hold)
        FREEZE.update(level=new, calm_since=0.0, since=FREEZE["since"] if new else 0.0,
                      why=FREEZE["why"] if new else "")


def _instant() -> dict:
    """The figures as they are this second - what the real-time freeze reads."""
    try:
        from . import system
        now = time.time()
        ext = system.EXT_CPU
        return {"cpu": round(float(ext.get("pct") or 0.0)
                             if now - float(ext.get("at") or 0) < 15 else 0.0, 1),
                "box": round(float((system._LATEST or {}).get("cpu_pct") or 0.0), 1),
                "gpu": round(float(_GPU_RING[-1][1]) if _GPU_RING else 0.0, 1)}
    except Exception:                                            # noqa: BLE001
        return {"cpu": 0.0, "box": 0.0, "gpu": 0.0}


def status() -> dict:
    ts = float(STATE.get("tighten_since") or 0.0)
    return {k: STATE[k] for k in ("on", "tier", "want", "why", "cause", "cpu", "gpu",
                                  "ram_free", "gpu_seen", "relax_in", "at",
                                  "who", "held_by", "held_at", "calm")} | {
        "marks": MARKS, "relax_s": RELAX_S, "tighten_s": TIGHTEN_S,
        "relax_band": RELAX_BAND, "now": _instant(),
        "tighten_in": max(0, int(TIGHTEN_S - (time.time() - ts))) if ts else None,
        "freeze": dict(FREEZE), "freeze_cap_s": FREEZE_CAP_S}


async def watch() -> None:
    from . import gate, joblog
    # after a restart with auto on: carry on from the tier that was in force
    STATE["on"] = enabled()
    if STATE["on"]:
        STATE["tier"] = gate.low_tier()
    await asyncio.sleep(20)                       # let the sampler fill its ring
    while True:
        try:
            on = enabled()
            STATE["on"] = on
            m = await asyncio.to_thread(measure)
            was = int(FREEZE["level"])
            freeze_tick()
            if int(FREEZE["level"]) != was:
                joblog.log((f"auto priority: freezing {'all running jobs' if FREEZE['level'] >= 2 else 'the newest half of the running jobs'}"
                            f" - {FREEZE['why']}") if FREEZE["level"] else
                           "auto priority: other programs have calmed down - frozen jobs run again", "info")
            if on:
                before = STATE["tier"]
                new = step(m)
                if new is not None:
                    gate.set_low_tier(new)
                    joblog.log(f"auto priority: {NAMES[before]} -> {NAMES[new]} - {STATE['why']}"
                               + (f" ({STATE['who']})" if STATE["who"] else "")
                               if ORDER.index(new) > ORDER.index(before) else
                               f"auto priority: {NAMES[before]} -> {NAMES[new]} - the machine has been "
                               f"quiet for {int(RELAX_S // 60)} minutes", "info")
                elif gate.low_tier() != STATE["tier"]:
                    gate.set_low_tier(STATE["tier"])      # somebody moved it underneath
            else:
                want, cause, why = tier_for(m)
                STATE.update(want=want, cause=cause, why=why, at=time.time(),
                             who=who(cause) if cause else "", **m)
        except Exception:                                        # noqa: BLE001
            pass
        await asyncio.sleep(TICK_S)
