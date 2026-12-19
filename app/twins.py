r"""nuarr - two copies of one title: which of them is the spare?

An upgrade, a restore or a rescan can leave two files for one episode or film
in the same folder, with the arr tracking one of them. The untracked one is
USUALLY the spare - but not always. Of the eleven found on 2026-12-19, four
(Greenland, Pokemon 3, Demon City Shinjuku, Harley Quinn S01E04) were the
FULLER copy, left untracked when a restore did not hold. "The arr does not
track it" is therefore not enough to throw a file away.

compare() answers with one of three words:
  "leftover"  the tracked copy is at least as good in every way checked, so
              the other one may go to the recycle bin
  "keep"      it is better in some way, or that cannot be told. A person
              decides; nothing is removed and nothing is imported over it.
  "unmeasured"  nuarr has not probed one of them yet - ask again later

Any other doubt is "keep".
"""
from __future__ import annotations

import os
import re

from .db import cursor

SHARE = 0.8          # the tracked copy must carry this much of the other's picture
_EDITION = re.compile(r"\{edition-([^}]*)\}", re.I)


def _facts(path: str) -> dict:
    """What nuarr measured about a file - never what its name claims."""
    with cursor() as cur:
        r = cur.execute("SELECT duration, height, video_codec, audio_langs FROM files "
                        "WHERE path=? ORDER BY (state IN ('deleted','duplicate')), id DESC LIMIT 1",
                        (path,)).fetchone()
    d = dict(r) if r else {}
    try:
        d["size"] = os.path.getsize(path)
    except OSError:
        d["size"] = 0
    m = _EDITION.search(os.path.basename(path))
    d["edition"] = m.group(1).strip().lower() if m else ""
    return d


def judge(left: dict, tracked: dict) -> tuple[str, str]:
    """The rule itself, on two fact sheets."""
    from .bitcut import _eff
    for who, d in (("this file", left), ("the tracked copy", tracked)):
        if not (d.get("size") and d.get("duration") and d.get("height") and d.get("video_codec")):
            return "unmeasured", f"{who} has not been measured yet, so the two cannot be compared"
    if left.get("edition") != tracked.get("edition"):
        return "keep", "the two are named as different editions"
    a, b = float(left["duration"]), float(tracked["duration"])
    if abs(a - b) > max(30.0, 0.02 * max(a, b)):
        return "keep", f"the two run for different lengths ({a / 60:.0f} and {b / 60:.0f} min)"
    la = {x.strip() for x in (left.get("audio_langs") or "").split(",") if x.strip() and x.strip() != "und"}
    lb = {x.strip() for x in (tracked.get("audio_langs") or "").split(",") if x.strip() and x.strip() != "und"}
    if la - lb:
        return "keep", f"this file has audio the tracked copy lacks ({', '.join(sorted(la - lb))})"
    ha, hb = int(left["height"]), int(tracked["height"])
    # 1604 and 2160 are both 4K: a cropped picture is not a smaller one
    if ha > hb * 1.4:
        return "keep", f"this file is the higher resolution ({ha} lines against {hb})"
    if hb > ha * 1.4:
        return "leftover", "the tracked copy is the higher resolution"
    share = (tracked["size"] / b / _eff(tracked["video_codec"])) / (left["size"] / a / _eff(left["video_codec"]))
    if share < SHARE:
        return "keep", (f"this file is the fuller one: the tracked copy carries about "
                        f"{round(share * 100)}% of its picture, codec allowed for")
    return "leftover", "the tracked copy is as good or better"


def compare(left: str, tracked: str) -> tuple[str, str]:
    try:
        return judge(_facts(left), _facts(tracked))
    except Exception as e:                                       # noqa: BLE001
        return "keep", f"the two could not be compared ({type(e).__name__})"
