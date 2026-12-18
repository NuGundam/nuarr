r"""nuarr - is this episode really the previous one under a new name?

FBI S09E08 "22 Minutes" (2026-11-24) was S09E07 "Posterity", twice: a 0zzi
release on the Monday and a FLUX one the day after, both posted a week before
E08 aired. Each decodes perfectly, is the right length, speaks the right
language and has the right name. Only listening to it NEXT TO the episode
before it shows what it is.

HOW. Six 30-second clips from across the new file are looked for in the
neighbour's sound, within REACH_S either side of the same place. Sound is
compared as band energies (16 bands, 20 frames a second), so a different
codec, bitrate, volume or an inch of trimmed recap does not matter. Measured
on FBI: the same recording scores 0.91 - 1.00 at every point, different
episodes 0.10 - 0.50. A shared intro or credits can match at one point, which
is why HIT_SHARE of them have to. Two clips are tried first and two misses end
it, which is how nearly every pair ends.

COMPARED WITH the two episodes before it and the one after, same season, when
the lengths are close. Single-episode Sonarr files only; specials are skipped
(a recap special really is the same sound).

THE ORDER, cheapest first (2026-12-18): the lengths (closer still when both
come from one release group), two clips, four more, the subtitles of both, and
then the sound all the way through the body of the episode - the intro and the
credits left out, and nine tenths of it has to match, which a shared interlude
cannot do on its own.

WHICH OF THE TWO IS WRONG is never guessed from the sound - that cannot tell.
It is read from the dates first: if the other file was on disk half a day or more
before this episode aired, then the sound existed before this episode did, and
this is the fake. That is certain, and the integrity check's mode (auto or
manual) decides whether the remedy acts. When the dates do not say - two old
episodes downloaded in one evening - what is SAID does: whichep.py. Sure is
handled like a date; likely names the wrong one and leaves it to a person.

A FAKE OF AN EPISODE THAT HAS NOT AIRED is deleted and the episode is
unmonitored until its air time, because there is nothing real to search for:
every search would bring the next fake. It is not banned by name either - the
real release, when it comes, will very likely have the same one.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from datetime import datetime

from . import joblog
from .config import DB_PATH, NO_WINDOW, SETTINGS
from .db import cursor, kv_get, kv_set

KIND = "file/same-episode"
KEY = "samecheck"
TITLE = "Same episode twice"
ENABLED = "samecheck.enabled"    # on unless turned off
HOLDS = "samecheck.holds"        # [{arr, episode, air, title, at}]

SR, HOP, WIN = 8000, 400, 1024   # 20 frames a second
CLIP_S, REACH_S = 30.0, 100.0
POINTS = (.45, .75, .15, .30, .60, .88)   # the first two decide most pairs
HIT = 0.80
HIT_SHARE = 0.8
MIN_HEARD = 4
LAG_SPREAD_S = 60.0
QUIET = 0.0008                   # a clip below this RMS proves nothing
LEN_TOL = 0.12                   # neighbours further apart in length are not compared
LEN_TOL_GROUP = 0.03             # two files of one release group: one source, so closer
BODY = (.10, .92)                # the episode without its intro and credits
BODY_CLIP_S = 15.0
BODY_SHARE = 0.9                 # of the body has to match
MIN_LEN_S = 240.0
BACK_DAYS = 30                   # how far back the first pass looks
EARLY_S = 12 * 3600.0
PASS = 40
RETRY_S = 1800.0
_LATER: dict = {}                # a pair that could not be read, and when to ask again
_READY = False
_EDGES = None


def init() -> None:
    global _READY
    with cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS same_checked(
                file_id INTEGER, other_id INTEGER, size_key TEXT,
                at REAL, verdict TEXT, detail TEXT,
                PRIMARY KEY(file_id, other_id, size_key))""")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS same_episode(
                file_id INTEGER PRIMARY KEY, other_id INTEGER,
                path TEXT, title TEXT, why TEXT, arr_file_id INTEGER,
                certain INTEGER DEFAULT 0, at REAL, kept INTEGER DEFAULT 0)""")
        if "judged" not in {r[1] for r in cur.execute("PRAGMA table_info(same_episode)")}:
            cur.execute("ALTER TABLE same_episode ADD COLUMN judged INTEGER DEFAULT 0")
    _READY = True


# ------------------------------------------------------------ the sound ----
def _edges():
    global _EDGES
    if _EDGES is None:
        import numpy as np
        _EDGES = np.unique(np.round(np.geomspace(150, 3600, 17) / (SR / WIN)).astype(int))
    return _EDGES


def _sound(path: str, at: float, secs: float, stream: int):
    """(band energies, rms) or None when nothing came back."""
    import numpy as np
    from .jobs import _ffmpeg_exe
    p = subprocess.run(
        [_ffmpeg_exe(), "-v", "error", "-nostdin", "-ss", f"{max(0.0, at):.2f}", "-t", f"{secs:.2f}",
         "-i", path, "-map", f"0:a:{stream}", "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SR),
         "-f", "s16le", "-"], capture_output=True, timeout=240, creationflags=NO_WINDOW)
    x = np.frombuffer(p.stdout[:len(p.stdout) // 2 * 2], np.int16).astype(np.float32) / 32768
    n = (len(x) - WIN) // HOP
    if n < 20:
        return None
    idx = np.arange(WIN)[None] + HOP * np.arange(n)[:, None]
    s = np.abs(np.fft.rfft(x[idx] * np.hanning(WIN), axis=1)) ** 2
    e = _edges()
    b = np.stack([s[:, i:j].sum(1) for i, j in zip(e[:-1], e[1:])], 1)
    return np.log10(b + 1e-4).astype(np.float64), float(np.sqrt((x ** 2).mean()))


def _best(short, long):
    """Best normalised correlation of `short` inside `long`, and the frame."""
    import numpy as np
    n, m = len(short), len(long)
    if m < n:
        return 0.0, 0
    a = short - short.mean(0)
    long = long - long.mean(0)
    fl = 1 << int(np.ceil(np.log2(m + n)))
    num = np.fft.irfft(np.fft.rfft(long, fl, axis=0) * np.conj(np.fft.rfft(a, fl, axis=0)),
                       fl, axis=0)[:m - n + 1].sum(1)
    z = np.zeros((1, long.shape[1]))
    c1 = np.vstack([z, np.cumsum(long, 0)])
    c2 = np.vstack([z, np.cumsum(long ** 2, 0)])
    var = (c2[n:] - c2[:-n]) - (c1[n:] - c1[:-n]) ** 2 / n
    den = np.sqrt(max(float((a ** 2).sum()), 1e-9) * np.maximum(var.sum(1), 1e-3))
    r = num / den
    k = int(r.argmax())
    return float(r[k]), k


def _streams(a: dict, b: dict) -> tuple[int, int]:
    """The first language both files have, as an audio stream index in each."""
    la = [x.strip() for x in str(a.get("audio_langs") or "").split(",") if x.strip()]
    lb = [x.strip() for x in str(b.get("audio_langs") or "").split(",") if x.strip()]
    for i, x in enumerate(la):
        if x in lb:
            return i, lb.index(x)
    return 0, 0


def compare(a: dict, b: dict) -> dict:
    """{verdict: same|different|unknown, points: [...]}. Reads both files."""
    sa, sb = _streams(a, b)
    pts, lags = [], []
    for i, p in enumerate(POINTS):
        at = p * float(a["duration"])
        fa = _sound(a["path"], at, CLIP_S, sa)
        fb = _sound(b["path"], at - REACH_S, CLIP_S + 2 * REACH_S, sb)
        if fa is None or fb is None or len(fa[0]) < CLIP_S * SR / HOP * .6 or fa[1] < QUIET:
            pts.append(None)
        else:
            r, k = _best(fa[0], fb[0])
            pts.append(round(r, 3))
            if r >= HIT:
                lags.append(k * HOP / SR - min(REACH_S, at))
        heard = [x for x in pts if x is not None]
        if i >= 1 and len(heard) >= 2 and not [x for x in heard if x >= HIT]:
            return {"verdict": "different", "points": pts}
    heard = [x for x in pts if x is not None]
    if len(heard) < MIN_HEARD:
        return {"verdict": "unknown", "points": pts}
    hits = [x for x in heard if x >= HIT]
    same = len(hits) >= max(MIN_HEARD, HIT_SHARE * len(heard)) and max(lags) - min(lags) <= LAG_SPREAD_S
    if not same:
        return {"verdict": "different", "points": pts}
    body = through(a, b, sorted(lags)[len(lags) // 2], sa, sb)
    if body and body["share"] < BODY_SHARE:      # a recap or a clip show, not a copy
        return {"verdict": "different", "points": pts, "body": body}
    return {"verdict": "same", "points": pts, "body": body}


def through(a: dict, b: dict, lag: float, sa: int, sb: int) -> dict | None:
    """The sound all the way through the body: {share, heard}. None when too
    little could be heard. `lag` follows along - a cut break moves it."""
    d = float(a["duration"])
    n = int(min(36, max(12, d / 75)))
    hits = heard = 0
    for i in range(n):
        at = d * (BODY[0] + (BODY[1] - BODY[0]) * i / (n - 1))
        fa = _sound(a["path"], at, BODY_CLIP_S, sa)
        if fa is None or fa[1] < QUIET or len(fa[0]) < BODY_CLIP_S * SR / HOP * .6:
            continue
        r = 0.0
        for reach in (6.0, REACH_S):             # where it should be, then wider
            start = max(0.0, at + lag - reach)
            fb = _sound(b["path"], start, BODY_CLIP_S + 2 * reach, sb)
            if fb is None:
                continue
            r, k = _best(fa[0], fb[0])
            if r >= HIT:
                lag = start + k * HOP / SR - at
                break
        heard += 1
        hits += r >= HIT
    return {"share": round(hits / heard, 3), "heard": heard} if heard >= 8 else None


def _length_ok(a: dict, b: dict) -> bool:
    from .whichep import group
    ga = group(a["path"])
    tol = LEN_TOL_GROUP if ga and ga == group(b["path"]) else LEN_TOL
    return abs(b["duration"] - a["duration"]) <= tol * a["duration"]


# --------------------------------------------------------- what to compare --
def _num(v) -> int | None:
    s = str(v if v is not None else "").strip()
    return int(s) if s.isdigit() else None


def _key(a: dict, b: dict) -> str:
    """A conversion keeps the sound, so size is not part of this; a new
    download is a new arr file or a new first_seen."""
    return f"{a.get('arr_file_id')}/{b.get('arr_file_id')}"


def enabled() -> bool:
    return str(kv_get(ENABLED) or "1") == "1"


def set_enabled(on: bool) -> None:
    from . import idle
    kv_set(ENABLED, "1" if on else "0")
    idle.bump(KEY)


def _pending(limit: int = PASS) -> list:
    """[(file, neighbour)] not compared yet, newest file first."""
    if not _READY:
        init()
    if not enabled():
        return []
    sonarr = [c.name for c in SETTINGS.arrs if c.enabled and c.kind == "sonarr"]
    if not sonarr:
        return []
    q = ",".join("?" * len(sonarr))
    cols = ("id, arr_name, arr_file_id, arr_parent_id, path, library, title, season, episode, "
            "duration, audio_langs, pool_disk, first_seen")
    with cursor() as cur:
        new = [dict(r) for r in cur.execute(
            f"SELECT {cols} FROM files WHERE arr_name IN ({q}) AND first_seen > ? AND season > 0 "
            "  AND duration > ? AND arr_file_id IS NOT NULL AND state NOT IN ('deleted','duplicate') "
            " ORDER BY first_seen DESC", (*sonarr, time.time() - BACK_DAYS * 86400, MIN_LEN_S))]
        seasons: dict = {}
        for k in {(r["arr_name"], r["arr_parent_id"], r["season"]) for r in new}:
            seasons[k] = {}
            for r in cur.execute(
                    f"SELECT {cols} FROM files WHERE arr_name=? AND arr_parent_id=? AND season=? "
                    "  AND duration > ? AND arr_file_id IS NOT NULL "
                    "  AND state NOT IN ('deleted','duplicate')", (*k, MIN_LEN_S)):
                n = _num(r["episode"])
                if n is not None:
                    seasons[k][n] = dict(r)
        done = {(r[0], r[1], r[2]) for r in cur.execute("SELECT file_id, other_id, size_key FROM same_checked")}
    out, seen = [], set()
    sweep = []
    for r in new:
        n = _num(r["episode"])
        if n is None:
            continue
        s = seasons.get((r["arr_name"], r["arr_parent_id"], r["season"])) or {}
        if float(r["first_seen"] or 0) > time.time() - SWEEP_DAYS * 86400 and _sweeps(r, s):
            sweep += [(r, s[m]) for m in sorted(s) if m not in (n, n - 1, n - 2, n + 1)]
        for m in (n - 1, n - 2, n + 1):
            o = s.get(m)
            if not o or o["id"] == r["id"]:
                continue
            pair = frozenset((r["id"], o["id"]))
            if pair in seen:
                continue
            seen.add(pair)
            if not _length_ok(r, o):
                continue
            if (r["id"], o["id"], _key(r, o)) in done or (o["id"], r["id"], _key(o, r)) in done:
                continue
            if _LATER.get((r["id"], o["id"]), 0) > time.time():
                continue
            out.append((r, o))
            if len(out) >= limit:         # a short pass, so a new arrival is not behind the backlog
                return out
    # THE REST OF THE SEASON, after every neighbour pair: cheap - see screen()
    for r, o in sweep:
        pair = frozenset((r["id"], o["id"]))
        if o["id"] == r["id"] or pair in seen:
            continue
        seen.add(pair)
        if not _length_ok(r, o):
            continue
        if (r["id"], o["id"], _key(r, o)) in done or (o["id"], r["id"], _key(o, r)) in done:
            continue
        if _LATER.get((r["id"], o["id"]), 0) > time.time():
            continue
        out.append((r, o))
        if len(out) >= limit:
            return out
    return out


# FIRST, BEFORE ANY WORK (2026-11-30). FBI S09E08 came in four times in an
# evening, each a copy of S09E07; each was decoded, listened to and encoded
# to HEVC before this check - an idle-time job - got to it. A new episode now
# owes this check before every other system: precedence.py holds its decode,
# listen, subtitle read and encode until the pairs are compared, and a held
# file is compared at once rather than when the pool is next quiet.
FRESH_S = 3 * 86400.0            # a landing this recent owes the check first
_COLS = ("id, arr_name, arr_file_id, arr_parent_id, path, library, title, season, episode, "
         "duration, audio_langs, pool_disk, first_seen")
_NOW: set = set()                # file ids being compared right now
_LOOP = None


def pairs_for(file_id: int) -> list:
    """[(file, neighbour)] for one file, not compared yet - the same rules as
    _pending, for one file."""
    if not _READY:
        init()
    with cursor() as cur:
        r = cur.execute(f"SELECT {_COLS} FROM files WHERE id=?", (int(file_id),)).fetchone()
        if not r:
            return []
        r = dict(r)
        sonarr = {c.name for c in SETTINGS.arrs if c.enabled and c.kind == "sonarr"}
        n = _num(r["episode"])
        if (r["arr_name"] not in sonarr or not r["arr_file_id"] or n is None
                or not r["season"] or int(r["season"]) <= 0
                or float(r["duration"] or 0) <= MIN_LEN_S):
            return []
        season = [dict(o) for o in cur.execute(
            f"SELECT {_COLS} FROM files WHERE arr_name=? AND arr_parent_id=? AND season=? "
            "  AND duration > ? AND arr_file_id IS NOT NULL AND id != ? "
            "  AND state NOT IN ('deleted','duplicate')",
            (r["arr_name"], r["arr_parent_id"], r["season"], MIN_LEN_S, r["id"]))]
        # neighbours first (the usual fake), then - for the newest episode - the rest
        if not _sweeps(r, {_num(o["episode"]): 1 for o in season if _num(o["episode"]) is not None}):
            season = [o for o in season if _near(r, o)]
        near = {n - 1: 0, n - 2: 1, n + 1: 2}
        season = [o for o in season if _num(o["episode"]) is not None and _num(o["episode"]) != n]
        season.sort(key=lambda o: (near.get(_num(o["episode"]), 3), _num(o["episode"])))
        out = []
        for o in season:
            if not _length_ok(r, o):
                continue
            done = cur.execute(
                "SELECT 1 FROM same_checked WHERE (file_id=? AND other_id=? AND size_key=?) "
                "   OR (file_id=? AND other_id=? AND size_key=?) LIMIT 1",
                (r["id"], o["id"], _key(r, o), o["id"], r["id"], _key(o, r))).fetchone()
            if not done:
                out.append((r, o))
        return out


def owed(file_id: int) -> bool:
    """Does this file still owe the same-episode check before other work?
    Cheap for the 99 % that are old: one row read."""
    try:
        if not enabled():
            return False
        with cursor() as cur:
            r = cur.execute("SELECT first_seen FROM files WHERE id=?", (int(file_id),)).fetchone()
        if not r or float(r["first_seen"] or 0) < time.time() - FRESH_S:
            return False
        # a pair that could not be read is asked again later; it holds nothing
        return any(_LATER.get((a["id"], b["id"]), 0) <= time.time() for a, b in pairs_for(file_id))
    except Exception:                                            # noqa: BLE001
        return False


async def _check_file(file_id: int) -> None:
    try:
        for pair in pairs_for(file_id):
            if _LATER.get((pair[0]["id"], pair[1]["id"]), 0) > time.time():
                continue
            joblog.log(f"same episode: checking {pair[0]['title']} {_tag(pair[0])} against "
                       f"{_tag(pair[1])} before anything else is done to it", "info")
            await _do_one(pair)
    except Exception as e:                                       # noqa: BLE001
        joblog.log(f"same episode: first check of file {file_id}: {type(e).__name__}: {e}", "warn")
    finally:
        _NOW.discard(int(file_id))


def check_now(file_id: int) -> None:
    """Compare this file with its neighbours now. Callable from any thread."""
    fid = int(file_id)
    if fid in _NOW or _LOOP is None:
        return
    _NOW.add(fid)
    try:
        asyncio.run_coroutine_threadsafe(_check_file(fid), _LOOP)
    except Exception:                                            # noqa: BLE001
        _NOW.discard(fid)


# THE WHOLE SEASON (2026-12-01). The third FBI S09E08 fake that evening
# was S09E01 - seven weeks back, so the neighbour check (E06, E07) passed it.
# Every other episode of the season is now compared too, cheaply:
#  - the new file's two deciding clips are read once, not once per pair;
#  - each other episode's sound around those places is read once and kept
#    on disk (FP_DIR, ~0.2 MB a place), so the next arrival in that season
#    pays nothing for it;
#  - a screen is two correlations in memory. Only a screen that hits gets
#    the full six-clip compare.
SWEEP_DAYS = 7                   # the backlog; a new arrival is swept as it lands
SWEEP_GRID_S = 60.0              # windows start on a minute, so arrivals share them
FP_DIR = os.path.join(os.path.dirname(DB_PATH), "samefp")
FP_KEEP_S = 14 * 86400.0
_CLIPS: dict = {}                # (file id, arr file id, point, stream) -> clip
_DOING: dict = {}                # file id -> what is being compared and why, for the panel


def _near(a: dict, b: dict) -> bool:
    na, nb = _num(a["episode"]), _num(b["episode"])
    return na is not None and nb is not None and abs(na - nb) <= 2


def _sweeps(r: dict, season: dict) -> bool:
    """Only the season's newest episode is swept: that is where a fake lands
    (a new week's episode that is really an old one). Swept for every file of
    a season pack it would be n x n pairs for packs that are never fakes."""
    n = _num(r["episode"])
    return n is not None and n >= max(season or {n: 0})


def why_line(pair) -> str:
    a, b = pair
    if _near(a, b):
        return (f"{a['title']} {_tag(a)}: is it really {_tag(b)}? - the episode beside it, "
                f"the usual mislabelled copy")
    return (f"{a['title']} {_tag(a)}: is it really {_tag(b)}? - whole-season sweep, "
            f"an older episode under a new name")


def _clip(a: dict, i: int, stream: int):
    k = (a["id"], a.get("arr_file_id"), i, stream)
    if k not in _CLIPS:
        f = _sound(a["path"], POINTS[i] * float(a["duration"]), CLIP_S, stream)
        ok = f is not None and len(f[0]) >= CLIP_S * SR / HOP * .6 and f[1] >= QUIET
        while len(_CLIPS) >= 64:
            _CLIPS.pop(next(iter(_CLIPS)))
        _CLIPS[k] = f[0] if ok else None
    return _CLIPS[k]


def _window(b: dict, at: float, stream: int):
    """b's sound from REACH_S before `at` to REACH_S after the clip, from the
    disk cache when another arrival already asked for it."""
    import math
    import numpy as np
    start = max(0.0, math.floor((at - REACH_S) / SWEEP_GRID_S) * SWEEP_GRID_S)
    path = os.path.join(FP_DIR, f"{b['id']}_{b.get('arr_file_id')}_{stream}_{int(start)}.npy")
    try:
        w = np.load(path).astype(np.float64)
        os.utime(path)
        return w
    except Exception:                                            # noqa: BLE001
        pass
    f = _sound(b["path"], start, CLIP_S + 2 * REACH_S + SWEEP_GRID_S, stream)
    if f is None:
        return None
    try:
        os.makedirs(FP_DIR, exist_ok=True)
        np.save(path, f[0].astype(np.float16))
    except Exception:                                            # noqa: BLE001
        pass
    return f[0]


def screen(a: dict, b: dict) -> dict:
    """Two clips of a looked for in b. 'maybe' = one hit; the full compare
    then decides."""
    sa, sb = _streams(a, b)
    pts = []
    for i in (0, 1):
        c = _clip(a, i, sa)
        w = None if c is None else _window(b, POINTS[i] * float(a["duration"]), sb)
        if c is None or w is None or len(w) < len(c):
            pts.append(None)
            continue
        pts.append(round(_best(c, w)[0], 3))
    heard = [x for x in pts if x is not None]
    if not heard:
        return {"verdict": "unknown", "points": pts}
    return {"verdict": "maybe" if any(x >= HIT for x in heard) else "different", "points": pts}


def prune_fp() -> int:
    """Windows nobody asked for in FP_KEEP_S go."""
    n = 0
    try:
        for e in os.scandir(FP_DIR):
            if e.name.endswith(".npy") and e.stat().st_mtime < time.time() - FP_KEEP_S:
                os.remove(e.path)
                n += 1
    except FileNotFoundError:
        pass
    return n


def _tag(r: dict) -> str:
    return f"S{int(r['season']):02}E{int(r['episode']):02}"


def _ts(iso) -> float:
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except Exception:                                            # noqa: BLE001
        return 0.0


def judge(a: dict, b: dict, air_a: float, air_b: float) -> int | None:
    """0 = a is certainly the wrong one, 1 = b is, None = the dates do not say."""
    def wrong(x_air: float, y_air: float, y_seen: float) -> bool:
        # y's file was here before x aired, and y itself had aired by then
        return bool(x_air and y_air and y_seen < x_air - EARLY_S and y_seen >= y_air - EARLY_S)
    wa = wrong(air_a, air_b, float(b["first_seen"] or 0))
    wb = wrong(air_b, air_a, float(a["first_seen"] or 0))
    if wa == wb:
        return None
    return 0 if wa else 1


async def _episodes(arr_name: str, series_id: int) -> list:
    from .arr import shared_client
    cfg = next(c for c in SETTINGS.arrs if c.name == arr_name)
    return await shared_client(cfg)._get("/episode", seriesId=int(series_id))


def _store(a: dict, b: dict, res: dict) -> None:
    with cursor() as cur:
        cur.execute("INSERT OR REPLACE INTO same_checked(file_id,other_id,size_key,at,verdict,detail) "
                    "VALUES(?,?,?,?,?,?)", (a["id"], b["id"], _key(a, b), time.time(), res["verdict"],
                                            json.dumps(res["points"])))


async def _do_one(pair, report=None) -> dict:
    a, b = pair
    _LATER[(a["id"], b["id"])] = time.time() + RETRY_S
    if not (os.path.exists(a["path"]) and os.path.exists(b["path"])):
        return {"ok": False}                # being replaced or renamed; asked again next pass
    _DOING[a["id"]] = why_line(pair)
    try:
        if _near(a, b):
            res = await asyncio.to_thread(compare, a, b)
        else:
            res = await asyncio.to_thread(screen, a, b)
            if res["verdict"] == "maybe":
                res = {**await asyncio.to_thread(compare, a, b), "sweep": True}
    finally:
        _DOING.pop(a["id"], None)
    if res["verdict"] == "unknown" and not (os.path.exists(a["path"]) and os.path.exists(b["path"])):
        return {"ok": False}
    if res["verdict"] == "same":
        await _found(a, b, res)             # before the pair is marked done: a failure here is retried
    await asyncio.to_thread(_store, a, b, res)
    _LATER.pop((a["id"], b["id"]), None)
    return {"ok": True}


def _by_words(a: dict, b: dict, eps: list) -> tuple[dict, list]:
    """(whichep's verdict, other files of the fake's release group numbered the
    same way off). A whole season shifted by one is not a fake to replace:
    it is listed, with the rest of them, and never acted on."""
    from . import whichep
    try:
        sums = {(int(e["seasonNumber"]), int(e["episodeNumber"])): (e.get("title") or "", e.get("overview") or "")
                for e in eps if int(e.get("seasonNumber") or 0) > 0}
        ka, kb = (int(a["season"]), int(a["episode"])), (int(b["season"]), int(b["episode"]))
        v = whichep.decide(a["title"], whichep.subtitle(a["path"]), whichep.subtitle(b["path"]), sums, ka, kb)
        with cursor() as cur:
            season = [dict(r) for r in cur.execute(
                f"SELECT {_COLS} FROM files WHERE arr_name=? AND arr_parent_id=? AND season=? "
                "  AND state NOT IN ('deleted','duplicate') AND id NOT IN (?,?)",
                (a["arr_name"], a["arr_parent_id"], a["season"], a["id"], b["id"]))]

        def moved(bad, step) -> list:
            g = whichep.group(bad["path"])
            sibs = [r for r in season if g and whichep.group(r["path"]) == g and _num(r["episode"]) is not None]
            sibs.sort(key=lambda r: abs(_num(r["episode"]) - int(bad["episode"])))
            out = whichep.shifted(a["title"], sibs[:14], sums, step) if len(sibs) >= 3 else []
            return out if len(out) >= 3 else []
        ga, gb = whichep.group(a["path"]), whichep.group(b["path"])
        if v["wrong"] is not None:
            return v, moved(a, kb[1] - ka[1]) if v["wrong"] == 0 else moved(b, ka[1] - kb[1])
        if ga == gb:
            return v, []
        # THE SUMMARIES ARE TOO THIN FOR THIS PAIR - but a group whose other
        # episodes of the season are off the same way has this one wrong too.
        # S03E31 of Craig of the Creek, 2026-12-18: nine more DOLORES files were.
        ma, mb = moved(a, kb[1] - ka[1]), moved(b, ka[1] - kb[1])
        if bool(ma) != bool(mb):
            v.update(wrong=0 if ma else 1, sure=False,
                     why=f"the rest of the {(ga if ma else gb).upper()} release is off by one the same way")
            return v, ma or mb
        return v, []
    except Exception as e:                                       # noqa: BLE001
        joblog.log(f"same episode: which one: {type(e).__name__}: {e}", "warn")
        return {"wrong": None, "sure": False, "why": "", "alike": None}, []


async def _found(a: dict, b: dict, res: dict, act: bool = True) -> None:
    eps = await _episodes(a["arr_name"], a["arr_parent_id"])
    by = {(e["seasonNumber"], e["episodeNumber"]): e for e in eps}
    ea = by.get((int(a["season"]), int(a["episode"]))) or {}
    eb = by.get((int(b["season"]), int(b["episode"]))) or {}
    w = judge(a, b, _ts(ea.get("airDateUtc")), _ts(eb.get("airDateUtc")))
    said, sure, moved = None, w is not None, []
    if w is None:
        said, moved = await asyncio.to_thread(_by_words, a, b, eps)
        w, sure = said["wrong"], bool(said["sure"] and not moved)
    # when nothing says, the one that arrived later is the one listed
    bad, good, ebad = (a, b, ea) if w == 0 or (w is None and a["first_seen"] >= b["first_seen"]) else (b, a, eb)
    heard = [x for x in res["points"] if x is not None]
    why = (f"same recording as {_tag(good)} ({sum(x >= HIT for x in heard)} of {len(heard)} clips match, "
           f"{min(heard):.2f}-{max(heard):.2f}")
    if res.get("body"):
        why += f"; {res['body']['share']:.0%} of the episode between intro and credits"
    if said and said.get("alike") is not None:
        why += f"; subtitles {said['alike']:.0%} alike"
    why += ")"
    if res.get("sweep"):
        why += ", found by the whole-season sweep"
    if said is None:
        why += f"; {_tag(good)} was here before {_tag(bad)} aired"
    elif w is None:
        why += " - could not tell which of the two is the wrong one" + (f": {said['why']}" if said["why"] else "")
    else:
        why += f". {'This' if sure else 'This is most likely'} {'is ' if sure else ''}the wrong one: {said['why']}"
    if moved:
        from .whichep import group
        why += (f". {group(bad['path']).upper()} looks numbered one off for this season - these too: "
                + ", ".join(f"E{n:02}" for n in moved))
    with cursor() as cur:
        # judged again, the answer can be the other file of the pair
        cur.execute("DELETE FROM same_episode WHERE file_id=? AND other_id=? AND certain=0 AND COALESCE(kept,0)=0",
                    (good["id"], bad["id"]))
        cur.execute(
            "INSERT INTO same_episode(file_id,other_id,path,title,why,arr_file_id,certain,at,kept,judged) "
            "VALUES(?,?,?,?,?,?,?,?,0,1) ON CONFLICT(file_id) DO UPDATE SET other_id=excluded.other_id, "
            "path=excluded.path, why=excluded.why, certain=excluded.certain, at=excluded.at, judged=1, "
            "kept=CASE WHEN same_episode.arr_file_id=excluded.arr_file_id THEN same_episode.kept ELSE 0 END, "
            "arr_file_id=excluded.arr_file_id",
            (bad["id"], good["id"], bad["path"], f"{bad['title']} {_tag(bad)}", why, bad["arr_file_id"],
             int(sure and act), time.time()))
    joblog.log(f"same episode: {bad['title']} {_tag(bad)} - {why}", "warn")
    if not act:
        return
    if sure and await _too_many(bad, ebad, why):
        return
    if sure:
        from . import integrity, remedy
        await remedy.auto([f for f in findings() if f["file_id"] == bad["id"]], KEY,
                          integrity.mode() == "auto")
    else:
        try:
            from . import userinput
            userinput.rows(fresh=True)
        except Exception:                                        # noqa: BLE001
            pass


async def judge_waiting() -> int:
    """The rows waiting on a person that were listed before whichep.py could
    say which file is wrong. Names the answer; never acts on an old row."""
    with cursor() as cur:
        rows = [dict(r) for r in cur.execute(
            "SELECT s.file_id, s.other_id, c.detail FROM same_episode s "
            "  JOIN files f ON f.id=s.file_id AND f.arr_file_id=s.arr_file_id "
            "  LEFT JOIN same_checked c ON (c.file_id=s.file_id AND c.other_id=s.other_id) "
            "                           OR (c.file_id=s.other_id AND c.other_id=s.file_id) "
            " WHERE s.certain=0 AND COALESCE(s.kept,0)=0 AND COALESCE(s.judged,0)=0 "
            "   AND f.state NOT IN ('deleted','duplicate') GROUP BY s.file_id")]
        files = {r["id"]: dict(r) for x in rows for i in (x["file_id"], x["other_id"])
                 for r in cur.execute(f"SELECT {_COLS} FROM files WHERE id=? AND state NOT IN ('deleted','duplicate')", (i,))}
    n = 0
    for x in rows:
        a, b = files.get(x["file_id"]), files.get(x["other_id"])
        if not a or not b:
            continue
        res = await asyncio.to_thread(compare, a, b)
        if res["verdict"] == "same":
            await _found(a, b, res, act=False)
            n += 1
        elif res["verdict"] == "different":
            with cursor() as cur:
                cur.execute("DELETE FROM same_episode WHERE file_id=?", (a["id"],))
    return n


REPEAT_N = 3                     # copies of one fake in a day before searching stops
REPEAT_REST_S = 24 * 3600.0


async def _too_many(bad: dict, ebad: dict, why: str) -> bool:
    """The third fake of one aired episode inside a day: every indexer is
    carrying the same mislabelled copy (FBI S09E08 - Amazon's own file was
    S09E07, and four groups posted it). Each replace fetched another copy of
    it. Delete this one and leave the episode unmonitored for a day."""
    with cursor() as cur:
        n = cur.execute("SELECT COUNT(*) n FROM same_episode WHERE title=? AND certain=1 AND at > ?",
                        (f"{bad['title']} {_tag(bad)}", time.time() - 86400)).fetchone()["n"]
    if n < REPEAT_N or not ebad.get("id") or not bad.get("arr_file_id"):
        return False
    from .arr import shared_client
    cl = shared_client(next(c for c in SETTINGS.arrs if c.name == bad["arr_name"]))
    until = time.time() + REPEAT_REST_S
    if ebad.get("monitored"):
        await cl._put("/episode/monitor", {"episodeIds": [ebad["id"]], "monitored": False})
        kv_set(HOLDS, json.dumps([h for h in _holds() if h["episode"] != ebad["id"]] + [
            {"arr": bad["arr_name"], "episode": ebad["id"], "air": _ts(ebad.get("airDateUtc")),
             "until": until, "at": time.time(), "title": f"{bad['title']} {_tag(bad)}"}]))
    grab = None
    try:
        from . import refetch
        p = await refetch.plan(int(bad["id"]), why)
        if p.get("grab_id") and not p.get("season_pack"):
            grab = (int(p["grab_id"]), p.get("release") or "")
    except Exception:                                            # noqa: BLE001
        pass
    try:
        await cl.delete_file(int(bad["arr_file_id"]))
    except Exception as e:                                       # noqa: BLE001
        joblog.log(f"same episode: could not delete {bad['title']} {_tag(bad)}: {e}", "warn")
        return True
    did = (f"deleted the file; the {n}th copy of the same fake today - every indexer has the "
           f"mislabelled one, so the episode is unmonitored until "
           + time.strftime("%d %b %H:%M", time.localtime(until)))
    if grab:
        # the name goes on the blocklist, so it is not fetched again tomorrow
        try:
            await cl.mark_failed(grab[0])
            did += f"; blocklisted {grab[1]!r}"
        except Exception as e:                                   # noqa: BLE001
            did += f"; could not blocklist {grab[1]!r}: {type(e).__name__}"
    with cursor() as cur:
        cur.execute("UPDATE files SET state='deleted', state_reason=?, updated_at=? WHERE id=?",
                    (f"rejected: {did}"[:400], time.time(), bad["id"]))
        cur.execute("INSERT INTO history(file_id,event,detail,at) VALUES(?,?,?,?)",
                    (bad["id"], "deleted", f"nuarr rejected this release — {why}: {did}"[:600], time.time()))
    joblog.log(f"same episode: {bad['title']} {_tag(bad)}: {did}", "warn")
    try:
        from . import plexqueue
        plexqueue.enqueue(bad["id"], bad["path"] or "", why="the release was rejected and deleted")
    except Exception:                                            # noqa: BLE001
        pass
    return True


# ------------------------------------------------------------- the panel ----
def findings(limit: int = 200) -> list[dict]:
    if not _READY:
        init()
    try:
        with cursor() as cur:
            return [{"file_id": r["file_id"], "kind": KIND, "path": r["path"], "title": r["title"],
                     "at": r["at"], "keep": True, "certain": bool(r["certain"]), "why": r["why"]}
                    for r in cur.execute(
                        "SELECT s.* FROM same_episode s JOIN files f ON f.id=s.file_id "
                        "  JOIN files o ON o.id=s.other_id "
                        " WHERE COALESCE(s.kept,0)=0 AND f.arr_file_id=s.arr_file_id "
                        "   AND f.state NOT IN ('deleted','duplicate') "
                        "   AND o.state NOT IN ('deleted','duplicate') "
                        " ORDER BY s.at DESC LIMIT ?", (int(limit),))]
    except Exception:                                            # noqa: BLE001
        return []


def keep(file_id: int) -> bool:
    if not _READY:
        init()
    with cursor() as cur:
        return bool(cur.execute("UPDATE same_episode SET kept=1 WHERE file_id=?", (int(file_id),)).rowcount)


_LEFT = {"at": 0.0, "n": 0}
_LEFT_LOCK = __import__("threading").Lock()


def _count_left() -> None:
    """Recount what is left - by ONE caller (audit 2026-12-01). Three page
    polls (workers, jobs, queue) all found the minute expired together and
    each ran the whole count at once; the rest now keep the last number."""
    if not _LEFT_LOCK.acquire(blocking=False):
        return
    try:
        if time.time() - _LEFT["at"] > 60:
            _LEFT.update(n=len(_pending(10 ** 9)), at=time.time())
    finally:
        _LEFT_LOCK.release()


def stats() -> dict:
    """The Janitor panel."""
    from . import idle, integrity
    if not _READY:
        init()
    if time.time() - _LEFT["at"] > 60:
        _count_left()
    with cursor() as cur:
        n = {r[0]: r[1] for r in cur.execute("SELECT verdict, COUNT(*) FROM same_checked GROUP BY 1")}
        last = [dict(r) for r in cur.execute(
            "SELECT c.at, c.verdict, c.detail, f.title, f.season, f.episode, o.episode AS other "
            "  FROM same_checked c JOIN files f ON f.id=c.file_id JOIN files o ON o.id=c.other_id "
            " ORDER BY c.at DESC LIMIT 12")]
        rows = [dict(r) for r in cur.execute(
            "SELECT s.*, f.state, f.arr_file_id AS now_id, o.state AS ostate, o.path AS opath, "
            "  (SELECT detail FROM remedy_log r WHERE r.file_id=s.file_id AND r.kind=? AND r.ok=1 "
            "    ORDER BY r.at DESC LIMIT 1) AS did, "
            "  (SELECT detail FROM remedy_log r WHERE r.file_id=s.file_id AND r.kind=? AND r.ok=0 "
            "    ORDER BY r.at DESC LIMIT 1) AS failed "
            "  FROM same_episode s LEFT JOIN files f ON f.id=s.file_id LEFT JOIN files o ON o.id=s.other_id "
            " ORDER BY s.at DESC LIMIT 100", (KIND, KIND))]
    out = []
    for r in rows:
        gone = r["state"] in (None, "deleted", "duplicate") or r["now_id"] != r["arr_file_id"]
        other_gone = r["ostate"] in (None, "deleted", "duplicate")
        st = ("removed" if r["did"] else "kept" if r["kept"] else "gone" if gone
              else "othergone" if other_gone else "auto" if r["certain"] else "yours")
        out.append({"file_id": r["file_id"], "title": r["title"], "path": r["path"], "other": r["opath"] or "",
                    "why": r["why"], "at": r["at"], "state": st, "did": r["did"] or "",
                    "failed": r["failed"] or ""})
    p = idle.progress(KEY)
    return {"on": enabled(), "mode": integrity.mode(), "back_days": BACK_DAYS, "hit": HIT,
            "compared": sum(n.values()), "unknown": n.get("unknown", 0), "left": _LEFT["n"],
            "rows": out, "holds": sorted(_holds(), key=lambda h: h["air"]),
            "last": [{**r, "points": json.loads(r["detail"] or "[]")} for r in last],
            "run": {k: p.get(k) for k in ("running", "paused", "paused_why", "now", "last_error", "secs_each")}
            | {"flight": [f.get("now") for f in p.get("flight") or []]}}


async def look_now() -> dict:
    from . import idle
    _LATER.clear()
    _LEFT["at"] = 0.0
    idle.bump(KEY)
    await release_holds()
    return await asyncio.to_thread(stats)


async def unhold(episode: int) -> dict:
    """Monitor a held episode now instead of when it airs."""
    from .arr import shared_client
    h = next((x for x in _holds() if x["episode"] == int(episode)), None)
    if not h:
        return {"ok": False, "why": "not held"}
    cl = shared_client(next(c for c in SETTINGS.arrs if c.name == h["arr"]))
    await cl._put("/episode/monitor", {"episodeIds": [h["episode"]], "monitored": True})
    kv_set(HOLDS, json.dumps([x for x in _holds() if x["episode"] != int(episode)]))
    joblog.log(f"same episode: {h['title']} monitored again by hand", "ok")
    return {"ok": True}


# ---------------------------------------------- an episode not aired yet ----
def _holds() -> list:
    try:
        return json.loads(kv_get(HOLDS) or "[]")
    except Exception:                                            # noqa: BLE001
        return []


_LATE: dict = {}                 # file id -> it arrived after its episode aired


def ban_name(row: dict) -> bool:
    """Was this posted after its episode aired? Only then is the name itself bad."""
    return bool(_LATE.get(int(row.get("id") or 0)))


async def reject_unaired(file_id: int, why: str) -> dict | None:
    """Delete the fake and leave the episode alone until it airs. None when
    the episode has aired - the caller then replaces it the usual way."""
    from .arr import shared_client
    with cursor() as cur:
        r = cur.execute("SELECT * FROM files WHERE id=?", (int(file_id),)).fetchone()
    row = dict(r) if r else None
    if not row or not row.get("arr_file_id"):
        return None
    ep = next((e for e in await _episodes(row["arr_name"], row["arr_parent_id"])
               if e.get("episodeFileId") == row["arr_file_id"]), None)
    air = _ts((ep or {}).get("airDateUtc"))
    _LATE[int(file_id)] = bool(air) and float(row["first_seen"] or 0) >= air
    if not ep or air <= time.time():
        return None
    cl = shared_client(next(c for c in SETTINGS.arrs if c.name == row["arr_name"]))
    was = bool(ep.get("monitored"))
    if was:
        await cl._put("/episode/monitor", {"episodeIds": [ep["id"]], "monitored": False})
        kv_set(HOLDS, json.dumps([h for h in _holds() if h["episode"] != ep["id"]] + [
            {"arr": row["arr_name"], "episode": ep["id"], "air": air, "at": time.time(),
             "title": f"{row['title']} {_tag(row)}"}]))
    await cl.delete_file(int(row["arr_file_id"]))
    did = ["deleted the file",
           "it has not aired, so nothing was searched for"
           + (" - unmonitored until " + time.strftime("%d %b %H:%M", time.localtime(air)) if was else "")]
    with cursor() as cur:
        cur.execute("UPDATE files SET state='deleted', state_reason=?, updated_at=? WHERE id=?",
                    (f"rejected: {'; '.join(did)}", time.time(), row["id"]))
        cur.execute("INSERT INTO history(file_id,event,detail,at) VALUES(?,?,?,?)",
                    (row["id"], "deleted", f"nuarr rejected this release — {why}: {'; '.join(did)}"[:600],
                     time.time()))
    joblog.log(f"same episode: {row['title']} {_tag(row)}: {'; '.join(did)}", "warn")
    try:
        from . import plexqueue
        plexqueue.enqueue(row["id"], row["path"] or "", why="the release was rejected and deleted")
    except Exception:                                            # noqa: BLE001
        pass
    return {"ok": True, "did": did, "title": row["title"], "path": row["path"]}


async def release_holds() -> int:
    """Monitor each held episode again once it airs. The date is asked for
    afresh: it moves."""
    from .arr import shared_client
    left, n = [], 0
    for h in _holds():
        try:
            cl = shared_client(next(c for c in SETTINGS.arrs if c.name == h["arr"]))
            try:
                e = await cl._get(f"/episode/{h['episode']}")
            except Exception as ex:                              # noqa: BLE001
                if getattr(getattr(ex, "response", None), "status_code", 0) == 404:
                    continue                                     # the episode is gone
                raise
            air = _ts(e.get("airDateUtc")) or h["air"]
            if air > time.time() or float(h.get("until") or 0) > time.time():
                left.append({**h, "air": air})
                continue
            await cl._put("/episode/monitor", {"episodeIds": [h["episode"]], "monitored": True})
            joblog.log(f"same episode: {h['title']} has aired - monitored again", "ok")
            n += 1
        except Exception:                                        # noqa: BLE001
            left.append(h)
    if n or left != _holds():
        kv_set(HOLDS, json.dumps(left))
    return n


async def _hold_loop() -> None:
    from . import schedules
    schedules.register("samecheck", "Episodes held until they air", "Library", 900,
                       what="Monitors an episode again once it airs, after a fake of it was deleted.")
    try:
        await judge_waiting()
    except Exception as e:                                       # noqa: BLE001
        joblog.log(f"same episode: judging what was waiting: {type(e).__name__}: {e}", "warn")
    while True:
        schedules.beat("samecheck")
        try:
            await asyncio.to_thread(prune_fp)
        except Exception:                                        # noqa: BLE001
            pass
        try:
            await release_holds()
        except Exception as e:                                   # noqa: BLE001
            joblog.log(f"same episode holds: {type(e).__name__}: {e}", "warn")
        await asyncio.sleep(900)


async def watch() -> None:
    global _LOOP
    from . import idle
    _LOOP = asyncio.get_running_loop()
    await asyncio.to_thread(init)
    await asyncio.sleep(200)
    asyncio.create_task(_hold_loop())
    await idle.run(KEY, TITLE, _pending, _do_one,
                   label=lambda p: (f"{p[0]['title']} {_tag(p[0])} = {_tag(p[1])}?"
                                    + ("" if _near(*p) else " (season sweep)"))[:120],
                   disk_of=lambda p: p[0].get("pool_disk") or "",
                   note_of=why_line,
                   system_name=TITLE, goto="/settings#janitor@samBox")


def worker_row() -> dict:
    """This check as a lane in the Processing system: running, waiting, its switch."""
    from . import idle
    p = idle.progress(KEY)
    doing = next(iter(_DOING.values()), "")
    run = bool(p.get("running")) or bool(doing)
    try:
        # COUNTED ONCE A MINUTE, AND THE MINUTE IS REMEMBERED. This row is in
        # the jobs feed every page asks for every 2 s; it compared against
        # _LEFT["at"] and never set it, so the whole list was counted on every
        # poll (0.36 s of database each, measured 2026-11-27).
        if time.time() - _LEFT["at"] > 60:
            _count_left()
        left = _LEFT["n"]
    except Exception:                                            # noqa: BLE001
        left = 0
    return {"key": KEY, "pool": "same", "label": TITLE, "running": 1 if run else 0, "cap": 1,
            "paused": not enabled(), "now": (doing or ("listening" if run else ""))[:110],
            "queued": int(left),
            "hint": ((f"Now: {doing}. " if doing else "")
                     + "Listens to each new episode next to its neighbours, then screens it against every "
                       "other episode of its season, and finds one that is really another episode under "
                       "a new name. A new arrival is checked before any other work; the rest only while "
                       "the machine is quiet. Its results are on Settings - Janitor.")}
