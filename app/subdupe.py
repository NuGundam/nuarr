r"""nuarr - one subtitle track per language and kind, and no more.

WHY THIS EXISTS, SAID PLAINLY: nuarr put the extra tracks there.

The sidecar sweep rewrites a file to take a subtitle in, and for a long time
it did not re-read the file afterwards. Every guard that stops a SECOND copy
of a language going in reads the stored probe, so the record went on saying
"no English inside" after English had gone in - and a release that ships three
English sidecars (.en.ass, .1.en.ass, .2.en.ass, which sxales does) got one
per pass. Three passes, three identical tracks. Measured across the library
when it was found: 376 files, 407 extra tracks, 189 of them Detective Conan.

That hole is closed at the source. This is the repair, and it is also the
thing to have anyway - a file can arrive with two identical tracks without any
help from nuarr.

WHAT IT WILL AND WILL NOT REMOVE

A track is removed only when another of the SAME LANGUAGE AND THE SAME KIND is
still in the file afterwards. Kind is the same four-way distinction the rest of
the subtitle code uses - full, forced, SDH, marker - so an SDH track beside a
full one is not a duplicate of it, a signs track is not a duplicate of
dialogue, and the blank marker that says "the words are painted on" is never
mistaken for a subtitle. That is what keeps this away from the eighteen
thousand files whose probe shows eng twice because the release shipped a full
track and an SDH track.

It does not touch a language the library does not want. Removing those is a
different decision with different consequences - it deletes something that
came in the release - and it belongs to the rules, not here.

WHICH COPY SURVIVES. The one with the most lines in it. Two tracks that look
identical in the header are not necessarily identical inside: one can be
truncated, or empty, or a different sub. Keeping whichever came first is the
cheap answer and it is wrong exactly when it matters most, so every candidate
is extracted and its events counted before anything is dropped. On a tie, the
first one wins, because then it genuinely does not matter.

AND NOTHING IS DROPPED WITHOUT READING THE FILE BACK. The rebuilt copy must
carry one of every language and kind the original had before it replaces
anything - a rewrite that lost a track is a rewrite that gets thrown away.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import tempfile
import time

from . import joblog
from .config import NO_WINDOW, SETTINGS, hidden_si
from .db import cursor

from .subembed import (_lang_key, _live_sub_tracks, _mkvmerge, _size,
                       have_mkvmerge)

KEY = "subdupe"
TITLE = "Duplicate subtitle tracks"

# Never look at a file that is still being written.
SETTLE_S = 600.0


def _groups(tracks: list) -> dict:
    """{(language, kind, format): [tracks]} - more than one is the work.

    FORMAT IS PART OF THE IDENTITY. A picture track and a text track of the
    same language and kind are the same WORDS, not the same TRACK: one can be
    searched, restyled and resized by the player and the other is bitmaps it
    has to paint. Releases that ship both (a fansub ASS beside the disc's
    official PGS) are shipping two usable things, and nuarr itself makes that
    pair on purpose - subtitle OCR reads the pictures into text and leaves the
    original in place, demoted. Grouping them together meant weighing 577 ASS
    lines against a .sup nothing had read, which is not a comparison; it is
    two numbers in different units, and the loser was deleted.
    """
    out: dict = {}
    for t in tracks:
        out.setdefault((t["lang"], t["class"], t.get("fmt") or "text"),
                       []).append(t)
    return {k: v for k, v in out.items() if len(v) > 1}


def _probe_groups(file_id: int) -> dict:
    """The same question asked of the STORED probe, which is cheap enough to
    ask of forty thousand files. Only ever used to decide what is worth
    opening; the decision itself is taken against the file."""
    try:
        with cursor() as cur:
            r = cur.execute("SELECT json FROM file_probes WHERE file_id=?",
                            (int(file_id),)).fetchone()
        if not r:
            return {}
        from .subembed import _fmt_of, _track_class
        seen: dict = {}
        for s in (json.loads(r["json"]).get("streams") or []):
            if s.get("codec_type") != "subtitle":
                continue
            tags = s.get("tags") or {}
            disp = s.get("disposition") or {}
            k = (_lang_key(tags.get("language") or "und"),
                 _track_class(tags.get("title") or "",
                              bool(disp.get("forced"))),
                 _fmt_of(s.get("codec_name") or ""))
            seen[k] = seen.get(k, 0) + 1
        return {k: v for k, v in seen.items() if v > 1}
    except Exception:                                            # noqa: BLE001
        return {}


# TWENTY SECONDS IS NOT A PAGE LOAD.
#
# The walk is cheap per file and there are forty thousand of them, so the
# first honest measurement of this was 20.7s - fine for a sweep that runs on
# its own clock and hopeless for a panel that asks on every page open. Same
# answer as the sidecar walk: compute it once, keep it, and let the runner's
# own pass refresh it for free.
_LIST: dict = {"at": 0.0, "rows": None, "running": False}
_LIST_TTL = 600.0


def cached(force: bool = False) -> list[dict]:
    """The candidate list, computed at most once every ten minutes."""
    now = time.time()
    if (not force and _LIST["rows"] is not None
            and now - _LIST["at"] < _LIST_TTL):
        return _LIST["rows"]
    if _LIST["running"]:
        return _LIST["rows"] or []
    _LIST["running"] = True
    try:
        rows = candidates(100000)
        _LIST.update(at=time.time(), rows=rows)
    except Exception:                                            # noqa: BLE001
        pass
    finally:
        _LIST["running"] = False
    return _LIST["rows"] or []


def candidates(limit: int = 100000) -> list[dict]:
    r"""Files whose stored probe shows two subtitle tracks of the same kind.

    THE CHEAP FILTER FIRST. sub_langs is a comma list on the row, so a
    repeated language is a string test rather than a JSON parse - and a file
    without one cannot possibly have a duplicate. Only the survivors are
    parsed, and only the ones that still look duplicated are opened.
    """
    cutoff = time.time() - SETTLE_S
    rows = []
    try:
        with cursor() as cur:
            rows = [dict(r) for r in cur.execute(
                "SELECT id, path, library, pool_disk, sub_langs FROM files "
                " WHERE state NOT IN ('deleted','duplicate') "
                "   AND COALESCE(path,'') != '' "
                "   AND COALESCE(sub_langs,'') LIKE '%,%' "
                "   AND COALESCE(mtime,0) < ? "
                " ORDER BY id", (cutoff,))]
    except Exception:                                            # noqa: BLE001
        return []
    out = []
    for r in rows:
        if len(out) >= limit:
            break
        langs = [x for x in (r.get("sub_langs") or "").split(",") if x.strip()]
        if len(langs) == len(set(langs)):
            continue                       # no language twice: nothing to do
        g = _probe_groups(int(r["id"]))
        if not g:
            continue                       # twice, but as different kinds
        out.append({"file_id": int(r["id"]), "path": r["path"],
                    "library": r.get("library") or "",
                    "pool_disk": r.get("pool_disk") or "",
                    "kinds": [f"{k[0]} {k[1]}"
                              + (" (picture)" if len(k) > 2 and k[2] == "picture"
                                 else "") for k in g]})
    # AND ANY FILE WITH A TRACK ALREADY KNOWN TO BE EMPTY. The subtitle-title
    # check reads events off tracks it is suspicious of and writes the count
    # down; a zero there is a track nobody has to open a file to doubt. There
    # are none today, which is the best possible reason to have the query
    # ready rather than to wait until there are.
    try:
        seen = {r["file_id"] for r in out} if False else {x["file_id"] for x in out}
        with cursor() as cur:
            for r in cur.execute(
                    "SELECT s.file_id, f.path, f.library, f.pool_disk "
                    "  FROM subtitle_shape s JOIN files f ON f.id = s.file_id "
                    " WHERE COALESCE(s.events, -1) = 0 "
                    "   AND f.state NOT IN ('deleted','duplicate') "
                    " GROUP BY s.file_id"):
                if int(r["file_id"]) in seen or len(out) >= limit:
                    continue
                out.append({"file_id": int(r["file_id"]), "path": r["path"],
                            "library": r["library"] or "",
                            "pool_disk": r["pool_disk"] or "",
                            "kinds": ["an empty track"]})
    except Exception:                                            # noqa: BLE001
        pass
    try:                            # waiting on you - see jobs.held_for_person
        from .jobs import held_files
        held = held_files()
        out = [x for x in out if int(x["file_id"]) not in held]
    except Exception:                                            # noqa: BLE001
        pass
    return out


_PROG_RE = re.compile(r"(?:#GUI#progress\s+|Progress:\s*)(\d{1,3})\s*%")


def _picture_events(out: str, d: str) -> int:
    r"""Display sets in an extracted picture subtitle, or -1 if unreadable.

    A .sup IS READABLE, JUST NOT AS TEXT. The text counter opens the extract
    and looks for "Dialogue:" and "-->", finds neither in a stack of bitmaps,
    and returns 0 - which every caller here reads as "there is nothing in this
    track", the one verdict that deletes it. A PGS stream is a sequence of
    segments, each "PG" then nine bytes of header then a size, and every
    display set opens with a presentation composition segment (type 0x16);
    counting those gives the same figure MediaInfo prints as "count of
    elements". VobSub extracts as an .idx of timestamps beside the .sub, so
    the timestamps are the count. Anything else returns -1, which means
    unreadable rather than empty and never removes anything.
    """
    import glob as _g
    try:
        with open(out, "rb") as fh:
            head = fh.read(2)
            if head == b"PG":
                fh.seek(0)
                data = fh.read()
                n, i, L = 0, 0, len(data)
                while i + 13 <= L:
                    if data[i:i + 2] != b"PG":
                        return n if n else -1        # desynced: trust nothing
                    if data[i + 10] == 0x16:         # presentation composition
                        n += 1
                    i += 13 + int.from_bytes(data[i + 11:i + 13], "big")
                return n
    except OSError:
        return -1
    # VobSub and friends: whatever else landed in the directory.
    try:
        for f in _g.glob(os.path.join(d, "*")):
            if os.path.getsize(f) > 4 * 2**20:
                continue                              # that is the bitmap half
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
            n = len(re.findall(r"^timestamp:", txt, re.M))
            if n:
                return n
    except OSError:
        pass
    return -1


def _events(path: str, track_id: int, on_pid=None, on_pct=None,
            picture: bool = False) -> int:
    """How many subtitle events this track actually carries.

    EXTRACTED AND COUNTED, NOT ESTIMATED. Two tracks with the same language
    and the same title can be a full subtitle and a truncated one, and the
    whole point of choosing is to keep the one with something in it.

    AND WHOEVER IS COUNTING BYTES GETS THE PID. Weighing three tracks of a
    5 GB file means mkvextract reading the whole container three times, which
    on this library was measured at over two minutes - longer than the remux
    that follows it. Without the pid the card showed that time passing with a
    read rate of zero, which reads as a hang rather than as the slowest part
    of the job.
    """
    d = tempfile.mkdtemp(prefix="nuarr-dupe-")
    out = os.path.join(d, f"t{track_id}.sub")
    try:
        exe = os.path.join(os.path.dirname(_mkvmerge()), "mkvextract.exe")
        if not os.path.exists(exe):
            exe = "mkvextract"
        # AND ITS PROGRESS, LINE BY LINE. --gui-mode makes mkvextract print
        # "#GUI#progress 37%" on a line of its own as it walks the container,
        # exactly as mkvmerge does for the rewrite that follows. Without it the
        # card sat on "counting the lines in track 1 of 2" for over a minute
        # with a bar that did not move - which, at very low I/O behind a
        # viewer, is the slowest part of the whole job and the part most worth
        # seeing move.
        p = subprocess.Popen([exe, "--gui-mode", path, "tracks",
                              f"{track_id}:{out}"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, encoding="utf-8", errors="replace",
                             creationflags=NO_WINDOW, startupinfo=hidden_si())
        if on_pid is not None:
            try:
                on_pid(p.pid)
            except Exception:                                    # noqa: BLE001
                pass
        t_end = time.time() + 600
        try:
            for line in (p.stdout or []):
                if time.time() > t_end:
                    raise subprocess.TimeoutExpired(exe, 600)
                m = _PROG_RE.search(line)
                if m and on_pct is not None:
                    try:
                        on_pct(float(m.group(1)))
                    except Exception:                            # noqa: BLE001
                        pass
            p.wait(timeout=max(1.0, t_end - time.time()))
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
            return -1
        if not os.path.exists(out):
            return -1
        if picture:
            return _picture_events(out, d)
        txt = ""
        with open(out, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        n = len(re.findall(r"^Dialogue:", txt, re.M))
        if not n:
            # SRT and friends: a cue is a line of two timestamps.
            n = len(re.findall(r"-->", txt))
        return n
    except Exception:                                            # noqa: BLE001
        return -1
    finally:
        try:
            for f in os.listdir(d):
                os.remove(os.path.join(d, f))
            os.rmdir(d)
        except Exception:                                        # noqa: BLE001
            pass


def _remember(file_id: int, size: int, ordinal: int, events: int) -> None:
    r"""Keep a count somebody paid for, so nobody pays for it twice.

    Counting a track means mkvextract walking the whole container - over two
    minutes on a 5 GB file here, longer than the remux it precedes. The number
    was used to pick a survivor and then dropped, so the next system to want
    it opened the file again.

    subtitle_shape is where counts already live: subscan._tracks_of reads it
    into sub_facts.tracks[].events, which every other reader consults. So this
    writes there rather than inventing a second store.

    ONE-BASED, like everything else in that column - subtitletitle increments
    before storing so the same number addresses mkvpropedit's s1/s2. Getting
    this wrong would land every count on the neighbouring track.

    SIZE IS THE FILES-TABLE SIZE, because that is what _tracks_of compares
    against when deciding whether a stored count still describes the file. A
    count is then invalidated by exactly the thing that should invalidate it:
    nuarr's own remux changing the row.
    """
    if events is None or int(events) < 0:
        return                      # unreadable is not a measurement
    try:
        from . import subtitletitle as _stt
        _stt._inspect_init()
        with cursor() as cur:
            cur.execute(
                "INSERT INTO subtitle_shape(file_id,track,size,at,events) "
                "VALUES(?,?,?,?,?) "
                "ON CONFLICT(file_id,track) DO UPDATE SET "
                "  size=excluded.size, at=excluded.at, events=excluded.events",
                (int(file_id), int(ordinal) + 1, int(size or 0), time.time(),
                 int(events)))
    except Exception:                                            # noqa: BLE001
        # A count that cannot be filed is still a count that was used; the
        # plan it fed is unaffected.
        pass


def plan_one(file_id: int) -> dict:
    """Which tracks would go, and which would stay. Reads only."""
    with cursor() as cur:
        r = cur.execute("SELECT path, size FROM files WHERE id=?",
                        (int(file_id),)).fetchone()
    path = (r["path"] if r else "") or ""
    fsize = int((r["size"] if r else 0) or 0)
    if not path or not os.path.exists(path):
        return {"ok": False, "why": "the file is not on disk"}
    live = _live_sub_tracks(path)
    g = _groups(live)
    drop, keep = [], []
    # AN EMPTY TRACK IS NOT A SUBTITLE, AND IT GOES WHETHER OR NOT IT IS A
    # DUPLICATE.
    #
    # Same rule the sidecar sweep learned about empty .ass files: there is
    # nothing in it to weigh, nothing to lose by removing it, and leaving it
    # means Plex offering a subtitle that displays nothing. The counting is
    # already being done for the duplicate groups; doing it for the rest of
    # the tracks in a file that is open anyway is a handful of small
    # extractions.
    #
    # EXCEPT THE MARKER, WHICH IS EMPTY ON PURPOSE. The hardsub check writes a
    # blank English track titled "English (burned into the picture)" carrying
    # one empty cue, and its whole job is to tell Bazarr and Plex there is
    # nothing to fetch. Removing it as "empty" would undo that and invite the
    # next pass to fetch a subtitle for words already painted on the screen.
    dup_ids = {t["id"] for ts in g.values() for t in ts}
    for t in live:
        if t["id"] in dup_ids or t["class"] == "marker":
            continue
        n = _events(path, t["id"], picture=(t.get("fmt") == "picture"))
        _remember(int(file_id), fsize, int(t.get("ord") or 0), n)
        if n == 0:
            drop.append({**t, "events": 0,
                         "lang_kind": f"{t['lang']} {t['class']}",
                         "why": "there is nothing in this track - no lines "
                                "at all"})
        elif n > 0:
            keep.append({**t, "events": n,
                         "lang_kind": f"{t['lang']} {t['class']}"
                                      + (" picture" if t.get("fmt") == "picture"
                                         else "")})
    if not g:
        if not drop:
            return {"ok": True, "path": path, "drop": [], "keep": keep,
                    "why": "no two tracks of the same language and kind, and "
                           "nothing empty"}
        return {"ok": True, "path": path, "drop": drop, "keep": keep}
    for (lang, cls, fmt), tracks in sorted(g.items()):
        counts = [(_events(path, t["id"],
                           picture=(t.get("fmt") == "picture")), t)
                  for t in tracks]
        # Every one of these cost a walk of the container. File them all, not
        # just the survivor's - the losers are about to be deleted, but until
        # the remux actually happens they are still tracks somebody may ask
        # about, and a re-plan would otherwise count them again.
        for _n, _t in counts:
            _remember(int(file_id), fsize, int(_t.get("ord") or 0), _n)
        # Most lines wins; a tie or an unreadable count keeps the first.
        counts.sort(key=lambda ct: (-(ct[0] if ct[0] >= 0 else -1),
                                    ct[1]["ord"]))
        what = f"{lang} {cls}" + (" picture" if fmt == "picture" else "")
        keep.append({**counts[0][1], "events": counts[0][0],
                     "lang_kind": what})
        for n, t in counts[1:]:
            drop.append({**t, "events": n, "lang_kind": what,
                         "why": f"a second {cls} {lang} "
                                f"{'picture ' if fmt == 'picture' else ''}"
                                f"track; keeping the one with "
                                f"{counts[0][0]} lines"})
    return {"ok": True, "path": path, "drop": drop, "keep": keep}


def fix_one(file_id: int, report=None) -> dict:
    r"""Rewrite the file without its duplicate tracks. One remux, verified.

    THE SAME DISCIPLINE THE SIDECAR SWEEP USES, for the same reasons: the
    working copy goes to the cache rather than beside the source, the rebuilt
    file is READ BACK before it replaces anything, and the probe is refreshed
    afterwards - because not refreshing it is the whole reason this module has
    any work to do.
    """
    from . import fileops, idle
    from .subembed import _run_reporting
    p = plan_one(int(file_id))
    if not p.get("ok"):
        return p
    drop, path = p.get("drop") or [], p["path"]
    if not drop:
        return {"ok": True, "removed": 0, "why": p.get("why") or "nothing to do"}
    if os.path.splitext(path)[1].lower() != ".mkv":
        return {"ok": False, "why": "only Matroska tracks can be removed this way"}
    if not have_mkvmerge():
        return {"ok": False, "why": "mkvmerge is not installed"}
    if fileops.is_locked(path):
        return {"ok": False, "why": "the file is in use"}
    ok_room, why_room = fileops.cache_room(_size(path))
    if not ok_room:
        return {"ok": False, "why": why_room}
    work = getattr(report, "task", None)
    mine = work is None
    if mine:
        work = idle.claim("Duplicate subtitles", os.path.basename(path),
                          now=os.path.basename(path), note="removing a copy")
    claim = fileops.cache_reserve(_size(path))
    claim.__enter__()
    tmp = fileops.cache_temp(".mkv", "dupe")
    try:
        ids = ",".join(str(t["id"]) for t in drop)
        cmd = [_mkvmerge(), "-o", tmp, "--subtitle-tracks", "!" + ids, path]
        try:
            r = _run_reporting(cmd, report,
                               on_pid=(work.set_pid if work is not None else None))
        except Exception as e:                                   # noqa: BLE001
            fileops._quiet_remove(tmp)
            return {"ok": False, "why": f"{type(e).__name__}: {e}"}
        if r.returncode >= 2 or not os.path.exists(tmp):
            fileops._quiet_remove(tmp)
            return {"ok": False,
                    "why": (r.stderr or r.stdout or "mkvmerge failed").strip()[:300]}
        # READ IT BACK. Every language and kind that was in the original has to
        # still be there, exactly once. A rebuild that lost a subtitle is a
        # rebuild that gets deleted rather than committed.
        after = _groups(_live_sub_tracks(tmp))
        got = {(t["lang"], t["class"]) for t in _live_sub_tracks(tmp)}
        want = {(t["lang"], t["class"]) for t in (p.get("keep") or [])}
        if after or not want <= got:
            fileops._quiet_remove(tmp)
            lost = ", ".join(f"{l} {c}" for l, c in sorted(want - got))
            return {"ok": False,
                    "why": (f"the rebuilt file is missing {lost}"
                            if lost else
                            "the rebuilt file still has duplicates")}
        from .jobs import outside_commit as _oc
        res = fileops.safe_replace(path, tmp, **_oc(path, "subdupe"))
        fileops._quiet_remove(tmp)      # finished with, succeed or fail
        if not getattr(res, "ok", False):
            return {"ok": False,
                    "why": f"could not put it in place: {(getattr(res, 'detail', '') or getattr(res, 'why', ''))}"}
        # AND THE RECORD IS REFRESHED, which is the lesson that created this
        # module in the first place.
        try:
            from . import jobs as _jobs
            from .subembed import _plain
            _r = _plain([_jobs._ffprobe_exe(), "-v", "quiet", "-print_format",
                         "json", "-show_streams", "-show_format", path], 180)
            _d = json.loads(_r[1] or "{}")
            if _d.get("streams"):
                _jobs.cache_probe(int(file_id), _d)
            else:
                raise ValueError("ffprobe said nothing")
        except Exception:                                        # noqa: BLE001
            try:
                with cursor() as cur:
                    cur.execute("DELETE FROM file_probes WHERE file_id=?",
                                (int(file_id),))
            except Exception:                                    # noqa: BLE001
                pass
        try:
            with cursor() as cur:
                cur.execute("UPDATE files SET size=?, mtime=?, updated_at=? "
                            " WHERE id=?",
                            (_size(path), os.path.getmtime(path), time.time(),
                             int(file_id)))
        except Exception:                                        # noqa: BLE001
            pass
        _note(int(file_id), path, drop)
        # OUT OF THE SHARED LIST IMMEDIATELY, so the count on the panel falls
        # as the work happens rather than at the next walk.
        try:
            rows = _LIST.get("rows")
            if rows:
                _LIST["rows"] = [r for r in rows
                                 if int(r.get("file_id") or 0) != int(file_id)]
        except Exception:                                        # noqa: BLE001
            pass
        joblog.log(f"removed {len(drop)} duplicate subtitle track(s) from "
                   f"{os.path.basename(path)} - "
                   + "; ".join(t["why"] for t in drop), "info",
                   system="duplicate subtitles")
        try:
            from . import notify
            notify.file_changed([int(file_id)], "duplicate subtitle tracks "
                                                "removed", system="subdupe")
        except Exception:                                        # noqa: BLE001
            pass
        return {"ok": True, "removed": len(drop), "path": path}
    finally:
        if mine and work is not None:
            work.close()
        claim.__exit__(None, None, None)


def _note(file_id: int, path: str, drop: list) -> None:
    """A line per removal, so this is answerable after the fact."""
    try:
        with cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS subdupe_log(
                    id      INTEGER PRIMARY KEY AUTOINCREMENT,
                    at      REAL NOT NULL,
                    file_id INTEGER,
                    path    TEXT,
                    detail  TEXT)""")
            for t in drop:
                cur.execute(
                    "INSERT INTO subdupe_log(at,file_id,path,detail) "
                    "VALUES(?,?,?,?)",
                    (time.time(), int(file_id or 0), path,
                     f"{t['lang_kind']} track {t['ord'] + 1} "
                     f"({t.get('events', -1)} lines) removed; "
                     f"{t.get('why') or ''}"[:400]))
    except Exception:                                            # noqa: BLE001
        pass


def stats() -> dict:
    out = {"files": 0, "removed": 0, "last_run": 0.0}
    try:
        with cursor() as cur:
            r = cur.execute("SELECT COUNT(*) n, COUNT(DISTINCT file_id) f, "
                            "       MAX(at) a FROM subdupe_log").fetchone()
            out["removed"] = int((r["n"] if r else 0) or 0)
            out["files"] = int((r["f"] if r else 0) or 0)
            out["last_run"] = float((r["a"] if r else 0) or 0)
    except Exception:                                            # noqa: BLE001
        pass
    try:
        from . import idle
        out = idle.merge_stats(KEY, out)
    except Exception:                                            # noqa: BLE001
        pass
    return out


# ------------------------------------------------------------ the runner ----
ENABLED_KEY = "subdupe.enabled"


def enabled() -> bool:
    r"""Off until somebody turns it on, and that is not timidity.

    Everything else nuarr does in the background either adds something or
    moves something; this is the only sweep that takes a track OUT of a file
    that had it. The repair it exists for is real and measured, but a person
    should decide to run it rather than discover it has run - especially since
    two tracks that look identical in the header can differ inside, which is
    exactly what City Hunter turned out to be: 398 lines, 397, and 360.
    """
    try:
        from . import gate
        return gate.get_toggle(ENABLED_KEY)
    except Exception:                                            # noqa: BLE001
        return False


def _pending() -> list:
    if not enabled():
        return []
    try:
        # The runner's walk IS the panel's walk - see subembed.walk_now for
        # the same arrangement and the same reason.
        return cached(force=True)
    except Exception:                                            # noqa: BLE001
        return []


def _do_one(p: dict, report=None) -> dict:
    return fix_one(int(p["file_id"]), report=report)


async def watch() -> None:
    """Work through the duplicates for as long as the box can spare it."""
    from . import idle
    await asyncio.sleep(360)
    await idle.run(KEY, TITLE, _pending, _do_one,
                   label=lambda p: os.path.basename(p.get("path") or "")[:120],
                   disk_of=lambda p: p.get("pool_disk") or "",
                   note_of=lambda p: "removing a duplicate subtitle",
                   system_name="Duplicate subtitles",
                   # PRIORITY ONE. What is already in the file is settled
                   # before anything else is allowed to add to it.
                   rank=10,
                   goto="/settings#lang")
