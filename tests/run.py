#!/usr/bin/env python3
"""Run Cortex's whole test suite: small parts side by side, in files that do not wait for the disk.

    python tests/run.py                  everything
    python tests/run.py test_t3 test_inputs.CutShort    only these modules or classes
    python tests/run.py --jobs 2         fewer at a time, for a busy machine

A part that fails runs once more, alone. It then counts as passed, but is named: it may be a test that needs a quiet
machine, or a real fault that shows only now and then. The exit code is 1 when any part fails twice."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
PATHS = [str(HERE / "orch"), str(HERE)]
PART = 6                     # Tests in one part. Small, so that no long one is left alone at the end.
LIMIT = 600                  # Seconds for one part.
REAL_DISK = {"test_outage"}  # What a power cut leaves is what these test.
PYTEST = {"test_hotspots"}
# Not /tmp: Codex's sandbox puts an empty .git and .codex there while it works, and a test's folder is then in a repository.
TEMP = "/var/tmp" if os.path.isdir("/var/tmp") else None


def flat(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flat(item)
        else:
            yield item.id()


def parts(names: list[str]) -> list[list[str]]:
    """Every test once, in parts of one module each, the modules with the most tests first."""
    sys.path[:0] = PATHS
    chosen = names or sorted(path.stem for path in [*HERE.glob("test_*.py"), *(HERE / "orch").glob("test_*.py")])
    found = []
    for name in chosen:
        if name.split(".")[0] in PYTEST:
            found.append((0, [name]))
            continue
        tests = list(flat(unittest.defaultTestLoader.loadTestsFromName(name)))
        if not tests:
            raise SystemExit(f"{name}: no tests found")
        found += [(len(tests), tests[at:at + PART]) for at in range(0, len(tests), PART)]
    return [tests for _, tests in sorted(found, key=lambda one: -one[0])]


def run(tests: list[str], temp: str) -> tuple[int, float, str]:
    """(exit code, seconds, what it said) of one part."""
    module = tests[0].split(".")[0]
    path = PATHS if module in REAL_DISK else [str(HERE / "quick"), *PATHS]
    env = {**os.environ, "TMPDIR": temp, "PYTHONPATH": os.pathsep.join(path)}
    command = [sys.executable, "-W", "ignore", "-m", "unittest", *tests]
    if module in PYTEST:
        if not shutil.which("uvx"):
            return 1, 0.0, f"{module} needs pytest: install uv, or run it with pytest yourself"
        command = ["uvx", "pytest", "-q", str(HERE / f"{module}.py")]
    began = time.monotonic()
    with tempfile.TemporaryFile("w+", errors="replace") as said:  # A pipe would stay open with a process a test left.
        proc = subprocess.Popen(command, cwd=HERE.parent, env=env, stdin=subprocess.DEVNULL, stdout=said, stderr=said)
        try:
            code = proc.wait(LIMIT)
        except subprocess.TimeoutExpired:
            proc.terminate()  # The tests clean up after themselves on this.
            try:
                proc.wait(30)
            except subprocess.TimeoutExpired:
                proc.kill()
            code = 124
        said.seek(0)
        return code, time.monotonic() - began, said.read()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("names", nargs="*")
    parser.add_argument("--jobs", type=int, default=max(2, (os.cpu_count() or 2) - 1))  # With more, tests missed their time limits.
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="cortex-", dir=TEMP, ignore_cleanup_errors=True) as temp:
        return suite(args, temp)


def suite(args, temp: str) -> int:
    began, todo = time.monotonic(), parts(args.names)
    done, count, again, times = 0, 0, [], []
    with ThreadPoolExecutor(max(1, args.jobs)) as pool:
        for work in as_completed(waiting := {pool.submit(run, tests, temp): tests for tests in todo}):
            tests, (code, seconds, said) = waiting[work], work.result()
            done += 1
            times.append((seconds, tests[0]))
            if code:
                again.append((tests, said))
                print(f"failed, to run again alone: {tests[0]} and {len(tests) - 1} more", flush=True)
            else:
                count += sum(int(number) for number in re.findall(r"^Ran (\d+) test|^(?:.* )?(\d+) passed", said, re.M)
                             for number in number if number)
            if not done % 50:
                print(f"{done} of {len(todo)} parts, {time.monotonic() - began:.0f}s", flush=True)
    failed = 0
    for tests, first in again:
        code, _, said = run(tests, temp)
        names = ", ".join(dict.fromkeys(re.findall(r"^(?:FAIL|ERROR): (\S+)", first, re.M))) or tests[0]
        if code:
            failed += 1
            print(f"\nFAILED TWICE: {names}\n{said[-6000:]}")
        else:
            count += len(tests)
            print(f"\npassed only when alone: {names}\n{first if len(first) < 8000 else first[:6000] + ' [...] ' + first[-2000:]}")
    print(f"\n{count} tests passed, {failed} parts failed, {len(again) - failed} passed only when alone, "
          f"{time.monotonic() - began:.0f}s. Slowest: " +
          ", ".join(f"{name.split('.', 1)[0]} {seconds:.0f}s" for seconds, name in sorted(times, reverse=True)[:5]))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
