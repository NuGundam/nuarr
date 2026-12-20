r"""nuarr - measure whether a file's text subtitles keep time with its speech.

Run as a child process (python -m app.subtiming_worker --src FILE), so an
hour of decoded audio and the speech detector never sit in the web server.
Prints one JSON object on stdout.

HOW IT MEASURES
---------------
1. The audio is decoded to 16 kHz mono and Silero's voice detector (shipped
   with faster-whisper, CPU only) marks where somebody is speaking.
2. Each text track's spoken cues - not "[door creaks]", not "♪", not an ASS
   sign that is pinned to a spot on the screen - become an on/off signal.
3. The two signals are lined up. A subtitle that keeps time rises and falls
   with the speech; one that is late does the same thing a little later.

WHAT IT LOOKS FOR. Two faults account for nearly every subtitle that is "out
of sync" without being for another cut:
   a FIXED OFFSET  every line late (or early) by the same amount, and
   a DRIFT         in step at the start, further out every minute - the
                   subtitle was timed against a copy running at another frame
                   rate (24 vs 23.976 is 1 part in 1001, 25 vs 24 is 4 %).
So every known rate is tried with every offset over the whole file, the best
is kept, and then the episode is cut into five-minute slices and each slice
is lined up again on its own: BEFORE (as it is) and AFTER (with the
correction). Only a correction that brings every slice into step counts as a
fix. What is left over - a different cut, a missing scene, a re-edit -
gets one more look: the file heard end to end and the track cut into
stretches with one offset each (pw_stage, "piecewise"). Only when that map
brings every slice into step is it offered; otherwise the track is reported
as one this cannot straighten.

--check-only measures as the file is (no model search); it is what the
caller runs on the rebuilt file to prove the fix took.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys

import numpy as np

SR = 16000
STEP = 0.02                  # fine grid: 20 ms
COARSE = 0.1                 # whole-file search grid
MAX_OFFSET = 30.0            # whole-file offsets tried, seconds either way
WIN = 300.0                  # slice length
WIN_RANGE = 3.0              # a slice is searched this far either way
MIN_CUES = 80
# A LONG FILE IS LISTENED TO IN SAMPLES. Decoding the audio means reading the
# whole container, video and all - a 4K remux is 60 GB off a pool disk. Past
# FULL_UP_TO the file is heard at SAMPLES places of SAMPLE_S each, spread end
# to end: plenty to see an offset, and a drift shows across them just the same.
FULL_UP_TO = 1800.0
SAMPLES = 8
SAMPLE_S = 240.0
WINDOWS: list = []           # (start, end) seconds that were heard / are judged
MASK = np.zeros(0, np.float32)
TEXT = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text"}
# (factor, name): subtitle time x factor = the right time
RATES = [(1.0, ""),
         (1000 / 1001, "timed for 24 fps, video 23.976"),
         (1001 / 1000, "timed for 23.976 fps, video 24"),
         (24 / 25, "timed for 25 fps (PAL), video 24"),
         (25 / 24, "timed for 24 fps, video 25 (PAL)"),
         (24000 / 1001 / 25, "timed for 25 fps (PAL), video 23.976"),
         (25 / (24000 / 1001), "timed for 23.976 fps, video 25 (PAL)")]
SIGN_STYLE = re.compile(r"sign|song|karaoke|kara|\bop\b|\bed\b|opening|ending|title|note|insert|logo|caption|eyecatch|preview", re.I)
SOUND_ONLY = re.compile(r"^\s*([\[\(].*[\]\)]|[♪♫#].*|.*[♪♫])\s*$", re.S)
NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def _ff() -> tuple[str, str]:
    d = r"C:\ProgramData\nuarr\ffmpeg\bin"
    ff, fp = os.path.join(d, "ffmpeg.exe"), os.path.join(d, "ffprobe.exe")
    return (ff if os.path.exists(ff) else "ffmpeg"), (fp if os.path.exists(fp) else "ffprobe")


def _run(args, text=True, timeout=1800):
    return subprocess.run(args, capture_output=True, timeout=timeout, creationflags=NO_WINDOW, stdin=subprocess.DEVNULL,
                          **({"text": True, "encoding": "utf-8", "errors": "replace"} if text else {}))


def probe(src: str) -> dict:
    _, fp = _ff()
    r = _run([fp, "-v", "quiet", "-print_format", "json", "-show_streams", "-show_format", src], timeout=180)
    return json.loads(r.stdout or "{}")


def plan_windows(dur: float) -> tuple[list, bool]:
    """(windows, sampled). Short files: every five minutes, heard whole.
    Long files: SAMPLES pieces spread from end to end."""
    if dur <= FULL_UP_TO:
        w, t = [], 0.0
        while t < dur - 60:
            w.append((t, min(dur, t + WIN)))
            t += WIN
        return w, False
    gap = dur / SAMPLES
    return [(max(0.0, gap * (i + 0.5) - SAMPLE_S / 2), min(dur, gap * (i + 0.5) + SAMPLE_S / 2))
            for i in range(SAMPLES)], True


def _ts(h, m, s, f) -> float:
    return int(h) * 3600 + int(m) * 60 + int(s) + int(f) / (1000 if len(f) == 3 else 100)


def _parse(txt: str, codec: str, t0: float = 0.0) -> list:
    """(start, end) of every line that is somebody speaking, t0 added."""
    out = []
    if codec in ("ass", "ssa"):
        fmt = None
        for line in txt.splitlines():
            if line.startswith("Format:") and fmt is None and "Start" in line and "Text" in line:
                fmt = [x.strip().lower() for x in line[7:].split(",")]
            if not line.startswith("Dialogue:") or not fmt:
                continue
            parts = line[9:].split(",", len(fmt) - 1)
            if len(parts) < len(fmt):
                continue
            row = dict(zip(fmt, parts))
            body = row.get("text", "")
            if SIGN_STYLE.search(row.get("style", "")) or re.search(r"\\(pos|move|p[1-9])", body):
                continue
            plain = re.sub(r"\{[^}]*\}", "", body).replace("\\N", " ").strip()
            if not plain or SOUND_ONLY.match(plain):
                continue
            m1 = re.match(r"(\d+):(\d+):(\d+)\.(\d+)", row.get("start", "").strip())
            m2 = re.match(r"(\d+):(\d+):(\d+)\.(\d+)", row.get("end", "").strip())
            if m1 and m2:
                out.append((t0 + _ts(*m1.groups()), t0 + _ts(*m2.groups())))
    else:
        for blk in re.split(r"\n\s*\n", txt.replace("\r", "")):
            m = re.search(r"(\d+):(\d+):(\d+)[,.](\d+) --> (\d+):(\d+):(\d+)[,.](\d+)", blk)
            if not m:
                continue
            body = re.sub(r"<[^>]+>|\{[^}]*\}", "", blk[m.end():]).strip()
            # "[DOOR CREAKS]" and "♪ music ♪" are not speech; "JOHN: hi" is
            body = re.sub(r"^[\[\(][^\]\)]*[\]\)]\s*", "", body)
            if not body or SOUND_ONLY.match(body):
                continue
            g = m.groups()
            out.append((t0 + _ts(*g[:4]), t0 + _ts(*g[4:])))
    return [(a, b) for a, b in out if b > a]


def cue_pieces(dur: float, sampled: bool, ks=None) -> list:
    """What to read of the subtitles. Whole files: all of it, once. Sampled:
    the stretches that can land in a heard window under any correction tried
    - each window, mapped back through each distinct rate, 35 s either side
    for the offset - merged where they overlap."""
    if not sampled:
        return [(0.0, dur)]
    ks = sorted(ks or {round(k, 2) for k, _ in RATES})
    iv = sorted((max(0.0, a / k - (MAX_OFFSET + 5)), min(dur, b / k + MAX_OFFSET + 5))
                for a, b in WINDOWS for k in ks)
    out = []
    for a, b in iv:
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def on_clock(t0: float = 0.0) -> list:
    """Raw sound that starts where the file says it does, silence put back
    before a late start - see ON_CLOCK in submake_worker. Only for a cut that
    begins at 0: one that begins later is on the clock already, and under
    -copyts this filter made 490 s out of a 90 s piece (measured)."""
    return [] if t0 > 0 else ["-af", f"aresample={SR}:async=1:first_pts=0"]


def _vad_file(fp: str, t0: float, sp: np.ndarray) -> None:
    from faster_whisper.vad import get_speech_timestamps, VadOptions
    opts = VadOptions(min_silence_duration_ms=200, speech_pad_ms=30)
    n = len(sp)
    base = t0
    with open(fp, "rb") as f:
        while True:
            buf = f.read(SR * 600 * 2)
            if not buf:
                break
            a = np.frombuffer(buf[: len(buf) // 2 * 2], np.int16).astype(np.float32) / 32768
            for t in get_speech_timestamps(a, opts):
                i, j = int((base + t["start"] / SR) / STEP), int((base + t["end"] / SR) / STEP)
                sp[max(0, i):min(n, j)] = 1
            base += len(a) / SR


def read_all(src: str, dur: float, pieces: list, a_list: list, tracks: list) -> tuple[dict, dict]:
    """ONE READ PER PIECE FOR EVERYTHING. Decoding audio and pulling a
    subtitle out both mean reading the container, video and all; done
    separately a 4K film was read three or four times over. One ffmpeg per
    piece writes every audio language and every text track at once.
    Returns ({audio_ord: speech}, {sub_ord: cues})."""
    import tempfile
    ff, _ = _ff()
    n = int(dur / STEP) + 2
    sps = {i: np.zeros(n, np.float32) for i, _ in a_list}
    got = {t["ord"]: set() for t in tracks}
    with tempfile.TemporaryDirectory(prefix="nuarr_stm_") as d:
        for pi, (t0, t1) in enumerate(pieces):
            print(f"PROG {pi}/{len(pieces)} method 1 · pattern check - listening, piece {pi + 1} of {len(pieces)}",
                  file=sys.stderr, flush=True)
            # -copyts: a seek lands on the keyframe before t0, and without it a
            # subtitle's clock starts at its first packet after that keyframe -
            # 1.3 s wrong on Blue Skies. With it every time is the file's own;
            # the audio still starts exactly at t0 and -to ends both at t1.
            args = [ff, "-v", "error", "-nostdin", "-y", "-copyts"]
            if t0 > 0:
                args += ["-ss", f"{t0:.3f}"]
            args += ["-i", src]
            L = f"{t1:.3f}"
            for i, _ in a_list:
                args += ["-map", f"0:a:{i}", "-to", L] + on_clock(t0) + ["-ac", "1", "-ar", str(SR), "-f", "s16le",
                         os.path.join(d, f"a{i}.raw")]
            outs = []
            for t in tracks:
                ass = t["codec"] in ("ass", "ssa")
                fp = os.path.join(d, f"s{t['ord']}.{'ass' if ass else 'srt'}")
                args += ["-map", f"0:s:{t['ord']}", "-to", L, "-c:s", "ass" if ass else "srt",
                         "-f", "ass" if ass else "srt", fp]
                outs.append((t, fp))
            _run(args)
            for i, _ in a_list:
                fp = os.path.join(d, f"a{i}.raw")
                if os.path.exists(fp):
                    _vad_file(fp, t0, sps[i])
                    os.remove(fp)
            for t, fp in outs:
                try:
                    txt = io.open(fp, encoding="utf-8", errors="replace").read()
                    os.remove(fp)
                except OSError:
                    continue
                got[t["ord"]].update((round(a, 3), round(b, 3)) for a, b in _parse(txt, t["codec"], 0.0))
    return sps, {k: sorted(v) for k, v in got.items()}


def cues_all(src: str, tracks: list, pieces: list) -> dict:
    """{ord: cues} for every track, ONE ffmpeg per piece for all of them -
    pulling a subtitle out reads the container end to end, and doing that once
    per track was most of the time on a file with several. A seek (-ss before
    -i) gives timestamps counted from the seek point; t0 is added back."""
    import tempfile
    ff, _ = _ff()
    got = {t["ord"]: set() for t in tracks}
    with tempfile.TemporaryDirectory(prefix="nuarr_stm_") as d:
        for pi, (t0, t1) in enumerate(pieces):
            print(f"PROG {pi}/{len(pieces)} method 1 · pattern check - listening, piece {pi + 1} of {len(pieces)}",
                  file=sys.stderr, flush=True)
            # -copyts: a seek lands on the keyframe before t0, and without it a
            # subtitle's clock starts at its first packet after that keyframe -
            # 1.3 s wrong on Blue Skies. With it every time is the file's own;
            # the audio still starts exactly at t0 and -to ends both at t1.
            args = [ff, "-v", "error", "-nostdin", "-y", "-copyts"]
            if t0 > 0:
                args += ["-ss", f"{t0:.3f}"]
            args += ["-i", src]
            outs = []
            for t in tracks:
                ass = t["codec"] in ("ass", "ssa")
                fp = os.path.join(d, f"{t['ord']}.{'ass' if ass else 'srt'}")
                args += ["-map", f"0:s:{t['ord']}", "-to", f"{t1:.3f}", "-c:s", "ass" if ass else "srt",
                         "-f", "ass" if ass else "srt", fp]
                outs.append((t, fp))
            _run(args)
            for t, fp in outs:
                try:
                    txt = io.open(fp, encoding="utf-8", errors="replace").read()
                except OSError:
                    continue
                got[t["ord"]].update((round(a, 3), round(b, 3)) for a, b in _parse(txt, t["codec"], 0.0))
    return {k: sorted(v) for k, v in got.items()}


def _raster(cs, k: float, d: float, n: int, step: float) -> np.ndarray:
    s = np.zeros(n, np.float32)
    for a, b in cs:
        i, j = int((a * k + d) / step), int((b * k + d) / step)
        if j > 0 and i < n:
            s[max(0, i):min(n, j)] = 1
    return s


def _xcorr(sp: np.ndarray, sub: np.ndarray, lag: int):
    """Pearson correlation of speech with the subtitle signal moved by each
    lag in [-lag, lag] bins (positive = the subtitle is LATE by that much). FFT, so
    a whole hour is as cheap as a slice."""
    m = MASK_FOR(len(sp))
    frac = max(1e-6, float(m.mean()))
    x = (sp - sp[m > 0].mean()) * m if m.any() else sp - sp.mean()
    y = sub - sub.mean()
    nx, ny = np.linalg.norm(x), np.linalg.norm(y) * np.sqrt(frac)
    if nx == 0 or ny == 0:
        return np.zeros(2 * lag + 1)
    L = 1 << int(np.ceil(np.log2(len(x) + len(y))))
    c = np.fft.irfft(np.fft.rfft(y, L) * np.conj(np.fft.rfft(x, L)), L)
    # c[k] = sum y[t+k] x[t] -> y shifted by k matches x: subtitle LATE by k
    idx = np.r_[np.arange(-lag, 0) % L, np.arange(0, lag + 1)]
    return c[idx] / (nx * ny)


def MASK_FOR(n: int) -> np.ndarray:
    """The heard mask at this grid's length (the coarse grid is 5x shorter)."""
    if not len(MASK):
        return np.ones(n, np.float32)
    if len(MASK) >= n and len(MASK) < n + 4:
        return MASK[:n]
    f = int(round(len(MASK) / n)) or 1
    m = _down(MASK, f)[:n]
    return np.pad(m, (0, max(0, n - len(m))))


def _r(sp: np.ndarray, sub: np.ndarray) -> float:
    """Pearson correlation over what was heard - the honest score."""
    m = MASK_FOR(len(sp)) > 0
    x, y = sp[m], sub[m]
    x, y = x - x.mean(), y - y.mean()
    d = np.linalg.norm(x) * np.linalg.norm(y)
    return float(np.dot(x, y) / d) if d else 0.0


def _down(sp: np.ndarray, f: int) -> np.ndarray:
    m = len(sp) // f * f
    return sp[:m].reshape(-1, f).mean(axis=1)


def slices(sp: np.ndarray, cs, k: float, d: float, dur: float) -> list:
    """Each slice (five minutes, or one heard sample) lined up on its own: how
    late the subtitle is there (seconds, + = late) and how clearly it lines up."""
    n = len(sp)
    sub = _raster(cs, k, d, n, STEP)
    lag = int(WIN_RANGE / STEP)
    out = []
    for t, t1 in WINDOWS:
        # SCORED INSIDE WHAT WAS READ. A sampled file has no subtitle beyond
        # its pieces, so a shift that reached past the edge would be scored
        # against nothing and could invent a match; the score is taken over
        # the piece less the search range at each end, so every shift tried
        # stays inside lines that were actually read.
        a, b = int(t / STEP) + lag, min(n, int(t1 / STEP)) - lag
        x = sp[a:b]
        cues_in = sum(1 for c0, c1 in cs if a * STEP <= c0 * k + d < b * STEP)
        ln = round((t1 - t) / 60, 1)
        if x.sum() * STEP < min(20, (t1 - t) / 10) or cues_in < 8:
            out.append({"t": round(t / 60, 1), "len": ln, "late": None, "r": 0.0, "cues": cues_in})
            continue
        best, bl = -2.0, 0
        xc = x - x.mean()
        nx = np.linalg.norm(xc)
        rs = {}
        for L in range(-lag, lag + 1):
            if a + L < 0 or b + L > n:
                continue
            y = sub[a + L:b + L]
            yc = y - y.mean()
            ny = np.linalg.norm(yc)
            if ny == 0:
                continue
            r = float(np.dot(xc, yc) / (nx * ny))
            rs[L] = r
            if r > best:
                best, bl = r, L
        # HOW CLEAR THE ANSWER IS: the best match against the best one at
        # least 0.6 s away. Music, a quiet scene, a cue every few seconds -
        # the peak there is no taller than its neighbours and means nothing.
        far = [r for L, r in rs.items() if abs(L - bl) * STEP > 0.6]
        margin = best - max(far) if far else 0.0
        edge = abs(bl) >= lag - 1
        out.append({"t": round(t / 60, 1), "len": ln, "late": round(bl * STEP, 2), "r": round(best, 3),
                    "margin": round(margin, 3), "edge": edge, "cues": cues_in})
    return out


def _sum(sl: list, min_r: float = 0.12) -> dict:
    # a slice counts when its peak is real: a fair match, and either clearly
    # taller than any other shift or pinned at the end of the range (further
    # out than the search reaches - which is itself the answer)
    good = [s for s in sl if s["late"] is not None and s["r"] >= min_r
            and (s.get("margin", 1) >= 0.03 or s.get("edge") or s["r"] >= 0.45)]
    if not good:
        return {"n": 0, "median_abs": None, "within": 0.0}
    ab = np.array([abs(s["late"]) for s in good])
    return {"n": len(good), "median_abs": round(float(np.median(ab)), 2),
            "within": round(float((ab <= 0.3).mean()), 2),
            "first": good[0]["late"], "last": good[-1]["late"],
            "worst": max(good, key=lambda s: abs(s["late"]))["late"],
            "worst_at": (lambda w: w["t"] + w.get("len", 5) / 2)(max(good, key=lambda s: abs(s["late"])))}


def measure_track(sp: np.ndarray, cs: list, dur: float, search: bool) -> dict:
    n = len(sp)
    f = int(round(COARSE / STEP))
    spc = _down(sp, f)
    lagc = int(MAX_OFFSET / COARSE)
    base_r = _r(sp, _raster(cs, 1.0, 0.0, n, STEP))
    out = {"r_before": round(base_r, 3)}
    before = slices(sp, cs, 1.0, 0.0, dur)
    out["before"] = before
    out["before_sum"] = _sum(before)
    if not search:
        return out
    best = (-9.0, 1.0, "", 0.0)
    rates = list(RATES)
    fit = _fit_drift(before)
    if fit is not None:
        rates.append(fit)
    for k, name in rates:
        c = _xcorr(spc, _down(_raster(cs, k, 0.0, n, STEP), f), lagc)
        i = int(np.argmax(c))
        # another rate has to beat "as it is" clearly, not by noise
        if c[i] > best[0] + (0.0 if k == 1.0 else 0.01):
            # lag i-lagc bins: subtitle late by that much -> correct by moving it earlier
            best = (float(c[i]), k, name, -(i - lagc) * COARSE)
    r, k, name, d = best
    # fine offset, 20 ms, a second either way of the coarse answer
    fl = int(1.0 / STEP)
    c = _xcorr(sp, _raster(cs, k, d, n, STEP), fl)
    i = int(np.argmax(c))
    d = round(d - (i - fl) * STEP, 3)
    after = slices(sp, cs, k, d, dur)
    out.update(rate=k, rate_name=name, offset=d, r_after=round(_r(sp, _raster(cs, k, d, n, STEP)), 3),
               after=after, after_sum=_sum(after))
    return out


def _fit_drift(before: list):
    """A straight line through how late each slice is: the subtitle runs at
    a rate of its own - a cut a few frames different, a conversion done with
    the wrong figure. Not a rate in the table, but mkvmerge applies any
    ratio. Only offered when the slope is real and the line fits."""
    good = [s for s in before if s["late"] is not None and s["r"] >= 0.2
            and (s.get("margin", 1) >= 0.03 or s["r"] >= 0.45) and not s.get("edge")]
    if len(good) < 4:
        return None
    t = np.array([s["t"] * 60 + s.get("len", 5) * 30 for s in good])
    y = np.array([s["late"] for s in good])
    w = np.array([s["r"] for s in good])
    A = np.vstack([np.ones_like(t), t]).T * w[:, None]
    try:
        (a, b), *_ = np.linalg.lstsq(A, y * w, rcond=None)
    except Exception:                                            # noqa: BLE001
        return None
    resid = y - (a + b * t)
    if abs(b) < 2e-5 or abs(b) > 0.06 or np.median(np.abs(resid)) > 0.3:
        return None
    k = 1.0 / (1.0 + b)
    if any(abs(k - kk) < 5e-5 for kk, _ in RATES):
        return None
    return (k, f"runs {abs(b) * 100:.3f}% {'slow' if b > 0 else 'fast'} - a fitted drift")


def judge(m: dict) -> tuple[str, str]:
    """ok | offset | drift | messy | unsure, and the sentence that says why."""
    b, a = m["before_sum"], m.get("after_sum") or {}
    k, d = m.get("rate", 1.0), m.get("offset", 0.0)
    heard = sum(1 for x in (m.get("after") or m.get("before") or []) if x["late"] is not None)
    am = a.get("median_abs")
    bm = b.get("median_abs")
    # IN STEP AFTER THE CORRECTION: enough slices judged, the typical slice
    # within 0.2 s (a subtitle's own scatter is that much), three in four
    # within 0.3 s, and clearly better than it was. A perfect 0.0 counts - it
    # was once read as "no data" and two perfect corrections were thrown away.
    fixed = (a.get("n", 0) >= max(2, int(0.6 * heard)) and am is not None and am <= 0.2
             and a.get("within", 0) >= 0.75 and (m.get("r_after") or 0) >= m["r_before"] + 0.01
             and (bm is None or am <= max(0.1, bm * 0.6)))
    # NOTHING LINES UP AS IT IS - which is what a 4 % drift looks like, and
    # also what a track with no real dialogue looks like. A correction that
    # brings every slice into step tells the two apart.
    if not b["n"] and not fixed:
        return "unsure", "the speech and the lines barely line up anywhere - too little talk, or music over it"
    bad_before = not b["n"] or (b["median_abs"] or 0) >= 0.4 or b["within"] < 0.6
    if not bad_before and (k == 1.0 and abs(d) < 0.35):
        return "ok", (f"in step - lines start within {b['median_abs']:.2f}s of the speech"
                      if b["median_abs"] is not None else "in step")
    if fixed and k != 1.0:
        return "drift", ((f"in step at the start, {b.get('worst', 0):+.1f}s out by minute {b.get('worst_at', 0):.0f} - "
                          if b["n"] else "further out every minute - ")
                         + f"{m['rate_name']}; corrected every slice is within {a['median_abs']:.2f}s")
    if fixed and abs(d) >= 0.3:
        return "offset", (f"every line {'late' if d < 0 else 'early'} by {abs(d):.2f}s; "
                          f"moved, every slice is within {a['median_abs']:.2f}s")
    if not bad_before:
        return "ok", "close enough - no correction does better"
    # EARLY IS FINE, LATE IS NOT. Erik, 2026-11-02, over the Vox Machina
    # tracks: every line 0.1-0.6 s early by a different amount, which no
    # shift fixes - "fine if they are a bit early, I just don't want them
    # late". A track that never runs late (no slice past +0.25 s) and is never
    # more than 1.2 s early is left as it is and counted in step.
    heard_b = [x["late"] for x in (m.get("before") or []) if x["late"] is not None and (x.get("r") or 0) >= 0.2]
    if len(heard_b) >= 2 and max(heard_b) <= 0.25 and min(heard_b) >= -1.2:
        return "ok", (f"a bit early in places (up to {abs(min(heard_b)):.2f}s), never late - "
                      "left as it is")
    return "messy", ("out of step in places but no single shift or frame-rate correction fixes it "
                     "(another cut of the episode, a missing scene) - left alone")


# ------------------------------------------------------------ piecewise ----
# TIMED TO ANOTHER CUT. A track that is early for ten minutes, in step for
# ten and late for the rest was made for a copy with a different edit - an
# extra recap, a scene cut short, an ad break removed. No one shift or rate
# fits it, so until now it was "messy" and left alone. Here the file is heard
# END TO END (not in samples), a 90-second slice at a time, the slices are
# grouped into stretches of one offset each, every stretch gets its own
# shift (and rate, when it is long enough to show one), each break between
# two stretches is placed where the subtitles themselves have a gap, and the
# whole map is proved against the speech before it is offered. The fixer
# rewrites the cue times with that map (mkvmerge's --sync is one line only).
PW_WIN = 90.0                # a slice for the close look
PW_JUMP = 0.35               # neighbours this far apart are different stretches
PW_MAX_DUR = 5400.0          # hear the whole file only up to 90 minutes


def _pw_short(as_: dict, bs: dict, heard: int, r0: float, r1: float) -> str:
    """Which acceptance test the corrected track failed, in words - "9% of
    slices stay out" read as a pass when the miss was one slice 1.4 s out."""
    out = []
    if as_.get("n", 0) < max(2, int(0.6 * heard)):
        out.append(f"only {as_.get('n', 0)} of {heard} slices could be judged after")
    if as_.get("median_abs") is not None and as_["median_abs"] > 0.2:
        out.append(f"the typical slice is still {as_['median_abs']:.2f}s out")
    if as_.get("within", 0) < 0.85:
        out.append(f"{int(round((1 - as_.get('within', 0)) * 100))}% of slices stay out")
    if abs(as_.get("worst") or 0) > 0.6:
        out.append(f"one slice is still {as_['worst']:+.1f}s out")
    if r1 < r0 + 0.01:
        out.append("it matches the speech no better than before")
    if (not out and bs.get("median_abs") is not None and as_.get("median_abs") is not None
            and as_["median_abs"] > max(0.1, bs["median_abs"] * 0.6)):
        out.append(f"it only gets from {bs['median_abs']:.2f}s to {as_['median_abs']:.2f}s")
    return ", ".join(out) or "it does not pass the check"


def pw_windows(dur: float) -> list:
    w, t = [], 0.0
    while t < dur - 30:
        w.append((t, min(dur, t + PW_WIN)))
        t += PW_WIN
    return w


def _pw_good(sl: list) -> list:
    return [s for s in sl if s["late"] is not None and s["r"] >= 0.2
            and (s.get("margin", 1) >= 0.03 or s["r"] >= 0.45) and not s.get("edge")]


def pw_segments(sl: list) -> list:
    """The good slices grouped into stretches of one offset each. A slice that
    disagrees with its stretch starts a new one only when the next good slice
    agrees with it; alone, it is noise and is skipped."""
    good = _pw_good(sl)
    segs: list = []
    for i, s in enumerate(good):
        if segs and abs(s["late"] - float(np.median([x["late"] for x in segs[-1][-3:]]))) <= PW_JUMP:
            segs[-1].append(s)
            continue
        nxt = good[i + 1] if i + 1 < len(good) else None
        strong = s["r"] >= 0.45 and s.get("margin", 0) >= 0.15
        if not segs or (nxt is not None and abs(nxt["late"] - s["late"]) <= 0.3) or (nxt is None and strong):
            segs.append([s])
    # A STRETCH OF ONE SLICE stands only at the very start or the very end -
    # the last 90 s of Blue Skies S01E02 were 1.5 s late with nothing after
    # them to agree - and only when its match is unmistakable.
    return [g for g in segs if len(g) >= 2 or (g[0]["r"] >= 0.45 and g[0].get("margin", 0) >= 0.15)]


def pw_fit(seg: list) -> tuple[float, float]:
    """(k, d) so that cue time x k + d is in step for this stretch: a plain
    shift, or a shift and a rate when the stretch is long and a line through
    its slices fits clearly better than a flat one."""
    t = np.array([s["t"] * 60 + s.get("len", 1.5) * 30 for s in seg])
    y = np.array([s["late"] for s in seg])
    w = np.array([s["r"] for s in seg])
    k, d = 1.0, -float(np.median(y))
    if len(seg) >= 4:
        A = np.vstack([np.ones_like(t), t]).T * w[:, None]
        try:
            (a, b), *_ = np.linalg.lstsq(A, y * w, rcond=None)
        except Exception:                                        # noqa: BLE001
            return k, d
        flat = float(np.median(np.abs(y - np.median(y))))
        line = float(np.median(np.abs(y - (a + b * t))))
        if 2e-5 <= abs(b) <= 0.06 and line < flat * 0.7:
            k, d = 1.0 - b, -float(a)
    return k, round(d, 3)


def _pear(x: np.ndarray, y: np.ndarray) -> float:
    x, y = x - x.mean(), y - y.mean()
    d = np.linalg.norm(x) * np.linalg.norm(y)
    return float(np.dot(x, y) / d) if d else 0.0


def pw_break(sp: np.ndarray, cs: list, lo: float, hi: float, pa: dict, pb: dict) -> float:
    """Where stretch A ends and B begins (in subtitle time), between lo and
    hi: the point that lines the cues up best when A's map is used before it
    and B's after - then snapped to the nearest gap in the lines, since a cut
    falls between two lines, not inside one."""
    n = len(sp)
    a0, a1 = max(0, int((lo - 10) / STEP)), min(n, int((hi + 10) / STEP))
    x = sp[a0:a1]
    near = [(a, b) for a, b in cs if lo - 40 < a < hi + 40]
    best, bt = -2.0, (lo + hi) / 2
    for T in np.arange(lo, hi + 1e-6, 2.0):
        s = np.zeros(a1 - a0, np.float32)
        for a, b in near:
            p = pa if a < T else pb
            i, j = int((a * p["k"] + p["d"]) / STEP) - a0, int((b * p["k"] + p["d"]) / STEP) - a0
            if j > 0 and i < len(s):
                s[max(0, i):min(len(s), j)] = 1
        r = _pear(x, s) if x.any() and s.any() else -1.0
        if r > best:
            best, bt = r, float(T)
    gaps = [((c0[1] + c1[0]) / 2, c1[0] - c0[1]) for c0, c1 in zip(cs, cs[1:])
            if c1[0] - c0[1] >= 1.0 and abs((c0[1] + c1[0]) / 2 - bt) <= 12]
    if gaps:
        bt = max(gaps, key=lambda g: g[1])[0]
    return round(bt, 2)


def pw_apply(cs: list, pieces: list) -> list:
    """Every cue moved by the piece its start falls in; a cue that would then
    start before the one ahead of it ends (a step the other way) is held back
    to just after it."""
    out, prev_end = [], -1e9
    for a, b in cs:
        p = next(p for p in pieces if p["to"] is None or a < p["to"])
        na, nb = a * p["k"] + p["d"], b * p["k"] + p["d"]
        if na < prev_end + 0.001:
            na = prev_end + 0.001
        nb = max(nb, na + 0.3)
        out.append((na, nb))
        prev_end = nb
    return out


def pw_orphans(sp: np.ndarray, mapped: list, cs: list, bounds: list) -> list:
    """Starts (original time) of lines nobody says: a run of six or more cues
    over at least 20 s with no speech within a second of any of them, next
    to a break - a scene this cut does not have. Anything less is left."""
    n = len(sp)
    silent = []
    for a, b in mapped:
        i, j = max(0, int((a - 1.0) / STEP)), min(n, int((b + 1.0) / STEP))
        silent.append(not sp[i:j].any())
    drop: list = []
    i = 0
    while i < len(silent):
        if not silent[i]:
            i += 1
            continue
        j = i
        while j < len(silent) and silent[j]:
            j += 1
        span = mapped[j - 1][1] - mapped[i][0]
        if j - i >= 6 and span >= 20 and any(abs(T - cs[i][0]) < 60 or abs(T - cs[j - 1][1]) < 60 for T in bounds):
            drop.extend(round(cs[k][0], 3) for k in range(i, j))
        i = j
    return drop


def _mmss(t: float) -> str:
    return f"{int(t // 60)}:{int(t % 60):02d}"


def pw_measure(sp: np.ndarray, cs: list, dur: float) -> dict | None:
    """The piecewise map for one track, proved, or None when the slices do
    not fall into two or more stretches or the map does not bring them into
    step. WINDOWS/MASK must already be the dense, whole-file ones."""
    before = slices(sp, cs, 1.0, 0.0, dur)
    segs = pw_segments(before)
    if len(segs) < 2:
        return None
    fits = [pw_fit(g) for g in segs]
    # A STRETCH IS ONE OFFSET, OR IT IS NOTHING. Sonic Underground S01E37's
    # slices went 0, +0.6, 0, +1.0, 0, +0.4 - a scattered track, not two
    # cuts - yet grouped into two stretches whose medians hid the scatter.
    # A stretch whose slices sit more than 0.25 s from their own fit is noise.
    for g, (k, d) in zip(segs, fits):
        res = [abs(s["late"] - (s["t"] * 60 + s.get("len", 1.5) * 30) * (1 - k) + d) for s in g]
        if len(g) >= 2 and float(np.median(res)) > 0.25:
            return {"ok": False, "scatter": True}
    pieces, bounds = [], []
    for i in range(len(segs) - 1):
        last, first = segs[i][-1], segs[i + 1][0]
        lo = last["t"] * 60 + last.get("len", 1.5) * 60 - PW_WIN / 2
        hi = first["t"] * 60 + PW_WIN / 2
        pa = {"k": fits[i][0], "d": fits[i][1]}
        pb = {"k": fits[i + 1][0], "d": fits[i + 1][1]}
        T = pw_break(sp, cs, max(0.0, lo), min(dur, hi), pa, pb)
        if bounds and T <= bounds[-1]:
            T = bounds[-1] + 1.0
        bounds.append(T)
    for i, (k, d) in enumerate(fits):
        pieces.append({"from": bounds[i - 1] if i else 0.0, "to": bounds[i] if i < len(bounds) else None,
                       "k": round(k, 7), "d": d})
    mapped = pw_apply(cs, pieces)
    drops = pw_orphans(sp, mapped, cs, bounds)
    if drops:
        dset = set(drops)
        mapped = [m for m, c in zip(mapped, cs) if round(c[0], 3) not in dset]
    after = slices(sp, mapped, 1.0, 0.0, dur)
    bs, as_ = _sum(before), _sum(after)
    heard = sum(1 for x in before if x["late"] is not None)
    r0, r1 = _r(sp, _raster(cs, 1.0, 0.0, len(sp), STEP)), _r(sp, _raster(mapped, 1.0, 0.0, len(sp), STEP))
    ok = (as_.get("n", 0) >= max(2, int(0.6 * heard)) and as_["median_abs"] is not None and as_["median_abs"] <= 0.2
          and as_["within"] >= 0.85 and abs(as_.get("worst") or 0) <= 0.6 and r1 >= r0 + 0.01
          and (bs["median_abs"] is None or as_["median_abs"] <= max(0.1, bs["median_abs"] * 0.6)))
    words = ", ".join(f"{_mmss(p['from'])}-{_mmss(p['to']) if p['to'] is not None else 'end'} "
                      f"{'moved ' + ('%+.2f' % p['d']) + 's' if p['k'] == 1.0 else 'x %.6f %+.2fs' % (p['k'], p['d'])}"
                      for p in pieces)
    why = (f"timed to another cut - {len(pieces)} stretches: {words}"
           + (f"; {len(drops)} lines nobody says dropped" if drops else "")
           + (f"; corrected every slice is within {as_['median_abs']:.2f}s" if ok
              else "; even so " + _pw_short(as_, bs, heard, r0, r1) + " - left alone"))
    return {"ok": ok, "pieces": pieces, "drops": drops, "before": before, "after": after,
            "before_sum": bs, "after_sum": as_, "r_before": round(r0, 3), "r_after": round(r1, 3), "why": why}


def pw_stage(src: str, dur: float, tracks: list, sps: list, allc: dict, sampled: bool) -> None:
    """Give every still-messy track the close look. A sampled file is heard
    again end to end (once, for every track at once) first."""
    global WINDOWS, MASK
    if sampled:
        a_ords = sorted({t["audio_ord"] for t in tracks})
        lgs = {i: lg for i, lg, _ in sps}
        print(f"PROG 0/1 method 1 · pattern check - a closer look at the whole file", file=sys.stderr, flush=True)
        spd, cues = read_all(src, dur, [(0.0, dur)], [(i, lgs.get(i, "und")) for i in a_ords], tracks)
    else:
        spd = {i: s for i, _, s in sps}
        cues = allc
    WINDOWS = pw_windows(dur)
    MASK = np.ones(int(dur / STEP) + 2, np.float32)
    for t in tracks:
        sp, cs = spd.get(t["audio_ord"]), cues.get(t["ord"]) or []
        if sp is None or len(cs) < MIN_CUES:
            continue
        try:
            m = pw_measure(sp, cs, dur)
        except Exception as e:                                   # noqa: BLE001
            t["pw_error"] = f"{type(e).__name__}: {e}"[:200]
            continue
        if m is None:
            continue
        if m.get("scatter"):
            t["pw_why"] = "the slices scatter within a stretch - not timed to another cut, just uneven"
            continue
        t["pw_why"] = m["why"]
        if not m["ok"]:
            continue
        t.update(verdict="piecewise", why=m["why"], pieces=m["pieces"], drops=m["drops"],
                 before=m["before"], after=m["after"], before_sum=m["before_sum"], after_sum=m["after_sum"],
                 r_before=m["r_before"], r_after=m["r_after"], slice_s=PW_WIN)
        t.pop("rate", None)
        t.pop("rate_name", None)
        t.pop("offset", None)


# ---------------------------------------------------------- the words ----
# CHECKED AGAINST WHAT IS ACTUALLY SAID (2026-11-20). Everything above lines
# the subtitle's on/off pattern up against where there is speech - which is
# cheap, works in any language, and can be wrong: on 9-1-1 S10E06 it put both
# English tracks 2-3 s early with a correlation of 0.4-0.5 and margins of a few
# thousandths, and called them "messy". Transcribed, 158 lines sat within 0.1 s
# of their words. A SDH track's [siren wails] lines and a loud score are enough
# to pull the pattern match off.
#
# So before a track is called out of step - and before anything is moved - a
# few windows are transcribed with word times and each subtitle line is found
# in the transcript. That is a measurement of the thing itself:
#   in step by the words      -> "ok", whatever the pattern said
#   one steady offset          -> "offset" by that amount (a messy track gets
#                                 fixed; an offset track gets the truer number)
#   anything else              -> the pattern's verdict stands
# Only where the subtitle is in the language being spoken (a dub's subtitles
# cannot be matched to Japanese voices), and only for languages the matching
# below can read. CPU, a few windows: about a minute, on tracks about to be
# called wrong - a small price next to rewriting a file that was right.
WORD_LANGS = {"eng": "en", "en": "en", "spa": "es", "fre": "fr", "fra": "fr", "ger": "de", "deu": "de",
              "ita": "it", "por": "pt", "dut": "nl", "nld": "nl"}
WORD_WINDOWS = 4
WORD_LEN = 75.0
WORD_REACH = 6.0              # a line is looked for this far either side of its own time
WORD_LEAD = 0.2               # a corrected line starts this long before its words (early is fine, late is not)
WORD_TIGHT = 0.85             # this share of lines within 0.8 s of the middle one = in step
SHORT_S, SHORT_SHARE, SHORT_MIN = 0.5, 0.10, 100     # see "TOO SHORT TO READ" in main()
WORD_MIN = 15                 # matched lines needed before the words overrule anything
WORD_MODEL_DIR = os.environ.get("NUARR_WHISPER_DIR") or r"C:\ProgramData\nuarr\whisper"
_WM = {"m": None}


def _norm_word(w: str) -> str:
    return re.sub(r"[^0-9a-z\u00c0-\u024f']", "", w.lower())


def _word_cues(src: str, ord_: int, least: int = 4) -> list:
    """[(start seconds, [words])] - spoken lines only, sound descriptions out."""
    ff = _ff()[0]
    raw = subprocess.run([ff, "-v", "error", "-i", src, "-map", f"0:s:{ord_}", "-f", "srt", "-"],
                         capture_output=True, timeout=300, creationflags=NO_WINDOW).stdout.decode("utf-8", "replace")
    out = []
    for blk in re.split(r"\r?\n\r?\n", raw):
        m = re.search(r"(\d+):(\d+):(\d+)[,.](\d+) --> \d+:\d+:\d+[,.]\d+\s*\r?\n(.*)", blk, re.S)
        if not m:
            continue
        t0 = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)) / 1000
        text = re.sub(r"<[^>]+>|\{[^}]*\}|\[[^\]]*\]|\([^)]*\)|^[A-Z][A-Z .']+:|[\u266a\u266b#]", " ", m.group(5), flags=re.M)
        words = [w for w in (_norm_word(x) for x in text.split()) if w]
        if len(words) >= least:
            out.append((t0, words))
    return out


def _word_times(src: str, a_ord: int, lang: str, t0: float) -> list:
    """[(word, absolute seconds)] for one window of one audio track."""
    if _WM["m"] is None:
        from faster_whisper import WhisperModel
        # THE CARD WHEN IT WILL HAVE IT: "small" is about a gigabyte there and
        # hears a 45-minute episode in under a minute; on the CPU the same is
        # ten. Any failure to load it there falls back, the same as the
        # Subtitle maker does.
        try:
            if os.environ.get("NUARR_WORDS_CPU"):
                raise RuntimeError("cpu asked for")
            # the pip-installed CUDA DLLs are found by plain name, so they
            # have to be on PATH - see audiolang._add_cuda_dirs
            import glob as _glob
            import site as _site
            _dirs = [d for sp in _site.getsitepackages() for d in _glob.glob(os.path.join(sp, "nvidia", "*", "bin"))]
            if _dirs:
                os.environ["PATH"] = os.pathsep.join(_dirs) + os.pathsep + os.environ.get("PATH", "")
                for d in _dirs:
                    try:
                        os.add_dll_directory(d)
                    except (OSError, AttributeError):
                        pass
            _m = WhisperModel("small", device="cuda", compute_type="float16",
                              download_root=WORD_MODEL_DIR, local_files_only=True)
            # loading is not proof - the first encode is where a missing DLL shows
            list(_m.transcribe(np.zeros(16000, np.float32), language="en")[0])
            _WM["m"], _WM["dev"] = _m, "cuda"
        except Exception:                                        # noqa: BLE001
            _WM["m"] = WhisperModel("small", device="cpu", compute_type="int8", cpu_threads=4,
                                    download_root=WORD_MODEL_DIR, local_files_only=True)
            _WM["dev"] = "cpu"
    ff = _ff()[0]
    raw = subprocess.run([ff, "-v", "error", "-ss", f"{t0:.2f}", "-t", f"{WORD_LEN:.0f}", "-i", src, "-map",
                          f"0:a:{a_ord}"] + on_clock() + ["-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                         capture_output=True, timeout=300, creationflags=NO_WINDOW).stdout
    wav = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
    if len(wav) < 16000 * 10:
        return []
    # the check of a script-aligned track hears with the model it was aligned by
    mdl = _load_big("large") if os.environ.get("NUARR_WORDS_BIG") else _WM["m"]
    segs, _ = mdl.transcribe(wav, word_timestamps=True, vad_filter=True, language=lang)
    # WHISPER STRETCHES THE FIRST WORD AFTER A PAUSE back to the end of the
    # word before ("wasn't" 1637.56-1639.80, said at about 1639.3): a word
    # longer than 0.6 s is taken to start half a second before it ends. Read
    # as it came, it made lines in step look a second or two late - the
    # source of most "uneven" verdicts on 9-1-1 S01E04 (2026-11-28).
    return [(w_, t0 + (x.start if x.end - x.start <= 0.6 else x.end - 0.5))
            for sg in segs for x in (sg.words or []) for w_ in [_norm_word(x.word)] if w_]


def retime_words(src: str, dur: float, ord_: int, a_ord: int, lang: str) -> tuple:
    r"""Every line moved onto its own words. Returns (new srt text, stats).

    The whole file is transcribed with word times (CPU, about a fifth of the
    running time), and each line is looked for near where it stands:
      - found, and more than RETIME_MIN from its words -> starts WORD_LEAD
        before them, keeps its length;
      - found and already close -> not touched;
      - not found (a sound description, a line too short to be sure of) ->
        moved with its neighbours when both moved the same way, else left.
    A line never ends up before the one in front of it, and never overlaps the
    next. SubRip only - the text is rewritten, so a styled track is left alone.
    """
    import difflib
    ff = _ff()[0]
    raw = subprocess.run([ff, "-v", "error", "-i", src, "-map", f"0:s:{ord_}", "-f", "srt", "-"],
                         capture_output=True, timeout=300, creationflags=NO_WINDOW).stdout.decode("utf-8", "replace")
    cues = []
    for blk in re.split(r"\r?\n\r?\n", raw.strip()):
        m = re.search(r"(\d+):(\d+):(\d+)[,.](\d+) --> (\d+):(\d+):(\d+)[,.](\d+)[^\n]*\r?\n(.*)", blk, re.S)
        if not m:
            continue
        g = [int(x) for x in m.groups()[:8]]
        a0 = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000
        a1 = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000
        text = m.group(9).rstrip()
        said = re.sub(r"<[^>]+>|\{[^}]*\}|\[[^\]]*\]|\([^)]*\)|^[A-Z][A-Z .']+:|[\u266a\u266b#]", " ", text, flags=re.M)
        cues.append({"a": a0, "b": a1, "text": text, "w": [w for w in (_norm_word(x) for x in said.split()) if w]})
    # HEARD ONCE PER AUDIO TRACK. Two English tracks (plain and SDH) are the
    # usual case, and the second used to transcribe the same audio again.
    words = _HEARD.get((src, a_ord))
    step = 600.0
    n = int(dur // step) + 1
    if words is None:
      words = []
      for i in range(n):
        print(f"PROG {i}/{n} method 3 · line-by-line retime - hearing what is said", file=sys.stderr, flush=True)
        t0 = i * step
        global WORD_LEN
        keep, WORD_LEN = WORD_LEN, step
        try:
            words += _word_times(src, a_ord, lang, t0)
        finally:
            WORD_LEN = keep
      words.sort(key=lambda x: x[1])
      _HEARD[(src, a_ord)] = words
    tw = [w for w, _ in words]
    tt = [t for _, t in words]
    import bisect
    last_t = -1.0
    for c in cues:
        cw = c["w"]
        c["shift"] = None
        if len(cw) < 2:
            continue
        k = len(cw)
        lo = bisect.bisect_left(tt, max(last_t, c["a"] - RETIME_REACH))
        hi = bisect.bisect_right(tt, c["a"] + RETIME_REACH)
        best = (0.0, -1)
        for i in range(lo, hi):
            if tw[i] != cw[0]:
                continue
            r = difflib.SequenceMatcher(None, cw, tw[i:i + k]).ratio()
            # the same score twice (a line said again): the one nearer where it stands
            if r > best[0] + 1e-9 or (abs(r - best[0]) < 1e-9 and best[1] >= 0
                                      and abs(tt[i] - c["a"]) < abs(tt[best[1]] - c["a"])):
                best = (r, i)
        need = 0.99 if k == 2 else 0.8
        if best[1] >= 0 and best[0] >= need:
            c["shift"] = (tt[best[1]] - WORD_LEAD) - c["a"]
            last_t = tt[best[1]]
    found = [c for c in cues if c["shift"] is not None]
    # lines nobody could find ride with their neighbours, when the neighbours agree
    for i, c in enumerate(cues):
        if c["shift"] is not None:
            continue
        prev = next((x for x in reversed(cues[:i]) if x["shift"] is not None and c["a"] - x["a"] <= 12), None)
        nxt = next((x for x in cues[i + 1:] if x["shift"] is not None and x["a"] - c["a"] <= 12), None)
        if prev and nxt and abs(prev["shift"] - nxt["shift"]) <= 0.6:
            c["ride"] = (prev["shift"] + nxt["shift"]) / 2
    moved = left = rode = 0
    for c in cues:
        sh = c["shift"] if c["shift"] is not None else c.get("ride")
        if sh is None or abs(sh) < RETIME_MIN:
            c["na"], c["nb"] = c["a"], c["b"]
            left += 1
            continue
        c["na"], c["nb"] = max(0.0, c["a"] + sh), max(0.0, c["a"] + sh) + (c["b"] - c["a"])
        moved += int(c["shift"] is not None)
        rode += int(c["shift"] is None)
    # in order, and not on top of each other
    for i, c in enumerate(cues):
        if i and c["na"] < cues[i - 1]["na"] + 0.05:
            c["na"] = cues[i - 1]["na"] + 0.05
            c["nb"] = max(c["nb"], c["na"] + 0.7)
    # AND UP LONG ENOUGH TO READ. The damage that started this (9-1-1 S10E06,
    # Amazon's own file) was not only where the lines stood: 212 of 911 lasted
    # under half a second - "You can come in." for 0.07 s. Moved onto its
    # words such a line is on time and still gone before it can be read. A
    # line gets 0.9 s plus 0.06 s a character (1.2 - 6 s), or as much of that
    # as fits before the next line starts.
    longer = 0
    for i, c in enumerate(cues):
        seen = re.sub(r"<[^>]+>|\{[^}]*\}", "", c["text"])
        need = min(6.0, max(1.2, 0.9 + 0.06 * len(seen)))
        if c["nb"] - c["na"] >= need:
            continue
        room = (cues[i + 1]["na"] - 0.05) if i + 1 < len(cues) else c["na"] + need
        new_b = max(c["nb"], min(c["na"] + need, room))
        if new_b > c["nb"] + 0.05:
            c["nb"] = new_b
            longer += 1
    for i, c in enumerate(cues[:-1]):
        if c["nb"] > cues[i + 1]["na"] - 0.02 and c["b"] <= cues[i + 1]["a"] + 0.05:
            c["nb"] = max(c["na"] + 0.5, cues[i + 1]["na"] - 0.02)

    def ts(x):
        ms = int(round(x * 1000))
        return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"
    out = "".join(f"{i + 1}\r\n{ts(c['na'])} --> {ts(c['nb'])}\r\n{c['text']}\r\n\r\n" for i, c in enumerate(cues))
    shifts = sorted(abs(c["shift"]) for c in found)
    stats = {"cues": len(cues), "found": len(found), "moved": moved, "rode": rode, "left": left,
             "longer": longer, "spoken": sum(1 for c in cues if len(c["w"]) >= 2), "device": _WM.get("dev", ""),
             "was_off": sum(1 for x in shifts if x >= 0.8),
             "median_move": round(shifts[len(shifts) // 2], 2) if shifts else None,
             "biggest": [{"at": round(c["a"], 1), "by": round(c["shift"], 2), "text": c["text"][:60]}
                         for c in sorted(found, key=lambda c: -abs(c["shift"]))[:8]]}
    return out, stats


_HEARD: dict = {}
_BIG = {"m": None, "name": "", "dev": ""}


def _load_big(want: str):
    """Whisper large-v3 on the card for the script alignment; small on the
    card, then small on the CPU, when it cannot have that."""
    if _BIG["m"] is not None:
        return _BIG["m"]
    from faster_whisper import WhisperModel
    import glob as _glob
    import site as _site
    _dirs = [d for sp in _site.getsitepackages() for d in _glob.glob(os.path.join(sp, "nvidia", "*", "bin"))]
    if _dirs:
        os.environ["PATH"] = os.pathsep.join(_dirs) + os.pathsep + os.environ.get("PATH", "")
        for d in _dirs:
            try:
                os.add_dll_directory(d)
            except (OSError, AttributeError):
                pass
    tries = ([("large-v3", "cuda", "float16")] if want == "large" else []) + \
        [("small", "cuda", "float16"), ("small", "cpu", "int8")]
    for name, dev, ct in tries:
        try:
            kw = {"cpu_threads": 4} if dev == "cpu" else {}
            m = WhisperModel(name, device=dev, compute_type=ct, download_root=WORD_MODEL_DIR,
                             local_files_only=True, **kw)
            list(m.transcribe(np.zeros(16000, np.float32), language="en")[0])
            _BIG.update(m=m, name=name, dev=dev)
            return m
        except Exception:                                        # noqa: BLE001
            continue
    raise RuntimeError("no Whisper model could be loaded")


def hear_all(src: str, dur: float, a_ord: int, lang: str, want: str = "large") -> list:
    """[(word, start, end)] for the whole of one audio track, ten minutes at a time."""
    key = (src, a_ord, "big")
    if key in _HEARD:
        return _HEARD[key]
    m = _load_big(want)
    ff = _ff()[0]
    step = 600.0
    n = int(dur // step) + 1
    out = []
    for i in range(n):
        print(f"PROG {i}/{n} method 3 · hearing every word ({_BIG['name']})", file=sys.stderr, flush=True)
        t0 = i * step
        raw = subprocess.run([ff, "-v", "error", "-ss", f"{t0:.2f}", "-t", f"{step:.0f}", "-i", src, "-map",
                              f"0:a:{a_ord}"] + on_clock() + ["-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                             capture_output=True, timeout=600, creationflags=NO_WINDOW).stdout
        wav = np.frombuffer(raw, np.int16).astype(np.float32) / 32768.0
        if len(wav) < 16000 * 2:
            continue
        segs, _ = m.transcribe(wav, word_timestamps=True, vad_filter=True, language=lang,
                               condition_on_previous_text=False)
        from .subalign import norm
        for sg in segs:
            for x in (sg.words or []):
                w_ = norm(x.word)
                if w_:
                    out.append((w_, t0 + x.start, t0 + x.end))
    out.sort(key=lambda x: x[1])
    _HEARD[key] = out
    return out


RETIME_REACH = 8.0            # a line is looked for this far either side of where it stands
RETIME_MIN = 0.45             # a line nearer its words than this is not touched


WHOLE_MIN = 30               # matched lines needed when the whole file was heard
WHOLE_SHARE = 0.2            # and at least this share of the lines looked for


def whole_offsets(src: str, dur: float, t: dict) -> tuple:
    """(offset of every line found, middle one per sixth of the file), the whole file heard.

    FOUR 75-SECOND SAMPLES FOUND 13 LINES in Dexter's Laboratory S02E88, 15 in
    Mega Man S02E06 and 1 in Robot Carnival: short shouted lines, long stretches
    without talk. The word check gave up, the pattern match called tracks out of
    step that sit within half a second of their words (2026-12-20)."""
    import difflib
    from .subalign import norm
    big = bool(os.environ.get("NUARR_WORDS_BIG"))
    if not big and _BIG["m"] is None and _WM["m"] is not None:
        _BIG.update(m=_WM["m"], name="small", dev=_WM.get("dev") or "")     # loaded already
    heard = hear_all(src, dur, t["audio_ord"], WORD_LANGS[(t.get("audio_lang") or "").lower()],
                     "large" if big else "small")
    cues = sorted(_word_cues(src, t["ord"], 2))
    W = [(norm(w), n, k) for n, (_, cw) in enumerate(cues) for k, w in enumerate(cw) if norm(w)]
    at: dict = {}
    for b in difflib.SequenceMatcher(None, [w[0] for w in W], [h[0] for h in heard], autojunk=False).get_matching_blocks():
        if b.size >= 3:
            for j in range(b.size):
                _, n, k = W[b.a + j]
                at.setdefault(n, {})[k] = heard[b.b + j]
    offs, parts = [], {}
    for n, got in at.items():
        if 0 not in got:
            continue
        s, e = got[0][1], got[0][2]
        s = e - 0.5 if e - s > 0.6 else s      # a first word stretched back over the pause
        if 1 in got and got[1][1] - s > 1.5:
            s = got[1][1] - 0.28               # or left behind on its far side
        offs.append(cues[n][0] - s)
        parts.setdefault(int(6 * cues[n][0] / max(dur, 1.0)), []).append(offs[-1])
    if len(offs) < max(WHOLE_MIN, WHOLE_SHARE * len(cues)):
        return offs, []
    return offs, [float(np.median(v)) for _, v in sorted(parts.items()) if len(v) >= 3]


def words_stage(src: str, dur: float, tracks: list) -> None:
    """Confirm every track about to be called out of step against the spoken words."""
    import difflib
    todo = [t for t in tracks if t.get("verdict") in ("offset", "drift", "piecewise", "messy")
            + (("ok", "unsure") if os.environ.get("NUARR_WORDS_ALWAYS") else ())
            and "audio_ord" in t and WORD_LANGS.get((t.get("lang") or "").lower())
            and WORD_LANGS.get((t.get("lang") or "").lower()) == WORD_LANGS.get((t.get("audio_lang") or "").lower())]
    if not todo or not os.path.isdir(WORD_MODEL_DIR):
        return
    starts = [dur * f for f in (0.12, 0.37, 0.62, 0.87)][:WORD_WINDOWS]
    heard: dict = {}
    for n, t in enumerate(todo):
        key = t["audio_ord"]
        if key not in heard:
            print(f"PROG {n}/{len(todo)} method 2 · word check - comparing lines with what is said", file=sys.stderr, flush=True)
            heard[key] = [(st, _word_times(src, key, WORD_LANGS[(t.get("audio_lang") or "").lower()], st))
                          for st in starts]
        cues = _word_cues(src, t["ord"])
        per, allo = [], []
        for st, words in heard[key]:
            tw = [w for w, _ in words]
            offs = []
            for c0, cw in cues:
                if not (st - 6 <= c0 <= st + WORD_LEN + 6) or not tw:
                    continue
                k = len(cw)
                best = (0.0, -1)
                for i in range(0, max(1, len(tw) - k + 1)):
                    # the same words within a few seconds of the line - a phrase
                    # said again a minute later is not this line
                    if tw[i] != cw[0] or abs(c0 - words[i][1]) > WORD_REACH:
                        continue
                    r = difflib.SequenceMatcher(None, cw, tw[i:i + k]).ratio()
                    if r > best[0]:
                        best = (r, i)
                if best[0] >= 0.8:
                    offs.append(c0 - words[best[1]][1])          # - = the line shows before the words
            if len(offs) >= 3:
                per.append(float(np.median(offs)))
            allo += offs
        whole = False
        # A FEW LINES MAY CLEAR A TRACK, NOT CONDEMN IT: 22 lines put Another
        # S01E12's dub track 0.32 s late, the whole file (146 lines) 0.24 s.
        few = False
        if WORD_MIN <= len(allo) < WHOLE_MIN:
            m_ = float(np.median(allo))
            few = not (-0.6 <= m_ <= 0.3 and sum(abs(o - m_) <= 0.8 for o in allo) >= WORD_TIGHT * len(allo)
                       and all(-0.9 <= x <= 0.45 for x in per))
        if few or len(allo) < WORD_MIN or len(per) < 2 or os.environ.get("NUARR_WORDS_WHOLE"):
            got, parts_ = whole_offsets(src, dur, t)
            if len(parts_) >= 2:
                allo, per, whole = got, parts_, True
        if len(allo) < WORD_MIN or len(per) < 2:
            t["words"] = {"n": len(allo), "note": "too few lines found in the speech to check"}
            continue
        med = float(np.median(allo))
        # how many lines agree with the middle one. Not all will: Whisper's word
        # starts wander by a few tenths and a two-speaker line is anchored on
        # its first speaker - measured on a file known to be right, two lines
        # in three sat within 0.8 s and the rest scattered both ways.
        near = sum(1 for o in allo if abs(o - med) <= 0.8) / len(allo)
        spread = max(abs(x - med) for x in per)
        steady = spread <= 0.35
        t["words"] = {"n": len(allo), "median": round(med, 2), "windows": [round(x, 2) for x in per],
                      "near": round(near, 2), "was": t.get("verdict")}
        t["words"]["spread"] = round(spread, 2)
        if whole:
            t["words"]["whole"] = True         # heard end to end, not in four samples
        # IN STEP MEANS WHAT IT MEANS EVERYWHERE ELSE HERE: a line may lead its
        # words a little (subtitles are cut that way, and Erik's rule is early
        # is fine, late is not) - up to 0.6 s early, 0.3 s late, in every part.
        if 0.6 <= near < WORD_TIGHT and -0.6 <= med <= 0.3 and all(-0.9 <= x <= 0.45 for x in per) \
                and t["verdict"] in ("messy", "piecewise"):
            # LOOSE, LINE BY LINE. The track as a whole sits on its words, and one
            # line in four does not: 9-1-1 S10E06 has "You can come in." 3.9 s
            # before it is said and "Theo, hi." 1.7 s after. Calling that in step
            # was wrong (the first version of this check did), and no shift or
            # stretch fixes it - each line has its own error. Named for what it
            # is; retime_words below is the repair.
            for k_ in ("pieces", "drops"):
                t.pop(k_, None)
            off = int(round((1 - near) * 100))
            t.update(verdict="uneven", why=(f"the track sits on its words overall, but {off}% of lines are more "
                                            f"than 0.8s early or late, each by a different amount - the release "
                                            f"timed its lines loosely ({len(allo)} lines checked against what is said)"))
        elif near >= WORD_TIGHT and -0.6 <= med <= 0.3 and all(-0.9 <= x <= 0.45 for x in per):
            was = t["verdict"]
            for k_ in ("pieces", "drops"):
                t.pop(k_, None)
            t.update(verdict="ok", why=(f"in step by the spoken words - {len(allo)} lines start within "
                                        f"{abs(med):.2f}s of what is said (the speech-pattern match had said {was})"))
        elif near >= 0.6 and steady and abs(med) >= 0.6 and t["verdict"] in ("messy", "offset"):
            for k_ in ("pieces", "drops"):
                t.pop(k_, None)
            # moved to land WORD_LEAD before the words, never after them
            t.update(verdict="offset", rate=1.0, rate_name="", offset=round(-med - WORD_LEAD, 2),
                     why=(f"every line {'early' if med < 0 else 'late'} by {abs(med):.2f}s, measured against "
                          f"the spoken words ({len(allo)} lines, the same in every part checked)"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True)
    ap.add_argument("--tracks", default="", help="subtitle ordinals to measure (default: every text track)")
    ap.add_argument("--check-only", action="store_true")
    ap.add_argument("--retime-out", default="", help="write each named track, retimed line by line onto its words, here")
    ap.add_argument("--small", action="store_true", help="the retime hears with Whisper small (no room for large-v3)")
    a = ap.parse_args()
    try:                       # the stage lines carry a middle dot; say them in UTF-8
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:                                            # noqa: BLE001
        pass
    sys.stdout.reconfigure(encoding="utf-8")
    pj = probe(a.src)
    st = pj.get("streams") or []
    dur = float((pj.get("format") or {}).get("duration") or 0)
    auds = [s for s in st if s.get("codec_type") == "audio"]
    subs = [s for s in st if s.get("codec_type") == "subtitle"]
    if a.retime_out:
        sys.stdout.reconfigure(encoding="utf-8")
        res = []
        a_ord = next((i for i, s_ in enumerate(auds) if (s_.get("disposition") or {}).get("default")), 0)
        a_lang = WORD_LANGS.get((((auds[a_ord].get("tags") or {}).get("language")) or "").lower()) if auds else None
        # THE TRACK'S OWN TEXT ONTO EVERY HEARD WORD (subalign, 2026-11-28):
        # the whole track against the whole transcript, Whisper large-v3 when
        # the card has room (--small when it has not), styled tracks too.
        from .subalign import best_of
        for o in [int(x) for x in a.tracks.split(",") if x.strip().isdigit()]:
            cod = (subs[o].get("codec_name") or "") if o < len(subs) else ""
            kind = "ass" if cod in ("ass", "ssa") else "srt" if cod in ("subrip", "srt") else ""
            if not a_lang or not kind:
                res.append({"ord": o, "ok": False, "why": "not a text track in a language the words can be read in"})
                continue
            try:
                raw = subprocess.run([_ff()[0], "-v", "error", "-i", a.src, "-map", f"0:s:{o}", "-c:s", "copy",
                                      "-f", kind, "-"], capture_output=True, timeout=300,
                                     creationflags=NO_WINDOW).stdout.decode("utf-8", "replace")
                heard = hear_all(a.src, dur, a_ord, a_lang, "small" if a.small else "large")
                txt, stt = best_of(raw, kind, heard)
            except Exception as e:                               # noqa: BLE001
                res.append({"ord": o, "ok": False, "why": f"{type(e).__name__}: {e}"[:200]})
                continue
            fp = os.path.join(a.retime_out, f"retimed.{o}.{kind}")
            with open(fp, "w", encoding="utf-8", newline="") as fh:
                fh.write(txt)
            res.append({"ord": o, "ok": True, "file": fp, "kind": kind, "device": _BIG["dev"],
                        "model": _BIG["name"], **stt})
        print(json.dumps({"ok": True, "duration": dur, "tracks": res}))
        return 0
    if not auds or dur < 300:
        print(json.dumps({"ok": False, "why": "no audio" if not auds else "shorter than five minutes"}))
        return 0
    # EVERY LANGUAGE ONCE. A Japanese show's English subtitles are timed to
    # the Japanese voices, not to the English dub - so each distinct audio
    # language is listened to (default first, at most three) and each track
    # is judged against the one it lines up with best.
    a_ord = next((i for i, s in enumerate(auds) if (s.get("disposition") or {}).get("default")), 0)
    order, seen = [a_ord] + [i for i in range(len(auds)) if i != a_ord], set()
    a_list = []
    for i in order:
        lg = ((auds[i].get("tags") or {}).get("language") or "und").lower()
        if lg in seen:
            continue
        seen.add(lg)
        a_list.append((i, lg))
    a_list = a_list[:3]
    want = {int(x) for x in a.tracks.split(",") if x.strip().isdigit()} if a.tracks else None
    tracks = []
    for i, s in enumerate(subs):
        if want is not None and i not in want:
            continue
        codec = (s.get("codec_name") or "").lower()
        t = s.get("tags") or {}
        info = {"ord": i, "codec": codec, "lang": t.get("language") or "und", "title": t.get("title") or "",
                "forced": bool((s.get("disposition") or {}).get("forced"))}
        if codec not in TEXT:
            info.update(verdict="skipped", why="a picture track - not measured")
        tracks.append(info)
    todo = [t for t in tracks if "verdict" not in t]
    if not todo:
        print(json.dumps({"ok": True, "duration": dur, "tracks": tracks}))
        return 0
    global WINDOWS, MASK
    WINDOWS, sampled = plan_windows(dur)
    MASK = np.zeros(int(dur / STEP) + 2, np.float32)
    trim = MAX_OFFSET if sampled else 0.0      # same reason as in slices()
    for t0, t1 in WINDOWS:
        MASK[int((t0 + trim) / STEP):int((t1 - trim) / STEP)] = 1
    for t in todo:
        if t["forced"]:
            t.update(verdict="skipped", why="forced - only a few lines")
    todo = [t for t in todo if "verdict" not in t]
    spd, allc = read_all(a.src, dur, WINDOWS, a_list, todo)
    sps = [(i, lg, spd[i]) for i, lg in a_list]
    sp = sps[0][2]
    min_cues = MIN_CUES if not sampled else 30

    def measure(t):
        cs = allc.get(t["ord"]) or []
        t["cues"] = len(cs)
        if len(cs) < min_cues:
            t.update(verdict="skipped", why=f"only {len(cs)} spoken lines - signs or songs, not dialogue")
            return
        best = None
        for i, lg, s_ in sps:
            m_ = measure_track(s_, cs, dur, not a.check_only)
            score = max(m_["r_before"], m_.get("r_after") or 0)
            if best is None or score > best[0] + 0.02:
                best = (score, m_, i, lg)
        m = best[1]
        t.update(m)
        t["audio_ord"], t["audio_lang"] = best[2], best[3]
        if a.check_only:
            b = m["before_sum"]
            t["verdict"] = ("ok" if b["n"] and b["median_abs"] is not None and b["median_abs"] <= 0.2
                            and b["within"] >= 0.7 else "off")
            t["why"] = f"median {b['median_abs']}s off, {int(b['within'] * 100)}% of slices within 0.3s"
        else:
            t["verdict"], t["why"] = judge(m)

    for t in todo:
        measure(t)
    # A SHIFT FOUND BY THE WORDS IS JUDGED BY THE WORDS (2026-11-21). Six Sheriff
    # Country 2160p episodes: the pattern match was unsure, the words said every
    # line ~1-1.9 s early, the track was moved - and the result was then judged
    # by the pattern match alone, whose slices on these tracks scatter +/-0.4 s
    # whatever the timing. "Still not in step", the better file thrown away
    # (S01E16: median 0.55 s early before, about 0 after). With
    # NUARR_WORDS_CHECK a rebuilt track the pattern match calls off gets the
    # word check, and the words decide.
    if a.check_only and os.environ.get("NUARR_WORDS_CHECK"):
        off = [t for t in todo if t.get("verdict") == "off"]
        pat = {id(t): t.get("why") for t in off}
        for t in off:
            t["verdict"] = "offset"            # what words_stage takes as "about to be called wrong"
        try:
            words_stage(a.src, dur, off)
        except Exception as e:                                   # noqa: BLE001
            for t in off:
                t["words"] = {"note": f"word check failed: {type(e).__name__}: {e}"[:160]}
        for t in off:
            if t.get("verdict") == "ok":
                t["why"] = f"{t['why']} - pattern match: {pat[id(t)]}"
            else:
                w = t.get("words") or {}
                t["verdict"] = "off"
                t["why"] = (f"{pat[id(t)]}; by the words median {w.get('median')}s, "
                            f"{int(round((w.get('near') or 0) * 100))}% of lines near their words")
    # TOO SHORT TO READ - the 9-1-1 S10E06 signature, from cues already in hand.
    # Amazon's file for that episode had a quarter of its lines on screen for
    # under half a second, crammed in early; its other episodes have none. The
    # pattern match can call such a track in step (most lines are), so it is
    # looked for directly: SHORT_SHARE of at least SHORT_MIN lines lasting
    # under SHORT_S makes a track "uneven" whatever else was said about it,
    # and the line-by-line repair - which also gives lines their length back -
    # is tried on it.
    if not a.check_only:
        for t in todo:
            cs = allc.get(t["ord"]) or []
            if len(cs) >= SHORT_MIN:
                sh = sum(1 for c0, c1 in cs if c1 - c0 < SHORT_S) / len(cs)
                t["short"] = round(sh, 3)
                if sh >= SHORT_SHARE and t.get("verdict") in ("ok", "unsure"):
                    t.update(verdict="uneven", short_lines=True,
                             why=(f"{int(round(sh * 100))}% of lines are on screen for under half a second - "
                                  f"too short to read; the track's timing is damaged"))
    # PAL, ONLY WHEN IT COULD BE PAL. A 4 % mismatch moves a line minutes by
    # the end of a film - out of reach of the windows already read. Those
    # stretches are read (subtitles only) when a track came out unclear.
    if sampled and not a.check_only:
        again = [t for t in todo if t.get("verdict") in ("messy", "unsure")]
        if again:
            more = cues_all(a.src, again, cue_pieces(dur, True, {0.96, 1.04}))
            for t in again:
                t["cues_extra"] = len(more.get(t["ord"]) or [])
                allc[t["ord"]] = sorted(set(allc.get(t["ord"]) or []) | set(more.get(t["ord"]) or []))
                for k_ in [k_ for k_ in list(t) if k_ not in ("ord", "codec", "lang", "title", "forced")]:
                    t.pop(k_)
                measure(t)
    # TIMED TO ANOTHER CUT: whatever is still messy gets the close look
    # (pw_stage above) - heard end to end, one offset per stretch.
    if not a.check_only and dur <= PW_MAX_DUR:
        again = [t for t in todo if t.get("verdict") == "messy" and "audio_ord" in t]
        if again:
            pw_stage(a.src, dur, again, sps, allc, sampled)
    # AND THE WORDS HAVE THE LAST SAY on anything about to be called wrong.
    if not a.check_only:
        try:
            words_stage(a.src, dur, todo)
        except Exception as e:                                   # noqa: BLE001
            for t in todo:
                t.setdefault("words", {"note": f"word check failed: {type(e).__name__}: {e}"[:160]})
        # WHAT THE LINE-BY-LINE REPAIR MAY BE TRIED ON: a SubRip track, in the
        # language being spoken, that is still uneven or messy after all of the
        # above. Tried, not trusted - subtiming.check_one keeps the result only
        # when the rebuilt track reads in step against the words.
        for t in todo:
            lg = WORD_LANGS.get((t.get("lang") or "").lower())
            if (t.get("verdict") in ("uneven", "messy") and t.get("codec") in ("subrip", "srt", "ass", "ssa") and lg
                    and lg == WORD_LANGS.get((t.get("audio_lang") or "").lower()) and os.path.isdir(WORD_MODEL_DIR)):
                t["retime_ok"] = True
    print(json.dumps({"ok": True, "duration": dur, "speech_min": round(float(sp.sum()) * STEP / 60, 1),
                      "audio": [lg for _, lg in a_list], "sampled": sampled,
                      "heard_min": round(sum(b - a for a, b in WINDOWS) / 60, 1), "tracks": tracks}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
