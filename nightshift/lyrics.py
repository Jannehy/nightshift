"""Synced lyrics for the library: an .lrc beside the file, USLT and SYLT inside.

Three forms are wanted, because players disagree about where lyrics live:
a sidecar .lrc with timestamps for players that read one, a plain USLT frame
for everything that only knows ID3, and a SYLT frame carrying the timestamps
in the file itself.

SYLT is what makes a lyric scroll in Navidrome. The sidecar does not: a check
of this library on 02.10.2026 found 6063 tracks whose .lrc sat there unread
while Navidrome showed the flat USLT text. A track is asked about only when
one of the three is missing.

Lrclib is asked first and directly, with the track's length: it is the one
provider that tells recordings of the same song apart. Searched by name only,
an extended mix and its radio edit got the same lyric - on a 6:53 single every
line ran almost five minutes early. The other providers still match by name,
so their hits must fit the track's length too. If nothing synced fits, plain
text still fills the USLT frame. A miss leaves the file alone - half a lyric
is worse than none.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Iterable

try:
    import syncedlyrics
except ImportError:                                   # pragma: no cover
    syncedlyrics = None

try:
    from mutagen.easyid3 import EasyID3
    from mutagen.id3 import ID3, SYLT, USLT
    from mutagen.mp3 import MP3
except ImportError:                                   # pragma: no cover
    EasyID3 = ID3 = SYLT = USLT = MP3 = None

from . import __version__
from .config import cfg

PROVIDERS = ["Lrclib", "Musixmatch", "NetEase"]
# Asked after Lrclib's own lookup by length; they only know names.
OTHER_PROVIDERS = ["Musixmatch", "NetEase"]

LRCLIB = "https://lrclib.net/api"
USER_AGENT = f"Nightshift/{__version__} (https://github.com/Jannehy/nightshift)"
# Lrclib itself matches lengths within two seconds.
DURATION_SLACK = 2.0

# The providers are free services; a short pause keeps a library-wide run from
# looking like an attack.
PAUSE_SECONDS = 0.5

LRC_LINE = re.compile(r"^\[\d+:\d+(?:\.\d+)?\]\s*")
LRC_MARK = re.compile(r"^\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)$")
LRC_ID_TAG = re.compile(r"^\[[a-zA-Z#]+:[^\]]*\]$")


def available() -> bool:
    """Whether lyrics can be fetched at all in this installation."""
    return syncedlyrics is not None and ID3 is not None


def _plain(lrc: str) -> str:
    """The same lyric without its timestamps, for the USLT frame.

    An .lrc may open with id tags - [ar:], [ti:], [length:] and the like.
    They carry no lyric and would otherwise be read out as its first lines.
    """
    lines = [LRC_LINE.sub("", line) for line in lrc.splitlines()]
    return "\n".join(line for line in lines
                     if line.strip() and not LRC_ID_TAG.match(line.strip()))


def _is_synced(text: str) -> bool:
    return bool(LRC_LINE.search(text or ""))


def _marks(lrc: str) -> list[tuple[str, int]]:
    """(text, milliseconds) per timestamped line, as SYLT wants it."""
    out = []
    for line in (lrc or "").splitlines():
        hit = LRC_MARK.match(line.strip())
        if not hit:
            continue
        text = hit.group(3).strip()
        if not text:
            continue
        at = int(int(hit.group(1)) * 60000 + float(hit.group(2)) * 1000)
        out.append((text, at))
    return sorted(out, key=lambda pair: pair[1])


def _has_frame(path: Path, name: str) -> bool:
    try:
        return any(key.startswith(name) for key in ID3(path).keys())
    except Exception:
        return False


def _embed(path: Path, text: str,
           marks: list[tuple[str, int]] | None = None) -> None:
    try:
        audio = MP3(path, ID3=ID3)
        if audio.tags is None:
            audio.add_tags()
        audio.tags.delall("USLT")
        audio.tags.add(USLT(encoding=3, lang="eng", desc="", text=text))
        if marks:
            audio.tags.delall("SYLT")
            # UTF-16 rather than UTF-8: v2.3 does not allow UTF-8, and the
            # SYLT frames already in this library are written that way.
            # format=2 counts in milliseconds, type=1 marks it as lyrics.
            audio.tags.add(SYLT(encoding=1, lang="eng", format=2, type=1,
                                desc="", text=marks))
        # v2.3 on purpose: the rest of the library is written that way, and
        # older players ignore v2.4 frames.
        audio.save(v2_version=3)
    except Exception:
        pass


def _tags(path: Path) -> tuple[str, str, str]:
    """Artist, title and album."""
    try:
        tags = EasyID3(path)
        return (tags.get("artist", [""])[0] or "",
                tags.get("title", [""])[0] or "",
                tags.get("album", [""])[0] or "")
    except Exception:
        return "", "", ""


def _duration(path: Path) -> float | None:
    try:
        length = MP3(path).info.length
        return length if length > 0 else None
    except Exception:
        return None


def _fits(lrc: str, duration: float | None) -> bool:
    """Whether a synced lyric can belong to a recording of this length.

    It must not run past the end, and it must not stop in the first half -
    that is the lyric of a shorter edit. Lrclib's own entries are checked
    too: one for the 6:53 single above carried the 2:33 remix's lyric, its
    last line at 2:19.
    """
    if not duration:
        return True
    marks = _marks(lrc)
    if not marks:
        return False
    last = marks[-1][1] / 1000
    return duration * 0.5 <= last <= duration + DURATION_SLACK


def _lrclib_get(endpoint: str, params: dict):
    url = f"{LRCLIB}/{endpoint}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)
    except Exception:
        return None


def _same_title(a: str, b: str) -> bool:
    def norm(s: str) -> str:
        return re.sub(r"\W+", "", (s or "").casefold())
    return norm(a) == norm(b)


def _lrclib(artist: str, title: str, album: str,
            duration: float) -> tuple[str | None, str | None]:
    """(synced, plain) from Lrclib for this very recording, by its length.

    Its exact lookup first, then every search hit with the same title and
    about the same length - by title only, since the right entry may sit
    under another name (the 6:53 single's under "74185# - Topic") - the
    artist's own first. Each synced one is checked with _fits.
    """
    # spotDL writes several artists into one tag, split by "/".
    first = artist.split("/")[0].strip()
    params = {"artist_name": first, "track_name": title,
              "duration": round(duration)}
    if album:
        params["album_name"] = album
    candidates = []
    hit = _lrclib_get("get", params)
    if isinstance(hit, dict):
        candidates.append(hit)
    found = _lrclib_get("search", {"track_name": title})
    if isinstance(found, list):
        near = [c for c in found if isinstance(c, dict)
                and _same_title(c.get("trackName", ""), title)
                and abs((c.get("duration") or 0) - duration) <= DURATION_SLACK]
        near.sort(key=lambda c: first.casefold() not in (c.get("artistName") or "").casefold())
        candidates += near
    synced = next((c["syncedLyrics"] for c in candidates
                   if c.get("syncedLyrics") and _fits(c["syncedLyrics"], duration)), None)
    plain = next((c["plainLyrics"] for c in candidates if c.get("plainLyrics")), None)
    return synced, plain


def fetch(paths: Iterable[str] | None = None, *, force: bool = False,
          progress: Callable[[str], None] | None = None) -> dict:
    """Fetches lyrics for [paths], or for the whole library when none is given.

    [force] asks again for tracks that already have lyrics and replaces them
    when something is found; a miss keeps what is there. Returns the counts.
    """
    result = {"considered": 0, "synced": 0, "plain": 0, "missing": 0}
    if not available():
        return result

    if paths is None:
        root = Path(cfg.library.music_root)
        candidates = sorted(root.rglob("*.mp3"))
    else:
        candidates = [Path(p) for p in paths
                      if str(p).lower().endswith(".mp3") and Path(p).exists()]

    todo = []
    for path in candidates:
        needs_lrc = force or not path.with_suffix(".lrc").exists()
        needs_uslt = force or not _has_frame(path, "USLT")
        needs_sylt = force or not _has_frame(path, "SYLT")
        if needs_lrc or needs_uslt or needs_sylt:
            todo.append((path, needs_lrc, needs_uslt, needs_sylt))

    result["considered"] = len(todo)
    for path, needs_lrc, needs_uslt, needs_sylt in todo:
        # A lyric already lying beside the file needs no provider. Reading it
        # back is also what repairs a library written before SYLT was added.
        sidecar = path.with_suffix(".lrc")
        if needs_sylt and not needs_lrc and sidecar.exists():
            try:
                local = sidecar.read_text(encoding="utf-8")
            except OSError:
                local = ""
            marks = _marks(local)
            if marks:
                _embed(path, _plain(local), marks)
                result["synced"] += 1
                continue

        artist, title, album = _tags(path)
        if not artist or not title:
            result["missing"] += 1
            continue
        duration = _duration(path)
        query = f"{title} {artist}"
        try:
            synced, plain = (_lrclib(artist, title, album, duration)
                             if duration else (None, None))
            if not synced:
                found = syncedlyrics.search(
                    query, synced_only=True,
                    providers=OTHER_PROVIDERS if duration else PROVIDERS)
                if found and _is_synced(found) and _fits(found, duration):
                    synced = found
            if synced:
                if needs_lrc:
                    sidecar.write_text(synced, encoding="utf-8")
                if needs_uslt or needs_sylt:
                    _embed(path, _plain(synced), _marks(synced))
                result["synced"] += 1
            elif needs_uslt:
                if not plain:
                    plain = syncedlyrics.search(query, plain_only=True,
                                                providers=PROVIDERS)
                if plain:
                    _embed(path, plain)
                    result["plain"] += 1
                else:
                    result["missing"] += 1
            else:
                result["missing"] += 1
        except Exception:
            # One unreachable provider must not end a library-wide run.
            result["missing"] += 1
        if progress:
            progress(f"{artist} - {title}")
        time.sleep(PAUSE_SECONDS)
    return result
