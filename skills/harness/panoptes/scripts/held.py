"""A command a worker leaves with the engine instead of sitting through it.

`held.N` in the state is the one record of task N's command. It is cleared in the
same transaction that sends the news as task mail, so the worker is woken once,
and mail is kept until somebody has read it.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import guard
import runner
from store import Run, write_atomic

LATE = 30               # seconds past the limit before a silent runner is given up on
LINES, CHARS = 15, 1500  # of the output that go into the mail


class Busy(Exception):
    pass


def get(run: Run, num: int) -> dict | None:
    return run.get(f"held.{num}")


def numbers(run: Run) -> list[int]:
    return [int(row["key"].split(".")[1]) for row in
            run.rows("SELECT key FROM kv WHERE key LIKE 'held.%' AND value<>'null'")]


def waiting_on(run: Run, num: int) -> str | None:
    """What a task with a held command says it waits for, else None."""
    held = get(run, num)
    return held["text"] if held else None


# -- starting ----------------------------------------------------------------
def launcher_of(run: Run, pane: str) -> list[int] | None:
    try:
        return [int(word) for word in (run.dir / "panes" / pane / "launcher").read_text().split()][:2] or None
    except (OSError, ValueError):
        return None


def start(run: Run, task: dict, pane: str, command: str, text: str, span: float, minutes: float) -> tuple[Path, int]:
    """Record the command and take its lock. The caller then lets a runner have both."""
    num = task["num"]
    folder = run.task_dir(num) / "held"
    folder.mkdir(exist_ok=True)
    base = folder / f"{int(time.time())}-{os.urandom(3).hex()}"
    write_atomic(runner.file(base, "spec"), json.dumps(
        {"command": command, "cwd": str(Path.cwd()), "limit": span, "launcher": launcher_of(run, pane)}))
    handle = runner.lock(base)
    try:
        with run.tx(durable=True):
            if get(run, num) and not settle(run, num, time.time(), minutes):
                raise Busy(get(run, num)["command"])
            now = time.time()
            run.set(f"held.{num}", {"base": str(base), "pane": pane, "command": command, "text": text,
                                    "limit": span, "deadline": now + span})
            launched(run, f"held.{num}", base, now + span)
            run.set_task(num, waiting=text, progress=f"waiting for {text}"[:300], progressed=now, due=now + span, overdue=0)
    except BaseException:
        os.close(handle)
        raise
    return base, handle


def detach(base: Path, handle: int) -> None:
    """Start the runner on its own, so the tool call that asked for it can end. The lock goes with it."""
    try:
        with open(runner.file(base, "log"), "ab") as log:  # For the runner's own trouble.
            subprocess.Popen([sys.executable, str(Path(runner.__file__).resolve()), str(base)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=log, pass_fds=(handle,), start_new_session=True)
    finally:
        os.close(handle)


# -- what must be gone in the end --------------------------------------------
def launched(run: Run, record: str, base: Path, deadline: float) -> None:
    """Remember a runner until it and all it started are gone, whatever becomes of its result.

    Once `record` no longer names it, `sweep` ends it. In the transaction that writes `record`.
    """
    run.set(f"ran.{record}.{base.name}", {"record": record, "base": str(base), "deadline": deadline})


def stop(base: Path) -> None:
    """End a command, and what it started if nobody is left to do that."""
    runner.ask_to_stop(base)
    if not runner.locked(base) and not runner.result(base):
        runner.strays(base.name)


def sweep(run: Run, kind: str, now: float) -> None:
    """End every command of this kind whose record is gone, and forget it once nothing of it is left."""
    for row in run.rows("SELECT key FROM kv WHERE key LIKE ? AND value<>'null'", f"ran.{kind}.%"):
        ran = run.get(row["key"])
        if not ran or (run.get(ran["record"]) or {}).get("base") == ran["base"]:
            continue
        base = Path(ran["base"])
        runner.ask_to_stop(base)
        if runner.locked(base):
            if now > ran["deadline"] + LATE * 3:  # It hangs.
                for pid, started in guard.testers(run.dir, runner.processes()).items():
                    if started == base.parent:
                        guard.end({"pids": {pid: guard.born(pid)}}, signal.SIGKILL)
                runner.strays(base.name)
        elif not runner.strays(base.name):
            run.set(row["key"], None)


# -- what became of it -------------------------------------------------------
def tail(path: Path) -> str:
    """The end of the output, read from the end: it can be far larger than memory."""
    try:
        with open(path, "rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - 8192))
            text = log.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = [line.rstrip("\r").rsplit("\r", 1)[-1] for line in text.rstrip("\r\n").split("\n")]  # A progress bar: its last state.
    text = "\n".join(lines[-LINES:])
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|[\x00-\x08\x0b-\x1f\x7f]", "", text)[-CHARS:]


def status(found: dict | None) -> str:
    code = found["code"] if found else None
    return "exit status unknown" if code is None else f"killed by signal {-code}" if code < 0 else f"exit status {code}"


def brief(held: dict, found: dict | None) -> str:
    """The result in one line, for the lead."""
    how = "lost" if not found else status(found) if found["reason"] == "ended" else f"{found['reason']}, {status(found)}"
    return f"`{held['command'][:200]}`: {how}. Whole output: {runner.file(Path(held['base']), 'log')}"


def news(held: dict, found: dict | None) -> str:
    base = Path(held["base"])
    log = runner.file(base, "log")
    how = status(found)
    if not found:
        said = "Your held command is lost: the process watching it died, and what it had started was stopped. Run it again if you need it."
    elif found["reason"] == "ended":
        said = f"Your held command ended after {found['seconds']:.0f}s with {how}."
    elif found["reason"] == "time limit":
        said = f"Your held command passed its time limit of {held['limit'] / 60:.0f}m, so it was stopped ({how})."
    else:
        why = {"stopped": "it was asked to stop", "pane gone": "its pane closed"}.get(found["reason"], found["reason"])
        said = f"Your held command did not finish: {why} ({how})."
    last = tail(log)
    return (f"{said}\nCommand: {held['command'][:300]}\nWhole output: {log}\n"
            + (f"Last lines:\n{last}" if last else "It printed nothing."))


def clear(run: Run, num: int) -> None:
    run.set(f"held.{num}", None)


def settle(run: Run, num: int, now: float, minutes: float) -> bool:
    """If task `num`'s command is over, wake its worker with how it went. True if it was."""
    held = get(run, num)
    if not held:
        return False
    base = Path(held["base"])
    free = not runner.locked(base)  # Looked at first: a runner that has let go has written all it ever will.
    found = runner.result(base)
    if not found and not free and now < held["deadline"] + LATE:
        return False
    if not found:
        if not free:  # It hangs: the time is up all the same.
            found = {"reason": "time limit", "code": None, "seconds": held["limit"]}
    body = news(held, found)
    with run.tx(durable=True):
        if get(run, num) != held:
            return True
        if not runner.result(base):  # Lost or hung.
            run.after(lambda: (runner.ask_to_stop(base), runner.strays(base.name)))
        clear(run, num)
        run.set_task(num, waiting=None, due=now + minutes, overdue=0)
        run.set_pane(held["pane"], seen=now)  # The quiet clock starts again: the wait was no silence.
        tell(run, num, held, found, body)
    return True


def tell(run: Run, num: int, held: dict, found: dict | None, body: str) -> None:
    """Send a result as task mail, and keep it until a report shows that a worker had it (`orch report`).

    Mail a hook hands over counts as delivered although the hook's output can be lost.
    """
    run.set(f"woke.{num}", {"log": str(runner.file(Path(held["base"]), "log")), "said": brief(held, found)})
    run.send(f"T{num}", "supervisor", body)


def end(run: Run, num: int) -> tuple[dict, dict | None] | None:
    """The worker that left the command is done with the task. Stop it, and tell whoever comes next.

    Returns the command's record and, if it had finished by now, its result. This read is the cutoff:
    what finishes after it was stopped by this.
    """
    with run.tx(durable=True):
        held = get(run, num)
        if not held:
            return None
        base = Path(held["base"])
        found = runner.result(base)
        run.after(lambda: stop(base))  # Not before: rolled back, the command goes on. `sweep` covers a death in between.
        clear(run, num)
        task = run.task(num)
        if task and task["status"] in ("queued", "parked", "running"):
            if found and found["reason"] == "ended":
                tell(run, num, held, found, news(held, found))
            else:
                run.send(f"T{num}", "supervisor",
                         f"A command held for the worker before you was stopped before it finished. Run it again if you need it.\n"
                         f"Command: {held['command'][:300]}\nIts output so far: {runner.file(base, 'log')}")
    return held, found


def stop_pane(run: Run, pane: str) -> None:
    """A pane is being closed."""
    for num in numbers(run):
        held = get(run, num)
        if held and held["pane"] == pane:
            runner.ask_to_stop(Path(held["base"]))


def look(run: Run, now: float, minutes: float) -> None:
    sweep(run, "held", now)
    for num in numbers(run):
        with run.tx():
            held, task = get(run, num), run.task(num)
            if not held:
                continue
            if not task or task["status"] != "running" or task["pane"] != held["pane"]:
                end(run, num)
            else:
                settle(run, num, now, minutes)
