"""A second search for tracks spotDL found no match or no audio for.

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

Since 2.6.4 the search also serves tracks that YouTube refused on every
attempt. spotDL sometimes settles on a listener's upload that is no longer
there and returns to it each time, while the release itself sits next to it
(01.01.2027: four of eight refused tracks). And what finds nothing word for
word is compared once more with two differences allowed: a remaster may be
named on one side only, and a name may carry another subtitle ("H2O: Just Add
Water", sold in Germany as "H2O - Plötzlich Meerjungfrau!"). Length and the
rest of the title have to agree all the same.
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


# "- Remastered", "(2018 Remastered)", "[Remastered Version 2011]": the same
# recording, and the two sites disagree on whether to say so.
_REMASTER = re.compile(
    r"\s*(?:[-–—]|[\(\[])\s*(?:\d{4}\s+)?(?:digital(?:ly)?\s+)?remaster(?:ed)?"
    r"(?:\s+version)?(?:\s+\d{4})?\s*[\)\]]?\s*$", re.I)
_SUBTITLE = re.compile(r":\s|\s[-–—]\s")


def _remaster_free(title: str) -> str:
    title = title or ""
    while True:
        shorter = _REMASTER.sub("", title)
        # A title that is nothing but the word keeps it.
        if shorter == title or not _plain(shorter):
            return title
        title = shorter


def _main_name(artist: str) -> str:
    """"H2O" of "H2O: Just Add Water"; a name without a subtitle as it is."""
    head = _SUBTITLE.split(artist or "", maxsplit=1)[0].strip()
    return head if len(_plain(head)) > 2 else (artist or "")


def nearly_same_title(ours: str, theirs: str) -> bool:
    return same_title(_remaster_free(ours), _remaster_free(theirs))


def nearly_shares_artist(ours: list[str], theirs: list[str]) -> bool:
    return shares_artist([_main_name(a) for a in ours],
                         [_main_name(a) for a in theirs])


def video_id(link: str) -> str:
    m = re.search(r"(?:[?&]v=|youtu\.be/)([\w-]{11})", link or "")
    return m.group(1) if m else ""


def pick(title: str, artists: list[str], seconds: float,
         results: list[dict], avoid: str = "") -> dict | None:
    """The first result that is this track, or None.

    Word for word first; only when that leaves nothing, with the differences
    the two sites are known for. `avoid` is the id of a video that is not
    wanted again.
    """
    results = [r for r in results if not avoid or r.get("videoId") != avoid]
    return (_pick(title, artists, seconds, results, same_title, shares_artist)
            or _pick(title, artists, seconds, results, nearly_same_title,
                     nearly_shares_artist))


def _pick(title: str, artists: list[str], seconds: float, results: list[dict],
          titles_agree, artists_agree) -> dict | None:
    """The first result that passes, or None.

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
        if not titles_agree(title, r.get("title") or ""):
            continue
        names = [a.get("name") or "" for a in (r.get("artists") or [])]
        if not artists_agree(artists, names):
            continue
        if fits(title, artists, r.get("title") or "", names):
            return r
        first = first or r
    return first


def queries(title: str, artists: list[str]) -> list[str]:
    """What to ask YouTube Music, most telling first."""
    main = artists[0] if artists else ""
    bare = _feat_free(title).strip() or title
    plain = f"{_main_name(main)} {_remaster_free(bare)}"
    return list(dict.fromkeys(
        q.strip() for q in (f"{main} {title}", f"{main} {bare}", plain)))


def find(title: str, artists: list[str], seconds: float, search,
         avoid: str = "") -> str | None:
    """A YouTube Music link for the track, or None.

    `search(query)` returns ytmusicapi song results; it is handed in so the
    test can do without the network. `avoid` is a video id not to return.
    """
    if not title or not seconds:
        return None
    for query in queries(title, artists):
        try:
            results = search(query) or []
        except Exception:
            continue
        hit = pick(title, artists, seconds, results, avoid)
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
