"""Spotify's monthly listeners for an artist in the library (Musik app).

Spotify shows the number on every artist page, but no API hands it out.
The page's link preview carries it (on the German page exactly:
"Künstler*in · 175.768 monatliche Hörer*innen.", the text a messenger shows). Asked when the app opens an artist page,
kept for a week.

Which Spotify artist: most files Nightshift loaded carry their Spotify
track link (ID3 WOAS, 73 % of a sample on 07.12.2026). The track's page
lists its artists with their links, in the order of their names, so the
one with this artist's name is certain. Without such a file, spotDL's
search stands in: tracks found by the name, the artist with exactly that
name on them. Slow (2-7 s), so it runs only after the files.
"""
from __future__ import annotations

import html
import json
import os
import re
import sqlite3
import threading
import time
import unicodedata
import urllib.request
from pathlib import Path

from .config import cfg

WEEK = 7 * 24 * 3600
# Nothing found: asked again after three days, not on every visit.
MISS = 3 * 24 * 3600
# Spotify answers link-preview fetchers with the plain page.
AGENT = "facebookexternalhit/1.1"

_lock = threading.Lock()
_search_lock = threading.Lock()


def _cache_path() -> Path:
    return Path(cfg.sync.registry_file).parent / "artist-listeners.json"


def _load() -> dict:
    try:
        with open(_cache_path()) as f:
            return json.load(f)
    except Exception:
        return {}


def _store(key: str, entry: dict) -> None:
    with _lock:
        cache = _load()
        cache[key] = entry
        path = _cache_path()
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w") as f:
            json.dump(cache, f, ensure_ascii=False)
        os.replace(tmp, path)


def _norm(name: str) -> str:
    text = unicodedata.normalize("NFKD", html.unescape(name or "")).casefold()
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^\w]+", " ", text).strip()


def _get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": AGENT, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read(600_000).decode("utf-8", "replace")


def _db():
    path = cfg.path("discover.navidrome_db") or "/navidrome/navidrome.db"
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    conn.execute("PRAGMA query_only=1")
    return conn


def _track_links(artist_id: str, limit: int = 4) -> list[str]:
    """Spotify track links from files of this artist, the artist's own first."""
    try:
        import mutagen
    except ImportError:
        return []
    with _db() as db:
        rows = db.execute("select path from media_file where artist_id = ? limit 16",
                          (artist_id,)).fetchall()
        if len(rows) < 16:
            rows += db.execute("select path from media_file where artist_id != ? and "
                               "participants like ? limit 8",
                               (artist_id, f'%"{artist_id}"%')).fetchall()
    root = cfg.library.music_root.rstrip("/")
    links: list[str] = []
    for (path,) in rows:
        full = path if path.startswith("/") else f"{root}/{path}"
        try:
            tags = (mutagen.File(full) or {}).tags or {}
        except Exception:
            continue
        for value in tags.values():
            m = re.search(r"https://open\.spotify\.com/track/[A-Za-z0-9]+", str(value))
            if m:
                if m.group(0) not in links:
                    links.append(m.group(0))
                break
        if len(links) >= limit:
            break
    return links


def _from_files(artist_id: str, name: str) -> str | None:
    want = _norm(name)
    for link in _track_links(artist_id):
        try:
            page = _get(link)
        except Exception:
            continue
        ids = re.findall(r'<meta name="music:musician" content="https://open\.spotify\.com/artist/([A-Za-z0-9]+)"', page)
        names = re.findall(r'<meta name="music:musician_description" content="([^"]*)"', page)
        parts = [p.strip() for p in html.unescape(names[0]).split(", ")] if names else []
        if len(parts) == len(ids):
            for spotify_id, part in zip(ids, parts):
                if _norm(part) == want:
                    return spotify_id
        elif len(ids) == 1 and names and _norm(names[0]) == want:
            return ids[0]
    return None


def _from_search(name: str) -> str | None:
    """Nightshift's Spotify search finds tracks only: the artist is the one
    named exactly so on most of the tracks it finds."""
    from collections import Counter
    from .spotify import _spotify_client
    want = _norm(name)
    with _search_lock:
        try:
            tracks = _spotify_client().search(name, type="track")["tracks"]["items"]
        except Exception:
            return None
    found = Counter(a.get("id") for t in tracks for a in t.get("artists") or []
                    if a.get("id") and _norm(a.get("name", "")) == want)
    return found.most_common(1)[0][0] if found else None


def _count(text: str) -> int | None:
    """"Künstler*in · 175.768 monatliche Hörer*innen." - the German page has
    the exact number below a million ("28,4 Mio." above), the English one
    only "175.8K monthly listeners"."""
    m = re.search(r"([\d.,]+)\s*(Mio\.|Mrd\.)?\s+monatliche", text)
    if m:
        number, unit = m.group(1), m.group(2)
        if unit:
            # "28,4 Mio." - Spotify rounds from a million on.
            value = float(number.replace(".", "").replace(",", "."))
            return int(round(value * (1e6 if unit == "Mio." else 1e9)))
        return int(number.replace(".", ""))
    m = re.search(r"([\d.,]+)\s*([KMB]?)\s+monthly listeners?", text)
    if not m:
        return None
    value = float(m.group(1).replace(",", ""))
    return int(round(value * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[m.group(2)]))


def _listeners(spotify_id: str) -> int | None:
    page = _get(f"https://open.spotify.com/intl-de/artist/{spotify_id}")
    m = re.search(r'<meta property="og:description" content="([^"]*)"', page)
    return _count(html.unescape(m.group(1))) if m else None


def lookup(artist_id: str, name: str) -> dict:
    key = f"{artist_id}|{_norm(name)}"
    entry = _load().get(key)
    now = time.time()
    if entry and now - entry.get("at", 0) < (WEEK if entry.get("listeners") is not None else MISS):
        return {"listeners": entry.get("listeners"), "spotify": entry.get("spotify")}
    spotify_id = (entry or {}).get("spotify") or _from_files(artist_id, name) or _from_search(name)
    listeners = None
    if spotify_id:
        try:
            listeners = _listeners(spotify_id)
        except Exception:
            # Spotify away for a moment: what there was, without storing.
            return {"listeners": (entry or {}).get("listeners"), "spotify": spotify_id}
    _store(key, {"at": now, "spotify": spotify_id, "listeners": listeners})
    return {"listeners": listeners, "spotify": spotify_id}
