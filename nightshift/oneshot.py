"""Playlists downloaded once stay editable.

Navidrome locks every playlist it imported from a file ("Auto-import" on):
the file wins, and no app can change its titles. That is right for what
Nightshift renews - the nightly spotDL syncs, the SoundCloud/YouTube sync
registry, the weekly and monthly discover playlists. A playlist downloaded
once never changes on disk again, though, and its owner may as well edit it
like any other (Jan, 07.12.2026). Once its file has been left alone for a
while, Auto-import is switched off.

Two things follow:
- Downloading the same link again rewrites the file. relock() switches
  Auto-import back on first, so Navidrome takes the fresh list - edits made
  since are replaced - and a later pass unlocks it again.
- Deleting an unlocked playlist leaves its file behind, and a scan would
  import it again. The pass moves such files aside, as the Playlists page
  does when it deletes one.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path

from . import navidrome, syncreg
from .config import cfg

# A file younger than this may still be in the making.
QUIET_SECONDS = 2 * 3600

_lock = threading.Lock()


def _record_path() -> Path:
    return Path(cfg.sync.registry_file).parent / "unlocked-playlists.json"


def _load() -> dict[str, dict]:
    try:
        with open(_record_path()) as f:
            return json.load(f)
    except Exception:
        return {}


def _save(record: dict[str, dict]) -> None:
    path = _record_path()
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(record, f, indent=2, ensure_ascii=False)
    os.replace(tmp, path)


def renewed_paths() -> set[str]:
    """Every playlist file Nightshift rewrites on its own."""
    root = Path(cfg.library.music_root)
    paths: set[str] = set()
    for item in syncreg.all_sync_items():
        path = syncreg.file_path_of(item.get("url") or "", item.get("file") or "")
        if path:
            paths.add(path)
        if item.get("source") in ("soundcloud", "youtube"):
            base = cfg.soundcloud_path if item["source"] == "soundcloud" else cfg.youtube_path
            folder = Path(base) / (item.get("folder") or item.get("name") or "")
            paths.add(str(folder / f"{folder.name}.m3u8"))
    sync_dir = Path(cfg.nightly.spotdl_sync_dir)
    if sync_dir.is_dir():
        for f in sync_dir.glob("*.spotdl"):
            paths.add(str(root / f"{f.stem}.m3u8"))
    try:
        from . import discover
        for p in discover._read_json(discover.PLAYLISTS_FILE, []):
            if p.get("schedule") in ("weekly", "monthly") and p.get("file"):
                paths.add(str(root / p["file"]))
    except Exception:
        pass
    return paths


def _created(pl: dict) -> float:
    try:
        return datetime.fromisoformat(str(pl.get("createdAt")).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _move_aside(path: str) -> str | None:
    """Into the folder Navidrome skips, as the Playlists page does."""
    root = cfg.library.music_root.rstrip("/")
    if not (path.startswith(root + "/") and os.path.isfile(path)):
        return None
    bin_dir = Path(root) / ".geloeschte-playlists"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / ".ndignore").touch()
    target = bin_dir / f"{time.strftime('%Y%m%d-%H%M%S')} {os.path.basename(path)}"
    os.replace(path, target)
    return str(target)


def run(log=print, dry_run: bool = False) -> list[str]:
    """One pass: unlock what is quiet, tidy up after deleted ones."""
    if not navidrome.enabled():
        return []
    done: list[str] = []
    with _lock:
        token = navidrome.login()
        playlists = navidrome.list_playlists(token)
        by_path = {pl["path"]: pl for pl in playlists if pl.get("path")}
        record = _load()
        changed = False

        for path, entry in list(record.items()):
            pl = by_path.get(path)
            if pl is not None and pl.get("id") == entry.get("id"):
                continue
            if pl is not None and (not pl.get("sync") or _created(pl) <= entry.get("at", 0)):
                # Same playlist under a new id (Navidrome renumbered once,
                # on 14.09.2026): follow it.
                record[path] = {**entry, "id": pl["id"]}
                changed = True
                continue
            if dry_run:
                done.append(f"would tidy up after deleted: {path}")
                continue
            if pl is not None:
                # Deleted, then imported afresh from its file before this
                # pass came round: deleted again.
                navidrome.delete_playlist(token, pl["id"])
                by_path.pop(path, None)
            moved = _move_aside(path)
            del record[path]
            changed = True
            done.append(f"deleted, file moved aside: {path} -> {moved}")

        renewed = renewed_paths()
        now = time.time()
        for path, pl in by_path.items():
            if not pl.get("sync") or pl.get("rules") or path in renewed:
                continue
            try:
                if now - os.path.getmtime(path) < QUIET_SECONDS:
                    continue
            except OSError:
                pass  # file gone: nothing can rewrite it any more
            if dry_run:
                done.append(f"would unlock: {pl.get('name')} ({path})")
                continue
            try:
                navidrome.update_playlist(token, pl["id"], {"sync": False})
            except Exception as e:
                done.append(f"could not unlock {pl.get('name')}: {e}")
                continue
            record[path] = {"id": pl["id"], "at": now}
            changed = True
            done.append(f"unlocked: {pl.get('name')} ({path})")

        if changed and not dry_run:
            _save(record)
    for line in done:
        log(f"One-time playlists: {line}")
    return done


def relock(path: str) -> None:
    """Before a download writes this playlist file again: Navidrome takes
    it once more. Nothing to do for a file that was never unlocked."""
    with _lock:
        record = _load()
        if path not in record:
            return
        del record[path]
        _save(record)
    try:
        token = navidrome.login()
        pl = next((p for p in navidrome.list_playlists(token) if p.get("path") == path), None)
        if pl is not None and not pl.get("sync"):
            navidrome.update_playlist(token, pl["id"], {"sync": True})
        # The next scan must see the file as changed, even if it ran in
        # between and found the playlist still unlocked.
        if os.path.isfile(path):
            os.utime(path)
    except Exception:
        pass
