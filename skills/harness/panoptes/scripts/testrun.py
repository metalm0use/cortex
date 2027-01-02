"""Tests that code runs after a worker reports done, so nobody has to run them again.

`test.N` is the command `orch add --test` gave task N. `testing.N` stands from the
report until the result has been acted on, in one transaction, so it is said once
whoever dies meanwhile. `tested.N` is the latest result, tied to the files tested.
As a program of its own it runs one command, outside every pane.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import files
import guard
import held
import room as memory
import runner
from store import LIVE, Run, home, write_atomic

LATE = 60               # seconds past the limit, and for reading the files, before a silent runner is given up on
TRIES = 2               # runs that may end without a result before the lead is told so
STARVED = 30 * 60       # a due test that cannot start for this long is told to the lead


def get(run: Run, num: int) -> dict | None:
    return run.get(f"testing.{num}")


def numbers(run: Run) -> list[int]:
    return [int(row["key"].split(".")[1]) for row in
            run.rows("SELECT key FROM kv WHERE key LIKE 'testing.%' AND value<>'null'")]


def wanted(run: Run, num: int) -> dict | None:
    return run.get(f"test.{num}")


def in_brief(test: dict | None) -> str:
    if not test:
        return ""
    command = test["command"]
    fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", command)), default=0))
    newline = "" if command.endswith("\n") else "\n"
    return ("\n\n## Tests\n\nRun this command yourself before you report. Code runs it again after your report "
            f"in the task's folder.\n\n{fence}sh\n{command}{newline}{fence}\n")


def reported(run: Run, num: int, pane: str, summary: str, crossed: str, checker: str | None, uncommitted: str) -> None:
    """A tested task is done. What would be said or opened now waits for the result. In the report's transaction."""
    run.set(f"tested.{num}", None)
    run.set(f"testing.{num}", {"id": os.urandom(4).hex(), "pane": pane, "summary": summary, "crossed": crossed,
                               "uncommitted": uncommitted, "checker": checker, "base": None, "deadline": None, "lost": 0})


def drop(run: Run, num: int) -> bool:
    """The work is taken over or sent back: end its test, and apply nothing from it. True if one was due or running."""
    testing = get(run, num)
    if not testing:
        return False
    if base := testing["base"]:
        run.after(lambda: runner.ask_to_stop(Path(base)))  # Not before: a rolled-back drop keeps its test.
    run.set(f"testing.{num}", None)
    return True


def forget(run: Run, num: int) -> None:
    """The lead sends the work back: the count of failures starts again, and the old result is about old work."""
    drop(run, num)
    run.set(f"failed.{num}", None)
    run.set(f"tested.{num}", None)
    run.set(f"test-note.{num}", None)


def told(run: Run, num: int) -> None:
    """The lead has this report's "done". Kept in the transaction that sends it, so it is not said again."""
    if notice := run.get(f"report-notice.{num}"):
        run.set(f"report-notice.{num}", {**notice, "told": True})


def replace(run: Run, task: dict, test: dict | None) -> None:
    """Change the command and restart any owed testing in the edit's transaction."""
    num = task["num"]
    pending = get(run, num)
    report = run.get(f"report-notice.{num}") or pending or {}
    checker = run.get(f"checking.{num}") or report.get("checker")
    carried = (run.get(f"failed.{num}") or {}).get("crossed", "") + (run.get(f"test-note.{num}") or "")
    forget(run, num)
    run.set(f"test.{num}", test)
    folder = run.task_dir(num)
    (folder / "tests.md").unlink(missing_ok=True)
    if task["status"] != "review" or not (report or run.get(f"report.{num}")):
        if carried:
            run.set(f"test-note.{num}", carried)
        return
    summary = task["summary"]
    if report.get("summary", summary) != summary:
        return  # It reached review without a new report.
    crossed = (pending or report).get("crossed", "") + (carried if not report.get("told") else "")
    uncommitted = report.get("uncommitted", run.get(f"uncommitted.{num}", ""))
    if test:
        run.set(f"checking.{num}", None)
        reported(run, num, task["pane"] or "outside", summary, crossed, checker, uncommitted)
    elif checker:
        run.set(f"checking.{num}", checker)
        if pending and crossed and not report.get("told"):
            run.send("orch", task["pane"] or "outside", f"T{num} is done and goes to its check.{crossed}")
    elif pending and not report.get("told"):
        run.send("orch", task["pane"] or "outside", f"T{num} done: {summary}\nReport: {folder / 'report.md'}{crossed}{uncommitted}")
        told(run, num)


# -- what a result says -------------------------------------------------------
def stale(run: Run, task: dict, result: dict) -> str:
    """Why the result does not speak of the files as they are now, or ''."""
    if result["moved"]:
        return "the files changed while the tests ran"
    if result["tree"] and files.state(run, task["cwd"]) != result["tree"]:
        return f"the files in {task['cwd']} have changed since"
    return ""


def during(result: dict) -> str:
    """What is known to be stale without reading the files again."""
    return "the files changed while the tests ran" if result["moved"] else ""


def line(result: dict, old: str) -> str:
    said = {"passed": "Tests passed", "failed": "Tests failed", "no result": "Tests gave no result (neither pass nor failure)"}
    text = f"{said[result['status']]}: {result['why']}. Run by code: `{result['command'][:300]}`"
    text += f", on the files as Git tree {result['tree'][:12]}." if result["tree"] else \
        ". There is no Git here, or it could not read the files, so nothing ties this to the files."
    return text + (f" STALE: {old}." if old else "")


def for_review(run: Run, task: dict) -> list[str]:
    """What a reviewer's brief says about the tests of the work."""
    num = task["num"]
    result = run.get(f"tested.{num}")
    if get(run, num):
        said = f"Code still has to run them or is running them. Do not run them meanwhile; `orch tests T{num}` says how they went."
    elif result:  # No Git here: a reviewer's brief is written in the supervisor's pass.
        said = line(result, during(result)) + f" Whole output: {result['log']}"
        if result["status"] == "passed" and result["tree"] and not result["moved"]:
            said += (f"\nBefore you rely on this, run `orch tests T{num}`. Leave these tests out only if it says the "
                     "result still holds; otherwise run them.")
    else:
        return []
    return ["", "## Tests run by code", "", said]


def prior_failure(earlier: dict | None) -> str:
    if not earlier:
        return ""
    why = earlier.get("why")
    if not why:  # An older run stored only the original message.
        why = earlier["said"].removeprefix("Tests failed: ").partition(". Run by code:")[0]
    return f"\nThey failed before ({' '.join(why.split())[:160]}) and it was sent back once."


def on_verdict(run: Run, num: int) -> str:
    """What goes to the lead with a check's verdict: how the tests went, and work that is not committed yet."""
    task = run.task(num)
    note = run.get(f"uncommitted.{num}", "") if task and task["worktree"] else ""
    result = run.get(f"tested.{num}")
    if not result:
        return note
    return (f"\n{line(result, during(result))} `orch tests T{num}` says whether this still holds."
            + prior_failure(run.get(f"failed.{num}")) + note)


def before_accept(run: Run, task: dict) -> tuple:
    """(the pending test's id, the stored result, why it is stale). Asks Git, so it is not for inside a transaction."""
    num = task["num"]
    testing, result = get(run, num), run.get(f"tested.{num}")
    old = ""
    if result and not testing:
        try:
            old = stale(run, task, result)
        except Exception as exc:  # What cannot be checked must not stop the acceptance.
            old = f"it could not be checked against the files ({type(exc).__name__})"
    return testing and testing["id"], result, old


def on_accept(run: Run, task: dict, seen: tuple) -> str:
    """What the lead should know when it takes the work. '' for work without a test. seen: from before_accept."""
    num = task["num"]
    testing, result, old = seen
    now = get(run, num)
    if (now and now["id"]) != testing or run.get(f"tested.{num}") != result:
        return f"Its test result changed meanwhile: `orch tests T{num}` says what there is."
    if testing:
        return "Its tests had not finished, so they are stopped and there is no result."
    return line(result, old) if result else ""


def show(run: Run, task: dict) -> str:
    num = task["num"]
    with run.tx():
        test, result, testing = wanted(run, num), run.get(f"tested.{num}"), get(run, num)
    if not test:
        return f"T{num} has no test command."
    if testing:
        where = f"running since its report, output: {testing['base']}.log" if testing["base"] else "due, not started yet"
        return f"T{num}: its tests are {where}. Command: {test['command']}"
    if not result:
        return f"T{num}: no result yet; its tests run when its worker reports done. Command: {test['command']}"
    last, old = held.tail(Path(result["log"])), stale(run, task, result)
    holds = "\nThe result still holds: the files are as tested." if result["tree"] and not old else ""
    return (f"T{num}: {line(result, old)}{holds}\nWhole output: {result['log']}"
            + (f"\nLast lines:\n{last}" if last else ""))


# -- the supervisor's step ----------------------------------------------------
def look(watch) -> None:
    """Start what is due, act on what has ended and end what nobody wants any more. It never waits."""
    run = watch.run
    for num in numbers(run):
        testing, task = get(run, num), run.task(num)
        if not testing:
            continue
        if not task or task["status"] != "review":
            with run.tx():
                if get(run, num) == testing and (run.task(num) or {}).get("status") != "review":
                    drop(run, num)
        elif testing["base"]:
            collect(watch, num, testing)
        else:
            start(watch, num, task, testing)
    held.sweep(run, "testing", watch.now)


def start(watch, num: int, task: dict, testing: dict) -> None:
    run, test = watch.run, wanted(watch.run, num)
    if not test:
        return  # The command was removed after this pass saw it due.
    pane = run.pane(testing["pane"])
    if pane and pane["status"] in LIVE:  # Its worker could still edit the files.
        return blocked(watch, num, testing, f"its worker's pane {pane['name']} is still open")
    if watch.now < max(run.get("oom_until", 0), run.get("brake_until", 0)):
        return blocked(watch, num, testing, "the machine was short of memory, so nothing is started for a while")
    patrol = home().parent / "patrol"
    patrol.mkdir(parents=True, exist_ok=True)
    machine = os.open(patrol / "tests.lock", os.O_RDWR | os.O_CREAT, 0o600)
    handles = [machine]
    try:
        try:
            fcntl.flock(machine, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:  # Perhaps another run's.
            return blocked(watch, num, testing, f"another test holds this machine's one test lock ({patrol / 'tests.lock'})")
        watch.measured = 0.0  # Somebody may have set memory aside since the last reading.
        watch.measure()
        room = run.get("capacity") or {}
        if room.get("slots", 1) < 1:
            return blocked(watch, num, testing, "there is no free memory slot (`orch capacity` shows who has them)")
        suite = memory.alone(test["command"])
        if why := suite and memory.turn(run.config, f"{run.dir}/T{num} tests", suite):
            return blocked(watch, num, testing, why)
        folder = run.task_dir(num) / "tests"
        folder.mkdir(exist_ok=True)
        for name in ("launcher", "braked", "over"):
            (folder / name).unlink(missing_ok=True)
        base = folder / f"{int(time.time())}-{os.urandom(3).hex()}"
        write_atomic(runner.file(base, "spec"), json.dumps(
            {"command": test["command"], "cwd": task["cwd"], "limit": test["limit"]}))
        handles.append(runner.lock(base))
        with run.tx(durable=True):
            if get(run, num) != testing or run.task(num)["status"] != "review":
                return
            deadline = watch.now + test["limit"] + LATE
            run.set(f"testing.{num}", {**testing, "base": str(base), "deadline": deadline, "since": None})
            held.launched(run, f"testing.{num}", base, deadline)
        if room:  # Taken now: the next reading may be seconds away.
            run.set("capacity", {**room, "slots": max(0, room["slots"] - 1)})
        # Nothing of this run reaches the command: it must not steer the run, or the lead's tmux.
        clean = {key: value for key, value in os.environ.items() if not key.startswith(("CORTEX_ORCH_", "TMUX"))}
        # An agent wrote it: what it decides is a contact's, and takes the user's words, not theirs for the typing.
        clean["AI_AGENT"] = clean.get("AI_AGENT") or "1"
        with open(runner.file(base, "err"), "ab") as err:  # For the runner's own trouble.
            subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(run.dir), str(num), str(base)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err, env=clean,
                             pass_fds=handles, start_new_session=True)
        run.log("tests", f"T{num}: started")
    finally:
        for handle in handles:
            os.close(handle)


def blocked(watch, num: int, testing: dict, why: str) -> None:
    """A test that is due cannot start. After STARVED the lead is told once; the test stays due."""
    run, since = watch.run, testing.get("since") or watch.now
    tell = not testing.get("told") and watch.now - since >= STARVED
    if testing.get("since") and not tell:
        return
    with run.tx(durable=tell):
        if get(run, num) != testing:
            return
        run.set(f"testing.{num}", {**testing, "since": since, "told": testing.get("told") or tell})
        if tell:
            run.send("orch", testing["pane"], f"T{num} tests are due but have not been able to start for "
                     f"{(watch.now - since) / 60:.0f}m: {why}. They stay due and start by themselves once that clears.")


def collect(watch, num: int, testing: dict) -> None:
    run, base = watch.run, Path(testing["base"])
    if runner.locked(base):  # Looked at first: a runner that has let go has written all it ever will.
        if watch.now > testing["deadline"]:
            runner.ask_to_stop(base)
        if watch.now > testing["deadline"] + LATE:  # It hangs.
            for pid, started in guard.testers(run.dir, runner.processes()).items():
                if started == base.parent:
                    guard.end({"pids": {pid: guard.born(pid)}}, signal.SIGKILL)
            runner.strays(base.name)
        return
    try:
        found = json.loads(runner.file(base, "tested").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        found = None
        runner.strays(base.name)
    if found and found["braked"]:
        run.set("brake_until", max(run.get("brake_until", 0), watch.now + watch.brake_hold))
    if found and found["reason"] == "run stopped" and not found["braked"]:
        with run.tx(durable=True):
            if get(run, num) == testing:
                run.set(f"testing.{num}", {**testing, "base": None, "deadline": None})
        return
    with run.tx(durable=True):
        if get(run, num) == testing:
            decide(run, num, testing, judge(num, testing, found, wanted(run, num)))


def judge(num: int, testing: dict, found: dict | None, test: dict) -> dict:
    """Pass, failure or neither, from what the runner left."""
    base = Path(testing["base"])
    result = {"command": test["command"], "log": str(runner.file(base, "log")), "tree": None, "moved": False,
              "id": testing["id"]}
    if not found:
        return {**result, "status": "no result", "why": "the process watching the command was lost"}
    result.update(tree=found["after"], moved=found["before"] != found["after"])
    code, seconds = found["code"], f"{found['seconds']:.0f}s"
    ended = "exit status unknown" if code is None else f"killed by signal {-code}" if code < 0 else f"exit status {code}"
    if over := found.get("over"):
        return {**result, "status": "failed", "why": f"stopped: {over}"}
    if found["braked"]:
        return {**result, "status": "no result", "why": "the emergency brake stopped it to keep the machine from running out of memory"}
    if found["reason"] == "ended":
        return {**result, "status": "passed" if code == 0 else "failed", "why": f"{ended} after {seconds}"}
    if found["reason"] == "time limit":
        return {**result, "status": "failed", "why": f"stopped at its time limit of {test['limit'] / 60:g}m"}
    if found["reason"] == "could not start":
        return {**result, "status": "failed", "why": held.tail(runner.file(base, "log")) or "it could not be started"}
    return {**result, "status": "no result", "why": f"it was {found['reason']} ({ended})"}


def decide(run: Run, num: int, testing: dict, result: dict) -> None:
    """Act on a result, once: everything it leads to is stored with the end of `testing.N`."""
    folder = run.task_dir(num)
    last = held.tail(Path(result["log"]))
    with run.tx(durable=True):
        task = run.task(num)
        if get(run, num) != testing or task["status"] != "review":
            return  # Accepted, sent back or cancelled meanwhile: no late result is applied.
        if result["status"] == "no result" and testing["lost"] + 1 < TRIES:
            run.set(f"testing.{num}", {**testing, "base": None, "deadline": None, "lost": testing["lost"] + 1})
            run.log("tests", f"T{num}: no result ({result['why']}), so they run once more")
            return
        old = "the files changed while the tests ran" if result["moved"] else ""
        said = line(result, old)
        output = f"Whole output: {result['log']}" + (f"\nLast lines:\n{last}" if last else "")
        write_atomic(folder / "tests.md", f"{said}\n{output}\n")
        run.set(f"tested.{num}", result)
        run.set(f"testing.{num}", None)
        run.log("tests", f"T{num}: {result['status']}: {result['why']}")
        earlier = run.get(f"failed.{num}")
        uncommitted = testing.get("uncommitted", "")
        arguing = run.row("SELECT id FROM debates WHERE task=? AND outcome IS NULL", num)
        done = f"T{num} done: {testing['summary']}\nReport: {folder / 'report.md'}{testing['crossed']}{uncommitted}"
        if result["status"] == "failed":
            # Reviewers must not have the work changed under them. Work from outside has no worker to send it back to.
            if not earlier and not arguing and testing["pane"] != "outside":
                run.set(f"failed.{num}", {"said": f"{said}\n{output}", "why": result["why"], "crossed": testing["crossed"]})
                feedback = (f"The tests of your work, run by code after your report, failed.\n{said}\n{output}\n\n"
                            "Fix the cause and report again. If they fail again, the lead gets it.\n")
                write_atomic(folder / "feedback.md", feedback)
                run.set_task(num, status="queued", feedback=feedback[:500], crashes=0, revisions=task["revisions"] + 1)
                return
            body = done + (earlier or {}).get("crossed", "") + f"\n{said}\n{output}"
            if earlier:
                body += f"\n\nThey failed before, and it was sent back once:\n{earlier['said']}"
            if testing["checker"]:
                body += "\nNo check was opened."
            run.send("orch", testing["pane"], body)
            told(run, num)
            return
        tail = f"\n{said}\nWhole output: {result['log']}"
        if result["status"] == "passed" and result["tree"] and not old:
            # The runner looked before and after its run; the files may have changed since.
            tail += f"\nThat is the state tested; `orch tests T{num}` says whether it still holds."
        if testing["checker"]:
            run.set(f"checking.{num}", testing["checker"])
            crossed = testing["crossed"] + (earlier or {}).get("crossed", "")
            if crossed or result["status"] != "passed":
                run.send("orch", testing["pane"], f"T{num} is done and goes to its check.{crossed}"
                                                  + (tail if result["status"] != "passed" else ""))
        else:
            run.send("orch", testing["pane"], done + (earlier or {}).get("crossed", "") + tail + prior_failure(earlier))
            told(run, num)


# -- as a program of its own --------------------------------------------------
def serve(run_dir: Path, num: int, base: Path) -> None:
    run = Run(run_dir)
    testing = get(run, num)
    if not testing or testing["base"] != str(base):
        return
    # The brake finds the command through this, and ends what is below this process but not the process itself.
    write_atomic(base.parent / "launcher", f"{os.getpid()} {guard.born(os.getpid())}\n")
    guard.raise_score(os.getpid(), guard.COMMAND_SCORE)  # A worker's command in all but name.
    spec = json.loads(runner.file(base, "spec").read_text(encoding="utf-8"))
    looked = [0.0, ""]

    def stop() -> str:
        if runner.file(base, "stop").exists() or not base.parent.is_dir():
            return "stopped"
        if time.monotonic() - looked[0] >= 1:
            try:
                now = get(run, num)
                looked[:] = time.monotonic(), ("run stopped" if run.get("status") != "active" else
                                               "stopped" if not now or now["base"] != str(base) else "")
            except sqlite3.Error:  # Such as a lock held too long. The command goes on, and this looks again.
                looked[0] = time.monotonic()
        return looked[1]

    before = files.state(run, spec["cwd"])
    found = runner.hold(spec["command"], base, spec["limit"], stop, spec["cwd"])
    braked = (base.parent / "braked").exists()
    after = files.state(run, spec["cwd"]) if found["code"] is not None else before  # None: it never started.
    over = base.parent / "over"
    if over.exists():
        found["over"] = over.read_text(encoding="utf-8", errors="replace")
    write_atomic(runner.file(base, "tested"), json.dumps({**found, "before": before, "after": after, "braked": braked}) + "\n")


if __name__ == "__main__":
    serve(Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3]))
