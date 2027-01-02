"""The emergency brake: stops what a worker started before memory runs out, never the agent itself.

On 2026-12-25 a headless browser took a 4 GB machine from calm to frozen in half
a minute, between two patrols. So this looks every second, in a thread of its
own: a slow pass of the supervisor cannot delay it. It only reads /proc and
starts no program, because a machine short of memory may not manage to.

It also stops a worker's command that takes more than its ceiling, and tells the
system whom to kill first if memory runs out all the same: a worker's commands,
then workers, and only then the lead, the supervisor and T3.
"""

from __future__ import annotations

import collections
import contextlib
import ctypes
import json
import os
import re
import signal
import sys
import threading
import time
from pathlib import Path

import capacity

LOOK = 1.0              # seconds between looks
SURE = 2                # looks in a row that must agree
STALL = 40              # percent of the time in which everything here stood waiting for memory
STALL_OVER = 3.0        # seconds that share is taken over
SMALLEST = 50 * capacity.MB  # stopping less than this helps nobody
GRACE = 2.0             # between asking a program to stop and killing it
SETTLE = 5.0            # let the memory come back before stopping something else
NOTHING = 60.0          # between saying that there is nothing to stop
NOTE_EVERY = 10.0       # seconds between lines in the history while all is well
KEEP_DAYS = 7
AGENTS = ("claude", "codex")
ADOPT = 36              # PR_SET_CHILD_SUBREAPER
# Added to what the system weighs when it picks a process to kill: 1000 is all the memory there is. On 4 GB these
# count as 1.2 and 2.4 GB, more than the lead or T3 takes, so a worker or its command goes before them.
WORKER_SCORE = 300
COMMAND_SCORE = 600


def worker(pane: str) -> bool:
    """Whether what runs in this pane, or in these tests, is a worker's: anybody's but the lead's."""
    return not pane.startswith("orch-")


def raise_score(pid: int, score: int) -> None:
    """Have the system kill this process before others. Only ever upwards: that needs no rights, and children inherit
    it. Linux only; elsewhere there is no such file."""
    with contextlib.suppress(OSError, ValueError):
        path = Path(f"/proc/{pid}/oom_score_adj")
        if int(path.read_text()) < score:
            path.write_text(f"{score}\n")


# -- whose process is it ----------------------------------------------------
def born(pid: int) -> int:
    """When it started, in ticks since boot. With the number, this names one process and no other."""
    return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])


def adopt(command: list[str]) -> None:
    """Become `command`, and the parent of whatever its descendants leave behind.

    A server or browser that detaches itself would otherwise belong to nobody.
    Kept across exec. Linux only; elsewhere detached programs are not seen.
    The number and start time written here are the only proof of which process
    is the pane's: anybody may have the script's name among their arguments.
    """
    with contextlib.suppress(OSError, AttributeError):
        ctypes.CDLL(None, use_errno=True).prctl(ADOPT, 1, 0, 0, 0)
    with contextlib.suppress(OSError, IndexError, ValueError):
        Path(command[-1]).with_name("launcher").write_text(f"{os.getpid()} {born(os.getpid())}\n")
    if worker(Path(command[-1]).parent.name):
        raise_score(os.getpid(), WORKER_SCORE)
    os.execvp(command[0], command)


def table() -> dict[int, tuple[int, int, int, list[str]]]:
    """Every process we may look into: parent, start time, memory of its own, command."""
    found = {}
    for folder in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError, IndexError, ValueError):
            words = (folder / "cmdline").read_bytes().decode("utf-8", "replace").rstrip("\0").split("\0")
            fields = (folder / "stat").read_text().rsplit(")", 1)[1].split()
            size = sum(int(line.split()[1]) for line in (folder / "status").read_text().splitlines()
                       if line.startswith(("RssAnon:", "RssShmem:")))
            found[int(folder.name)] = (int(fields[1]), int(fields[19]), size * 1024, words)
    return found


def name_of(words: list[str]) -> str:
    """The program, without its arguments: those can hold secrets."""
    words = [words[0].split(" -")[0], *words[1:2]] if words else [""]  # Chrome puts its whole command line in the first word.
    names = [os.path.basename(word)[:40] for word in words]
    script = len(words) > 1 and "/" in words[1] and not words[1].startswith("-")
    if script and names[0].rstrip("0123456789.") in ("python", "node", "sh", "bash"):
        return names[1]
    return names[0] or "?"


def kept(words: list[str]) -> bool:
    """Agents, and what runs panes and runs. Never stopped, wherever they stand."""
    name = name_of(words)
    return re.split(r"[-.]", name)[0] in AGENTS or name == "tmux" or name == "orch.py" and bool({"_supervise", "_watch"} & set(words[2:4]))


def launchers(run_dir: Path, seen: dict) -> dict[int, str]:
    """The process each pane was started as, by number."""
    found = {}
    for path in (run_dir / "panes").glob("*/launcher"):
        with contextlib.suppress(OSError, ValueError):
            pid, start = map(int, path.read_text().split())
            if pid in seen and seen[pid][1] == start:
                found[pid] = path.parent.name
    return found


def testers(run_dir: Path, seen: dict) -> dict[int, Path]:
    """The processes that run tests for a task, and each one's folder. No pane is above them and no agent below."""
    found = {}
    for path in (run_dir / "tasks").glob("*/tests/launcher"):
        with contextlib.suppress(OSError, ValueError):
            pid, start = map(int, path.read_text().split())
            if pid in seen and seen[pid][1] == start:
                found[pid] = path.parent
    return found


def started(run_dir: Path, seen: dict, known: dict | None = None) -> tuple[list[dict], set[int]]:
    """What the agents of this run started, largest first, and every process that belongs to the run.

    `known` remembers whose each process was, so that one that outlives its pane still has an owner.
    """
    known = {} if known is None else known
    below = collections.defaultdict(list)
    for pid, row in seen.items():
        below[row[0]].append(pid)

    def tree(pid: int) -> list[int]:
        found, todo = [], [pid]
        while todo:
            found.append(todo.pop())
            todo += below[found[-1]]
        return found

    size = lambda pid: sum(seen[low][2] for low in tree(pid))  # noqa: E731
    tops, mine, agents = [], {}, set()
    tests = {pid: f"{folder.parent.name} tests" for pid, folder in testers(run_dir, seen).items()}
    for root, pane in {**launchers(run_dir, seen), **tests}.items():
        family = tree(root)
        mine.update(dict.fromkeys(family, pane))
        # The script starts the agent first, so its oldest child is the agent, whatever it is called. A test has none:
        # only the process that writes its result stays.
        safe = {root} if root in tests else {root, *sorted(below[root], key=lambda pid: (seen[pid][1], pid))[:1]}
        for pid in family:
            if kept(seen[pid][3]):  # And all that stands between it and the pane, such as a wrapper's shell.
                while pid != root:
                    safe.add(pid)
                    pid = seen[pid][0]
        agents |= safe
        tops += [(pane, pid) for pid in family if pid not in safe and seen[pid][0] in safe]
    for pid in [pid for pid, (start, _) in known.items() if pid not in seen or seen[pid][1] != start]:
        del known[pid]
    for pid, (_, pane) in list(known.items()):
        if pid not in mine and seen[pid][0] not in known and not any(kept(seen[low][3]) for low in tree(pid)):
            tops.append((pane, pid))
            mine.update(dict.fromkeys(tree(pid), pane))
    known.update({pid: (seen[pid][1], pane) for pid, pane in mine.items() if pid not in agents})
    things = []
    for pane, top in tops:
        first, whole = (top, seen[top][1]), size(top)  # The command as a whole, whatever part of it is taken.
        # Take the browser, not the shell or tool server that started it beside other work.
        while bigger := [pid for pid in below[top] if size(pid) * 3 >= size(top) * 2]:
            top = bigger[0]
        pids = tree(top)
        things.append({"pane": pane, "name": name_of(seen[top][3]), "bytes": size(top), "pids": {pid: seen[pid][1] for pid in pids},
                       "top": first, "whole": whole})
    return sorted(things, key=lambda thing: -thing["bytes"]), set(mine)


# -- how bad is it ----------------------------------------------------------
def stalled() -> int | None:
    """Microseconds in which everything here stood waiting for memory, since the start."""
    for path in [*(folder / "memory.pressure" for folder in capacity.cgroup_folders()), Path("/proc/pressure/memory")]:
        with contextlib.suppress(OSError, IndexError, ValueError):
            return int(path.read_text().splitlines()[1].rsplit("total=", 1)[1])
    return None


def verdict(free: int | None, stall: float, brake: int) -> str:
    """'' or the reason to stop something now."""
    if stall >= STALL:
        return f"programs stood waiting for memory {stall:.0f}% of the time"
    return f"only {free // capacity.MB} MB was free" if free is not None and free < brake else ""


def end(thing: dict, number: int) -> bool:
    """Signal each process that is still the same one. True if any was left."""
    left = False
    for pid, start in thing["pids"].items():
        handle = None
        with contextlib.suppress(OSError, IndexError, ValueError):
            # Held first, then checked: from here on the number cannot come to mean another process.
            handle = os.pidfd_open(pid) if hasattr(os, "pidfd_open") else None
            if born(pid) == start and Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
                left = True
                signal.pidfd_send_signal(handle, number) if handle is not None else os.kill(pid, number)
        if handle is not None:
            os.close(handle)
    return left


class Guard(threading.Thread):
    """`now` is a clock that only goes forward. The history has the time of day.

    `ceiling(pane)` says how many bytes one command of a pane's may take, 0 for any number.
    """

    def __init__(self, run_dir: Path, reserve: int, brake: int, ceiling=None):
        super().__init__(name="guard", daemon=True)
        self.dir, self.reserve, self.brake, self.ceiling = run_dir, reserve, brake, ceiling
        self.allowed: dict[tuple[int, int], int] = {}  # The highest ceiling each command has had.
        self.above: set[tuple[int, int]] = set()  # The commands that were over theirs at the last look.
        self.did: collections.deque = collections.deque()  # For the supervisor to report. Safe between threads.
        self.stalls: collections.deque = collections.deque()
        self.known: dict[int, tuple[int, str]] = {}
        self.agreed, self.hold, self.quiet, self.noted = 0, 0.0, 0.0, -NOTE_EVERY
        self.halt = threading.Event()

    def run(self) -> None:
        while not self.halt.wait(LOOK):
            with contextlib.suppress(Exception):  # The brake must outlive any surprise in /proc.
                self.look(time.monotonic())

    def stop(self) -> None:
        self.halt.set()
        if self.is_alive():
            self.join(GRACE + LOOK + 1)  # A program being stopped is seen through.

    def share(self, now: float) -> float:
        total = stalled()
        if total is None:
            return 0.0
        self.stalls.append((now, total))
        while len(self.stalls) > 2 and now - self.stalls[1][0] >= STALL_OVER:
            self.stalls.popleft()
        then, before = self.stalls[0]
        return min(100.0, max(0, total - before) / 1e4 / (now - then)) if now - then >= STALL_OVER - LOOK / 2 else 0.0

    def look(self, now: float) -> None:
        found, stall = capacity.memory(), self.share(now)
        free = found[0] if found else None
        why = verdict(free, stall, self.brake)
        self.agreed = self.agreed + 1 if why else 0
        act = self.agreed >= SURE and now >= self.hold
        close = free is not None and free < self.reserve or stall >= 10
        seen = table()
        things, mine = started(self.dir, seen, self.known)
        for pid, (_, pane) in self.known.items():  # What the agents started, and not the agents.
            if worker(pane):
                raise_score(pid, COMMAND_SCORE)
        over = self.limit(things)
        act = act and not over  # What it freed does not show yet.
        things = [thing for thing in things if thing not in over]
        if not over and not act and not (close and now - self.noted >= LOOK) and now - self.noted < NOTE_EVERY:
            return
        thing = things[0] if act and things and things[0]["bytes"] >= SMALLEST else None
        if thing:
            self.mark(thing, "braked")
        # Stopping comes first. A full disk or any other trouble with the history must not get in its way.
        if thing and self.finish(thing):
            self.hold = now + GRACE + SETTLE
            self.did.append({"why": why, **{key: thing[key] for key in ("pane", "name", "bytes")}})
        elif act and not thing and now >= self.quiet:
            self.quiet = now + NOTHING  # Said once a minute, looked for every second.
            self.did.append({"why": why, "name": None})
        self.noted = now
        with contextlib.suppress(OSError):
            self.note(free, stall, seen, things, mine, thing or next(iter(over), None))

    def mark(self, thing: dict, name: str, text: str = "") -> None:
        """Say in a test's folder why it was stopped. Before the signal: whatever it makes of the run is no result."""
        if thing["pane"].endswith(" tests"):
            with contextlib.suppress(OSError):
                (self.dir / "tasks" / thing["pane"].split()[0] / "tests" / name).write_text(text)

    def limit(self, things: list[dict]) -> list[dict]:
        """Stop each worker's command that has passed its ceiling, and say which. The agent is in none of them."""
        if not self.ceiling:
            return []
        stopped, above, allowed = [], set(), {}
        for thing in things:
            if not worker(thing["pane"]):
                continue
            top = thing["top"]
            # What was set aside for it may run out or be given back while it still runs.
            allowed[top] = most = max(self.allowed.get(top, 0), self.ceiling(thing["pane"]))
            if not most or thing["whole"] <= most:
                continue
            above.add(top)
            if top not in self.above:
                continue
            said = f"{thing['name']} took {thing['whole'] // capacity.MB} MB, over the ceiling of {most // capacity.MB} MB"
            self.mark(thing, "over", said)
            if self.finish(thing):
                stopped.append(thing)
                self.did.append({"why": "ceiling", "pane": thing["pane"], "name": thing["name"], "bytes": thing["whole"],
                                 "ceiling": most})
        self.above, self.allowed = above, allowed
        return stopped

    def finish(self, thing: dict) -> bool:
        """Stop it, by force if asking does not help. False if it was gone already."""
        if not end(thing, signal.SIGTERM):
            return False
        limit = time.monotonic() + GRACE
        while end(thing, 0) and time.monotonic() < limit:
            time.sleep(0.05)
        end(thing, signal.SIGKILL)
        return True

    def note(self, free: int | None, stall: float, seen: dict, things: list[dict], mine: set[int], stopped: dict | None = None) -> None:
        """One line of history: what is left and who has the rest, ours and not ours."""
        now = time.time()
        others = collections.Counter()
        for pid, (_, _, size, words) in seen.items():
            if pid not in mine:
                others[name_of(words)] += size
        ours = sum(seen[pid][2] for pid in mine)
        line = {"at": round(now), "free_mb": free // capacity.MB if free is not None else None, "stall": round(stall, 1),
                "ours_mb": ours // capacity.MB, "things": [[thing["pane"], thing["name"], thing["bytes"] // capacity.MB] for thing in things[:4]],
                "others": [[name, size // capacity.MB] for name, size in others.most_common(4)]}
        if stopped:
            line["stopped"] = [stopped["pane"], stopped["name"], stopped["bytes"] // capacity.MB]
        folder = self.dir / "patrol" / "load"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{time.strftime('%Y-%m-%d', time.localtime(now))}.jsonl"
        fresh = not path.exists()
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, separators=(",", ":")) + "\n")
        if fresh:
            for old in sorted(folder.glob("*.jsonl"))[:-KEEP_DAYS]:
                old.unlink()


if __name__ == "__main__":
    adopt(sys.argv[1:])
