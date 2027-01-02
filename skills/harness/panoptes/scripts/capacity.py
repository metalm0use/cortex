"""How much of the machine is really left, and what each pane costs. Reads /proc and cgroups; no models involved."""

from __future__ import annotations

import os
from pathlib import Path

MB = 1024 * 1024


def _number(path: Path, key: str | None = None) -> int | None:
    try:
        text = path.read_text()
    except OSError:
        return None
    if key:
        text = next((line.split()[1] for line in text.splitlines() if line.split()[:1] == [key]), "")
    text = text.strip()
    return int(text) if text.isdigit() else None


def cgroup_folders(root: Path = Path("/sys/fs/cgroup"), own: Path = Path("/proc/self/cgroup")) -> list[Path]:
    """This process's cgroup and every parent, since any of them may hold the limit."""
    try:
        name = next(line[3:] for line in own.read_text().splitlines() if line.startswith("0::"))
    except (OSError, StopIteration):
        return []
    here = root / name.strip("/")
    return [folder for folder in (here, *here.parents) if folder == root or root in folder.parents]


def memory(meminfo: Path = Path("/proc/meminfo"), groups: list[Path] | None = None) -> tuple[int, int] | None:
    """(free, total) bytes under the tightest limit: the machine's or the container's. None if unknown."""
    total, free = _number_kb(meminfo, "MemTotal:"), _number_kb(meminfo, "MemAvailable:")
    if total is None or free is None:
        return None
    for folder in cgroup_folders() if groups is None else groups:
        limit, used = _number(folder / "memory.max"), _number(folder / "memory.current")
        if limit is None or used is None:
            continue
        # Given back under pressure: cache nobody uses, and roughly half of what is in use, as the kernel itself reckons.
        idle, warm, slab = (_number(folder / "memory.stat", key) or 0 for key in ("inactive_file", "active_file", "slab_reclaimable"))
        cache = idle + (warm + slab) // 2
        total, free = min(total, limit), min(free, max(0, limit - used + cache))
    return free, total


def _number_kb(path: Path, key: str) -> int | None:
    value = _number(path, key)
    return None if value is None else value * 1024


def oom_kills() -> int:
    return max((_number(folder / "memory.events", "oom_kill") or 0 for folder in cgroup_folders()), default=0)


def children_of() -> dict[int, list[int]]:
    found: dict[int, list[int]] = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            parent = int(stat.read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            continue
        found.setdefault(parent, []).append(int(stat.parent.name))
    return found


def tree(pid: int, children: dict[int, list[int]]) -> list[int]:
    return [pid, *(low for child in children.get(pid, []) for low in tree(child, children))]


def tree_bytes(pids: list[int]) -> dict[int, int]:
    """Memory of each process with everything it started. Shared pages are split, not counted twice."""
    children = children_of()

    def own(pid: int) -> int:
        folder = Path("/proc") / str(pid)
        found = _number_kb(folder / "smaps_rollup", "Pss:")
        return found if found is not None else _number_kb(folder / "status", "VmRSS:") or 0

    return {pid: sum(map(own, tree(pid, children))) for pid in pids}


def tree_work(pids: list[int]) -> dict[int, tuple[float, int]]:
    """(processor seconds, disk bytes) so far for each process with everything it started, finished children included."""
    children, tick = children_of(), os.sysconf("SC_CLK_TCK")

    def own(pid: int) -> tuple[float, int]:
        folder, seconds, moved = Path("/proc") / str(pid), 0.0, 0
        try:
            seconds = sum(map(int, (folder / "stat").read_text().rsplit(")", 1)[1].split()[11:15])) / tick
            moved = sum(int(line.split()[1]) for line in (folder / "io").read_text().splitlines()
                        if line.startswith(("read_bytes", "write_bytes")))
        except (OSError, IndexError, ValueError):
            pass
        return seconds, moved

    found = {}
    for pid in pids:
        parts = [own(low) for low in tree(pid, children)]
        found[pid] = (sum(part[0] for part in parts), sum(part[1] for part in parts))
    return found


def pressure(folders: list[Path] | None = None, proc: Path = Path("/proc/pressure")) -> dict[str, float]:
    """Percent of the last minute in which work stood waiting for the processor, the disk or memory.

    Load alone misleads: it counts processes waiting for a slow disk as if the
    processor were busy. Without these files, load is all there is.
    """
    places = [(folder, "{}.pressure") for folder in (cgroup_folders() if folders is None else folders)] + [(proc, "{}")]
    found: dict[str, float] = {}
    for kind in ("cpu", "io", "memory"):
        for folder, name in places:
            try:
                line = (folder / name.format(kind)).read_text().splitlines()[0]
                found[kind] = float(dict(part.split("=") for part in line.split()[1:])["avg60"])
                break  # Our own container first; the whole machine only if that is all we can see.
            except (OSError, IndexError, KeyError, ValueError):
                continue
    if not found:
        try:
            found["cpu"] = min(100.0, 20 * os.getloadavg()[0] / (os.cpu_count() or 1))
        except OSError:
            pass
    return found


def left_behind(run: str, closed: set[str]) -> dict[str, list[int]]:
    """Processes started from panes that have closed since, by pane."""
    found: dict[str, list[int]] = {}
    for path in Path("/proc").glob("[0-9]*/environ"):
        try:
            env = dict(item.split("=", 1) for item in path.read_bytes().decode("utf-8", "replace").split("\0") if "=" in item)
        except OSError:
            continue
        if env.get("CORTEX_ORCH_RUN") == run and env.get("CORTEX_ORCH_PANE") in closed:
            found.setdefault(env["CORTEX_ORCH_PANE"], []).append(int(path.parent.name))
    return found
