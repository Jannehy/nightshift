"""Nightly sync job.

Steps:
  1. spotDL sync of all .spotdl files (retry loop, timeout per playlist)
  2. Beets tagging of new Spotify tracks (SC/YT folders excluded)
  2.5 Lyrics for new tracks (optional)
  2.7 SoundCloud/YouTube sync registry: re-download URLs (DRM-tolerant),
      rewrite m3u8 per set folder
  3. Save timestamp, per-source statistics (Spotify vs. SC/YT)
"""
from __future__ import annotations

import json
import os
from collections import deque
import re
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import syncreg
from .config import cfg
from . import aigenre, cookies, lyrics, notify, tagtidy
from .downloader import (AUDIO_EXTS, build_ytdlp_cmd,
                         drop_redundant_copies, write_m3u_for_dirs)
from .spotify import (PROVIDER_FAILURE, YTDLP_ARGS,
                      _ensure_playlist_directive, looks_unresolved,
                      _download_cmd, read_errors, read_refused, rescue_links,
                      signed_in_retry, spotdl_cmd)
from .logs import LiveLog, nightly_log_path

_lock = threading.Lock()
_running = False


def is_running() -> bool:
    return _running


def _timestamp_file() -> Path:
    return Path(cfg.sync.registry_file).parent / "nightly-last-run"


def _log_line(log: LiveLog, emit_fn, line: str):
    stamped = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {line}"
    log.write(stamped)
    if emit_fn:
        emit_fn(stamped)


def _count_registry_audio() -> int:
    n = 0
    for base in (cfg.soundcloud_path, cfg.youtube_path):
        p = Path(base)
        if p.exists():
            n += sum(1 for f in p.rglob("*") if f.suffix.lower() in AUDIO_EXTS)
    return n


def run_nightly(emit_fn=None) -> bool:
    """Full nightly run. emit_fn(line) is optional for live streaming.

    Returns True on success (including tolerated partial failures).
    """
    global _running
    if not _lock.acquire(blocking=False):
        return False
    _running = True
    log = LiveLog(nightly_log_path())
    try:
        log.start("Nightly Sync")
        _log_line(log, emit_fn, "═══ Nightly music sync starting ═══")

        ts_file = _timestamp_file()
        prev_ts = time.time() - 24 * 3600
        if ts_file.exists():
            try:
                prev_ts = float(ts_file.read_text().strip())
            except ValueError:
                pass
        _log_line(log, emit_fn,
                  f"Looking for files newer than "
                  f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(prev_ts))}")

        # --- Step 1: spotDL Sync ---
        _log_line(log, emit_fn, "→ Step 1: spotDL Sync")
        playlists_synced, total_failed, new_tracks = _spotdl_sync_step(log, emit_fn)

        # --- Steps 2 + 2.5: beets + lyrics for new Spotify tracks ---
        new_files = _beets_step(log, emit_fn, prev_ts, new_tracks)
        _lyrics_step(log, emit_fn, new_files)

        # --- Step 2.7: SoundCloud/YouTube sync registry ---
        reg_synced, reg_new = _registry_sync_step(log, emit_fn)

        # --- Step 2.8: genres last.fm did not know, decided by Claude ---
        _ai_genre_step(log, emit_fn)

        # --- Step 3: timestamp + statistics ---
        ts_file.parent.mkdir(parents=True, exist_ok=True)
        ts_file.write_text(str(time.time()))

        _cookie_step(log, emit_fn)

        _log_line(log, emit_fn, "═══ Done ═══")
        _log_line(log, emit_fn, f"  Spotify playlists:    {playlists_synced}")
        _log_line(log, emit_fn, f"  SC/YT playlists:      {reg_synced}")
        _log_line(log, emit_fn, f"  Playlists failed:     {total_failed}")
        _log_line(log, emit_fn, f"  New tracks (Spotify): {new_tracks}")
        _log_line(log, emit_fn, f"  New tracks (SC/YT):   {reg_new}")

        ok = total_failed == 0
        # summarise() also runs inside finish()/fail(); calling it here with the
        # emitter is what puts the block in front of someone watching live.
        log.summarise(emit_fn)
        if ok:
            log.finish("Nightly sync completed")
        else:
            log.fail(f"{total_failed} playlist(s) failed")
        return ok
    except Exception as e:
        log.fail(str(e))
        return False
    finally:
        _running = False
        _lock.release()


# Lines that carry no diagnostic value (progress spam, banners)
_NOISE = ("Processed", "Skipping", "AudioProviderError:",
          "Downloading:", "\rDownloaded")


# spotDL prints a framed Python traceback when a request fails. Twelve lines of
# box drawing say no more than the one line naming the exception, and in a log
# that is read at a glance they bury everything around them.
_FRAME = re.compile(r"^[│╭╰╯┌└─┃┏┗❱|]|^\s*\d+\s*│")
_EXCEPTION = re.compile(r"^[A-Za-z_.]*(Error|Exception)\b.*")


def _is_spotdl_noise(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    if _FRAME.search(stripped):
        return True
    return any(stripped.startswith(n) for n in ("Processed ",))


def _failure_reason(lines) -> str:
    """The one line worth showing from a failed attempt.

    spotDL ends its traceback with the exception and its message - that is the
    sentence a person can act on. Everything above it is the frame it happened
    in, which matters to whoever debugs spotDL, not to whoever runs it.
    """
    for line in reversed(list(lines)):
        stripped = line.strip()
        if _EXCEPTION.match(stripped):
            return stripped[:160]
    for line in reversed(list(lines)):
        stripped = line.strip()
        if stripped:
            return stripped[:160]
    return ""


def _spotdl_sync_step(log, emit_fn) -> tuple[int, int, int]:
    sync_dir = Path(cfg.nightly.spotdl_sync_dir)
    synced, failed, new_total = 0, 0, 0
    if not sync_dir.is_dir():
        _log_line(log, emit_fn, "  No sync directory - skipped")
        return synced, failed, new_total

    music_root = cfg.library.music_root
    spotify_ext = f".{cfg.downloads.spotify_format}"

    def count_spotify() -> int:
        p = Path(cfg.spotify_path)
        return sum(1 for _ in p.rglob(f"*{spotify_ext}")) if p.exists() else 0

    # This loop walks the files, not the registry, so an entry that lost its
    # sync file is simply never reached. Say so rather than let the playlist
    # sit on the sync page looking maintained.
    for orphan in syncreg.orphan_entries():
        _log_line(log, emit_fn,
                  f"  ⚠ {orphan.get('name') or orphan.get('url')}: registered "
                  f"but no sync file - it is not being updated")

    for sync_file in sorted(sync_dir.glob("*.spotdl")):
        name = sync_file.stem
        if looks_unresolved(name):
            # Leftover from a download where the playlist name could not be
            # resolved — syncing it would recreate a bogus playlist nightly.
            _log_line(log, emit_fn,
                      f"  Skipping {sync_file.name}: unresolved playlist name")
            continue
        _log_line(log, emit_fn, f"  Syncing: {name}")
        before = count_spotify()
        success = False
        # Same as the interactive download: anonymous first, cookies only for
        # what that refused (age-restricted videos). See run_spotify_download.
        use_cookies = False
        errors_path = Path(music_root) / "errors.txt"
        errors_from = 0

        for attempt in range(1, int(cfg.nightly.max_attempts) + 1):
            _log_line(log, emit_fn,
                      f"    Attempt {attempt}/{cfg.nightly.max_attempts}")
            cmd = spotdl_cmd() + [
                "sync", str(sync_file),
                "--output", cfg.library.spotify_output_template,
                "--format", cfg.downloads.spotify_format,
                "--bitrate", cfg.downloads.spotify_bitrate,
                "--threads", str(cfg.downloads.spotify_threads),
                "--save-errors", "errors.txt",
                "--m3u", f"{name}.m3u8"] + YTDLP_ARGS
            if cfg.nightly.keep_removed_tracks:
                cmd.append("--sync-without-deleting")
            cookie = cfg.downloads.youtube_cookie_file
            # Off in the settings: every attempt stays anonymous.
            have_cookie = signed_in_retry()
            if use_cookies and have_cookie:
                cmd += ["--cookie-file", cookie]
            # spotDL appends to its error file; what this attempt adds starts
            # here.
            try:
                errors_from = errors_path.stat().st_size
            except OSError:
                errors_from = 0
            try:
                # Stream spotDL output live: on a timeout the captured
                # output would be lost, leaving no clue what went wrong.
                proc = subprocess.Popen(
                    cmd, cwd=music_root,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1,
                    start_new_session=True,   # own process group
                )

                def _kill_group(p=proc):
                    # Kill children too (ffmpeg keeps the pipe open and
                    # would stall the reader long past the timeout).
                    try:
                        os.killpg(os.getpgid(p.pid), signal.SIGKILL)
                    except Exception:
                        p.kill()

                killer = threading.Timer(
                    int(cfg.nightly.sync_timeout_seconds), _kill_group)
                killer.start()
                # Collect output quietly; it is shown only on failure so
                # the normal nightly log stays short and readable.
                tail = deque(maxlen=15)
                refused = 0
                try:
                    for line in proc.stdout:
                        line = line.rstrip()
                        if any(f in line.lower() for f in PROVIDER_FAILURE):
                            refused += 1
                        if line and not _is_spotdl_noise(line):
                            tail.append(line)
                    rc = proc.wait()
                finally:
                    timed_out = not killer.is_alive()
                    killer.cancel()
                # Tracks were refused: try once more signed in before
                # believing the exit code - spotDL skips what already arrived.
                if (not use_cookies and have_cookie and refused
                        and attempt < int(cfg.nightly.max_attempts)):
                    use_cookies = True
                    _log_line(log, emit_fn,
                              f"    ↻ {refused} track(s) refused without "
                              f"sign-in - retrying with cookies")
                    continue
                if rc == 0:
                    success = True
                    break
                if timed_out or rc in (-9, 137):
                    reason = _failure_reason(tail)
                    if reason:
                        _log_line(log, emit_fn, f"    Last output: {reason}")
                    raise subprocess.TimeoutExpired(
                        cmd, int(cfg.nightly.sync_timeout_seconds))
                reason = _failure_reason(tail)
                _log_line(log, emit_fn,
                          f"    ⚠ Attempt {attempt} failed (exit {rc})"
                          + (f": {reason}" if reason else ""))
            except subprocess.TimeoutExpired:
                _log_line(log, emit_fn,
                          f"    ⚠ Attempt {attempt} timeout "
                          f"({cfg.nightly.sync_timeout_seconds}s) - aborted")
            if attempt < int(cfg.nightly.max_attempts):
                wait = attempt * 10
                _log_line(log, emit_fn, f"    Waiting {wait}s before retry...")
                time.sleep(wait)

        if success:
            synced += 1
            _second_search(log, emit_fn, errors_path, errors_from, cmd,
                           music_root)
            new = count_spotify() - before
            new_total += max(new, 0)
            _log_line(log, emit_fn, f"  ✓ {name}: {max(new, 0)} new tracks")
            # spotDL rewrote the m3u8 without the #PLAYLIST directive:
            # re-add it so media servers keep showing the original title.
            m3u_path = str(Path(music_root) / f"{name}.m3u8")
            if os.path.exists(m3u_path):
                display = name
                for e in syncreg.all_entries():
                    if e.get("source") == "spotify" and (
                            e.get("folder") == name
                            or (not e.get("folder") and e.get("name") == name)):
                        display = e.get("name") or name
                        break
                _ensure_playlist_directive(m3u_path, display)
        else:
            failed += 1
            _log_line(log, emit_fn, f"  ✗ {name} sync failed")

    _log_line(log, emit_fn, f"  Total new tracks: {new_total}")
    return synced, failed, new_total


def _second_search(log, emit_fn, errors_path: Path, errors_from: int,
                   sync_cmd: list[str], music_root: str) -> None:
    """Looks again for what spotDL found no match or no audio for here.

    A synced playlist kept its gaps for good: the sync meets the same track
    every night and gives the same answer. What the stricter search of
    rescue.py finds is loaded here, and one more quiet sync pass - it skips
    everything - writes the playlist file with it. A track that search does
    not find either is left alone for a week.
    """
    try:
        with open(errors_path, encoding="utf-8", errors="replace") as f:
            f.seek(errors_from)
            said = f.read()
    except OSError:
        return
    unmatched, _ = read_errors(said)
    refused = {link: video for link, video in read_refused(said).items()
               if link not in unmatched}
    if not unmatched and not refused:
        return
    found = rescue_links(unmatched, skip_recent_misses=True, refused=refused)
    if not found:
        return
    _log_line(log, emit_fn,
              f"    ↻ {len(found)} missing track(s) found by a second "
              f"search - loading")
    timeout = int(cfg.nightly.sync_timeout_seconds)
    for cmd in (_download_cmd(" ".join(pair for pair, _, _ in found),
                              None, False),
                [c for c in sync_cmd if c != "--cookie-file"
                 and c != cfg.downloads.youtube_cookie_file]):
        try:
            subprocess.run(cmd, cwd=music_root, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=timeout,
                           start_new_session=True)
        except (subprocess.SubprocessError, OSError):
            _log_line(log, emit_fn, "    second search: loading did not finish")
            return


def _cookie_step(log, emit_fn) -> None:
    """Checks whether the cookie files still sign in, and says so once.

    The expiry stamps in a cookie file are close to useless as a warning:
    a file whose login cookie claimed 294 days left was already being turned
    away after six, because Google revokes sessions long before the dates run
    out. So the check actually uses the cookies and asks the site. The dates
    stay as a secondary signal - some services really do age out on schedule.

    A push message goes out when the state changes, and again after a week if
    nothing was done. A nightly job that repeats the same warning every night
    teaches people to ignore it.
    """
    try:
        cookies.refresh()          # one request per site, once a night
        entries = cookies.all_status()
    except Exception:
        return

    pending = [e for e in entries
               if e["state"] in ("refused", "signed_out", "expired", "missing",
                                 "soon")]
    for entry in pending:
        if entry["state"] == "refused":
            # Deliberately not "upload a new file": a fresh export is refused
            # the same way, and sending the user to re-export it is the loop
            # this message exists to break.
            text = (f"{entry['kind']}: downloads are refused while signed in "
                    f"- they work without the cookie file")
        elif entry["state"] == "signed_out":
            text = f"{entry['kind']}: cookies are no longer signed in"
        elif entry["state"] == "expired":
            text = f"{entry['kind']}: cookies expired"
        elif entry["state"] == "missing":
            text = f"{entry['kind']}: cookie file not found"
        else:
            text = (f"{entry['kind']}: cookies expire in "
                    f"{entry['days_left']:.0f} day(s)")
        _log_line(log, emit_fn, f"  ⚠ {text}")

        if (getattr(cfg.notifications, "notify_cookies", True)
                and notify.enabled() and cookies.should_notify(entry)):
            if notify.send("Nightshift: cookies", text,
                           priority="high", tags="warning"):
                cookies.mark_notified(entry)

    # Say so when a replacement worked, otherwise the last word on the subject
    # stays a warning that is no longer true.
    for entry in entries:
        if cookies.recovered(entry):
            text = f"{entry['kind']}: cookies work again"
            _log_line(log, emit_fn, f"  {text}")
            if (getattr(cfg.notifications, "notify_cookies", True)
                    and notify.enabled()):
                notify.send("Nightshift: cookies", text, tags="white_check_mark")
            cookies.mark_notified(entry)


def _last_line(text: str) -> str:
    """The last line worth showing from a command's output."""
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line:
            return line[:200]
    return ""


def _modified_after(path: Path, stamp: float) -> bool:
    try:
        return path.stat().st_mtime > stamp
    except OSError:
        return False


def _known_to_beets(beet_cmd: list[str]) -> set[str] | None:
    """Every file path the beets library holds, or None if it cannot be read."""
    r = subprocess.run(beet_cmd + ["ls", "-f", "$path"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return {line.strip() for line in r.stdout.splitlines() if line.strip()}


def _beets_step(log, emit_fn, prev_ts: float, new_tracks: int) -> list[str]:
    _log_line(log, emit_fn, "→ Step 2: Tagging new tracks with Beets")
    if new_tracks <= 0:
        _log_line(log, emit_fn, "  No new tracks, skipping beets")
        return []
    if not (cfg.beets.enabled and shutil.which("beet")):
        _log_line(log, emit_fn, "  Beets disabled or not installed - skipped")
        return []

    beet_cmd = ["beet"]
    if cfg.beets.config_file:
        beet_cmd += ["-c", cfg.beets.config_file]

    exclude = (Path(cfg.soundcloud_path), Path(cfg.youtube_path))
    spotify_ext = f".{cfg.downloads.spotify_format}"
    on_disk = [p for p in Path(cfg.library.music_root).rglob(f"*{spotify_ext}")
               if not any(str(p).startswith(str(ex)) for ex in exclude)]

    # What beets has not seen is what needs importing. The modification time
    # used to decide this, which made every mass tag rewrite - a genre pass, a
    # beet write - look like a library full of new files and sent the whole
    # collection through the importer again. Beets knows exactly what it holds;
    # asking it costs one query and cannot drift.
    known = _known_to_beets(beet_cmd)
    if known is None:
        _log_line(log, emit_fn, "  Beets library unreadable - falling back to timestamps")
        new_files = [str(p) for p in on_disk
                     if _modified_after(p, prev_ts)]
    else:
        new_files = [str(p) for p in on_disk if str(p) not in known]

    _log_line(log, emit_fn, f"  Found {len(new_files)} new files for tagging")
    if not new_files:
        return []

    new_dirs = sorted({str(Path(f).parent) for f in new_files})
    _log_line(log, emit_fn, f"  Importing {len(new_dirs)} album folder(s)")
    for d in new_dirs:
        _log_line(log, emit_fn, f"    → {d}")
        r = subprocess.run(beet_cmd + ["import", "-A", d],
                           capture_output=True, text=True)
        if r.returncode != 0:
            # Say what beets said. "import error" on its own hid a duplicate
            # prompt for weeks: the run failed every night and the log never
            # named a reason anyone could act on.
            detail = _last_line(r.stderr) or _last_line(r.stdout)
            _log_line(log, emit_fn,
                      f"    ⚠ import error: {detail}" if detail
                      else "    ⚠ import error")

    _log_line(log, emit_fn, "  Running beet write...")
    r = subprocess.run(beet_cmd + ["write", "mb_trackid:^.+$"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        subprocess.run(beet_cmd + ["write"], capture_output=True, text=True)

    _spelling_step(log, emit_fn, beet_cmd)
    return new_files


def _spelling_step(log, emit_fn, beet_cmd: list[str]) -> None:
    """Puts the genres back into the spelling the whitelist itself uses.

    lastgenre writes last.fm's own tag with .title() applied, and the whitelist
    it checks against is lower-cased on load: it decides whether a genre is
    allowed, never how it is written. "edm" therefore arrives as "Edm" and
    "drum and bass" as "Drum And Bass", however the whitelist spells them.

    Running over the whole library rather than only the new files costs one
    query and repairs anything an earlier night wrote as well.
    """
    table = tagtidy.whitelist()
    if not table:
        return
    listing = subprocess.run(beet_cmd + ["ls", "-f", "$id\t$genres"],
                             capture_output=True, text=True)
    if listing.returncode != 0:
        return

    fixed = 0
    for line in listing.stdout.splitlines():
        item_id, _, genre = line.partition("\t")
        genre = genre.strip()
        if not genre or not item_id.strip().isdigit():
            continue
        wanted = table.get(tagtidy.simplify(genre))
        if not wanted or wanted == genre:
            continue
        subprocess.run(beet_cmd + ["modify", "-y", f"id:{item_id}",
                                   f"genres={wanted}"],
                       capture_output=True, text=True)
        subprocess.run(beet_cmd + ["write", f"id:{item_id}"],
                       capture_output=True, text=True)
        fixed += 1
    if fixed:
        _log_line(log, emit_fn, f"  Genre spelling corrected: {fixed} track(s)")


def _ai_genre_step(log, emit_fn) -> None:
    """Genres for every track that still has none, from Claude.

    Runs over the whole beets library, not only tonight's files: a track
    Claude could not place is remembered and not asked again, so after the
    first night this only sees what arrived since.
    """
    if not aigenre.available():
        return
    _log_line(log, emit_fn, "→ Step 2.8: Genres for tracks without one (Claude)")
    try:
        n = aigenre.fill(log=lambda line: _log_line(log, emit_fn, line))
    except Exception as e:  # a genre pass must never fail the night
        _log_line(log, emit_fn, f"  ⚠ AI genres failed: {e}")
        return
    _log_line(log, emit_fn, f"  AI genres set: {n}")


def _lyrics_step(log, emit_fn, new_files: list[str]):
    if not new_files or not cfg.nightly.fetch_lyrics:
        return
    if not lyrics.available():
        _log_line(log, emit_fn,
                  "→ Step 2.5: Lyrics skipped - syncedlyrics not installed")
        return
    _log_line(log, emit_fn, "→ Step 2.5: Fetching lyrics for new tracks")
    counts = lyrics.fetch(new_files)
    _log_line(log, emit_fn,
              f"  {counts['synced']} synced, {counts['plain']} plain, "
              f"{counts['missing']} without lyrics")


def _registry_sync_step(log, emit_fn) -> tuple[int, int]:
    _log_line(log, emit_fn, "→ Step 2.7: SoundCloud/YouTube sync registry")
    entries = [e for e in syncreg.all_entries()
               if e.get("source") in ("soundcloud", "youtube")]
    if not entries:
        _log_line(log, emit_fn, "  No sync registry entries")
        return 0, 0

    before = _count_registry_audio()
    synced = 0
    for e in entries:
        url, source_key = e["url"], e["source"]
        _log_line(log, emit_fn, f"  Sync ({source_key}): {url}")
        base = cfg.soundcloud_path if source_key == "soundcloud" else cfg.youtube_path
        source = "SoundCloud" if source_key == "soundcloud" else "YouTube"
        # Legacy entries have no pinned folder: use the existing directory if
        # it matches the name, otherwise let yt-dlp decide as before.
        folder = e.get("folder")
        if not folder:
            candidate = syncreg._sanitize_folder(e.get("name") or "")
            folder = candidate if (Path(base) / candidate).is_dir() else None
        folder = folder or "%(playlist_title)s"
        # No playlist index - see downloader.run_ytdlp_download. This is
        # where it hurt most: a nightly re-sync of a set that reorders
        # itself fetched every moved track again, night after night.
        template = f"{base}/{folder}/%(title)s.%(ext)s"
        cookie_args = []
        cookie = (cfg.downloads.soundcloud_cookie_file if source_key == "soundcloud"
                  else cfg.downloads.youtube_cookie_file)
        if cookie and os.path.exists(cookie):
            cookie_args = ["--cookies", cookie]
        # Archive per set, not one for everything - see _archive_args.
        cmd = build_ytdlp_cmd(url, source, template, cookie_args,
                              str(Path(base) / folder)
                              if "%" not in folder else base)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=int(cfg.nightly.sync_timeout_seconds))
            if r.returncode != 0:
                # DRM tracks etc. are expected – partial success, not an error
                _log_line(log, emit_fn,
                          "    ℹ Sync ok, some tracks skipped (e.g. DRM)")
        except subprocess.TimeoutExpired:
            _log_line(log, emit_fn, "    ⚠ Timeout - will continue next night")
        synced += 1

        # rewrite the set folder's m3u8
        set_dir = Path(base) / (e.get("folder") or e.get("name") or "")
        if set_dir.is_dir():
            tracks = [str(f) for f in set_dir.iterdir()
                      if f.suffix.lower() in AUDIO_EXTS]
            # A track this set shares with another one arrived a second time;
            # the copy goes, the playlist points at the original instead.
            tracks, dropped = drop_redundant_copies(tracks, Path(base))
            if dropped:
                _log_line(log, emit_fn,
                          f"    {len(dropped)} copy/copies dropped, "
                          f"playlist points at the original")
            tidied = tagtidy.tidy(tracks)
            if tidied:
                _log_line(log, emit_fn, f"    Tags tidied: {tidied} file(s)")
            if set_dir.is_dir():
                for m3u in write_m3u_for_dirs([set_dir],
                                              display_name=e.get("name"),
                                              root=Path(base),
                                              extra_members=dropped):
                    _log_line(log, emit_fn,
                              f"    m3u8 updated: {Path(m3u).name}")

    reg_new = max(_count_registry_audio() - before, 0)
    _log_line(log, emit_fn,
              f"  Registry sync done ({synced} playlists, {reg_new} new tracks)")
    return synced, reg_new
