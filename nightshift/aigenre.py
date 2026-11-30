"""Genres for tracks that came without one, decided by Claude.

lastgenre asks last.fm, and last.fm gives nothing for a good part of the
library: about a fifth of the Spotify tracks and almost half of SoundCloud
stay without a genre. From 1 December 2026 last.fm also wants a Pro
subscription behind every API key, so the shared key beets ships with may stop
answering altogether. This step fills the gap: every track in the beets library
without a genre goes to Claude in batches, with what the library already knows
about the same artist, and gets exactly one genre from the whitelist - or none,
when Claude cannot tell. Those are remembered and not asked again.

Run by the nightly job after beets, or by hand for the backlog:
    python -m nightshift.aigenre [--limit N] [--dry-run]
"""
from __future__ import annotations

import json
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

from .config import cfg
from . import tagtidy

BATCH = 150
SKIP_FILE = Path("/config/ai-genre-unknown.json")


def api_key() -> str:
    key = (cfg.path("ai.api_key") or "").strip()
    if not key:
        f = Path(cfg.path("ai.api_key_file") or "")
        if f.is_file():
            key = f.read_text().strip()
    return key


def available() -> bool:
    if not cfg.path("ai.enabled", False) or not api_key():
        return False
    try:
        import anthropic  # noqa: F401
    except ImportError:
        return False
    return True


# Dollars per million tokens (input, output) - for the cost shown on the
# Discover page and in the nightly log. Haiku's rate holds up to 100K tokens
# of prompt, far above what one request here sends.
PRICES = {"opus": (4.0, 20.0), "sonnet": (2.0, 10.0), "haiku": (0.10, 0.50)}


def cost(usage) -> float:
    model = (cfg.path("ai.model") or "claude-opus-5-5").lower()
    rate_in, rate_out = next((r for k, r in PRICES.items() if k in model), PRICES["opus"])
    return (usage.input_tokens * rate_in + usage.output_tokens * rate_out) / 1e6


def client():
    import anthropic
    return anthropic.Anthropic(api_key=api_key(), max_retries=4)


def _library():
    from beets.library import Library
    # The directory matters: beets keeps paths relative to it and falls back
    # on ~/Music without one - every item then points at /root/Music, which
    # does not exist in the container, and try_write() fails for all of them.
    return Library(cfg.path("beets.library_file") or "/config/beets/library.db",
                   directory=cfg.library.music_root)


def _load_skip() -> set[str]:
    try:
        return set(json.loads(SKIP_FILE.read_text()))
    except (OSError, ValueError):
        return set()


def _save_skip(paths: set[str]) -> None:
    tmp = SKIP_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(sorted(paths), ensure_ascii=False))
    tmp.replace(SKIP_FILE)


def _ask(batch: list[dict], genres: list[str]) -> tuple[dict[int, str], float]:
    from pydantic import BaseModel

    class Entry(BaseModel):
        nr: int
        genre: str

    class Answer(BaseModel):
        tracks: list[Entry]

    rows = "\n".join(
        f"{i}\t{t['artist']}\t{t['title']}\t{t['album']}\t{t['year'] or ''}\t{t['hint']}"
        for i, t in enumerate(batch))
    prompt = (
        "Assign each track exactly one genre from this list, written exactly as listed:\n"
        + ", ".join(genres) + "\n\n"
        "Use what you know about the artist and the track. The column 'library' names genres "
        "other tracks by the same artist already carry in my library - a strong hint, but a "
        "single track can differ (a remix, a side project). Titles with 'slowed', 'sped up' or "
        "'reverb' keep the genre of the original. If you really cannot tell, answer with an "
        "empty genre instead of guessing.\n\n"
        "nr\tartist\ttitle\talbum\tyear\tlibrary\n" + rows)
    resp = client().messages.parse(
        model=cfg.path("ai.model") or "claude-opus-5-5",
        max_tokens=16000,
        output_config={"effort": "low"},
        messages=[{"role": "user", "content": prompt}],
        output_format=Answer,
    )
    u = resp.usage
    spent = cost(u)
    if resp.stop_reason != "end_turn" or resp.parsed_output is None:
        raise RuntimeError(f"Claude stopped with {resp.stop_reason}")
    return {e.nr: e.genre.strip() for e in resp.parsed_output.tracks}, spent


def fill(log=print, limit: int | None = None, dry_run: bool = False) -> int:
    """Gives every genre-less track in the beets library a genre. Returns how many."""
    table = tagtidy.whitelist()
    if not table:
        log("  AI genres skipped - no whitelist")
        return 0
    genres = sorted(set(table.values()))
    lib = _library()
    items = list(lib.items())

    by_artist: dict[str, Counter] = defaultdict(Counter)
    for it in items:
        for g in it.get("genres") or []:
            by_artist[(it.artist or "").lower()][g] += 1

    skip = _load_skip()
    todo = [it for it in items
            if not it.get("genres") and it.path and it.path.decode(errors="replace") not in skip]
    if limit:
        todo = todo[:limit]
    if not todo:
        return 0
    log(f"  AI genres: {len(todo)} track(s) without a genre")

    done, total_cost = 0, 0.0
    for start in range(0, len(todo), BATCH):
        chunk = todo[start:start + BATCH]
        batch = [dict(artist=it.artist or "", title=it.title or "", album=it.album or "",
                      year=it.year,
                      hint=", ".join(g for g, _ in by_artist[(it.artist or "").lower()].most_common(3)))
                 for it in chunk]
        try:
            answer, spent = _ask(batch, genres)
        except Exception as e:  # one bad batch must not stop the night
            log(f"    ⚠ AI genre batch failed: {e}")
            continue
        total_cost += spent
        for i, it in enumerate(chunk):
            path = it.path.decode(errors="replace")
            g = table.get(tagtidy.simplify(answer.get(i, "")), "")
            if not g:
                skip.add(path)
                continue
            if dry_run:
                log(f"    {it.artist} – {it.title}: {g}")
            else:
                it.genres = [g]
                it.store()
                it.try_write()
            done += 1
        if not dry_run:
            _save_skip(skip)
        log(f"    {min(start + BATCH, len(todo))}/{len(todo)} checked, {done} genre(s) set, ≈ {total_cost:.2f} $")
    return done


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(description="Fill missing genres with Claude")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    if not available():
        print("AI is not configured (ai.enabled / ai.api_key)", file=sys.stderr)
        return 1
    t = time.time()
    n = fill(limit=a.limit, dry_run=a.dry_run)
    print(f"Done: {n} genre(s) in {time.time() - t:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
