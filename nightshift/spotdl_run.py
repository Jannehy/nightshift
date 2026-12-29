"""spotDL with Nightshift's own check of what it picked (see guests.py).

Started by path in place of the `spotdl` command, with the same arguments.
"""
import sys
from pathlib import Path

if __name__ == "__main__":
    # Its own folder must not be searched for modules: names in here are
    # everyday words that spotDL's dependencies may use too.
    here = str(Path(__file__).resolve().parent)
    sys.path[:] = [p for p in sys.path if p and str(Path(p).resolve()) != here]
    sys.path.insert(0, str(Path(here).parent))

    from nightshift import guests

    try:
        guests.install()
    except Exception as e:
        print(f"Guest check not in place: {type(e).__name__}", flush=True)

    from spotdl import console_entry_point

    sys.argv[0] = "spotdl"
    sys.exit(console_entry_point())
