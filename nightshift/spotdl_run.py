"""spotDL with Nightshift's own check of what it picked (see guests.py).

Started by path in place of the `spotdl` command, with the same arguments.
"""
import sys
from pathlib import Path


def allow_more_files() -> None:
    """Lifts the limit of open files as far as the system allows.

    spotDL leaves a few open behind every track. Docker starts a program with
    1024 of them, and on a playlist of 951 tracks that was used up after some
    four hundred: 272 tracks failed in the first attempt with "Too many open
    files" (01.01.2027).
    """
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        wanted = 65536 if hard == resource.RLIM_INFINITY else min(hard, 65536)
        if soft != resource.RLIM_INFINITY and soft < wanted:
            resource.setrlimit(resource.RLIMIT_NOFILE, (wanted, hard))
    except (ImportError, OSError, ValueError):
        pass


if __name__ == "__main__":
    # Its own folder must not be searched for modules: names in here are
    # everyday words that spotDL's dependencies may use too.
    here = str(Path(__file__).resolve().parent)
    sys.path[:] = [p for p in sys.path if p and str(Path(p).resolve()) != here]
    sys.path.insert(0, str(Path(here).parent))
    allow_more_files()

    from nightshift import guests

    try:
        guests.install()
    except Exception as e:
        print(f"Guest check not in place: {type(e).__name__}", flush=True)

    from spotdl import console_entry_point

    sys.argv[0] = "spotdl"
    sys.exit(console_entry_point())
