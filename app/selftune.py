r"""nuarr - the self-tuner: tries its own settings and keeps what measures better.

ERIK, 2026-12-02: "with AI I heard there is a thing called RSI - can nuarr be
made to do the same". Recursive self-improvement, the bounded kind: nuarr
already learns per file (the VMAF search, the subtitle tools per show, the
group scorecard) but the numbers that decide how much runs at once were
picked by hand once. This measures them.

ONE SETTING AT A TIME, IN ROUNDS. For the setting under test it takes the
present value and one step either side (inside hard bounds), and in each of
ROUNDS rounds runs every candidate for a measured window, in a shuffled order
so time of day cannot favour one. A window starts after a warm-up (the jobs
already running finish under the old value) and only counts if the queue had
work waiting for at least BUSY_MIN of its minutes - nothing paused, nobody's
playback holding a job, low-priority mode not halving the lane. An idle
window says nothing about speed: it is cut short, the present value goes back,
and the trial waits for the lane to be busy again (2026-12-05). A trial also
only STARTS once its lane has been busy five minutes running.

THE SCORE IS VIDEO ADVANCED PER BUSY MINUTE, sampled live from the running
jobs each minute (see _sample - finished-job counts were far too noisy), a
4K file counting four 1080p ones (the encoder's work is in pixels). A
candidate is adopted only if, over the paired rounds against the present
value, its average gain is at least WIN (4 %) AND stands T_NEEDED standard
errors clear of zero, and its failure share is no worse. Otherwise the
present value stays. Simulated with time-of-day drift and noisy minutes
(_tmp/selftune_sim2.py): a value no better is adopted about 5 % of the time
(and costs nothing - it is as fast), a worse one never, a real 10 % gain
about two times in three per visit, and the weekly revisit catches the rest.
Each adoption is logged with the numbers and can be undone from the page.

WHAT IT NEVER DOES: change its own code, touch a decision about a library
file, or go outside the bounds below. A value you set by hand while a trial
runs ends that trial and your value stays. Switching the tuner off puts the
present value back mid-trial.
"""
from __future__ import annotations

import asyncio
import json
import math
import random
import statistics
import threading
import time

from .db import cursor, kv_get, kv_set

KV_ON = "selftune.on"
KV_STATE = "selftune.state"
ROUNDS = 10                  # short windows, many of them: slow drift (time of day) averages out
PRUNE_AFTER = 4              # after this round a candidate not ahead of the present value is dropped
T_NEEDED = 2.0               # the gain must stand this many standard errors clear of nothing
BUSY_MIN = 0.8                 # share of a window's minutes the queue must be busy
WIN = 1.04                     # a candidate must be this much better (mean of round ratios)
FAIL_SLACK = 0.02              # and fail no more than 2 points more often
REST_BETWEEN_S = 1800          # between one setting and the next
REVISIT_S = 7 * 86400          # every setting is looked at again after a week
# ...BUT ONE IT COULD NOT MEASURE IS TRIED AGAIN IN TWO HOURS (Erik,
# 2026-12-03). "Not busy enough" says nothing about the setting - all three
# gave up on 12-02/03 because auto priority was wrongly holding the queue at
# one job - so waiting a week for it only loses the week.
RETRY_STARVED_S = 2 * 3600
MAX_DISCARDS = 6               # (history) idle windows in a row before giving up - replaced by waiting
# WAIT FOR WORK (Erik, 2026-12-05). Seven passes in three days and not one
# measurement: each started on the clock, changed the setting, sat through
# six idle windows and gave up - the library is fully converted, so the lanes
# fill only in bursts. A trial now starts when its lane HAS BEEN busy for
# READY_MINS minutes, an idle window is cut at once and the trial paused with
# its measurements (the present value goes back while it waits), and a paused
# trial gives way to another due setting after PAUSE_SWITCH_S.
READY_MINS = 5
PAUSE_SWITCH_S = 6 * 3600
PAUSE_DROP_S = 7 * 86400
TICK_S = 60.0
HISTORY_KEEP = 60

KNOBS = [
    {"key": "encode_workers", "label": "Encodes at once", "pool": "encode",
     "lo": 2, "hi": 6, "warm": 10, "win": 50},
    {"key": "vmaf_searches", "label": "Quality searches at once", "pool": "encode",
     "lo": 1, "hi": 3, "warm": 10, "win": 50},
    {"key": "subtiming_workers", "label": "Subtitle timing at once", "pool": "subtiming",
     "lo": 2, "hi": 5, "warm": 3, "win": 25},
]
_BY_KEY = {k["key"]: k for k in KNOBS}
_LOCK = threading.RLock()


# ------------------------------------------------------------ the dials ----
def _get(key: str) -> int:
    if key == "vmaf_searches":
        from . import vmaftarget
        return int(vmaftarget.searches())
    from . import workers
    return int(getattr(workers.get(), key))


def _set(key: str, v: int) -> None:
    if key == "vmaf_searches":
        from . import vmaftarget
        vmaftarget.set_searches(int(v))
        return
    from . import workers
    workers.set_one(key, int(v))


# ------------------------------------------------------------ the state ----
def enabled() -> bool:
    return (kv_get(KV_ON) or "1") == "1"


def _state() -> dict:
    try:
        s = json.loads(kv_get(KV_STATE) or "{}")
    except (TypeError, ValueError):
        s = {}
    s.setdefault("phase", "rest")
    s.setdefault("knob", 0)
    s.setdefault("next_at", 0.0)
    s.setdefault("history", [])
    s.setdefault("visits", {})
    s.setdefault("epochs", [])
    s.setdefault("starved", [])
    s.setdefault("measured", {})          # key -> when a trial last reached a verdict
    return s


def _save(s: dict) -> None:
    s["history"] = s["history"][-HISTORY_KEEP:]
    kv_set(KV_STATE, json.dumps(s, separators=(",", ":")))


def _log(s: dict, knob: dict, frm, to, why: str, scores=None, undoable=False) -> None:
    n = (max((h.get("id", 0) for h in s["history"]), default=0) + 1)
    s["history"].append({"id": n, "at": time.time(), "key": knob["key"], "label": knob["label"],
                         "from": frm, "to": to, "why": why, "scores": scores or {},
                         "undoable": bool(undoable)})


# ------------------------------------------------------------ measuring ----
def _busy_now(pool: str, knob_key: str, expect: int, need: int) -> bool:
    """Was this minute a fair test: the lane FULL, nothing holding it back.

    QUEUED IS NOT READY. On the first live window (2026-12-02) the encode
    queue held 83 jobs and one encode ran: the rest were waiting on their
    prerequisites (precedence.py - listen, same-episode check). The slot
    count was not the limit, so the minute says nothing about it. A minute
    counts only with at least `need` jobs of the pool running - the lowest
    value under test - so every candidate is judged where it can matter."""
    from . import jobs, workers
    try:
        if jobs.PAUSED_REASON or pool in workers.paused() or jobs._SUSPENDED or jobs._FROZEN:
            return False
        if knob_key != "vmaf_searches" and jobs._capacity_now(pool) - boost_for(pool) != expect:
            return False                           # low-priority mode halved the lane
        if knob_key == "vmaf_searches" and jobs._capacity_now(pool) != jobs._capacity(pool):
            return False
        running = sum(1 for w in list(jobs.RUNNING.values()) if w.pool == pool)
        if running < need:
            return False
        now = time.time()
        with cursor() as cur:
            q = cur.execute("SELECT COUNT(*) n FROM jobs WHERE state='queued' AND COALESCE(pool, kind)=? "
                            "AND COALESCE(not_before,0) <= ?", (pool, now)).fetchone()
        return int(q["n"] or 0) > 0
    except Exception:                                            # noqa: BLE001
        return False


_LASTPOS: dict = {}
_HEIGHT: dict = {}
_PRIMED: dict = {}


def _sample(pool: str) -> float:
    """Video advanced by the pool's running jobs since the last minute, in
    1080p-equivalent seconds. LIVE, NOT FINISHED: counting finished jobs
    swung 36 % window to window on the encode pool (a film finishing just
    inside or just outside the window), which drowns any 5-10 % effect. An
    encode counts only while ffmpeg is encoding - its search and its commit
    add nothing, which is exactly the cost those settings trade against."""
    from . import jobs
    try:
        ws = [w for w in list(jobs.RUNNING.values()) if w.pool == pool]
    except Exception:                                            # noqa: BLE001
        return 0.0
    need = [w.job.file_id for w in ws if w.job.file_id and w.job.file_id not in _HEIGHT]
    if need:
        try:
            with cursor() as cur:
                for r in cur.execute("SELECT id, height, duration FROM files WHERE id IN (%s)"
                                     % ",".join("?" * len(need)), need).fetchall():
                    _HEIGHT[r["id"]] = (float(r["height"] or 0) or 1080.0, float(r["duration"] or 0))
        except Exception:                                        # noqa: BLE001
            pass
    # A SHORT JOB FALLS BETWEEN TWO SAMPLES. A DVD episode encodes in under a
    # minute, so a job is counted from 0 when first seen (not from wherever
    # the first sample caught it), and when it leaves the encoding stage the
    # stretch from the last sample to the end of the file is credited. The
    # very first call after a start only takes positions: whatever was under
    # way then is not this window's work.
    total, seen = 0.0, set()
    primed = _PRIMED.get(pool, False)
    for w in ws:
        h, fdur = _HEIGHT.get(w.job.file_id, (1080.0, 0.0))
        wt = max(0.25, min(4.0, (h / 1080.0) ** 2))
        if pool == "encode":
            if w.stage != "encoding":
                continue
            key, pos = (w.job.id, "enc"), float(getattr(w, "_last_done", 0.0) or 0.0)
            end = float(w.duration or 0) or fdur
        else:
            end = float(w.duration or 0) or fdur
            if not end:
                continue
            key, pos = (w.job.id, "prog"), float(w.progress or 0) * end
        seen.add(key)
        prev = _LASTPOS.get(key)
        last = prev[0] if prev else (0.0 if primed else pos)
        _LASTPOS[key] = (pos, end, wt)
        if pos > last:
            total += (pos - last) * wt
    for k in [k for k in _LASTPOS if k not in seen]:
        pos, end, wt = _LASTPOS.pop(k)
        if end and pos > 0:
            total += max(0.0, end - pos) * wt
    _PRIMED[pool] = True
    if len(_HEIGHT) > 5000:
        _HEIGHT.clear()
    return total


def _work(pool: str, t0: float, t1: float) -> dict:
    """Jobs finished and failed by the pool in [t0, t1] (the failure guard)."""
    work, n, failed = 0.0, 0, 0
    with cursor() as cur:
        rows = cur.execute(
            "SELECT j.state, f.duration d, f.height h FROM jobs j LEFT JOIN files f ON f.id = j.file_id "
            " WHERE j.finished_at > ? AND j.finished_at <= ? AND COALESCE(j.pool, j.kind) = ? "
            "   AND j.state IN ('done','skipped','failed')", (t0, t1, pool)).fetchall()
    for r in rows:
        if r["state"] == "failed":
            failed += 1
            continue
        d = float(r["d"] or 0) or 1800.0
        h = float(r["h"] or 0) or 1080.0
        work += d * max(0.25, min(4.0, (h / 1080.0) ** 2))
        n += 1
    return {"work": work, "jobs": n, "failed": failed}


# ------------------------------------------------------------- the plan ----
def _start_knob(s: dict, now: float) -> None:
    """Begin a trial of s["knob"]. Called only when its lane is busy (_ready)."""
    knob = KNOBS[s["knob"] % len(KNOBS)]
    base = _get(knob["key"])
    cands = _cands(knob, base)
    if base not in cands:                       # set by hand outside the bounds: leave it alone
        _log(s, knob, base, base, f"left alone - {base} is outside what the tuner tries "
                                  f"({knob['lo']}-{knob['hi']})")
        s["measured"][knob["key"]] = now
        _next_knob(s, now)
        return
    s.update(phase="trial", base=base, cands=cands, round=1, order=_shuffled(cands),
             epochs=[], discards=0, applied=None, cur=None, paused_at=0.0)
    _begin_epoch(s, now)


def _cands(knob: dict, base: int) -> list:
    return sorted({max(knob["lo"], min(knob["hi"], base + d)) for d in (-1, 0, 1)})


def _need(key: str, cands: list) -> int:
    """Jobs the lane must have running for a minute to count: the lowest value
    under test; for the search slots, enough encodes for searches to compete."""
    return (min(_get("encode_workers"), max(cands)) if key == "vmaf_searches" else min(cands))


def _due(s: dict, key: str, now: float) -> bool:
    return now - float((s.get("measured") or {}).get(key) or 0) >= REVISIT_S


_READY: dict = {}                                 # key -> busy minutes in a row (not saved)


def _ready(key: str, base: int) -> bool:
    """Has this setting's lane been busy READY_MINS minutes running, at the
    present value? Counted once a tick."""
    knob = _BY_KEY[key]
    try:
        ok = base in _cands(knob, base) and len(_cands(knob, base)) > 1 and \
            _busy_now(knob["pool"], key, base, _need(key, _cands(knob, base)))
    except Exception:                                            # noqa: BLE001
        ok = False
    _READY[key] = (_READY.get(key, 0) + 1) if ok else 0
    return _READY[key] >= READY_MINS


def _pause(s: dict, now: float, why: str) -> None:
    """The lane ran dry: put the present value back and wait with what has been
    measured. The window in flight is not counted."""
    knob = KNOBS[s["knob"] % len(KNOBS)]
    if _get(knob["key"]) != s["base"]:
        _set(knob["key"], s["base"])
    s.update(phase="wait", cur=None, applied=s["base"], paused_at=now, pause_why=why)
    _READY[knob["key"]] = 0


def _drop_trial(s: dict, now: float, why: str) -> None:
    knob = KNOBS[s["knob"] % len(KNOBS)]
    if s.get("base") is not None and _get(knob["key"]) != s["base"]:
        _set(knob["key"], s["base"])
    _log(s, knob, s.get("base"), s.get("base"), why)
    s.update(phase="rest", cur=None, applied=None, epochs=[], next_at=now)


def _shuffled(c: list) -> list:
    o = list(c)
    random.shuffle(o)
    return o


def _begin_epoch(s: dict, now: float) -> None:
    knob = KNOBS[s["knob"] % len(KNOBS)]
    v = s["order"][0]
    if _get(knob["key"]) != v:
        _set(knob["key"], v)
    s["applied"] = v
    warm = knob["warm"] * 60
    s["cur"] = {"value": v, "start": now, "warm_until": now + warm,
                "end": now + warm + knob["win"] * 60, "busy": 0, "mins": 0}


def _next_knob(s: dict, now: float) -> None:
    """A trial is over: rest, then whichever due setting's lane fills first."""
    s["knob"] = (s["knob"] + 1) % len(KNOBS)
    s.update(phase="rest", cur=None, applied=None, retry_only=False, starved=[])
    s["next_at"] = now + REST_BETWEEN_S


def _end_knob(s: dict, now: float, keep: int, why: str, scores: dict, adopted: bool,
              starved: bool = False) -> None:
    knob = KNOBS[s["knob"] % len(KNOBS)]
    base = s["base"]
    st = [k for k in (s.get("starved") or []) if k != knob["key"]]
    s["starved"] = st + ([knob["key"]] if starved else [])
    if _get(knob["key"]) != keep:
        _set(knob["key"], keep)
    _log(s, knob, base, keep, why, scores, undoable=adopted)
    s["visits"][knob["key"]] = now
    if not starved:
        s["measured"][knob["key"]] = now
    _next_knob(s, now)


def _decide(s: dict, now: float) -> None:
    knob = KNOBS[s["knob"] % len(KNOBS)]
    base = s["base"]
    good = [e for e in s["epochs"] if e["kept"]]
    by = {}
    for e in good:
        by.setdefault(e["value"], {})[e["round"]] = e

    def rate(e):
        return e["work"] / max(1, e["busy"])

    def fail_share(v):
        es = [e for e in good if e["value"] == v]
        j = sum(e["jobs"] + e["failed"] for e in es)
        return (sum(e["failed"] for e in es) / j) if j else 0.0

    scores = {str(v): round(statistics.mean(rate(e) for e in rs.values()) / 60.0, 2) for v, rs in by.items()}
    best, best_med = base, 1.0
    for v, rs in by.items():
        if v == base:
            continue
        logs = [math.log(rate(rs[r]) / rate(by[base][r])) for r in rs
                if r in by.get(base, {}) and rate(by[base][r]) > 0 and rate(rs[r]) > 0]
        if len(logs) < 6:
            continue
        mean = statistics.mean(logs)
        se = statistics.stdev(logs) / math.sqrt(len(logs))
        med = math.exp(mean)
        if (med >= WIN and mean / max(se, 1e-9) >= T_NEEDED
                and fail_share(v) <= fail_share(base) + FAIL_SLACK and med > best_med):
            best, best_med = v, med
    unit = "1080p-min of video per busy minute"
    if best != base:
        why = (f"{best} finished {round((best_med - 1) * 100)} % more work than {base} "
               f"(average of {ROUNDS} paired rounds, {unit}) - adopted")
        _end_knob(s, now, best, why, scores, adopted=True)
    else:
        why = (f"no other value was clearly better than {base} "
               f"(needs {round((WIN - 1) * 100)} % and clear of the noise) - kept")
        _end_knob(s, now, base, why, scores, adopted=False)


def _prune(s: dict) -> None:
    """Halfway: a candidate not ahead of the present value in the median of
    the rounds so far is not going to make the bar - stop spending time on it."""
    base = s["base"]
    good = [e for e in s["epochs"] if e["kept"]]
    bb = {e["round"]: e["work"] / max(1, e["busy"]) for e in good if e["value"] == base}
    keep = [base]
    for v in s["cands"]:
        if v == base:
            continue
        rs = [math.log(e["work"] / max(1, e["busy"]) / bb[e["round"]]) for e in good
              if e["value"] == v and bb.get(e["round"]) and e["work"] > 0]
        if rs and statistics.mean(rs) > 0.0:
            keep.append(v)
    s["cands"] = sorted(keep)


def _close_epoch(s: dict, now: float) -> None:
    knob = KNOBS[s["knob"] % len(KNOBS)]
    c = s["cur"]
    m = _work(knob["pool"], c["warm_until"], now)
    m["work"] = float(c.get("work") or 0.0)
    kept = c["mins"] > 0 and c["busy"] / c["mins"] >= BUSY_MIN
    e = {"value": c["value"], "round": s["round"], "start": c["warm_until"], "end": now,
         "busy": c["busy"], "mins": c["mins"], "kept": kept, **m}
    s["epochs"].append(e)
    if not kept:
        # not a verdict on the setting: wait for work, then this value again
        _pause(s, now, "the lane was not busy enough in this window")
        return
    s["discards"] = 0
    # A CANDIDATE THAT BREAKS THINGS stops at once: three or more failures
    # and over a fifth of its jobs.
    if c["value"] != s["base"] and m["failed"] >= 3 and m["failed"] > 0.2 * (m["jobs"] + m["failed"]):
        s["cands"] = [v for v in s["cands"] if v != c["value"]]
        s["epochs"] = [x for x in s["epochs"] if x["value"] != c["value"]]
        _log(s, knob, c["value"], s["base"], f"{c['value']} failed {m['failed']} of "
                                             f"{m['jobs'] + m['failed']} jobs - dropped from the trial")
    s["order"] = [v for v in s["order"][1:] if v in s["cands"]]
    if not s["order"]:
        if s["round"] >= ROUNDS or len(s["cands"]) < 2:
            _decide(s, now)
            return
        if s["round"] == PRUNE_AFTER:
            _prune(s)
            if len(s["cands"]) < 2:
                _decide(s, now)
                return
        s["round"] += 1
        s["order"] = _shuffled(s["cands"])
    _begin_epoch(s, now)


def _tick() -> None:
    with _LOCK:
        _tick_locked()


def _tick_locked() -> None:
    s = _state()
    now = time.time()
    if not enabled():
        return
    if s["phase"] == "rest":
        if now < float(s.get("next_at") or 0):
            return
        # WHICHEVER DUE SETTING'S LANE IS BUSY. Every due one is looked at each
        # minute (so each keeps its own run of busy minutes); the first that
        # has been busy READY_MINS minutes is tried. Nothing is changed while
        # none is.
        pick = None
        for i in range(len(KNOBS)):
            k = (s["knob"] + i) % len(KNOBS)
            key = KNOBS[k]["key"]
            if not _due(s, key, now):
                continue
            try:
                base = _get(key)
            except Exception:                                    # noqa: BLE001
                continue
            if _ready(key, base) and pick is None:
                pick = k
        if pick is not None:
            s["knob"] = pick
            _start_knob(s, now)
            _save(s)
        return
    knob = KNOBS[s["knob"] % len(KNOBS)]
    # YOUR HAND WINS. A value that is not the one the tuner set was set by a
    # person: the trial ends there and that value stays.
    have = _get(knob["key"])
    if s.get("applied") is not None and have != s["applied"]:
        _log(s, knob, s["applied"], have, f"you set {have} by hand - trial stopped, your value stays")
        s["visits"][knob["key"]] = now
        s["measured"][knob["key"]] = now
        s["epochs"] = []
        _next_knob(s, now)
        _save(s)
        return
    if s["phase"] == "wait":
        paused = now - float(s.get("paused_at") or now)
        if _ready(knob["key"], s["base"]):
            s["phase"] = "trial"
            _begin_epoch(s, now)                # the value that was under way, again
            _save(s)
            return
        if paused > PAUSE_DROP_S:
            _drop_trial(s, now, "the lane stayed quiet for a week - the unfinished trial was dropped; "
                                "it starts over when there is work")
            _save(s)
            return
        if paused > PAUSE_SWITCH_S:
            for i in range(1, len(KNOBS)):
                k = (s["knob"] + i) % len(KNOBS)
                key = KNOBS[k]["key"]
                if _due(s, key, now) and _ready(key, _get(key)):
                    _drop_trial(s, now, f"the lane has been quiet for {int(paused // 3600)} hours and "
                                        f"{KNOBS[k]['label']} has work - this trial starts over later")
                    s["knob"] = k
                    _start_knob(s, now)
                    _save(s)
                    return
        return
    c = s.get("cur")
    if not c:
        _pause(s, now, "restarted")
        _save(s)
        return
    adv = _sample(knob["pool"])
    if now < c["warm_until"]:
        return
    c["mins"] += 1
    # only a fair minute counts, its work and its minute both
    if _busy_now(knob["pool"], knob["key"], c["value"], _need(knob["key"], s["cands"])):
        c["busy"] += 1
        c["work"] = float(c.get("work") or 0.0) + adv
    # A WINDOW THAT CAN NO LONGER MAKE THE BUSY SHARE IS CUT NOW, not sat out.
    total = max(1.0, (c["end"] - c["warm_until"]) / 60.0)
    if c["mins"] - c["busy"] > (1.0 - BUSY_MIN) * total:
        _pause(s, now, "the lane ran out of work")
        _save(s)
        return
    if now >= c["end"]:
        _close_epoch(s, now)
    _save(s)


def boot() -> None:
    """After a restart the window in flight is void (its jobs died): the trial
    waits, at the present value, until the lane is busy again."""
    s = _state()
    # ONE-OFF (2026-12-05): states from before "wait for work". Nothing was
    # ever measured by a pass that ended "not busy enough", so those settings
    # are simply due; the two-hour retry clock is gone.
    if "wait_seeded" not in s:
        s["wait_seeded"] = True
        s["measured"] = {}
        for h in s["history"]:
            why = h.get("why") or ""
            if why.startswith(("no other value", "you set", "left alone")) or "adopted" in why:
                s["measured"][h.get("key")] = h.get("at")
        s.update(starved=[], retry_only=False)
        if s["phase"] == "rest":
            s["next_at"] = 0.0
        _save(s)
    if s["phase"] == "trial" and enabled():
        _pause(s, time.time(), "nuarr restarted")
        _save(s)


async def watch() -> None:
    await asyncio.sleep(90)
    try:
        await asyncio.to_thread(boot)
    except Exception:                                            # noqa: BLE001
        pass
    while True:
        try:
            await asyncio.to_thread(_tick)
        except Exception:                                        # noqa: BLE001
            pass
        try:
            await asyncio.to_thread(_boost_tick)
        except Exception:                                        # noqa: BLE001
            pass
        await asyncio.sleep(TICK_S)


# ------------------------------------------------------- headroom boost ----
# ERIK, 2026-12-07: "can the self tuner also increase worker count if there is
# room to run more depend on the current queue type". The trials above take
# weeks to settle a dial for good; this is the quick, temporary kind. While a
# lane is FULL with ready work waiting and the box has room, the lane gets an
# extra slot (up to BOOST_MAX); the moment the box gets busy, the queue for it
# drains, or the extra slot sits empty (its files are on disks already in use),
# the slot goes away again. Nothing is saved: the dial keeps your value, and
# after a restart every lane is back to it.
#
# ONLY THE LANES WHERE MORE IS SAFE. The GPU lanes are left alone: the
# Subtitle maker, the second opinion and the Qwen judge take the heavy lane
# one at a time (a second would load the models twice), a second Whisper
# halves each, and the encode count is what the trials measure (NVENC
# saturates near four). What remains is CPU and disk work, which the box
# reading below can see.
BOOST_POOLS = {                     # pool -> (dial, what it runs out of)
    "decode": ("decode_workers", "CPU"),
    "subtiming": ("subtiming_workers", "CPU"),
    "subocr": ("subocr_workers", "CPU"),
    "subread": ("subread_workers", "disk"),
    "subs": ("subs_workers", "disk"),
    "audio": ("audio_workers", "disk"),
    "passthrough": ("passthrough_workers", "disk"),
}
BOOST_MAX = 2                       # extra slots a lane may get
BOOST_READY_MINS = 3                # lane full with work waiting this long before each step up
BOOST_IDLE_MINS = 5                 # an extra slot unused this long is taken back
BOOST_COOL_S = 1800                 # after a slot sat empty with work waiting (disk-bound): wait
BOOST_CPU_ROOM = 60.0               # box CPU below this to add a slot
BOOST_CPU_BACK = 80.0               # at or above this a slot is taken back each minute
BOOST_RAM_ROOM = 74.0               # box RAM used below this to add one
BOOST_RAM_BACK = 80.0
# FOLLOWS THE BOX (2026-12-14): 74 / 80 % used were 16.6 / 12.8 GB free on
# 64 GB. Each is now the stricter of that share and that amount, so a big box
# is not held back with 30 GB still free. hwwatch calls retune_ram() on change.
BOOST_RAM_FREE = {"room": (26.0, 16.6), "back": (20.0, 12.8)}   # % free, GB free


def retune_ram(total_gb: float | None = None) -> str:
    global BOOST_RAM_ROOM, BOOST_RAM_BACK
    if not total_gb:
        try:
            import psutil
            total_gb = psutil.virtual_memory().total / 2 ** 30
        except Exception:                                        # noqa: BLE001
            return ""
    t = float(total_gb)
    f = {k: min(p, gb / t * 100.0) for k, (p, gb) in BOOST_RAM_FREE.items()}
    BOOST_RAM_ROOM = round(100.0 - f["room"], 1)
    BOOST_RAM_BACK = round(100.0 - f["back"], 1)
    return (f"headroom boost for {t:.0f} GB: adds while RAM under {BOOST_RAM_ROOM:g} % used, "
            f"backs off at {BOOST_RAM_BACK:g} %")


retune_ram()
BOOST: dict = {}                    # pool -> live state (not saved)
BOOST_LOG: list = []                # newest last, in memory


def boost_for(pool: str) -> int:
    b = BOOST.get(pool)
    return int(b["n"]) if b else 0


def _box() -> dict:
    try:
        from . import system
        L = system._LATEST or {}
        return {"cpu": float(L.get("cpu_pct") or 0.0), "ram": float(L.get("ram_pct") or 0.0),
                "ok": bool(L)}
    except Exception:                                            # noqa: BLE001
        return {"cpu": 0.0, "ram": 0.0, "ok": False}


def _boost_set(pool: str, n: int, why: str, now: float) -> None:
    b = BOOST[pool]
    old = int(b["n"])
    b.update(n=max(0, n), why=why, at=now, ready=0, idle=0, stuck=0,
             state=("boosted" if n > old else "took one back - " + why))
    if b["n"] and not old:
        b["since"] = now
    BOOST_LOG.append({"at": now, "pool": pool, "label": _boost_label(pool),
                      "frm": old, "to": b["n"], "why": why})
    del BOOST_LOG[:-30]
    try:
        from . import joblog
        joblog.log(f"self-tuner boost: {_boost_label(pool)} {'+' if n > old else '-'}1 "
                   f"(extra now {b['n']}) - {why}", "info")
    except Exception:                                            # noqa: BLE001
        pass


def _boost_label(pool: str) -> str:
    try:
        from . import workers
        return workers.LABELS.get(BOOST_POOLS[pool][0], pool)
    except Exception:                                            # noqa: BLE001
        return pool


def _boost_tick() -> None:
    from . import jobs, workers, gate
    now = time.time()
    hold = ""
    try:
        from . import autoprio
        frz = int((autoprio.FREEZE or {}).get("level") or 0)
    except Exception:                                            # noqa: BLE001
        frz = 0
    if not enabled():
        hold = "the self-tuner is off"
    elif jobs.PAUSED_REASON:
        hold = "work is held"
    elif gate.low_tier():
        hold = "low priority mode is on"
    elif frz:
        hold = "the real-time freeze is on"
    elif jobs._SUSPENDED or jobs._FROZEN:
        hold = "jobs are paused for load"
    box = _box()
    if not hold and not box["ok"]:
        hold = "no reading of the box yet"
    s = _state()
    trial_pool = KNOBS[s["knob"] % len(KNOBS)]["pool"] if s.get("phase") == "trial" else None
    over = box["cpu"] >= BOOST_CPU_BACK or box["ram"] >= BOOST_RAM_BACK
    room = box["cpu"] < BOOST_CPU_ROOM and box["ram"] < BOOST_RAM_ROOM
    waiting: dict = {}
    if not hold:
        try:
            with cursor() as cur:
                for r in cur.execute(
                        "SELECT COALESCE(pool, kind) p, COUNT(*) n FROM jobs WHERE state='queued' "
                        "AND COALESCE(not_before,0) <= ? GROUP BY COALESCE(pool, kind)", (now,)):
                    waiting[r["p"]] = int(r["n"] or 0)
        except Exception:                                        # noqa: BLE001
            hold = "the queue could not be read"
    running: dict = {}
    for w in list(jobs.RUNNING.values()):
        running[w.pool] = running.get(w.pool, 0) + 1
    paused = workers.paused()
    for pool, (key, res) in BOOST_POOLS.items():
        b = BOOST.setdefault(pool, {"n": 0, "ready": 0, "idle": 0, "stuck": 0, "cool": 0.0,
                                    "why": "", "at": 0.0, "since": 0.0})
        why_off = hold or ("the tuner is measuring this lane" if pool == trial_pool else "") \
            or ("paused" if pool in paused else "")
        if why_off:
            if b["n"]:
                _boost_set(pool, 0, why_off, now)
            b["ready"] = b["idle"] = b["stuck"] = 0
            b["state"] = why_off
            continue
        base = jobs._capacity(pool)
        cap = int(workers.LIMITS[key][1])
        run, q = running.get(pool, 0), waiting.get(pool, 0)
        slots = base + b["n"]
        if b["n"]:
            if over:
                _boost_set(pool, b["n"] - 1, f"the box got busy (CPU {box['cpu']:.0f} %, "
                                             f"RAM {box['ram']:.0f} %)", now)
                continue
            if run < slots and not q:
                b["idle"] += 1
                if b["idle"] >= BOOST_IDLE_MINS:
                    _boost_set(pool, b["n"] - 1, "its queue ran dry", now)
                    continue
            elif run < slots:
                b["stuck"] += 1
                if b["stuck"] >= BOOST_IDLE_MINS:
                    b["cool"] = now + BOOST_COOL_S
                    _boost_set(pool, b["n"] - 1, f"the extra slot stayed empty with {q} waiting - "
                                                 "their disks are already in use", now)
                    continue
            else:
                b["idle"] = b["stuck"] = 0
        full = base > 0 and run >= slots and q > 0
        can = b["n"] < BOOST_MAX and slots < cap
        if full and can and room and now >= b["cool"]:
            b["ready"] += 1
            b["state"] = f"lane full with {q} waiting - {b['ready']} of {BOOST_READY_MINS} min"
            if b["ready"] >= BOOST_READY_MINS:
                _boost_set(pool, b["n"] + 1, f"lane full with {q} waiting and the box has room "
                                             f"(CPU {box['cpu']:.0f} %, RAM {box['ram']:.0f} %)", now)
                b["state"] = "boosted"
        else:
            b["ready"] = 0
            if base <= 0:
                b["state"] = "set to 0"
            elif not full:
                b["state"] = "boosted" if b["n"] else ("nothing waiting" if not q else "lane not full")
            elif not can:
                b["state"] = "at its limit"
            elif now < b["cool"]:
                b["state"] = "resting after an empty slot, until " + time.strftime(
                    "%H:%M", time.localtime(b["cool"]))
            else:
                b["state"] = (f"no room on the box (CPU {box['cpu']:.0f} %, RAM {box['ram']:.0f} %)")


def boost_status() -> dict:
    from . import jobs
    out = []
    for pool, (key, res) in BOOST_POOLS.items():
        b = BOOST.get(pool) or {}
        try:
            base = jobs._capacity(pool)
        except Exception:                                        # noqa: BLE001
            base = None
        out.append({"pool": pool, "label": _boost_label(pool), "uses": res, "base": base,
                    "extra": int(b.get("n") or 0), "since": b.get("since") or None,
                    "why": b.get("why") or "", "state": b.get("state") or ""})
    box = _box()
    return {"lanes": out, "log": list(reversed(BOOST_LOG))[:12], "max": BOOST_MAX,
            "cpu": round(box["cpu"]), "ram": round(box["ram"]),
            "room": {"cpu": BOOST_CPU_ROOM, "ram": BOOST_RAM_ROOM},
            "back": {"cpu": BOOST_CPU_BACK, "ram": BOOST_RAM_BACK}}


# ---------------------------------------------------------- the buttons ----
def set_on(on: bool) -> dict:
    with _LOCK:
        _set_on(on)
    return status()


def _set_on(on: bool) -> None:
    s = _state()
    kv_set(KV_ON, "1" if on else "0")
    if not on and s["phase"] in ("trial", "wait"):
        knob = KNOBS[s["knob"] % len(KNOBS)]
        if s.get("base") is not None and _get(knob["key"]) != s["base"]:
            _set(knob["key"], s["base"])
        _log(s, knob, s.get("applied"), s.get("base"), "tuner switched off - present value put back")
        s.update(phase="rest", cur=None, applied=None, epochs=[], next_at=time.time() + REST_BETWEEN_S)
        _save(s)
    elif on and s["phase"] == "rest":
        s["next_at"] = min(float(s.get("next_at") or 0), time.time() + 120)
        _save(s)


def undo(hid: int) -> dict:
    with _LOCK:
        return _undo(hid)


def _undo(hid: int) -> dict:
    s = _state()
    h = next((x for x in s["history"] if x.get("id") == hid), None)
    if not h or not h.get("undoable"):
        return {"ok": False, "message": "nothing to undo"}
    knob = _BY_KEY.get(h["key"])
    if not knob:
        return {"ok": False, "message": "unknown setting"}
    if s["phase"] in ("trial", "wait") and KNOBS[s["knob"] % len(KNOBS)]["key"] == knob["key"]:
        s.update(phase="rest", cur=None, applied=None, epochs=[], next_at=time.time() + REST_BETWEEN_S)
    _set(knob["key"], int(h["from"]))
    h["undoable"] = False
    _log(s, knob, h["to"], h["from"], "undone from the page")
    s["visits"][knob["key"]] = time.time()
    s["measured"][knob["key"]] = time.time()
    _save(s)
    return {"ok": True, "message": f"{knob['label']} back to {h['from']}"}


def _wait_need(knob: dict, base) -> str:
    """'3 encodes running with more waiting, 5 minutes in a row' - what starts a trial."""
    try:
        b = _get(knob["key"]) if base is None else int(base)
        n = _need(knob["key"], _cands(knob, b))
    except Exception:                                            # noqa: BLE001
        n = knob["lo"]
    lane = {"encode": "encode", "subtiming": "subtitle timing job"}.get(knob["pool"], knob["pool"])
    return f"{n} {lane}{'s' if n != 1 else ''} running with more waiting, {READY_MINS} minutes in a row"


def status() -> dict:
    s = _state()
    now = time.time()
    on = enabled()
    knob = KNOBS[s["knob"] % len(KNOBS)]
    line = ""
    if not on:
        line = "Off. Settings stay as they are."
    elif s["phase"] == "trial" and s.get("cur"):
        c = s["cur"]
        if now < c["warm_until"]:
            prog = f"warming up, measuring from {time.strftime('%H:%M', time.localtime(c['warm_until']))}"
        else:
            prog = f"{c['busy']} of {c['mins']} minutes busy, window ends {time.strftime('%H:%M', time.localtime(c['end']))}"
        line = (f"Trying {knob['label']} = {c['value']} (round {s['round']} of {ROUNDS}; "
                f"your value {s['base']}; testing {', '.join(map(str, s['cands']))}) - {prog}.")
    elif s["phase"] == "wait":
        done = sum(1 for e in (s.get("epochs") or []) if e.get("kept"))
        line = (f"Waiting for work to carry on testing {knob['label']} ({done} window"
                f"{'s' if done != 1 else ''} measured so far; needs {_wait_need(knob, s.get('base'))}). "
                f"Your value {s.get('base')} is in force meanwhile.")
    else:
        due = [k for k in KNOBS if _due(s, k["key"], now)]
        if now < float(s.get("next_at") or 0):
            line = ("Resting until "
                    f"{time.strftime('%a %H:%M', time.localtime(float(s.get('next_at') or now)))}.")
        elif due:
            line = ("Waiting for a busy queue - nothing is changed until then. To test: "
                    + "; ".join(f"{k['label']} (needs {_wait_need(k, None)})" for k in due) + ".")
        else:
            nxt = min(KNOBS, key=lambda k: float((s.get("measured") or {}).get(k["key"]) or 0))
            at = float((s.get("measured") or {}).get(nxt["key"]) or 0) + REVISIT_S
            line = (f"Every setting has been measured. Next look: {nxt['label']} from "
                    f"{time.strftime('%a %d %b', time.localtime(at))}.")
    knobs = []
    for k in KNOBS:
        try:
            v = _get(k["key"])
        except Exception:                                        # noqa: BLE001
            v = None
        knobs.append({"key": k["key"], "label": k["label"], "value": v, "lo": k["lo"], "hi": k["hi"],
                      "visited": s["visits"].get(k["key"])})
    eps = []
    if s["phase"] in ("trial", "wait"):
        for e in s.get("epochs") or []:
            eps.append({"value": e["value"], "round": e["round"], "kept": e["kept"],
                        "busy": e["busy"], "mins": e["mins"], "jobs": e["jobs"], "failed": e["failed"],
                        "rate": round(e["work"] / 60.0 / max(1, e["busy"]), 2)})
    try:
        bst = boost_status()
    except Exception:                                            # noqa: BLE001
        bst = None
    return {"on": on, "phase": s["phase"], "line": line, "knobs": knobs, "epochs": eps,
            "history": list(reversed(s["history"]))[:20], "boost": bst}
