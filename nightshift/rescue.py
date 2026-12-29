"""A second search for tracks spotDL found no match for.

spotDL rejects a YouTube Music result whose artists do not line up with
Spotify's, and Spotify credits people YouTube Music leaves out: the channel
that slowed a song down, a remixer, a featured voice. "Hot Blooded
{slow//reverb}" has three artists there and one here - the title is the same
to the letter, the length differs by a second, and spotDL still drops it
(artist match 65, needed 70; measured 18.12.2026). The request then ended as
"0 tracks processed", every time.

So the test here is a different one, stricter where spotDL is loose and
looser only in that one place: the title has to be the same, the length has
to agree to within a few seconds, and one of Spotify's artists has to be
among the result's. What passes is handed back to spotDL as
"<YouTube Music link>|<Spotify link>", which makes it take that audio and
Spotify's tags.

Measured on 18.12.2026 against the fifteen tracks spotDL had found nothing
for that week: five found, each the same recording; the other ten are on
YouTube Music only in another version (an extended mix, a cut half as long)
and were rightly left alone.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
from pathlib import Path

from .config import cfg

# A slowed or sped-up version differs from the original by far more than
# this; two uploads of the same recording by a second or two.
MAX_SECONDS_APART = 3
# Words in brackets that say which version it is. They may be written
# "Title - Live" on one side and "Title (Live)" on the other, so they are
# compared as words, not as punctuation.
_SPLIT = re.compile(r"[^\w]+", re.UNICODE)


def _plain(text: str) -> str:
    """Lower case, no accents, no punctuation: what two spellings share."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    return " ".join(w for w in _SPLIT.split(text.lower()) if w)


def _feat_free(title: str) -> str:
    """The title without a "(feat. X)" - YouTube Music moves that into the
    artists, Spotify sometimes keeps it in the name."""
    return re.sub(r"[\(\[]\s*(feat\.?|ft\.?|featuring|with)\s[^\)\]]*[\)\]]", " ",
                  title or "", flags=re.I)


def same_title(ours: str, theirs: str) -> bool:
    a, b = _plain(ours), _plain(theirs)
    if a and a == b:
        return True
    a, b = _plain(_feat_free(ours)), _plain(_feat_free(theirs))
    return bool(a) and a == b


def shares_artist(ours: list[str], theirs: list[str]) -> bool:
    mine = {_plain(a) for a in ours if _plain(a)}
    other = {_plain(a) for a in theirs if _plain(a)}
    return bool(mine & other)


def pick(title: str, artists: list[str], seconds: float,
         results: list[dict]) -> dict | None:
    """The first result that is this track, or None.

    `results` are ytmusicapi's song results, best first; the order is
    YouTube Music's own and is kept, so its preferred upload wins among
    equals. A result with the right guests goes before one without them.
    """
    from .guests import fits

    first = None
    for r in results:
        if not r.get("videoId") or not r.get("duration_seconds"):
            continue
        if abs(float(r["duration_seconds"]) - float(seconds)) > MAX_SECONDS_APART:
            continue
        if not same_title(title, r.get("title") or ""):
            continue
        names = [a.get("name") or "" for a in (r.get("artists") or [])]
        if not shares_artist(artists, names):
            continue
        if fits(title, artists, r.get("title") or "", names):
            return r
        first = first or r
    return first


def queries(title: str, artists: list[str]) -> list[str]:
    """What to ask YouTube Music, most telling first."""
    main = artists[0] if artists else ""
    out = [f"{main} {title}".strip()]
    bare = _feat_free(title).strip()
    if bare and bare != title:
        out.append(f"{main} {bare}".strip())
    return out


def find(title: str, artists: list[str], seconds: float, search) -> str | None:
    """A YouTube Music link for the track, or None.

    `search(query)` returns ytmusicapi song results; it is handed in so the
    test can do without the network.
    """
    if not title or not seconds:
        return None
    for query in queries(title, artists):
        try:
            results = search(query) or []
        except Exception:
            continue
        hit = pick(title, artists, seconds, results)
        if hit:
            return f"https://music.youtube.com/watch?v={hit['videoId']}"
    return None


def youtube_music_search():
    """A search function for find(): YouTube Music's song results."""
    from ytmusicapi import YTMusic
    client = YTMusic()

    def search(query: str) -> list[dict]:
        return client.search(query, filter="songs", ignore_spelling=True,
                             limit=20)
    return search


# The nightly sync meets the same unfindable tracks every night. A miss is
# remembered and the track left alone for a week; new uploads do appear, so
# it is not left alone for good.
MISS_SECONDS = 7 * 24 * 3600
_lock = threading.Lock()


def _misses_path() -> Path:
    return Path(cfg.sync.registry_file).parent / "rescue-misses.json"


def _load() -> dict:
    try:
        with open(_misses_path()) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(data: dict) -> None:
    path = _misses_path()
    tmp = path.with_suffix(".tmp")
    try:
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        pass


def missed_recently(track_id: str) -> bool:
    stamp = _load().get(track_id)
    return bool(stamp) and time.time() - float(stamp) < MISS_SECONDS


def note_miss(track_id: str) -> None:
    with _lock:
        data = {k: v for k, v in _load().items()
                if time.time() - float(v) < MISS_SECONDS}
        data[track_id] = time.time()
        _save(data)


def forget_miss(track_id: str) -> None:
    with _lock:
        data = _load()
        if data.pop(track_id, None) is not None:
            _save(data)
