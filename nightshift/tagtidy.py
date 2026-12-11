"""Tidies the tags yt-dlp writes for SoundCloud and YouTube downloads.

Those platforms have no notion of an album, so yt-dlp fills the gaps with
whatever the page offers – and for a set that is the playlist owner, not a
musician. A library ends up with an "artist" called SoundCloud holding a few
hundred tracks, titles that repeat the artist name, and promo prefixes.

Three corrections, all of them conservative:

* the album artist is taken from the music, not from the platform: a folder
  whose tracks all name the same artist gets that artist. Whatever stood
  there before was the owner of the playlist – "SoundCloud", ".", or a person
  like "Ethan Lewis" who merely put the set together,
* a track from a set with several artists is a single of its own artist, not
  a track on an album named after the playlist. The set as a whole is what the
  playlist file is for. As one album it showed up as "Your Mix 2" by Various
  Artists – and not even once: the album name came from the playlist, the
  year from each upload, and Navidrome splits an album by year, so one mix
  became fifteen albums. A track downloaded on its own gets its title as the
  album, too, instead of none,
* a leading "<artist> - " is removed from the title, but only when the prefix
  really is the artist tag, so "The Boy Is Mine feat. Rosalie - James Mac"
  stays as it is. So are promo labels in brackets at either end – "[FREE DL]
  Summer Jam", "Aerea (Free Download)" – now that the title also names the
  single,
* the genre is checked against the whitelist beets already uses, because on
  those platforms it is a free text box: people put subgenres in it, the name
  of their DJ controller, a list of thirty keywords, or "internet". What
  cannot be matched to the whitelist is dropped rather than carried into the
  library,
* escapes written out as text are turned back into the letter they stand
  for. SoundCloud keeps some names exactly as they were typed into its
  publisher fields, "Y\\u00C5" for "YÅ", and yt-dlp hands them on unchanged –
  a library then lists an artist called "Y\\u00C5",
* several artists in one tag are separated the way ID3v2.3 wants it, with a
  slash. SoundCloud hands them over as "A， B" or "A • B", which every player
  reads as one long artist name; "A/B" is the form Navidrome and the Spotify
  downloads already agree on. The album artist keeps commas, because it is a
  label rather than a list.

Spotify downloads never pass through here. spotDL gets its metadata from
Spotify itself, where it is already correct.
"""

from __future__ import annotations

import os
import re
import unicodedata
from pathlib import Path

try:
    import mutagen
except ImportError:                                   # pragma: no cover
    mutagen = None

AUDIO_SUFFIXES = {".mp3", ".m4a", ".opus", ".flac", ".ogg", ".wav"}

VARIOUS = "Various Artists"

# "HMWL Premiere: ", "[Free Download] ", "PREMIERE | " and relatives.
PROMO = re.compile(
    r"^\s*(?:[\[(]\s*)?[^\[\](]{0,40}?"
    r"(?:premiere|free\s*download|exclusive|out\s*now|forthcoming)"
    r"\s*(?:[\])]\s*)?[:|\-–]\s*",
    re.IGNORECASE,
)

# The same labels as a bracket of their own, at the start or the end:
# "[FREE DL] Summer Jam", "Aerea [Javivda Rework] (FREE DL)". Only a bracket
# that holds nothing but the label goes; "[Javivda Rework]" is part of the
# title.
PROMO_WORDS = r"(?:free\s*(?:dl|download)|premiere|exclusive|out\s*now|forthcoming)"
PROMO_HEAD = re.compile(r"^\s*[\[(]\s*" + PROMO_WORDS + r"\s*[\])]\s*[:|\-–]?\s*",
                        re.IGNORECASE)
PROMO_TAIL = re.compile(r"\s*[\[(]\s*" + PROMO_WORDS + r"\s*[\])]\s*$", re.IGNORECASE)

# Wider forms seen on SoundCloud: the label inside a longer bracket
# ("[THE UNTZ PREMIERE]", "[FAL068 | FREE DL]", "*FREE DOWNLOAD*") or bare at
# either end ("… FREE DOWNLOAD", "- Out Now!", "✮ PREMIERE ✮ …", "Free DL | …").
LABEL = (r"(?:free\s*(?:dl|download)|freedl|freebie|premiere"
         r"|(?:patreon\s+)?exclusive|out\s*now|forthcoming)")
PROMO_GROUP = re.compile(
    r"\s*(?:\[[^\[\]]*?\b" + LABEL + r"\b[^\[\]]*\]"
    r"|\([^()]*?\b" + LABEL + r"\b[^()]*\)"
    r"|\*[^*]*?\b" + LABEL + r"\b[^*]*\*)",
    re.IGNORECASE)
PROMO_BARE_TAIL = re.compile(r"[\s\-–|:~]*\b" + LABEL + r"\b[!.]*\s*$", re.IGNORECASE)
PROMO_BARE_HEAD = re.compile(
    r"^\s*[✮★☆*]*\s*" + LABEL + r"\b\s*[✮★☆*!]*\s*[:|\-–~]+\s*"
    r"|^\s*[✮★☆*]+\s*" + LABEL + r"\s*[✮★☆*]+\s*",
    re.IGNORECASE)

# Everything the platforms use between two artists. The full-width forms come
# from their own sanitising, since a file name cannot hold the plain ones.
SEPARATORS = ("，", "、", "•", "/", ",")


# The same list lastgenre matches against, so the library keeps one vocabulary
# whether a track came from Spotify (tagged by beets) or from SoundCloud
# (tagged here). Without the file nothing is dropped - no whitelist, no
# opinion.
GENRE_WHITELIST = Path(os.environ.get("BEETSDIR", "/config/beets")) / "genres.txt"

# Spellings that keep turning up and clearly mean a whitelisted genre without
# being spelled like one.
GENRE_ALIASES = {
    "hardbounce": "Bounce",
    "hardrave": "Hard Dance",
    "neorave": "Hard Dance",
    "acidtechno": "Techno",
    "acid": "Techno",
    "eurotechno": "Techno",
    "hardhouse": "House",
    "hothouse": "House",
    "hardtrance": "Trance",
    "newtrance": "Trance",
    "groove": "Hardgroove",
}

# What separates the parts of a genre tag that someone used as a keyword list.
GENRE_SPLIT = re.compile(r"[,/&|;•·]|\s-\s")

_whitelist_cache: tuple[float, dict[str, str]] = (0.0, {})


def simplify(value: str) -> str:
    """Comparable form: case, spaces and punctuation must not matter."""
    return re.sub(r"[^a-z0-9]", "", value.lower())


def whitelist() -> dict[str, str]:
    """Simplified spelling -> the spelling the whitelist itself uses."""
    global _whitelist_cache
    try:
        stamp = GENRE_WHITELIST.stat().st_mtime
    except OSError:
        return {}
    if stamp != _whitelist_cache[0]:
        table = {}
        for line in GENRE_WHITELIST.read_text(encoding="utf-8").splitlines():
            name = line.strip()
            if name:
                # setdefault, not assignment: "Hip-Hop" and "Hip Hop" simplify
                # to the same key, and the spelling the list names first is the
                # one the library should use.
                table.setdefault(simplify(name), name)
        _whitelist_cache = (stamp, table)
    return _whitelist_cache[1]


def tidy_genre(value: str) -> str:
    """The whitelisted genre behind a free-text tag, or "" when there is none.

    The whole value first - "Hard Techno" is one genre, not two - then its
    parts, so a keyword list still yields the one genre hiding in it.
    """
    table = whitelist()
    if not table:
        return value
    for part in [value, *GENRE_SPLIT.split(value)]:
        key = simplify(part)
        if not key:
            continue
        if key in table:
            return table[key]
        alias = GENRE_ALIASES.get(key)
        if alias and simplify(alias) in table:
            return alias
    return ""


# "\u00C5", "\U0001F525" written out as text.
ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})|\\U([0-9a-fA-F]{8})")


def unescape(value: str) -> str:
    """The letters behind escapes written out as text; anything else as is."""
    if "\\" not in value:
        return value
    decoded = ESCAPE.sub(lambda m: chr(int(m.group(1) or m.group(2), 16)), value)
    try:
        # Characters outside the basic plane come as two halves ("\ud83d\ude00").
        return decoded.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeError:
        return value


def artist_parts(value: str) -> list[str]:
    """The individual names inside one artist tag."""
    for separator in SEPARATORS:
        value = value.replace(separator, ",")
    return [part.strip() for part in value.split(",") if part.strip()]


def artist_tag(value: str) -> str:
    """How several artists belong in the tag: separated by a slash."""
    return "/".join(artist_parts(value))


def artist_label(value: str) -> str:
    """How several artists read as one line, for the album artist."""
    return ", ".join(artist_parts(value))


def strip_artist_prefix(title: str, artist: str) -> str:
    """Removes a leading "<artist> - " – but only when it really is one."""
    if not artist:
        return title
    for name in [artist_label(artist), *artist_parts(artist)]:
        if not name:
            continue
        prefix = name.lower() + " - "
        if title.lower().startswith(prefix) and len(title) > len(prefix) + 2:
            return title[len(prefix):].strip()
    return title


def clean_title(title: str, artist: str) -> str:
    """The title without promo labels and without a repeated artist name."""
    cleaned = PROMO.sub("", title).strip()
    # Fancy letters ("𝐏𝐑𝐄𝐌𝐈𝐄𝐑𝐄") hide a label from every pattern; they are
    # only folded when that uncovers one.
    folded = unicodedata.normalize("NFKC", cleaned)
    if folded != cleaned and re.search(LABEL, folded, re.IGNORECASE):
        cleaned = folded
    for pattern in (PROMO_HEAD, PROMO_TAIL, PROMO_GROUP, PROMO_BARE_TAIL, PROMO_BARE_HEAD):
        if not pattern.search(cleaned):
            continue
        shorter = re.sub(r"\s{2,}", " ", pattern.sub("", cleaned)).strip(" -–|~")
        if len(shorter) > 1:
            cleaned = shorter
    return strip_artist_prefix(cleaned, artist) or title


def proposal(tags: dict[str, str], folder_artist: str = "") -> dict[str, str]:
    """The tidied values for one file.

    [folder_artist] is the one artist behind the whole folder, or empty when
    the folder holds several – see [folder_artist_of]. Several artists make
    every track a single of its own; one artist keeps the set as its album.
    """
    raw = unescape(tags.get("artist", ""))
    title = clean_title(unescape(tags.get("title", "")), raw)
    wanted = {"artist": artist_tag(raw), "title": title}
    if folder_artist:
        wanted["albumartist"] = artist_label(folder_artist)
        # A track downloaded on its own has no album at all, or one that
        # was its old title.
        album = tags.get("album", "")
        if not album or album == tags.get("title", ""):
            wanted["album"] = title
        elif unescape(album) != album:
            wanted["album"] = unescape(album)
    else:
        wanted["albumartist"] = artist_label(raw) or VARIOUS
        wanted["album"] = title
    return wanted


def _read(path: Path):
    audio = mutagen.File(path, easy=True)
    if audio is None:
        return None, {}

    def one(key: str) -> str:
        value = audio.get(key)
        if isinstance(value, list):
            value = value[0] if value else ""
        return value or ""

    return audio, {key: one(key)
                   for key in ("artist", "title", "album", "albumartist", "genre")}


def folder_artist_of(folder: Path) -> str:
    """The single artist behind a folder, or "" when there are several.

    A set is a compilation unless everything in it is by the same person, and
    that question can only be answered by looking at the folder as a whole.
    """
    artists: set[str] = set()
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        return ""
    for path in entries:
        if path.suffix.lower() not in AUDIO_SUFFIXES or not path.is_file():
            continue
        try:
            _, tags = _read(path)
        except Exception:
            continue
        name = artist_tag(unescape(tags.get("artist", "")))
        if name:
            artists.add(name)
        if len(artists) > 1:
            return ""
    return artists.pop() if len(artists) == 1 else ""


def tidy(paths: list[str]) -> int:
    """Cleans up the given files in place. Returns how many were changed."""
    if mutagen is None:
        return 0
    changed = 0
    # One look per folder, however many files of it were handed over.
    folder_artists: dict[Path, str] = {}
    for name in paths:
        path = Path(name)
        if path.suffix.lower() not in AUDIO_SUFFIXES or not path.is_file():
            continue
        try:
            audio, tags = _read(path)
            if audio is None:
                continue
            if path.parent not in folder_artists:
                folder_artists[path.parent] = folder_artist_of(path.parent)
            wanted = {key: value
                      for key, value in proposal(tags,
                                                 folder_artists[path.parent]).items()
                      if value and value != tags.get(key, "")}
            # Separately, because the genre is the one tag that may end up
            # empty: a proposal of "" means "this was never a genre".
            genre = tags.get("genre", "")
            wanted_genre = tidy_genre(genre) if genre else ""
            genre_differs = bool(genre) and wanted_genre != genre

            if not wanted and not genre_differs:
                continue
            for key, value in wanted.items():
                audio[key] = value
            if genre_differs:
                if wanted_genre:
                    audio["genre"] = wanted_genre
                else:
                    try:
                        del audio["genre"]
                    except KeyError:
                        pass
            audio.save()
            changed += 1
        except Exception:
            # A single unreadable file must not stop a whole download.
            continue
    return changed
