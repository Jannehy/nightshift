"""Discover: grow the library and build playlists from what a user listens to.

Two features share one listening profile, read from Navidrome's database
(read-only, mounted at /navidrome):

* Expand the library - "add N songs". The profile's genre families split N by
  their share of the plays (12 % techno of 1000 = 120 songs). For every family
  Deezer suggests related artists of the user's favourites and their top
  tracks; whatever is already in the library is dropped; Claude picks the
  share that fits the user's taste best. After a look at the preview the picks
  are resolved on Spotify and downloaded through the normal spotDL queue.
  Nothing is ever removed again - the library is meant to grow.

* Playlists - genre tops, free-text moods, a monthly mix, weekly discoveries,
  rediscovered favourites, current heavy rotation. Each can be built once or
  refreshed weekly/monthly. They are written as m3u8 files into the music
  folder, which Navidrome imports like every other playlist here.

Deezer needs no key; last.fm was the obvious source but wants a paid Pro
subscription for every API key from 1 December 2026.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import random
import re
import secrets
import sqlite3
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path

from .config import cfg
from . import aigenre
from . import discover_text as T

STATE_DIR = Path("/config/discover")
PLAYLISTS_FILE = STATE_DIR / "playlists.json"
HISTORY_FILE = STATE_DIR / "history.json"
USAGE_FILE = STATE_DIR / "usage.jsonl"
# The open preview survives a restart: a 2000-song search costs a euro.
PREVIEW_FILE = STATE_DIR / "preview.json"

# Genre families: keyword (lower case) -> family. First match wins, so the
# specific ones come before the broad "electronic".
FAMILIES = [
    ("Techno", ["schranz", "techno", "tech house", "hardgroove", "acid", "industrial", "minimal"]),
    ("Trance", ["trance", "psytrance", "goa"]),
    ("Drum and Bass", ["drum and bass", "drum & bass", "dnb", "jungle", "liquid"]),
    ("Hard Dance", ["hardstyle", "hardcore", "hard dance", "gabber"]),
    ("House", ["house", "garage"]),
    ("Electronic", ["electronic", "electro", "edm", "dance", "dubstep", "bass", "synth",
                    "phonk", "future"]),
    ("Chill", ["ambient", "downtempo", "lo-fi", "lofi", "chill", "trip-hop"]),
    ("Rap", ["rap", "hip hop", "hip-hop", "trap", "drill", "grime"]),
    ("Rock", ["rock", "metal", "punk", "grunge", "alternative", "emo"]),
    ("Indie", ["indie"]),
    ("Pop", ["pop", "schlager"]),
    ("R&B/Soul", ["r&b", "soul", "funk", "disco"]),
    ("Reggae", ["reggae", "dancehall", "dub", "ska"]),
    ("Folk", ["folk", "singer-songwriter", "country", "acoustic", "americana"]),
    ("Classical & Film", ["classical", "soundtrack", "score", "orchestral"]),
    ("Jazz & Blues", ["jazz", "blues"]),
    ("Latin & World", ["latin", "reggaeton", "world", "afro"]),
]


# Genres that fit no family. Family names are identifiers (stored in
# playlists); the page and discover_text translate the two that are words.
OTHER = "Other"


def family_of(genres: list[str]) -> str | None:
    for g in genres:
        gl = g.lower()
        for name, words in FAMILIES:
            if any(w in gl for w in words):
                return name
    return OTHER if genres else None


# ---------------------------------------------------------------- helpers

def _simplify(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", s.lower())


_VERSION = re.compile(r"\s*[\(\[][^\)\]]*(feat|ft\.|with|remaster|version|edit|mix|live|radio)[^\)\]]*[\)\]]"
                      r"|\s+-\s+.*(remaster|version|edit|mix|live|radio).*$", re.I)
_ARTIST_SPLIT = re.compile(r"\s*(?:,|&|/|•|;|\bfeat\.?|\bft\.?|\bx\b|\band\b)\s*", re.I)


def first_artist(artist: str) -> str:
    parts = [p for p in _ARTIST_SPLIT.split(artist or "") if p and p.strip()]
    return parts[0].strip() if parts else (artist or "")


def track_key(artist: str, title: str) -> str:
    return _simplify(first_artist(artist)) + "|" + _simplify(_VERSION.sub("", title or ""))


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


# Playlists, history and rules are read, changed and written back from
# request threads and the queue worker alike.
_state_lock = threading.RLock()


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(path)


# What the calls of the current thread cost - one search runs in one thread,
# so a search knows its own bill even while another one runs beside it.
_spent = threading.local()


def _record_usage(what: str, usage) -> float:
    cost = aigenre.cost(usage)
    _spent.usd = getattr(_spent, "usd", 0.0) + cost
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with open(USAGE_FILE, "a") as f:
        f.write(json.dumps({"t": int(time.time()), "what": what, "in": usage.input_tokens,
                            "out": usage.output_tokens, "usd": round(cost, 4)}) + "\n")
    return cost


def usage_this_month() -> float:
    start = dt.date.today().replace(day=1)
    stamp = time.mktime(start.timetuple())
    total = 0.0
    try:
        for line in open(USAGE_FILE):
            e = json.loads(line)
            if e["t"] >= stamp:
                total += e["usd"]
    except (OSError, ValueError):
        pass
    return total


# ---------------------------------------------------------------- Navidrome

def _db():
    path = cfg.path("discover.navidrome_db") or "/navidrome/navidrome.db"
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    conn.execute("PRAGMA query_only=1")
    return conn


def db_ready() -> bool:
    """Navidrome's database is mounted and readable (see docker-compose.yml)."""
    try:
        with _db() as db:
            db.execute("select 1 from user limit 1")
        return True
    except Exception:
        return False


def nd_users() -> list[str]:
    with _db() as db:
        return [r[0] for r in db.execute(
            "select user_name from user where user_name != ? order by user_name",
            (cfg.navidrome.username,))]


def nd_account(username: str) -> str | None:
    """The Navidrome account behind a Nightshift user.

    Set by an admin in the user list; without that, a Navidrome account of the
    same name (case ignored). None when there is neither - the Discover page
    then says so instead of guessing.
    """
    from . import auth
    accounts = nd_users()
    u = auth.get_user(username) or {}
    want = (u.get("navidrome_user") or username or "").lower()
    return next((a for a in accounts if a.lower() == want), None)


def nd_user_id(name: str) -> str | None:
    with _db() as db:
        r = db.execute("select id from user where lower(user_name)=lower(?)", (name,)).fetchone()
    return r[0] if r else None


def _day(stamp) -> str:
    """The date of one of Navidrome's timestamps, as "2026-12-24".

    Navidrome wrote them as text until 0.64; 0.65 turned the columns into
    milliseconds since 1970, in every row of an existing database too.
    """
    if not stamp:
        return ""
    if isinstance(stamp, (int, float)):
        try:
            return dt.datetime.fromtimestamp(stamp / 1000).strftime("%Y-%m-%d")
        except (OverflowError, OSError, ValueError):
            return ""
    return str(stamp)[:10]


def library(user: str) -> dict[str, dict]:
    """Every song with the user's play data and the family of its genre."""
    db = _db()
    try:
        uid = db.execute("select id from user where lower(user_name)=lower(?)", (user,)).fetchone()
        if not uid:
            raise ValueError(f"unknown Navidrome user {user!r}")
        uid = uid[0]
        songs: dict[str, dict] = {}
        for mid, path, title, artist, album, year, tags, dur, created in db.execute(
                "select id, path, title, artist, album, year, tags, duration, created_at "
                "from media_file where missing=0"):
            genres = [g["value"] for g in json.loads(tags or "{}").get("genre", [])]
            songs[mid] = dict(id=mid, path=path, title=title or "", artist=artist or "",
                              album=album or "", year=year or 0, genres=genres,
                              fam=family_of(genres), dur=int(dur or 0),
                              added=_day(created), plays=0, last="", star=False,
                              recent=0)
        for mid, pc, lp, st in db.execute(
                "select item_id, play_count, play_date, starred from annotation "
                "where user_id=? and item_type='media_file'", (uid,)):
            if mid in songs:
                songs[mid].update(plays=pc or 0, last=_day(lp), star=bool(st))
        since = int(time.time()) - 30 * 86400
        for mid, n in db.execute(
                "select media_file_id, count(*) from scrobbles where user_id=? and "
                "submission_time>=? group by media_file_id", (uid, since)):
            if mid in songs:
                songs[mid]["recent"] = n
        return songs
    finally:
        db.close()


def profile(songs: dict[str, dict]) -> list[dict]:
    plays = Counter()
    artists: dict[str, Counter] = defaultdict(Counter)
    for s in songs.values():
        if s["plays"] and s["fam"]:
            plays[s["fam"]] += s["plays"]
            artists[s["fam"]][first_artist(s["artist"])] += s["plays"]
    total = sum(plays.values()) or 1
    return [dict(family=f, plays=n, share=n / total,
                 artists=[a for a, _ in artists[f].most_common(8)])
            for f, n in plays.most_common()]


def quotas(prof: list[dict], count: int, top: int = 12) -> dict[str, int]:
    """Split `count` over the top families by their share (largest remainder)."""
    fams = [p for p in prof if p["family"] != OTHER][:top]
    total = sum(p["share"] for p in fams) or 1
    raw = {p["family"]: count * p["share"] / total for p in fams}
    out = {f: int(v) for f, v in raw.items()}
    rest = count - sum(out.values())
    for f in sorted(raw, key=lambda f: raw[f] - out[f], reverse=True)[:rest]:
        out[f] += 1
    return {f: n for f, n in out.items() if n > 0}


# ---------------------------------------------------------------- Deezer

_dz_lock = threading.Lock()
_dz_last = [0.0]


def _dz(path: str, **params) -> dict:
    url = "https://api.deezer.com" + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    for attempt in range(5):
        with _dz_lock:  # Deezer allows 50 requests per 5 seconds
            wait = _dz_last[0] + 0.12 - time.time()
            if wait > 0:
                time.sleep(wait)
            _dz_last[0] = time.time()
        try:
            # Deezer now and then lets a request hang; a quick retry beats waiting.
            with urllib.request.urlopen(url, timeout=5) as r:
                data = json.load(r)
        except Exception:
            time.sleep(1 + attempt)
            continue
        if isinstance(data, dict) and data.get("error"):
            if data["error"].get("code") == 4:  # quota
                time.sleep(5)
                continue
            return {}
        return data
    return {}


_artist_cache: dict[str, int | None] = {}


def dz_artist_id(name: str) -> int | None:
    key = _simplify(name)
    if key in _artist_cache:
        return _artist_cache[key]
    found = None
    for a in _dz("/search/artist", q=name, limit=5).get("data", []):
        if _simplify(a.get("name", "")) == key:
            found = a["id"]
            break
    _artist_cache[key] = found
    return found


def candidates_for(family: str, seeds: list[str], want: int, known: set[str],
                   progress=lambda msg: None) -> list[dict]:
    """Top tracks of the seeds' related artists, minus what is already here."""
    artists: dict[int, str] = {}
    used = 0
    for name in seeds:
        aid = dz_artist_id(name)
        if not aid:
            continue
        used += 1
        artists.setdefault(aid, name)
        # Fewer related artists per seed for small runs: five favourites with
        # eight neighbours each say more about a taste than one with forty.
        for rel in _dz(f"/artist/{aid}/related", limit=8 if want < 40 else 25).get("data", []):
            artists.setdefault(rel["id"], rel["name"])
        if used >= 5 and len(artists) * 4 >= want * 3:
            break
    progress({"k": "artists", "fam": family, "n": len(artists)})
    pool, seen = [], set(known)
    per_artist = 10 if want > 30 else 6
    for aid, name in list(artists.items()):
        for t in _dz(f"/artist/{aid}/top", limit=per_artist).get("data", []):
            artist = (t.get("artist") or {}).get("name") or name
            title = t.get("title_short") or t.get("title") or ""
            k = track_key(artist, title)
            if not title or k in seen:
                continue
            seen.add(k)
            pool.append(dict(artist=artist, title=title, rank=t.get("rank", 0),
                             deezer=t.get("id"), family=family))
        if len(pool) >= want * 3:
            break
    return pool


# ---------------------------------------------------------------- Claude

RULES_FILE = STATE_DIR / "rules.json"
RULES_MAX = 1000


def get_rules(user: str) -> str:
    """The listener's standing rules for Claude ("no carnival songs")."""
    return _read_json(RULES_FILE, {}).get((user or "").lower(), "")


def set_rules(user: str, text: str) -> str:
    with _state_lock:
        text = (text or "").strip()[:RULES_MAX]
        rules = _read_json(RULES_FILE, {})
        if text:
            rules[user.lower()] = text
        else:
            rules.pop(user.lower(), None)
        _write_json(RULES_FILE, rules)
        return text


def _with_rules(prompt: str, user: str | None) -> str:
    rules = get_rules(user) if user else ""
    if not rules:
        return prompt
    return ("My standing rules for every selection. They come before everything else below, "
            "my favourites included - leave out every song that breaks them:\n"
            f"<rules>\n{rules}\n</rules>\n\n" + prompt)


def _claude_pick(prompt: str, what: str, effort: str = "medium",
                 user: str | None = None) -> tuple[list[int], str, str]:
    from pydantic import BaseModel

    class Pick(BaseModel):
        title: str
        description: str
        songs: list[int]

    resp = aigenre.client().messages.parse(
        model=cfg.path("ai.model") or "claude-opus-5-5",
        max_tokens=16000,
        output_config={"effort": effort},
        messages=[{"role": "user", "content": _with_rules(prompt, user)}],
        output_format=Pick,
    )
    _record_usage(what, resp.usage)
    if resp.stop_reason != "end_turn" or resp.parsed_output is None:
        raise RuntimeError(f"Claude stopped with {resp.stop_reason}")
    p = resp.parsed_output
    return p.songs, p.title, p.description


def _taste_lines(songs: dict[str, dict], family: str | None, n: int = 25) -> str:
    fav = [s for s in songs.values() if s["plays"] and (family is None or s["fam"] == family)]
    fav.sort(key=lambda s: (-s["plays"], -s["recent"]))
    return "\n".join(f"- {s['artist']} – {s['title']} ({s['plays']}×)" for s in fav[:n])


# ---------------------------------------------------------------- expand

# One search and one preview per Navidrome account, so people do not wait
# for each other or overwrite each other's preview. Only the downloads share
# the serial queue.
PREVIEW_DIR = STATE_DIR / "previews"
_expands: dict[str, dict] = {}
_expand_lock = threading.Lock()


def _akey(user: str) -> str:
    return (user or "").lower()


def _preview_path(user: str) -> Path:
    return PREVIEW_DIR / (re.sub(r"[^a-z0-9_.-]", "_", _akey(user)) + ".json")


def _migrate_preview() -> None:
    """Before 2.0 settled, one preview.json served everybody."""
    if PREVIEW_FILE.exists():
        old = _read_json(PREVIEW_FILE, {})
        if old.get("user") and not _preview_path(old["user"]).exists():
            _write_json(_preview_path(old["user"]), old)
        PREVIEW_FILE.unlink(missing_ok=True)


def _state(user: str) -> dict:
    """The live state for `user`; call with _expand_lock held."""
    k = _akey(user)
    if k not in _expands:
        _migrate_preview()
        saved = _read_json(_preview_path(user), {})
        _expands[k] = {"running": False, "user": user, **saved}
    return _expands[k]


def expand_state(user: str) -> dict:
    with _expand_lock:
        st = dict(_state(user))
    st.pop("partial", None)
    return st


def _save_preview(st: dict) -> None:
    keep = {k: st.get(k) for k in ("user", "count", "picks", "cost", "log", "queued", "error")}
    _write_json(_preview_path(st["user"]), keep)


def _taken(user: str) -> set[str]:
    """Songs waiting in other people's previews or being picked for them
    right now: two searches at once must not choose the same song."""
    keys: set[str] = set()
    with _expand_lock:
        for p in PREVIEW_DIR.glob("*.json") if PREVIEW_DIR.exists() else []:
            if p != _preview_path(user) and _akey(p.stem) not in _expands:
                keys |= {track_key(c["artist"], c["title"])
                         for c in _read_json(p, {}).get("picks") or []}
        for k, st in _expands.items():
            if k != _akey(user):
                for c in (st.get("picks") or []) + (st.get("partial") or []):
                    keys.add(track_key(c["artist"], c["title"]))
    return keys


def confirm(user: str) -> list[dict]:
    """Takes the preview out of the state, so it can be sent off only once."""
    with _expand_lock:
        st = _state(user)
        picks = st.get("picks") or []
        st["picks"] = []
        st["queued"] = len(picks)
        _save_preview(st)
    return picks


def start_expand(user: str, count: int, families: list[str] | None = None,
                 requested_by: str | None = None) -> bool:
    """Searches in the background and queues what it found right away.

    There used to be a preview to go through first. Nobody reads through 500
    suggestions, and it meant waiting for the search to finish before the
    downloads could start. `requested_by` is the Nightshift user the
    downloads run under; `user` is the Navidrome account they are for.
    """
    with _expand_lock:
        st = _state(user)
        if st.get("running"):
            return False
        st.clear()
        st.update(running=True, user=user, count=count, log=[], picks=[], partial=[],
                  started=int(time.time()), error=None, cost=0.0, queued=0,
                  progress=0.0)
    threading.Thread(target=_run_expand, args=(user, count, families, requested_by or user),
                     daemon=True).start()
    return True


def _progress(user: str):
    def f(frac: float):
        with _expand_lock:
            _state(user)["progress"] = round(min(max(frac, 0.0), 1.0), 3)
    return f


def _say(user: str):
    def f(msg: str):
        with _expand_lock:
            _state(user).setdefault("log", []).append(msg)
    return f


def _chosen(user: str):
    def f(picks: list[dict]):
        with _expand_lock:
            _state(user).setdefault("partial", []).extend(picks)
    return f


def propose(user: str, count: int, families: list[str] | None = None,
            say=lambda m: None, progress=lambda frac: None,
            taken=lambda: set(), announce=lambda picks: None) -> list[dict]:
    """New songs for `user`: `count` of them, split by the listening profile."""
    songs = library(user)
    prof = profile(songs)
    if families:
        prof = [p for p in prof if p["family"] in families]
    split = quotas(prof, count)
    say({"k": "split", "split": ", ".join(f"{f} {n}" for f, n in split.items())})
    known = {track_key(s["artist"], s["title"]) for s in songs.values()}
    known |= set(_read_json(HISTORY_FILE, {}).get("proposed", []))

    picks: list[dict] = []
    total = len(split) or 1
    progress(0.02)
    for step, (fam, want) in enumerate(split.items()):
        fam_prof = next(p for p in prof if p["family"] == fam)
        known |= taken()
        lib_artists = Counter(first_artist(s["artist"]) for s in songs.values() if s["fam"] == fam)
        seeds = fam_prof["artists"] + [a for a, _ in lib_artists.most_common(60)
                                      if a not in fam_prof["artists"]]
        pool = candidates_for(fam, seeds, want, known, progress=say)
        progress((step + 0.6) / total)
        if not pool:
            say({"k": "none", "fam": fam})
            continue
        rules = get_rules(user)
        if len(pool) <= want and not rules:
            chosen = pool
        else:
            pool.sort(key=lambda c: -c["rank"])
            pool = pool[:min(len(pool), max(want * 3, 60), 3000)]
            rows = "\n".join(f"{i}\t{c['artist']}\t{c['title']}\t{c['rank']}"
                             for i, c in enumerate(pool))
            # With rules, fewer songs beat songs that break them.
            how_many = f"up to {want}" if rules else f"exactly {want}"
            prompt = (
                f"I want to add {want} new {fam} songs to my music library. These are the "
                f"{fam} songs I listen to most:\n{_taste_lines(songs, fam)}\n\n"
                f"Choose {how_many} songs from the candidate list below that fit my taste "
                "best - the same style, energy and scene as my favourites, not just the most "
                "popular ones. At most "
                f"{max(2, want // 15)} songs per artist. Skip covers, karaoke, sped-up/slowed "
                "re-uploads and obvious duplicates. Return the nr values. Title and description "
                "may stay short.\n\nnr\tartist\ttitle\tdeezer_popularity\n" + rows)
            idx, _, _ = _claude_pick(prompt, f"expand:{fam}", user=user)
            chosen = [pool[i] for i in dict.fromkeys(idx) if 0 <= i < len(pool)][:want]
        say({"k": "chosen", "fam": fam, "n": len(chosen), "of": len(pool)})
        picks += chosen
        known |= {track_key(c["artist"], c["title"]) for c in chosen}
        announce(chosen)
        progress((step + 1) / total)
    return picks


def _run_expand(user, count, families, requested_by):
    say = _say(user)
    try:
        _spent.usd = 0.0
        picks = propose(user, count, families, say=say, progress=_progress(user),
                        taken=lambda: _taken(user), announce=_chosen(user))
        run_id = None
        if picks:
            run_id, _ = queue_run(picks, requested_by, user)
            say({"k": "queued", "n": len(picks)})
        else:
            say({"k": "done", "n": 0})
        with _expand_lock:
            _state(user).update(picks=[], queued=len(picks), run_id=run_id,
                                cost=round(_spent.usd, 3))
    except Exception as e:
        with _expand_lock:
            _state(user)["error"] = str(e)
    finally:
        with _expand_lock:
            st = _state(user)
            st["running"] = False
            st.pop("partial", None)
            _save_preview(st)


def drop_pick(user: str, index: int) -> None:
    with _expand_lock:
        st = _state(user)
        if 0 <= index < len(st.get("picks") or []):
            st["picks"].pop(index)
            _save_preview(st)


def remember(picks: list[dict]) -> None:
    with _state_lock:
        hist = _read_json(HISTORY_FILE, {})
        proposed = set(hist.get("proposed", []))
        proposed |= {track_key(c["artist"], c["title"]) for c in picks}
        hist["proposed"] = sorted(proposed)
        _write_json(HISTORY_FILE, hist)


def _song_dict(hit: dict, deezer_id) -> dict:
    """A spotDL save-file entry built from a Spotify search hit.

    Handing spotDL bare track links made it ask Spotify three more times per
    song (track, album, artist) - about 25 seconds each on the free client,
    ten minutes for a package of forty. The search hit already carries name,
    artists, album and cover; what it lacks (release date, track count,
    ISRC) comes from Deezer, which answers in a fraction of a second. Playlist
    downloads were always fast for the same reason: one page of a playlist
    brings full metadata for a hundred songs.
    """
    alb = hit.get("album") or {}
    dz = _dz(f"/track/{deezer_id}") if deezer_id else {}
    dz_alb = _dz(f"/album/{dz['album']['id']}") if dz.get("album", {}).get("id") else {}
    date = (dz.get("release_date") or dz_alb.get("release_date")
            or alb.get("release_date") or "")
    if date.startswith("0000"):
        date = ""
    cover = ((alb.get("images") or [{}])[0].get("url") or "").replace(
        "ab67616d00001e02", "ab67616d0000b273")  # 300 px -> 640 px
    album_artists = alb.get("artists") or hit["artists"]
    isrc = (hit.get("external_ids") or {}).get("isrc") or dz.get("isrc") or None
    return dict(
        name=hit["name"],
        artists=[a["name"] for a in hit["artists"]],
        artist=hit["artists"][0]["name"],
        artist_id=hit["artists"][0].get("id"),
        album_id=alb.get("id"),
        album_name=alb.get("name") or dz.get("album", {}).get("title") or hit["name"],
        album_artist=album_artists[0]["name"],
        album_type=alb.get("album_type"),
        copyright_text=None,
        genres=[],
        # The search hit says 1 for every track and disc - Deezer knows better.
        disc_number=dz.get("disk_number") or hit.get("disc_number") or 1,
        disc_count=1,
        duration=int((hit.get("duration_ms") or 0) / 1000) or int(dz.get("duration") or 0),
        year=int(date[:4]) if date[:4].isdigit() else 0,
        date=date,
        track_number=dz.get("track_position") or hit.get("track_number") or 1,
        tracks_count=alb.get("total_tracks") or dz_alb.get("nb_tracks") or 1,
        isrc=isrc,
        song_id=hit["id"],
        explicit=bool(hit.get("explicit")),
        publisher=dz_alb.get("label") or "",
        url=hit["external_urls"]["spotify"],
        cover_url=cover or None,
        popularity=hit.get("popularity"),
    )


def _deezer_song(deezer_id) -> dict | None:
    """A spotDL save-file entry straight from Deezer, without asking Spotify.

    The free Spotify client throttles every request to several seconds - a
    search took up to 15 s under load - and the picks come from Deezer
    anyway. spotDL only needs the metadata to find the audio on YouTube Music
    and to tag the file; the link is just written into the tags.
    """
    t = _dz(f"/track/{deezer_id}")
    if not t.get("title") or not t.get("duration"):
        return None
    alb = _dz(f"/album/{t['album']['id']}") if t.get("album", {}).get("id") else {}
    artists = [c["name"] for c in t.get("contributors") or [] if c.get("name")] \
        or [t["artist"]["name"]]
    date = t.get("release_date") or alb.get("release_date") or ""
    if date.startswith("0000"):
        date = ""
    album_artist = (alb.get("artist") or {}).get("name") or artists[0]
    return dict(
        name=t["title"],
        artists=artists,
        artist=artists[0],
        artist_id=str((t.get("artist") or {}).get("id") or ""),
        album_id=str(t["album"].get("id") or ""),
        album_name=t["album"].get("title") or alb.get("title") or t["title"],
        album_artist=album_artist,
        album_type=alb.get("record_type"),
        copyright_text=None,
        genres=[],
        disc_number=t.get("disk_number") or 1,
        disc_count=1,
        duration=int(t["duration"]),
        year=int(date[:4]) if date[:4].isdigit() else 0,
        date=date,
        track_number=t.get("track_position") or 1,
        tracks_count=alb.get("nb_tracks") or 1,
        isrc=t.get("isrc") or None,
        song_id=str(t["id"]),
        explicit=bool(t.get("explicit_lyrics")),
        publisher=alb.get("label") or "",
        url=t.get("link") or f"https://www.deezer.com/track/{t['id']}",
        cover_url=t["album"].get("cover_xl") or alb.get("cover_xl"),
        popularity=None,
    )


def spotify_songs(picks: list[dict], say=lambda m: None) -> list[dict]:
    """spotDL entries for the picks: from Deezer, Spotify only as a fallback."""
    songs, sp = [], None
    for i, c in enumerate(picks):
        song = None
        if c.get("deezer"):
            try:
                song = _deezer_song(c["deezer"])
            except Exception:
                song = None
        if song is None:
            if sp is None:
                from .spotify import _spotify_client
                sp = _spotify_client()
            song = _spotify_song(sp, c)
        if song:
            songs.append(song)
        if i % 50 == 49:
            say(f"{i + 1}/{len(picks)} looked up, {len(songs)} found")
    return songs


def _spotify_song(sp, c: dict) -> dict | None:
    q = f'track:"{c["title"]}" artist:"{first_artist(c["artist"])}"'
    try:
        items = sp.search(q, type="track", limit=5)["tracks"]["items"]
    except Exception:
        items = []
    want = track_key(c["artist"], c["title"])
    hit = next((t for t in items
                if track_key(t["artists"][0]["name"], t["name"]) == want), None)
    hit = hit or next((t for t in items if _simplify(t["artists"][0]["name"])
                       == _simplify(first_artist(c["artist"]))), None)
    if not hit:
        return None
    try:
        return _song_dict(hit, c.get("deezer"))
    except Exception:
        return None


RUN_FILE = STATE_DIR / "run.json"   # before runs/ - moved there on first look
RUNS_DIR = STATE_DIR / "runs"
RUN_KEEP = 86400  # a finished run stays on show for a day


def _run_path(run_id: str) -> Path:
    return RUNS_DIR / f"{re.sub(r'[^A-Za-z0-9_-]', '_', run_id)}.json"


def run_states(user: str | None = None) -> list[dict]:
    """The library-growth runs as a whole: every package adds to its run.

    The queue only knows the package that is running, forty songs at a time;
    this is what tells how far the 2000 are. Several people can have a run
    waiting; they go through the queue one after the other. `user` (a login)
    limits it to the runs that login asked for.
    """
    from .jobs import queued_kwargs
    if RUN_FILE.exists():
        old = _read_json(RUN_FILE, {})
        if old.get("id"):
            _write_json(_run_path(old["id"]), old)
        RUN_FILE.unlink(missing_ok=True)
    live = {k.get("run_id") for k in queued_kwargs()}
    runs = []
    for f in RUNS_DIR.glob("*.json") if RUNS_DIR.exists() else []:
        run = _read_json(f, {})
        if not run.get("id"):
            continue
        if run.get("finished") and time.time() - run["finished"] > RUN_KEEP:
            continue
        if user and (run.get("user") or "").lower() != user.lower():
            continue
        if not run.get("finished"):
            # A restart empties the queue; the file alone would claim it still runs.
            run["stalled"] = run["id"] not in live
            run["waiting"] = not run["stalled"] and not run.get("done_packages") \
                and not run.get("current")
            # The package that is running counts in part, so the bar moves
            # song by song instead of one jump per forty. `checked` in the
            # file stays the count of finished packages.
            if run.get("current") and not run["stalled"]:
                size = int(run.get("current_size") or 0)
                frac = min(max(float(run.get("current_frac") or 0), 0.0), 1.0)
                run["checked"] = run.get("checked", 0) + min(int(frac * size), max(size - 1, 0))
        runs.append(run)
    runs.sort(key=lambda r: r.get("started") or 0)
    return runs


_run_lock = threading.Lock()


def _run_update(run_id: str | None, **changes) -> None:
    if not run_id:
        return
    with _run_lock:
        path = _run_path(run_id)
        run = _read_json(path, {})
        if run.get("id") != run_id:
            return
        for k, v in changes.items():
            if k.startswith("+"):
                run[k[1:]] = run.get(k[1:], 0) + v
            else:
                run[k] = v
        _write_json(path, run)


def queue_run(picks: list[dict], requested_by: str, account: str) -> tuple[str, int]:
    """Puts confirmed picks in the serial queue: one entry per 40 songs.

    Each entry looks its songs up and downloads them right away. Looking all
    of them up first kept a 2000-song run busy for over an hour before the
    first download started. Returns the run id and the queue position of its
    first package.
    """
    from .jobs import enqueue, new_job
    remember(picks)
    run_id = f"{int(time.time())}-{secrets.token_hex(3)}"
    chunks = [picks[i:i + 40] for i in range(0, len(picks), 40)]
    _write_json(_run_path(run_id), dict(
        id=run_id, user=requested_by, account=account, started=time.time(),
        finished=None, total=len(picks), packages=len(chunks), done_packages=0,
        checked=0, loaded=0, missing=0, current=None, package_times=[]))
    first = None
    for n, chunk in enumerate(chunks, 1):
        jid, _ = new_job()
        pos = enqueue(jid, run_chunk, chunk, requested_by,
                      label=f"Entdecken {n}/{len(chunks)}",
                      kwargs={"run_id": run_id, "n": n})
        first = pos if first is None else first
    return run_id, first or 0


class _Tap:
    """Stands in for a job's event queue and keeps the final event.

    `on_progress` hears the package's own percentage (0-100), the one its
    console bar shows.
    """

    def __init__(self, q, on_progress=None):
        self._q, self.last, self._on_progress = q, None, on_progress

    def put(self, ev, *a, **kw):
        if ev.get("type") in ("done", "error"):
            self.last = ev
        elif self._on_progress and isinstance(ev.get("progress"), (int, float)):
            self._on_progress(ev["progress"])
        return self._q.put(ev, *a, **kw)

    def __getattr__(self, name):
        return getattr(self._q, name)


def run_chunk(job_id: str, chunk: list[dict], requested_by: str,
              run_id: str | None = None, n: int | None = None):
    from .jobs import emit, jobs
    from .spotify import run_spotify_download
    started = time.time()
    _run_update(run_id, current=n, current_started=started,
                current_size=len(chunk), current_frac=0.0)
    last = {"t": 0.0, "frac": 0.0}

    def on_progress(pct):
        # Written at most every two seconds: forty songs, forty events.
        frac = min(max(pct / 100.0, 0.0), 1.0)
        now = time.time()
        if frac > last["frac"] and now - last["t"] >= 2:
            last.update(t=now, frac=frac)
            _run_update(run_id, current_frac=round(frac, 3))

    tap = _Tap(jobs[job_id], on_progress if run_id else None) if job_id in jobs else None
    if tap:
        jobs[job_id] = tap
    loaded = 0
    try:
        songs = spotify_songs(chunk)
        if not songs:
            if tap:
                emit(tap, "error", message="None of the songs were found")
            return
        # A save file instead of track links: spotDL takes the metadata as it
        # is and goes straight to downloading (see _deezer_song).
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        save = STATE_DIR / f"paket-{job_id}.spotdl"
        save.write_text(json.dumps(songs, ensure_ascii=False))
        try:
            run_spotify_download(job_id, str(save), None, False, requested_by, True)
        finally:
            save.unlink(missing_ok=True)
        if tap and tap.last and tap.last.get("type") == "done":
            loaded = min(int(tap.last.get("total_tracks") or 0), len(chunk))
    finally:
        took = round(time.time() - started)
        with _run_lock:
            path = _run_path(run_id) if run_id else None
            run = _read_json(path, {}) if path else {}
            if run.get("id") == run_id and run_id:
                run["done_packages"] = run.get("done_packages", 0) + 1
                run["checked"] = run.get("checked", 0) + len(chunk)
                run["loaded"] = run.get("loaded", 0) + loaded
                run["missing"] = run.get("missing", 0) + len(chunk) - loaded
                run["package_times"] = (run.get("package_times") or [])[-9:] + [took]
                run["current"] = None
                run["current_frac"] = 0.0
                if run["done_packages"] >= run.get("packages", 0):
                    run["finished"] = time.time()
                _write_json(path, run)


# ---------------------------------------------------------------- playlists

KINDS = ("genre", "prompt", "monthly", "weekly", "rediscover", "rotation")
# Built from the listening data alone - these work without Claude.
NO_AI_KINDS = ("rediscover", "rotation")


def list_playlists(user: str | None = None) -> list[dict]:
    pls = _read_json(PLAYLISTS_FILE, [])
    return [p for p in pls if user is None or p["user"].lower() == user.lower()]


def save_playlist(p: dict) -> dict:
    with _state_lock:
        pls = _read_json(PLAYLISTS_FILE, [])
        if not p.get("id"):
            p["id"] = secrets.token_hex(4)
            p.setdefault("created", int(time.time()))
            pls.append(p)
        else:
            pls = [p if x["id"] == p["id"] else x for x in pls]
        _write_json(PLAYLISTS_FILE, pls)
        return p


def delete_playlist(pid: str) -> dict | None:
    with _state_lock:
        pls = _read_json(PLAYLISTS_FILE, [])
        gone = next((p for p in pls if p["id"] == pid), None)
        _write_json(PLAYLISTS_FILE, [p for p in pls if p["id"] != pid])
        if gone:
            f = Path(cfg.library.music_root) / gone.get("file", "")
            if gone.get("file") and f.is_file():
                target = Path(cfg.library.music_root) / ".geloeschte-playlists"
                target.mkdir(exist_ok=True)
                (target / ".ndignore").touch()
                f.replace(target / f.name)
        return gone


def default_title(p: dict) -> str:
    if p["kind"] == "prompt":
        return p.get("prompt", "")[:60]
    return T.t(p.get("lang"), "title." + p["kind"], genre=T.family(p.get("lang"), p.get("genre", "")))


def due(p: dict, now: float | None = None) -> bool:
    now = now or time.time()
    last = p.get("last_run") or 0
    if p.get("schedule") == "weekly":
        return now - last >= 6.5 * 86400
    if p.get("schedule") == "monthly":
        a, b = dt.date.fromtimestamp(last), dt.date.fromtimestamp(now)
        return (a.year, a.month) != (b.year, b.month)
    return False


def _pool(p: dict, songs: dict[str, dict]) -> list[dict]:
    kind, all_ = p["kind"], list(songs.values())
    prof = profile(songs)
    top = {x["family"] for x in prof[:8]}
    if kind == "genre":
        pool = [s for s in all_ if s["fam"] == p["genre"]]
    elif kind == "monthly":
        recent = [s for s in all_ if s["recent"]]
        fams = Counter(s["fam"] for s in recent for _ in range(s["recent"]))
        mfams = {f for f, _ in fams.most_common(5)}
        fresh = [s for s in all_ if not s["plays"] and s["fam"] in mfams]
        random.shuffle(fresh)
        pool = recent + fresh[:1000]
    elif kind == "weekly":
        fresh = [s for s in all_ if not s["plays"] and s["fam"] in top]
        fresh.sort(key=lambda s: s["added"], reverse=True)
        pool = fresh[:800]
    elif kind == "prompt":
        fams = p.get("families") or [x["family"] for x in prof[:6]]
        pool = [s for s in all_ if s["fam"] in fams]
    else:
        pool = []
    if len(pool) > 2500:  # keep favourites, sample the rest
        pool.sort(key=lambda s: -s["plays"])
        head, tail = pool[:1200], pool[1200:]
        pool = head + random.sample(tail, 1300)
    return pool


def build(p: dict) -> dict:
    """Builds one playlist, writes its m3u8 and returns the updated definition."""
    songs = library(p["user"])
    size = int(p.get("size") or 50)
    title = p.get("title") or default_title(p)
    note = ""

    if p["kind"] == "rediscover":
        cut = (dt.date.today() - dt.timedelta(days=90)).isoformat()
        old = [s for s in songs.values() if s["plays"] >= 3 and s["last"] and s["last"] < cut]
        old.sort(key=lambda s: -s["plays"])
        chosen = old[:size * 2]
        random.shuffle(chosen)
        chosen = chosen[:size]
        note = T.t(p.get("lang"), "note.rediscover")
    elif p["kind"] == "rotation":
        hot = sorted((s for s in songs.values() if s["recent"]),
                     key=lambda s: (-s["recent"], -s["plays"]))
        chosen = hot[:size]
        note = T.t(p.get("lang"), "note.rotation")
    else:
        if p["kind"] == "prompt" and not p.get("families"):
            p["families"] = pick_families(p["prompt"], profile(songs))
        pool = _pool(p, songs)
        if not pool:
            raise ValueError("No matching songs in the library")
        rows = "\n".join(
            f"{i}\t{s['artist']}\t{s['title']}\t{s['year'] or ''}\t{'/'.join(s['genres'])}"
            f"\t{s['plays']}\t{s['recent']}\t{s['last']}\t{s['added']}"
            for i, s in enumerate(pool))
        goal = {
            "genre": f"„{title}“: my best {p['genre']} songs. About 60 % songs I demonstrably love "
                     "(many plays, played recently), about 40 % songs I rarely or never played that "
                     "fit my taste in this genre.",
            "monthly": "My mix of the month: mostly what I played in the last 30 days (column "
                       "plays_30d), plus about a third unplayed songs that fit this month's mood.",
            "weekly": "My weekly discoveries: only songs I have never played (all of the list), "
                      "chosen to match my taste as closely as possible. Prefer recently added ones.",
            "prompt": f"A playlist for this request: „{p['prompt']}“. Use my favourites where they "
                      "fit and fill up with matching songs I rarely play.",
        }[p["kind"]]
        prompt = (
            f"Build a playlist of exactly {size} songs from my music library.\n{goal}\n"
            "At most 3 songs per artist, no two versions of the same song. Order the songs so "
            "the playlist flows well. Give a short title and a one-sentence description, "
            f"both in {T.t(p.get('lang'), 'language')}, and the nr values in playing order.\n\n"
            f"My overall favourites for context:\n{_taste_lines(songs, None, 20)}\n\n"
            "nr\tartist\ttitle\tyear\tgenre\tplays_total\tplays_30d\tlast_played\tadded\n" + rows)
        idx, ai_title, note = _claude_pick(prompt, f"playlist:{p['kind']}", user=p["user"])
        chosen = [pool[i] for i in dict.fromkeys(idx) if 0 <= i < len(pool)][:size]
        if p["kind"] == "prompt" and not p.get("title"):
            title = ai_title

    if not chosen:
        raise ValueError("No songs chosen")
    name = p.get("file") or f"ki-{p['id']}.m3u8"
    target = Path(cfg.library.music_root) / name
    with open(target.with_suffix(".tmp"), "w", encoding="utf-8") as f:
        f.write(f"#EXTM3U\n#PLAYLIST:{title}\n")
        for s in chosen:
            f.write(f"#EXTINF:{s['dur']},{s['artist']} - {s['title']}\n{s['path']}\n")
    target.with_suffix(".tmp").replace(target)
    p.update(file=name, last_run=int(time.time()), last_title=title, last_note=note,
             last_count=len(chosen), last_error=None)
    save_playlist(p)
    _after_write(p, title, str(target), describe(p, note))
    return p


def describe(p: dict, note: str) -> str:
    """The text Navidrome shows under the playlist, in place of
    "Auto-imported from '<file>'"."""
    note = (note or "").strip()
    if note and not note.endswith((".", "!", "?", "…")):
        note += "."
    sched = p.get("schedule") if p.get("schedule") in ("weekly", "monthly") else "once"
    return f"{note} {T.t(p.get('lang'), 'by.' + sched)}".strip()


def pick_families(prompt: str, prof: list[dict]) -> list[str]:
    from pydantic import BaseModel

    class Fams(BaseModel):
        families: list[str]

    names = [x["family"] for x in prof] or [f for f, _ in FAMILIES]
    resp = aigenre.client().messages.parse(
        model=cfg.path("ai.model") or "claude-opus-5-5", max_tokens=2000,
        output_config={"effort": "low"},
        messages=[{"role": "user", "content":
                   f"Which of these genre families fit the playlist request „{prompt}“? "
                   f"Answer with 1-4 names exactly as written: {', '.join(names)}"}],
        output_format=Fams)
    _record_usage("playlist:families", resp.usage)
    got = [f for f in (resp.parsed_output.families if resp.parsed_output else []) if f in names]
    return got or names[:4]


def _after_write(p: dict, title: str, path: str, comment: str = "") -> None:
    """Tell Navidrome: scan, then hand the playlist to its user and give it
    its description."""
    from . import navidrome, oneshot
    oneshot.relock(path)
    scan()
    owner = nd_user_id(p["user"])
    first_admin = None
    try:
        with _db() as db:
            first_admin = db.execute("select id from user where is_admin=1 "
                                     "order by created_at limit 1").fetchone()[0]
    except Exception:
        pass
    if not navidrome.enabled():
        return

    def settle():
        if owner and owner != first_admin:
            navidrome.apply_playlist_settings(title, owner, path)
        navidrome.set_comment(title, comment, path)
        give_cover(p, title, path)
    threading.Thread(target=settle, daemon=True).start()


# The palettes of covers.PALETTES in the order a listener's playlists take
# them: neighbours in this list are far apart in colour.
_COVER_ORDER = (8, 3, 5, 10, 1, 4, 0, 6, 2, 9, 7, 11)


def give_cover(p: dict, title: str, path: str, replace: bool = False) -> bool:
    """Draws the playlist's cover and hands it to Navidrome.

    The colours are picked once - the first palette none of the listener's
    other playlists has - and stay; the picture is drawn again only when the
    playlist's name in Navidrome is no longer the one on it or the drawing
    has changed (covers.DESIGN). A picture somebody uploaded in its place is
    left alone (navidrome.set_cover) - `replace` puts ours there all the
    same, for an owner who asks for it.
    """
    from . import covers, navidrome
    if not navidrome.enabled():
        return False
    colours = p.get("cover_colours")
    if colours is None:
        taken = {x.get("cover_colours") for x in list_playlists(p["user"]) if x["id"] != p["id"]}
        colours = next((c for c in _COVER_ORDER if c not in taken),
                       _COVER_ORDER[len(taken) % len(_COVER_ORDER)])
    ours = {"image": p.get("cover"), "hash": p.get("cover_hash"), "name": p.get("cover_title"),
            "design": p.get("cover_design")}
    try:
        ok, _, info = navidrome.set_cover(title, lambda name: covers.jpeg(name, colours), path, ours,
                                          design=covers.DESIGN, replace=replace)
    except Exception as e:
        print(f"Playlist cover for \u201c{title}\u201d failed - {e}")
        return False
    if ok:
        # A picture of somebody's own in its place: remembered, so the daily
        # pass does not ask again.
        new = dict(cover=info["image"], cover_hash=info["hash"], cover_title=info["name"],
                   cover_design=info["design"], cover_colours=colours,
                   cover_own=False) if info else dict(cover=None, cover_own=True)
        if any(p.get(k) != v for k, v in new.items()):
            # Read again: the definition may have been saved meanwhile.
            fresh = next((x for x in list_playlists() if x["id"] == p["id"]), None)
            if fresh is not None:
                fresh.update(new)
                save_playlist(fresh)
            p.update(new)
    return ok


def cover_missing() -> int:
    """Playlists from before there were covers, and covers of an older
    drawing - the playlists made once never come round again by themselves.
    Called with the daily pass."""
    from . import covers
    n = 0
    for p in list_playlists():
        if p.get("cover_own") or not p.get("file") or not p.get("last_title"):
            continue
        if p.get("cover") and p.get("cover_design") == covers.DESIGN:
            continue
        path = str(Path(cfg.library.music_root) / p["file"])
        if Path(path).is_file() and give_cover(p, p["last_title"], path):
            n += 1
    return n


def scan() -> bool:
    nd = cfg.navidrome
    if not (nd.enabled and nd.username and nd.password):
        return False
    salt = secrets.token_hex(6)
    q = urllib.parse.urlencode(dict(u=nd.username, s=salt, v="1.16.1", c="nightshift", f="json",
                                    t=hashlib.md5((nd.password + salt).encode()).hexdigest()))
    try:
        with urllib.request.urlopen(nd.url.rstrip("/") + "/rest/startScan?" + q, timeout=15) as r:
            return json.load(r)["subsonic-response"]["status"] == "ok"
    except Exception:
        return False


def run_playlist(job_id: str | None, pid: str):
    """Serial-queue task: build one playlist (after its downloads, if any)."""
    from .jobs import emit, jobs
    q = jobs.get(job_id) if job_id else None
    p = next((x for x in list_playlists() if x["id"] == pid), None)
    if not p:
        return
    try:
        build(p)
        if q:
            emit(q, "done", message=f"\u201c{p['last_title']}\u201d: {p['last_count']} songs", progress=100,
                 title=p["last_title"], count=p["last_count"])
    except Exception as e:
        p.update(last_error=str(e), last_run=int(time.time()))
        save_playlist(p)
        if q:
            emit(q, "error", message=str(e))


def run_due() -> int:
    """Called by the scheduler: queue every refreshing playlist that is due."""
    from .jobs import enqueue
    ai = aigenre.available()
    n = 0
    for p in list_playlists():
        # Without Claude only the kinds built from listening data can refresh.
        if due(p) and (ai or p["kind"] in NO_AI_KINDS):
            enqueue(None, run_playlist, p["id"], label=f"Playlist {p.get('last_title') or p['kind']}")
            n += 1
    return n
