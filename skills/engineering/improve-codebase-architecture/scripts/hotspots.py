#!/usr/bin/env python3
"""Where a repository keeps changing: files by number of commits, and pairs that change together."""

from __future__ import annotations

import argparse
import collections
import itertools
import subprocess
import sys
from pathlib import Path

PROSE = {".md", ".rst", ".txt", ".lock", ".log"}
SWEEP = 30  # A commit touching more files than this is a rename or a reformat, and says nothing about pairs.


def history(repo: str, commits: int) -> list[list[str]]:
    # "--" keeps a path from being read as an option; -z keeps unusual file names whole.
    done = subprocess.run(["git", "-C", repo, "log", f"-n{commits}", "--no-merges", "--name-only", "-z", "--format=%x01", "--relative", "--", "."],
                          capture_output=True)
    if done.returncode:
        raise SystemExit(done.stderr.decode(errors="replace").strip() or "git log failed")
    found = []
    for part in done.stdout.decode(errors="replace").split("\x01")[1:]:
        found.append(sorted({name.strip("\n") for name in part.split("\0") if name.strip("\n")}))
    return found


def lines_of(path: Path) -> int | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None  # Deleted or renamed since.
    return None if b"\0" in data[:8000] else data.count(b"\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", default=".", help="a repository, or a folder in one")
    parser.add_argument("--commits", type=int, default=300, help="how far back to look (default 300)")
    parser.add_argument("--top", type=int, default=15)
    parser.add_argument("--all", action="store_true", help="count documents, logs and lock files too")
    args = parser.parse_args()
    commits = [[name for name in names if args.all or Path(name).suffix.lower() not in PROSE] for names in history(args.path, args.commits)]
    changes = collections.Counter(name for names in commits for name in names)
    sizes = {name: lines_of(Path(args.path) / name) for name in changes}
    alive = {name for name, size in sizes.items() if size is not None}
    pairs = collections.Counter(pair for names in commits if len(names) <= SWEEP
                                for pair in itertools.combinations([name for name in names if name in alive], 2))
    print(f"{len(commits)} commits\n\nchanges  lines  file")
    for name, count in sorted(((name, changes[name]) for name in alive), key=lambda item: (-item[1], item[0]))[:args.top]:
        print(f"{count:7}  {sizes[name]:5}  {name}")
    print("\ntogether  of the less-changed one's changes")
    for (one, other), count in sorted(pairs.items(), key=lambda item: (-item[1], item[0]))[:args.top]:
        if count > 1:
            print(f"{count:8}  {count / min(changes[one], changes[other]):4.0%}  {one}  +  {other}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
