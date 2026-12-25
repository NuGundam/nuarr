r"""Reject the release behind a bad file and ask the arr for another one.

WHY THIS IS DELIBERATELY HARD TO REACH
--------------------------------------
Re-downloading is the right fix for exactly one kind of error: the file's
contents are bad. It is the wrong fix, and a destructive one, for every other
kind - and nuarr's own history says the wrong kind is overwhelmingly what
happens. Every failure in 46,446 jobs, at the time this was written:

    blocked   15x   path is 268 chars, over the 255 limit
    failed     1x   ffprobe returned nothing

The 15 are a NAMING problem. The path comes from the naming format applied to
series metadata, not from the release, so a replacement lands at the same
268-character path and blocks again - having deleted a perfectly good file and
spent an indexer call to do it. A button that offered itself there would be a
loop that destroys media once per pass.

So classification fails CLOSED. Only reasons that positively implicate the
file's contents return "content"; anything unrecognised returns "unknown" and
is refused. A new error string nobody has seen before must never arrive with a
delete button already attached to it.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import PureWindowsPath

from .arr import shared_client
from .config import SETTINGS
from .db import cursor
from . import joblog

# Reasons where the bytes on disk are the problem. Re-downloading can help.
_CONTENT = [
    (r"ffprobe returned nothing", "ffprobe could not read the file at all"),
    (r"invalid data found", "the decoder rejected the stream"),
    (r"moov atom not found", "the file is missing its index and is truncated"),
    (r"unexpected end of file|truncat", "the file ends early"),
    (r"corrupt|damaged", "the stream is corrupt"),
    (r"no such stream|no video stream|missing video", "the expected video stream is absent"),
    (r"decode(r)? (error|failed)", "decoding failed"),
    (r"non-monotonous dts|invalid timestamp", "the timestamps are broken"),
]

# MOMENTARY FAULTS. Nothing is wrong with the file, the library or the rules -
# something was busy for a second. These are the ones worth RETRYING rather
# than reporting, and they are checked before everything else.
#
# "database is locked" is why this category exists. It is SQLite saying two
# writers collided; it says nothing about the media file at all. The policy
# list below matches the bare word "locked", so it was being read as "the file
# is locked or unreadable - free it and requeue" - a diagnosis about the wrong
# object entirely, offering a remedy that could not work. One such error sat in
# the Errors tile for 24 days waiting for a human to free a file that was never
# held.
_TRANSIENT = [
    (r"database is locked|database table is locked|database is busy",
     "the database was busy for a moment - nothing is wrong with the file"),
    # A full cache is a condition of the MACHINE, not the file, and it
    # clears by itself: finishing jobs release their working copies and
    # the housekeeping sweep removes anything left behind. Sixty-one
    # files sat in Errors with "refusing to guess" for exactly this.
    (r"free on the cache", "the cache was full - it is swept and the "
                           "file retried once there is room"),
    (r"\bdisk i/?o error\b", "a disk read faltered"),
    (r"gpu encoder faulted|failed locking bitstream",
     "the GPU encoder faulted for a moment - nothing is wrong with the file"),
    (r"temporarily unavailable|resource busy|try again",
     "something was busy for a moment"),
    (r"the network (path|name) .*not found|network path was not found|"
     r"semaphore timeout|the specified network name is no longer available",
     "the share dropped for a moment"),
]

# Reasons where the file is fine and a replacement provably cannot help. These
# are listed explicitly rather than left to the default so the UI can say what
# WOULD fix them instead of just refusing.
_POLICY = [
    (r"path is \d+ chars|too long", "shorten the naming format in Profilarr - "
                                    "a replacement lands at the same path"),
    # "locked" is qualified now: a FILE lock, not any sentence containing the
    # word. See _TRANSIENT above for the one that taught this lesson - but
    # note the first alternative here, because tightening this pattern the
    # obvious way dropped Windows' OWN wording for a file lock ("cannot access
    # the file because it is being used by another process"), which does not
    # contain "locked" at all and had been landing on "permission" by luck.
    (r"being used by another process|cannot access the file|"
     r"permission|access is denied|sharing violation|"
     r"file is (currently )?(in use|locked)|\block(ed)? by another",
     "the file is locked or unreadable - free it and requeue"),
    (r"disk full|no space", "free space on the destination and requeue"),
    (r"collision|already exists", "resolve the destination collision and requeue"),
    (r"cancelled|canceled|shutting down", "just requeue it"),
    (r"no work needed|skipped", "nothing was wrong with it"),
]


# NOT A VIDEO FILE AT ALL. A disc image, an archive, an installer - the arr
# imported it because the release said it was a movie, and no amount of
# retrying will make ffmpeg read a .iso. The error text is useless here
# ("ffmpeg exited 4294967262"), so the extension is what classifies it, and
# it is checked before every other list: nothing in the reason can make a
# disc image fine.
NOT_MEDIA = {
    ".iso", ".img", ".bin", ".cue", ".nrg", ".mdf", ".mds", ".dmg",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz",
    ".exe", ".msi", ".apk", ".dll", ".lnk", ".url", ".html", ".htm",
    ".txt", ".nfo", ".srr", ".sfv", ".par2", ".torrent",
}


def not_media(path: str | None) -> str | None:
    """The reason a path is not a playable video, or None if it might be."""
    ext = os.path.splitext(path or "")[1].lower()
    if ext in NOT_MEDIA:
        what = ("a disc image" if ext in (".iso", ".img", ".bin", ".cue", ".nrg",
                                          ".mdf", ".mds", ".dmg")
                else "an archive" if ext in (".zip", ".rar", ".7z", ".tar",
                                             ".gz", ".bz2", ".xz")
                else "not a video file")
        return (f"this is {what} ({ext}), not a video file - only a different "
                f"release can fix it")
    return None


def classify(reason: str | None, path: str | None = None) -> tuple[str, str]:
    """-> ("transient"|"content"|"policy"|"unknown", human explanation).

    `path` lets the extension speak first: a .iso is "content" whatever the
    error text says, because the bytes on disk are the wrong kind of bytes.

    Order matters. TRANSIENT is checked first, because those strings contain
    words the other lists match on - "database is locked" is the whole reason
    the category exists - and a momentary fault must never be reported as a
    fault of the file.

    Policy is checked before content for the same reason at one remove:
    "ffprobe returned nothing because access is denied" is a lock, not a
    corrupt file, and the lock reading is the safe one to act on.
    """
    nm = not_media(path)
    if nm:
        return "content", nm
    r = (reason or "").lower().strip()
    if not r:
        return "unknown", "no reason was recorded"
    for pat, why in _TRANSIENT:
        if re.search(pat, r):
            return "transient", why
    for pat, why in _POLICY:
        if re.search(pat, r):
            return "policy", why
    for pat, why in _CONTENT:
        if re.search(pat, r):
            return "content", why
    return "unknown", "this error has not been seen before - refusing to guess"


def _file_row(file_id: int) -> dict | None:
    with cursor() as cur:
        row = cur.execute(
            "SELECT id,path,title,size,state,state_reason,arr_file_id,"
            "arr_parent_id,library,arr_name,season,episode FROM files WHERE id=?",
            (file_id,)).fetchone()
    return dict(row) if row else None


def _arr_for(library: str):
    """Which arr owns this library.

    ArrConfig carries no library list, so the mapping goes through
    SETTINGS.libraries, which does record kind ("tv"/"movie"). Falling back to
    a guess from the library NAME would be wrong for "Anime Shows", which is
    tv but does not say so.
    """
    lib = next((l for l in SETTINGS.libraries if l.name == library), None)
    if lib is None:
        return None
    want = "radarr" if lib.kind == "movie" else "sonarr"
    return next((c for c in SETTINGS.arrs
                 if c.enabled and c.api_key and c.kind == want), None)


async def plan(file_id: int, reason: str = "") -> dict:
    """What WOULD happen. Never changes anything.

    The UI calls this before showing a confirmation, so every refusal reason
    has to come back as data rather than an exception.
    """
    row = _file_row(file_id)
    if not row:
        return {"ok": False, "why": "no such file"}
    # A CALLER MAY BRING ITS OWN REASON. classify() reads state_reason, which
    # is how the pipeline records a FAILURE - and a file the rule check flags
    # has not failed anything: it imported cleanly, plays fine, and is simply
    # the wrong release. Its state_reason is empty, so classify returned
    # "unrecognised error" and the panel was told re-downloading cannot fix a
    # file for which re-downloading is the only fix. The audit passes its rule
    # here instead; nothing else about the flow changes.
    if reason:
        kind, why = "content", reason
    else:
        kind, why = classify(row.get("state_reason"), row.get("path"))
    out = {"ok": False, "file_id": file_id, "title": row.get("title"),
           "path": row.get("path"), "size": row.get("size"),
           "state": row.get("state"), "reason": row.get("state_reason"),
           "kind": kind, "explain": why}
    if kind != "content":
        out["why"] = ("re-downloading cannot fix this" if kind == "policy"
                      else "unrecognised error")
        out["remedy"] = why
        return out
    if not row.get("arr_file_id") or not row.get("arr_parent_id"):
        out["why"] = "no arr record for this file, so there is no release to reject"
        return out
    cfg = _arr_for(row.get("library") or "")
    if not cfg:
        out["why"] = "no enabled arr covers this library"
        return out
    client = shared_client(cfg)
    try:
        scene = await client.file_scene_name(int(row["arr_file_id"]))
        grab = await client.find_grab(int(row["arr_parent_id"]),
                                      int(row["arr_file_id"]), scene)
    except Exception as e:
        out["why"] = f"could not read {cfg.name} history: {type(e).__name__}: {e}"
        return out
    if not grab:
        # The common case, not an error: roughly four files in five have no
        # surviving grab. Say plainly what is lost by proceeding anyway, because
        # a search with nothing blocklisted can hand back the same bad release -
        # and if it is the only one indexed, will.
        out.update(
            arr=cfg.name, can_search=True, degraded=True,
            why=("no grab record survives for this file, so there is nothing "
                 "to blocklist"),
            warning=("the file can be deleted and re-searched, but with no "
                     "blocklist entry the arr may grab the SAME release again "
                     "- and will, if it is the only one indexed"))
        return out
    data = grab.get("data") or {}
    # A season pack rejection is not a per-episode action. Blocklisting it
    # affects every episode that came from the same download, which is a much
    # bigger consequence than the button implies - so it is surfaced, loudly.
    pack = str(data.get("releaseType") or "").lower() == "seasonpack"
    out.update(ok=True, arr=cfg.name, grab_id=grab.get("id"),
               release=grab.get("sourceTitle"), indexer=data.get("indexer"),
               release_type=data.get("releaseType"), season_pack=pack,
               can_search=True)
    if pack:
        out["warning"] = ("this came from a SEASON PACK - blocklisting it "
                          "rejects the release for every episode in that pack, "
                          "not just this file")
    return out


# WHY THE QUESTION MENTIONS THE ORDER. Somebody reading the confirmation is
# deciding whether to destroy 5 GB; the fact that the delete has to happen
# before the search is the reason the button works at all, and it is not
# guessable from the outside.
def order_note(arr: str = "") -> str:
    return (f"The file is deleted first: {arr or 'the arr'} scores every "
            f"candidate against whatever is still on disk, so leaving it there "
            f"makes the replacement search reject its own results.")


def _prior_max_age(mm: dict) -> float:
    """How old a replaced copy may be and still be safe to put back: half a day
    inside the arr's own recycle-bin clean-up setting (0 there = never cleaned)."""
    try:
        d = int(mm.get("recycleBinCleanupDays") or 0)
    except (TypeError, ValueError):
        d = 0
    return d * 86400 - 43200 if d > 0 else 30 * 86400


async def prior_copy(file_id: int) -> dict | None:
    """The copy an upgrade put in the recycle bin, or None. Read-only.

    {"src", "dst", "name"}. Only a single-episode file or a film: a file that
    covers two episodes has no one predecessor."""
    row = _file_row(file_id)
    cfg = _arr_for((row or {}).get("library") or "")
    if not row or not cfg or not row.get("arr_file_id") or not row.get("arr_parent_id"):
        return None
    c = shared_client(cfg)
    pid, fid = int(row["arr_parent_id"]), int(row["arr_file_id"])
    mm = await c._get("/config/mediamanagement") or {}
    bin_ = str(mm.get("recycleBin") or "")
    if not bin_:
        return None
    if cfg.kind == "sonarr":
        eps = [e["id"] for e in await c._get("/episode", seriesId=pid)
               if e.get("episodeFileId") == fid]
        if len(eps) != 1:
            return None
        key, want, deleted = "episodeId", eps[0], "episodeFileDeleted"
        hist = await c._get("/history/series", seriesId=pid)
    else:
        key, want, deleted = "movieId", pid, "movieFileDeleted"
        hist = await c._get("/history/movie", movieId=pid)
    now = datetime.now(timezone.utc)
    gone = [h for h in hist or []
            if h.get("eventType") == deleted and h.get(key) == want
            and (h.get("data") or {}).get("reason") == "Upgrade"]
    if not gone:
        return None
    last = max(gone, key=lambda h: h["date"])
    at = datetime.fromisoformat(last["date"].replace("Z", "+00:00"))
    if (now - at).total_seconds() > _prior_max_age(mm):
        return None
    name = PureWindowsPath(last.get("sourceTitle") or "").name
    here = PureWindowsPath(row["path"])
    src = PureWindowsPath(bin_).joinpath(*here.parts[2:-1], name)
    dst = here.parent / name
    if not name or not os.path.isfile(str(src)) or os.path.exists(str(dst)):
        return None
    return {"src": str(src), "dst": str(dst), "name": name}


async def restore_prior(file_id: int, reason: str) -> dict | None:
    """Put the upgrade's predecessor back and reject the upgrade. None when
    there is nothing to put back - the caller then replaces as usual.

    THE COPY GOES IN FIRST, so a failure leaves the bad file where it was, and
    the arr rescans between the delete and the blocklist: the search that
    follows then measures candidates against the good copy."""
    from . import integrity
    pr = await prior_copy(file_id)
    if not pr or await integrity.encrypted(pr["src"]):
        return None
    p = await plan(file_id, reason=reason)
    if not p.get("ok") and not p.get("can_search"):
        return None
    row = _file_row(file_id)
    size = os.path.getsize(pr["src"])
    await asyncio.to_thread(shutil.move, pr["src"], pr["dst"])
    if os.path.getsize(pr["dst"]) != size:
        raise RuntimeError(f"size changed moving {pr['name']} out of the recycle bin")

    async def rescan(client) -> None:
        sonarr = client.cfg.kind == "sonarr"
        cmd = await client._post("/command", {
            "name": "RescanSeries" if sonarr else "RescanMovie",
            ("seriesId" if sonarr else "movieId"): int(row["arr_parent_id"])})
        if (cmd or {}).get("id"):
            await client.wait_command(cmd["id"], timeout_s=180)
        await asyncio.sleep(4)

    out = await run(file_id, reason=f"{reason} - the copy it replaced is back",
                    after_delete=rescan)
    if not out.get("ok"):
        await asyncio.to_thread(shutil.move, pr["dst"], pr["src"])
        return out
    out.setdefault("did", []).append(f"restored {pr['name']} from the recycle bin")
    joblog.log(f"REFETCH {row.get('title')}: restored {pr['name']}", "warn")
    return out


async def run(file_id: int, delete_file: bool = True,
              reason: str = "", after_delete=None, ban: bool = True) -> dict:
    r"""Delete the file, blocklist the release, search for a replacement.

    Re-plans rather than trusting whatever the caller was shown: the panel may
    have been open for a while, and the file may have been fixed or removed in
    the meantime.

    THE FILE GOES FIRST, AND THAT ORDER IS THE WHOLE POINT.
    ------------------------------------------------------
    This used to blocklist and stop. Blocklisting tells the arr "not that
    release again"; it does not tell it "and the thing on disk is rubbish". So
    the automatic search that markFailed queues ran while the corrupt file was
    still imported, and the arr judged every candidate against it - quality
    profile cutoff, and in Erik's setup a custom-format score. A 2160p HULU
    WEB-DL scores high whether or not it decodes, so the replacement search
    found nothing "better" and quietly declined to grab anything.

    From the outside that is indistinguishable from success: the release IS
    blocklisted, the search DID run, and nothing arrives. Four episodes of
    Reasonable Doubt sat like that.

    The arr cannot score a file that is not there, so deleting first is what
    makes the search able to accept anything at all. It also makes the
    confirmation honest - it always said "5.24 GB is deleted", and on this
    path nothing was.

    A DELETE THAT FAILS STOPS THE FLOW, deliberately. If the file is still
    there the search cannot succeed, so spending an indexer call on it would
    burn the request and report a lie. Only a 404 passes, and a 404 means the
    record is already gone - the state the delete was aiming for.
    """
    p = await plan(file_id, reason=reason)
    if not p.get("ok") and not p.get("can_search"):
        return p
    row = _file_row(file_id)
    cfg = _arr_for(row.get("library") or "")
    client = shared_client(cfg)
    did: list[str] = []
    # THE NAME, BEFORE THE RECORD GOES. The grab's title when history still
    # has it, else the scene name on the file record - which the delete two
    # steps down removes. Either is what every indexer calls this release,
    # and that is what the ban below is written against; see arrban.
    _ban_name = str(p.get("release") or "")
    if not _ban_name and row.get("arr_file_id"):
        try:
            _ban_name = await client.file_scene_name(int(row["arr_file_id"]))
        except Exception:                                        # noqa: BLE001
            _ban_name = ""

    # A SEARCH THAT CANNOT EXCLUDE ANYTHING, A THIRD TIME, IS A LOOP. With no
    # grab to blocklist and no name to ban, the search can only hand back the
    # best release on offer - which, when it is the one just rejected, is this
    # same file again. Pokemon Ranger went round six times in a day. Two
    # rejections of one item inside a day without being able to exclude
    # anything is enough: stop, and leave it for a person.
    if not p.get("grab_id") and not _ban_name and row.get("arr_parent_id"):
        with cursor() as cur:
            prior = cur.execute(
                "SELECT COUNT(*) n FROM history h JOIN files f ON f.id = h.file_id "
                " WHERE h.event = 'deleted' AND h.detail LIKE 'nuarr rejected this release%' "
                "   AND h.at > ? AND f.arr_name = ? AND f.arr_parent_id = ? "
                "   AND COALESCE(f.season, -1) = COALESCE(?, -1) "
                "   AND COALESCE(f.episode, '') = COALESCE(?, '')",
                (time.time() - 86400, row.get("arr_name"), row["arr_parent_id"],
                 row.get("season"), row.get("episode"))).fetchone()["n"]
        if prior >= 2:
            why = (f"rejected {prior} times in a day, and this release cannot be "
                   f"blocklisted or banned (no grab record, no release name) - a "
                   f"further search would bring the same one back. Left as it is "
                   f"for you to decide")
            joblog.log(f"REFETCH {row.get('title')}: stopped - {why}", "warn")
            return {"ok": False, "did": [], "why": why}

    # A 404 FROM THE ARR IS STALE BOOKKEEPING, NOT A FAILURE.
    #
    # The ids this flow holds - history grab id, episodefile/moviefile id -
    # are snapshots, and the arr is free to invalidate them at any time: an
    # upgrade deletes the old file record, history gets trimmed, a re-import
    # issues a new id. Observed live: DELETE /episodefile/401518 -> 404,
    # which aborted the whole flow BEFORE the search ran, so the user got a
    # raw HTTPStatusError and no replacement was ever requested. But a 404 on
    # a delete means the record is already gone - the exact state the delete
    # was trying to reach - and a 404 on the history mark just means that
    # route is unavailable, not that the file cannot be re-searched. Note it,
    # fall through, and always reach the search.
    def _is_404(e: Exception) -> bool:
        import httpx
        return (isinstance(e, httpx.HTTPStatusError)
                and e.response is not None
                and e.response.status_code == 404)

    def _code(e: Exception) -> str:
        try:
            return str(e.response.status_code)                   # type: ignore
        except Exception:                                        # noqa: BLE001
            return "an error"

    def _is_5xx(e: Exception) -> bool:
        import httpx
        return (isinstance(e, httpx.HTTPStatusError)
                and e.response is not None
                and 500 <= e.response.status_code < 600)

    # THIS EPISODE AND NO OTHER (2026-11-30). Read before the delete, which
    # clears the episodes' link to the file. Texhnolyze S01E01 and E03 came
    # from one season pack: markFailed on that grab failed all 22 episodes,
    # Sonarr searched every one and grabbed a 720p DVD rip for 19 that were
    # fine. A replace now searches only the episodes this file holds.
    ep_ids: list[int] = []
    if cfg.kind == "sonarr" and row.get("arr_parent_id"):
        try:
            nums = {int(x) for x in re.findall(r"\d+", str(row.get("episode") or ""))}
            eps = await client._get("/episode", seriesId=int(row["arr_parent_id"]))
            ep_ids = [int(e["id"]) for e in (eps or [])
                      if row.get("arr_file_id") and int(e.get("episodeFileId") or 0) == int(row["arr_file_id"])]
            if not ep_ids and row.get("season") is not None and nums:
                ep_ids = [int(e["id"]) for e in (eps or [])
                          if int(e.get("seasonNumber") or -1) == int(row["season"])
                          and int(e.get("episodeNumber") or -1) in nums]
        except Exception as e:                                   # noqa: BLE001
            joblog.log(f"refetch: episode ids: {type(e).__name__}: {e}", "debug")

    try:
        # ONE: THE FILE. Removes it from disk and from the arr's database, so
        # the episode has nothing for a replacement to be measured against.
        # This is the step that has to come first; see the docstring.
        if delete_file and row.get("arr_file_id"):
            try:
                await client.delete_file(int(row["arr_file_id"]))
                did.append("deleted the file")
            except Exception as e:
                if _is_404(e):
                    did.append("the arr no longer tracks this file (already "
                               "replaced or removed) - nothing to delete")
                elif _is_5xx(e):
                    # THE ARR'S OWN ERROR, SAID IN WORDS. Radarr answered 500
                    # to DELETE /moviefile/31125 and /31127, twice each, and
                    # what reached the ledger was httpx's sentence - a URL and
                    # a link to MDN, which tells you nothing you can act on.
                    # The flow still stops, and it should: the replacement
                    # search cannot accept anything while the file it is
                    # measured against is still there.
                    return {"ok": False, "did": did, "why": (
                        f"{cfg.name} refused to delete its record for this "
                        f"file ({_code(e)}) - that record is broken on its "
                        f"side, and nothing can replace the file until it is "
                        f"removed there")}
                else:
                    raise
        if after_delete:
            await after_delete(client)

        # ONE AND A HALF: NUARR'S OWN SEARCH. Prowlarr directly, every
        # indexer, ranked by the arr's own parser and profile, a season pack
        # when it beats the single - see prowlsearch.py. Pushed to the arr,
        # which downloads and imports it. The blocklist call below still
        # starts the arr's own search; two downloads for one item are the
        # queue janitor's to settle (it keeps the higher score).
        try:
            from . import prowlsearch
            # NOT THE ONE BEING REJECTED. The blocklist and the ban come after
            # this, so without its name here the search handed Young Justice
            # S03E25's wrong W4F straight back (2026-11-24).
            ps = await prowlsearch.replace(row, reason=reason or str(p.get("explain") or ""),
                                           exclude=_ban_name)
            if ps.get("ok"):
                did.append(f"found {ps['pushed']!r} through Prowlarr and handed it to {cfg.name}")
            elif ps.get("found") is not None:
                did.append(f"Prowlarr search: {ps.get('why', '')[:120]}")
        except Exception as e:                                   # noqa: BLE001
            joblog.log(f"prowlarr search: {type(e).__name__}: {e}", "debug")

        # TWO: THE RELEASE. markFailed blocklists it AND queues the arr's own
        # search, which is why the search below is a fallback rather than a
        # second request - the arr's search is aimed at the right episode,
        # while search_for() with no episode ids is a whole-series sweep.
        searched = False
        if p.get("grab_id") and p.get("season_pack"):
            # A PACK IS NOT FAILED FOR ONE EPISODE: markFailed would fail
            # every episode it holds and send the arr searching for all of
            # them. Prowlarr above was told to skip this release by name.
            did.append(f"left the season pack {p.get('release')!r} off the "
                       f"blocklist - the other episodes from it are kept")
        elif p.get("grab_id"):
            try:
                await client.mark_failed(int(p["grab_id"]))
                did.append(f"blocklisted {p.get('release')!r} and asked "
                           f"{cfg.name} to search again")
                searched = True
            except Exception as e:
                if not _is_404(e):
                    raise
                did.append("the grab is no longer in history (the arr has "
                           "moved on) - cannot blocklist it, searching anyway")

        # THREE: THE SEARCH, when nothing above asked for one. Either there
        # was no grab to blocklist, or the grab had aged out of history.
        if not searched:
            if cfg.kind == "sonarr" and not ep_ids:
                did.append(f"could not tell which episode this is in {cfg.name} - "
                           f"no search asked for (a whole-series search would "
                           f"re-fetch episodes that are fine)")
            else:
                await client.search_for(int(row["arr_parent_id"]), ep_ids or None)
                did.append(f"asked {cfg.name} to search for this "
                           + ("episode" if cfg.kind == "sonarr" else "film"))
    except Exception as e:
        return {"ok": False, "why": f"{type(e).__name__}: {e}", "did": did}
    # `explain` is why the FILE was rejected - classify()'s reading of its
    # state_reason, or the rule the caller passed in. `why` is a different
    # thing: whether the refetch can proceed at all ("no grab record survives
    # for this file"), which on the degraded path is set even though the run
    # goes ahead. Putting that in the story would blame the deletion on a
    # missing blocklist entry.
    _why = str(reason or p.get("explain") or "").strip()
    # AND EVERY OTHER INDEXER'S COPY OF IT. The blocklist entry above covers
    # one (indexer, release) pair; the ban covers the name wherever it is
    # offered, as a -10000 custom format. Off unless the card says on.
    try:
        from .gate import get_toggle
        if ban and _ban_name and get_toggle("arrs.release_ban"):
            from . import arrban
            b = arrban.note_rejection(_ban_name, _why, "refetch")
            if (b.get("release") or {}).get("new"):
                did.append(f"banned {_ban_name!r} for every indexer")
            if b.get("group_banned"):
                did.append(f"and its group {b.get('group')!r}")
            arrban.kick()
    except Exception as e:                                       # noqa: BLE001
        joblog.log(f"release ban: {type(e).__name__}: {e}", "debug")
    _story = ("nuarr rejected this release"
              + (f" \u2014 {_why}" if _why else "")
              + ": " + "; ".join(did))
    _now = time.time()
    with cursor() as cur:
        cur.execute("UPDATE files SET state='deleted', state_reason=?, "
                    "updated_at=? WHERE id=?",
                    (f"rejected and re-searched: {'; '.join(did)}",
                     _now, file_id))
        # THE FEED GETS NUARR'S OWN ACCOUNT, not the arr's word for it. Written
        # here, before the arr's webhook arrives, so the deletion is on the
        # record as a decision with a reason rather than as something that
        # merely happened to the file.
        cur.execute("INSERT INTO history(file_id,event,detail,at) "
                    "VALUES(?,?,?,?)", (file_id, "deleted", _story[:600], _now))
    joblog.log(f"REFETCH {row.get('title')}: {'; '.join(did)}", "warn")
    # A DELETED FILE IS A CHANGED FOLDER. The arr removes the release and goes
    # looking for another; Plex, told nothing, keeps offering an item whose
    # file is gone until its own scan notices. The replacement announces itself
    # later through the ordinary commit path.
    try:
        from . import plexqueue
        plexqueue.enqueue(file_id, row.get("path") or "",
                          why="the release was rejected and deleted")
    except Exception:                                        # noqa: BLE001
        pass
    return {"ok": True, "did": did, "title": row.get("title"),
            "release": p.get("release")}
