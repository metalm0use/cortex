"""Were we too hard on the machine? Reads the history that the brake and the patrol write; no models involved."""

from __future__ import annotations

import datetime
import json
import time
from pathlib import Path

GAP = 180               # silence this long while a run was open means a frozen or stopped machine


def rows(folders: list[Path], since: float) -> list[dict]:
    """Every reading of these runs, oldest first. Runs older than the brake have one reading a minute and no names."""
    found = []
    for folder in folders:
        for path in [*(folder / "patrol").glob("[0-9]*.jsonl"), *(folder / "patrol" / "load").glob("*.jsonl")]:
            if path.stat().st_mtime < since:
                continue
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    row = json.loads(line)
                    at = row["at"] if isinstance(row["at"], (int, float)) else datetime.datetime.strptime(
                        row["at"], "%Y-%m-%dT%H:%M:%S%z").timestamp()
                except (ValueError, KeyError, TypeError):
                    continue  # The last line before a crash may be cut short.
                if at >= since and row.get("free_mb") is not None:
                    found.append({**row, "at": at, "run": folder.name})
    return sorted(found, key=lambda row: row["at"])


def listed(pairs: list) -> str:
    return ", ".join(f"{' '.join(map(str, pair[:-1]))} {pair[-1]} MB" for pair in pairs if pair[-1] >= 50)


def report(folders: list[Path], hours: float, now: float | None = None) -> str:
    now = now or time.time()
    found = rows(folders, now - hours * 3600)
    if not found:
        return f"Nothing was recorded in the last {hours:g} hours."
    clock = lambda at, form="%d %b %H:%M": time.strftime(form, time.localtime(at))  # noqa: E731
    low = min(found, key=lambda row: row["free_mb"])
    named = next((row for row in sorted(found, key=lambda row: row["free_mb"]) if "things" in row), None)
    lines = [f"{clock(found[0]['at'])} to {clock(found[-1]['at'])}, {len(found)} readings from {len({row['run'] for row in found})} runs",
             f"least free memory: {low['free_mb']} MB at {clock(low['at'])}"]
    if named:
        lines += [f"  who had it, at {clock(named['at'])} with {named['free_mb']} MB free: our panes {named['ours_mb']} MB" + (f", of which {text}" if (text := listed(named["things"])) else ""),
                  f"  not ours: {listed(named['others']) or 'nothing large'}"]
    stops = [row for row in found if row.get("stopped")]
    lines.append(f"stopped by the brake: {len(stops) or 'nothing'}")
    lines += [f"  {clock(row['at'])}  {listed([row['stopped']])}, with {row['free_mb']} MB free" for row in stops[-5:]]
    # Only inside one run: between runs nobody looks.
    gaps, last = [], {}
    for row in found:
        before = last.get(row["run"])
        if before and row["at"] - before["at"] > GAP:
            gaps.append((before, row))
        last[row["run"]] = row
    for before, after in gaps[-5:]:
        lines.append(f"no readings {clock(before['at'], '%d %b %H:%M:%S')} to {clock(after['at'], '%H:%M:%S')}: the machine or the run stood still. "
                     f"Last: {before['free_mb']} MB free" + (f"; {listed(before['things'])}" if before.get("things") else ""))
    lines += ["", "hour           least free   waiting for memory   most of ours"]
    hour: dict[str, list] = {}
    for row in found:
        hour.setdefault(clock(row["at"], "%d %b %H:00"), []).append(row)
    for name, part in hour.items():
        wait = max(row.get("stall") or (row.get("pressure") or {}).get("memory") or 0 for row in part)
        ours = [row["ours_mb"] for row in part if "ours_mb" in row]
        lines.append(f"{name:<14} {min(row['free_mb'] for row in part):>7} MB {wait:>18.0f}% {f'{max(ours)} MB' if ours else '-':>14}")
    return "\n".join(lines)
