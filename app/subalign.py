"""Lay a subtitle track's OWN text onto the words heard in the audio.

WHY (2026-11-28, Erik: "for the ones it can't fix by timing could they be
rewritten ... using the text from the broken one"). The first line-by-line
repair (subtiming_worker.retime_words) looked for each line within 8 s of where
it stood, needed the line's first word heard exactly, used Whisper small and
rewrote SubRip only. On 540 files it gave up: 218 tracks with under half their
lines found, 211 styled (ASS) tracks never tried.

This one matches the WHOLE track against the WHOLE transcript at once:
  1. words that occur once in the track and once in what was heard (three in a
     row, so "you know what" is not an anchor but "the warehouse on Fifth" is)
     pin the two together; the longest run of pins in the same order is kept,
     so a pin in the wrong place cannot pull the rest with it;
  2. between two pins the gap is matched word by word (difflib);
  3. a line takes its start from its first heard word and its end from its
     last; a line with no heard words (a sound description, a sign, a song)
     moves with the lines around it, by where it stands between them.
The text is never changed - only the times. A styled track keeps every style,
position and effect; only the Start and End of its Dialogue lines are written.
Nothing here touches a file: it takes text and words, it returns text.
"""
from __future__ import annotations

import bisect
import difflib
import re
from statistics import median

LEAD = 0.15          # a line starts this long before its first word
TAIL = 0.30          # and stays this long after its last
PER_WORD = 0.28      # a word at either end that was not heard is given this long
KEEP = 0.60          # a line nearer its words than this is not touched (Whisper's own scatter is about this)
ANCHOR_N = 3
MAX_GAP_WORDS = 4000  # a gap between pins larger than this is not matched word by word

_SAID = re.compile(r"\{[^}]*\}|<[^>]+>|\[[^\]]*\]|\([^)]*\)|^\s*-?\s*[A-Z][A-Z0-9 .'&-]+:|[\u266a\u266b#*]",
                   re.M)


def norm(w: str) -> str:
    return re.sub(r"[^0-9a-z\u00c0-\u024f']", "", w.lower()).strip("'")


def said_words(text: str) -> list:
    t = text.replace("\\N", " ").replace("\\n", " ").replace("\\h", " ")
    return [w for w in (norm(x) for x in _SAID.sub(" ", t).split()) if w]


def _srt_t(s: str) -> float:
    h, m, rest = s.strip().replace(".", ",").split(":")
    sec, ms = (rest.split(",") + ["0"])[:2]
    return int(h) * 3600 + int(m) * 60 + int(sec) + int(ms.ljust(3, "0")[:3]) / 1000


def _srt_s(x: float) -> str:
    ms = int(round(max(0.0, x) * 1000))
    return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"


def _ass_t(s: str) -> float:
    h, m, sec = s.strip().split(":")
    return int(h) * 3600 + int(m) * 60 + float(sec)


def _ass_s(x: float) -> str:
    cs = int(round(max(0.0, x) * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


# ------------------------------------------------------------------ parse ----
def parse_srt(raw: str) -> list:
    out = []
    for blk in re.split(r"\r?\n\s*\r?\n", raw.strip()):
        m = re.search(r"(\d+:\d+:\d+[,.]\d+)\s*-->\s*(\d+:\d+:\d+[,.]\d+)[^\n]*\r?\n?(.*)", blk, re.S)
        if not m:
            continue
        text = m.group(3).rstrip()
        out.append({"a": _srt_t(m.group(1)), "b": _srt_t(m.group(2)), "text": text, "w": said_words(text),
                    "talk": True})
    return out


def parse_ass(raw: str) -> tuple:
    """(lines, cues) - every line of the file kept, cues point at theirs."""
    lines = raw.splitlines()
    fmt, cues, in_events = None, [], False
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("["):
            in_events = s.lower() == "[events]"
            continue
        if not in_events:
            continue
        if s.lower().startswith("format:"):
            fmt = [f.strip().lower() for f in s.split(":", 1)[1].split(",")]
            continue
        if not s.lower().startswith("dialogue:") or not fmt:
            continue
        head, body = ln.split(":", 1)
        parts = body.split(",", len(fmt) - 1)
        if len(parts) < len(fmt):
            continue
        try:
            a = _ass_t(parts[fmt.index("start")])
            b = _ass_t(parts[fmt.index("end")])
        except Exception:                                        # noqa: BLE001
            continue
        text = parts[fmt.index("text")]
        # a sign, a drawing or a positioned line belongs to the picture, not
        # to a voice: it moves with the lines around it, never on its own
        sign = bool(re.search(r"\\(pos|move|p[1-9]|org|clip|fad\()", text))
        cues.append({"a": a, "b": b, "text": text, "w": [] if sign else said_words(text), "talk": not sign,
                     "li": i, "head": head, "parts": parts, "fmt": fmt})
    # the same words twice at the same moment (an outline layer, a shadow
    # layer) are heard once: only the first of them is matched
    seen = set()
    for c in cues:
        k = (round(c["a"], 2), " ".join(c["w"]))
        if c["w"] and k in seen:
            c["w"], c["dup"] = [], True
        seen.add(k)
    return lines, cues


# ------------------------------------------------------------------ align ----
def _lis(pairs: list) -> list:
    """The longest run of (i, j) pins increasing in both."""
    if not pairs:
        return []
    tails, idx, prev = [], [], [-1] * len(pairs)
    for k, (_, j) in enumerate(pairs):
        p = bisect.bisect_left(tails, j)
        if p == len(tails):
            tails.append(j)
            idx.append(k)
        else:
            tails[p] = j
            idx[p] = k
        prev[k] = idx[p - 1] if p else -1
    out, k = [], idx[-1]
    while k >= 0:
        out.append(pairs[k])
        k = prev[k]
    return out[::-1]


def match_words(A: list, B: list) -> dict:
    """{index in A: index in B} - the track's words onto the heard words."""
    def grams(seq):
        d: dict = {}
        for i in range(len(seq) - ANCHOR_N + 1):
            d.setdefault(tuple(seq[i:i + ANCHOR_N]), []).append(i)
        return d
    ga, gb = grams(A), grams(B)
    pairs = sorted((ia[0], ib[0]) for g, ia in ga.items() if len(ia) == 1
                   for ib in [gb.get(g)] if ib and len(ib) == 1)
    pins = _lis(pairs)
    m: dict = {}
    for i, j in pins:
        for k in range(ANCHOR_N):
            m[i + k] = j + k
    # the gaps between pins (and before the first, after the last)
    edges = [(-ANCHOR_N, -ANCHOR_N)] + pins + [(len(A), len(B))]
    for (i0, j0), (i1, j1) in zip(edges, edges[1:]):
        a0, b0 = i0 + ANCHOR_N, j0 + ANCHOR_N
        if i1 <= a0 or j1 <= b0:
            continue
        if (i1 - a0) > MAX_GAP_WORDS or (j1 - b0) > MAX_GAP_WORDS:
            continue
        sm = difflib.SequenceMatcher(None, A[a0:i1], B[b0:j1], autojunk=False)
        for blk in sm.get_matching_blocks():
            for k in range(blk.size):
                m.setdefault(a0 + blk.a + k, b0 + blk.b + k)
    return m


def align(cues: list, heard: list) -> dict:
    """Give each cue its new times ("na", "nb") from heard [(word, start, end)].
    Returns the stats."""
    A, owner = [], []
    for ci, c in enumerate(cues):
        for w in c["w"]:
            A.append(w)
            owner.append(ci)
    B = [w for w, _, _ in heard]
    m = match_words(A, B)
    hits: dict = {}
    for ia, jb in m.items():
        hits.setdefault(owner[ia], []).append((ia, jb))
    first_a = {}
    for ia, ci in enumerate(owner):
        first_a.setdefault(ci, ia)
    found = 0
    for ci, c in enumerate(cues):
        c["shift"] = None
        h = sorted(hits.get(ci) or [])
        n = len(c["w"])
        if not n or not h:
            continue
        # ONE SAYING OF THE LINE: its heard words close together. A stray
        # "your" seven seconds off (the line itself never heard - a child's
        # voice under the speech filter) is not where the line is.
        groups = [[h[0]]]
        for x in h[1:]:
            if heard[x[1]][1] - heard[groups[-1][-1][1]][2] > 1.5:
                groups.append([x])
            else:
                groups[-1].append(x)
        h = max(groups, key=len)
        if len(h) < max(1, (n + 1) // 2) or (n == 1 and len(c["w"][0]) < 4) or (n >= 3 and len(h) < 2):
            continue
        # WHISPER STRETCHES THE FIRST WORD AFTER A PAUSE back to the end of
        # the word before ("i" 206.07-207.93): a word longer than 0.6 s is
        # taken to start half a second before it ends.
        ws, we = heard[h[0][1]][1], heard[h[0][1]][2]
        if we - ws > 0.6:
            ws = we - 0.5
        unheard_lead = h[0][0] - first_a[ci]
        s0 = ws - PER_WORD * unheard_lead
        e1 = heard[h[-1][1]][2] + PER_WORD * (first_a[ci] + n - 1 - h[-1][0])
        if e1 - s0 > max(12.0, 2.5 * (c["b"] - c["a"]) + 4):      # scattered, not one saying of it
            continue
        # ITS OPENING NOT HEARD: where it starts is a guess, and "How
        # about... movie and dinner?" with "how about" unheard is not late -
        # the pause is in the line. Such a line may move earlier, never later.
        if unheard_lead and (s0 - LEAD) > c["a"]:
            continue
        c["shift"] = (s0 - LEAD) - c["a"]
        # keeps its own length unless the words run longer
        c["na"] = s0 - LEAD
        c["nb"] = c["na"] + max(c["b"] - c["a"], e1 + TAIL - c["na"])
    # A LINE AT ODDS WITH BOTH SIDES IS A WRONG MATCH. Where a cut moves the
    # track, the lines after it agree with each other; a single line jumping
    # away from the three before AND the three after it matched a word that
    # happens to be said somewhere else.
    fi = [i for i, c in enumerate(cues) if c["shift"] is not None]
    bad = []
    for k, i in enumerate(fi):
        sh = cues[i]["shift"]
        before = [cues[j]["shift"] for j in fi[max(0, k - 3):k]]
        after = [cues[j]["shift"] for j in fi[k + 1:k + 4]]
        if len(before) >= 2 and len(after) >= 2 and abs(sh - median(before)) > 1.5 \
                and abs(sh - median(after)) > 1.5:
            bad.append(i)
    for i in bad:
        cues[i]["shift"] = None
    found = sum(1 for c in cues if c["shift"] is not None)
    # the rest move with their neighbours, by where they stand between them
    known = [(c["a"], c["shift"]) for c in cues if c["shift"] is not None]
    ka = [a for a, _ in known]
    rode = 0
    for c in cues:
        if c["shift"] is not None:
            continue
        if not known:
            c["na"], c["nb"] = c["a"], c["b"]
            continue
        p = bisect.bisect_left(ka, c["a"])
        if p == 0:
            sh = known[0][1]
        elif p >= len(known):
            sh = known[-1][1]
        else:
            (a0, s0), (a1, s1) = known[p - 1], known[p]
            sh = s0 if a1 == a0 else s0 + (s1 - s0) * (c["a"] - a0) / (a1 - a0)
        if abs(sh) < KEEP:
            c["na"], c["nb"] = c["a"], c["b"]
            continue
        c["na"], c["nb"] = c["a"] + sh, c["b"] + sh
        c["ride"] = sh
        rode += 1
    # close already: left as it was
    moved = 0
    for c in cues:
        if c["shift"] is not None and abs(c["shift"]) < KEEP:
            c["na"], c["nb"] = c["a"], c["b"]
        elif c["shift"] is not None:
            moved += 1
    shifts = sorted(abs(c["shift"]) for c in cues if c["shift"] is not None)
    spoken = sum(1 for c in cues if len(c["w"]) >= 2)
    return {"cues": len(cues), "spoken": spoken, "found": found, "moved": moved, "rode": rode,
            "heard_words": len(B), "matched_words": len(m), "track_words": len(A),
            "was_off": sum(1 for x in shifts if x >= 0.8),
            "median_move": round(median(shifts), 2) if shifts else None}


def read_need(c: dict) -> float:
    seen = re.sub(r"\{[^}]*\}|<[^>]+>", "", c["text"]).replace("\\N", " ")
    return min(6.0, max(1.2, 0.9 + 0.06 * len(seen)))


def tidy(cues: list, overlap_ok: bool) -> int:
    """In order, readable, not on top of each other. -> lines given more time.
    overlap_ok: a styled track's signs and layers overlap on purpose; only its
    spoken lines are kept apart."""
    talk = [c for c in cues if c.get("talk") and not c.get("dup")] if overlap_ok else cues
    for i, c in enumerate(talk):
        c["na"] = max(0.0, c["na"])
        if i and c["na"] < talk[i - 1]["na"] + 0.05:
            c["na"] = talk[i - 1]["na"] + 0.05
        c["nb"] = max(c["nb"], c["na"] + 0.5)
    longer = 0
    for i, c in enumerate(talk):
        need = read_need(c)
        if c["nb"] - c["na"] >= need:
            continue
        room = (talk[i + 1]["na"] - 0.05) if i + 1 < len(talk) else c["na"] + need
        nb = max(c["nb"], min(c["na"] + need, room))
        if nb > c["nb"] + 0.05:
            c["nb"] = nb
            longer += 1
    for i, c in enumerate(talk[:-1]):
        if c["nb"] > talk[i + 1]["na"] - 0.02 and c["b"] <= c.get("_nexta", talk[i + 1]["a"]) + 0.05:
            c["nb"] = max(c["na"] + 0.5, talk[i + 1]["na"] - 0.02)
    # an outline/shadow layer goes with the line it doubles
    if overlap_ok:
        by = {}
        for c in cues:
            if c.get("talk") and not c.get("dup"):
                by[(round(c["a"], 2), " ".join(said_words(c["text"])))] = c
        for c in cues:
            if c.get("dup"):
                o = by.get((round(c["a"], 2), " ".join(said_words(c["text"]))))
                if o:
                    c["na"], c["nb"] = o["na"], o["nb"]
    return longer


# ------------------------------------------------------------------ write ----
def write_srt(cues: list) -> str:
    return "".join(f"{i + 1}\r\n{_srt_s(c['na'])} --> {_srt_s(c['nb'])}\r\n{c['text']}\r\n\r\n"
                   for i, c in enumerate(cues))


def write_ass(lines: list, cues: list) -> str:
    out = list(lines)
    for c in cues:
        parts = list(c["parts"])
        parts[c["fmt"].index("start")] = _ass_s(c["na"])
        parts[c["fmt"].index("end")] = _ass_s(c["nb"])
        out[c["li"]] = c["head"] + ":" + ",".join(parts)
    return "\r\n".join(out) + "\r\n"


def realign(raw: str, kind: str, heard: list) -> tuple:
    """(new text, stats) - kind 'srt' or 'ass'."""
    if kind == "ass":
        lines, cues = parse_ass(raw)
    else:
        lines, cues = None, parse_srt(raw)
    cues.sort(key=lambda c: c["a"]) if kind == "srt" else None
    st = align(cues, heard)
    if kind == "ass":
        order = sorted(cues, key=lambda c: c["a"])
        st["longer"] = tidy(order, True)
        return write_ass(lines, cues), st
    st["longer"] = tidy(cues, False)
    return write_srt(cues), st


# ------------------------------------------------- by its own words alone ----
def place(raw: str, kind: str, heard: list) -> tuple:
    """(new text, stats) - every line put where its own words are said.

    FOR TIMES THAT MEAN NOTHING ANY MORE (2026-12-19). align() moves a line by
    the shift its neighbours agree on. Three Magnum P.I. episodes had been
    retimed against sound read 5.8 s early: each line off by its own amount,
    no shift to agree on, 70 % of lines right at best. Here the old times give
    the ORDER of the lines and nothing else; a line not heard is fitted between
    the ones that were. 94 % (measured on those three)."""
    if kind == "ass":
        lines, cues = parse_ass(raw)
        q = sorted((c for c in cues if c.get("talk") and not c.get("dup")), key=lambda c: c["a"])
    else:
        lines, cues = None, parse_srt(raw)
        q = cues
    W, own, first = [], [], {}
    for i, c in enumerate(q):
        for w in c["w"]:
            first.setdefault(i, len(W))
            W.append(w)
            own.append(i)
    m = match_words(W, [h[0] for h in heard])
    hits: dict = {}
    for a, b in sorted(m.items()):
        hits.setdefault(own[a], []).append((a, b))
    for i, c in enumerate(q):
        c["na"], n, g = None, len(c["w"]), hits.get(i)
        if not g:
            continue
        runs = [[g[0]]]
        for x in g[1:]:
            if heard[x[1]][1] - heard[runs[-1][-1][1]][2] > 1.5:
                runs.append([x])
            else:
                runs[-1].append(x)
        h = max(runs, key=len)
        if len(h) < max(1, (n + 2) // 3) or (n >= 4 and len(h) < 2):
            continue
        s, e = heard[h[0][1]][1], heard[h[0][1]][2]
        if e - s > 0.6:                        # a first word stretched back over the pause
            s = e - 0.5
        c["na"] = s - PER_WORD * (h[0][0] - first[i]) - LEAD
        c["nb"] = heard[h[-1][1]][2] + PER_WORD * (first[i] + n - 1 - h[-1][0]) + TAIL
    # out of order = matched to the wrong saying: the longest run going forward stays
    at = [(i, c["na"]) for i, c in enumerate(q) if c["na"] is not None]
    keep = {i for i, _ in _lis(at)}
    for i, _ in at:
        if i not in keep:
            q[i]["na"] = None
    i, rode = 0, 0
    while i < len(q) and keep:
        if q[i]["na"] is not None:
            i += 1
            continue
        j = i
        while j < len(q) and q[j]["na"] is None:
            j += 1
        need = [read_need(c) for c in q[i:j]]
        hi = q[j]["na"] - 0.05 if j < len(q) else None
        lo = q[i - 1]["nb"] + 0.05 if i else max(0.0, hi - sum(need))
        k = 1.0 if hi is None else min(1.0, max(0.15, (hi - lo) / sum(need)))
        for c, nd in zip(q[i:j], need):
            c["na"], c["nb"] = lo, lo + nd * k
            lo += nd * k + 0.02
        rode += j - i
        i = j
    if not keep:
        for c in q:
            c["na"], c["nb"] = c["a"], c["b"]
    if kind == "ass":                          # signs go with the spoken lines around them
        known = [(c["a"], c["na"] - c["a"]) for c in q]
        ka = [a for a, _ in known]
        for c in cues:
            if "na" not in c:
                near = known[max(0, bisect.bisect_left(ka, c["a"]) - 2):][:4]
                d = median([s for _, s in near]) if near else 0.0
                c["na"], c["nb"] = c["a"] + d, c["b"] + d
    moves = sorted(abs(c["na"] - c["a"]) for c in q)
    st = {"cues": len(cues), "spoken": sum(1 for c in q if len(c["w"]) >= 2), "found": len(keep),
          "moved": sum(1 for x in moves if x >= 0.1), "rode": rode, "heard_words": len(heard),
          "matched_words": len(m), "track_words": len(W), "was_off": sum(1 for x in moves if x >= 0.8),
          "median_move": round(median(moves), 2) if moves else None, "by": "its own words"}
    if kind == "ass":
        st["longer"] = tidy(sorted(cues, key=lambda c: c["a"]), True)
        return write_ass(lines, cues), st
    st["longer"] = tidy(cues, False)
    return write_srt(cues), st


def on_words(raw: str, kind: str, heard: list) -> tuple:
    """(lines looked at, share of them starting within a second of their words)."""
    import difflib
    q = parse_ass(raw)[1] if kind == "ass" else parse_srt(raw)
    q = sorted((c for c in q if c["w"]), key=lambda c: c["a"])
    W = [(w, i, k) for i, c in enumerate(q) for k, w in enumerate(c["w"])]
    d = {}
    for b in difflib.SequenceMatcher(None, [x[0] for x in W], [h[0] for h in heard], autojunk=False).get_matching_blocks():
        if b.size >= 3:
            for j in range(b.size):
                _, i, k = W[b.a + j]
                if k == 0:
                    d[i] = abs(q[i]["a"] - heard[b.b + j][1])
    return len(d), (sum(1 for x in d.values() if x <= 1.0) / len(d) if d else 0.0)


def best_of(raw: str, kind: str, heard: list) -> tuple:
    """realign(), or place() where the old times were too far gone for it."""
    a = realign(raw, kind, heard)
    n, good = on_words(a[0], kind, heard)
    if n < 30 or good >= 0.85:
        return a
    b = place(raw, kind, heard)
    nb, gb = on_words(b[0], kind, heard)
    return b if nb >= 0.9 * n and gb >= good + 0.08 and gb >= 0.85 else a
