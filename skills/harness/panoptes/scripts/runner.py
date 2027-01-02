"""Runs one command to its end, or stops it, and writes down how that went.

It needs no database and knows nothing of panes: `stop` says when the command must
go. Its files share one name: `.log` all output, `.json` the result, written whole
or not at all, `.lock` held for as long as this process lives, `.stop` asks it to end.
A lock, not a process number, says it is alive: a sandbox has numbers of its own.
"""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import guard
from store import write_atomic

LOOK = 0.2
GRACE = 2.0             # between asking a program to stop and killing it
GIVE_UP = 5.0           # after that, a process that cannot die is left to the machine
MARK = "CORTEX_HELD"    # in the command's surroundings, so its processes are found when this one is gone
ASKED_TO_END = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


def file(base: Path, kind: str) -> Path:
    return base.with_name(f"{base.name}.{kind}")


def lock(base: Path) -> int | None:
    """Take the lock that says the command is being looked after. A child that gets the handle shares it."""
    handle = os.open(file(base, "lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(handle)
        return None
    return handle


def locked(base: Path) -> bool:
    try:
        handle = lock(base)
    except FileNotFoundError:
        return False
    if handle is None:
        return True
    os.close(handle)
    return False


def result(base: Path) -> dict | None:
    try:
        return json.loads(file(base, "json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def ask_to_stop(base: Path) -> None:
    with contextlib.suppress(OSError):
        file(base, "stop").touch()


# -- the processes -----------------------------------------------------------
def processes() -> dict[int, tuple[int, int]]:
    """Every process: its parent and when it started."""
    found = {}
    for folder in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError, IndexError, ValueError):
            fields = (folder / "stat").read_text().rsplit(")", 1)[1].split()
            found[int(folder.name)] = (int(fields[1]), int(fields[19]))
    return found


def below(tops: list[int], seen: dict) -> dict[int, int]:
    """The processes under these, with their start times, so a reused number is never signalled."""
    found, todo = {}, list(tops)
    while todo:
        parent = todo.pop()
        for pid, (of, started) in seen.items():
            if of == parent and pid not in found:
                found[pid] = started
                todo.append(pid)
    return found


def strays(token: str) -> bool:
    """Kill what a command left behind when the process looking after it is gone. True if anything was there."""
    mark, seen = f"{MARK}={token}".encode(), processes()
    marked = []
    for pid in seen:
        with contextlib.suppress(OSError):
            if pid != os.getpid() and mark in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"):
                marked.append(pid)
    guard.end({"pids": {**{pid: seen[pid][1] for pid in marked}, **below(marked, seen)}}, signal.SIGKILL)
    return bool(marked)


@contextlib.contextmanager
def scope(folder: Path):
    """Keep a resource tied to this invocation, including across PID namespaces."""
    base = folder / f"scoped-{uuid.uuid4().hex}"
    handle = lock(base)
    if handle is None:
        raise RuntimeError("Could not lock the command's scope.")
    asked: list[int] = []
    before = {number: signal.signal(number, lambda got, _frame: asked.append(got)) for number in ASKED_TO_END}
    try:
        yield base, asked
    finally:
        os.close(handle)
        file(base, "lock").unlink(missing_ok=True)
        for number, handler in before.items():
            signal.signal(number, handler)


def scope_alive(base: Path) -> bool:
    if file(base, "lock").exists() and locked(base):
        return True
    strays(base.name)
    file(base, "lock").unlink(missing_ok=True)
    return False


def foreground(command: str, base: Path, stop: Callable[[], int]) -> int:
    """Run with the caller's streams, then clean up anything the shell leaves running."""
    if code := stop():
        return code
    parent = os.getpid()

    def stop_with_parent() -> None:
        # The engine sweeps descendants. The shell itself may still be between fork and exec when we die.
        with contextlib.suppress(OSError, AttributeError):
            ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL, 0, 0, 0)  # PR_SET_PDEATHSIG
        if os.getppid() != parent:
            os._exit(128 + signal.SIGKILL)

    child = subprocess.Popen(["sh", "-c", command], env={**os.environ, MARK: base.name},
                             start_new_session=True, preexec_fn=stop_with_parent)  # noqa: PLW1509
    try:
        while True:
            if code := stop():
                return code
            try:
                code = child.wait(timeout=LOOK)
                return code if code >= 0 else 128 - code
            except subprocess.TimeoutExpired:
                pass
    finally:
        if child.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()
        strays(base.name)


# -- one command -------------------------------------------------------------
def hold(command: str, base: Path, limit: float, stop: Callable[[], str], cwd: str | None = None) -> dict:
    """Run `command` in a shell for at most `limit` seconds, or until `stop` gives a reason.

    Whatever it started ends with it, detached or not. The caller holds the lock.
    """
    with contextlib.suppress(OSError, AttributeError):  # What detaches itself stays below this process.
        ctypes.CDLL(None, use_errno=True).prctl(guard.ADOPT, 1, 0, 0, 0)
    asked: list[int] = []
    before = {number: signal.signal(number, lambda got, _frame: asked.append(got)) for number in ASKED_TO_END}
    began, code, reason, child = time.monotonic(), None, "could not start", None
    try:
        with open(file(base, "log"), "ab") as log:
            try:
                if why := "stopped" if asked else stop():  # A stop that came first: it never starts.
                    reason = why
                else:
                    child = subprocess.Popen(["sh", "-c", command], cwd=cwd, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                         env={**os.environ, MARK: base.name}, preexec_fn=os.setpgrp)  # noqa: PLW1509
            except OSError as exc:
                log.write(f"Could not start: {exc}\n".encode())
        while child:
            code = reap(child, code)[0]
            if code is not None:
                reason = "ended"
            elif asked:
                reason = "stopped"
            elif time.monotonic() - began >= limit:
                reason = "time limit"
            elif not (reason := stop()):
                time.sleep(LOOK)
                continue
            break
        if child:
            code, child = sweep(child, code), None
        found = {"reason": reason, "code": code, "seconds": round(time.monotonic() - began, 1)}
        write_atomic(file(base, "json"), json.dumps(found) + "\n")
        return found
    finally:
        if child:  # Leaving on an error must not leave the command behind.
            sweep(child, code)
        for number, handler in before.items():
            signal.signal(number, handler)


def reap(child: subprocess.Popen, code: int | None) -> tuple[int | None, bool]:
    """Collect what has ended, adopted processes too. The command's status (negative: a signal), and whether any is left."""
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return code, False
        if not pid:
            return code, True
        if pid == child.pid:
            code = child.returncode = os.waitstatus_to_exitcode(status)


def sweep(child: subprocess.Popen, code: int | None) -> int | None:
    """End everything the command started that still runs: ask first, then kill."""
    began = time.monotonic()
    while True:
        code, left = reap(child, code)
        spent = time.monotonic() - began
        if not left or spent > GRACE + GIVE_UP:
            return code
        if code is None:  # Also where there is no /proc to look in.
            with contextlib.suppress(OSError):
                os.killpg(child.pid, signal.SIGTERM if spent < GRACE else signal.SIGKILL)
        guard.end({"pids": below([os.getpid()], processes())}, signal.SIGTERM if spent < GRACE else signal.SIGKILL)
        time.sleep(0.05)


# -- as a program of its own -------------------------------------------------
def alive(pid: int, started: int) -> bool:
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return False
    return fields[0] != "Z" and int(fields[19]) == started


def watching(base: Path, launcher: list[int] | None) -> Callable[[], str]:
    """When a pane's command must go: asked to, or the process the pane was started as is gone.

    A launcher that cannot be seen at the start says nothing: a sandbox shows other numbers.
    """
    if launcher and not alive(*launcher):
        launcher = None

    def stop() -> str:
        if file(base, "stop").exists() or not base.parent.is_dir():
            return "stopped"
        return "pane gone" if launcher and not alive(*launcher) else ""

    return stop


def serve(base: Path) -> dict:
    spec = json.loads(file(base, "spec").read_text(encoding="utf-8"))
    return hold(spec["command"], base, spec["limit"], watching(base, spec["launcher"]), spec["cwd"])


if __name__ == "__main__":
    serve(Path(sys.argv[1]))
