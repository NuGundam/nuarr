r"""nuarr - "upgrades" that cut the picture's bitrate, and fetching it back.

WHY. An arr ranks releases by custom-format score, and a score has no idea
how many bits a release spent on the picture. Lioness S03E03 went from a
7.42 GB 2160p copy (about 19 Mbps) to a 2.66 GB one (about 7 Mbps) on
2026-09-20, as an UPGRADE: the new name carried PMTP, Dolby Vision and Atmos,
and each of those scores. It looked worse, and an Xbox that Plex had been
transcoding the big episodes for was handed this one to direct play - and
choked on it.

WHAT COUNTS AS A CUT. Same resolution, the old file over 1 GB, and the new
one carrying less than half the old one's picture - with the codec allowed
for: HEVC needs about half the bits of H.264 for the same picture and AV1 a
little less again, so an x264 file replaced by an x265 one at half the size
is the profile's "Efficient" formats doing their job, not a cut. A Remux
replaced by an encode is left alone too: a remux is the disc's own size by
design, and the encode is what the profile asked for.

WHAT IS DONE ABOUT IT. Nothing by itself. A cut is listed (on the arrs page,
under the queue janitor) and said on the phone; "Find a fuller copy" asks the
arr for every release of that episode or film and grabs the best-scored one
that is the same resolution, at least four fifths of the old file's picture,
not banned, and not refused for anything but "not an upgrade". The arr will
call that download "not a Custom Format upgrade" when it lands - which is the
whole point - so the queue janitor imports it by hand instead of clearing it.
"""
from __future__ import annotations

import json
import re
import time

KV_FOUND = "bitcut.found"
KV_BACKFILL = "bitcut.backfilled"
RATIO = 0.5          # below this share of the old picture, an upgrade is a cut
REFETCH_AT = 0.8     # a replacement must carry at least this share of it
_RES = re.compile(r"(2160p|1080p|720p|576p|480p)", re.I)
_RANK = {"480p": 1, "576p": 2, "720p": 3, "1080p": 4, "2160p": 5}
_HDR = re.compile(r"HDR|DV|DoVi|Dolby.?Vision|HLG", re.I)


def _eff(desc: str) -> float:
    low = (desc or "").lower()
    if re.search(r"\bav1\b", low):
        return 0.5
    if re.search(r"\b(x265|h265|hevc)\b", low):
        return 0.65
    return 1.0


# ENOUGH IS ENOUGH. A cut from a very generous file to a merely good one is
# not worth a refetch: Spirited Away went 13.4 GB x265 -> 10.3 GB x264, which
# is about 11 Mbps of H.264 for a 1080p film. In H.264 terms (the codec
# allowance above), a file at or over these is left alone however much it lost.
PLENTY_MBPS = {"2160p": 15.0, "1080p": 5.0, "720p": 3.0, "576p": 1.5, "480p": 1.5}


def parse(detail: str):
    """'<old> · 7.42 GB  ->  <new> · 2.66 GB' -> (old, old_gb, new, new_gb)"""
    m = re.search(r"^(.*?)·\s*([\d.,]+)\s*GB\s*->\s*(.*?)·\s*([\d.,]+)\s*GB", detail or "")
    if not m:
        return None
    return (m.group(1).strip(), float(m.group(2).replace(",", "")),
            m.group(3).strip(), float(m.group(4).replace(",", "")))


def ratio(old: str, old_gb: float, new: str, new_gb: float, secs: float = 0.0):
    """The share of the old picture the new one carries, or None when the
    rule does not apply (different resolution, small file, remux source, or
    a new file that still has plenty)."""
    ra, rb = _RES.search(old or ""), _RES.search(new or "")
    if not (ra and rb) or old_gb <= 0:
        return None
    # A DROP IN RESOLUTION IS A CUT WHATEVER THE BITS SAY. Death March S01E01-
    # E07 went from 4K Blu-ray dual audio (YURASUKA, score 4,950) to 720p TV
    # rips (Golumpa, 2,000) on 2026-10-16 as "upgrades": the Anime profile did
    # not allow 2160p, and Sonarr calls ANY allowed quality an upgrade over one
    # the profile does not want. The same-resolution rule never looked at it.
    lower = _RANK.get(rb.group(1).lower(), 0) < _RANK.get(ra.group(1).lower(), 0)
    if ra.group(1).lower() != rb.group(1).lower() and not lower:
        return None
    if old_gb < 1 and not lower:
        return None
    if "remux" in (old or "").lower() and not lower:
        return None
    if secs > 60 and not lower:
        mbps = new_gb * 8000 / secs / _eff(new)
        if mbps >= PLENTY_MBPS.get(ra.group(1).lower(), 99):
            return None
    return (new_gb / _eff(new)) / (old_gb / _eff(old))


def _load() -> list:
    from .db import kv_get
    try:
        return json.loads(kv_get(KV_FOUND) or "[]")
    except Exception:                                            # noqa: BLE001
        return []


def _save(rows: list) -> None:
    from .db import kv_set
    kv_set(KV_FOUND, json.dumps(rows[:400]))


def _file(file_id: int) -> dict:
    from .db import cursor
    with cursor() as cur:
        r = cur.execute("SELECT id, path, title, season, episode, library, arr_name, arr_file_id, "
                        "arr_parent_id, state, duration FROM files WHERE id=?", (int(file_id),)).fetchone()
    return dict(r) if r else {}


def note(file_id: int, detail: str, at: float | None = None, quiet: bool = False) -> dict | None:
    """One upgrade's detail line -> a finding, when it is a cut."""
    p = parse(detail)
    if not p:
        return None
    f = _file(file_id)
    r = ratio(*p, secs=float(f.get("duration") or 0))
    if r is None or r >= RATIO:
        return None
    rows = _load()
    if any(x["file_id"] == int(file_id) and x.get("detail") == detail for x in rows):
        return None
    from .db import display_label
    label = display_label(f.get("title"), f.get("season"), f.get("episode"), f.get("path") or "") if f else str(file_id)
    row = {"file_id": int(file_id), "at": at or time.time(), "label": label, "library": f.get("library") or "",
           "detail": detail, "old": p[0], "old_gb": p[1], "new": p[2], "new_gb": p[3],
           "share": round(r, 2), "state": "open", "note": ""}
    rows = [x for x in rows if x["file_id"] != int(file_id) or x.get("state") in ("fixed",)] + [row]
    rows.sort(key=lambda x: -(x.get("at") or 0))
    _save(rows)
    if mode() == "auto":
        AUTO["kick"] = time.time()
    if not quiet:
        from . import joblog
        joblog.log(f"upgrade cut the bitrate: {label} - {p[1]:.2f} GB -> {p[3]:.2f} GB "
                   f"({round(r * 100)}% of the picture, codec allowed for)", "warn")
        try:
            import asyncio
            from . import pushover
            if pushover.enabled():
                asyncio.get_running_loop().create_task(pushover.send(
                    "nuarr · an upgrade cut the bitrate",
                    f"<b>{pushover._esc(label)}</b>\n{pushover._esc(p[0])} · {p[1]:.2f} GB\n→ "
                    f"{pushover._esc(p[2])} · {p[3]:.2f} GB\nabout {round(r * 100)}% of the picture "
                    + ("- auto is on: nuarr is finding a fuller copy" if mode() == "auto"
                       and explain(row).get("rec") == "fetch" else "- Find a fuller copy is on the arrs page")))
        except Exception:                                        # noqa: BLE001
            pass
    return row


def note_arr_file(arr_name: str, arr_file_id: int, detail: str) -> None:
    from .db import cursor
    with cursor() as cur:
        r = cur.execute("SELECT id FROM files WHERE arr_name=? AND arr_file_id=? ORDER BY id DESC LIMIT 1",
                        (arr_name, int(arr_file_id))).fetchone()
    if r:
        note(int(r["id"]), detail)


def backfill(force: bool = False) -> int:
    """Every upgrade on record, once: the latest one per file still here."""
    from .db import cursor, kv_get, kv_set
    if kv_get(KV_BACKFILL) and not force:
        return 0
    n = 0
    with cursor() as cur:
        rows = cur.execute(
            "SELECT h.file_id, h.detail, h.at FROM history h JOIN files f ON f.id = h.file_id "
            " WHERE h.event='upgraded' AND f.state NOT IN ('deleted','duplicate') "
            "   AND h.at = (SELECT MAX(at) FROM history WHERE file_id=h.file_id AND event='upgraded')"
        ).fetchall()
    for r in rows:
        if note(int(r["file_id"]), r["detail"] or "", at=float(r["at"] or 0), quiet=True):
            n += 1
    kv_set(KV_BACKFILL, str(time.time()))
    return n


def found(include_closed: bool = False) -> list:
    rows = _load()
    return rows if include_closed else [x for x in rows if x.get("state") not in ("kept", "fixed")]


def set_state(file_id: int, state: str, note_: str = "", **extra) -> None:
    rows = _load()
    for x in rows:
        if x["file_id"] == int(file_id) and x.get("state") not in ("fixed",):
            x.update(state=state, note=note_, state_at=time.time(), **extra)
    _save(rows)


# ------------------------------------------------------------- fetching --
def _arr(name: str):
    from .config import SETTINGS
    return next((a for a in SETTINGS.arrs if a.name == name and a.enabled), None)


def _ids(file_id: int):
    """(finding, file row, arr, ids) or a 'why' string."""
    from .arrqueue import _call
    x = next((r for r in _load() if r["file_id"] == int(file_id)), None)
    f = _file(file_id)
    if not x or not f or not f.get("arr_name"):
        return "nuarr does not know which arr item this file is"
    a = _arr(f["arr_name"])
    if not a:
        return f"{f['arr_name']} is not enabled"
    if a.kind == "sonarr":
        eps = [e for e in (_call(a, f"/api/v3/episode?seriesId={int(f['arr_parent_id'])}") or [])
               if e.get("episodeFileId") == f.get("arr_file_id")]
        if not eps:
            return "Sonarr no longer lists an episode on this file"
        ids = {"arr": a, "seriesId": int(f["arr_parent_id"]), "episodeIds": [e["id"] for e in eps]}
    else:
        ids = {"arr": a, "movieId": int(f["arr_parent_id"])}
    return x, f, a, ids


# WHAT IT IS DOING, FOR THE ROW. A release search is the arr asking every
# indexer at once and takes ten seconds to a minute; the row shows the step it
# is on and, from the searches before it, how long one usually takes.
PROG: dict = {}            # file_id -> {"what", "step", "started", "step_at"}
_SEARCH_S: list = []       # the last few release searches, in seconds


def _step(file_id, step: str, what: str = "") -> None:
    p = PROG.setdefault(int(file_id), {"what": what or "working", "started": time.time()})
    if what:
        p["what"] = what
    p.update(step=step, step_at=time.time())


def _done(file_id) -> None:
    PROG.pop(int(file_id), None)


def progress() -> dict:
    avg = round(sum(_SEARCH_S) / len(_SEARCH_S)) if _SEARCH_S else None
    now = time.time()
    return {"rows": {str(k): {**v, "elapsed": round(now - v["started"])} for k, v in PROG.items()},
            "search_s": avg}


def _releases(a, ids: dict, file_id: int = 0) -> list:
    from .arrqueue import _call
    if file_id:
        _step(file_id, f"asking every indexer through {a.name} for this "
                       f"{'episode' if a.kind == 'sonarr' else 'film'}'s releases")
        PROG[int(file_id)]["search_at"] = time.time()
    t0 = time.time()
    if a.kind == "sonarr":
        out = _call(a, f"/api/v3/release?episodeId={ids['episodeIds'][0]}", timeout=240) or []
    else:
        out = _call(a, f"/api/v3/release?movieId={ids['movieId']}", timeout=240) or []
    _SEARCH_S.append(time.time() - t0)
    del _SEARCH_S[:-8]
    if file_id:
        PROG[int(file_id)].pop("search_at", None)
        _step(file_id, f"weighing {len(out)} release(s) against the old file")
    return out


def _banned(r: dict, strict: bool = False) -> bool:
    """A release one of nuarr's ban lists hits. By NAME, not by the 'Nuarr:'
    prefix: "Nuarr: has English audio" is a reward, and the prefix test took
    every English release for a banned one. strict: also the arr's own
    group, low-quality and raw formats - for when the profile minimum (which
    would otherwise keep those out) is set aside."""
    from .arrban import CF_GROUPS, CF_RELEASES, CF_TERMS
    names = [str(c.get("name") or "") for c in (r.get("customFormats") or [])]
    if any(n in (CF_GROUPS, CF_RELEASES, CF_TERMS) for n in names):
        return True
    # since 2026-10-17 the bans are the "Nuarr bans" release profile: the arr
    # rejects a banned release for a must-not-contain term instead of scoring it
    if any(w in str(j).lower() for j in (r.get("rejections") or [])
           for w in ("restricted", "not allowed", "ignored term", "contains one or more")):
        return True
    if strict:
        if any(w in n.lower() for n in names for w in ("banned", " lq", "raws", "bad dual", "unwanted")):
            return True
        if any("blocklisted" in str(j).lower() for j in (r.get("rejections") or [])):
            return True
    return False


def _ban_hits(title: str, arr_name: str = "") -> dict:
    """Which of nuarr's own bans hit this exact name, by kind: {"release":
    [...], "term": [...], "group": [...]} with the ban's value. Read from the
    ban list itself rather than from the arr's rejection text, which only
    quotes a regex."""
    import re as _re
    from . import arrban
    out: dict = {"release": [], "term": [], "group": []}
    try:
        grp = arrban.group_of(title).lower()
        for b in arrban.rows(include_off=False):
            scope = str(b.get("arrs") or "").lower()
            if scope and arr_name and arr_name.lower() not in scope:
                continue
            k = b.get("kind")
            if k == "group":
                if grp and grp == str(b.get("value") or "").strip().lower():
                    out["group"].append(b["value"])
                continue
            pat = arrban.release_pattern(b["value"]) if k == "release" else arrban.term_pattern(b["value"])
            try:
                if _re.search(pat, title or "", _re.I):
                    out.setdefault(k, []).append(b["value"])
            except _re.error:
                continue
    except Exception:                                        # noqa: BLE001
        pass
    return out


def candidates(file_id: int) -> tuple[list, dict]:
    """Releases that would bring the picture back, best first, and the ids."""
    got = _ids(file_id)
    if isinstance(got, str):
        return [], {"why": got}
    x, f, a, ids = got
    rel = _releases(a, ids, file_id)
    want_res = (_RES.search(x["old"]) or _RES.search(x["new"])).group(1).lower()
    # HDR STAYS HDR. The first fuller copy fetched for Lioness S03E03 was
    # Amazon's 2160p at 20 Mbps - and 8-bit SDR, which its name never said.
    # When the file now carries HDR or Dolby Vision, a replacement has to say
    # so in its name too.
    had_hdr = bool(_HDR.search(f.get("path") or ""))
    lc = _langs(x)
    # what the old file had, and English if the new one brought it - not every
    # extra the upgrade carried (Terminator 2's added a Spanish track)
    need_langs = set(lc.get("old") or []) | ({"English"} & set(lc.get("new") or []))

    need = (x["old_gb"] / _eff(x["old"])) * REFETCH_AT
    ok_words = ("existing file", "upgrade", "cutoff", "is already in the queue")
    # USENET TAKEN DOWN. Every Usenet copy of The Sandman's 2160p Netflix
    # releases - HONE, APEX, the old file's own - aborted in SABnzbd as
    # "cannot be completed"; the seeded UHD Blu-ray torrents were left out only
    # for carrying no release group (under the profile's minimum score). Once a
    # Usenet grab for this row has failed that way, torrents only, and the
    # profile-minimum rejection is allowed - nothing else is.
    dead = bool(x.get("usenet_dead"))
    if dead:
        ok_words = ok_words + ("profile minimum",)
    out = []
    lost = {_key(t) for t in x.get("tried") or []}      # fetched before and lost - see reconcile
    for r in rel:
        if _key(r.get("title")) in lost:
            continue
        if dead and r.get("protocol") != "torrent":
            continue
        res = str(((r.get("quality") or {}).get("quality") or {}).get("resolution") or "")
        if not res or f"{res}p" != want_res:
            continue
        if _banned(r, strict=dead):
            continue
        rej = [str(j) for j in (r.get("rejections") or [])]
        if any(not any(w in j.lower() for w in ok_words) for j in rej):
            continue
        gb = (r.get("size") or 0) / 1e9
        if gb / _eff(r.get("title") or "") < need:
            continue
        if r.get("protocol") == "torrent" and (r.get("seeders") or 0) < 5:
            continue
        if had_hdr and not _HDR.search(r.get("title") or ""):
            continue
        have = {str(l.get("name")) for l in (r.get("languages") or [])}
        if need_langs and not need_langs <= have:
            continue
        out.append(r)
    # AN SDR FILE STAYS SDR WHEN IT CAN. Terminator 2's fuller copy came back as
    # a 1080p HDR10+ hybrid; Plex tone-maps that for every SDR screen, which
    # is a transcode. Not excluded - it may be the only fuller copy - but a
    # plain copy outranks it.
    out.sort(key=lambda r: ((not had_hdr) and bool(_HDR.search(r.get("title") or "")),
                            r.get("protocol") != "usenet", -(r.get("customFormatScore") or 0), -(r.get("size") or 0)))
    return out, ids


def fetch(file_id: int) -> dict:
    """Grab the best fuller copy, and remember it so the janitor imports it."""
    _step(file_id, "finding the episode or film in the arr", "finding a fuller copy")
    try:
        return _fetch(file_id)
    finally:
        _done(file_id)


def _fetch(file_id: int) -> dict:
    from .arrqueue import _call
    from . import joblog
    cands, ids = candidates(file_id)
    if not cands:
        why = ids.get("why") or ("no release of the same resolution (and HDR, where the file has it, and "
                                 "the old file's audio languages, and English) carries at least "
                                 f"{round(REFETCH_AT * 100)}% of the old file's picture")
        set_state(file_id, "none", why)
        return {"ok": False, "why": why}
    r = cands[0]
    a = ids.pop("arr")
    _step(file_id, f"grabbing {r['title']}")
    _call(a, "/api/v3/release", "POST", {"guid": r["guid"], "indexerId": r["indexerId"]})
    set_state(file_id, "grabbed", f"grabbed {r['title']} ({r['size'] / 1e9:.2f} GB, {r.get('indexer')})",
              release=r["title"], arr=a.name, ids=ids, cut_release=_safe_now(file_id))
    joblog.log(f"bitrate cut: grabbed a fuller copy - {r['title']} ({r['size'] / 1e9:.2f} GB)", "info")
    return {"ok": True, "release": r["title"], "gb": round(r["size"] / 1e9, 2)}


# ------------------------------------------------- what the sound did --
# A SMALLER PICTURE CAN BE THE PRICE OF A LANGUAGE. An anime film going from
# a Japanese-only release to a dual-audio one gains English and often loses
# bits - that is the upgrade working, and the row says keep. And the other
# way: Pokemon the Movie: Secrets of the Jungle went from English + Japanese
# (EMBER) to English + Turkish (TURKO) - the "upgrade" dropped the original
# audio as well as half the picture. The arrs' history carries each event's
# languages: the upgrade's deletion has the old file's, its import the new
# file's. A fuller copy has to carry every language either of them had.
def langs_change(file_id: int) -> dict:
    import datetime as _dt
    x = next((r for r in _load() if r["file_id"] == int(file_id)), None)
    if x and x.get("ids") and x.get("arr") and _arr(x["arr"]):
        a, ids = _arr(x["arr"]), dict(x["ids"])
    else:
        got = _ids(file_id)
        if isinstance(got, str):
            return {}
        x, f, a, ids = got
    h = _hist(a, ids)

    def ts(e):
        try:
            return _dt.datetime.fromisoformat(e["date"].replace("Z", "+00:00")).timestamp()
        except Exception:                                        # noqa: BLE001
            return 0.0
    dels = [e for e in h if e.get("eventType") in ("movieFileDeleted", "episodeFileDeleted")
            and str((e.get("data") or {}).get("reason") or "").lower() == "upgrade"]
    if not dels:
        return {}
    d = min(dels, key=lambda e: abs(ts(e) - float(x.get("at") or 0)))
    imps = [e for e in h if e.get("eventType") == "downloadFolderImported" and abs(ts(e) - ts(d)) < 600]
    if not imps:
        return {}
    imp = min(imps, key=lambda e: abs(ts(e) - ts(d)))

    def names(e):
        return [str(l.get("name")) for l in (e.get("languages") or [])
                if l.get("name") and str(l.get("name")).lower() not in ("unknown", "any")]
    old, new = names(d), names(imp)
    if not old or not new:
        return {"old": old, "new": new}
    return {"old": old, "new": new, "gained": [l for l in new if l not in old],
            "lost": [l for l in old if l not in new]}


def _langs(x: dict) -> dict:
    """The row's language change, looked up once and kept on the row."""
    if "langs" in x:
        return x["langs"] or {}
    try:
        ch = langs_change(x["file_id"])
    except Exception:                                            # noqa: BLE001
        return {}
    rows = _load()
    for r in rows:
        if r["file_id"] == x["file_id"]:
            r["langs"] = ch
    _save(rows)
    x["langs"] = ch
    return ch


# --------------------------------------------- and the cut copy stays out --
# BRINGING THE PICTURE BACK IS NOT ENOUGH ON ITS OWN. The release that cut it
# still outscores what replaced it - that is how it won the first time - so
# the arr's next search would "upgrade" straight back to it. Once the fuller
# copy is in, the cut release's NAME is banned the way nuarr bans a rejected
# release (arrban: a -999999 custom format on every indexer). Other releases
# of the same small cut can still come; one that does is listed here again.
def now_release(file_id: int) -> str:
    """The release name of the upgrade that cut the picture, from history."""
    import datetime as _dt
    x = next((r for r in _load() if r["file_id"] == int(file_id)), None)
    if x and x.get("ids") and x.get("arr") and _arr(x["arr"]):
        # after the import the file row and the arr's file id have moved on;
        # the ids kept at grab time still name the episode or film
        a, ids = _arr(x["arr"]), dict(x["ids"])
    else:
        got = _ids(file_id)
        if isinstance(got, str):
            return ""
        x, f, a, ids = got
    h = _hist(a, ids)

    def ts(e):
        try:
            return _dt.datetime.fromisoformat(e["date"].replace("Z", "+00:00")).timestamp()
        except Exception:                                        # noqa: BLE001
            return 0.0
    dels = [e for e in h if e.get("eventType") in ("movieFileDeleted", "episodeFileDeleted")
            and str((e.get("data") or {}).get("reason") or "").lower() == "upgrade"]
    if not dels:
        return ""
    d = min(dels, key=lambda e: abs(ts(e) - float(x.get("at") or 0)))
    imps = [e for e in h if e.get("eventType") == "downloadFolderImported" and abs(ts(e) - ts(d)) < 600]
    return (min(imps, key=lambda e: abs(ts(e) - ts(d))).get("sourceTitle") or "") if imps else ""


def _safe_now(file_id: int) -> str:
    try:
        return now_release(file_id)
    except Exception:                                            # noqa: BLE001
        return ""


def _safe_ban(file_id: int) -> None:
    try:
        ban_cut(file_id)
    except Exception as e:                                       # noqa: BLE001
        from . import joblog
        joblog.log(f"bitrate cut: could not ban the cut release: {type(e).__name__}: {e}", "warn")


def ban_cut(file_id: int, title: str = "") -> str:
    """Ban the release that cut this file's picture. -> the name, or ''."""
    from . import arrban, joblog
    x = next((r for r in _load() if r["file_id"] == int(file_id)), None)
    title = title or (x or {}).get("cut_release") or now_release(file_id)
    if not title or not x:
        return ""
    a = _arr((x.get("arr") or _file(file_id).get("arr_name") or ""))
    arrban.add("release", title, f"an upgrade that cut {x['label']} to {round(x['share'] * 100)}% of "
                                 f"its picture - the fuller copy was brought back", "bitrate cut",
               by="nuarr", arrs=(a.kind if a else ""))
    arrban.kick(arrban.SYNC_HAND_S)
    rows = _load()
    for r in rows:
        if r["file_id"] == int(file_id):
            r["banned"] = title
    _save(rows)
    joblog.log(f"bitrate cut: {x['label']} - banned the release that cut it: {title}", "info")
    return title


# ------------------------------------------------------- the old one back --
# WHEN NOTHING FULLER IS OUT THERE, THE OLD FILE STILL WAS. The arr's history
# says what it was: the upgrade's deletion of it, and the import before that
# with the release name it came from. Demon City Shinjuku's was "[Bluray-1080p]
# [FLAC 2.0][x265]-Iznjie Biznjie" from NZBFinder, 13.5 GB, swapped on
# 2026-10-04 for a 1.2 GB x264 copy. Two ways back, in this order: the arr's
# own recycle bin (it keeps a replaced file for the days it is set to), and
# that same release, grabbed again by name.
def _hist(a, ids: dict) -> list:
    from .arrqueue import _call
    if a.kind == "sonarr":
        h = _call(a, f"/api/v3/history/series?seriesId={ids['seriesId']}") or []
        h = [e for e in h if e.get("episodeId") in ids["episodeIds"]]
    else:
        h = _call(a, f"/api/v3/history/movie?movieId={ids['movieId']}") or []
    return sorted(h, key=lambda e: e.get("date") or "", reverse=True)


def old_release(file_id: int) -> dict:
    """What the file was before the upgrade that cut it - from the arr's history."""
    got = _ids(file_id)
    if isinstance(got, str):
        return {"why": got}
    x, f, a, ids = got
    h = _hist(a, ids)
    dels = [e for e in h if e.get("eventType") in ("movieFileDeleted", "episodeFileDeleted")
            and str((e.get("data") or {}).get("reason") or "").lower() == "upgrade"]
    if not dels:
        return {"why": "the arr's history has no upgrade deletion for this file"}
    # the deletion nearest the finding (its time is the upgrade's)
    import datetime as _dt

    def ts(e):
        try:
            return _dt.datetime.fromisoformat(e["date"].replace("Z", "+00:00")).timestamp()
        except Exception:                                        # noqa: BLE001
            return 0.0
    d = min(dels, key=lambda e: abs(ts(e) - float(x.get("at") or 0)))
    imp = next((e for e in h if e.get("eventType") == "downloadFolderImported" and ts(e) < ts(d) - 1), None)
    if not imp:
        return {"why": "the arr's history does not say which release the old file came from",
                "deleted": d.get("sourceTitle")}
    grab = next((e for e in h if e.get("eventType") == "grabbed" and ts(e) <= ts(imp)
                 and _key(e.get("sourceTitle")) == _key(imp.get("sourceTitle"))), None)
    return {"title": imp.get("sourceTitle") or "", "deleted": d.get("sourceTitle") or "",
            "deleted_at": d.get("date"), "gb": round(int((d.get("data") or {}).get("size") or 0) / 1e9, 2),
            "indexer": ((grab or {}).get("data") or {}).get("indexer") or "", "arr": a.name,
            # what the arr knew the old file as - handed back with it on a restore
            "quality": d.get("quality"), "languages": d.get("languages") or []}


def _in_recycle(a, deleted: str) -> str:
    """The replaced file, if the arr's recycle bin still has it."""
    import os
    from .arrqueue import _call
    try:
        rb = (_call(a, "/api/v3/config/mediamanagement") or {}).get("recycleBin") or ""
    except Exception:                                            # noqa: BLE001
        return ""
    if not rb or not deleted:
        return ""
    name = os.path.basename(deleted)
    parts = os.path.normpath(deleted).split(os.sep)
    # the arr keeps the folder: <bin>\<show or film folder>[\<season>]\<file>
    for k in (3, 2):
        cand = os.path.join(rb, *parts[-k:])
        if os.path.isfile(cand):
            return cand
    return ""


def restore(file_id: int, recycle_only: bool = False) -> dict:
    """Bring the file the upgrade replaced back: from the recycle bin, or by
    grabbing its release again. The janitor imports a grab as for a fuller copy.
    recycle_only stops after the bin - auto's first move, while the bin still
    has the file (the arrs empty it after recycleBinCleanupDays)."""
    _step(file_id, "reading the arr's history for the file the upgrade replaced", "getting the old one back")
    try:
        return _restore(file_id, recycle_only)
    finally:
        _done(file_id)


def _restore(file_id: int, recycle_only: bool = False) -> dict:
    import os
    from .arrqueue import _call
    from . import joblog
    got = _ids(file_id)
    if isinstance(got, str):
        return {"ok": False, "why": got}
    x, f, a, ids = got
    old = old_release(file_id)
    if not old.get("title"):
        if not recycle_only:
            set_state(file_id, "none", old.get("why") or "the old release is not known")
        return {"ok": False, "why": old.get("why")}
    # 1. the recycle bin
    _step(file_id, f"looking in {a.name}'s recycle bin for {old['title'][:60]}")
    src = _in_recycle(a, old.get("deleted"))
    if src:
        _step(file_id, "found it in the recycle bin - putting it back and importing it")
        # OUT OF THE LIBRARY FOLDER, AND VERIFIED (2026-12-19). The file used
        # to be put back beside the cut one and imported from there. The arr
        # answers an import from inside its own folder with "completed" and
        # changes nothing, and the candidate it offered carried quality
        # Unknown and no group - Greenland and Pokemon 3 ended as
        # "[Unknown]" orphans beside the cut copy while this said "fixed".
        # So: staged in the download folder, handed over with the quality and
        # group the arr's own history has for it, and believed only once the
        # arr has moved it.
        import shutil
        import time as _t
        stage = ""
        try:
            from . import dlleft
            root = next((r for r in dlleft._roots() if os.path.isdir(r)), "")
            if root:
                stage = os.path.join(root, "nuarr-restore-" + os.path.splitext(os.path.basename(src))[0][:80])
        except Exception:                                        # noqa: BLE001
            stage = ""
        dst = src
        if stage:
            os.makedirs(stage, exist_ok=True)
            dst = os.path.join(stage, os.path.basename(src))
            shutil.move(src, dst)
        stem = os.path.splitext(os.path.basename(src))[0]
        grp = stem.rsplit("-", 1)[1].strip() if "]-" in stem else ""
        fl = {"path": dst, "languages": old.get("languages") or [], "releaseGroup": grp}
        if old.get("quality"):
            fl["quality"] = old["quality"]
        fl.update({k: ids[k] for k in ("seriesId", "episodeIds", "movieId") if k in ids})
        cmd = _call(a, "/api/v3/command", "POST", {"name": "ManualImport", "files": [fl], "importMode": "move"}) or {}
        end = _t.time() + 600
        st = ""
        while _t.time() < end:
            _t.sleep(5)
            try:
                st = (_call(a, f"/api/v3/command/{cmd.get('id')}") or {}).get("status") or ""
            except Exception:                                    # noqa: BLE001
                st = ""
            if st in ("completed", "failed", "aborted", "cancelled"):
                break
        if st != "completed" or os.path.isfile(dst):
            # not taken: back to the bin, where the next try will find it
            try:
                if dst != src and os.path.isfile(dst):
                    shutil.move(dst, src)
                    os.rmdir(stage)
            except OSError:
                pass
            return {"ok": False, "why": f"{a.name} did not take the old file back from its recycle bin "
                                        f"(import {st or 'gave no answer'})"}
        try:
            if stage:
                os.rmdir(stage)
        except OSError:
            pass
        cut = _safe_now(file_id)
        set_state(file_id, "fixed", f"the old file came back from {a.name}'s recycle bin: {os.path.basename(dst)}",
                  arr=a.name, cut_release=cut)
        _safe_ban(file_id)
        joblog.log(f"bitrate cut: {x['label']} - the old file restored from the recycle bin", "ok")
        return {"ok": True, "how": "recycle bin", "file": os.path.basename(dst)}
    if recycle_only:
        return {"ok": False, "why": "not in the recycle bin"}
    # 2. the same release, again
    _step(file_id, "not in the recycle bin - looking for the same release on the indexers")
    rel = _releases(a, ids, file_id)
    k = _key(old["title"])
    dead = bool(x.get("usenet_dead"))
    # A GROUP BAN DOES NOT STAND BETWEEN YOU AND YOUR OWN FILE. Criminal Minds
    # S18E06's old FLUX release was offered three times (two Usenet indexers,
    # a torrent with 14 seeders) and dropped every time because nuarr had
    # since banned FLUX as a group for three bad releases elsewhere - and the
    # row said "no indexer offers it". This is the exact release the file
    # used to be, so a group ban is set aside for it; a ban on THIS release's
    # own name, or a term it contains, still stands - those were about it.
    same = [r for r in rel if _key(r.get("title")) == k]
    bans = _ban_hits(old["title"], a.name)
    own_ban = bans.get("release") or bans.get("term")
    group_only = bool(bans.get("group")) and not own_ban

    def _usable(r):
        if _banned(r) and not group_only:
            return False
        if any("blocklisted" in str(j).lower() for j in (r.get("rejections") or [])):
            return False
        return (r.get("protocol") == "torrent" and (r.get("seeders") or 0) >= 1
                or r.get("protocol") == "usenet" and not dead)
    hits = [r for r in same if _usable(r)]
    hits.sort(key=lambda r: (r.get("protocol") != "usenet", -(r.get("seeders") or 0)))
    if not hits and dead:
        # the old release is only on Usenet, and Usenet has lost it - a fuller
        # copy from the torrents is the next best thing
        _step(file_id, "the old release's Usenet copies are taken down - looking for a fuller copy on the torrents")
        r = _fetch(file_id)
        if r.get("ok"):
            return {"ok": True, "how": "fuller copy", "release": r["release"]}
        why = (f"the old release ({old['title']}) is gone - not in the recycle bin, its Usenet copies taken "
               f"down - and no seeded torrent carries enough of the picture")
        set_state(file_id, "none", why)
        return {"ok": False, "why": why}
    if not hits:
        n = len(same)
        if not n:
            why = f"the old release ({old['title']}) is not in the recycle bin and no indexer offers it now"
        elif own_ban:
            why = (f"the old release ({old['title']}) is offered by {n} indexer(s), but nuarr banned it: "
                   f"{', '.join((bans.get('release') or []) + (bans.get('term') or []))[:160]} - "
                   f"lift that ban on the Arrs page to get it back")
        elif all(any("blocklisted" in str(j).lower() for j in (r.get("rejections") or [])) for r in same):
            why = (f"the old release ({old['title']}) is offered by {n} indexer(s), but every copy is on "
                   f"{a.name}'s blocklist - remove it there to get it back")
        else:
            why = (f"the old release ({old['title']}) is offered by {n} indexer(s), but none can be grabbed "
                   f"now (no seeders" + (", Usenet copies taken down" if dead else "") + ")")
        set_state(file_id, "none", why)
        return {"ok": False, "why": why}
    r = hits[0]
    over = (f" - the {', '.join(bans['group'])} group ban set aside for this one release"
            if group_only and _banned(r) else "")
    _step(file_id, f"grabbing {r['title']} again{over}")
    _call(a, "/api/v3/release", "POST", {"guid": r["guid"], "indexerId": r["indexerId"]})
    ids.pop("arr", None)
    set_state(file_id, "grabbed", f"grabbing the old release again: {r['title']} ({r['size'] / 1e9:.2f} GB, "
                                  f"{r.get('indexer')}){over}", release=r["title"], arr=a.name, ids=ids,
              cut_release=_safe_now(file_id))
    joblog.log(f"bitrate cut: {x['label']} - grabbing the old release again: {r['title']}{over}", "info")
    return {"ok": True, "how": "grabbed", "release": r["title"]}


def wanted() -> dict:
    """{release title (lower): finding} - downloads fetched to undo a cut."""
    return {_key(x.get("release")): x for x in _load()
            if x.get("state") == "grabbed" and x.get("release")}


def _key(title) -> str:
    """Indexers and queues spell one name with dots or spaces - compare the
    letters and digits only."""
    return re.sub(r"[^a-z0-9]+", "", str(title or "").lower())


GONE_H = 3.0     # a grab with no queue row and no history this long after is lost


def reconcile(queues: list, w: dict) -> list:
    """Grabbed rows whose download is in no queue any more - what happened?

    THE ARR CAN IMPORT IT ITSELF. import_wanted only saw rows still in a
    queue, so a fuller copy the arr took on its own (Terminator 2, The
    Rainmaker S01E02 - an upgrade to the arr too) left the row at "fetching
    a fuller copy... on its way" for good, and the cut release was never
    banned. The arr's history says which: imported -> fixed and the cut
    banned; failed, or gone with no trace for GONE_H hours -> back to open
    with a note, that release skipped next time, so it can be fetched again.
    """
    import datetime as _dt
    from .arrqueue import STATS
    from . import joblog
    queued = {_key(q.get("title")) for _a, qrows in queues for q in qrows}
    out = []

    def ts(e):
        try:
            return _dt.datetime.fromisoformat(e["date"].replace("Z", "+00:00")).timestamp()
        except Exception:                                        # noqa: BLE001
            return 0.0
    for k, x in w.items():
        if k in queued:
            continue
        a = _arr(x.get("arr") or "")
        ids = x.get("ids") or {}
        if not a or not ids:
            continue
        since = float(x.get("state_at") or 0) - 120
        try:
            h = [e for e in _hist(a, ids) if ts(e) >= since and _key(e.get("sourceTitle")) == k]
        except Exception as e:                                   # noqa: BLE001
            STATS["detail"].append(f"{a.name}: fuller copy {x['release'][:50]} - history: {type(e).__name__}")
            continue
        types = {e.get("eventType") for e in h}
        if "downloadFolderImported" in types:
            set_state(x["file_id"], "fixed", f"{x['release']} imported - the arr took it as an upgrade itself")
            _safe_ban(x["file_id"])
            out.append({"at": time.time(), "arr": a.name, "title": x["release"], "client": "", "kind": "parsed",
                        "why": "the fuller copy nuarr fetched after a bitrate cut was imported by the arr; "
                               "the cut release is banned"})
            STATS["detail"].append(f"{a.name}: fuller copy {x['release'][:60]} was imported - row closed")
            continue
        failed = "downloadFailed" in types
        if failed or time.time() - float(x.get("state_at") or 0) > GONE_H * 3600:
            why = ("the fuller copy failed to download" if failed else
                   "the fuller copy left the queue without being imported")
            tried = list(x.get("tried") or []) + [x["release"]]
            # "Aborted, cannot be completed" - articles missing: a takedown, and
            # every other Usenet post of the title usually went with it
            dead = x.get("usenet_dead") or any(
                "cannot be completed" in str((e.get("data") or {}).get("message") or "").lower()
                for e in h if e.get("eventType") == "downloadFailed")
            if dead:
                why += " (Usenet copies taken down - torrents next)"
            # LOST GRABS STAY AUTO'S. "After two lost, a person" left The Conjuring 3
            # waiting on a click (2026-11-20) - B0MBARDiERS lost, the Usenet remux
            # taken down - while a seeded UHD torrent sat next in line; the click
            # would only have fetched it. Auto takes the next release up to
            # MAX_LOST grabs; past that the row joins the "nothing fuller" path -
            # rechecked daily, then the old release again - which needs nobody.
            if len(tried) >= MAX_LOST:
                set_state(x["file_id"], "none", f"{why}: {x['release']} - {len(tried)} fuller copies lost; "
                          "rechecked daily, then the old release again", tried=tried, usenet_dead=bool(dead))
            else:
                set_state(x["file_id"], "open", f"{why}: {x['release']} - auto fetches the next one",
                          tried=tried, usenet_dead=bool(dead), auto_tried=None)
            joblog.log(f"bitrate cut: {why} - {x['release']}", "warn")
            STATS["detail"].append(f"{a.name}: {why} - {x['release'][:60]}; row back to open")
    return out


def import_wanted(queues: list) -> tuple[list, set]:
    """Called by the queue janitor before it clears anything: a fetched copy
    that finished is imported by hand. -> (rows for its recent list, queue
    ids it must leave alone)."""
    import os
    import urllib.parse
    from .arrqueue import _call, STATS
    w = wanted()
    if not w:
        return [], set()
    rows, hold = reconcile(queues, w), set()
    w = wanted()
    for a, qrows in queues:
        for q in qrows:
            x = w.get(_key(q.get("title")))
            if not x or x.get("arr") != a.name:
                continue
            hold.add(q.get("id"))
            if (q.get("status") or "") != "completed" or (q.get("sizeleft") or 0) > 0:
                continue
            state = str(q.get("trackedDownloadState") or "").lower()
            if state not in ("importblocked", "importpending", "importfailed") and \
                    str(q.get("trackedDownloadStatus") or "").lower() != "warning":
                continue
            ids = x.get("ids") or {}
            try:
                # BY THE DOWNLOAD ALONE. Given a seriesId as well, Sonarr lists
                # the SERIES folder - 24 Lioness episodes already in place -
                # and never looks in the download.
                qs = urllib.parse.urlencode({"downloadId": q.get("downloadId") or "",
                                             "filterExistingFiles": "false"})
                cands = [c for c in (_call(a, "/api/v3/manualimport?" + qs) or [])
                         if os.path.splitext(c.get("path") or "")[1].lower() in (".mkv", ".mp4", ".m4v", ".ts")]
                if len(cands) != 1:
                    STATS["detail"].append(f"{a.name}: fuller copy {x['release'][:50]} - {len(cands)} video files "
                                           f"offered, left for you")
                    continue
                c = cands[0]
                f = {"path": c["path"], "quality": c.get("quality"), "languages": c.get("languages") or [],
                     "releaseGroup": c.get("releaseGroup") or "", "downloadId": q.get("downloadId") or ""}
                f.update({k: ids[k] for k in ("seriesId", "episodeIds", "movieId") if k in ids})
                _call(a, "/api/v3/command", "POST", {"name": "ManualImport", "files": [f], "importMode": "auto"})
                set_state(x["file_id"], "fixed", f"imported {x['release']} by hand - the arr called it "
                                                 f"not an upgrade, which is why nuarr fetched it")
                _safe_ban(x["file_id"])
                rows.append({"at": time.time(), "arr": a.name, "title": q.get("title") or "",
                             "client": q.get("downloadClient") or "", "kind": "parsed",
                             "why": "a fuller copy nuarr fetched after an upgrade cut the bitrate; "
                                    "imported by hand over the arr's 'not an upgrade'"})
                STATS["detail"].append(f"{a.name}: imported the fuller copy {x['release'][:60]}")
            except Exception as e:                               # noqa: BLE001
                STATS["detail"].append(f"{a.name}: could not import {x['release'][:50]}: {type(e).__name__}")
    return rows, hold


_AUD = re.compile(r"(\d\.\d)")


def explain(x: dict, ask: bool = True) -> dict:
    """What the % means for this row, in numbers, and what to do about it.
    ask=False: never wait for an arr - the languages are used if known."""
    f = _file(x["file_id"])
    secs = float(f.get("duration") or 0)
    res = (_RES.search(x.get("old") or "") or _RES.search(x.get("new") or ""))
    res = res.group(1).lower() if res else ""
    plenty = PLENTY_MBPS.get(res, 0)
    out = {"secs": secs, "res": res, "plenty": plenty,
           "old_codec_f": _eff(x.get("old")), "new_codec_f": _eff(x.get("new"))}
    if secs > 60:
        for k in ("old", "new"):
            mbps = x[f"{k}_gb"] * 8000 / secs
            out[f"{k}_mbps"] = round(mbps, 1)
            out[f"{k}_eq"] = round(mbps / _eff(x.get(k)), 1)
    notes = []
    # what else the "upgrade" changed, beside the picture
    ao, an = _AUD.search(x.get("old") or ""), _AUD.search(x.get("new") or "")
    if ao and an and float(an.group(1)) < float(ao.group(1)):
        notes.append(f"the sound went from {ao.group(1)} to {an.group(1)} channels too")
    so, sn = (x.get("old") or "").split("-")[0].lower(), (x.get("new") or "").split("-")[0].lower()
    if so.startswith("bluray") and sn.startswith(("webdl", "webrip")):
        notes.append("the source went from Blu-ray to a web copy")
    if "x264" in (x.get("new") or "").lower() and re.search(r"x265|h265", x.get("old") or "", re.I):
        notes.append("the codec went from HEVC to H.264, which needs more bits for the same picture")
    lc = _langs(x) if ask else (x.get("langs") or {})
    out["langs"] = lc
    if lc.get("lost"):
        notes.append("the upgrade dropped " + " and ".join(lc["lost"]) + " audio")
    eq, share = out.get("new_eq"), float(x.get("share") or 0)
    ro, rn = _RES.search(x.get("old") or ""), _RES.search(x.get("new") or "")
    if ro and rn and _RANK.get(rn.group(1).lower(), 0) < _RANK.get(ro.group(1).lower(), 0):
        notes.insert(0, f"the resolution dropped from {ro.group(1)} to {rn.group(1)}")
    if "English" in (lc.get("gained") or []):
        rec, why = "keep", ("the upgrade brought English audio - the smaller picture was the price of it; "
                            "a fuller copy would have to be dual-audio too")
    elif lc.get("lost"):
        rec, why = "fetch", "it lost " + " and ".join(lc["lost"]) + " audio as well as picture"
    elif share < 0.25 or (eq is not None and plenty and eq < plenty * 0.5):
        rec, why = "fetch", ("well under what this resolution needs" if eq is not None and plenty
                             and eq < plenty * 0.5 else "most of the picture went")
    elif share < 0.4:
        rec, why = "fetch", "a clear loss, worth a fuller copy if one exists"
    else:
        rec, why = "maybe", "borderline - a fuller copy is better, but this one is watchable"
    out.update(rec=rec, rec_why=why, notes=notes)
    return out


def preview(file_id: int) -> dict:
    """What Find a fuller copy WOULD grab - the top few - without grabbing."""
    _step(file_id, "finding the episode or film in the arr", "checking what is available")
    try:
        return _preview(file_id)
    finally:
        _done(file_id)


def _preview(file_id: int) -> dict:
    cands, ids = candidates(file_id)
    _step(file_id, "reading the arr's history for the file the upgrade replaced")
    try:
        old = old_release(file_id)
    except Exception:                                            # noqa: BLE001
        old = {}
    if not cands:
        return {"ok": False, "old": old, "why": ids.get("why") or "nothing of the same resolution (and HDR, "
                                                                  "where the file has it) carries enough picture"}
    return {"ok": True, "old": old, "n": len(cands), "top": [
        {"title": r.get("title"), "gb": round((r.get("size") or 0) / 1e9, 2), "score": r.get("customFormatScore"),
         "indexer": r.get("indexer"), "protocol": r.get("protocol"), "seeders": r.get("seeders")}
        for r in cands[:4]]}


# ------------------------------------------------------------- auto mode --
# MANUAL OR AUTO, like Subtitle User Input. Manual lists the cuts and waits.
# Auto runs Find a fuller copy by itself on every open row unless the advice
# is "keep" (an upgrade that brought English audio). The borderline band
# used to be left for a person: of the first twelve such rows eleven were
# fetched by hand and the twelfth was a keep case, so it is fetched too.
# When nothing fuller exists: the old file comes back from the arr's recycle
# bin at once, while the bin still has it; otherwise the row is rechecked
# once a day for RETRY_D days - repacks and disc rips arrive late - and then
# the old release is grabbed again. Only a row whose old release is gone as
# well closes by itself, as kept, with the reason. A lost grab is followed by
# the next release, up to MAX_LOST (reconcile). A sweep runs a minute after a new cut
# lands and every hour.
RETRY_D = 14
MAX_LOST = 4          # lost grabs auto follows with the next release - see reconcile
RETRY_S = 86400
KV_MODE = "bitcut.mode"
KV_AUTO_LOG = "bitcut.auto_log"
KV_EVERY_H = "bitcut.sweep_h"
SWEEP_S = 3600


def every_h() -> float:
    """How often auto sweeps, in hours - a setting on the box; 1 by default."""
    from .db import kv_get
    try:
        return max(0.25, min(168.0, float(kv_get(KV_EVERY_H) or 1.0)))
    except (TypeError, ValueError):
        return 1.0


def set_every_h(h: float) -> float:
    from .db import kv_set
    h = max(0.25, min(168.0, float(h)))
    kv_set(KV_EVERY_H, str(h))
    if AUTO.get("last_at"):
        AUTO["next_at"] = AUTO["last_at"] + h * 3600
        _auto_save()
    return h


def sweep_s() -> float:
    return every_h() * 3600
AUTO: dict = {"last_at": 0.0, "next_at": 0.0, "running": False, "fetched": 0, "none": 0, "kick": 0.0}
KV_AUTO_STATE = "bitcut.auto_state"


def _auto_load() -> None:
    """The run line survives a restart: last run, next run and the tallies."""
    from .db import kv_get
    try:
        d = json.loads(kv_get(KV_AUTO_STATE) or "{}")
        AUTO.update({k: d[k] for k in ("last_at", "next_at", "fetched", "none") if k in d})
    except Exception:                                            # noqa: BLE001
        pass


def _auto_save() -> None:
    from .db import kv_set
    kv_set(KV_AUTO_STATE, json.dumps({k: AUTO[k] for k in ("last_at", "next_at", "fetched", "none")}))


def mode() -> str:
    from .db import kv_get
    return "auto" if str(kv_get(KV_MODE) or "manual") == "auto" else "manual"


def set_mode(m: str) -> str:
    from .db import kv_set
    m = "auto" if m == "auto" else "manual"
    kv_set(KV_MODE, m)
    if m == "auto":
        AUTO["kick"] = time.time()          # sweep at once, not in an hour
    return m


def _auto_log() -> list:
    from .db import kv_get
    try:
        return json.loads(kv_get(KV_AUTO_LOG) or "[]")
    except Exception:                                            # noqa: BLE001
        return []


def _auto_note(row: dict) -> None:
    from .db import kv_set
    kv_set(KV_AUTO_LOG, json.dumps(([row] + _auto_log())[:40]))


def _due_kind(x: dict, rec: str, now: float | None = None) -> str:
    """What auto owes this row: fetch, retry (a daily look for a fuller
    copy), restore (the retries are spent), or nothing."""
    now = now or time.time()
    st = x.get("state")
    if rec == "keep":
        # THE ADVICE IS THE ANSWER. Auto used to skip a "keep" row and leave
        # it open - so the one case with nothing to do (the upgrade brought
        # English audio; The Apothecary Diaries S03E06, 2026-11-20) was the
        # one that sat in Needs Attention and held its file for a click.
        return "keep" if st == "open" else ""
    if st == "open":
        return "" if x.get("auto_tried") else "fetch"
    if st == "none":
        if x.get("auto_gave_up"):
            return ""
        if now - float(x.get("state_at") or 0) < RETRY_S:
            return ""
        if now - float(x.get("at") or 0) < RETRY_D * 86400:
            return "retry"
        return "restore"
    return ""


def auto_due() -> list:
    """Rows auto has something to do for, with the thing to do on each."""
    out = []
    now = time.time()
    for x in _load():
        if x.get("state") not in ("open", "none"):
            continue
        try:
            k = _due_kind(x, explain(x).get("rec") or "", now)
        except Exception:                                        # noqa: BLE001
            continue
        if k:
            x["_do"] = k
            out.append(x)
    return out


def auto_sweep() -> dict:
    """One pass: fetch for every row auto_due() lists. Runs on a thread."""
    from . import joblog
    AUTO.update(running=True)
    fetched = none = 0
    try:
        for x in auto_due():
            do = x.get("_do") or "fetch"
            fid = int(x["file_id"])
            rows = _load()
            for r in rows:
                if r["file_id"] == fid:
                    r["auto_tried"] = time.time()
            _save(rows)
            try:
                if do == "keep":
                    why = (explain(x).get("rec_why") or "the advice was keep").split(" - ")[0]
                    set_state(fid, "kept", f"kept by auto: {why}"[:300])
                    res = {"ok": True, "release": f"kept as it is - {why}"}
                elif do == "restore":
                    res = restore(fid)
                    if not res.get("ok"):
                        set_state(fid, "kept", f"closed by auto: nothing fuller in {RETRY_D} days and the old "
                                               f"release is gone - {res.get('why') or ''}"[:300], auto_gave_up=True)
                else:
                    res = fetch(fid)
                    if not res.get("ok"):
                        # the bin still has the old file? then it is back now
                        rb = restore(fid, recycle_only=True)
                        if rb.get("ok"):
                            res = {"ok": True, "release": f"the old file, back from the recycle bin ({rb.get('file')})"}
            except Exception as e:                               # noqa: BLE001
                res = {"ok": False, "why": f"{type(e).__name__}: {e}"[:160]}
            word = {"fetch": "", "retry": "retry: ", "restore": "old release again: ", "keep": ""}[do]
            _auto_note({"at": time.time(), "label": x.get("label"), "ok": bool(res.get("ok")),
                        "what": word + str(res.get("release") or res.get("why") or "")})
            if do == "keep":
                continue
            fetched += int(bool(res.get("ok")))
            none += int(not res.get("ok"))
        if fetched or none:
            joblog.log(f"bitrate cuts (auto): fetched a fuller copy for {fetched}, nothing fuller for {none}",
                       "info")
    finally:
        AUTO.update(running=False, last_at=time.time(), next_at=time.time() + sweep_s(),
                    fetched=AUTO["fetched"] + fetched, none=AUTO["none"] + none)
        _auto_save()
    return {"fetched": fetched, "none": none}


async def run_now() -> dict:
    """The Run now button: one sweep, whatever the mode."""
    import asyncio
    if AUTO["running"]:
        return {"ok": False, "why": "already sweeping"}
    AUTO["kick"] = 0.0
    return {"ok": True, **await asyncio.to_thread(auto_sweep)}


async def watch() -> None:
    import asyncio
    _auto_load()
    await asyncio.sleep(180)
    if not AUTO["next_at"] or AUTO["next_at"] < time.time():
        AUTO["next_at"] = time.time() + 60
    while True:
        await asyncio.sleep(20)
        if mode() != "auto" or AUTO["running"]:
            continue
        due = AUTO["kick"] and time.time() - AUTO["kick"] >= 60
        if not due and time.time() < AUTO["next_at"]:
            continue
        AUTO["kick"] = 0.0
        try:
            await asyncio.to_thread(auto_sweep)
        except Exception as e:                                   # noqa: BLE001
            from . import joblog
            joblog.log(f"bitrate cuts (auto): {type(e).__name__}: {e}", "warn")
            AUTO["next_at"] = time.time() + sweep_s()


# A PAGE NEVER WAITS FOR AN ARR (2026-12-18). The snapshot looked up the
# language change of any row that had none, on the request: one settled
# Detective Conan row, whose whole history Sonarr takes over a minute to give,
# failed every time, was never remembered, and held /api/bitcut - and the
# Janitor page, which waited for it - until the links to that page looked dead.
# The rows still open are looked up behind the page, one at a time, and one
# that fails is left alone for an hour.
_LANG_RETRY: dict = {}
_LANG_BUSY = __import__("threading").Lock()


def _lang_due() -> list:
    return [x for x in _load() if "langs" not in x and x.get("state") in ("open", "none")
            and time.time() >= _LANG_RETRY.get(x["file_id"], 0)]


def _fill_langs() -> None:
    if not _LANG_BUSY.acquire(blocking=False):
        return
    try:
        for x in _lang_due():
            _langs(x)
            if "langs" not in x:
                _LANG_RETRY[x["file_id"]] = time.time() + 3600
    finally:
        _LANG_BUSY.release()


def snapshot() -> dict:
    rows = _load()
    if not _LANG_BUSY.locked() and _lang_due():
        __import__("threading").Thread(target=_fill_langs, daemon=True, name="bitcut-langs").start()
    for x in rows:
        try:
            x["why"] = explain(x, ask=False)
        except Exception:                                        # noqa: BLE001
            x["why"] = {}
    return {"rows": rows, "open": sum(1 for x in rows if x.get("state") == "open"),
            "rule": {"ratio": RATIO, "refetch_at": REFETCH_AT},
            "mode": mode(), "auto": {**AUTO, "log": _auto_log()[:12], "every_h": every_h(), "retry_d": RETRY_D,
                                     "due": len([x for x in rows if _due_kind(x, (x.get("why") or {}).get("rec") or "")])}}
