r"""nuarr - two files, one recording: which of the two names is the wrong one?

samecheck.py proves that two episodes hold the same recording. The dates often
say which one is the fake; for two old episodes downloaded in one evening they
do not. Those were left to a person, listed under whichever file came LAST -
and on 2026-12-18 all three that were waiting were the RIGHT file. Your Garden
Made Perfect S01E03 is about Pam and Marcus and says so forty times; the copy
called S01E04 "Suzanne and Andy" was the fake. Replace would have deleted the
good one, and had, more than once.

THE WORDS SAY IT. What is said is compared with the title and the summary of
each of the two episodes, two ways that fail differently:
  - words(): the distinctive words of each summary, weighted by how rare they
    are in ordinary dialogue (dialogue_df.json, 121 episodes of 121 shows);
  - ask_ai(): the local model reads both summaries and the lines, twice, with
    the order swapped - an answer that follows the order is no answer.

MEASURED on 1,032 pairs from 121 episodes whose number is known. Words alone
picked the wrong one in 2-5 %, the model alone in 9 %. Both agreeing, with a
summary on the losing side that says enough to lose by (WEIGHT_SURE): none
wrong. That, and subtitles in both files that agree with each other, is SURE
and may act. Anything looser was still wrong about 2 % of the time, so it only
names its answer and a person presses the button.

SUBTITLES CAN LIE. One downloaded by name fits the name, not the sound. So the
text has to come from both files and be the same in both to count as sure.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import urllib.request

from .config import NO_WINDOW

SCORE_SURE, RATIO_SURE, WEIGHT_SURE = 5.0, 2.0, 35.0
SCORE_LIKELY, RATIO_LIKELY = 3.0, 1.5
SUBS_SAME = 0.6                  # share of one file's lines found in the other
MIN_TEXT = 3000

_STOP = set("""the and that this with from they their there then than when where what which while will would into onto over under after
before about against again another been being both but can could did does doing down during each even ever every few for get gets
got has have having her here hers him his how its just like made make makes many more most must new not now off one only other our
out own she should some such take takes them these those through too try tries trying until upon very was were who whom whose why
your you are all also any around back because between come comes find finds first goes going help helps know last left life
look looks man men woman part people set sets show still tell things think time turns two three until want wants way well
while year years day days night episode season series team finally begins soon decide decides discover discovers""".split())
_BG: dict = {}


def _bg() -> tuple[dict, int]:
    if not _BG:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "dialogue_df.json"), encoding="utf-8") as f:
            _BG.update(json.load(f))
    return _BG["df"], _BG["n"]


def _toks(s) -> list:
    return re.findall(r"[a-z][a-z']{2,}", (s or "").lower().replace("\u2019", "'"))


def _stem(w: str) -> str:
    w = re.sub(r"'s?$", "", w)
    for e in ("ies", "ing", "ed", "es", "s"):
        if w.endswith(e) and len(w) - len(e) >= 4:
            return w[:-len(e)]
    return w


# ------------------------------------------------------------- the text ----
def subtitle(path: str) -> str:
    """The longest English text subtitle inside the file, as SRT. '' = none."""
    from .jobs import _ffmpeg_exe
    ff = _ffmpeg_exe()
    try:
        p = subprocess.run([ff, "-hide_banner", "-nostdin", "-i", path], capture_output=True, timeout=90,
                           creationflags=NO_WINDOW).stderr.decode("utf-8", "replace")
        idx = [m.group(1) for m in re.finditer(
            r"Stream #0:(\d+)(?:\[[^\]]*\])?(?:\((\w+)\))?: Subtitle: (subrip|ass|ssa|mov_text|webvtt)", p)
            if (m.group(2) or "und") in ("eng", "und")][:4]
        best = ""
        for i in idx:                    # nearly always one; each is a read of the file
            t = subprocess.run([ff, "-v", "error", "-nostdin", "-i", path, "-map", f"0:{i}", "-f", "srt", "-"],
                               capture_output=True, timeout=600, creationflags=NO_WINDOW).stdout.decode("utf-8", "replace")
            best = t if len(t) > len(best) else best
        return re.sub(r"<[^>]+>|\{[^}]*\}", "", best)
    except Exception:                                            # noqa: BLE001
        return ""


def _lines(t: str) -> list:
    out = []
    for b in re.split(r"\n\s*\n", t.replace("\r", "")):
        x = " ".join(l.strip() for l in b.splitlines() if "-->" not in l and not l.strip().isdigit()).strip()
        if x and (not out or out[-1] != x):
            out.append(x)
    return out


def subs_alike(a: str, b: str) -> float | None:
    """How much of the shorter text is in the longer one, in three-word runs -
    two sources break the same line in different places."""
    def runs(t):
        w = re.findall(r"[a-z0-9']+", " ".join(_lines(t)).lower())
        return {tuple(w[i:i + 3]) for i in range(len(w) - 2)}
    if len(a) < MIN_TEXT or len(b) < MIN_TEXT:
        return None
    x, y = runs(a), runs(b)
    return round(len(x & y) / max(1, min(len(x), len(y))), 2) if x and y else None


# ------------------------------------------------------------- by words ----
def words(text: str, eps: dict, ka, kb, show: str) -> tuple[dict, dict]:
    """Evidence for each of two episodes: {score, weight, hits}. `eps` is
    {(season, episode): (title, summary)} for the whole show - a word many
    summaries use says nothing about one of them."""
    bg, nbg = _bg()
    df, bags = {}, {}
    for k, (t, o) in eps.items():
        bags[k] = ({_stem(w) for w in _toks(t)}, {_stem(w) for w in _toks(o)})
        for w in bags[k][0] | bags[k][1]:
            df[w] = df.get(w, 0) + 1
    cnt: dict = {}
    asis: dict = {}                              # the word as it is said, for the sentence
    for w in _toks(text):
        cnt[_stem(w)] = cnt.get(_stem(w), 0) + 1
        asis.setdefault(_stem(w), re.sub(r"'s?$", "", w))
    sw, cap = {_stem(w) for w in _toks(show)}, max(2, .12 * len(eps))

    def one(k, o) -> dict:
        (T, O), other = bags[k], bags[o][0] | bags[o][1]
        score = weight = 0.0
        hit = []
        for w in T | O:
            if w in other or w in sw or w in _STOP or df[w] > cap:
                continue
            rare = math.log((nbg + 1) / (bg.get(w, 0) + 1))
            if rare < 1.6:                       # said in a fifth of everything
                continue
            g = (1.5 if w in T else 1.0) * rare
            weight += g
            c = cnt.get(w, 0)
            if c:
                v = g * min(1.0, math.log2(1 + c) / 2.5)
                score += v
                hit.append((v, w, c))
        hit.sort(reverse=True)
        return {"score": score, "weight": weight, "hits": [(asis[w], c) for _, w, c in hit[:4]]}
    return one(ka, kb), one(kb, ka)


def _beats(w: dict, l: dict, score: float, ratio: float) -> bool:
    return w["score"] >= score and w["score"] >= ratio * l["score"] and len(w["hits"]) >= 2


# ---------------------------------------------------------- by the model ----
def _ask(show: str, text: str, x, y) -> str:
    from . import qwenvl
    p = (f"These are the subtitles of one episode of \"{show}\". Two episodes of the show are described below. "
         f"Which one is this?\n\nEPISODE A: {x[0]}\n{x[1][:700]}\n\nEPISODE B: {y[0]}\n{y[1][:700]}\n\n"
         f"SUBTITLES:\n{text}\n\nCompare the events, names and places in the subtitles with each description. "
         "Answer with one letter only: A, B, or U if the subtitles do not clearly fit one of them better than the other.")
    body = json.dumps({"model": qwenvl.MODEL_DEFAULT, "prompt": p, "stream": False, "keep_alive": qwenvl.KEEP_ALIVE,
                       "options": {"temperature": 0, "num_predict": 4, "num_ctx": 6144}}).encode("utf-8")
    req = urllib.request.Request(qwenvl.OLLAMA + "/api/generate", data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=240) as r:
        return (json.loads(r.read().decode("utf-8")).get("response") or "").strip()[:1].upper()


def ask_ai(show: str, text: str, ea, eb) -> int | None:
    """0 / 1 = the first / second episode, both ways round; None = no clear answer."""
    from . import gpubudget, qwenvl
    s = " / ".join(_lines(text))
    if len(s) > 11000:                           # ten pieces from across the episode
        seg = 1100
        step = (len(s) - seg) / 9
        s = " ... ".join(s[int(i * step):int(i * step) + seg] for i in range(10))
    try:
        if not qwenvl.present(qwenvl.MODEL_DEFAULT):
            return None
        if not gpubudget.make_room(gpubudget.COST_GB["qwenvl"], "which episode", 300)[0]:
            return None
        got = _ask(show, s, ea, eb), _ask(show, s, eb, ea)
    except Exception:                                            # noqa: BLE001
        return None
    return {("A", "B"): 0, ("B", "A"): 1}.get(got)


# --------------------------------------------------------------- verdict ----
def decide(show: str, ta: str, tb: str, eps: dict, ka, kb) -> dict:
    """{wrong: 0|1|None, sure, why, alike}. 0 = the file named ka is the wrong
    one. ta/tb: the subtitles of the two files, which hold one recording."""
    tag = lambda k: f"S{k[0]:02}E{k[1]:02}"                      # noqa: E731
    alike = subs_alike(ta, tb)
    out = {"wrong": None, "sure": False, "why": "", "alike": alike}
    if alike is not None and alike < SUBS_SAME:
        out["why"] = f"the two files' subtitles differ ({alike:.0%} alike), so one of them has the wrong subtitles"
        return out
    text = max(ta, tb, key=len)
    if len(text) < MIN_TEXT:
        out["why"] = "neither file has English text subtitles to compare with the episode summaries"
        return out
    if ka not in eps or kb not in eps:
        return out
    a, b = words(text, eps, ka, kb, show)
    side = 0 if a["score"] >= b["score"] else 1                  # the episode it IS
    w, l, kw, kl = (a, b, ka, kb) if side == 0 else (b, a, kb, ka)
    if not _beats(w, l, SCORE_LIKELY, RATIO_LIKELY):
        out["why"] = "what is said fits neither episode's summary clearly better"
        return out
    said = ", ".join(f"\"{x}\" {c}x" for x, c in w["hits"][:3])
    if not (eps[ka][1] and eps[kb][1]) or ask_ai(show, text, eps[ka], eps[kb]) != side:
        out["why"] = (f"it says {said}, which points to {tag(kw)} \"{eps[kw][0]}\", but the second check "
                      "did not agree")
        return out
    out.update(wrong=1 - side,
               sure=alike is not None and _beats(w, l, SCORE_SURE, RATIO_SURE) and l["weight"] >= WEIGHT_SURE,
               why=f"it is {tag(kw)} \"{eps[kw][0]}\": it says {said}; nothing like that for "
                   f"{tag(kl)} \"{eps[kl][0]}\"" if not l["hits"] else
                   f"it is {tag(kw)} \"{eps[kw][0]}\": it says {said}")
    return out


def group(path: str) -> str:
    m = re.search(r"-([A-Za-z0-9]+)\.\w+$", path or "")
    return m.group(1).lower() if m else ""


def shifted(show: str, files: list, eps: dict, step: int) -> list:
    """Of these files of one release group, the ones whose words fit the
    episode `step` away better than their own. A group that numbers a season
    from the wrong place gets every file of it wrong."""
    from concurrent.futures import ThreadPoolExecutor

    def one(f):
        k = (int(f["season"]), int(f["episode"]))
        o = (k[0], k[1] + step)
        if k not in eps or o not in eps:
            return None
        t = subtitle(f["path"])
        if len(t) < MIN_TEXT:
            return None
        a, b = words(t, eps, k, o, show)
        return k[1] if _beats(b, a, SCORE_LIKELY, RATIO_LIKELY) else None
    with ThreadPoolExecutor(2) as x:
        return sorted(n for n in x.map(one, files) if n is not None)
