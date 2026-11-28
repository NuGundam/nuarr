r"""Turn image subtitles into embedded text subtitles.

THE RULE
--------
Every English image subtitle that is not signs/songs gets OCR'd to SRT and
muxed in. The forced and default flags play no part in choosing; they are only
corrected afterwards.

WHY NOT THE TITLE ALONE - THE MEASUREMENT THAT DECIDED IT
---------------------------------------------------------
Titles cannot carry this decision. Across this library, English image subs by
title and cue count (NUMBER_OF_FRAMES, already in the probe):

    titled signs/songs        n=  300   median   65   p10  19   p90    181
    titled something else     n=3,677   median  664   p10 350   p90  2,085
    NO TITLE AT ALL           n=2,294   median  680   p10  78   p90  1,634

3,780 English image subs carry NO TITLE - the single largest group - so a
title regex is blind to most of the library. But the cue counts separate
cleanly: signs top out around 181, dialogue starts around 350. Hence the
threshold at 300, which sits in that gap, with the title regex kept as a
second way in for a dense track that is honestly labelled.

The bias is deliberate. Wrongly skipping a dialogue track leaves the file as
it is today - it still transcodes, and nothing is lost. Wrongly converting a
signs track embeds 65 lines of scattered captions as "English (OCR)" and
marks it default, which is actively worse than doing nothing. So borderline
cases skip.

WHY SRT AND NOT ASS
-------------------
ASS exists for positioning, styling and karaoke - exactly the signs category
excluded here. OCR output is plain timed text with no styling to preserve, so
ASS adds nothing and costs something: Plex hands SRT to clients as text for
client-side rendering, while complex ASS often forces server-side burn-in,
which is a transcode. ASS would partly recreate the problem this solves.

WHY EMBEDDED, AND WHY THE PGS SURVIVES
--------------------------------------
A sidecar is one arr rename away from being orphaned, so the SRT goes in the
file. The original PGS is KEPT but demoted to default=0/forced=0. Demoting is
what actually stops the transcode; deleting it would only save ~19 MB a file
(~105 GB across the library) and would be irreversible if OCR mangled a line.
"""
from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import re
import shutil
import subprocess
import tempfile

from .config import NO_WINDOW, SETTINGS, hidden_si

# PGS ONLY, because pgsrip is PGS-rip. Including VOBSUB/DVB here was a bug
# caught on the first real batch: `-c:s copy` into a .sup container is invalid
# for them and ffmpeg refuses outright -
#     Not enough data, skipping 2672 bytes
#     Error submitting a packet to the muxer: Invalid data found
# and even had extraction worked, pgsrip cannot read VOBSUB. DVD subtitles
# need a different OCR tool entirely; they are out of scope rather than
# silently failing per file.
IMG_CODECS = {"hdmv_pgs_subtitle", "pgssub"}
# Recognised so they can be reported as skipped-with-a-reason rather than
# quietly ignored.
OTHER_IMG_CODECS = {"dvd_subtitle", "dvdsub", "dvb_subtitle"}
TEXT_CODECS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}
# LEARNED FROM THIS LIBRARY, not guessed. tools/sub_title_learn.py labels every
# image sub that has a cue count (sparse = signs, dense = dialogue) and scores
# title tokens by log-odds. On a 1,209-track holdout: precision 100%, recall
# 67%, and it showed the original hand-written pattern below caught only
# 276 of 565 titled signs tracks - 49%.
#
# What it found that the guess missed, with counts:
#
#     English (Foreign)        48      English (Forced)          27
#     English Forced [USBD]    26      English (Forced only)     17
#     English Subs Retail      23      Titles and Signs          15
#
# ONLY THE SEMANTIC ONES ARE ADOPTED. The learner also ranked `usbd`, `retail`,
# `official` and `vobsub` highly, but those are source and format markers that
# merely correlate with one distributor's habits - they say nothing about what
# a track CONTAINS, and encoding them would break on the next release group.
# `forced`, `foreign` and `titles` describe the content itself and travel.
#
# `forced` is also a correction to my own reasoning: I argued the forced flag
# was irrelevant to this decision. As a FLAG it largely is - but as a WORD in
# the title it scores signs=60 against dialogue=3, which means the old
# PowerShell's instinct about forced subs in anime was better founded than my
# dismissal of it.
SIGNS_RE = re.compile(
    r"sign|song|s\s*&\s*s|s\s*/\s*s|typeset|caption"
    r"|forced|foreign|\btitles\b", re.I)

# DENSITY, NOT TOTAL. Cues per minute separates the two far better than an
# absolute count, because an absolute count cannot tell a 22-minute cartoon
# from a two-hour film:
#
#     signs-titled      n=  390   median  1.3 cues/min   p10 0.1   p90  3.7
#     dialogue-titled   n=2,308   median 13.7 cues/min   p10 9.6   p90 17.3
#
# A gap from 3.7 to 9.6 is far wider than the absolute version's 181 to 350.
# The fixed floor was skipping real dialogue on short-form content - caught on
# 'The Batman' S02E05, an 'English (SDH)' track with 266 display sets over a
# 22-minute episode, which the absolute rule called signs and which is plainly
# dialogue.
SIGNS_MAX_CPM = 6.0

# Kept only for files whose duration cannot be read, where density cannot be
# computed at all. Same distribution as before: signs p90=181, dialogue p10=350.
SIGNS_MAX_CUES = 300

# Above this many CUES (not display sets), a track is dialogue and no other
# signal gets a vote. Deliberately far above anything signs can reach: the
# heaviest typeset anime signs tracks in this library sit in the low hundreds,
# while the misread films start at ~540 and run to 2,081. 500 leaves a wide gap
# on both sides rather than splitting a difference.
DIALOGUE_MIN_CUES = 500

# Titles that positively mean dialogue, and therefore override a sparse count.
# Learned, with evidence: `sdh` scored 0 signs against 393 dialogue, `dialogue`
# 1 against 344, `translation` 0 against 87. A track that says it is SDH and
# looks thin is a short episode, not a signs track.
DIALOGUE_RE = re.compile(r"\bsdh\b|dialog|\bfull\b|translation|complete", re.I)

# NUMBER_OF_FRAMES IS NOT A CUE COUNT. It counts PGS display sets, and a
# subtitle needs two of them - one to draw it, one to clear it. Measured on
# two real files:
#
#     Blindspot  frames 2010 -> OCR 953  = 2.11x
#     Boruto     frames  770 -> OCR 377  = 2.04x
#
# Comparing an OCR cue count directly against frames therefore reads a clean
# pass as ~50% and rejects it. Boruto was rejected exactly that way - "49%,
# OCR mostly failed" - when it had in fact recovered about 98% of its real
# cues. Frames are halved before any comparison.
FRAMES_PER_CUE = 2.0

# Of the cues actually expected, how many must survive OCR. Applied after the
# halving above, so this is a real proportion rather than an artefact.
#
# 0.55, down from 0.7 - which was set on two data points and then rejected 22
# real files in the first 750, all clustered at ~68% with 900+ recovered cues
# apiece. A track that dense, which has also passed the gibberish and letter
# checks, is a usable subtitle; the frames-per-cue ratio simply is not exactly
# 2.0 on every mux. What this guard exists for is the catastrophic case,
# measured at 12% - and 55% separates that from the healthy 94-98% cluster
# with room on both sides.
MIN_RECOVERY = 0.55
MIN_CUES = 40

TESSERACT_DIR = r"C:\Program Files\Tesseract-OCR"


def tesseract_dir() -> str:
    """nuarr's own copy first, the system install second.

    DataDir\\tesseract is where the installer lands the bundled build and
    where a self-update can refresh it - the same arrangement as ffmpeg. The
    Program Files path is the dev box's hand-installed copy and any machine
    where someone installed Tesseract themselves.
    """
    from .config import DATA_DIR
    own = os.path.join(str(DATA_DIR), "tesseract")
    if os.path.exists(os.path.join(own, "tesseract.exe")):
        return own
    return TESSERACT_DIR


# ------------------------------------------------------- settings-driven ----
# Every threshold above is the MEASURED default; these accessors let the OCR
# settings page override them without touching the reasoning that set them.

def _s(key: str, default, library: str | None = None):
    r"""A setting, per library, falling back to the global default.

    PER LIBRARY BECAUSE THE ANSWER IS. An anime shelf is the case these
    thresholds were measured on - dense typeset signs, untitled tracks,
    dual-audio releases - and a live-action film library shares almost none
    of that. The overrides live in one dict keyed by library name so a
    library that has said nothing keeps following the global default rather
    than freezing a copy of it.
    """
    if library:
        per = getattr(SETTINGS, "subocr_libs", None) or {}
        lib = per.get(library) or {}
        if key in lib and lib[key] is not None:
            return lib[key]
    v = getattr(SETTINGS, key, None)
    return default if v is None else v


# ---------------------------------------------------- what each library HAS --
# Signs and forced switches must not be offered to a library that contains
# neither: an option that can never do anything reads as a decision, and the
# person is left wondering why it changes nothing. Counting them means
# walking the probes, which is the 188 MB parse the language page was
# rewritten to avoid - so it is done once and cached, off the request path.

_KINDS: dict = {"at": 0.0, "data": {}}
_KINDS_TTL = 900.0


# NO LIBRARY-WIDE BACKFILL, DELIBERATELY. Measuring every file that owns an
# image sub means 5,947 of them here, and the measurement cannot be had without
# demuxing each container end to end - ~15s for a 2 GB episode read cold, ~25
# hours for the set. (Warm re-reads finish in under a second, which is exactly
# how the cost got underestimated the first time: every "fast" sample was a
# file read moments earlier.) The verdict is only ever consulted for files the
# OCR sweep is about to act on, so it is measured there, a batch at a time, and
# the other five thousand are never read at all.
def warm_caches() -> None:
    """Fill the settings-page caches once, at startup, off the request path.

    Both of these are computed lazily by whichever page asks first, and the
    page that does NOT ask first shows a blank where the numbers belong. The
    subtitle panel on the codec page appeared empty - "no picture subtitle
    tracks" on a library with 4,243 of them - until the OCR engines page had
    been opened, because that page happened to be the one that warmed the
    cache. Same data, different door, and the door you came through decided
    whether you saw it.

    Doing it at boot means the first page load of the day is the correct one.
    Deliberately quiet: a failure here costs a cold cache, nothing more.
    """
    try:
        library_track_kinds(force=True)
    except Exception:                                        # noqa: BLE001
        pass
    try:
        # The engine probe spawns a child and imports paddle in it; the OCR
        # page waits on that too.
        paddle_info()
    except Exception:                                        # noqa: BLE001
        pass


def library_track_kinds(force: bool = False, blocking: bool = True) -> dict:
    """Per library: how many image, signs, forced and dialogue subs exist.

    STALE BEATS SLOW on the settings page. A cached answer a few minutes old
    is right for a decision about how to handle subtitles - the counts move
    when a scan imports files, not while somebody reads the page - so a warm
    cache is served immediately and refreshed on a thread behind it. Only the
    very first call on a cold start has nothing to serve.
    """
    now = time.time()
    # COLD IS ALSO NOT A REASON TO BLOCK THE PAGE. With nothing cached the
    # first open of the OCR page sat on this for four seconds of JSON
    # parsing. A non-blocking caller gets zeros and a "counting" flag at
    # once, the count runs behind it, and the page's next poll has it.
    if not force and not blocking and not _KINDS["data"]:
        if not _KINDS.get("busy"):
            _KINDS["busy"] = True

            def _cold():
                try:
                    library_track_kinds(force=True)
                finally:
                    _KINDS["busy"] = False
            threading.Thread(target=_cold, name="subocr-kinds",
                             daemon=True).start()
        try:
            return {l.name: {"image": 0, "signs": 0, "forced": 0,
                             "dialogue": 0, "files": 0, "counting": True}
                    for l in (SETTINGS.libraries or [])}
        except Exception:                                # noqa: BLE001
            return {}
    if not force and _KINDS["data"]:
        if (now - _KINDS["at"]) < _KINDS_TTL:
            return dict(_KINDS["data"])
        # Stale: hand back what we have and refresh behind the request.
        if not blocking and not _KINDS.get("busy"):
            _KINDS["busy"] = True

            def _bg():
                try:
                    library_track_kinds(force=True)
                finally:
                    _KINDS["busy"] = False
            threading.Thread(target=_bg, name="subocr-kinds",
                             daemon=True).start()
            return dict(_KINDS["data"])
    out: dict = {}
    try:
        from .db import cursor
        with cursor() as cur:
            # THE JSON FILTER IS THE WHOLE OPTIMISATION. Parsing 39,000 probe
            # blobs to count picture subtitles took seconds and blocked the
            # page; only files that actually contain a PGS track can
            # contribute to any of these counters, and SQLite can decide that
            # with a substring test far cheaper than json.loads can. On this
            # library it takes the parse set from ~39,000 rows to ~6,600.
            # Every library still gets a row, so a library with no image subs
            # reports zeros rather than going missing.
            for lname, in cur.execute(
                    "SELECT DISTINCT library FROM files "
                    "WHERE library IS NOT NULL").fetchall():
                out[lname] = {"image": 0, "signs": 0, "forced": 0,
                              "dialogue": 0, "files": 0}
            rows = cur.execute(
                "SELECT f.library, p.json FROM file_probes p "
                "JOIN files f ON f.id=p.file_id "
                "WHERE f.library IS NOT NULL AND f.state NOT IN "
                "('deleted','duplicate') "
                "AND (p.json LIKE '%hdmv_pgs_subtitle%' "
                "     OR p.json LIKE '%pgssub%')").fetchall()
        for r in rows:
            slot = out.setdefault(r["library"], {"image": 0, "signs": 0,
                                                 "forced": 0, "dialogue": 0,
                                                 "files": 0})
            try:
                d = json.loads(r["json"])
            except Exception:                            # noqa: BLE001
                continue
            slot["files"] += 1
            subs = [s for s in (d.get("streams") or [])
                    if s.get("codec_type") == "subtitle"]
            mins = duration_min(d)
            for s in subs:
                if (s.get("codec_name") or "").lower() not in IMG_CODECS:
                    continue
                slot["image"] += 1
                if (s.get("disposition") or {}).get("forced"):
                    slot["forced"] += 1
                sg, _ = is_signs(s, mins)
                slot["signs" if sg else "dialogue"] += 1
    except Exception:                                    # noqa: BLE001
        pass
    _KINDS.update(at=now, data=out)
    return dict(out)


def signs_max_cpm(library: str | None = None) -> float:
    return float(_s("subocr_signs_max_cpm", SIGNS_MAX_CPM, library))


def dialogue_min_cues(library: str | None = None) -> int:
    return int(_s("subocr_dialogue_min_cues", DIALOGUE_MIN_CUES, library))


def enabled_for(library: str | None) -> bool:
    """Is conversion switched on for this library at all?"""
    return bool(_s("subocr_auto", True, library))


def _tags(s: dict) -> dict:
    return s.get("tags") or {}


def _title(s: dict) -> str:
    return str(_tags(s).get("title") or "").strip()


def _english(s: dict) -> bool:
    """English, or unlabelled.

    Untagged tracks count as English deliberately: 3,780 of these carry no
    title and many carry no language either, and excluding them would skip
    most of the files that need this.
    """
    l = str(_tags(s).get("language") or "").strip().lower()
    return l.startswith("en") or l in ("", "und")


def cues(s: dict) -> int | None:
    """Cue count from the container, without decoding anything."""
    t = _tags(s)
    for k in ("NUMBER_OF_FRAMES", "NUMBER_OF_FRAMES-eng"):
        try:
            return int(t[k])
        except (KeyError, TypeError, ValueError):
            continue
    return None


def duration_min(probe: dict) -> float | None:
    """Runtime in minutes, or None. Needed to judge cue density."""
    try:
        d = float((probe.get("format") or {}).get("duration") or 0)
    except (TypeError, ValueError):
        return None
    return d / 60.0 if d > 0 else None


def is_signs(s: dict, minutes: float | None = None,
             library: str | None = None) -> tuple[bool, str]:
    """Signs/songs by title OR by being too sparse to be dialogue.

    An unknown cue count is treated as signs - i.e. skipped. A track that
    does not say how big it is cannot be shown to be dialogue, and the whole
    bias of this module is that skipping is the safe error.
    """
    # SIZE BEATS EVERY OTHER SIGNAL, and is checked before them.
    #
    # Both tests below are inferences about content; this one is close to a
    # measurement. A signs/songs track is a handful of captions - John Wick's
    # real one is 37 cues. Nothing carrying hundreds of cues is signs, whatever
    # its title says and whatever its density works out to.
    #
    # Both other tests were getting this wrong on the same films:
    #
    #   density - John Wick's dialogue track is 705 cues over 122 min = 5.8
    #             cues/min, under the 6.0 floor, because the film is quiet. So
    #             is Blade Runner 2049, at exactly 6.0. Sparse dialogue is
    #             still dialogue.
    #   title   - mkvmerge writes descriptive names like "Subtitle (PGS),
    #             English, 1601 captions", and SIGNS_RE matches "caption".
    #             The word is in there because the track is BIG.
    #
    # Consequence when it goes wrong: the track is skipped as signs, on the
    # premise that signs get burned into the picture instead - and for an HDR
    # file nothing is ever burned, so no text version exists at all. Plex then
    # paints the pictures on the CPU at playback, which is a full re-encode of
    # a 4K HDR film. That is the most expensive thing this system exists to
    # prevent, and it was reachable through a rounding error on cues per minute.
    n_now = cues(s)
    if n_now is not None and (n_now / FRAMES_PER_CUE) >= dialogue_min_cues(library):
        return False, (f"{int(n_now / FRAMES_PER_CUE)} cues - far too many to be "
                       f"signs, whatever the title says")
    if SIGNS_RE.search(_title(s)):
        return True, f"title {_title(s)!r} reads as signs/songs"
    if DIALOGUE_RE.search(_title(s)):
        # An explicit dialogue name beats a thin count. Checked AFTER the signs
        # patterns so a title carrying both words still reads as signs.
        return False, f"title {_title(s)!r} states dialogue"
    n = cues(s)
    if n is None:
        # UNKNOWN IS NOT SIGNS. Treating it as such skipped 3,634 tracks -
        # more than it converted. NUMBER_OF_FRAMES is an mkvmerge statistics
        # tag, so anything muxed by another tool simply has no cue count, and
        # that says nothing about what the track contains.
        #
        # These pass the cheap filter and are decided for real after OCR,
        # where the cue count is a fact rather than a missing tag. See
        # validate(): an unconfirmed track producing fewer than
        # SIGNS_MAX_CUES cues is rejected there instead. Signs tracks are
        # small, so the wasted OCR is seconds, not minutes.
        return False, "cue count unknown - will be confirmed after OCR"
    if minutes and minutes > 0:
        cpm = (n / FRAMES_PER_CUE) / minutes
        if cpm < signs_max_cpm(library):
            return True, (f"{cpm:.1f} cues/min over {minutes:.0f} min - below "
                          f"the {signs_max_cpm(library)} dialogue floor")
        return False, f"{n} display sets, {cpm:.1f} cues/min"
    # No duration: density cannot be computed, so fall back to the absolute
    # floor. Weaker, and the reason the floor is kept at all.
    if n < SIGNS_MAX_CUES:
        return True, (f"only {n} display sets and no duration to judge "
                      f"density - below the {SIGNS_MAX_CUES} floor")
    return False, f"{n} display sets (no duration available)"


def _is_commentary(s: dict) -> bool:
    """A commentary track, by the same test the rules engine uses."""
    try:
        from . import rules
        if not rules.CONFIG.get("dropCommentarySubs", False):
            return False
        return bool(rules.CONFIG["commentaryPattern"].search(_title(s)))
    except Exception:
        return False


def _never_burned(probe: dict) -> bool:
    """Will the encode rules refuse to paint signs into this file, ever?

    Read from rules.CONFIG rather than duplicated, so the two cannot drift:
    the only thing worse than this check being absent is it disagreeing with
    the rule it is meant to mirror. Imported lazily - subocr is imported by
    the job path that rules also feeds, and a module-level import is a cycle.
    """
    try:
        from . import rules
        C = rules.CONFIG
    except Exception:
        return False
    if not C.get("burnEnabled", True):
        return True
    if not C.get("burnOnHDR", False):
        for s in (probe.get("streams") or []):
            if s.get("codec_type") != "video":
                continue
            tr = str(s.get("color_transfer") or "").lower()
            if tr in ("smpte2084", "arib-std-b67"):
                return True
    return False


# A TYPESET TRACK IS NOT A DIALOGUE TRACK, and OCR is the wrong tool for it.
#
# Some PGS tracks carry dialogue AND typeset signs in one stream: a title card
# across the top, a name label placed over the Japanese one, karaoke with its
# translation. OCR turns all of that into lines of text at the bottom of the
# screen. Position tags recover roughly where a sign belonged, but never its
# styling, and never two blocks that belong in two places. Burning those into
# the picture keeps what the typesetter drew; OCR discards it.
#
# The tell is the BITMAP SIZE, not its position, and it is readable without
# OCR at all - decoding the PGS gives geometry for free. Measured on two real
# tracks:
#
#   Detective Conan, hybrid   median bitmap 47% of frame height, 54% of cues
#                             taller than 30% - full-frame canvases with the
#                             sign placed inside them
#   Bleach, plain dialogue    median bitmap 5% of frame height, 0% of cues
#                             taller than 30% - one or two lines, nothing else
#
# Position turned out to be a poor discriminator (15% vs 8% of cues away from
# the bottom); height separates them by a factor of nine.
TYPESET_TALL_FRAC = 0.30      # a bitmap this tall is a canvas, not a line
TYPESET_SHARE = 0.20          # this many such cues means the track is typeset


def _shape_from_headers(sup: str, sample: int = 400) -> dict | None:
    r"""Bitmap heights straight out of the PGS segment headers. No decode.

    WHY THIS EXISTS. The measurement below asked read_sup() for the display
    sets and then used nothing but `.shape[0]` off each one - it RLE-decoded
    megabytes of pixel data to read a number the format writes down in plain
    bytes. Measured on two Detective Conan tracks: 24.0s and 27.9s to decode,
    0.01s to parse the headers, identical verdicts. At ~27s a file the check
    could only ever live inside the OCR job; at 0.01s it can live in the probe,
    which is the whole point - a typeset file should never enter the OCR queue
    to begin with.

    A .sup is a flat run of segments:
        "PG" | PTS(4) | DTS(4) | type(1) | length(2) | payload(length)
    Two types carry what we need:
        0x16 PCS - opens with video_width(2), video_height(2)
        0x15 ODS - object_id(2) version(1) seq_flag(1) data_len(3)
                   then, when seq_flag has 0x80 set (this is the FIRST packet
                   of the object), width(2) height(2). Continuation packets
                   carry no dimensions, which is why the flag is checked -
                   counting them would score one tall sign as several.

    Returns None rather than a verdict when the file yields nothing parseable,
    so the caller can fall back to the decoder instead of trusting a guess.
    """
    try:
        import statistics as _st
        import struct as _sk
        with open(sup, "rb") as fh:
            buf = fh.read()
    except Exception:                                        # noqa: BLE001
        return None
    heights, vh, i, n = [], 0, 0, len(buf)
    while i + 13 <= n:
        if buf[i:i + 2] != b"PG":
            # Not a segment boundary. Walking forward a byte at a time is the
            # honest response to a truncated or padded file - the alternative
            # is trusting a length field that just proved unreliable.
            i += 1
            continue
        stype = buf[i + 10]
        slen = _sk.unpack(">H", buf[i + 11:i + 13])[0]
        p = i + 13
        if p + slen > n:
            break                                  # truncated tail, stop here
        if stype == 0x16 and slen >= 4 and not vh:
            vh = _sk.unpack(">H", buf[p + 2:p + 4])[0]
        elif stype == 0x15 and slen >= 11 and buf[p + 3] & 0x80:
            heights.append(_sk.unpack(">H", buf[p + 9:p + 11])[0])
        i = p + slen
    if not heights or not vh:
        return None
    hs = [h / vh for h in heights]
    if sample and len(hs) > sample:
        hs = hs[::len(hs) // sample or 1]
    tall = sum(1 for h in hs if h > TYPESET_TALL_FRAC)
    return {"cues": len(hs), "median_h": round(_st.median(hs), 3),
            "tall_share": round(tall / len(hs), 3)}


def track_shape(sup: str, sample: int = 400) -> dict:
    """Geometry of a PGS track - is it dialogue, or typeset signs?

    Cheap on purpose: measures the display sets, no OCR and no GPU, so a
    planner can ask before committing to an approach. The headers answer this
    on their own; the decoder below is the fallback for a track they cannot
    describe.
    """
    out = {"cues": 0, "median_h": 0.0, "tall_share": 0.0,
           "typeset": False, "why": ""}
    fast = _shape_from_headers(sup, sample)
    if fast:
        out.update(fast)
        out["typeset"] = out["tall_share"] >= TYPESET_SHARE
        out["why"] = (
            f"{out['tall_share']:.0%} of cues use a bitmap taller than "
            f"{TYPESET_TALL_FRAC:.0%} of the frame "
            f"(median {out['median_h']:.0%}) - "
            + ("typeset signs, which OCR would flatten into text at the bottom"
               if out["typeset"] else "ordinary dialogue lines"))
        return out
    try:
        import importlib.util as _il
        import statistics as _st
        here = os.path.dirname(os.path.abspath(__file__))
        spec = _il.spec_from_file_location(
            "_pw_shape", os.path.join(here, "paddle_worker.py"))
        pw = _il.module_from_spec(spec)
        spec.loader.exec_module(pw)
        cues = pw.read_sup(sup)
    except Exception as e:                                   # noqa: BLE001
        out["why"] = f"could not decode the track: {type(e).__name__}: {e}"
        return out
    if not cues:
        out["why"] = "no cues decoded"
        return out
    if sample and len(cues) > sample:
        step = len(cues) // sample or 1
        cues = cues[::step]
    vh = cues[0][6] or 1
    heights = [c[0].shape[0] / vh for c in cues]
    tall = sum(1 for h in heights if h > TYPESET_TALL_FRAC)
    out["cues"] = len(cues)
    out["median_h"] = round(_st.median(heights), 3)
    out["tall_share"] = round(tall / len(cues), 3)
    out["typeset"] = out["tall_share"] >= TYPESET_SHARE
    out["why"] = (
        f"{out['tall_share']:.0%} of cues use a bitmap taller than "
        f"{TYPESET_TALL_FRAC:.0%} of the frame (median {out['median_h']:.0%}) - "
        + ("typeset signs, which OCR would flatten into text at the bottom"
           if out["typeset"] else "ordinary dialogue lines"))
    return out


def record_shape(file_id: int, rel: int, shape: dict) -> None:
    """Remember what a track turned out to be, so the planner can ask cheaply.

    track_shape() needs the track EXTRACTED, which is far too expensive to do
    while planning 39,000 files. The OCR pass already pays that cost, so what
    it learned is written down here and decide() reads it for free. A file
    nobody has looked at yet simply has no answer, and nothing changes.

    FILE_ID 0 IS A CALLER BUG, NOT A CASE. There is no row to hang the answer
    on, so there is nothing to do but return - but returning quietly is how a
    whole run's worth of measurements went into the bin unnoticed when the
    subtitle worker forgot to pass job.file_id. Say so, once, loudly enough to
    find, and let the conversion carry on regardless.
    """
    if not file_id:
        try:
            from . import joblog as _jl
            _jl.log(f"internal: track shape for rel {rel} measured but not "
                    f"saved - the caller passed no file id", "warn")
        except Exception:                                    # noqa: BLE001
            pass
        return
    try:
        from .db import cursor
        with cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sub_shape(
                    file_id  INTEGER NOT NULL,
                    rel      INTEGER NOT NULL,
                    typeset  INTEGER NOT NULL DEFAULT 0,
                    median_h REAL, tall_share REAL, at REAL,
                    PRIMARY KEY (file_id, rel))""")
            cur.execute(
                "INSERT INTO sub_shape(file_id,rel,typeset,median_h,tall_share,at)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(file_id,rel) DO UPDATE SET "
                " typeset=excluded.typeset, median_h=excluded.median_h,"
                " tall_share=excluded.tall_share, at=excluded.at",
                (int(file_id), int(rel), 1 if shape.get("typeset") else 0,
                 shape.get("median_h"), shape.get("tall_share"), time.time()))
    except Exception:                                        # noqa: BLE001
        pass                       # bookkeeping must never fail a conversion


def forget_shapes(file_id: int) -> None:
    r"""Drop this file's shape verdicts. Called when the file has been rewritten.

    THE SAME TRAP audiolang.invalidate() EXISTS FOR. A verdict is recorded
    against a track NUMBER, and track numbers slide when tracks are dropped -
    burn a typeset track out of a file and "rel 0 is typeset" now describes
    whatever moved up into that slot. Left in place it would send a dialogue
    track to the burner on the next pass. Cheaper to measure again than to
    reason about which of the old numbers survived.
    """
    if not file_id:
        return
    try:
        from .db import cursor
        with cursor() as cur:
            cur.execute("DELETE FROM sub_shape WHERE file_id=?",
                        (int(file_id),))
    except Exception:                                        # noqa: BLE001
        pass


def _probe_duration(probe: dict) -> float:
    r"""Runtime in seconds, from wherever this probe happens to keep it.

    format.duration is missing often enough to matter - some MKVs carry it
    only on the streams - and without it the progress bar has no denominator
    and falls back to a barber's pole. That was the difference between a
    Fist of the North Star episode showing a real percentage and showing
    twenty-one seconds of stripes.
    """
    try:
        d = float((probe.get("format") or {}).get("duration") or 0)
        if d > 0:
            return d
    except (TypeError, ValueError):
        pass
    best = 0.0
    for s in (probe.get("streams") or []):
        for key in ("duration",):
            try:
                v = float(s.get(key) or 0)
            except (TypeError, ValueError):
                continue
            best = max(best, v)
        # Matroska hangs the runtime off a tag rather than the stream.
        tags = s.get("tags") or {}
        for key in ("DURATION", "duration"):
            t = tags.get(key)
            if not t:
                continue
            try:
                h, m, sec = str(t).split(":")
                best = max(best, int(h) * 3600 + int(m) * 60 + float(sec))
            except (ValueError, TypeError):
                continue
    return best


def _extract_sup_watched(path: str, rel: int, work: str, tag: str,
                         duration: float, on_frac=None) -> str:
    r"""extract_sup(), but reporting how far through the container it is.

    REAL PROGRESS, NOT A GUESS. ffmpeg's -progress stream emits out_time_ms,
    which for a stream copy is the position in the INPUT timeline it has
    demuxed to - so against the file's duration it is genuinely "how much of
    this file have we read". That matters here because the read is the whole
    cost (ten to twenty seconds on a cold 2 GB episode) and a spinner alone
    cannot tell a slow disk from a stuck one.

    Falls back to the plain extract when the duration is unknown, rather than
    inventing a denominator.
    """
    sup = os.path.join(work, f"{tag}.en.sup")
    args = [_ffmpeg(), "-y", "-v", "error", "-nostats",
            "-progress", "pipe:1", "-i", path,
            "-map", f"0:s:{rel}", "-c:s", "copy", sup]
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, encoding="utf-8", errors="replace",
                         creationflags=NO_WINDOW, startupinfo=_hidden(),
                         env=_env())
    hook = getattr(_TLS, "on_child", None)
    if hook:
        try:
            hook(p)
        except Exception:                                    # noqa: BLE001
            pass
    try:
        for line in p.stdout or []:
            if not line.startswith("out_time_ms=") or not on_frac:
                continue
            try:
                us = int(line.split("=", 1)[1].strip())
            except ValueError:
                continue                      # ffmpeg emits N/A before it starts
            if duration > 0:
                on_frac(max(0.0, min(1.0, (us / 1e6) / duration)))
        p.wait(timeout=3600)
    except Exception:                                        # noqa: BLE001
        try:
            p.kill()
        except Exception:                                    # noqa: BLE001
            pass
    finally:
        if hook:
            try:
                hook(None)
            except Exception:                                # noqa: BLE001
                pass
        try:
            if p.stderr:
                p.stderr.read()
        except Exception:                                    # noqa: BLE001
            pass
    if not os.path.exists(sup) or os.path.getsize(sup) < 1024:
        raise RuntimeError("sup extraction produced nothing")
    return sup


def _probe_streams(path: str) -> dict | None:
    """ffprobe this file's streams right now. None when it cannot be read."""
    exe = os.path.join(os.path.dirname(_ffmpeg()), "ffprobe.exe")
    if not os.path.exists(exe):
        exe = "ffprobe"
    try:
        p = subprocess.run(
            [exe, "-v", "error", "-show_streams", "-show_format",
             "-of", "json", path],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
            creationflags=NO_WINDOW, startupinfo=_hidden())
        return json.loads(p.stdout or "{}") or None
    except Exception:                                        # noqa: BLE001
        return None


def measure_file(file_id: int, path: str, probe: dict,
                 work_root: str | None = None) -> int:
    r"""Measure every image sub in one file and write the verdicts down.

    This is the probe-time entry point. It costs an extract (~0.3s, a stream
    copy of one small track) plus a header parse (~0.01s) per image sub, which
    is what makes it affordable here rather than inside the OCR job - and
    measuring here is what keeps a typeset file out of the OCR queue entirely.

    Returns how many tracks it measured. Never raises: a file that will not
    demux is a file with no verdict, which is the same state it was in before.
    """
    from .rules import IMAGE_SUB_CODECS       # imported where used, as above

    # READ THE FILE, NOT THE DATABASE, BEFORE MAPPING A TRACK NUMBER.
    #
    # `rel` is an index among the file's subtitle streams, and those slide
    # every time the file is rewritten. The stored probe for The Big Bang
    # Theory S01E03 listed one subtitle - the PGS at rel 0 - while the file on
    # disk had two, because nuarr had already OCR'd it and put the text track
    # first. So `-map 0:s:0` extracted the SRT into a .sup, ffmpeg wrote
    # nothing, and every one of these files came back "could not measure the
    # picture subtitles - leaving it for the OCR to decide". Ten out of ten in
    # the first measured batch: the check was reading a file that no longer
    # existed in that shape.
    #
    # One ffprobe against a demux is free, and it also settles the other half:
    # a file whose picture subtitle has already been converted has nothing to
    # measure, and the fresh layout says so where the stale one could not.
    fresh = _probe_streams(path)
    if fresh is not None:
        probe = fresh
    subs = [s for s in (probe.get("streams") or [])
            if s.get("codec_type") == "subtitle"]
    n = 0
    work = None
    try:
        for rel, s in enumerate(subs):
            if (s.get("codec_name") or "").lower() not in IMAGE_SUB_CODECS:
                continue
            if work is None:
                work = tempfile.mkdtemp(prefix="shape_", dir=work_root or None)
            try:
                dur = _probe_duration(probe)
                _SCREEN["track"] = rel
                _SCREEN["frac"] = 0.0
                _SCREEN["cues"] = cues(s) or 0
                _SCREEN["verdict"] = ""
                _SCREEN["tall_share"] = _SCREEN["median_h"] = None
                sup = _extract_sup_watched(
                    path, rel, work, f"m{file_id}_{rel}", dur,
                    lambda f: _SCREEN.__setitem__("frac", f))
                _SCREEN["frac"] = 1.0
            except Exception:                                # noqa: BLE001
                continue           # not demuxable - no verdict, no complaint
            try:
                shp = track_shape(sup)
                # The verdict, the moment it exists, so the line that has been
                # saying "reading" for thirty seconds can say what it found
                # before the next file replaces it.
                _SCREEN["verdict"] = ("typeset signs" if shp.get("typeset")
                                      else "dialogue")
                _SCREEN["tall_share"] = shp.get("tall_share")
                _SCREEN["median_h"] = shp.get("median_h")
                record_shape(file_id, rel, shp)
                n += 1
            finally:
                try:
                    os.remove(sup)
                except OSError:
                    pass
    except Exception:                                        # noqa: BLE001
        pass
    finally:
        if work:
            shutil.rmtree(work, ignore_errors=True)
    return n


def has_shapes(file_id: int) -> bool:
    r"""Has this file been measured at all? Not the same as "is it typeset".

    typeset_rels() answers with the typeset tracks, so an empty set means
    EITHER "measured, all dialogue" OR "never looked". Screening treated those
    as the same thing and re-demuxed every dialogue file on every sweep -
    fifteen seconds of disk each, every six hours, to re-derive a row that was
    already sitting in the table. The distinction is the whole difference
    between measuring once and measuring forever.
    """
    if not file_id:
        return False
    try:
        from .db import cursor
        with cursor() as cur:
            return cur.execute(
                "SELECT 1 FROM sub_shape WHERE file_id=? LIMIT 1",
                (int(file_id),)).fetchone() is not None
    except Exception:                                        # noqa: BLE001
        return False


def shapes_for(file_id: int) -> dict:
    """Every recorded verdict for one file, keyed by track. For explaining."""
    if not file_id:
        return {}
    try:
        from .db import cursor
        with cursor() as cur:
            return {r["rel"]: {"typeset": bool(r["typeset"]),
                               "median_h": r["median_h"] or 0.0,
                               "tall_share": r["tall_share"] or 0.0}
                    for r in cur.execute(
                        "SELECT rel, typeset, median_h, tall_share "
                        "FROM sub_shape WHERE file_id=? ORDER BY rel",
                        (int(file_id),))}
    except Exception:                                        # noqa: BLE001
        return {}


def typeset_rels(file_id: int) -> set:
    """Subtitle indices this file is known to carry as typeset pictures."""
    if not file_id:
        return set()
    try:
        from .db import cursor
        with cursor() as cur:
            return {r["rel"] for r in cur.execute(
                "SELECT rel FROM sub_shape WHERE file_id=? AND typeset=1",
                (int(file_id),))}
    except Exception:                                        # noqa: BLE001
        return set()


def role_of(title: str, forced: bool = False) -> str:
    """dialogue / sdh / signs / forced, from a track title.

    ONE DEFINITION, used by the picker that decides what to read and by the
    muxer that decides what to replace. They had separate copies, and the gap
    between them is the loop described at embed().
    """
    t = title or ""
    if re.search(r"\bsdh\b|hearing.?impaired|\bcc\b", t, re.I):
        return "sdh"
    if SIGNS_RE.search(t):
        return "signs"
    if forced:
        return "forced"
    return "dialogue"


def select_targets(probe: dict, library: str | None = None) -> list[dict]:
    """Every English image sub worth converting, in stream order.

    Returns each stream annotated with `rel`, its index AMONG SUBTITLE
    STREAMS - which is what `ffmpeg -map 0:s:N` takes, and is NOT the same as
    stream.index. Passing the absolute index extracts the wrong track.
    """
    subs = [s for s in (probe.get("streams") or [])
            if s.get("codec_type") == "subtitle"]
    if not subs:
        return []

    # LOOP SAFETY, PER ROLE - not per file.
    #
    # This used to bail on the whole file the moment ANY English text sub
    # existed, which is right for "we already OCR'd the dialogue" and wrong for
    # everything else: a release shipping a plain English SRT beside an SDH PGS
    # left the SDH stranded as pictures forever, and SDH is the track you
    # actually want in a noisy room. Roles are converted independently, so each
    # one is compared only against text of its OWN role.
    def _role(s: dict) -> str:
        # FORCED IS NOT SIGNS, and lumping them together cost the forced
        # tracks their own decision. Typeset signs are ARTWORK - positioned,
        # styled, sometimes rotated to match a shop front - and OCR cannot
        # recover any of that, which is why they are burned in and never
        # converted. A forced track is ordinary dialogue: the lines spoken in
        # another language, plain text at the bottom of the screen, which
        # reads back perfectly. Same disposition bit, completely different
        # content. (The classifier itself is role_of(), shared with embed().)
        return role_of(_title(s), bool((s.get("disposition") or {}).get("forced")))

    have_text = {_role(s) for s in subs
                 if (s.get("codec_name") or "").lower() in TEXT_CODECS
                 and _english(s)}

    mins = duration_min(probe)
    # (_never_burned is kept for callers/diagnostics; signs are no longer
    # converted on the strength of it - see the signs branch below.)
    out = []
    for rel, s in enumerate(subs):
        if (s.get("codec_name") or "").lower() not in IMG_CODECS:
            continue
        if not _english(s):
            continue
        # NEVER OCR SOMETHING THE RULES ARE ABOUT TO DELETE.
        #
        # Commentary subtitles are dropped by the rules engine, the same way
        # commentary audio always has been. Reading one back costs a full OCR
        # pass - The Empire Strikes Back carries 4,162 and 3,740 display sets
        # of it - to produce a text track whose next act is to be removed.
        # Read from rules.CONFIG so the two rules cannot disagree about what
        # counts as commentary.
        if _is_commentary(s):
            continue
        role = _role(s)
        if role in have_text:
            continue                 # this role is already readable as text
        convert_all = bool(_s("subocr_all", False, library))
        # SDH is its own switch: some people want the plain track only.
        if role == "sdh" and not convert_all \
                and not bool(_s("subocr_sdh", True, library)):
            continue
        # FORCED TRACKS ARE THEIR OWN CHOICE. They are burned into the picture
        # when the video is rebuilt, which is the best outcome - but a file
        # that never gets rebuilt keeps its forced lines as pictures, and Plex
        # paints those on the CPU at playback. Converting gives it a text
        # version to reach for instead. Off by default: burning is still the
        # better answer whenever it happens.
        if role == "forced" and not convert_all \
                and not bool(_s("subocr_forced", False, library)):
            continue
        signs, why = is_signs(s, mins, library)
        # SIGNS ARE NEVER CONVERTED. Not by a switch, not by the override,
        # not ever.
        #
        # Typeset signs and song captions are POSITIONED ARTWORK, the same
        # kind of thing an ASS track carries: a caption angled across a shop
        # front, a translation pinned beside a text message, karaoke timed to
        # a lyric - each one placed at a specific point on the screen because
        # that is what makes it mean anything. OCR reads the words and throws
        # the placement away, so what comes back is a flat list of centred
        # subtitles: unreadable, and sitting over the very thing they were
        # describing.
        #
        # That is not a degraded version of the track, it is a wrong one - so
        # there is nothing for a switch to trade off. Two attempts got this
        # wrong before: first an "unburnable signs" option, then leaving them
        # inside the convert-everything override on the grounds that the
        # override says the classification stands down. It does - about which
        # ROLES to read, not about whether a picture can be turned into text
        # it never was. Burning them into the video is the only rendering
        # that works, and a signs track that cannot be burned is left exactly
        # as it is.
        if signs:
            continue
        t = dict(s)
        t["rel"] = rel
        t["cues"] = cues(s)
        t["minutes"] = mins
        t["why"] = why
        # Carried to validate(), which otherwise rejects a signs track for
        # being signs-sized - the exact thing that was asked for here.
        t["signs_ok"] = bool(signs)
        out.append(t)
    return out


def _pgsrip_new() -> bool:
    """pgsrip 0.2 or later - the one with the "rip" subcommand."""
    try:
        from importlib import metadata
        v = [int(x) for x in re.findall(r"\d+", metadata.version("pgsrip"))[:2]]
        return v >= [0, 2]
    except Exception:                                            # noqa: BLE001
        return False


def _env() -> dict:
    r"""PATH with Tesseract on it - the reason OCR never once worked.

    pgsrip finds tesseract through PATH, via pytesseract. Tesseract is
    installed at TESSERACT_DIR but has never been ON PATH here, so every
    attempt died with:

        <TesseractNotFoundError> tesseract is not installed or it's not in
        your PATH

    The PowerShell only checked that tesseract.exe EXISTS at -TesseractDir.
    It does. Existing and being findable are different things, and the check
    passed while the thing it checked for could not be reached.
    """
    env = dict(os.environ)
    tdir = tesseract_dir()
    if os.path.isdir(tdir):
        env["PATH"] = tdir + os.pathsep + env.get("PATH", "")
        td = os.path.join(tdir, "tessdata")
        if os.path.isdir(td):
            env.setdefault("TESSDATA_PREFIX", td)
    # The vision reader of last resort: a model name when it may be asked,
    # nothing when it may not (off, not pulled, Ollama down) - qwenvl.py.
    try:
        from . import qwenvl
        env["NUARR_QWENVL"] = qwenvl.env_model()
        env["NUARR_QWENVL_LIVE"] = qwenvl.live_path()
        # WHICH FILE, so the Qwen-VL card can say what it is reading for
        env["NUARR_QWENVL_FOR"] = os.path.basename(getattr(_TLS, "path", "") or "")
    except Exception:                                    # noqa: BLE001
        env["NUARR_QWENVL"] = ""
    return env


# The caller's window into whichever child is currently doing the work, so the
# job row can show real R/W rates the way a transcode does. Thread-LOCAL, not
# module-global: four workers run run_one() concurrently on separate threads,
# and a shared hook would attribute one job's ffmpeg to another job's row.
_TLS = threading.local()          # threading is imported at module scope now


def _hidden() -> "subprocess.STARTUPINFO | None":
    r"""A STARTUPINFO that hides the window - for the GRANDCHILDREN.

    CREATE_NO_WINDOW keeps OUR child off the screen, and that has always
    been set. It does not govern what that child then spawns: pgsrip calls
    mkvextract through a bare `subprocess.check_output`, with no flags at
    all, so every OCR job briefly threw a console onto the desktop - which
    is the "cmd windows popping up when a task starts" nobody could place.
    A hidden STARTUPINFO is inherited, so anything further down the chain
    that asks for a window gets one it cannot show. Same technique
    pytesseract uses on itself, applied one level up.
    """
    if os.name != "nt":
        return None
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = subprocess.SW_HIDE
    return si


def _run(args: list[str], timeout: float = 3600) -> tuple[int, str]:
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, encoding="utf-8", errors="replace",
                         creationflags=NO_WINDOW, startupinfo=_hidden(),
                         env=_env())
    hook = getattr(_TLS, "on_child", None)
    if hook:
        try:
            hook(p)
        except Exception:
            pass
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        out, err = p.communicate()
        return -1, f"timed out after {timeout}s"
    finally:
        if hook:
            try:
                hook(None)
            except Exception:
                pass
    return p.returncode, (err or "") + (out or "")


def _ffmpeg() -> str:
    r"""THE SAME ffmpeg every other part of nuarr uses.

    Delegates to jobs rather than resolving its own path, so the pin, the
    rollback and the "Uses ffmpeg" table on the ffmpeg page all apply here
    too. SETTINGS.ffmpeg is the last resort and defaults to the bare name
    "ffmpeg", which only works when it happens to be on PATH - true for the
    scheduled task, false for anything else, which is exactly how the OCR
    self-test failed to find a single testable file.
    """
    try:
        from . import jobs
        ff = jobs._ffmpeg_exe()
        if ff:
            return ff
    except Exception:                                    # noqa: BLE001
        pass
    return getattr(SETTINGS, "ffmpeg", "") or "ffmpeg"


def _mkvmerge() -> str:
    return getattr(SETTINGS, "mkvmerge", None) or \
        r"C:\Program Files\MKVToolNix\mkvmerge.exe"


def mkv_track_ids(path: str) -> list[dict]:
    """mkvmerge's own view of the tracks.

    Asked for explicitly rather than assumed equal to ffprobe's stream
    indices. They usually agree, and "usually" is how the wrong track ends up
    flagged.
    """
    rc, out = _run([_mkvmerge(), "-J", path], timeout=120)
    try:
        return json.loads(out).get("tracks") or []
    except Exception:
        return []


def extract_sup(path: str, rel: int, work: str, tag: str) -> str:
    """Copy the image sub out to a .sup. No decode, no remux.

    The filename carries the language because pgsrip reads it from there
    rather than from an argument.
    """
    sup = os.path.join(work, f"{tag}.en.sup")
    # _ffmpeg(), not SETTINGS.ffmpeg - see its docstring.
    rc, err = _run([_ffmpeg(), "-y", "-v", "error", "-i", path,
                    "-map", f"0:s:{rel}", "-c:s", "copy", sup])
    if rc != 0 or not os.path.exists(sup) or os.path.getsize(sup) < 1024:
        raise RuntimeError(f"sup extraction failed: {err.strip()[:200]}")
    return sup


def _python() -> str:
    r"""An ABSOLUTE python, never a bare name.

    Carried from the PowerShell, where it was learned expensively: a service
    account's PATH is not yours, and the per-user Python under C:\Users may be
    unreadable to it.
    """
    for c in (r"C:\ProgramData\ForcedSub\Python\python.exe",
              r"C:\Users\Administrator\AppData\Local\Programs\Python\Python313\python.exe",
              r"C:\Python313\python.exe"):
        if os.path.exists(c):
            return c
    found = shutil.which("python") or shutil.which("py")
    if not found:
        raise RuntimeError("no usable python.exe for pgsrip")
    return found


# OCR throughput, measured on this library rather than assumed: an 80.6 MB
# .sup took ~800s and ~20 MB ones took ~80s, so ~0.1 MB of PGS per second.
# Used only to move the progress bar - never to time anything out.
OCR_MB_PER_S = 0.10


def ocr(sup: str, tick=None, base: float = 0.0, span: float = 1.0,
        who: str = "") -> str:
    """Run pgsrip, estimating progress from sup size while it works.

    pgsrip emits nothing machine-readable per cue, so the bar used to sit
    frozen for the whole OCR - 13 minutes at 16.3% on Kizumonogatari, which
    reads exactly like a hang and got reported as one. The estimate is
    labelled as such and capped at 95% of its span so it can never claim
    completion the subprocess has not delivered.
    """
    import threading

    srt = os.path.splitext(sup)[0] + ".srt"
    expect_s = max(10.0, os.path.getsize(sup) / 1048576 / OCR_MB_PER_S)
    stop = threading.Event()

    def _ticker():
        # Every 2s, not 5s. The dashboard interpolates between samples using
        # the rate it measured from the last two, and that rate decays to zero
        # within about three seconds of silence - so at a 5s cadence the bar
        # crept, stalled for two seconds, then jumped when the next sample
        # landed. This is a timestamp and a division; the cost of doing it
        # more often is nil.
        t0 = time.time()
        while not stop.wait(2.0):
            if tick:
                frac = min(0.95, (time.time() - t0) / expect_s)
                # NAMES ITSELF, like the Paddle path does. With two engines
                # in play "OCR 40%" no longer says which one is grinding, and
                # that is the first thing anyone looking at a slow card wants
                # to know. "(est)" stays: this bar is a guess from the size of
                # the .sup, because pgsrip reports nothing per cue.
                tick(base + span * frac,
                     f"OCR{who} — Tesseract "
                     f"~{int(min(99, frac * 100))}% (est)")

    th = threading.Thread(target=_ticker, daemon=True)
    th.start()
    try:
        # Through the wrapper, not `-m pgsrip` - see pgsrip_hidden.py. It is
        # what stops mkvextract and tesseract flashing consoles per cue.
        # PGSRIP 0.2+ HAS SUBCOMMANDS: "rip" in front, and the engine named,
        # because its default "auto" would reach for rapidocr where Tesseract
        # cannot read a language. 0.1.x takes the path straight.
        args = (["rip", "--language", "en", "--force", "--engine", "tesseract", sup]
                if _pgsrip_new() else ["--language", "en", "--force", sup])
        rc, err = _run([_python(),
                        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "pgsrip_hidden.py")] + args)
    finally:
        stop.set()
        th.join(timeout=1)
    if not os.path.exists(srt):
        raise RuntimeError(f"OCR produced no srt (rc={rc}): {err.strip()[:300]}")
    return srt


# ------------------------------------------------------- Qwen OCR repair --
# OCR misreads characters - "l" for "I", "rn" for "m", a dropped apostrophe -
# and those errors reach the screen. With this switched on, each converted
# track goes through Qwen (in a child process, on the heavy lane) and a line
# is replaced only when the correction is small: the same number of words,
# each changed word a near-spelling of the one read. A line it wants to rewrite is left as the
# OCR read it. OFF by default: it changes text people read, so it is turned
# on by a person who has looked at the corrections below the switch.
KV_QWEN_FIX = "subocr.qwen_fix"
KV_QWEN_FIXES = "subocr.qwen_fixes"


def qwen_fix_on() -> bool:
    from .db import kv_get
    return str(kv_get(KV_QWEN_FIX) or "0") == "1"


def set_qwen_fix(on: bool) -> None:
    from .db import kv_set
    kv_set(KV_QWEN_FIX, "1" if on else "0")


def qwen_fixes() -> list:
    from .db import kv_get
    try:
        return json.loads(kv_get(KV_QWEN_FIXES) or "[]")
    except Exception:                                            # noqa: BLE001
        return []


def qwen_fix(srt: str, name: str, force: bool = False, video: str = "") -> dict:
    """Run one SRT through Qwen's repair in place. -> {lines, changed, examples}.

    With the video's path, Qwen is told the show's names (so it does not
    "correct" them) and what it changed is handed to sublearn: a repair seen
    twice for the same show becomes a correction applied without Qwen."""
    import sys as _sys
    from . import heavy
    from .db import kv_set
    got, holder = heavy.claim("Qwen OCR repair", ttl=900)
    if not got:
        return {"skipped": f"{holder} has the GPU lane"}
    try:
        out = srt + ".qwen"
        names = ""
        if video:
            try:
                from . import sublearn
                names = ", ".join(sublearn.names(sublearn.show_of(video)))
            except Exception:                                    # noqa: BLE001
                names = ""
        r = subprocess.run([_sys.executable, "-m", "app.qwentools", "--fix-ocr", srt, out]
                           + (["--names", names] if names else []),
                           capture_output=True, text=True, encoding="utf-8", errors="replace",
                           cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           timeout=900, creationflags=NO_WINDOW)
    finally:
        heavy.release("Qwen OCR repair")
    res = {}
    for ln in (r.stdout or "").splitlines():
        try:
            res = json.loads(ln).get("fixed") or res
        except Exception:                                        # noqa: BLE001
            pass
    if res and os.path.exists(out):
        os.replace(out, srt)
        pairs = res.pop("pairs", None) or [(x.get("was"), x.get("now")) for x in res.get("examples") or []]
        kv_set(KV_QWEN_FIXES, json.dumps(([{"at": time.time(), "file": name, **res}] + qwen_fixes())[:30]))
        if video and pairs:
            try:
                from . import sublearn
                sublearn.learn_pairs(sublearn.show_of(video), pairs, "qwen", "ocr", video)
            except Exception:                                    # noqa: BLE001
                pass
    return res


def clean(text: str) -> str:
    """Repair only the OCR mistakes that are unambiguous.

    Tesseract reads capital I as ! constantly on subtitle fonts. Just the
    clear shapes are touched - a bare "!" as a word, and "!" leading an
    otherwise lower-case word - because real exclamation marks are common in
    dialogue and rewriting those would be worse than the error.
    """
    text = re.sub(r"(?<![\w!])!(?=[a-z']{1,})", "I", text)
    text = re.sub(r"(?<![\w!])!(?![\w!])", "I", text)
    return text


def validate(srt_path: str, expected: int | None,
             minutes: float | None = None,
             signs_ok: bool = False) -> tuple[bool, str, int]:
    """Plausible dialogue, or a failed pass?

    `signs_ok` says the caller ASKED for a signs track - see select_targets on
    a file nothing will ever burn. Every "too few cues" rule below exists to
    catch a signs track sneaking through as dialogue, and applying them to a
    track deliberately chosen for being signs rejects exactly what was wanted:
    John Wick's forced track OCR'd cleanly to 37 cues and was thrown away for
    having 37 cues. The OCR-quality checks still apply - the letters and junk
    tests below are about whether Tesseract worked, which is a real question
    either way.
    """
    try:
        with open(srt_path, encoding="utf-8", errors="replace") as f:
            txt = f.read()
    except OSError as e:
        return False, f"unreadable: {e}", 0
    got = len(re.findall(r"^\s*\d+\s*$", txt, re.M))
    # `expected` arrives as container FRAMES; halve it to get cues. See
    # FRAMES_PER_CUE - skipping this step rejects healthy conversions.
    want = int(expected / FRAMES_PER_CUE) if expected else None
    if got < (5 if signs_ok else MIN_CUES):
        return False, f"only {got} cues recovered", got
    if want is None and not signs_ok:
        # The deferred half of is_signs(): the container never said how many
        # cues this track had, and now that it has been read, it can be judged
        # for real. Rejected here rather than embedded as "English (OCR)" and
        # marked default, which is worse than leaving the file alone.
        if minutes and minutes > 0:
            cpm = got / minutes
            if cpm < SIGNS_MAX_CPM:
                return False, (f"{cpm:.1f} cues/min - below the "
                               f"{SIGNS_MAX_CPM} dialogue floor, "
                               f"treating as signs/songs"), got
        elif got < SIGNS_MAX_CUES / FRAMES_PER_CUE:
            return False, (f"{got} cues and no duration - below the "
                           f"{int(SIGNS_MAX_CUES/FRAMES_PER_CUE)} floor, "
                           f"treating as signs/songs"), got
    if want and got < want * MIN_RECOVERY:
        return False, (f"recovered {got} of about {want} cues "
                       f"({got/want:.0%}) - OCR mostly failed"), got
    body = re.sub(r"^\s*\d+\s*$|^.*-->.*$", "", txt, flags=re.M)
    if sum(c.isalpha() for c in body) < 200:
        return False, "almost no letters - OCR failed", got
    junk = sum(1 for c in body if not (c.isalnum() or c.isspace()
               or c in ".,!?'\"-:;()[]<>/&%#$*+=…—’‘“”"))
    if body and junk / len(body) > 0.15:
        return False, f"{junk/len(body):.0%} unrecognised characters", got
    return True, f"{got} cues", got


# TRACKS THIS PROGRAM MADE, so they can be replaced instead of piling up.
#
# Every OCR pass used to APPEND. Re-running one - because the engine changed
# from Tesseract to PaddleOCR, or because the output got better - left the old
# flat track sitting above the new one, and the first entry in Plex's list is
# the one people pick. Two English tracks, and the stale one wins.
#
# Matching is deliberately narrow: the title must end in nuarr's own marker.
# A hand-made "English (OCR by me)" is not touched, because being wrong here
# deletes somebody's work.
_OCR_TITLE = re.compile(r"\(OCR(?:[^)]*)\)\s*$", re.I)

# THE MARKER MOVES OFF THE TITLE. "(OCR)" on the end of every track name was
# how nuarr recognised its own work, and it was also the first thing Plex
# showed in the subtitle picker - "English [Full] (PGS) (OCR)" for what is,
# to the viewer, simply the English subtitles. Matroska tracks carry tags
# that no player displays, and both tools nuarr reads with surface them:
# mkvmerge -J as properties.tag_nuarr_ocr, ffprobe as tags.NUARR_OCR. The
# title is now the clean label; the tag says who made it. Files written
# before this still carry the "(OCR)" suffix, and every reader accepts
# either.
OCR_TAG = "NUARR_OCR"
_OCR_TAG_XML = ('<?xml version="1.0"?>\n<!DOCTYPE Tags SYSTEM "matroskatags.dtd">\n'
                '<Tags><Tag><Simple><Name>NUARR_OCR</Name><String>1</String></Simple></Tag></Tags>\n')
# Source-format words the release wrote into the picture track's title.
# They described the PGS; the text track made from it is not a PGS.
_FORMAT_IN_TITLE = re.compile(r"\s*[\(\[]\s*(?:PGS|SUP|VOBSUB|VOB|DVBSUB|DVB|BITMAP|IMAGE)\s*[\)\]]", re.I)


def clean_label(name: str) -> str:
    """The title a text track should show: no format word, no OCR marker."""
    t = _OCR_TITLE.sub("", str(name or ""))
    t = _FORMAT_IN_TITLE.sub("", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" -·")
    return t or "English"


def is_ocr_track(track: dict) -> bool:
    """True for a text subtitle this program produced by OCR."""
    if track.get("type") != "subtitles":
        return False
    p = track.get("properties") or {}
    codec = str(p.get("codec_id") or "").upper()
    if "PGS" in codec or "VOBSUB" in codec or "DVBSUB" in codec:
        return False                      # an image track is never our output
    if str(p.get("tag_nuarr_ocr") or "").strip():
        return True
    return bool(_OCR_TITLE.search(str(p.get("track_name") or "")))


def embed(src: str, subs: list[tuple], dst: str,
          drop_old_ocr: bool = True, drop_image_covered: bool = False) -> None:
    """Mux the SRTs in, demote every image sub, and put text subs FIRST.

    `subs` is (path, name) or (path, name, language) - see the normalisation
    at the top of the body.

    One pass, not a merge followed by an mkvpropedit: a second tool touching
    the file is a second chance to leave it half-done.

    ORDER MATTERS AS MUCH AS THE FLAGS. Plex lists subtitles in physical track
    order, so leaving the PGS ahead of the SRT means the obvious pick - the
    first one - is the image track that forces a transcode. Demoting it stops
    Plex choosing it automatically but does nothing about a person choosing it
    by hand. --track-order puts the text tracks above the image ones so the
    top entry is the cheap one.

    This is why the SRT is not simply appended: mkvmerge writes tracks in
    command-line order by default, which would put every new track last.
    """
    src_tracks = mkv_track_ids(src)

    def is_image(t):
        c = str((t.get("properties") or {}).get("codec_id") or "").upper()
        return "PGS" in c or "VOBSUB" in c or "DVBSUB" in c

    args = [_mkvmerge(), "--quiet", "-o", dst]
    # REPLACE THE SAME ROLE, KEEP THE OTHERS. This dropped EVERY earlier OCR
    # track, on the reasoning that the pass about to run should be the only
    # one in the file - and that reasoning built a loop that ran twelve times
    # on one episode of Parasyte in a night:
    #
    #   pass 1  reads the Dialogue PGS       -> "Dialogue (OCR)" embedded
    #   sweep   dialogue has text, SDH does not -> reads the SDH PGS
    #   pass 2  embeds "Dialogue (SDH) (OCR)"  AND DROPS "Dialogue (OCR)"
    #   sweep   SDH has text, dialogue does not -> reads the Dialogue PGS
    #   pass 3  embeds it AND DROPS THE SDH ONE  ... forever
    #
    # The picker was right every time - a role genuinely lacked text - and
    # the muxer undid the previous pass every time. Each earlier OCR track is
    # now dropped only if THIS pass carries a replacement for its role;
    # one it does not replace is exactly the work the last pass did, and stays.
    # ONE SHAPE, NORMALISED ONCE, BEFORE ANY LINE READS IT.
    #
    # Callers pass (path, name) or (path, name, language). The argument loop
    # below handled both; THIS line did not, and unpacking a three-element
    # tuple into two names raises ValueError - so the embed died here, before
    # mkvmerge was reached at all.
    #
    # That was every subtitle the TRANSCODE path prepared from the day
    # sidecars started travelling with the rewrite, because that call site
    # always passes the language: sixty jobs, each one committing the encode
    # without the subtitles it had just paid the OCR to read and leaving the
    # SRTs in subs-pending. Those are the "missed" rows in the pending panel -
    # the panel was right, the verdict was right, and the cause was one line.
    #
    # Normalising up front rather than widening the one line, because the next
    # line to read `subs` would have been just as free to assume the short form.
    subs = [(sp[0], sp[1], (sp[2] if len(sp) > 2 else "") or "eng")
            for sp in subs]
    new_roles = {role_of(name) for _srt, name, _lang in subs}
    stale = [t["id"] for t in src_tracks
             if is_ocr_track(t)
             and role_of(str((t.get("properties") or {}).get("track_name") or ""))
             in new_roles] if drop_old_ocr else []
    # THE PICTURE TRACK THIS PASS JUST READ GOES IN THE SAME REWRITE. With
    # the library's "remove picture subs" switch on, the old flow was: OCR
    # embeds the text and demotes the PGS, the next scan sees a picture sub
    # with a text twin, and a SEPARATE passthrough job rewrites the whole
    # file again just to drop it. One rewrite carries both now: the image
    # track whose role this pass provides is dropped here, same mux.
    if drop_image_covered:
        for t in src_tracks:
            if t.get("type") != "subtitles" or not is_image(t):
                continue
            pp = t.get("properties") or {}
            lang = str(pp.get("language") or "und").lower()
            if lang not in ("eng", "en", "und", ""):
                continue                  # the OCR pass only reads English
            if role_of(str(pp.get("track_name") or ""), bool(pp.get("forced_track"))) in new_roles:
                stale.append(t["id"])
    if stale:
        args += ["-s", "!" + ",".join(str(i) for i in sorted(set(stale)))]
    for t in src_tracks:
        tid = t["id"]
        if tid in stale:
            continue
        p = t.get("properties") or {}
        if t.get("type") == "subtitles" and is_image(t):
            # Demoted, not dropped: this is what stops Plex choosing the image
            # track and transcoding, while keeping the original as a fallback.
            args += ["--default-track-flag", f"{tid}:no",
                     "--forced-display-flag", f"{tid}:no"]
        else:
            # EVERY OTHER TRACK KEEPS THE FLAGS IT ARRIVED WITH, stated
            # explicitly rather than left to mkvmerge's defaults.
            #
            # This was a real bug, not a precaution. A converted file came back
            # with its audio default flag CLEARED - three untouched files in
            # the same library all carried default=1, the converted one did
            # not. Nothing here ever set an audio flag; it was lost to the
            # muxer's own idea of what the defaults should be.
            #
            # Harmless on a single-audio file, because Plex picks the only
            # track regardless. NOT harmless on a multi-audio file: losing the
            # default silently changes which LANGUAGE is chosen, and that is
            # the kind of fault nobody notices until weeks later on a file
            # they were not watching.
            args += ["--default-track-flag",
                     f"{tid}:{'yes' if p.get('default_track') else 'no'}",
                     "--forced-display-flag",
                     f"{tid}:{'yes' if p.get('forced_track') else 'no'}"]
    args.append(src)
    tagxml = os.path.join(os.path.dirname(dst) or ".", "nuarr_ocr_tags.xml")
    with open(tagxml, "w", encoding="utf-8") as _f:
        _f.write(_OCR_TAG_XML)
    for i, (srt, name, lang) in enumerate(subs):
        args += ["--language", f"0:{lang}", "--track-name", f"0:{clean_label(name)}",
                 "--tags", f"0:{tagxml}",
                 "--forced-display-flag", "0:no",
                 # NOT DEFAULT. This was default=yes on the first track, and it
                 # was a real regression: a default subtitle is ALWAYS ON, so
                 # Plex burns it into the video on any transcode, forcing a
                 # full video re-encode on top of whatever else it was doing.
                 # Observed on two files - the 2160p HEVC one failed to start
                 # and the 1080p h264 one stuttered, severity tracking the
                 # re-encode cost exactly. Direct play was fine either way,
                 # because the client renders text subs itself.
                 #
                 # The goal was never "always show subtitles". It was "if a
                 # subtitle IS shown, make it text so it does not force a
                 # transcode". Demoting the PGS already delivers that; making
                 # the SRT default manufactured a worse transcode than the one
                 # being removed.
                 "--default-track-flag", "0:no",
                 srt]

    # Physical order: video, audio, NEW TEXT SUBS, then the image subs they
    # replace, then anything else. mkvmerge wants FILEID:TRACKID pairs; the
    # source is file 0 and each SRT is its own input, numbered from 1 in the
    # order they were appended above.
    order = []
    order += [f"0:{t['id']}" for t in src_tracks if t.get("type") == "video"]
    order += [f"0:{t['id']}" for t in src_tracks if t.get("type") == "audio"]
    order += [f"{i + 1}:0" for i in range(len(subs))]
    order += [f"0:{t['id']}" for t in src_tracks
              if t.get("type") == "subtitles"]
    seen = set(order)
    order += [f"0:{t['id']}" for t in src_tracks
              if f"0:{t['id']}" not in seen and t.get("type") not in
              ("video", "audio", "subtitles")]
    if order:
        args += ["--track-order", ",".join(order)]

    rc, err = _run([a for a in args])
    # mkvmerge returns 1 for warnings, which are routine (timestamp rounding).
    if rc > 1 or not os.path.exists(dst):
        raise RuntimeError(f"mkvmerge failed (rc={rc}): {err.strip()[:300]}")


def pending_dir(file_id: int, root: str | None = None) -> str:
    """Where prepared SRTs wait for whoever rewrites the file next."""
    base = root or getattr(SETTINGS, "cache_dir", ".")
    return os.path.join(base, "subs-pending", str(file_id))


def pending_for(file_id: int, root: str | None = None) -> list[dict]:
    """SRTs already OCR'd for this file and not yet muxed in.

    Read by the transcode path so an encode that is rewriting the file anyway
    can carry the subtitles in with it, instead of the file being rewritten a
    second time purely to add them.
    """
    d = pending_dir(file_id, root)
    man = os.path.join(d, "manifest.json")
    if not os.path.exists(man):
        return []
    try:
        with open(man, encoding="utf-8") as f:
            items = json.load(f)
    except Exception:
        return []
    out = []
    for it in items:
        if os.path.exists(it.get("srt") or ""):
            out.append(it)
    return out


def clear_pending(file_id: int, root: str | None = None) -> None:
    shutil.rmtree(pending_dir(file_id, root), ignore_errors=True)


# ------------------------------------------- what is coming for a baton ----
# WHO IS GOING TO PICK THESE UP, AND WHAT IF NOBODY IS.
#
# The subs-pending area is a baton pass: OCR leaves SRTs here and whatever
# rewrites the file next carries them in. Two things were wrong with how that
# was reported. The panel asked only "is a job queued for this file", so a
# rewrite that had already been and gone read as "NOTHING IS COMING FOR THESE"
# forever - Joker: Folie a Deux sat like that for twelve hours while the
# subtitles it was waiting for were already in the file, 1,814 cues of them.
# And nothing ever cleaned up: a baton nobody can take stayed on disk for good.
#
# So the verdict is asked of the FILE as well as the queue, and the sweep
# below acts on it. Four answers:
#
#   waiting    a job is queued or running; it will carry them in
#   spent      a rewrite finished AFTER these were prepared and the file now
#              has a text subtitle track - they went in, these are the copies
#   missed     a rewrite finished after them and the file still has no text
#              subtitles - the rewrite went past without them, and an embed
#              job will put them in without paying the OCR again
#   orphaned   the file is gone
#   stranded   nothing has run and nothing is queued
#
# Only 'missed' and 'stranded' can be collected - the others have nothing to
# collect - and only those two wait: spent and orphaned are cleared on the
# next sweep, stranded after STRANDED_KEEP_S.
STRANDED_KEEP_S = 24 * 3600
_REWRITE_KINDS = ("transcode", "sub_ocr", "subs", "submake")
# Text subtitle codecs. A picture track does not count: the whole point of the
# OCR is that the file had pictures and needed words.
_TEXT_SUB = ("subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text")


def _has_text_sub(cur, file_id: int, size: int) -> bool:
    """Does the file hold a text subtitle track NOW, by the latest reading?"""
    r = cur.execute("SELECT size, tracks FROM sub_facts WHERE file_id=?",
                    (int(file_id),)).fetchone()
    if not r:
        return False
    # A reading of different bytes says nothing about the file as it stands.
    if size and r["size"] and int(r["size"]) != int(size):
        return False
    try:
        for t in json.loads(r["tracks"] or "[]"):
            if str(t.get("codec") or "").lower() in _TEXT_SUB:
                return True
    except Exception:                                        # noqa: BLE001
        return False
    return False


def pending_state(file_id: int, prepared_at: float) -> dict:
    """-> {state, why, collect}. See the block comment above."""
    from .db import cursor
    with cursor() as cur:
        f = cur.execute("SELECT path, state, size FROM files WHERE id=?",
                        (int(file_id),)).fetchone()
        if not f or (f["state"] or "") in ("deleted", "duplicate") \
                or not (f["path"] and os.path.exists(f["path"])):
            return {"state": "orphaned", "collect": False,
                    "why": "ORPHANED - the file these belong to is gone"}
        live = cur.execute(
            "SELECT kind, state, error, not_before FROM jobs WHERE file_id=? AND state IN "
            "('queued','running','deferred') ORDER BY created_at DESC LIMIT 1",
            (int(file_id),)).fetchone()
        if live:
            k = live["kind"]
            # A JOB THAT HAS ALREADY TRIED SAYS WHAT STOPPED IT. "a queued
            # submake job will embed them" read the same on the first minute
            # and on the tenth day of the same refusal.
            err = str(live["error"] or "")
            if k == "submake" and live["state"] == "queued" and "go inside the file" in err:
                why = err.split("go inside the file:", 1)[-1].strip()
                for tail in (" putting the subtitles made earlier", " putting it inside"):
                    why = why.split(tail)[0]
                nb = float(live["not_before"] or 0)
                when = ("tries again at " + time.strftime("%H:%M", time.localtime(nb))
                        if nb > time.time() else "next in the Subtitle maker's queue")
                return {"state": "waiting", "collect": False, "retry": True,
                        "why": f"made, not inside the file yet: {why.strip(' -') or 'not known'} \u00b7 {when}"}
            return {"state": "waiting", "collect": False,
                    "why": (f"a {live['state']} transcode will carry them in"
                            if k == "transcode"
                            else f"a {live['state']} {k} job will embed them")}
        gone = cur.execute(
            "SELECT kind, finished_at FROM jobs WHERE file_id=? "
            f"  AND kind IN ({','.join('?' * len(_REWRITE_KINDS))}) "
            "  AND finished_at > ? ORDER BY finished_at DESC LIMIT 1",
            (int(file_id), *_REWRITE_KINDS, float(prepared_at or 0))).fetchone()
        if gone:
            if _has_text_sub(cur, file_id, int(f["size"] or 0)):
                return {"state": "spent", "collect": False,
                        "why": (f"already carried in - the {gone['kind']} that "
                                f"followed put them in the file, so these "
                                f"copies are spent")}
            return {"state": "missed", "collect": True,
                    "why": (f"the {gone['kind']} that followed went past "
                            f"without them - embedding costs no second OCR")}
        waiting = cur.execute(
            "SELECT COUNT(*) n FROM jobs WHERE kind='sub_ocr' "
            "AND state IN ('queued','running')").fetchone()["n"]
    if waiting:
        return {"state": "waiting", "collect": False,
                "why": (f"the subtitle queue reaches this file on a later "
                        f"pass ({waiting:,} OCR jobs ahead)")}
    return {"state": "stranded", "collect": True,
            "why": "nothing is queued for this file - embed them or they go"}


_LAST_SWEEP = 0.0
SWEEP_EVERY_S = 600.0


def sweep_pending(root: str | None = None, force: bool = False) -> int:
    """Throw away the batons nobody can take. -> how many were cleared.

    Called from the subtitle feeder's loop, at most once every ten minutes.
    Spent and orphaned sets go at once - there is nothing to wait for. A
    stranded one is kept for a day first, because a file can be queued by hand
    in that window and the OCR is not free.
    """
    global _LAST_SWEEP
    now = time.time()
    if not force and now - _LAST_SWEEP < SWEEP_EVERY_S:
        return 0
    _LAST_SWEEP = now
    base = os.path.join(root or getattr(SETTINGS, "cache_dir", "."),
                        "subs-pending")
    try:
        names = os.listdir(base)
    except OSError:
        return 0
    from . import joblog
    cleared = 0
    for name in names:
        try:
            fid = int(name)
        except ValueError:
            continue
        man = os.path.join(base, name, "manifest.json")
        try:
            at = os.path.getmtime(man)
        except OSError:
            continue
        try:
            v = pending_state(fid, at)
        except Exception:                                    # noqa: BLE001
            continue
        if v["state"] == "waiting":
            # made already: its embed-only job goes ahead of the full makes
            try:
                from .db import cursor as _cursor
                with _cursor() as cur:
                    cur.execute("UPDATE jobs SET priority=1 WHERE file_id=? AND kind='submake' "
                                "AND state='queued' AND priority>1", (fid,))
            except Exception:                                # noqa: BLE001
                pass
        old = now - at
        if v["state"] in ("spent", "orphaned") or (
                v["state"] == "stranded" and old > STRANDED_KEEP_S):
            clear_pending(fid, root)
            cleared += 1
            joblog.log(f"prepared OCR subtitles for file #{fid} discarded "
                       f"after {old / 3600:.1f}h - {v['why']}", "info")
    return cleared


def ffmpeg_sub_args(src_probe: dict, pend: list[dict],
                    first_input: int = 1) -> tuple[list[str], list[str]]:
    r"""ffmpeg inputs and mapping so an ENCODE can carry the SRTs itself.

    Returns (inputs, maps). The ordering rule matches the mkvmerge path: text
    subtitles are mapped BEFORE the image ones, because Plex lists subtitles in
    physical order and the first entry is what a person picks by hand. Image
    subs are carried through but stripped of default/forced.

    Kept here rather than in jobs.py so both rewrite paths - mkvmerge and
    ffmpeg - derive the same order and the same flags from one place. Two
    implementations of "which subtitle goes first" would drift.
    """
    inputs: list[str] = []
    maps: list[str] = []
    for i, it in enumerate(pend):
        inputs += ["-i", it["srt"]]
        maps += ["-map", f"{first_input + i}:0"]
    subs = [s for s in (src_probe.get("streams") or [])
            if s.get("codec_type") == "subtitle"]
    for rel, _s in enumerate(subs):
        maps += ["-map", f"0:s:{rel}"]
    # Disposition is 1-based over the OUTPUT subtitle streams: the new text
    # tracks come first, then the originals.
    for i in range(len(pend)):
        maps += [f"-disposition:s:{i}", "0"]
    for j in range(len(subs)):
        maps += [f"-disposition:s:{len(pend) + j}", "0"]
    for i, it in enumerate(pend):
        maps += [f"-metadata:s:s:{i}", f"title={clean_label(it.get('name') or 'English')}",
                 f"-metadata:s:s:{i}", f"{OCR_TAG}=1",
                 f"-metadata:s:s:{i}", "language=eng"]
    return inputs, maps


def produce(path: str, probe: dict, file_id: int, work_root: str | None = None,
            on_progress=None, library: str | None = None,
            skip_rels: set | None = None) -> dict:
    """OCR only. Writes SRTs to the pending area and mNothing else.

    Split out from run_one so the expensive half can happen once, up front,
    and the resulting subtitles can be picked up by whichever job next
    rewrites the file - an encode, a passthrough, or failing those the
    subtitle job itself. Rewriting a file twice to do one thing was the waste
    worth removing.
    """
    res = run_one(path, probe, work_root, on_progress, mux=False,
                  file_id=file_id,
                  library=library, skip_rels=skip_rels)
    if not res.get("ok"):
        return res
    d = pending_dir(file_id, work_root)
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    items = []
    for srt, name in res["made"]:
        dst = os.path.join(d, os.path.basename(srt))
        shutil.copy2(srt, dst)
        items.append({"srt": dst, "name": name})
    with open(os.path.join(d, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump(items, f)
    shutil.rmtree(res.get("work") or "", ignore_errors=True)
    return {"ok": True, "pending": items, "tracks": len(items),
            "notes": res.get("notes", [])}


# How long to let a reader linger after it has closed its output. Generous:
# the pipe is already shut, so this only covers a tidy exit.
OCR_EXIT_GRACE_S = 30.0


def reap_orphans() -> int:
    r"""Kill OCR readers left behind by a previous run of nuarr.

    WHY THIS IS NEEDED AT ALL. ocr_paddle() used to p.wait() with no timeout,
    so a reader that stopped without exiting was waited on forever - and when
    nuarr restarted, the child was simply inherited by the system and kept
    running. Measured on this box: six readers against a lane limit of two,
    five of them orphans, the oldest 58 hours and four of them blocked on
    cache files that had already been cleaned up.

    The timeout above stops new ones being stranded. This clears the ones that
    already were, at start-up, because nothing else ever will - they are not in
    any job table and no code holds a handle to them.

    Identified narrowly: our own interpreter, running our own worker script.
    Nothing else matches, so nothing else can be hit by it.
    """
    if os.name != "nt":
        return 0
    import sys
    me = os.getpid()
    exe = os.path.basename(sys.executable).lower()
    killed = 0
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Get-CimInstance Win32_Process | Select-Object ProcessId,"
             "ParentProcessId,Name,CommandLine | ConvertTo-Json -Depth 3"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
            creationflags=NO_WINDOW, startupinfo=_hidden()).stdout
        procs = json.loads(out or "[]")
        if isinstance(procs, dict):
            procs = [procs]
    except Exception:                                        # noqa: BLE001
        return 0
    live = {p.get("ProcessId") for p in procs}
    for p in procs:
        cl = p.get("CommandLine") or ""
        if "paddle_worker.py" not in cl:
            continue
        if (p.get("Name") or "").lower() != exe:
            continue
        pid, parent = p.get("ProcessId"), p.get("ParentProcessId")
        # Ours, or a live sibling's, if the parent is still around. Only the
        # ones whose parent is gone are orphans.
        if pid == me or parent == me or parent in live:
            continue
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=30,
                           creationflags=NO_WINDOW, startupinfo=_hidden())
            killed += 1
        except Exception:                                    # noqa: BLE001
            pass
    if killed:
        from . import joblog as _jl
        _jl.log(f"subtitle OCR: cleared {killed} reader(s) left behind by an "
                f"earlier run - each was holding memory and a GPU context",
                "ok")
    return killed


# ---- the GPU lane ---------------------------------------------------------
# One semaphore, rebuilt when the setting changes, guarding only the OCR pass.
# threading, not asyncio: run_one() executes inside asyncio.to_thread, so the
# thing being held back is a worker thread, not a coroutine.
_GPU_LOCK = threading.Lock()
_GPU_SEM: threading.Semaphore | None = None
_GPU_N = 0
# Live, so the panel can say "2 of 2 lanes busy" rather than leaving a waiting
# job looking stalled.
GPU_STATE: dict = {"lanes": 0, "busy": 0, "waiting": 0}


def _gpu_sem() -> threading.Semaphore:
    global _GPU_SEM, _GPU_N
    want = max(1, int(getattr(SETTINGS, "subocr_gpu_lanes", 2) or 2))
    with _GPU_LOCK:
        if _GPU_SEM is None or want != _GPU_N:
            # Rebuilt rather than resized because a Semaphore cannot shrink
            # safely while held. Anything already inside keeps the OLD one and
            # finishes normally; only new arrivals meet the new limit, so a
            # settings change never interrupts work in progress.
            _GPU_SEM = threading.Semaphore(want)
            _GPU_N = want
            GPU_STATE["lanes"] = want
        return _GPU_SEM


@contextlib.contextmanager
def _gpu_lane(tick=None, frac: float = 0.0, what: str = ""):
    r"""Hold one GPU lane for the duration of an OCR pass.

    SAYS SO WHILE IT WAITS. A worker blocked on the card with a silent progress
    bar is indistinguishable from one that has hung, and this is a queue people
    are meant to be able to turn up - so the stage line names the wait rather
    than freezing on the last thing that happened.
    """
    sem = _gpu_sem()
    if not sem.acquire(blocking=False):
        GPU_STATE["waiting"] = GPU_STATE.get("waiting", 0) + 1
        try:
            if tick:
                tick(frac, f"{what} — waiting for the GPU")
            sem.acquire()
        finally:
            GPU_STATE["waiting"] = max(0, GPU_STATE.get("waiting", 1) - 1)
    GPU_STATE["busy"] = GPU_STATE.get("busy", 0) + 1
    try:
        yield
    finally:
        GPU_STATE["busy"] = max(0, GPU_STATE.get("busy", 1) - 1)
        sem.release()


def run_one(path: str, probe: dict, work_root: str | None = None,
            on_progress=None, mux: bool = True, on_child=None,
            library: str | None = None, file_id: int = 0,
            skip_rels: set | None = None) -> dict:
    """Convert every eligible track and produce a new file. Replaces nothing.

    The caller commits, so this inherits the Plex gate, the disk pacing and
    the DrivePool-aware move rather than reimplementing them badly.

    `skip_rels` is for tracks the CALLER already knows the fate of - in
    practice the one a burn is about to fold into the picture. Filtering here
    rather than at the call site matters because this function re-selects its
    own targets, so a caller that filtered its copy of the list would watch
    this one pick the track straight back up.
    """
    targets = [t for t in (select_targets(probe, library) or [])
               if not skip_rels or t.get("rel") not in skip_rels]
    if not targets:
        return {"ok": False, "why": "no English non-signs image sub to convert"}
    _TLS.on_child = on_child          # this thread's children only; see _TLS
    _TLS.path = path                  # named to the vision reader - see _env
    work = tempfile.mkdtemp(prefix="subocr_",
                            dir=work_root or getattr(SETTINGS, "cache_dir", None))
    made: list[tuple[str, str]] = []
    notes: list[str] = []
    # Tracks left as pictures because they are typeset, not dialogue.
    # Reported so the caller (and the planner) can act on them.
    typeset: list[dict] = []

    # Progress is reported in coarse phases rather than not at all. OCR has no
    # usable inner percentage - pgsrip emits nothing per cue - so the honest
    # unit is "track N of M", and the bar moves once per track. A four-minute
    # job that never moves reads as a hang, which is the actual complaint.
    n = len(targets) or 1

    def _who(t: dict) -> str:
        """Which track this is, in words, for the progress line.

        "extracting track 1/2" is true and unhelpful on a file with two image
        subs - the reader wants to know WHICH, the same way the audio and
        subtitle plan lines now name their language. Prefers the track's own
        title, since a release that bothered to label one ('SDH', 'Signs')
        said something the language code cannot.
        """
        tags = t.get("tags") or {}
        title = (tags.get("title") or "").strip()
        lang = (tags.get("language") or "").strip().lower()
        if title:
            return f" ({title[:24]})"
        return f" ({lang})" if lang and lang != "und" else " (untagged)"

    def tick(frac: float, stage: str = ""):
        if on_progress:
            try:
                on_progress(max(0.0, min(1.0, frac)), stage)
            except Exception:
                pass

    tick(0.02, "extracting")
    try:
        for i, t in enumerate(targets):
            tag = f"t{t['rel']}"
            base = 0.05 + 0.75 * (i / n)
            span = 0.75 / n
            who = _who(t)
            try:
                tick(base, f"extracting track {i+1}/{n}{who}")
                sup = extract_sup(path, t["rel"], work, tag)
                # ASK WHAT KIND OF TRACK THIS IS before OCR'ing it. A typeset
                # track is not dialogue and OCR is the wrong tool - see
                # track_shape(). Skipping here leaves the PGS in place, which
                # is what the burn path wants anyway.
                #
                # THE STORED VERDICT WINS WHEN THERE IS ONE. Measuring again
                # costs 15 ms on a sup that is already open, so this is not
                # about speed - it is about one answer. The check's verdict is
                # what the panel shows, what the burn decision was made on and
                # what a person read; re-deriving it here means a file could
                # be listed as dialogue and then quietly treated as typeset by
                # a second opinion nobody saw. The demux itself cannot be
                # avoided - the OCR needs the actual bitmaps - but the JUDGEMENT
                # is made once.
                known = shapes_for(file_id).get(t["rel"])
                if known:
                    shape = dict(known)
                    shape.setdefault("why", "measured earlier by the picture-"
                                            "subtitle check")
                else:
                    shape = track_shape(sup)
                    record_shape(file_id, t["rel"], shape)
                if shape.get("typeset"):
                    notes.append(f"rel {t['rel']}: not OCR'd - {shape['why']}")
                    from . import joblog as _jl      # imported where used,
                    _jl.log(f"subtitle OCR: leaving track {t['rel']} as "     # as elsewhere in this module
                            f"pictures - {shape['why']}", "info")
                    typeset.append({"rel": t["rel"], **shape})
                    continue
                # THE CARD IS THE NARROW PART, AND ONLY THIS PART USES IT.
                # The extract above and the mux below are pool I/O; this is the
                # only phase that touches the GPU. Holding a job slot across
                # all three meant a worker that had finished reading sat on the
                # disk's slot while it waited for the card, and the disk did
                # nothing for the whole OCR pass.
                #
                # Taking the lane HERE, and only here, means the other workers
                # are free to be extracting and muxing while this one reads -
                # the phases interleave instead of taking turns.
                with _gpu_lane(tick, base + span * 0.1,
                               f"OCR track {i+1}/{n}{who}"):
                    tick(base + span * 0.1, f"OCR track {i+1}/{n}{who}")
                    # ocr() moves the bar itself while it grinds - see its
                    # ticker. WHICHEVER ENGINE THIS LIBRARY CHOSE. Tesseract
                    # goes through pgsrip as it always has; PaddleOCR runs in
                    # its own process, reads italics far better, and can keep
                    # each cue's position.
                    if engine_worker(engine(library)):
                        srt = ocr_worker(sup, tick, base + span * 0.1,
                                         span * 0.8, who,
                                         eng=engine(library))
                    else:
                        srt = ocr(sup, tick, base + span * 0.1, span * 0.8, who)
                tick(base + span * 0.9, f"OCR track {i+1}/{n}{who} done")
            except Exception as e:
                notes.append(f"rel {t['rel']}: {e}")
                continue
            with open(srt, encoding="utf-8", errors="replace") as f:
                txt = clean(f.read())
            # THE CORRECTION MEMORY - see sublearn. Misreads fixed before (by
            # Qwen's repair, seen twice; by your edits; by you) are fixed
            # again here, for this show, without asking Qwen.
            try:
                from . import sublearn
                _show = sublearn.show_of(path)
                txt, _hits = sublearn.apply(txt, sublearn.fixes(_show, "ocr"))
                sublearn.note_applied(_show, _hits)
            except Exception:                                    # noqa: BLE001
                pass
            with open(srt, "w", encoding="utf-8") as f:
                f.write(txt)
            # QWEN REPAIRS WHAT THE OCR MISREAD - only when switched on, and
            # only small corrections survive (see qwentools.fix_ocr).
            if qwen_fix_on():
                try:
                    tick(base + span * 0.92, f"Qwen checking the OCR'd text{who}")
                    qwen_fix(srt, os.path.basename(path), video=path)
                except Exception as e:                           # noqa: BLE001
                    notes.append(f"rel {t['rel']}: Qwen fix skipped - {type(e).__name__}")
            ok, why, got = validate(srt, t.get("cues"), t.get("minutes"),
                                    signs_ok=bool(t.get("signs_ok")))
            if not ok:
                notes.append(f"rel {t['rel']} rejected: {why}")
                continue
            label = clean_label(_title(t) or "English")
            made.append((srt, label))
            notes.append(f"rel {t['rel']} -> {why}")
        if not made:
            shutil.rmtree(work, ignore_errors=True)
            return {"ok": False, "why": "; ".join(notes) or "nothing converted",
                    "typeset": typeset}
        # KEPT AS WRITTEN, to learn from what you change in it later - the
        # English track by its title; see sublearn.scan_edits. An edit to an
        # OCR'd track teaches the OCR correction memory in particular.
        if file_id:
            try:
                from . import sublearn
                pick = next((m for m in made if re.search(r"(eng|english)", str(m[1] or ""), re.I)), made[0])
                with open(pick[0], encoding="utf-8", errors="replace") as f:
                    sublearn.remember_made(int(file_id), path, f.read(), "ocr", title=str(pick[1] or ""))
            except Exception:                                # noqa: BLE001
                pass
        if not mux:
            # Caller only wanted the subtitles. Whoever rewrites the file next
            # will carry them in, so no mux and no commit happens here.
            return {"ok": True, "made": made, "work": work, "notes": notes,
                    "typeset": typeset,
                    "tracks": len(made)}
        tick(0.82, "muxing")
        out = os.path.join(work, "out.mkv")
        embed(path, made, out,
              drop_image_covered=bool(_s("subocr_remove_image", False, library)))
        tick(0.90, "muxed")
        return {"ok": True, "out": out, "work": work, "notes": notes,
                "typeset": typeset,
                "tracks": len(made),
                "size_before": os.path.getsize(path),
                "size_after": os.path.getsize(out)}
    except Exception as e:
        shutil.rmtree(work, ignore_errors=True)
        return {"ok": False, "why": f"{type(e).__name__}: {e}", "notes": notes,
                "typeset": typeset}


# ------------------------------------------------------------ the tool page --

_TVER: dict = {}


def status() -> dict:
    """Everything the OCR settings page needs, without OCR'ing anything."""
    tdir = tesseract_dir()
    exe = os.path.join(tdir, "tesseract.exe")
    tver = ""
    if os.path.exists(exe):
        # ONE PROCESS SPAWN PER INSTALL, NOT ONE PER POLL. The OCR page asks
        # for this every four seconds, and each ask ran tesseract --version:
        # 900 ms the first time, a fresh process every time after. The
        # answer changes when the exe does, so it is keyed on the exe's
        # mtime and size and remembered.
        try:
            st_ = os.stat(exe)
            k = (exe, st_.st_mtime, st_.st_size)
        except OSError:
            k = (exe, 0, 0)
        if _TVER.get("k") == k:
            tver = _TVER["v"]
        else:
            rc, out = _run([exe, "--version"], timeout=20)
            m = re.search(r"tesseract\s+v?([\w.\-]+)", out or "")
            tver = m.group(1) if m else ""
            _TVER.update(k=k, v=tver)
    pg, pgdir = "", ""
    try:
        from importlib import metadata
        pg = metadata.version("pgsrip")
        # WITHOUT IMPORTING IT. find_spec() reads the module's location from
        # the finder; importing pgsrip here to read __file__ would drag its
        # dependencies into the web server on every settings page load, to
        # print a string.
        from importlib.util import find_spec
        spec = find_spec("pgsrip")
        if spec and spec.origin:
            pgdir = os.path.dirname(spec.origin)
    except Exception:                                    # noqa: BLE001
        pass
    from .config import DATA_DIR
    kinds = library_track_kinds(blocking=False)
    return {
        "tesseract_dir": tdir if os.path.exists(exe) else "",
        "tesseract_version": tver,
        "tesseract_managed": tdir.startswith(str(DATA_DIR)),
        "pgsrip_version": pg,
        "pgsrip_dir": pgdir,
        "ready": bool(tver and pg),
        "install": dict(_INSTALL),
        # The install-wide engine, for the OCR engines page.
        "engine": engine(),
        # AND WHICH SILICON, both halves of it: what was asked for and what
        # that resolves to here. They differ when `gpu` is chosen on a build
        # with no CUDA, and the page says so rather than showing a setting
        # that is quietly not being honoured.
        "device": device_wanted(),
        "device_now": device(),
        "every_h": int(_s("subocr_every_h", 6)),
        "batch": int(_s("subocr_batch", 20)),
        # Per library: the effective settings, plus what that library
        # actually CONTAINS, so the page can grey out a switch that could
        # never do anything there.
        "libraries": {
            l.name: {
                "auto": bool(_s("subocr_auto", True, l.name)),
                "sdh": bool(_s("subocr_sdh", True, l.name)),
                "forced": bool(_s("subocr_forced", False, l.name)),
                "all": bool(_s("subocr_all", False, l.name)),
                "remove_image": bool(_s("subocr_remove_image", False, l.name)),
                "engine": engine(l.name),
                "signs_max_cpm": signs_max_cpm(l.name),
                "dialogue_min_cues": dialogue_min_cues(l.name),
                "has": (kinds.get(l.name)
                        or {"image": 0, "signs": 0, "forced": 0,
                            "dialogue": 0, "files": 0}),
                # The subtitle RULES for this library, each on its own switch.
                "rules": sub_rules(l.name),
            } for l in (SETTINGS.libraries or [])
        },
        "rule_meta": RULE_META,
        # The install-wide engine, named for the per-library panel to show as
        # a fact rather than offer as a choice. The choice lives on the OCR
        # engines page; a second control for the same setting can only ever
        # disagree with it.
        "engine_label": engine_name(engine("")),
    }


# ------------------------------------------------------- the subtitle rules --
# These were constants in rules.CONFIG - one answer for every library, only
# changeable by editing the file. They are decisions about how subtitles are
# handled, so they belong beside the languages, per library, with a plain
# description of what each one does.

RULE_META = [
    {"key": "burn", "label": "Burn signs and forced lines into the picture",
     "what": "The only way typeset signs and song captions render correctly - "
             "OCR cannot recover where they sit on screen. It needs the video "
             "to be rebuilt, so it happens when a rebuild is happening anyway.",
     "default": True},
    {"key": "burn_image_always",
     "label": "Rebuild the video just to burn in a picture track",
     "what": "Without this, a file that needs no other work keeps its picture "
             "subtitles - and Plex burns them in on the CPU at playback instead, "
             "which is a transcode, and an expensive one at 4K.",
     "default": True},
    {"key": "drop_covered",
     "label": "Drop a picture track the release already covers in text",
     "what": "When the release ships its own SRT or ASS doing the same job in "
             "the same language, the picture copy adds nothing - and a human "
             "typed that text, so it beats anything OCR would produce. "
             "Matched per role, so an SDH track is never dropped for a plain "
             "dialogue one.",
     "default": True},
    {"key": "clear_flags",
     "label": "Stop kept picture tracks switching themselves on",
     "what": "A picture track flagged default or forced makes Plex burn it in "
             "at playback. Clearing the flags leaves it selectable by hand "
             "but never automatic.",
     "default": True},
    {"key": "remove_burned",
     "label": "Remove a track once it is burned into the picture",
     "what": "It is part of the video now. With this off the track is kept but "
             "its default/forced flags are still cleared, so the same lines "
             "are never drawn twice on top of each other.",
     "default": True},
    {"key": "burn_lang_guard",
     "label": "Only burn in a track that is English or untagged",
     "what": "Stops a German or French forced track being burned permanently "
             "into a picture you wanted in English.",
     "default": True},
    {"key": "force_eng_sub",
     "label": "Turn on English subtitles when no English audio survives",
     "what": "For a subtitled release, so it plays with subtitles without "
             "anyone reaching for the menu. Always a text track, never a "
             "picture one, and never the signs track.",
     "default": True},
    {"key": "embed_sidecars",
     "label": "Take subtitle files sitting next to the video inside it",
     # NO COUNT IN HERE. This said "there are 13,004 of them in Anime Shows",
     # which was a number about ONE library printed under every library - and
     # a stale one, since nothing recounted it. A figure in the wrong place is
     # worse than no figure.
     "what": "A subtitle file sitting beside the video. It is one arr rename "
             "away from being orphaned, and Plex prefers it over the file's "
             "own track in the same language - with ASS, showing it means "
             "burning it into the picture and re-encoding. Taking it inside "
             "is a stream copy, so nothing is re-encoded. Only when the "
             "language passes this library's rules and the file has no track "
             "in that language already; the sidecar is recycled once the new "
             "file has been read back and found to carry it. Off by default: "
             "every other rule changes what a rebuild produces, this one "
             "starts one.",
     "default": False},
    # ONE CHOICE, NOT TWO SWITCHES. "The sidecar wins" and "recycle the
    # redundant sidecar" are answers to the same question and cancel each
    # other: both fire on a sidecar whose language AND kind is already inside,
    # and with both ticked the first one won and the second sat there on and
    # doing nothing. A switch that can be on and inert is worse than no switch.
    #
    # Only a true duplicate is a conflict. A .en.sdh.srt beside a full English
    # track is a different subtitle, not a second copy of one, and it is taken
    # in whatever this is set to.
    {"key": "sidecar_conflict",
     "label": "When a subtitle file beside the video duplicates a track "
              "already inside it",
     "choices": [
         {"value": "leave", "label": "Leave both alone",
          "what": "The sidecar is refused and stays on disk, and the file is "
                  "not touched. What this has always done."},
         {"value": "inside", "label": "Keep the one inside, recycle the loose "
                                      "copy",
          "what": "Nothing is rewritten. The loose copy is doing nothing "
                  "except waiting to be orphaned and to win Plex's picker, so "
                  "it goes to the recycle bin - after the file is read from "
                  "disk, not from what nuarr last recorded, and the track is "
                  "found to really be there. Works on its own; it does not "
                  "need the rule above."},
         {"value": "sidecar", "label": "Keep the loose copy, replace the "
                                       "track inside",
          # The only combination on this page that could be set and do
          # nothing: there is no way to keep a loose copy without taking it
          # in. Named here so the page can grey it out rather than let it be
          # chosen and quietly ignored.
          "needs": "embed_sidecars",
          "what": "Taken in, and the track it replaces is dropped from the "
                  "rebuilt file - because Bazarr fetching a subtitle for a "
                  "language you already had usually means it found a better "
                  "one. Needs the rule above."},
     ],
     "what": "If two tracks of that kind are already inside, nothing is "
             "changed and the file is listed instead - which one the sidecar "
             "replaces is not something to guess at. A file whose subtitles "
             "are burned into the picture is never touched in that language "
             "at all, whatever this says: a second copy inside it would play "
             "on top of the words already on screen.",
     "default": "leave"},
    {"key": "prefer_signs_over_forced",
     "label": "A Signs & Songs track beats whatever carries the forced flag",
     "what": "Forced means the lines you cannot understand while the audio "
             "plays - an alien language, a foreign scene, a sign. Closed "
             "captions and SDH are for the lines you cannot hear, which is "
             "all of them. Releases regularly put the forced flag on the CC "
             "track anyway, and then Plex shows full dialogue over English "
             "speech unasked. With this on, a track whose title says signs or "
             "songs is the one allowed to appear by itself, whatever the "
             "release flagged; a CC or SDH track is never that track either "
             "way. Off: the release's forced flag decides, as it used to.",
     "default": True},
    {"key": "burn_hdr", "label": "Allow burning into HDR video",
     "what": "The colour tags and the HDR10 metadata are re-stated on the "
             "output, so the rebuild keeps its HDR. Dolby Vision's per-frame "
             "layer cannot survive any rebuild, so a DV file comes out as "
             "HDR10 - the same thing the Dolby Vision rule produces.",
     "default": True},
]

# Which rules.CONFIG constant each switch stands for.
_RULE_CFG = {
    "burn": "burnEnabled",
    "burn_image_always": "alwaysBurnImageSubs",
    "drop_covered": "dropRedundantImageSubs",
    "clear_flags": "neutralizeKeptImageSubFlags",
    "remove_burned": "removeBurnedSub",
    "burn_lang_guard": "burnLangGuard",
    "force_eng_sub": "forceEngSubWhenNoEngAudio",
    "burn_hdr": "burnOnHDR",
    "embed_sidecars": "embedExternalSubs",
    "prefer_signs_over_forced": "preferSignsOverForcedFlag",
    "sidecar_conflict": "sidecarConflict",
}


def sub_rules(library: str | None = None) -> dict:
    """Every subtitle rule switch for one library, resolved."""
    try:
        from . import rules
        C = rules.CONFIG
    except Exception:                                    # noqa: BLE001
        C = {}
    out = {}
    for m in RULE_META:
        base = C.get(_RULE_CFG[m["key"]], m["default"])
        v = _s("subrule_" + m["key"], base, library)
        # A RULE WITH CHOICES IS NOT A SWITCH. bool() on "leave" is True and
        # on "" is False, which is how a three-way setting turns itself into a
        # broken two-way one somewhere downstream.
        if m.get("choices"):
            ok = {c["value"] for c in m["choices"]}
            out[m["key"]] = str(v) if str(v) in ok else m["default"]
        else:
            out[m["key"]] = bool(v)
    return out


def sub_rule(key: str, library: str | None = None):
    """One rule, for the planner. Falls back to the global constant."""
    return sub_rules(library).get(key)


_INSTALL = {"state": "idle", "log": "", "error": ""}


# ------------------------------------------------------------- PaddleOCR ----
# A SECOND ENGINE, NOT A REPLACEMENT. Measured on this library - 55 real PGS
# cues from a dialogue track and an anime signs track:
#
#     engine              speed             disagreements   who was right
#     Tesseract           ~135 ms/cue       2 of 55         Paddle, both times
#     PaddleOCR (CPU)     ~2000 ms/cue      "
#     PaddleOCR (GPU)     ~200 ms/cue       "
#
# Both of Tesseract's misses were ITALICS - "lLlknow ldo." for "I know I do."
# - which is its known weakness and common in subtitles. So Paddle is the
# more accurate reader, and on a GPU it costs nothing for that; on CPU it is
# fifteen times slower, which is why Tesseract stays the default and remains
# the right answer on a machine with no card.

PADDLE_INSTALL = {"state": "idle", "mode": "", "log": "", "error": ""}
# The GPU build is not on PyPI; it comes from Paddle's own index. TWO
# SEPARATE pip RUNS, because `-i` REPLACES the index rather than adding to it -
# asking Paddle's server for `paddleocr` returns "from versions: none", which
# is what the first attempt did. So each package is fetched from the index
# that actually has it.
_PADDLE_GPU_INDEX = "https://www.paddlepaddle.org.cn/packages/stable/cu126/"
_PADDLE_STEPS = {
    "gpu": [["paddlepaddle-gpu==3.3.1", "-i", _PADDLE_GPU_INDEX],
            ["paddleocr"]],
    "cpu": [["paddlepaddle"], ["paddleocr"]],
    "update": [["--upgrade", "paddleocr"]],
}


_PADDLE_CACHE: dict = {"at": 0.0, "data": None}
_PADDLE_TTL = 600.0


def paddle_invalidate() -> None:
    """Forget the cached answer - after an install, or on demand."""
    _PADDLE_CACHE["at"] = 0.0


def paddle_info(force: bool = False) -> dict:
    """Which Paddle is installed, and can it see the card.

    CACHED, because the honest way to answer costs seconds: it starts a
    Python, imports paddle and asks it about CUDA, and paddle is hundreds of
    megabytes of native code. That is the right way to ask - see below - but
    it is not something to do on every page load for an answer that only
    changes when somebody installs something. The install path clears this.
    """
    now = time.time()
    if not force and _PADDLE_CACHE["data"] is not None \
            and (now - _PADDLE_CACHE["at"]) < _PADDLE_TTL:
        d = dict(_PADDLE_CACHE["data"])
        d["install"] = dict(PADDLE_INSTALL)      # live, never cached
        return d
    import subprocess as _sp
    import sys as _sys
    out = {"installed": False, "paddleocr": "", "paddlepaddle": "",
           "cuda": False, "gpu_name": "", "install": dict(PADDLE_INSTALL),
           "paddleocr_dir": "", "paddlepaddle_dir": "", "python": "",
           "python_version": ""}
    # ASK FOR THE PATH WHILE WE ARE IN THERE. The child already imports both
    # modules to read their versions; __file__ is sitting right next to
    # __version__ and costs nothing extra. Reporting the package directory
    # rather than the file, since "where is it installed" means the folder -
    # and the interpreter too, because on a machine with several Pythons the
    # version alone does not tell you WHICH one is carrying it.
    from .config import CHILD_HIDE_PREAMBLE
    code = (
        # FIRST, before paddle is imported and gets the chance. See
        # CHILD_HIDE_PREAMBLE: this child is hidden, its grandchildren were not.
        CHILD_HIDE_PREAMBLE +
        "import json, os, sys, platform\n"
        "d={'python': sys.executable, 'python_version': platform.python_version()}\n"
        "try:\n"
        "    import paddleocr; d['paddleocr']=getattr(paddleocr,'__version__','?')\n"
        "    d['paddleocr_dir']=os.path.dirname(getattr(paddleocr,'__file__','') or '')\n"
        "except Exception: pass\n"
        "try:\n"
        "    import paddle; d['paddlepaddle']=paddle.__version__\n"
        "    d['paddlepaddle_dir']=os.path.dirname(getattr(paddle,'__file__','') or '')\n"
        "    d['cuda']=bool(paddle.device.is_compiled_with_cuda())\n"
        "except Exception: pass\n"
        "print(json.dumps(d))\n")
    try:
        # ASKED IN A CHILD, ALWAYS. Importing paddle into the server process
        # just to learn whether paddle exists would pull hundreds of MB of
        # native code nuarr otherwise never touches - and would let a broken
        # wheel kill the web server on a settings page load.
        # startupinfo AS WELL AS the flag - see _hidden(). NO_WINDOW governs
        # this child only, and this child imports paddle, which probes the GPU
        # by spawning console programs of its own. Those grandchildren each
        # got a console: one flash on the OCR engines page, first load after a
        # restart, because paddle_info() is cached after that.
        r = _sp.run([_sys.executable, "-c", code], capture_output=True,
                    text=True, encoding="utf-8", errors="replace", timeout=120, creationflags=NO_WINDOW,
                    startupinfo=_hidden())
        lines = [l for l in (r.stdout or "").strip().splitlines() if l.strip()]
        if lines:
            d = json.loads(lines[-1])
            out.update(paddleocr=d.get("paddleocr", ""),
                       paddlepaddle=d.get("paddlepaddle", ""),
                       cuda=bool(d.get("cuda")),
                       paddleocr_dir=d.get("paddleocr_dir", ""),
                       paddlepaddle_dir=d.get("paddlepaddle_dir", ""),
                       python=d.get("python", ""),
                       python_version=d.get("python_version", ""))
            out["installed"] = bool(out["paddleocr"] and out["paddlepaddle"])
    except Exception:                                    # noqa: BLE001
        pass
    try:
        from . import encoders
        out["gpu_name"] = encoders.devices().get("gpu_name", "")
    except Exception:                                    # noqa: BLE001
        pass
    _PADDLE_CACHE.update(at=now, data=dict(out))
    return out


def paddle_install_start(mode: str) -> dict:
    """Install PaddleOCR from the page - the Whisper pattern, second engine."""
    import threading as _t
    from . import heavy
    if mode not in _PADDLE_STEPS:
        return {"ok": False, "error": f"unknown mode {mode!r}"}
    if PADDLE_INSTALL["state"] == "installing":
        return {"ok": False, "error": "an install is already running"}
    # Shares one lane with the Whisper install and both engine tests - see
    # app/heavy.py. Two model-sized operations at once is what took the
    # server down on a small VM.
    got, holder = heavy.claim("PaddleOCR install")
    if not got:
        return {"ok": False,
                "error": f"{holder} is running — engine work is done one at "
                         "a time so a small machine is never asked to load "
                         "two models at once. Try again when it finishes."}
    PADDLE_INSTALL.update(state="installing", mode=mode, log="", error="")

    def _work():
        import subprocess as _sp
        import sys as _sys
        from collections import deque
        tail: deque = deque(maxlen=40)
        try:
            for step in _PADDLE_STEPS[mode]:
                cmd = [_sys.executable, "-m", "pip", "install",
                       "--prefer-binary", "--no-warn-script-location"] + step
                tail.append(f"$ pip install {' '.join(step)}")
                # pip spawns compilers and helper scripts of its own, so the
                # hidden STARTUPINFO has to be inherited too - same reason as
                # the probe above.
                p = _sp.Popen(cmd, stdout=_sp.PIPE, stderr=_sp.STDOUT,
                              text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
                              startupinfo=_hidden())
                for line in p.stdout:
                    if line.strip():
                        tail.append(line.rstrip())
                        PADDLE_INSTALL["log"] = "\n".join(tail)
                if p.wait() != 0:
                    raise RuntimeError(f"pip exited {p.returncode} on "
                                       f"{step[0]}")
            PADDLE_INSTALL.update(state="done")
            paddle_invalidate()          # the cached answer is now wrong
            from . import joblog as _jl
            _jl.log(f"PaddleOCR installed ({mode})", "ok")
        except Exception as e:                           # noqa: BLE001
            PADDLE_INSTALL.update(state="error",
                                  error=f"{type(e).__name__}: {str(e)[:160]}")
        finally:
            # Claimed in paddle_install_start(); released here so a failed
            # install cannot hold the lane shut.
            try:
                heavy.release("PaddleOCR install")
            except Exception:                            # noqa: BLE001
                pass
    _t.Thread(target=_work, name="paddle-install", daemon=True).start()
    return {"ok": True, "mode": mode}


# WHAT EACH ENGINE IS, IN ONE PLACE.
#
#   name     what to call it on screen - never spelled out at a call site.
#   worker   reads through paddle_worker.py (one process, our own decode,
#            per-cue boxes) rather than pgsrip.
#   devices  which silicon it can be asked for. One entry means the device
#            is not a choice, and the measurement key drops it.
#
# Everything downstream used to ask `engine == "paddle"` and mean whichever
# of these it happened to need. With two engines those were the same
# question; with three they are not.
ENGINES = {
    "tesseract": {"name": "Tesseract", "worker": False, "devices": ("cpu",)},
    "paddle": {"name": "PaddleOCR", "worker": True, "devices": ("cpu", "gpu")},
}


def engine(library: str | None = None) -> str:
    """Which OCR engine this library uses. Tesseract unless told otherwise."""
    e = str(_s("subocr_engine", "tesseract", library) or "tesseract").lower()
    return e if e in ENGINES else "tesseract"


def engine_name(e: str = "") -> str:
    """What to call it on screen. The one place that spells the names."""
    return (ENGINES.get(e or engine("")) or ENGINES["tesseract"])["name"]


def engine_worker(e: str = "") -> bool:
    """Does it read through paddle_worker.py rather than pgsrip?"""
    return bool((ENGINES.get(e or engine("")) or {}).get("worker"))


def engine_devices(e: str = "") -> tuple:
    """Which silicon this engine can be asked for."""
    return tuple((ENGINES.get(e or engine("")) or ENGINES["tesseract"])
                 ["devices"])


def device(eng: str = "") -> str:
    r"""Which silicon the OCR should use here - "gpu" or "cpu".

    THE SETTING SAYS WHAT YOU WANT; THIS SAYS WHAT IS POSSIBLE. `auto` is
    what nuarr did on its own before the choice existed: take the card when
    the installed build can see one. An explicit `gpu` is honoured only when
    the build is CUDA-capable, because handing "gpu" to a CPU-only paddle
    does not fail politely - it either ignores it or dies on import, and a
    setting that cannot be honoured is worse than one that is overruled
    out loud. want() below is what the page shows beside it.
    """
    want = str(getattr(SETTINGS, "subocr_device", "auto") or "auto").lower()
    if want not in ("auto", "gpu", "cpu"):
        want = "auto"
    if want == "cpu":
        return "cpu"
    eng = eng or engine("")
    if "gpu" not in engine_devices(eng):
        return "cpu"
    # ASK THE ENGINE THAT WILL RUN. Only Paddle has a card to ask about
    # today; engine_gpu_ready is where a second one would answer.
    try:
        cuda = bool(engine_gpu_ready(eng))
    except Exception:                                            # noqa: BLE001
        cuda = False
    return "gpu" if cuda else "cpu"


def engine_info(eng: str = "") -> dict:
    """What is installed for this engine, asked properly.

    The counterpart of engine_cached(): this one will start a child and take
    seconds if the answer is not cached. Callers that can afford to wait -
    the engine switch, which has to refuse an engine that is not there -
    use this; the dashboard poll does not.
    """
    eng = eng or engine("")
    if eng == "paddle":
        return paddle_info()
    # Tesseract is on disk or it is not, and status() already knows.
    return {"installed": bool(_TVER.get("v"))}


def engine_cached(eng: str = "") -> dict | None:
    """What is ALREADY known about this engine's card, or None.

    For callers on a hot path - the GPU panel redraws on every dashboard
    poll and must not start a child process to draw a label. None means
    nobody has asked yet, which is not the same as "no card" and is not
    reported as one.
    """
    eng = eng or engine("")
    if eng == "paddle":
        return _PADDLE_CACHE.get("data")
    return None


def engine_gpu_ready(eng: str = "") -> bool:
    """Can this engine really take the card on this install?"""
    eng = eng or engine("")
    if eng == "paddle":
        return bool(paddle_info().get("cuda"))
    return False


def device_wanted() -> str:
    """What the setting asks for, before the card is taken into account."""
    want = str(getattr(SETTINGS, "subocr_device", "auto") or "auto").lower()
    return want if want in ("auto", "gpu", "cpu") else "auto"


def ocr_worker(sup: str, tick=None, base: float = 0.0, span: float = 1.0,
               who: str = "", ass: bool = False, device: str = "",
               eng: str = "") -> str:
    r"""Read a .sup with a worker engine, in its own process.

    Returns the path it produced - .srt normally, .ass when `ass` is set,
    which is the mode that keeps each cue's position on screen.
    """
    import sys as _sys
    # The caller may name one (the engine test does); otherwise the install's
    # setting decides. This used to auto-detect here, in the second of two
    # identical copies of that rule.
    eng = eng or engine("")
    if not engine_worker(eng):
        eng = "paddle"
    dev = device or globals()["device"](eng)
    out = os.path.splitext(sup)[0] + (".ass" if ass else ".srt")
    args = [_sys.executable,
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "paddle_worker.py"),
            sup, "--out", out, "--device", dev, "--engine", eng,
            "--progress"]
    if ass:
        args.append("--ass")
    label = f"{engine_name(eng)} · {dev.upper()}"
    if tick:
        tick(base, f"OCR{who} — {label}")
    # REAL PROGRESS, NOT AN ESTIMATE. The Tesseract path has to guess from the
    # size of the .sup because pgsrip reports nothing; this worker prints one
    # line per cue, so the bar can follow the actual work. Same bar, two very
    # different sources - see ocr().
    rc, err, tail = _run_progress(args, tick, base, span, who, label)
    if not os.path.exists(out):
        raise RuntimeError(f"{engine_name(eng)} produced nothing (rc={rc}): "
                           f"{(err or tail).strip()[:300]}")
    if tick:
        tick(base + span, f"OCR{who} — {label} done")
    return out


# The name it had when PaddleOCR was the only worker engine. Kept so nothing
# outside this module has to care that a second one arrived.
ocr_paddle = ocr_worker


def _run_progress(args: list[str], tick, base: float, span: float,
                  who: str, label: str) -> tuple[int, str, str]:
    """Run a child that prints `PROGRESS i/n`, moving the bar as it does."""
    from collections import deque
    tail: deque = deque(maxlen=25)
    p = subprocess.Popen(args, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                         errors="replace", creationflags=NO_WINDOW,
                         startupinfo=_hidden(), env=_env())
    hook = getattr(_TLS, "on_child", None)
    if hook:
        try:
            hook(p)
        except Exception:                                # noqa: BLE001
            pass
    try:
        for line in p.stdout:
            line = line.rstrip()
            if not line:
                continue
            if line.startswith("PROGRESS "):
                try:
                    i, n = line.split(" ", 1)[1].split("/")
                    frac = min(1.0, int(i) / max(1, int(n)))
                    if tick:
                        tick(base + span * frac,
                             f"OCR{who} — {label} {int(frac * 100)}% "
                             f"({i}/{n} cues)")
                except (ValueError, ZeroDivisionError):
                    pass
            elif line.startswith("VLSTAT "):
                # How often the vision model was asked, and answered: the
                # Qwen page's running totals.
                try:
                    from . import qwenvl
                    qwenvl.record_line(line)
                except Exception:                        # noqa: BLE001
                    pass
                tail.append(line)
            else:
                tail.append(line)
        # A WAIT WITH NO TIMEOUT IS A PROCESS THAT CAN OUTLIVE THE PROGRAM.
        # Found by counting OCR processes: six were running against a lane
        # limit of two, and five of them were orphans - one 58 hours old,
        # four waiting on cache files that had long since been cleaned up.
        # Each had done ten or twenty seconds of work and then stopped, held
        # 65 MB and a GPU context, and survived every restart since, because
        # nothing ever stopped waiting for them.
        #
        # The stdout loop above ends when the pipe closes, so reaching here
        # means the child has finished writing. Anything beyond a few seconds
        # after that is a child that is not going to exit on its own.
        try:
            rc = p.wait(timeout=OCR_EXIT_GRACE_S)
        except subprocess.TimeoutExpired:
            p.kill()
            rc = p.wait(timeout=10)
            from . import joblog as _jl
            _jl.log(f"subtitle OCR: the reader stopped responding after "
                    f"closing its output and was killed{who}", "warn")
    finally:
        if hook:
            try:
                hook(None)
            except Exception:                            # noqa: BLE001
                pass
    return rc, "", "\n".join(tail)


_TEST_SUP: dict = {"path": "", "cues": 0, "title": ""}


def _probe_a_few(limit: int = 25) -> dict | None:
    """Probe a few unprobed files looking for one picture subtitle track.

    Only reached when the probe cache holds nothing at all - a fresh install
    that has indexed files but not yet run any job. Bounded on purpose: this
    runs behind a button press, so it may cost a second or two and must not
    turn into a library-wide scan.
    """
    import asyncio as _aio
    from .db import cursor
    from .config import DATA_DIR
    from . import jobs as _jobs
    work = os.path.join(str(DATA_DIR), "ocrtest")
    os.makedirs(work, exist_ok=True)
    with cursor() as cur:
        rows = cur.execute(
            "SELECT f.id, f.path, f.title FROM files f "
            " LEFT JOIN file_probes p ON p.file_id = f.id "
            " WHERE f.state NOT IN ('deleted','duplicate') AND p.file_id IS NULL"
            " LIMIT ?", (limit,)).fetchall()
    for r in rows:
        if not os.path.exists(r["path"]):
            continue
        try:
            data = _aio.run(_jobs.probe(r["path"]))
        except Exception:                                # noqa: BLE001
            continue
        if not data:
            continue
        try:
            _jobs.cache_probe(r["id"], data)             # keep what we learned
        except Exception:                                # noqa: BLE001
            pass
        subs = [s for s in (data.get("streams") or [])
                if s.get("codec_type") == "subtitle"]
        for rel, s in enumerate(subs):
            if (s.get("codec_name") or "").lower() not in IMG_CODECS:
                continue
            try:
                sup = extract_sup(r["path"], rel, work, "sample")
            except Exception:                            # noqa: BLE001
                continue
            _TEST_SUP.update(path=sup, cues=0, title=r["title"] or "")
            return dict(_TEST_SUP)
    return None


def _test_sample() -> dict:
    """A real .sup from the library, cached, for the engine tests.

    A REAL TRACK, not a synthetic image: the whole question these tests
    answer is "how does this engine do on MY subtitles", and a rendered
    sample of Arial would flatter both engines equally and tell nobody
    anything.
    """
    if _TEST_SUP["path"] and os.path.exists(_TEST_SUP["path"]):
        return dict(_TEST_SUP)
    from .db import cursor
    from .config import DATA_DIR
    work = os.path.join(str(DATA_DIR), "ocrtest")
    os.makedirs(work, exist_ok=True)
    with cursor() as cur:
        rows = cur.execute(
            "SELECT f.path, f.title, p.json FROM file_probes p "
            "JOIN files f ON f.id=p.file_id "
            "WHERE f.state NOT IN ('deleted','duplicate') "
            "AND (p.json LIKE '%hdmv_pgs_subtitle%' OR p.json LIKE '%pgssub%') "
            "LIMIT 400").fetchall()
    # WHY IT FAILED, NOT JUST THAT IT DID. "no reachable file to test with"
    # was one message for three unrelated situations: nothing has been probed
    # yet, nothing here HAS a picture subtitle, or the files are known but
    # cannot be opened - which is what a library on a network share looks like
    # to a service running as SYSTEM, since that account reaches the network
    # as the machine, not as you. Counting each case separately turns a dead
    # end into an instruction.
    missing = 0
    seen = 0
    extract_err = ""
    for r in rows:
        seen += 1
        if not os.path.exists(r["path"]):
            missing += 1
            continue
        try:
            d = json.loads(r["json"])
        except Exception:                                # noqa: BLE001
            continue
        subs = [s for s in (d.get("streams") or [])
                if s.get("codec_type") == "subtitle"]
        for rel, s in enumerate(subs):
            if (s.get("codec_name") or "").lower() not in IMG_CODECS:
                continue
            try:
                sup = extract_sup(r["path"], rel, work, "sample")
            except Exception as e:                       # noqa: BLE001
                extract_err = f"{type(e).__name__}: {str(e)[:90]}"
                continue
            _TEST_SUP.update(path=sup, cues=0, title=r["title"] or "")
            return dict(_TEST_SUP)
    if not seen:
        # NOTHING PROBED YET IS THE NORMAL STATE OF A NEW INSTALL, and it is
        # not something the person can fix by scanning: a scan indexes paths,
        # only a job reads a file's streams. So the test button could not
        # work until unrelated work happened to run - on a fresh machine,
        # possibly for hours. Probe a handful here instead: ffprobe on a few
        # files costs a second and is exactly what the button is asking for.
        sample = _probe_a_few()
        if sample:
            return sample
        why = ("no file here has a picture subtitle track — "
               "probed a sample and found none")
    elif missing == seen:
        why = (f"all {seen} candidate file(s) are indexed but cannot be "
               "opened from here. If this library is a network share, note "
               "that nuarr runs as a service: SYSTEM reaches the network as "
               "the machine account, not as you, so a share that works in "
               "Explorer can still be unreadable to it. A local path, or a "
               "share that grants the computer account access, fixes it")
    elif extract_err:
        why = f"found a picture subtitle track but could not extract it — {extract_err}"
    else:
        why = (f"{seen} file(s) checked, none carried a picture subtitle "
               "track to test with")
    return {"path": "", "cues": 0, "title": "", "why": why,
            "candidates": seen, "unreachable": missing}


def measurements() -> dict:
    """Every engine test that has been run here, newest per engine+device.

    THE TABLE ON THE PAGE IS THIS, not a constant. It shipped as a set of
    numbers measured on the machine nuarr was written on, which is exactly
    the kind of claim that goes stale and cannot be checked - a different
    card, a different library, a newer wheel and it is quietly a lie. Running
    a test overwrites its row, so the page reports what THIS machine did.
    """
    try:
        from .db import kv_get
        return json.loads(kv_get("subocr.measurements") or "{}")
    except Exception:                                    # noqa: BLE001
        return {}


def _record_measurement(row: dict) -> None:
    try:
        from .db import kv_get, kv_set
        cur = json.loads(kv_get("subocr.measurements") or "{}")
        # ONE KEY PER THING THAT CAN BE MEASURED SEPARATELY. An engine with
        # a device to choose gets a column per device; one that has no choice
        # would only ever write "tesseract:cpu" and read it back as a second
        # column that never fills in.
        key = (f"{row['engine']}:{row['device']}"
               if len(engine_devices(row["engine"])) > 1 else row["engine"])
        cur[key] = {"per_cue_ms": row.get("per_cue_ms"),
                    "cues": row.get("cues"), "elapsed": row.get("elapsed"),
                    "decode_s": row.get("decode_s"),
                    "load_s": row.get("load_s"),
                    "read_s": row.get("read_s"),
                    "title": row.get("title", ""), "at": time.time(),
                    "lines": (row.get("lines") or [])[:6]}
        kv_set("subocr.measurements", json.dumps(cur))
    except Exception:                                    # noqa: BLE001
        pass


def engine_test(which: str = "tesseract", device: str = "cpu",
                limit: int = 12) -> dict:
    """Read a few real cues with one engine and report what came back.

    The codec page's test-encode, for OCR: same images, one engine, honest
    numbers. Nothing is written to the library and nothing is saved.
    """
    import sys as _sys
    t0 = time.time()
    samp = _test_sample()
    if not samp["path"]:
        return {"ok": False,
                "error": samp.get("why") or "no file with a picture subtitle "
                                            "track to test with"}
    out = os.path.join(os.path.dirname(samp["path"]),
                       f"test_{which}_{device}.srt")
    args = [_sys.executable,
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "paddle_worker.py"),
            samp["path"], "--out", out, "--engine", which,
            "--device", device, "--limit", str(limit)]
    env_dir = tesseract_dir()
    old = os.environ.get("NUARR_TESSERACT_DIR")
    os.environ["NUARR_TESSERACT_DIR"] = env_dir
    try:
        rc, err = _run(args, timeout=1800)
    finally:
        if old is None:
            os.environ.pop("NUARR_TESSERACT_DIR", None)
        else:
            os.environ["NUARR_TESSERACT_DIR"] = old
    el = time.time() - t0
    # WHAT THE CHILD SAID IT SPENT WHERE. Decoding the sample and loading a
    # model are the same work in every column; only the reading differs
    # between engines, and dividing the whole run by the cues reported the
    # decode as the engine's speed - measured here, 80 of 90 seconds.
    def _num(key: str):
        m = re.search(rf"TIMING[^\r\n]*\b{key}=([0-9.]+)", err or "")
        return float(m.group(1)) if m else None
    m_dev = re.search(r"TIMING[^\r\n]*\bdevice=(\w+)", err or "")
    dev_used = m_dev.group(1) if m_dev else device
    dec, load, rd = _num("decode"), _num("load"), _num("read")
    if not os.path.exists(out):
        return {"ok": False, "engine": which, "device": device,
                "elapsed": round(el, 1),
                "error": (err or "").strip()[-300:] or f"exit {rc}"}
    lines = []
    for block in open(out, encoding="utf-8").read().split("\n\n"):
        rows = [x for x in block.splitlines() if x.strip()]
        if len(rows) >= 3:
            lines.append(" ".join(rows[2:]))
    try:
        os.remove(out)
    except OSError:
        pass
    # THE SILICON IT GOT, not the one it was asked for - the worker reports
    # it in its TIMING line. A GPU column filled in by a run that fell back to
    # the processor is worse than an empty one.
    read_s = rd if rd is not None else el
    row = {"ok": True, "engine": which, "device": dev_used,
           "device_asked": device,
           "title": samp["title"], "cues": len(lines),
           "elapsed": round(el, 1),
           "decode_s": round(dec, 1) if dec is not None else None,
           "load_s": round(load, 1) if load is not None else None,
           "read_s": round(read_s, 1),
           "per_cue_ms": int(read_s * 1000 / max(1, len(lines))),
           "lines": lines[:8]}
    _record_measurement(row)
    return row


# --------------------------------------------------------- engine updates --
# ONE CHECKER FOR ALL THREE PIECES, one daily job row, and every one of them
# installable by nuarr itself:
#   pgsrip, paddleocr - pip packages, updated in place.
#   Tesseract         - UB Mannheim's Windows build is an NSIS installer,
#                       which takes /S (silent) and /D= (target dir). Run
#                       into DataDir\tesseract - nuarr's managed location,
#                       which tesseract_dir() already prefers - it needs no
#                       interaction and touches no system install.

TESS_INSTALL = {"state": "idle", "error": "", "version": ""}


def _pip_latest(pkg: str) -> str:
    import sys as _sys
    try:
        # pip is not a leaf: it shells out while resolving. Inherit the hidden
        # STARTUPINFO so nothing it starts can put a console on the desktop.
        r = subprocess.run([_sys.executable, "-m", "pip", "index", "versions",
                            pkg], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
                           creationflags=NO_WINDOW, startupinfo=_hidden())
        m = re.search(r"LATEST:\s*([0-9][\w.\-]*)",
                      (r.stdout or "") + (r.stderr or ""))
        return m.group(1) if m else ""
    except Exception:                                    # noqa: BLE001
        return ""


def _tess_latest() -> tuple[str, str]:
    """Newest UB Mannheim build THAT HAS AN INSTALLER: (version, url).

    Releases, not tags. The first version of this read the tag list, which
    named 5.5.3 - and the download 404'd, because the Mannheim mirror the
    URL pointed at stops in 2024 and newer builds ship as GitHub release
    assets instead. A version nothing can install is not an update, so only
    releases carrying a w64 setup exe count, and the exe's own URL is what
    gets used - never a guessed one.
    """
    import urllib.request
    try:
        req = urllib.request.Request(
            "https://api.github.com/repos/UB-Mannheim/tesseract/releases"
            "?per_page=15",
            headers={"User-Agent": "nuarr",
                     "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            rels = json.loads(r.read().decode("utf-8"))
        best_v, best_url = "", ""
        for rel in rels or []:
            if rel.get("draft") or rel.get("prerelease"):
                continue
            for a in rel.get("assets") or []:
                name = str(a.get("name") or "")
                m = re.match(r"tesseract-ocr-w64-setup-v?"
                             r"(\d+\.\d+\.\d+(?:\.\d+)?)\.exe$", name)
                if m and (not best_v
                          or m.group(1).split(".") > best_v.split(".")):
                    best_v = m.group(1)
                    best_url = a.get("browser_download_url") or ""
        return best_v, best_url
    except Exception:                                    # noqa: BLE001
        return "", ""


def updates_check() -> dict:
    """Ask upstream about all three pieces, remember the answer."""
    st = status()
    pi = paddle_info()
    out = {"at": time.time()}
    cur_t = st.get("tesseract_version") or ""
    lat_t, url_t = _tess_latest()
    out["tesseract"] = {"installed": cur_t, "latest": lat_t, "url": url_t,
                        "newer": bool(cur_t and lat_t
                                      and lat_t.split(".") > cur_t.split("."))}
    for pkg, cur in (("pgsrip", st.get("pgsrip_version") or ""),
                     ("paddleocr", pi.get("paddleocr") or "")):
        lat = _pip_latest(pkg) if cur else ""
        out[pkg] = {"installed": cur, "latest": lat,
                    "newer": bool(cur and lat and lat != cur)}
    try:
        from .db import kv_set
        kv_set("subocr.updates", json.dumps(out))
    except Exception:                                    # noqa: BLE001
        pass
    return out


def updates_state() -> dict:
    try:
        from .db import kv_get
        return json.loads(kv_get("subocr.updates") or "{}")
    except Exception:                                    # noqa: BLE001
        return {}


def tesseract_update_start(target_version: str = "") -> dict:
    """Download the newest UB Mannheim build and install it silently.

    Into nuarr's OWN folder, never over a system install: /D lands it in
    DataDir\\tesseract, which the resolver already prefers - so a hand-
    installed copy in Program Files is left exactly as its owner left it.
    """
    import threading as _t
    if TESS_INSTALL["state"] == "installing":
        return {"ok": False, "error": "already installing"}
    # REFUSED WHEN A SYSTEM INSTALL EXISTS, and this is a measurement, not
    # caution: the NSIS installer, on finding a registered copy, runs that
    # copy's UNINSTALLER first - and under /S it sat on an invisible prompt
    # for ten minutes on the very first test, one keypress away from removing
    # a Tesseract nuarr does not own. So the silent path is only taken when
    # the machine has no registered install to trip over; otherwise the
    # answer is a link and an explanation, which is at least always true.
    if os.path.exists(os.path.join(TESSERACT_DIR, "tesseract.exe")):
        return {"ok": False,
                "error": "a system Tesseract is installed at "
                         f"{TESSERACT_DIR} - its installer would try to "
                         "remove that copy first, which nuarr will not do. "
                         "Update it yourself from the link, or uninstall it "
                         "and press Update again for a nuarr-managed copy."}
    v, url = _tess_latest()
    if not v or not url:
        return {"ok": False, "error": "no installable build found upstream"}
    TESS_INSTALL.update(state="installing", error="", version=v)

    def _work():
        import urllib.request
        from .config import DATA_DIR
        exe = os.path.join(tempfile.gettempdir(), f"tess-{v}.exe")
        p = None
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "nuarr"})
            with urllib.request.urlopen(req, timeout=120) as r, \
                    open(exe, "wb") as f:
                shutil.copyfileobj(r, f)
            dst = os.path.join(str(DATA_DIR), "tesseract")
            # NSIS: /S silent, /D last and UNQUOTED (its own rule; the path
            # has no spaces because DATA_DIR does not). Popen rather than
            # run, so a hang can be killed with its whole tree.
            p = subprocess.Popen([exe, "/S", f"/D={dst}"],
                                 creationflags=NO_WINDOW,
            startupinfo=hidden_si())
            try:
                rc = p.wait(timeout=600)
            except subprocess.TimeoutExpired:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)],
                               capture_output=True, creationflags=NO_WINDOW,
            startupinfo=hidden_si())
                raise RuntimeError("the installer hung and was stopped - "
                                   "nothing was changed")
            if rc != 0:
                raise RuntimeError(f"installer exited {rc}")
            got = os.path.join(dst, "tesseract.exe")
            if not os.path.exists(got):
                raise RuntimeError("installer finished but tesseract.exe "
                                   "is not there")
            TESS_INSTALL.update(state="done")
            from . import joblog as _jl
            _jl.log(f"Tesseract {v} installed to nuarr's folder", "ok")
            updates_check()          # the stored answer just changed
        except Exception as e:                           # noqa: BLE001
            TESS_INSTALL.update(state="error",
                                error=f"{type(e).__name__}: {str(e)[:200]}")
        finally:
            try:
                os.remove(exe)
            except OSError:
                pass
    _t.Thread(target=_work, name="tess-update", daemon=True).start()
    return {"ok": True, "version": v}


_CHANGELOG_REPOS = {
    "tesseract": "UB-Mannheim/tesseract",
    "pgsrip": "ratoaq2/pgsrip",
    "paddleocr": "PaddlePaddle/PaddleOCR",
}


def changelog(which: str, since: str = "") -> dict:
    """What changed between the installed version and now, from upstream.

    Straight from each project's GitHub releases: title, date and body per
    release newer than `since`, capped so a project that writes essays does
    not flood the card. Answering "should I press Update" is the whole job.
    """
    import urllib.request
    repo = _CHANGELOG_REPOS.get(which)
    if not repo:
        return {"ok": False, "error": "unknown component"}
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/releases?per_page=10",
            headers={"User-Agent": "nuarr",
                     "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=20) as r:
            rels = json.loads(r.read().decode("utf-8"))
        out = []
        cur = [int(x) for x in re.findall(r"\d+", since or "")][:4]
        for rel in rels or []:
            if rel.get("draft"):
                continue
            tag = str(rel.get("tag_name") or "")
            ver = [int(x) for x in re.findall(r"\d+", tag)][:4]
            if cur and ver and ver <= cur:
                continue                 # already running this one
            body = (rel.get("body") or "").strip()
            if len(body) > 1200:
                body = body[:1200] + "…"
            out.append({"tag": tag, "name": rel.get("name") or tag,
                        "date": (rel.get("published_at") or "")[:10],
                        "body": body,
                        "url": rel.get("html_url") or ""})
            if len(out) >= 5:
                break
        return {"ok": True, "which": which, "since": since, "releases": out,
                "url": f"https://github.com/{repo}/releases"}
    except Exception as e:                               # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:120]}"}


async def updates_watch() -> None:
    """Once a day, ask upstream about all three - the Jobs page row."""
    import asyncio

    from . import schedules
    schedules.register(
        "ocrupd", "OCR engine updates", "System", 86400,
        what="Asks once a day whether newer Tesseract, pgsrip or PaddleOCR "
             "builds exist. Reports on the OCR engines page; installing is "
             "always your click there.")
    await asyncio.sleep(420)
    while True:
        try:
            st = updates_state()
            if time.time() - float(st.get("at") or 0) >= 86400:
                r = await asyncio.to_thread(updates_check)
                avail = [k for k in ("tesseract", "pgsrip", "paddleocr")
                         if (r.get(k) or {}).get("newer")]
                schedules.beat("ocrupd",
                               ("updates: " + ", ".join(avail)) if avail
                               else "everything current")
            else:
                schedules.beat("ocrupd", "checked recently")
        except Exception:                                # noqa: BLE001
            pass
        await asyncio.sleep(3600)


def pip_update_start() -> dict:
    """Update pgsrip from the page - the Whisper pattern, for the OCR rip."""
    import threading as _t
    if _INSTALL["state"] == "installing":
        return {"ok": False, "error": "already installing"}
    _INSTALL.update(state="installing", log="", error="")

    def _work():
        import sys
        from collections import deque
        tail: deque = deque(maxlen=30)
        try:
            p = subprocess.Popen(
                [sys.executable, "-m", "pip", "install", "--upgrade",
                 "--prefer-binary", "--no-warn-script-location", "pgsrip"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                creationflags=NO_WINDOW,
            startupinfo=hidden_si())
            for line in p.stdout:
                if line.strip():
                    tail.append(line.rstrip())
                    _INSTALL["log"] = "\n".join(tail)
            if p.wait() != 0:
                raise RuntimeError(f"pip exited {p.returncode}")
            import importlib
            importlib.invalidate_caches()
            _INSTALL.update(state="done")
        except Exception as e:                           # noqa: BLE001
            _INSTALL.update(state="error",
                            error=f"{type(e).__name__}: {str(e)[:140]}")
    _t.Thread(target=_work, name="pgsrip-update", daemon=True).start()
    return {"ok": True}


# --------------------------------------------------------------- the sweep --
# WHY THIS EXISTS: OCR used to run only when a person pressed the queue
# button, and 2,335 files sat convertible for weeks - including the episode
# whose signs got burned in while its dialogue PGS stayed pictures. The rules
# knew what to do; nothing ever asked them to do it.

_SWEEP = {"last": 0.0, "queued_total": 0}


def autoqueue() -> bool:
    r"""Does the sweep QUEUE what it finds, or only find it?

    THESE WERE ONE SWITCH AND ARE TWO QUESTIONS. "auto" meant both "check on a
    schedule" and "queue whatever the check turns up", so anyone who wanted the
    survey without the work had to turn the survey off. Checking costs one
    demux per file, once ever; queueing spends the GPU and rewrites files,
    which is the half a person actually wants a say in.

    Defaults to on - exactly what auto has always done - so nothing changes for
    anyone who does not touch it.
    """
    v = _s("subocr_autoqueue", True)
    return True if v is None else bool(v)


def sweep_pick(limit: int) -> list[dict]:
    """The next `limit` convertible files, respecting every switch."""
    from .db import cursor
    picked: list[dict] = []
    with cursor() as cur:
        # A COMPLETED PASS IS REMEMBERED, THE SAME WAY A REJECTION IS. The
        # rejection column exists because "the cheap filter cannot know the OCR
        # will decline" - and the mirror case was left open: a file whose OCR
        # ran to completion but changed nothing visible to the filter was
        # picked again on every sweep. Parasyte proved it: two PGS tracks, one
        # OCR'd into an SDH text twin, the other's output deduped against it -
        # so select_targets kept returning the second track and the same
        # twenty-four episodes were read again every sweep, eight identical
        # "done" jobs per file in one day, each a full demux of the file.
        #
        # The memory is the jobs table it already writes: a sub_ocr that
        # finished 'done' AFTER the current probe was recorded means this exact
        # layout has been through the OCR and whatever could be produced was.
        # A real rewrite refreshes the probe timestamp, which reopens the file
        # for exactly one more look - which is the correct amount.
        rows = cur.execute(
            "SELECT p.file_id, p.json, f.path, f.title, f.library, "
            "       f.season, f.episode "
            "FROM file_probes p JOIN files f ON f.id=p.file_id "
            "WHERE f.state NOT IN ('deleted','duplicate') "
            "AND f.arr_file_id IS NOT NULL "
            "AND COALESCE(f.subocr_state,'') != 'rejected' "
            # ONLY FILES THAT HAVE A PICTURE SUBTITLE AT ALL. Measured: 5,839
            # of 37,022 probes carry one, and this loop was json.loads()-ing
            # every one of the 37,022 to find out - 2.5 s of decoding to reject
            # 31,000 files that select_targets would have skipped on the first
            # line. A LIKE over the blob is 0.8 s and cuts the decode to a
            # sixth. Both spellings ffprobe uses for the codec are covered.
            "AND (p.json LIKE '%hdmv_pgs_subtitle%' OR p.json LIKE '%pgssub%') "
            "AND f.id NOT IN (SELECT file_id FROM jobs WHERE file_id IS "
            "NOT NULL AND state IN ('queued','running')) "
            # This clause CANNOT FIRE and is kept only for the record: a done
            # job rewrites the file, the rewrite refreshes the probe, and so the
            # probe is always newer than the job that caused it. The loop it
            # was written against was closed in embed() - see the note there.
            "AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.file_id=f.id "
            "  AND j.kind='sub_ocr' AND j.state='done' "
            "  AND COALESCE(j.finished_at,0) >= p.at) "
            # THE NEWEST ARRIVAL FIRST, so a file that landed today is in the
            # picked set on the first pass instead of whenever the scan
            # happens to reach it (see jobs.FRESH_S).
            "ORDER BY COALESCE(f.first_seen, 0) DESC")
        for r in rows:
            if len(picked) >= limit:
                break
            if not enabled_for(r["library"]):
                continue
            try:
                d = json.loads(r["json"])
            except Exception:                            # noqa: BLE001
                continue
            if select_targets(d, r["library"]):
                ep = ep_label(r["season"], r["episode"])
                picked.append({"file_id": r["file_id"], "path": r["path"],
                               "title": r["title"] or "", "ep": ep,
                               "library": r["library"], "probe": d})
    return picked


_SCREEN = {"now": "", "file_id": 0, "started": 0.0, "seen": 0, "typeset": 0,
           "measured": 0, "last": 0.0, "frac": 0.0, "track": 0, "size": 0,
           # WHAT THE READ IS ABOUT TO BE JUDGED ON. A progress bar with a
           # percentage tells you it is working; these tell you what it is
           # working out. `cues` is the container's own count for the track
           # being read - no decoding needed - and the two thresholds are the
           # test the verdict is made against, so the answer is legible before
           # it arrives rather than only afterwards.
           "cues": 0, "verdict": "", "tall_share": None, "median_h": None}


def ep_label(season, episode) -> str:
    """'S01E02' from the two columns, or '' when this is not an episode.

    Movies have neither, and a bare 'S00E00' on a film is worse than nothing.
    """
    try:
        if season is None or episode in (None, ""):
            return ""
        return f"S{int(season):02d}E{int(str(episode).split('-')[0]):02d}"
    except (TypeError, ValueError):
        return ""


def _has_our_text(probe: dict) -> bool:
    """Does this file carry a text subtitle THIS system produced by OCR?

    The same title marker embed() writes and is_ocr_track() reads, asked of a
    stored probe rather than of an mkvmerge listing - one definition of "we
    made this", so the panel and the muxer cannot disagree about it.
    """
    for st in (probe.get("streams") or []):
        if st.get("codec_type") != "subtitle":
            continue
        if (st.get("codec_name") or "").lower() in IMG_CODECS:
            continue
        tags = st.get("tags") or {}
        if str(tags.get(OCR_TAG) or tags.get(OCR_TAG.lower()) or "").strip():
            return True
        if _OCR_TITLE.search(str(tags.get("title") or "")):
            return True
    return False


_BACKLOG: dict = {"at": 0.0, "n": None, "busy": False}
_BACKLOG_TTL = 600.0


def _backlog():
    """How many files across the library still need OCR. Never blocks.

    MEASURED AT 5-7 SECONDS, in the request. sweep_pick() decodes every
    stored probe that carries a picture subtitle - 36,229 of them on this
    library - and runs select_targets on each. Doing that inside the shapes
    endpoint meant that every time the cache expired, one poll of the panel
    took seven seconds and held a database connection for all of it, with the
    page sitting on a spinner. The number it produces changes when the sweep
    queues something or a scan finds files, neither of which happens on a
    two-minute scale.

    So: the request returns whatever is cached, and when the cache is stale it
    starts ONE recount on a thread and returns immediately. The first caller
    after startup sees None - the panel prints "counting" - and every caller
    after that sees a number that is at most ten minutes old. The sweep itself
    still calls sweep_pick directly; it wants the list, not the count.
    """
    now = time.time()
    fresh = _BACKLOG["n"] is not None and now - _BACKLOG["at"] < _BACKLOG_TTL
    if not fresh and not _BACKLOG["busy"]:
        _BACKLOG["busy"] = True

        def _count():
            try:
                n = len(sweep_pick(100000))
                _BACKLOG.update(n=n, at=time.time())
            except Exception:                                # noqa: BLE001
                _BACKLOG.update(at=time.time())
            finally:
                _BACKLOG["busy"] = False
        import threading
        threading.Thread(target=_count, name="subocr-backlog",
                         daemon=True).start()
    return _BACKLOG["n"]


_RULES_GAP: dict = {"at": 0.0, "d": None, "busy": False}
# WHICH FILES, not just how many. The counts go to the page; these go to the
# drain, so it can top the queue up without re-deriving the whole answer every
# minute. (file_id, library) pairs only - a few hundred KB at five thousand
# rows, against the ~25 s and 200 MB a fresh walk costs.
_GAP_IDS: list = []
# AND ENOUGH TO SHOW A PERSON. The counts answer "how many"; a row on the page
# has to answer "which, and what is wrong with it", and re-deriving that per
# click would mean planning five thousand files again. Capped per library -
# the list is scrollable, nobody reads past a couple of hundred, and the cap is
# what keeps this a few hundred KB rather than a copy of the library.
_GAP_FILES: dict = {}
_GAP_PER_LIB = 200
# WHAT THE WALK IS DOING RIGHT NOW. Separate from the cached answer because
# they have different lifetimes: the answer survives for five minutes, this is
# true for the thirty seconds a pass takes and meaningless after. `started` is
# sent rather than a rate, so the page divides by its own clock - a rate
# computed here and read a second later is a rate for a moment that has passed.
GAP_STATE: dict = {"running": False, "done": 0, "total": 0, "found": 0,
                   "started": 0.0}
# FIFTEEN MINUTES, NOT FIVE, because the answer no longer has to go stale to
# get corrected: every file whose probe is rewritten - a job finishing, a
# rescan the change watchers asked for - is re-asked of the planner on the
# spot and taken off the list if it now conforms (gap_reconsider). The full
# walk is the backstop that catches rule CHANGES and the files nothing
# touched, and it runs on its own clock (gap_watch) rather than waiting for
# somebody to open the page, so "next check in 4m 12s" is a promise.
_RULES_GAP_TTL = 900.0


def _kept_subs(probe: dict, row, _rules) -> list:
    """The subtitle tracks the plan KEEPS, in the file's own words.

    The change lines say what goes; this says what is left, which is the half
    of the sentence a person actually wants - "remove picture subtitle 1" is
    only reassuring once you can see that a text track survives it.
    """
    try:
        kw = dict(anime=_rules.is_anime(row["path"] or ""),
                  filename=row["path"] or "", size_bytes=row["size"] or 0,
                  library=row["library"] or "", file_id=row["id"])
        plan = _rules.decide(probe, **kw)
        keep = set(getattr(plan, "keep_subs", None) or [])
        out = []
        for i, st in enumerate(s for s in (probe.get("streams") or [])
                               if s.get("codec_type") == "subtitle"):
            if i in keep:
                lang = ((st.get("tags") or {}).get("language") or "und")
                out.append(f"{st.get('codec_name') or '?'} ({lang})")
        return out
    except Exception:                                        # noqa: BLE001
        return []


def _sub_actions(row, probe: dict, _rules) -> list:
    r"""The SUBTITLE work the planner would do to this file, or nothing.

    Two traps, both hit on the way here:

    plan.needed IS NOT THE ANSWER. It is true for a great many settled files -
    it covers the whole plan, container and metadata included - so counting it
    reports most of the library as out of date. plan.actions is the itemised
    list, and each action names its own kind, which is what makes "subtitle
    work only" expressible at all.

    plan.reasons IS NOT THE EXPLANATION. It is empty on a normal plan; the
    sentence a person would recognise lives in action.what / action.why. The
    first version of this check filtered on reasons, matched nothing, and
    therefore reported a clean library with total confidence - the worst way
    for a check to fail, because it looks exactly like good news.
    """
    kw = dict(anime=_rules.is_anime(row["path"] or ""),
              filename=row["path"] or "", size_bytes=row["size"] or 0,
              library=row["library"] or "", file_id=row["id"])
    try:
        plan = _rules.decide(probe, **kw)
    except TypeError:                    # older signature: no library/file_id
        kw.pop("library", None)
        kw.pop("file_id", None)
        try:
            plan = _rules.decide(probe, **kw)
        except Exception:                                    # noqa: BLE001
            return []
    except Exception:                                        # noqa: BLE001
        return []
    return [a for a in (getattr(plan, "actions", None) or [])
            if getattr(a, "kind", "") == "subtitle"]


def _rules_gap_compute() -> dict:
    r"""Files whose subtitles do not match the rules as they stand today.

    WHY THIS REPLACED A PANEL. The picture-subtitle check grew into a page of
    its own - a funnel, a measure batch, two queue buttons, three progress bars
    - to answer a question the pipeline already answers: does this file match
    the rules, and if not, requeue it. Every one of those buttons was a second
    way to start work the planner starts anyway, and each needed its own
    counts, its own phases and its own explanations for why a number here
    disagreed with a number there.

    So the measuring stays where it belongs - inside the OCR job, which has to
    demux the track regardless - and what is left is the one thing a settings
    page owes you after you change a rule: WHICH FILES NO LONGER MATCH IT.

    Asked of the planner, not of a private opinion: decide() is the same code
    the queue uses, so a file listed here is a file the queue would act on. The
    walk is bounded to files with subtitle work outstanding, and the answer is
    cached for five minutes and computed off the request path, because it reads
    every stored probe in the libraries it covers.
    """
    from .db import cursor
    from . import rules as _rules
    out: dict = {"total": 0, "by_library": {}, "reasons": {},
                 "at": time.time()}
    # IDS FIRST, PROBES IN CHUNKS. The first version fetched every row with its
    # probe JSON in one go: 39,000 rows at ~4.6 KB of JSON each is close to
    # 200 MB held for the whole walk, inside a process that also runs the
    # encoder. Fetching the ids costs a few hundred KB, gives the progress bar
    # a real denominator before any work starts, and lets the probes arrive
    # 400 at a time and be dropped as soon as they are read.
    try:
        with cursor() as cur:
            ids = [r["id"] for r in cur.execute(
                "SELECT f.id FROM files f JOIN file_probes p "
                "       ON p.file_id = f.id "
                " WHERE f.state = 'done' "
                "   AND f.id NOT IN (SELECT file_id FROM jobs WHERE file_id "
                "                    IS NOT NULL AND state IN ('queued','running'))"
            )]
    except Exception:                                        # noqa: BLE001
        GAP_STATE.update(running=False)
        _RULES_GAP["busy"] = False
        return _RULES_GAP["d"] or out
    GAP_STATE.update(running=True, done=0, total=len(ids), found=0,
                     started=time.time())
    found: list = []
    files_by_lib: dict = {}
    CHUNK = 400
    try:
        for i in range(0, len(ids), CHUNK):
            batch = ids[i:i + CHUNK]
            qs = ",".join("?" * len(batch))
            try:
                with cursor() as cur:
                    rows = cur.execute(
                        f"SELECT f.id, f.path, f.library, f.size, f.title, "
                        f"       f.season, f.episode, f.pool_disk, p.json "
                        f"  FROM files f JOIN file_probes p ON p.file_id = f.id "
                        f" WHERE f.id IN ({qs})", batch).fetchall()
            except Exception:                                # noqa: BLE001
                GAP_STATE["done"] += len(batch)
                continue
            for r in rows:
                try:
                    probe = json.loads(r["json"])
                except Exception:                            # noqa: BLE001
                    continue
                acts = _sub_actions(r, probe, _rules)
                if not acts:
                    continue
                lib = r["library"] or "(no library)"
                out["by_library"][lib] = out["by_library"].get(lib, 0) + 1
                out["total"] += 1
                found.append((r["id"], lib))
                bucket = files_by_lib.setdefault(lib, [])
                if len(bucket) < _GAP_PER_LIB:
                    bucket.append({
                        "keeps": _kept_subs(probe, r, _rules),
                        "file_id": r["id"],
                        "label": (r["title"] or "")
                                 + (" · " + ep_label(r["season"], r["episode"])
                                    if r["season"] is not None else ""),
                        "path": r["path"],
                        "disk": r["pool_disk"] or "",
                        "changes": [a.what for a in acts[:3]]})
                # WHAT THE PLANNER WANTS DONE, in its own words, counted. "31
                # files do not match" is a number to be taken on trust; "31
                # files still carry a picture track whose text has already been
                # made" is a claim that can be checked, one file at a time.
                for a in acts[:2]:
                    k = re.sub(r"\b\d+\b", "n", (a.what or "").strip())[:80]
                    out["reasons"][k] = out["reasons"].get(k, 0) + 1
            GAP_STATE["done"] += len(batch)
            GAP_STATE["found"] = out["total"]
    finally:
        GAP_STATE.update(running=False, done=GAP_STATE["total"])
    _GAP_IDS[:] = found
    _GAP_FILES.clear()
    _GAP_FILES.update(files_by_lib)
    _RULES_GAP.update(at=time.time(), d=out, busy=False)
    return out


def gap_next_at() -> float:
    """When the next full walk is due. 0 while one has never run."""
    at = _RULES_GAP["at"] or 0.0
    return at + _RULES_GAP_TTL if at else 0.0


def gap_reconsider(file_id: int, probe: dict | None = None) -> bool:
    r"""A file just changed on disk - is it still out of date?

    THE LIST WAS A SNAPSHOT AND JOBS FINISH ALL THE TIME. Erik requeued one
    file, watched it finish, and the card still named it for the rest of the
    five minutes the count was cached: nothing on the page said "fixed"
    because nothing had asked. This is the asking. Called from the one place
    every new probe passes through (jobs.store_probe), so a file that was
    rewritten by a job or re-read after a watcher saw it change is planned
    again against today's rules immediately - a few hundred microseconds -
    and, if the planner now wants nothing done, comes off the counts and off
    the rows in place. The full walk is left for what it is good at: rule
    changes, and the files nothing touched.

    -> True when the file was on the list and is no longer.
    """
    d = _RULES_GAP["d"]
    if not d or not _GAP_IDS:
        return False
    hit = next(((f, l) for f, l in _GAP_IDS if f == file_id), None)
    if not hit:
        return False
    from . import rules as _rules
    from .db import cursor
    try:
        with cursor() as cur:
            r = cur.execute(
                "SELECT f.id, f.path, f.library, f.size, f.title, f.season, "
                "       f.episode, f.pool_disk, f.state, p.json "
                "  FROM files f LEFT JOIN file_probes p ON p.file_id = f.id "
                " WHERE f.id = ?", (file_id,)).fetchone()
        if r is None:
            still = False
        else:
            pr = probe
            if pr is None:
                pr = json.loads(r["json"]) if r["json"] else None
            still = bool(pr) and r["state"] == "done" and bool(_sub_actions(r, pr, _rules))
    except Exception:                                        # noqa: BLE001
        return False
    if still:
        return False
    lib = hit[1]
    _GAP_IDS[:] = [(f, l) for f, l in _GAP_IDS if f != file_id]
    rows = _GAP_FILES.get(lib)
    if rows:
        _GAP_FILES[lib] = [x for x in rows if x.get("file_id") != file_id]
    by = d.get("by_library") or {}
    if lib in by:
        by[lib] = by[lib] - 1
        if by[lib] <= 0:
            by.pop(lib, None)
    d["total"] = max(0, (d.get("total") or 0) - 1)
    d["settled_at"] = time.time()
    d["settled_n"] = (d.get("settled_n") or 0) + 1
    return True


def gap_mode() -> str:
    """auto requeues what the check finds; manual lists it and waits."""
    m = (getattr(SETTINGS, "rulesgap_mode", "") or "").strip().lower()
    return m if m in ("auto", "manual") else "manual"


async def gap_auto() -> None:
    """In auto, make sure a drain is running when there is drift to clear.

    Auto and the button are the same machine now: this only decides whether to
    switch it on. It never queues anything itself, so the pacing is identical
    either way and there is one behaviour to understand rather than two.
    """
    if gap_mode() != "auto":
        return
    d = _RULES_GAP["d"] or {}
    if (d.get("total") or 0) and not gap_drain()["on"]:
        set_gap_drain(True, "")
        from . import joblog as _log
        _log.log(f"subtitle rules (auto): {d.get('total')} file(s) no longer "
                 f"match - keeping the transcoding queue topped up with them "
                 f"until the list is empty", "ok")


def gap_drain() -> dict:
    """Is a drain running, and over what.

    A DRAIN IS A STANDING INTENT, not a burst. "Requeue all 5,379" used to mean
    exactly that - five thousand rows into the transcoding queue in one go,
    which buries the auto-queue's own top-up, makes the Transcoding panel
    useless as a picture of what is happening now, and commits the whole
    library to a decision before the first file has finished proving it was the
    right one. Erik asked for the obvious better thing: keep the queue topped
    up and feed it as it drains.

    So the button and the switch now do the SAME thing and differ only in what
    starts them - a press, or the check finding drift while auto is on.
    """
    from .db import kv_get
    try:
        return {"on": (kv_get("rulesgap.drain") or "0") == "1",
                "library": kv_get("rulesgap.drain_lib") or "",
                "queued": int(kv_get("rulesgap.drain_queued") or 0)}
    except Exception:                                        # noqa: BLE001
        return {"on": False, "library": "", "queued": 0}


def set_gap_drain(on: bool, library: str = "", reset: bool = True) -> dict:
    from .db import kv_set
    try:
        kv_set("rulesgap.drain", "1" if on else "0")
        kv_set("rulesgap.drain_lib", library or "")
        if reset:
            kv_set("rulesgap.drain_queued", "0")
    except Exception:                                        # noqa: BLE001
        pass
    return gap_drain()


def gap_keep() -> int:
    r"""How many of ITS OWN files the drain keeps in the queue at once.

    NOT THE AUTO-QUEUE'S TARGET, which was the first thing tried and is wrong
    in a way worth writing down. That target is the depth of the WHOLE queue -
    2,000 on this install - and the auto-queue's whole job is to keep it there.
    A drain measuring against the same number would find room only in the
    moments the auto-queue had failed to fill the queue, so it would starve
    exactly when the system was working properly.

    Measuring its own contribution instead means the two coexist: the drain
    keeps a hundred of these files moving, the auto-queue fills the rest, and
    neither has an opinion about the other.
    """
    return max(1, int(getattr(SETTINGS, "rulesgap_keep", 100) or 100))


def gap_in_flight() -> int:
    """How many of the drain's own files are queued or running right now."""
    from .db import cursor
    try:
        with cursor() as cur:
            return cur.execute(
                "SELECT COUNT(*) n FROM jobs WHERE state IN ('queued','running')"
                "   AND source = 'subtitle rules changed'").fetchone()["n"]
    except Exception:                                        # noqa: BLE001
        return 0


def gap_libraries() -> list:
    """Per-library rows for the card, each with its files and what changes."""
    d = _RULES_GAP["d"] or {}
    counts = d.get("by_library") or {}
    from .db import cursor as _cur
    queued = {}
    try:
        with _cur() as cur:
            for q in cur.execute(
                    "SELECT file_id, source, state FROM jobs "
                    " WHERE state IN ('queued','running')"):
                queued[q["file_id"]] = q["state"]
    except Exception:                                        # noqa: BLE001
        pass
    out = []
    for lib in sorted(counts, key=lambda k: -counts[k]):
        files = list(_GAP_FILES.get(lib) or [])
        shown = []
        nxt = 0
        for f in files:
            st = queued.get(f["file_id"])
            is_next = (not st) and nxt < 5
            if is_next:
                nxt += 1
            shown.append({**f, "queued": st or "", "next": is_next})
        out.append({"library": lib, "n": counts[lib], "files": shown,
                    "listed": len(shown)})
    return out


def gap_left(library: str = "") -> int:
    """How many known-drifted files are still waiting to be handed over."""
    if not _GAP_IDS:
        return 0
    if not library:
        return len(_GAP_IDS)
    return sum(1 for _fid, lib in _GAP_IDS if lib == library)


async def gap_tick() -> dict:
    r"""Top the transcoding queue up from the out-of-date list. One pass.

    Cheap by construction: a COUNT to see whether there is room, and then only
    as many files as there is room for. The candidate ids come from the last
    full check rather than being re-derived, and each is still asked of the
    planner on the way in - the list can be minutes old and a file may have
    been put right in the meantime.
    """
    from . import jobs, joblog as _log, rules as _rules
    from .db import cursor, kv_set
    import asyncio
    d = gap_drain()
    if not d["on"]:
        return {"queued": 0, "off": True}
    lib = d["library"]
    if not _GAP_IDS:
        set_gap_drain(False, "", reset=False)
        _log.log("subtitle rules: nothing left to requeue"
                 + (f" in {lib}" if lib else "")
                 + f" - {d['queued']} file(s) handed over in total", "ok")
        return {"queued": 0, "finished": True}

    room = gap_keep() - await asyncio.to_thread(gap_in_flight)
    if room <= 0:
        return {"queued": 0, "full": True}

    # A WIDER WINDOW THAN THE ROOM, so there is something to choose between.
    # Taking the next N in list order is taking them in SCAN order, and scan
    # order follows the disk - the auto-queue learned this the expensive way,
    # with 864 jobs on two spindles and ten idle. Six times the room is enough
    # to find every disk represented without planning half the library.
    want = [fid for fid, l in _GAP_IDS if not lib or l == lib][:room * 6]
    if not want:
        set_gap_drain(False, "", reset=False)
        _log.log(f"subtitle rules: {lib or 'every library'} is done - "
                 f"{d['queued']} file(s) handed over in total", "ok")
        return {"queued": 0, "finished": True}

    def _rows(ids):
        qs = ",".join("?" * len(ids))
        with cursor() as cur:
            return [dict(r) for r in cur.execute(
                f"SELECT f.id, f.path, f.title, f.season, f.episode, f.library,"
                f"       f.size, f.pool_disk, p.json "
                f"  FROM files f JOIN file_probes p ON p.file_id = f.id "
                f" WHERE f.id IN ({qs}) AND f.state='done' "
                f"   AND f.id NOT IN (SELECT file_id FROM jobs "
                f"                    WHERE file_id IS NOT NULL "
                f"                      AND state IN ('queued','running'))", ids)]

    rows = await asyncio.to_thread(_rows, want)

    # PLAN FIRST, THEN DEAL. Everything in the window is asked of the planner
    # (a few hundred microseconds each), the ones that no longer need work are
    # dropped from the list, and the survivors are dealt round-robin across
    # pool disks by the same routine the auto-queue uses - so a batch of a
    # hundred lands on a hundred files spread over twelve spindles, and twelve
    # workers can all be reading at once instead of queueing on one.
    def _plan(rows_):
        keep, drop = [], set()
        for r in rows_:
            try:
                probe = json.loads(r["json"])
            except Exception:                                # noqa: BLE001
                drop.add(r["id"])
                continue
            if _sub_actions(r, probe, _rules):
                keep.append(r)
            else:
                drop.add(r["id"])        # put right since the check ran
        return keep, drop

    planned, dropped = await asyncio.to_thread(_plan, rows)
    try:
        from .autoqueue import _deal
        dealt = _deal(planned, room, key="id")
    except Exception:                                        # noqa: BLE001
        dealt = planned[:room]
    n = 0
    used: set = set(dropped)
    for r in dealt:
        used.add(r["id"])
        label = (r.get("title") or "") + (
            f" - {ep_label(r.get('season'), r.get('episode'))}"
            if r.get("season") is not None else "")
        try:
            if await jobs.enqueue(r["id"], r["path"], label.strip(" -"),
                                  source="subtitle rules changed"):
                n += 1
        except Exception:                                    # noqa: BLE001
            continue
    # Queued and no-longer-needed both leave the list. The rest of the window
    # - planned, still wanted, not dealt this round - stays, and is dealt next
    # tick, so widening the window costs nothing but the planning.
    if used:
        _GAP_IDS[:] = [(f, l) for f, l in _GAP_IDS if f not in used]
    if n:
        await jobs.start()
        total = d["queued"] + n
        try:
            kv_set("rulesgap.drain_queued", str(total))
        except Exception:                                    # noqa: BLE001
            pass
        disks = sorted({(r.get("pool_disk") or "?") for r in dealt[:n]})
        _log.log(f"subtitle rules: topped the queue up with {n} out-of-date "
                 f"file(s){f' from {lib}' if lib else ''} across "
                 f"{len(disks)} disk(s) - {total} handed over so far, "
                 f"{gap_left(lib)} still to go", "debug")
    return {"queued": n, "left": gap_left(lib)}


async def gap_watch() -> None:
    """Keep the queue fed while a drain is on. Idle and free when it is not."""
    import asyncio
    from . import schedules
    schedules.register(
        "rulesgap", "Subtitle rules drain", "Library", 60,
        what="In auto mode, tops the queue up with files that were built "
             "under older subtitle rules, a hundred at a time, dealt across "
             "disks. In manual mode it only keeps the count current.")
    await asyncio.sleep(90)
    while True:
        schedules.beat("rulesgap")
        try:
            # THE WALK RUNS ON ITS OWN CLOCK. It used to run only when the
            # page asked after the cache had aged out, so "next check" was
            # whenever somebody next looked. Now the count is kept current
            # whether or not the page is open, and the ETA on the card is
            # the real one.
            if (_RULES_GAP["d"] is None or time.time() >= gap_next_at()) \
                    and not _RULES_GAP["busy"] and not GAP_STATE.get("running"):
                rules_gap(force=True)
            from . import joblog as _jl
            with _jl.section("Subtitle rules drain"):
                await gap_tick()
        except Exception as e:                               # noqa: BLE001
            from . import joblog as _log
            _log.log(f"subtitle rules drain: {type(e).__name__}: {e}", "warn")
        await asyncio.sleep(30)


def rules_gap(force: bool = False) -> dict:
    """Cached, never on the request path - see _rules_gap_compute().

    `force` is the Check-now button. The cache exists so that opening the page
    is free, not to stop somebody asking again after they have changed a rule -
    and "it will refresh within five minutes" is not an answer to "did that
    setting do what I meant".
    """
    now = time.time()
    fresh = (not force and _RULES_GAP["d"] is not None
             and now - _RULES_GAP["at"] < _RULES_GAP_TTL)
    if not fresh and not _RULES_GAP["busy"]:
        _RULES_GAP["busy"] = True
        # RUNNING THE MOMENT IT IS DECIDED, not when the thread gets around to
        # it. The walk lists 35,000 ids before its first update, and a page
        # that polled inside that window saw running=false, concluded there was
        # nothing to watch and stopped polling - so pressing Check now did
        # nothing visible at all. The flag belongs to the decision, not to the
        # thread's progress through it.
        GAP_STATE.update(running=True, done=0, total=0, found=0,
                         started=time.time())
        import threading
        threading.Thread(target=_rules_gap_compute, name="subocr-rulesgap",
                         daemon=True).start()
    return _RULES_GAP["d"] or {"total": None, "by_library": {}}


REQUEUE_STATE: dict = {"running": False, "queued": 0, "total": 0,
                       "library": "", "at": 0.0, "phase": ""}


async def requeue_gap(library: str = "", limit: int = 0) -> dict:
    r"""Queue the files that no longer match the subtitle rules.

    One library, or all of them. The planner decides what each file needs when
    the job runs - this only puts them in front of it.

    IN THE BACKGROUND, ON PURPOSE. Anime Shows alone is 3,700 files; planning
    them and enqueueing them one at a time is minutes of work, and a request
    held open for minutes is a page that looks hung - which is exactly what
    Erik described the last time a queue button did its work inline ("the
    queueing was happening for about a min but I didn't see anything"). The
    endpoint returns the moment the pass starts and the card polls the count,
    so the number on screen moves while the queue fills.
    """
    import asyncio
    if REQUEUE_STATE["running"]:
        return {"ok": False, "already": True, **REQUEUE_STATE}
    REQUEUE_STATE.update(running=True, queued=0, total=0, library=library,
                         at=time.time(), phase="finding them")
    # AUTO WAITS, THE BUTTON DOES NOT. A person who pressed Requeue is watching
    # the row and wants the count; the sweep has nobody waiting and wants the
    # work done, so it takes the same path but awaits the result.
    if limit:
        return await _requeue_gap_run(library, limit)
    asyncio.create_task(_requeue_gap_run(library))
    return {"ok": True, "started": True, **REQUEUE_STATE}


async def _requeue_gap_run(library: str = "", limit: int = 0) -> dict:
    """The pass itself; see requeue_gap(). Updates REQUEUE_STATE as it goes."""
    from . import jobs, joblog as _log
    from .db import cursor
    import asyncio
    picked: list[dict] = []

    def _pick():
        with cursor() as cur:
            q = ("SELECT f.id, f.path, f.title, f.season, f.episode, f.library, "
                 "       f.size, p.json "
                 "  FROM files f JOIN file_probes p ON p.file_id = f.id "
                 " WHERE f.state='done' "
                 "   AND f.id NOT IN (SELECT file_id FROM jobs WHERE file_id "
                 "                    IS NOT NULL AND state IN ('queued','running'))")
            args: tuple = ()
            if library:
                q += " AND f.library = ?"
                args = (library,)
            return [dict(x) for x in cur.execute(q, args)]

    from . import rules as _rules

    # THE SAME QUESTION THE COUNT ASKED, ASKED AGAIN NOW. The list was made up
    # to five minutes ago and jobs have been finishing the whole time; asking
    # the planner once more per file is a few hundred microseconds and it is
    # what keeps the button from queueing work that is already done.
    def _plan_all(rows):
        out = []
        for r in rows:
            try:
                probe = json.loads(r["json"])
            except Exception:                                # noqa: BLE001
                continue
            if _sub_actions(r, probe, _rules):
                out.append(r)
        return out

    n = 0
    try:
        picked = await asyncio.to_thread(_plan_all,
                                         await asyncio.to_thread(_pick))
        if limit:
            picked = picked[:limit]
        REQUEUE_STATE.update(total=len(picked), phase="queueing")
        for r in picked:
            label = (r.get("title") or "") + (
                f" - {ep_label(r.get('season'), r.get('episode'))}"
                if r.get("season") is not None else "")
            try:
                if await jobs.enqueue(r["id"], r["path"], label.strip(" -"),
                                      source="subtitle rules changed"):
                    n += 1
                    REQUEUE_STATE["queued"] = n
            except Exception:                                # noqa: BLE001
                continue
            # THE QUEUE STARTS WHILE THE PASS IS STILL RUNNING. Waiting until
            # every last file is in means nothing appears under Transcoding
            # for the first two minutes, which reads as a button that did
            # nothing at all.
            if n == 1 or n % 250 == 0:
                try:
                    await jobs.start()
                except Exception:                            # noqa: BLE001
                    pass
        if n:
            await jobs.start()
        _RULES_GAP["at"] = 0.0
        _log.log(f"subtitle rules: queued {n} file(s) that did not match"
                 + (f" in {library}" if library else " across every library"),
                 "ok" if n else "info")
    finally:
        REQUEUE_STATE.update(running=False, phase="", queued=n,
                             total=len(picked))
    return {"ok": True, "queued": n, "considered": len(picked)}


def screen_for_typeset(pick: dict) -> dict:
    r"""Measure one candidate before it becomes an OCR job.

    THIS IS THE WHOLE POINT OF MEASURING EARLY. Without it a typeset file takes
    a slot in the OCR queue, extracts its track, discovers it is signs, and
    skips - so the panel showed OCR work that was never going to produce an
    SRT. Asking here means the queue only ever holds files that will convert,
    and the typeset ones go to the planner, which burns them.

    Bounded by the caller on purpose: the extract has to read the whole
    container to demux one track (~15s for a 2 GB episode, cold, and no
    parsing trick avoids the read - a seeked window was tried and changed a
    verdict, because signs cluster around title cards). At one batch per sweep
    that is minutes; across the library it would be a day of grinding, which is
    why this is not a backfill.

    Returns the pick annotated with `typeset_only`, meaning every track that
    would have been OCR'd is signs. Never raises - an unmeasurable file is
    simply one we know nothing new about, and it proceeds as before.
    """
    out = dict(pick, typeset_only=False, measured=0)
    fid, probe = pick.get("file_id"), pick.get("probe") or {}
    from . import joblog as _jl
    title = pick.get("title") or f"file {fid}"
    if pick.get("ep"):
        # WITHOUT THE EPISODE these lines are twelve identical "Fairy Tail"s
        # and there is no way to tell which one a verdict belongs to.
        title = f"{title} - {pick['ep']}"
    try:
        # has_shapes(), not typeset_rels(): an all-dialogue file has rows but
        # no typeset ones, and asking the wrong question re-reads it forever.
        if not has_shapes(fid):
            try:
                sz = os.path.getsize(pick["path"])
            except OSError:
                sz = 0
            _SCREEN.update(now=title, file_id=fid, started=time.time(),
                           frac=0.0, track=0, size=sz)
            t0 = time.time()
            try:
                out["measured"] = measure_file(fid, pick["path"], probe,
                                               SETTINGS.cache_dir)
            finally:
                _SCREEN.update(now="", file_id=0, last=time.time(),
                               frac=0.0, size=0)
            el = time.time() - t0
            _SCREEN["seen"] += 1
            _SCREEN["measured"] += out["measured"]
            if out["measured"]:
                # SAY THE NUMBERS, not just the verdict. "typeset" on its own
                # is unarguable-with; the share and the median are what let
                # someone look at a wrong call and see which way it was wrong.
                for rel, shp in shapes_for(fid).items():
                    _jl.log(
                        f"measured picture subtitles: {title} track {rel} - "
                        f"{shp['tall_share']:.0%} of cues taller than "
                        f"{TYPESET_TALL_FRAC:.0%} of frame "
                        f"(median {shp['median_h']:.0%}) -> "
                        + ("typeset signs" if shp["typeset"] else "dialogue")
                        + f" [{el:.1f}s]", "info")
            else:
                _jl.log(f"could not measure the picture subtitles on {title} "
                        f"- leaving it for the OCR to decide [{el:.1f}s]",
                        "warn")
        known = typeset_rels(fid)
        if not known:
            return out
        # select_targets() returns the tracks OCR would convert, each carrying
        # its subtitle-relative index. Typeset-only means there is nothing left
        # for the OCR to do once the signs are set aside.
        tg = select_targets(probe, pick.get("library")) or []
        out["typeset_only"] = bool(tg) and all(
            t.get("rel") in known for t in tg)
    except Exception:                                        # noqa: BLE001
        pass
    return out


def mode() -> str:
    """"manual" or "auto". Anything unrecognised is manual - never auto."""
    return "auto" if bool(_s("subocr_auto", True)) else "manual"


# Live state for the panel, so a run that takes minutes is watchable rather
# than a button that goes quiet.
SWEEP_STATE: dict = {"running": False, "done": 0, "total": 0, "queued": 0,
                     "signs": 0, "now": "", "at": 0.0, "source": ""}


async def run_sweep(source: str = "manual", limit: int | None = None,
                    queue: bool | None = None) -> dict:
    r"""Hand every convertible file to the queue.

    NO BATCH BY DEFAULT, WHICH IS A REVERSAL. This used to queue twenty per
    pass and wait six hours, on the reasoning that "slow and continuous beats
    all at once on a system whose whole point is not being noticed". The
    caution was right and the place was wrong: the QUEUE is what paces this.
    It runs a fixed number of workers, the gate stops it when someone is
    watching, and disk_wait_pct holds it back from the spindles. None of that
    cares whether the queue holds twenty items or two hundred and sixty-six.

    So the batch limited nothing except how fast the backlog cleared - twenty
    every six hours is eighty a day against a backlog that grows whenever new
    files land. It could lose ground indefinitely while every throttle that
    actually protects the machine sat idle.

    sweep_pick() already excludes anything queued or running, so handing it
    everything cannot double-queue. A limit is still honoured if one is asked
    for; it is simply not imposed by default.
    """
    import asyncio

    from . import joblog as _log, jobs, schedules

    if SWEEP_STATE["running"]:
        return {"ok": False, "error": "a sweep is already running"}
    cap = int(limit if limit is not None else _s("subocr_batch", 0) or 0)
    # MEASURING AND QUEUEING ARE TWO DECISIONS. A caller can ask for one
    # without the other; unasked, the setting decides, and the setting defaults
    # to the behaviour this has always had.
    want_queue = autoqueue() if queue is None else bool(queue)
    SWEEP_STATE.update(running=True, done=0, total=0, queued=0, signs=0,
                       now="", at=time.time(), source=source, phase="picking")
    n = signs = 0
    try:
        picked = await asyncio.to_thread(sweep_pick, cap if cap > 0 else 100000)
        SWEEP_STATE["total"] = len(picked)
        for p in picked:
            SWEEP_STATE["done"] += 1
            SWEEP_STATE["now"] = (p.get("title") or "")[:60]
            # WHICH HALF OF THE WORK THIS IS. The bar was labelled "queueing"
            # for the whole pass, including the minutes it spends MEASURING
            # before it queues anything - so Erik watched "queueing" run for a
            # minute, saw nothing reach Transcoding, and was right to wonder.
            # Nothing was being queued: it was reading files.
            SWEEP_STATE["phase"] = ("measuring" if not has_shapes(p["file_id"])
                                    else "queueing")
            try:
                # MEASURE BEFORE QUEUEING, not inside the job. A typeset file
                # that reaches the queue only gets there to find out it should
                # have been burned.
                p = await asyncio.to_thread(screen_for_typeset, p)
                if p.get("typeset_only"):
                    signs += 1
                    SWEEP_STATE["signs"] = signs
                    # QUEUE THE BURN, do not just predict it. This line used to
                    # say "the planner will burn them in instead" and stop -
                    # and the planner only sees a file when something sends it
                    # through the pipeline, which for a file already at state
                    # 'done' is never. Measured on Erik's library: twenty-four
                    # typeset files sat at "waiting for a burn to be planned"
                    # across every six-hour sweep, each one re-screened, set
                    # aside, and left - a bucket with no drain, refilled on
                    # schedule.
                    #
                    # The plan builder already does the right thing on its own:
                    # rules honours typeset_rels(), picks the measured track,
                    # sets burn_index and forces the encode. All it ever needed
                    # was a job. Skipped only when a transcode has ALREADY
                    # completed since the verdict - the same test the queue
                    # uses to call a file done - so this cannot re-burn.
                    try:
                        from .db import cursor as _cur
                        with _cur() as c:
                            burned = c.execute(
                                "SELECT 1 FROM jobs WHERE file_id=? AND "
                                "kind='transcode' AND state='done' LIMIT 1",
                                (p["file_id"],)).fetchone()
                        if not burned and want_queue:
                            j = await jobs.enqueue(
                                p["file_id"], p["path"], p["title"],
                                kind="transcode", priority=95, source=source)
                            if j:
                                n += 1
                                SWEEP_STATE["queued"] = n
                                _log.log(
                                    f"queueing a burn for {p['title']} - its "
                                    f"picture subtitles are typeset signs, so "
                                    f"the encode will paint them into the "
                                    f"video", "info")
                    except ValueError:
                        pass          # already queued or running - already fine
                    except Exception as e:                   # noqa: BLE001
                        _log.log(f"could not queue the burn for {p['title']}: "
                                 f"{type(e).__name__}: {e}", "warn")
                    continue
                # SAY WHO ASKED. enqueue() defaults source to "manual", so
                # every file this sweep queued was labelled as though a person
                # had clicked it - wrong in the queue's Source column, and
                # wrong under "clear all queued", where clearing the automatic
                # work would leave the sweep's own jobs behind as if they were
                # hand-picked.
                j = (await jobs.enqueue(p["file_id"], p["path"], p["title"],
                                        kind="sub_ocr", priority=90,
                                        source=source)) if want_queue else None
                if j:
                    n += 1
                    SWEEP_STATE["queued"] = n
            except Exception:                            # noqa: BLE001
                continue
        # ---- BURNS FIRST, MEASURING SECOND. The burn phase runs on what is
        # already known, so it belongs before the slow backfill above ever
        # did: with the order reversed, twenty-four ready burns sat behind
        # seven hours of measuring. Queue what is provable now; let the
        # backfill grow the provable set for the next sweep. ----
        #
        # sweep_pick() selects files that still need OCR, and a typeset file
        # whose OCR correctly skipped is not one of them - so the twenty-four
        # files stuck at "waiting for a burn to be planned" were invisible to
        # the loop above no matter how often it ran. The first attempt at this
        # fix queued burns inside that loop and cleared exactly none of them,
        # measured: the sweep picked 5 dialogue files and the backlog of 24
        # stayed 24.
        #
        # This asks the question directly: every measured typeset file with no
        # transcode done, queued or running, and no hold on it. That is the
        # same set _status_of() paints as "eligible", by the same tests, so
        # the panel's count and this queue drain together.
        try:
            from .db import cursor as _cur
            with _cur() as c:
                SWEEP_STATE["phase"] = "queueing burns"
                burnable = [dict(r) for r in c.execute(
                    "SELECT s.file_id, f.path, f.title, f.library "
                    "  FROM sub_shape s JOIN files f ON f.id = s.file_id "
                    " WHERE f.state NOT IN ('deleted','duplicate') "
                    " GROUP BY s.file_id HAVING MAX(s.typeset)=1")]
                for b in list(burnable):
                    fid = b["file_id"]
                    if not enabled_for(b.get("library")):
                        continue
                    busy_or_done = c.execute(
                        "SELECT 1 FROM jobs WHERE file_id=? AND ("
                        "  state IN ('queued','running') "
                        "  OR (kind='transcode' AND state='done')) LIMIT 1",
                        (fid,)).fetchone()
                    if busy_or_done:
                        continue
                    if cap > 0 and n >= cap:
                        break
                    try:
                        j = await jobs.enqueue(fid, b["path"],
                                               b.get("title") or "",
                                               kind="transcode", priority=95,
                                               source=source)
                        if j:
                            n += 1
                            signs += 1
                            SWEEP_STATE["queued"] = n
                            SWEEP_STATE["signs"] = signs
                    except ValueError:
                        continue     # raced into the queue - already fine
                    except Exception as e:                   # noqa: BLE001
                        _log.log(f"could not queue a burn for file {fid}: "
                                 f"{type(e).__name__}: {e}", "warn")
        except Exception as e:                               # noqa: BLE001
            _log.log(f"burn phase failed: {type(e).__name__}: {e}", "warn")

        # ---- MEASURE THE REJECTED, WHICH THE PICK ALSO NEVER SURFACES. ----
        #
        # A file whose OCR was rejected for content usually got rejected
        # BECAUSE its pictures are signs - which is precisely the file that
        # needs a burn. But sweep_pick() excludes rejected files (correctly:
        # re-running the OCR would reach the same verdict), so a rejected file
        # with no shape measurement can never acquire one, and without a
        # measurement the burn phase below cannot see it. The Conan set proved
        # it: rejected, verdicts lost, and invisible to every pass forever.
        #
        # So rejected files with picture subtitles and no measurement get
        # measured here - measured only, never queued for OCR. ~15s each, once
        # per file for the life of the file.
        try:
            from .db import cursor as _cur
            with _cur() as c:
                unmeasured = [dict(r) for r in c.execute(
                    "SELECT p.file_id, p.json, f.path, f.title, f.library, "
                    "       f.season, f.episode "
                    "  FROM file_probes p JOIN files f ON f.id = p.file_id "
                    " WHERE COALESCE(f.subocr_state,'')='rejected' "
                    "   AND f.state NOT IN ('deleted','duplicate') "
                    "   AND NOT EXISTS (SELECT 1 FROM sub_shape s "
                    "                    WHERE s.file_id = f.id)")]
            # BOUNDED PER SWEEP, measured before it was capped: 774 rejected
            # files carried no measurement, at ~38 seconds each - seven hours
            # in one pass, with the sweep buttons disabled throughout and the
            # burns queueing only at the end. Fifty a sweep is about half an
            # hour of background reading, and the burn phase above has already
            # queued everything measurable, so nothing waits on this backfill
            # except more backfill.
            measured_now = 0
            # A PHASE WITH NO NUMBERS IS A SPINNER. This ran with the sweep's
            # own done/total, which belong to the phase BEFORE it, so the bar
            # showed "0 files" and swept forever while real work happened -
            # the least informative thing a progress bar can do. It counts
            # itself now, against its own cap.
            todo = [r for r in unmeasured if enabled_for(r.get("library"))][:50]
            SWEEP_STATE.update(phase="re-measuring files the OCR rejected",
                               done=0, total=len(todo), now="")
            for r in todo:
                if measured_now >= 50:
                    break
                if not enabled_for(r.get("library")):
                    continue
                try:
                    d = json.loads(r["json"])
                except Exception:                            # noqa: BLE001
                    continue
                if not select_targets(d, r.get("library")):
                    continue
                SWEEP_STATE["now"] = (r.get("title") or "")[:60]
                pk = {"file_id": r["file_id"], "path": r["path"],
                      "title": r.get("title") or "", "probe": d,
                      "library": r.get("library"),
                      "ep": ep_label(r.get("season"), r.get("episode"))}
                await asyncio.to_thread(screen_for_typeset, pk)
                measured_now += 1
                SWEEP_STATE["done"] = measured_now
                if measured_now % 5 == 0:
                    _BACKLOG["at"] = 0.0         # keep the headline honest
        except Exception as e:                               # noqa: BLE001
            _log.log(f"rejected-measure phase failed: "
                     f"{type(e).__name__}: {e}", "warn")

        _SWEEP["last"] = time.time()
        _SWEEP["queued_total"] += n
        _BACKLOG["n"] = None                 # it just changed; do not serve it
        schedules.beat("subocr",
                       (f"queued {n} file(s)"
                        + (f", {signs} for burning" if signs else ""))
                       if (n or signs) else "nothing to convert")
        if n or signs:
            _log.log(f"subtitle OCR sweep queued {n} file(s)"
                     + (f" and set {signs} aside as typeset signs"
                        if signs else ""), "info")
        else:
            # A SWEEP THAT QUEUES NOTHING IS A RESULT, and it was silent -
            # which is how a minute of "queueing" with nothing appearing in
            # Transcoding became a mystery. It reads files first; when they all
            # turn out to be handled already, the honest report is that.
            _log.log(f"subtitle OCR sweep: read {SWEEP_STATE['total']} file(s) "
                     f"and queued nothing — everything measured is already "
                     f"converted or has no picture subtitle left", "info")
    finally:
        SWEEP_STATE["running"] = False
        SWEEP_STATE["now"] = ""
        SWEEP_STATE["phase"] = ""
    return {"ok": True, "queued": n, "signs": signs,
            "considered": SWEEP_STATE["total"]}


async def watch() -> None:
    """Queue OCR work on a schedule, like every other recurring job.

    QUEUES, never converts inline: the jobs system owns pacing, the gate owns
    viewers, and an OCR pass through it behaves exactly like one queued by
    hand. The batch is deliberately modest per pass - this rewrites library
    files, and 'slow and continuous' beats 'all 2,335 at once' on a system
    whose whole point is not being noticed.
    """
    import asyncio

    from . import schedules
    schedules.register(
        "subocr", "Subtitle OCR", "Library",
        max(1, int(_s("subocr_every_h", 6))) * 3600,
        what="Converts image subtitles (PGS) to embedded SRT by OCR, a batch "
             "at a time, so Plex can hand clients text instead of burning "
             "pictures into the video. Which tracks qualify - dialogue, SDH, "
             "signs & songs - is set per library on the Subtitle OCR page.")
    # Warm the per-library track counts while nobody is waiting, so the
    # Subtitles page opens instantly instead of paying for the walk itself.
    await asyncio.sleep(45)
    try:
        await asyncio.to_thread(library_track_kinds, True)
    except Exception:                                    # noqa: BLE001
        pass
    await asyncio.sleep(195)             # let the first scan settle
    while True:
        try:
            if mode() == "auto":
                every = max(1, int(_s("subocr_every_h", 6))) * 3600
                if time.time() - _SWEEP["last"] >= every:
                    await run_sweep(source="auto")
            # The out-of-date check rides the same ten-minute loop. It costs
            # nothing when the answer is zero or the switch is manual, and the
            # count it reads is the cached one - this never starts the walk.
            await gap_auto()
        except Exception as e:                           # noqa: BLE001
            joblog_mod = None
            try:
                from . import joblog as joblog_mod
                joblog_mod.log(f"subtitle OCR sweep: {type(e).__name__}: {e}",
                               "warn")
            except Exception:                            # noqa: BLE001
                pass
        await asyncio.sleep(600)
