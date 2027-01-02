"""Refresh the run's project map without waiting for Git or reading files in the supervisor."""

from __future__ import annotations

import contextlib
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import places
from store import Run, write_atomic


def refresh(run: Run) -> None:
    if run.config.get("brief_parts") != "on":
        return
    try:
        with run.tx():
            generation = run.get("map_generation", 0) + 1
            run.set("map_generation", generation)
        here = Path(__file__).resolve()
        frozen = run.dir / "engine" / here.name
        child = subprocess.Popen([sys.executable, str(frozen if frozen.is_file() else here), str(run.dir), str(generation)],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 cwd="/", start_new_session=True)
        threading.Thread(target=child.wait, daemon=True).start()
    except Exception as exc:
        note_failure(run, "start", exc)


def build(run: Run, generation: int) -> None:
    try:
        if run.get("map_generation") != generation:
            return
        text = places.project_map(run.config["cwd"], strict=True) or "# Project map\n\nNo Git checkout here.\n"
        with run.tx():
            if run.get("map_generation") == generation:
                write_atomic(run.dir / "map.md", text, flush=False)
    except Exception as exc:  # The last good map stays in place.
        note_failure(run, "write", exc)


def note_failure(run: Run, action: str, exc: Exception) -> None:
    """A map failure must never fail the launch or merge that asked for it."""
    with contextlib.suppress(OSError, sqlite3.Error):
        run.log("error", f"Could not {action} the project map: {exc}")


if __name__ == "__main__":
    run = Run(Path(sys.argv[1]))
    with contextlib.closing(run.db):
        build(run, int(sys.argv[2]))
