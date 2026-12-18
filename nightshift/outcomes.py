"""How each requested download ended, for whoever asked and is not watching.

The web page shows a run while it runs. Everybody else - the Musik app hands
over a Spotify link and leaves - had no way to learn that nothing came of it:
the queue lives in memory, the log is overwritten by the same user's next
request, and a request that ended as "0 tracks processed" looked from the
outside exactly like one that was still waiting (18.12.2026, three requests
of one listener, noticed only because he asked).

So every request made through /download is written down here with how it
ended, kept for two weeks, and handed out per user by GET /api/requests.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

from .config import cfg

KEEP_SECONDS = 14 * 24 * 3600
KEEP_ENTRIES = 300

_lock = threading.Lock()
_checked_stale = False


def _path() -> Path:
    return Path(cfg.sync.registry_file).parent / "requests.json"


def _load() -> list[dict]:
    try:
        with open(_path()) as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save(entries: list[dict]) -> None:
    limit = time.time() - KEEP_SECONDS
    entries = [e for e in entries if e.get("requested_at", 0) >= limit]
    entries = entries[-KEEP_ENTRIES:]
    path = _path()
    tmp = path.with_suffix(".tmp")
    try:
        with open(tmp, "w") as f:
            json.dump(entries, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def _close_stale(entries: list[dict]) -> bool:
    """Requests that were waiting or running when the process ended.

    The queue did not survive the restart, so they will never finish; they
    are marked once, the first time this process touches the file.
    """
    global _checked_stale
    if _checked_stale:
        return False
    _checked_stale = True
    changed = False
    for e in entries:
        if e.get("state") in ("queued", "running"):
            e.update(state="failed", reason="interrupted",
                     finished_at=time.time())
            changed = True
    return changed


def queued(job_id: str, user: str, url: str) -> None:
    with _lock:
        entries = _load()
        _close_stale(entries)
        entries.append({"job_id": job_id, "user": user, "url": url,
                        "state": "queued", "requested_at": time.time()})
        _save(entries)


def started(job_id: str) -> None:
    with _lock:
        entries = _load()
        for e in entries:
            if e.get("job_id") == job_id:
                e["state"] = "running"
        _save(entries)


def finished(job_id: str, outcome: dict | None) -> None:
    """`outcome` is what the run returned; None means it said nothing, which
    only a run that died on the way does."""
    outcome = outcome or {"state": "failed", "reason": "error"}
    with _lock:
        entries = _load()
        for e in entries:
            if e.get("job_id") == job_id:
                e.update({k: outcome[k] for k in
                          ("state", "arrived", "total", "missing",
                           "missing_count", "reason", "message")
                          if k in outcome})
                e["finished_at"] = time.time()
        _save(entries)


def of_user(user: str) -> list[dict]:
    """This user's requests, newest first, without the user name."""
    with _lock:
        entries = _load()
        if _close_stale(entries):
            _save(entries)
    mine = [e for e in entries
            if (e.get("user") or "").lower() == (user or "").lower()]
    return [{k: v for k, v in e.items() if k != "user"}
            for e in reversed(mine)]
