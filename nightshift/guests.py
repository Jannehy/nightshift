"""The version with the guest, when the version with the guest was asked for.

Many songs exist twice: once by the artist alone and once with a guest
("Let Me Down Slowly" and "Let Me Down Slowly (feat. Alessia Cara)"). To
spotDL the two look nearly the same, and of nearly equal results it takes
the one played more often - mostly the one without the guest. Measured on
29.12.2026: the right version stood first in YouTube Music's list, and the
other one was downloaded, under the name of the first. The lengths agree to
the second, so nothing in the file gives it away but the voice.

So spotDL's choice is looked at once more. Only when it contradicts what was
asked for - no guest where one is credited, or a guest where none is - and
only when there is a result of the same title, the same length and the same
artist that does fit, that one is taken instead. Everything else stays as
spotDL decided: YouTube Music often leaves a guest out, and then there is
nothing better to find.

A download from the search page starts from words instead of a link. There
spotDL takes Spotify's first hit, and the same question is asked of it.

spotdl_run.py puts this in place; the functions here do without the network.
"""
from __future__ import annotations

import re
import threading

from .rescue import MAX_SECONDS_APART, _plain, same_title, shares_artist

_CREDIT = re.compile(
    r"[\(\[]\s*(?:feat\.?|ft\.?|featuring|with)\s+([^\)\]]+)[\)\]]"
    r"|\s(?:feat\.?|ft\.?|featuring)\s+(.+?)(?:\s-\s.*)?$", re.I)
_BETWEEN = re.compile(r"\s*(?:,|&|\+|;|/|\bund\b|\band\b)\s*", re.I)


def credited(title: str) -> list[str]:
    """The guests a title names: "Portland (feat. Quavo & Travis Scott)"."""
    m = _CREDIT.search(title or "")
    if not m:
        return []
    return [n for n in _BETWEEN.split(m.group(1) or m.group(2) or "") if _plain(n)]


def _names(name: str, text: str) -> bool:
    name = _plain(name)
    return bool(name) and f" {name} " in f" {_plain(text)} "


def guests(title: str, artists: list[str]) -> list[str]:
    """Everybody on a track besides its main artist."""
    main = _plain(artists[0]) if artists else ""
    out: list[str] = []
    for name in [*artists[1:], *credited(title)]:
        if _plain(name) not in ("", main, *map(_plain, out)):
            out.append(name)
    return out


def fits(title: str, artists: list[str], their_title: str,
         their_artists: list[str]) -> bool:
    """Whether a result is the version asked for, as far as guests go."""
    wanted = guests(title, artists)
    if wanted:
        said = " , ".join([their_title or "", *their_artists])
        return any(_names(name, said) for name in wanted)
    if credited(their_title):
        return False
    # An artist's name may be written as one or as several ("A & B").
    ours = " , ".join(artists)
    return len(their_artists) < 2 or all(_names(a, ours) for a in their_artists)


def better(title: str, artists: list[str], seconds: float, results: list) -> object | None:
    """The first of spotDL's results that is this track in the right version.

    `results` are spotDL Result objects, in YouTube Music's own order."""
    for r in results:
        theirs = list(r.artists or [r.author])
        if (r.verified and r.duration
                and abs(float(r.duration) - float(seconds)) <= MAX_SECONDS_APART
                and same_title(title, r.name) and shares_artist(artists, theirs)
                and fits(title, artists, r.name, theirs)):
            return r
    return None


def queries(title: str, artists: list[str]) -> list[str]:
    """How to ask for the version with the guest, the surest wording first."""
    bare = _CREDIT.sub("", title).strip() or title
    guest = guests(title, artists)[0]
    return [f"{artists[0]} - {bare} (feat. {guest})", f"{artists[0]} {bare} {guest}"]


def review(title: str, artists: list[str], seconds: float, url: str,
           seen: list, search) -> str:
    """The link to download: `url`, or a result that fits where it does not.

    `seen` are the results spotDL chose among; `search(query)` gets more."""
    pick = next((r for r in seen if r.url == url), None)
    if pick is None or not artists or not seconds:
        return url
    wanted = guests(title, artists)
    # Somebody's upload may name the guest too; the release itself is better.
    if (fits(title, artists, pick.name, list(pick.artists or [pick.author]))
            and (pick.verified or not wanted)):
        return url
    found = better(title, artists, seconds, seen)
    if found is None and wanted:
        for words in queries(title, artists):
            found = better(title, artists, seconds, search(words) or [])
            if found:
                break
    return found.url if found else url


def track_for(words: str, items: list[dict]) -> dict | None:
    """Of Spotify's hits for a typed search the one that was meant.

    The first one, unless it has a guest the words do not name or lacks the
    one they do - then the first hit of the same title that is right."""
    if not items:
        return None

    def right(item: dict) -> bool:
        names = [a.get("name") or "" for a in item.get("artists") or []]
        said = " , ".join([item.get("name") or "", *names])
        wanted = credited(words)
        if wanted:
            return any(_names(n, said) for n in wanted)
        return all(_names(n, words) for n in guests(item.get("name") or "", names))

    first = items[0]
    if right(first):
        return first
    main = [a.get("name") or "" for a in (first.get("artists") or [])][:1]
    for item in items[1:]:
        names = [a.get("name") or "" for a in item.get("artists") or []]
        if (same_title(first.get("name") or "", item.get("name") or "")
                and shares_artist(main, names) and right(item)):
            return item
    return first


def install() -> None:
    """Puts both checks into spotDL. A spotDL built differently one day keeps
    its own choice instead of failing."""
    from spotdl.providers.audio.ytmusic import YouTubeMusic
    from spotdl.types.song import Song

    plain_search, plain_results = YouTubeMusic.search, YouTubeMusic.get_results
    song_search = Song.search
    # One provider serves all download threads at once.
    local = threading.local()

    def get_results(self, search_term, *args, **kwargs):
        found = plain_results(self, search_term, *args, **kwargs)
        if getattr(local, "seen", None) is not None:
            local.seen.extend(found)
        return found

    def search(self, song, only_verified=False):
        local.seen = []
        try:
            url = plain_search(self, song, only_verified)
            if not url:
                return url
            try:
                return review(song.name, list(song.artists), song.duration, url,
                              list(local.seen),
                              lambda q: plain_results(self, q, filter="songs",
                                                      ignore_spelling=True, limit=50))
            except Exception:
                return url
        finally:
            local.seen = None

    def search_spotify(search_term):
        found = song_search(search_term)
        try:
            items = found["tracks"]["items"]
            meant = track_for(search_term, items)
            if meant is not None and meant is not items[0]:
                items.remove(meant)
                items.insert(0, meant)
        except Exception:
            pass
        return found

    YouTubeMusic.get_results, YouTubeMusic.search = get_results, search
    Song.search = staticmethod(search_spotify)
