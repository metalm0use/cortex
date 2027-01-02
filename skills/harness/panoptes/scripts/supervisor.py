"""The watchdog. Plain code that keeps work moving while models think.

Each tick: notice dead panes, reap finished ones, recover stalled ones, move
debates along, rotate the orch, start queued work, and deliver mail.
"""

from __future__ import annotations

import fcntl
import json
import os
import shlex
import subprocess
import time
import traceback
from pathlib import PurePosixPath

import allowed
import briefing
import capacity
import claims
import debate
import decisions
import files
import guard
import handover
import held
import lessons
import limits
import news
import panes
import patrol
import policy
import refusal
import room
import t3
import testrun
import trust
from store import IDLE, LIVE, OWED, SIGNED_OUT, Run, digest, flush_path, write_atomic

TICK = 2.0
TRUST_GRACE = 5         # let a new pane draw before reading its screen for a trust question
START_GRACE = 60        # a new pane must report in within this time
QUIET_WARNING = 20 * 60  # a busy pane this silent is worth a look
RING_AGAIN = 20
REAP_GRACE = 45         # after a report, let the turn end on its own first
IDLE_NUDGE = 45
MAX_NUDGES = 3
SETTLE = 5              # let an idle pane be, briefly, before chasing it
MAX_NAGS = 2
BUSY_QUIET = 60
UNREACHED = 120         # an idle worker that waits for nothing has its mail by then, or the engine is at fault
CLOSE_AFTER = 15 * 60   # keep a finished run and its lead this long for a follow-up, or while someone is looking
CLOSE_EARLY = 120       # and at least this long when memory is short
MAX_CRASHES = 3
PARK_GRACE = 300        # time to write a handoff before the pane is closed anyway
LONGEST_WAIT = 30 * 60  # beyond this, waiting in an open pane wastes memory: park
LAST_CALL = 10 * 60     # between asking a late worker and telling the orch
QUEUE_NOTICE = 2 * 60 * 60
CODEX_WAIT = (" Run tests or a build of more than a few seconds with `orch wait \"the tests\" --time 10m --run \"your command\"`, "
              "with time enough for it and yield_time_ms 2000. If that returns a running session, the engine has it: leave it "
              "running and end your turn at once. You are woken with the result, so do not call write_stdin, sleep or read the log. "
              "If it was refused, settle that first. If the command must run outside the sandbox, ask for that on this call.")
CHECK_ANYWAY = 2 * 60 * 60  # A lead with nothing to act on is left alone this long at most.
PARK_STALLED = 600      # a turn that cannot retry for this long gives its pane up
BAD_PASSES = 10
WARM_LINE = panes.WARM_LINE
UNWATCHED = 60          # seconds without a completed pass before the board says so
MEASURE = 10            # seconds between memory readings
FLUSH_EVERY = 60        # what changed since is made to survive a power cut
OOM_HOLD = 300
LEAD_WAIT = 600         # after a kill by the system, this long for the lead to be back before workers start without it


def heartbeat_age(run: Run) -> float:
    return time.time() - run.get("heartbeat", 0)


def unwatched(run: Run) -> float | None:
    """Since when nobody has looked after an active run, or None if somebody does."""
    seen = run.get("heartbeat") or (run.dir / "run.json").stat().st_mtime  # A new run has had no pass yet.
    return seen if run.get("status") == "active" and time.time() - seen > UNWATCHED else None


def cache_life(run: Run, agent: str) -> float:
    return run.config["cache_minutes"].get(agent, 5) * 60


def last_used(run: Run, task: dict) -> float:
    return (run.row("SELECT max(seen) AS at FROM panes WHERE session=?", task["session"])["at"] or 0) if task["session"] else 0


def warm_until(run: Run, task: dict) -> float:
    """When the provider forgets this task's session, after which reopening it is paid for in full."""
    return last_used(run, task) + cache_life(run, run.config["pools"][task["pool"]]["agent"])


def park(run: Run, task: dict, why: str, rule: dict) -> None:
    """Pause running work: a handoff on disk, then its pane closes. Its session, edits and worktree all stay."""
    num, path = task["num"], run.task_dir(task["num"]) / "handoff.md"
    with run.tx(durable=True):
        run.set_task(num, parking=time.time(), due=time.time() + PARK_GRACE, waiting=None, **rule)
        run.set("typing", [*run.get("typing", []), [task["pane"], " ".join(
            f"{panes.BELL} Pause T{num}: {why}. At the next safe point stop anything you started that still runs, write a handoff to "
            f"{path}, then run: orch report parked -m \"where it stands\" --file {path}".split())]])
        run.log("task", f"T{num} is asked to park: {why}")


def set_aside(run: Run, num: int, old: str | None) -> None:
    """Move the handoff of an earlier pause away: were it left, a missing new one would go unnoticed.

    Call it once the request for a new one is committed, with the `digest` from before, so a request that fails
    leaves the old one where it was. A worker that has not finished a turn has not taken it over, so it stays.
    """
    path, task = run.task_dir(num) / "handoff.md", run.task(num)
    if old and digest(path) == old and (run.get(f"passed.{num}") or {}).get("pane") != task["pane"]:
        path.replace(path.with_name("handoff-old.md"))
        flush_path(path.parent)


def wake(run: Run, task: dict, note: str = "", sender: str = "orch") -> bool:
    """Queue a parked task again. False, with nothing done, if it is no longer parked.

    A note becomes task mail in the same transaction, so it cannot be dropped.
    """
    num = task["num"]
    with run.tx(durable=True):
        if run.task(num)["status"] != "parked":  # Somebody else woke, parked or cancelled it since the caller looked.
            return False
        if note:
            run.send(f"T{num}", sender, note)
        # `parking` stays set, so the start knows this work was paused rather than lost.
        run.set_task(num, status="queued", parking=time.time(), wake=None, wake_on=None, wake_room=None)
        run.set(f"cancelled_wake.{num}", None)
        run.log("task", f"T{num} woken")
    return True


def write_start(run: Run) -> None:
    """What the lead said it would do first, from the state. Safe to call at any time."""
    said = run.get("start")
    if said:
        path = run.dir / "handoffs" / f"{said['pane']}-start.md"
        if not path.is_file():
            write_atomic(path, said["text"])


def park_holds(run: Run, task: dict) -> dict | None:
    """The task a requested but unfinished park still waits for, so a lost worker must not restart yet.

    A cancelled one still holds: wake_parked then leaves the wake or cancel decision to the orch.
    """
    other = run.task(task["wake_on"]) if task["parking"] and task["wake_on"] else None
    if other and (other["status"] != "accepted" or other["worktree"]):
        return other
    return None


def session_of(pane: dict | None) -> dict:
    """What a task takes over from its pane. The pair goes together: a pane that never learnt its session
    leaves the task the one it had."""
    return {"session": pane["session"], "session_tokens": pane["tokens"]} if pane and pane["session"] else {}


def keep_unfiled(run: Run, num: int) -> None:
    """A report that was written but never filed: take its lessons over, and keep it from being written over."""
    folder = run.task_dir(num)
    path = folder / "report.md"
    if not path.is_file():
        return
    text = path.read_text(encoding="utf-8", errors="replace")
    lessons.copy(run, num, text)
    mark = digest(path)
    if mark != run.get(f"report.{num}"):  # Named by what it holds, so doing this again adds nothing.
        write_atomic(folder / f"report-unfiled-{mark}.md", text)


def lost_worker(run: Run, num: int, name: str, why: str, now: float | None = None, reason: str = "",
                screen: str = "") -> None:
    """Decide what task `num` becomes now that its worker `name` is gone. The one place that does.

    `why` is all a caller knows: "crashed" (it exited, hung or never launched), "silent" (closed for ending without a
    report), "late" (closed at its handoff deadline), "cut off" (its provider failed), "stopped" (by the user), or
    "gone" (found closed, and nobody knows why any more). Everything else is read from the task and the dead pane's row,
    so a supervisor that dies between closing a pane and calling this loses nothing.
    """
    now = now or time.time()
    with run.tx():  # A park, report or cancel may have landed since the caller looked.
        task = run.task(num)
        if not task or task["status"] != "running" or task["pane"] != name:
            return
        pane = run.pane(name)
        pane = pane if pane and pane["task"] == num else None
        keep = {**session_of(pane), "waiting": None}
        keep_unfiled(run, num)
        run.release_mail(f"T{num}", "earlier worker")  # What it read and did not finish goes to the next one.
        held.end(run, num)  # What it left running goes too, and the next one is told.

        other = park_holds(run, task)
        # A park whose handoff deadline has passed is carried out, whoever found the pane closed.
        parks = bool(other) or why == "late" or bool(task["parking"] and task["due"] and now >= task["due"])
        # A failed provider's retry time. A resume is the user saying go, unless the pane had been closed for it already.
        retry = pane["retry_at"] if pane and pane["retry_at"] and pane["retry_at"] > now else None
        if why == "stopped" and pane and pane["status"] in LIVE:
            retry = None

        if why == "silent" and not parks and not run.unread(f"T{num}") and task["kind"] != "work":
            why, reason = "crashed", "it stopped without a usable report"  # A check never ends without a verdict.
        if why == "crashed":
            keep["crashes"] = task["crashes"] + 1
            if keep["crashes"] >= MAX_CRASHES:
                run.set_task(num, status="failed", parking=None, summary=f"Gave up after {keep['crashes']} tries: {reason}", **keep)
                tail = "\n".join(screen.splitlines()[-12:])
                run.send("orch", "supervisor", f"T{num} failed: {reason}, {keep['crashes']} times. Unread task mail: "
                                               f"{run.unread(f'T{num}')}. Last screen:\n{tail}")
                if task["debate"]:
                    debate.abandon(run, task["debate"], f"T{num} kept failing")
                return

        if parks or retry:
            if other:
                keep["wake"] = None  # Only the prerequisite ends this wait.
            elif retry:
                keep.update(wake=retry, wake_room=None)  # Room must not bring it back before its provider can.
            cut_off = retry or why == "cut off"
            run.set_task(num, status="parked", parking=None, summary=f"cut off: {pane['detail']}" if cut_off and pane else
                         "Parked without a handoff; its session was kept.", **keep)
            run.log("task", f"T{num} parked: its worker is gone ({why})")
            if parks and why not in ("stopped", "cut off"):
                said = f"until T{other['num']}, as asked, but wrote no handoff" if other else \
                    "but wrote no handoff in time. Its session was kept"
                run.send("orch", "supervisor", f"T{num} is parked{' ' if other else ', '}{said}{f': {reason}' if reason else ''}.")
        elif why == "silent" and not run.unread(f"T{num}"):
            path = run.task_dir(num) / "report.md"
            if not path.exists():
                write_atomic(path, f"(No report filed. Last message:)\n\n{pane['detail'] if pane else ''}\n")
            lessons.copy(run, num, path.read_text(encoding="utf-8", errors="replace"))  # The last message may hold one.
            run.set(f"report.{num}", digest(path))  # It stands as the report now.
            run.set_task(num, status="review", summary="Stopped without reporting; check the work itself.", **keep)
            run.send("orch", "supervisor", f"T{num} stopped without a report. Its last message is in {path}. "
                                           "Check the actual changes before accepting.")
        else:  # Unread mail lands here too: its sender was told "sent", so a new worker reads it.
            run.set_task(num, status="queued", **keep)
            run.log("task", f"T{num} requeued: {reason or why}")


def lacks(run: Run, num: int, other: int) -> str | None:
    """How task `num`'s existing worktree can get what task `other` landed, if it does not have it."""
    tree, landed = run.dir / "worktrees" / f"T{num}", run.get(f"landed.{other}")
    # A merged task's folder is only kept for a while. It works in the normal checkout now.
    task = run.task(num)
    if not landed or not tree.is_dir() or (task and not task["worktree"]):
        return None  # No worktree yet: it is checked once one has been made.
    done, said = files.git(str(tree), "rev-parse", "--git-common-dir")
    if not done or os.path.realpath(os.path.join(tree, said)) != landed["store"]:
        return None  # Another repository: its commit was never meant to be in this one.
    if files.git(str(tree), "merge-base", "--is-ancestor", landed["commit"], "HEAD")[0]:
        return None
    said = f"T{num} waited for T{other}, but its worktree does not contain commit {landed['commit']}. Nothing there was changed."
    # Git writes over ignored files, and no merge flag stops that in every case, so compare them here.
    own = files.git(str(tree), "ls-files", "--others", "-z")
    theirs = files.git(str(tree), "ls-tree", "-r", "--name-only", "-z", landed["commit"])
    if not own[0] or not theirs[0]:
        return f"{said} Its files could not be compared with that commit, so look at {tree} first"
    paths = {PurePosixPath(name) for name in theirs[1].split("\0") if name}
    taken = paths.union(*(path.parents for path in paths))
    clash = [name for name in own[1].split("\0")
             if name and (PurePosixPath(name) in taken or not paths.isdisjoint(PurePosixPath(name).parents))]
    if clash:
        more = f" and {len(clash) - 12} more" if len(clash) > 12 else ""
        return (f"{said} Merging it would overwrite untracked or ignored files in {tree}: {', '.join(clash[:12])}{more}. "
                "Move them out of the way first")
    return f"{said} Run `git -C {shlex.quote(str(tree))} merge {landed['commit']}` (or ask the user to)"


def stranded(run: Run, task: dict) -> str | None:
    """Why a parked task will not come back unless someone is asked to act, or None."""
    if task["status"] != "parked" or task["wake"] or task["wake_room"]:
        return None
    other = run.task(task["wake_on"]) if task["wake_on"] else None
    if not other:
        return f"T{task['num']} is parked with no scheduled wake"
    if other["status"] in ("queued", "running") or (other["status"] == "parked" and (other["wake"] or other["wake_room"])):
        return None
    return f"T{task['num']} is parked, waiting for T{other['num']} ({other['status']})"


def lost(state: dict, task: dict) -> str | None:
    """How an answer ended without being delivered, or None. Accepting it does not bring it back."""
    if task["status"] in ("blocked", "failed", "cancelled"):
        return task["status"]
    return state.get("missing", {}).get(str(task["num"])) if task["status"] in ("accepted", "parked") else None


def comparison(run: Run) -> list[str]:
    """What a comparison has really done so far, from the stored state. Empty for other runs."""
    state = run.get("comparison")
    if not state:
        return []

    def who(pool: str) -> str:
        agent = run.config["pools"][pool]["agent"]
        return f"{pool} ({dict(claude='Claude Code', codex='Codex').get(agent, agent)})"

    lines, missing = [], {}
    for num in state["answers"]:
        task = run.task(num)
        ended = lost(state, task)
        if ended:
            missing[num] = ended
        note = f", after it ended as {ended}: no completed answer" if ended and ended != task["status"] else ""
        lines.append(f"  T{num} answer by {who(task['pool'])}: {task['status']}{note}")
    rows = [run.row("SELECT * FROM debates WHERE id=?", ident) for ident in state["debates"]]
    if not rows:
        lines.append("  no paired debate has started")
    for row in rows:
        roles, stage, outcome = run.get(f"debate.{row['id']}.roles"), row["stage"], row["outcome"]
        if not outcome:
            reached = f"open at the {stage} stage, no verdict yet"
        elif outcome == "abandoned":
            reached = f"abandoned at the {stage} stage, no verdict"
        elif stage == "attack":
            reached = f"{outcome}: the attack found nothing, so nothing was defended or judged"
        elif stage == "defend":
            reached = f"{outcome}: the author conceded every finding, so no judge was needed"
        else:
            reached = f"{outcome}: attacked, defended and judged by {', '.join(map(who, roles['judge']))}"
        lines.append(f"  D{row['id']} on T{row['task']}, reviewer {who(roles['attack'][0])}: {reached}")
        note = run.get(f"debate.{row['id']}.note")
        if note:
            lines.append(f"    {note}")
        if run.task(row["task"])["revisions"] > state.get("revisions", {}).get(str(row["task"]), 0):
            lines.append(f"    T{row['task']} was sent back after this opened, so D{row['id']} covers the earlier version")
        settled = outcome and f"D{row['id']}" not in run.get("needs", {})
        lines += [f"    {'settled by the user, see verdict' if item['ruling'] == 'open' and settled else item['ruling']}: "
                  f"{item['claim']}" for item in run.get(f"debate.{row['id']}", [])]
        if outcome == "abandoned":
            stages = [str(path) for name in ("attack", "defend")
                      if (path := debate.folder(run, row) / f"{name}.json").is_file()]
            if stages:
                lines.append(f"    reported before it stopped: {', '.join(stages)}")
        elif outcome:
            lines.append(f"    verdict: {run.dir / 'debates' / ('D%d' % row['id']) / 'verdict.md'}")
    for row in run.rows("SELECT * FROM debates WHERE task IN (?,?)", *state["answers"]):
        if row["id"] not in state["debates"]:
            kind = "debate" if row["max_rounds"] else "check"
            lines.append(f"  also D{row['id']} on T{row['task']}, a separate {kind}: {row['outcome'] or 'open'}, "
                         f"{row['stage']} stage")
            if row["outcome"]:
                lines.append(f"    verdict: {run.dir / 'debates' / ('D%d' % row['id']) / 'verdict.md'}")
    watched = [run.task(num) for num in state["answers"]]
    watched += [task for row in rows for task in run.rows("SELECT * FROM tasks WHERE debate=?", row["id"])]
    stuck = [f"  {why}" for task in watched if (why := stranded(run, task))]
    lines += stuck
    if missing or stuck or any(row["outcome"] == "abandoned" for row in rows):
        status = "incomplete"
    elif rows and all(row["outcome"] for row in rows) and all(
            run.task(num)["status"] in ("review", "accepted") for num in state["answers"]):
        status = "complete"
    else:
        status = "in progress"
    return [f"COMPARISON: {status}", *lines]


class Supervisor:
    brake_hold = OOM_HOLD  # `testrun` cannot ask for it: this module imports that one.

    def __init__(self, run: Run):
        self.run = run
        self.measured = 0.0
        self.oom = capacity.oom_kills()
        self.contracts: dict[int, str] = {}
        self.screens: dict[str, str] = {}
        self.noted = ""
        self.flushed, self.saved = 0.0, None
        self.viewed = 0.0
        self.logs: dict = {}  # What spending limits read of each log, so an unchanged one is not read twice.
        reserve = run.config.get("memory", {}).get("reserve_mb", 0) * capacity.MB
        self.guard = guard.Guard(run.dir, reserve, reserve // 2, lambda pane: room.ceiling(run.dir, run.config, pane))

    # -- the loop ------------------------------------------------------
    def loop(self) -> None:
        lock = open(self.run.dir / "supervisor.lock", "a+")  # Never emptied before the lock is ours: it names the holder.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return  # Another supervisor already has this run.
        lock.truncate(0)
        lock.write(str(os.getpid()))
        lock.flush()
        self.run.set("heartbeat", time.time())
        decisions.write(self.run)
        errors, last_error = 0, ""
        ended = None
        panes.set_up(self.run)
        self.guard.start()
        while self.run.get("status") in ("active", "finished"):
            try:
                if self.run.get("status") == "active":
                    ended = None
                    self.tick()
                    errors, last_error = 0, ""
                    self.run.met("engine")
                else:
                    ended = ended or time.time()
                    for kind in ("held", "testing"):  # No pass runs now to end what a lost runner left.
                        held.sweep(self.run, kind, ended)
                    files.index(self.run)
                    send_alerts(self.run)
                    self.keep_view()
                    self.run.set("heartbeat", time.time())  # A resume goes on with this supervisor.
                    if self.may_close(time.time() - ended) and self.run.get("status") == "finished":
                        break
                print("\033[H\033[2J" + board(self.run), flush=True)
            except Exception as exc:  # One bad pass must never end the watch.
                errors += 1
                if repr(exc) != last_error:
                    last_error = repr(exc)
                    self.run.log("error", traceback.format_exc()[-1500:])
                if errors == BAD_PASSES:
                    self.run.need("engine", f"Part of the engine keeps failing ({last_error[:150]}). Tell the agent you talk to to look. "
                                            f"Details: {self.run.dir / 'log.md'}")
                print(traceback.format_exc(), flush=True)
            time.sleep(TICK)
        self.guard.stop()
        if ended:  # Leave nothing running once the job is done.
            for pane in self.run.panes():
                self.run.set_pane(pane["name"], status="reaped")
            panes.tmux("kill-session", "-t", f"={self.run.config['session']}")

    def may_close(self, past: float) -> bool:
        """Whether a run that finished this long ago closes now. Its lead never keeps memory that a new run needs."""
        if past <= min(CLOSE_AFTER, CLOSE_EARLY) or panes.watched(self.run):
            return False
        if past > CLOSE_AFTER:
            return True
        found, limits_ = capacity.memory(), self.run.config.get("memory", {})
        return bool(found) and found[0] < (limits_.get("reserve_mb", 0) + 2 * limits_.get("pane_mb", 0)) * capacity.MB

    def tick(self) -> None:
        """One pass. A step that fails must not stop the others, least of all the ones that keep a lead in charge."""
        self.now = time.time()
        states = panes.pane_states(self.run)
        if states is None:
            return  # No heartbeat either: a pass that saw nothing did not happen.
        failed = []
        for step in (
            self.braked, self.measure, lambda: self.notice_dead(states), self.tidy_needs, self.read_codex, lambda: news.settle(self.run), self.sign_ins, self.recover_stalled,
            lambda: held.look(self.run, self.now, self.minutes("worker")), self.check_quiet, self.chase_reports, self.keep_contracts, self.reap, self.wake_parked,
            self.lead_answered,
            lambda: claims.pass_on(self.run), lambda: testrun.look(self), self.open_checks, self.merge_asked,
            lambda: debate.advance(self.run), self.advance_compare, lambda: patrol.walk(self), lambda: handover.tend(self),
            self.count_limits, self.nudge_orch, self.check_in, self.keep_warm, self.dispatch, self.write_contracts, self.deliver, self.save_screens, self.show_state,
            self.keep_view, self.flush_state,
        ):
            try:
                step()
            except Exception as exc:
                failed.append(exc)
        # A pass counts if most of it worked. Restarting would not cure one step that always fails.
        if len(failed) < 5:
            self.run.set("heartbeat", time.time())
        if failed:
            raise failed[0]

    def keep_view(self) -> None:
        """Once a minute: see that the T3 view's keeper is there, if the view is on. It neither waits nor fails."""
        if time.time() - self.viewed >= 60:
            self.viewed = time.time()
            t3.wake(self.run.dir, self.run.config)

    def flush_state(self) -> None:
        """Commits are not flushed one by one. Once a minute one is, which saves all before it, unless nothing changed."""
        if self.now - self.flushed < FLUSH_EVERY:
            return
        self.flushed, state = self.now, self.run.fingerprint()
        if state != self.saved:
            self.run.flush()
            self.saved = state

    def save_screens(self) -> None:
        for pane in self.run.panes("worker"):
            if pane["pane_id"]:
                lines = [line for line in panes.capture(pane["pane_id"]) if line]
                text = "\n".join(lines[-60:]) + "\n"
                if self.screens.get(pane["name"]) != text:  # Rewriting the same screen every tick only wears the disk.
                    write_atomic(self.run.dir / "panes" / pane["name"] / "screen.txt", text, flush=False)
                    self.screens[pane["name"]] = text

    # -- the user ------------------------------------------------------
    def tidy_needs(self) -> None:
        """A dialog somebody answered is no longer a need."""
        waiting = {pane["name"] for pane in self.run.panes() if pane["status"] in ("starting", "attention")}
        names = {row["name"] for row in self.run.rows("SELECT name FROM panes")}
        for name in set(self.run.get("asking", {})) - waiting:  # Answered by the user, or the pane is gone.
            self.question_closed(name, "the question is no longer open")
        if self.run.get(news.DIALOG) and not self.run.unread("orch"):  # Its mail got in, so nothing stands in the way.
            news.dialog_gone(self.run)
        kept_from = {(self.run.get(news.DIALOG) or {}).get("pane")}  # Idle by its status, and its dialog is still there.
        self.run.met(*((set(self.run.get("needs", {})) & names) - waiting - kept_from))
        self.drop_trust_needs()

    def drop_trust_needs(self) -> None:
        """A folder the user has since trusted, or with no open work left, is no longer a need. Not knowing is not trust."""
        asked_for = trust_asked(self.run)
        if not asked_for:
            return
        given = {folder: asked for folder, asked in asked_for.items()
                 # The folder itself counts too: a folder work was queued in may be gone by now.
                 if all(any(panes.trusts(agent, place) is True for place in (cwd, folder))
                        for agent, cwds in asked.items() for cwd in cwds)}
        with self.run.tx():
            waiting = trust_asked(self.run)
            # Compared by repository: a worktree task's folder changes when it starts.
            open_in = {place for task in self.run.tasks() if task["status"] not in ("accepted", "cancelled")
                       for place in (task["cwd"], str(panes.asked_about(task["cwd"])))}
            done = {}
            for folder, asked in waiting.items():
                # Another provider or folder may have been asked for meanwhile, and it has not been looked at.
                if given.get(folder) == asked:
                    done[folder] = f"{folder} is trusted now"
                elif open_in.isdisjoint({folder, *(cwd for cwds in asked.values() for cwd in cwds)}):
                    done[folder] = f"no open work needs {folder} any more"
            if not done:
                return
            self.run.met(*(f"trust {folder}" for folder in done))
            for said in done.values():
                self.run.log("trust", said)
            self.run.set("trust", {folder: asked for folder, asked in waiting.items() if folder not in done})

    def show_state(self) -> None:
        run, count = self.run, len(self.run.get("needs", {}))
        text = f"NEEDS YOU ({count}): cortex orch status" if count else f"{len(run.tasks('running'))} working"
        if text != self.noted:
            panes.note(run, text)
            self.noted = text
        send_alerts(self.run)

    # -- work the engine does itself -----------------------------------
    def merge_asked(self) -> None:
        for task in self.run.tasks("accepted"):
            if self.run.get(f"merge.{task['num']}") == "asked":
                self.run.set(f"merge.{task['num']}", files.try_merge(self.run, task))

    def advance_compare(self) -> None:
        """Two answers, then a debate over those two, then the orch. No model has to arrange any of it.

        `compare` holds back the orch until there is something to hand over. `comparison` remembers the two
        answers and their two debates for good, so a recovered answer is still debated.
        """
        run = self.run
        with run.tx():
            state = run.get("comparison")
            if not state:
                return
            answers = [run.task(num) for num in state["answers"]]
            missing = {str(task["num"]): ended for task in answers if (ended := lost(state, task))}
            state["missing"] = missing
            if state.get("closed"):  # Handed over once. A later loss is still remembered, for the status.
                run.set("comparison", state)
                return
            problems = [f"T{num} ended as {status}, so there is no completed answer" for num, status in missing.items()]
            watched = answers + [task for ident in state["debates"]
                                 for task in run.rows("SELECT * FROM tasks WHERE debate=?", ident)]
            problems += [why for task in watched if (why := stranded(run, task))]
            if not state["debates"] and not problems and all(task["status"] in ("review", "accepted") for task in answers):
                state["debates"] = debate.open_pair(run, answers, None, 1)
                state["revisions"] = {str(task["num"]): task["revisions"] for task in answers}
                if run.get("orch"):
                    self.tell(f"Both answers are in, so the engine opened {' and '.join(f'D{n}' for n in state['debates'])}.")
            rows = [run.row("SELECT * FROM debates WHERE id=?", ident) for ident in state["debates"]]
            concluded = bool(rows) and all(row["outcome"] for row in rows) and not missing and all(
                task["status"] in ("review", "accepted") for task in answers)
            state["closed"] = concluded
            stuck = [problem.split()[0] for problem in problems]  # Told once per task, whatever it turns into.
            news = set(stuck) - set(state.get("told", []))
            state["told"] = stuck
            run.set("comparison", state)
            if not concluded and not news:
                return
            incomplete = problems or any(row["outcome"] == "abandoned" for row in rows)
            if incomplete or run.get("orch"):
                head = ("Comparison incomplete. Recover what is missing, or write a partial answer that says so."
                        if incomplete else "Comparison complete.")
                self.tell("\n".join([head, *comparison(run)]))
            run.set("compare", None)
            if not run.get("orch"):
                run.set("want_orch", {"why": "start"})

    # -- memory --------------------------------------------------------
    def measure(self) -> None:
        """Record what is free and what a pane costs, so nobody has to guess how far to scale."""
        run = self.run
        if self.now - self.measured < MEASURE:
            return
        self.measured = self.now
        found, before = capacity.pressure(), run.get("strain") or {}
        level, kind = policy.strain(found, run.config.get("pressure", policy.DEFAULT_PRESSURE), before.get("level", "easy"))
        run.set("strain", {"pressure": found, "level": level, "kind": kind,
                           "since": before["since"] if before.get("level") == level else self.now})
        kills = capacity.oom_kills()
        if kills > self.oom:
            self.oom = kills
            run.set("oom_until", self.now + OOM_HOLD)
            run.set("lead_wanted", self.now)
            self.tell("Something was killed because memory ran out. No new panes start for a few minutes. "
                      "Lower `orch scale`, or park a lane.")
        found = capacity.memory()
        if not found:
            run.set("capacity", {})
            return
        free, total = found
        limits = run.config["memory"]
        pids = panes.pane_pids(run)
        live = [pane for pane in run.panes() if pane["pane_id"] in pids]
        sizes = capacity.tree_bytes([pids[pane["pane_id"]] for pane in live])
        costs = {pane["name"]: sizes[pids[pane["pane_id"]]] for pane in live}
        grown = [costs[pane["name"]] for pane in live if self.now - pane["started"] > 60]
        # The largest seen, not the average: a guess that is too low is what runs out of memory.
        each = max([limits["pane_mb"] * capacity.MB, *grown])
        extra = t3.extra_mb(run.dir, run.config) * capacity.MB  # What a pane to come brings along outside its own processes.
        growing = sum(max(0, each - costs[pane["name"]]) + extra for pane in live if self.now - pane["started"] <= 60)
        each += extra
        growing += room.unused(room.holders())
        slots = policy.memory_slots(free, limits["reserve_mb"] * capacity.MB, each, growing)
        run.set("capacity", {"free": free, "total": total, "each": each, "slots": slots, "panes": costs})

    def braked(self) -> None:
        """Tell the worker and the lead what the emergency brake stopped. The stopping itself waited for nobody."""
        while self.guard.did:
            act = self.guard.did.popleft()
            run, why = self.run, act["why"]
            if why == "ceiling":
                self.passed_ceiling(act)
                continue
            if not act["name"]:
                run.log("brake", f"{why}, and no worker had started anything worth stopping")
                self.tell(f"Memory is about to run out ({why}) and no worker started anything that could be stopped. Start nothing heavy.")
                continue
            pane = run.pane(act["pane"]) or {}
            # New panes wait, but nothing is parked: the memory is back already.
            run.set("brake_until", self.now + OOM_HOLD)
            what = f"{act['name']} ({act['bytes'] // capacity.MB} MB)"
            run.log("brake", f"stopped {what}, started by {act['pane']}: {why}")
            if pane.get("task") and pane["role"] == "worker":
                run.send(f"T{pane['task']}", "supervisor", f"The machine was about to run out of memory, so {what}, which you had started, was "
                         "stopped. Your session and files are untouched. Do not simply start it again: do it smaller, or one thing at a time, "
                         "or report what does not fit. `orch room 700 \"what for\"` sets memory aside first.")
            self.tell(f"Memory was about to run out ({why}), so {what}, started by {act['pane']}, was stopped. The agent goes on. "
                      "No new panes start for a few minutes.")

    def passed_ceiling(self, act: dict) -> None:
        """One command took too much by itself. The machine was not short, so nothing else waits."""
        run, pane = self.run, self.run.pane(act["pane"]) or {}
        what = f"{act['name']} ({act['bytes'] // capacity.MB} MB, over the ceiling of {act['ceiling'] // capacity.MB} MB)"
        run.log("ceiling", f"stopped {what}, started by {act['pane']}")
        if pane.get("task") and pane["role"] == "worker":
            run.send(f"T{pane['task']}", "supervisor", f"{what}, which you had started, was stopped: one command may not take that "
                     "much here. Your session and files are untouched. Do not simply start it again: do it smaller, or, if it "
                     'really needs more, set that aside first with `orch room MB "what for"`, which raises the ceiling.')
        self.tell(f"{what}, started by {act['pane']}, was stopped. The agent goes on.")

    def tell(self, body: str) -> None:
        self.run.send("orch", "supervisor", body)

    # -- panes that ended ----------------------------------------------
    def notice_dead(self, states: dict[str, bool]) -> None:
        for pane in self.run.panes():
            if not pane["pane_id"]:
                lost = panes.find_lost(self.run, pane["name"])
                if lost:
                    self.run.set_pane(pane["name"], pane_id=lost)
                elif self.now - pane["started"] > START_GRACE:
                    self.close(pane, "dead")
                    handover.ended(self, pane) if pane["role"] == "orch" else self.worker_died(pane, "")
                continue
            if states.get(pane["pane_id"]) is False:
                continue
            screen = self.save_screen(pane) if pane["pane_id"] in states else ""
            self.close(pane, "dead")
            if pane["role"] == "orch":
                handover.ended(self, pane)
            else:
                self.worker_died(pane, screen)

    def save_screen(self, pane: dict) -> str:
        text = "\n".join(line for line in panes.capture(pane["pane_id"]) if line)[-3000:]
        (self.run.dir / "panes" / pane["name"] / "last-screen.txt").write_text(text, encoding="utf-8")
        return text

    def close(self, pane: dict, status: str) -> None:
        held.stop_pane(self.run, pane["name"])
        if pane["pane_id"]:
            panes.kill(pane["pane_id"])
        self.run.set_pane(pane["name"], status=status)
        if (self.run.get(news.DIALOG) or {}).get("pane") == pane["name"]:
            news.dialog_gone(self.run)
        self.run.log("pane", f"{pane['name']} {status}")

    def worker_died(self, pane: dict, screen: str) -> None:
        task = self.run.task(pane["task"]) if pane["task"] else None
        if not task or task["status"] != "running" or task["pane"] != pane["name"]:
            return
        # A stalled pane, or one past its handoff deadline, was due to be closed: a supervisor that died while doing
        # it finds the pane gone, and must not count that as a crash.
        if pane["status"] == "stalled" or task["parking"] and task["due"] and self.now >= task["due"]:
            lost_worker(self.run, task["num"], pane["name"], "gone", self.now)
        else:
            self.requeue(task, pane, "its pane exited", screen)

    def requeue(self, task: dict, pane: dict, why: str, screen: str = "") -> None:
        """Put a task whose worker crashed back, picking up its session. Give up after a few tries."""
        lost_worker(self.run, task["num"], pane["name"], "crashed", self.now, why, screen)

    # -- Codex has no status line, so read its session file ------------
    def read_codex(self) -> None:
        run = self.run
        for pane in run.panes():
            if pane["agent"] != "codex" or pane["status"] == "retiring":
                continue
            if not pane["session"]:
                marker = (handover.marker(run, pane["name"]) if pane["role"] == "orch"
                          else str(run.task_dir(pane["task"]) / "brief.md"))
                known = {row["session"] for row in run.rows("SELECT session FROM panes WHERE session IS NOT NULL")}
                session = panes.codex_session(marker, pane["started"] - 5, known)
                if session:
                    run.set_pane(pane["name"], session=session, status="busy", seen=self.now)
                continue
            if pane["status"] == "starting" and panes.codex_active(pane["session"], pane["started"]):
                run.set_pane(pane["name"], status="busy", seen=self.now)
            found = panes.codex_usage(pane["session"])
            if found:
                tokens, usage, window = found
                if tokens != pane["tokens"]:
                    run.set_pane(pane["name"], tokens=tokens, seen=self.now)
                    if run.get("orch") == pane["name"] and tokens < pane["tokens"] / 2:
                        self.tell("Your context was just compacted. Run `orch brief` to see the state from disk.")
                # A quiet pane's file still holds what was true when it last did anything.
                if usage and usage["at"] >= (run.get("usage.codex") or {}).get("at", 0):
                    run.set("usage.codex", usage)
                    limits.note_plan(run, "codex", usage)
                if window:
                    run.set(f"window.{pane['name']}", window)
            self.watch_codex_turn(run.pane(pane["name"]))

    def watch_codex_turn(self, pane: dict) -> None:
        """Codex only announces turns that end well, so the screen has to tell the rest."""
        quiet = self.now - pane["seen"]
        wake = self.run.get(news.ENTER + pane["name"]) if pane["role"] == "orch" else None
        if wake and wake["session"] not in (None, pane["session"]):
            wake = None
        if pane["status"] in ("idle", "attention") and quiet > SETTLE and panes.working(pane["pane_id"]):
            # Somebody typed into the pane or answered its dialog, or the engine's own line got there.
            self.run.set_pane(pane["name"], status="busy", seen=self.now)
            if wake:  # In doubt the user has not spoken.
                self.run.set(news.ENTER + pane["name"], None)
            elif pane["role"] == "orch":
                self.run.met("orch")
                self.run.set("user_typed", self.now)
                if self.run.get("orch") == pane["name"]:
                    handover.call(self.run, words=True)
        elif wake and self.wake_over(pane, wake):
            self.run.set(news.ENTER + pane["name"], None)
        elif pane["status"] == "busy" and quiet > BUSY_QUIET and not panes.working(pane["pane_id"]):
            if panes.signed_out(panes.capture(pane["pane_id"])):  # First: a dialog can sit below that message.
                self.run.sign_out(pane, panes.login_saved("codex"))
                return
            if panes.composer(panes.capture(pane["pane_id"], colours=True)) is None:
                self.run.set_pane(pane["name"], status="attention", detail="it is showing a dialog", seen=self.now)
                self.run.need(pane["name"], f"{pane['name']} is showing a dialog. Tell the agent you talk to to look and say what it "
                                            "asks. To see it yourself: cortex orch attach")
                if pane["role"] != "orch":
                    self.tell(f"{pane['name']} (T{pane['task']}) is showing a dialog that only the user can answer. "
                              "Keep other work moving, and tell them if it matters.")
                return
            refused = refusal.last(pane)
            if refused:
                refusal.ended(self.run, pane, refused)
                return
            failures = pane["failures"] + 1
            reset = policy.full_until(self.run.usage("codex"), self.now)
            retry = reset + 60 if reset else self.now + policy.backoff(failures)
            if reset or failures >= 4:
                self.run.set("cut_off.codex", retry if reset else self.now + 3600)
            self.run.set_pane(pane["name"], status="stalled", detail="it stopped without finishing", failures=failures,
                              retry_at=retry, seen=self.now)
            self.run.log("stall", f"{pane['name']}: stopped without finishing, retrying in {int(retry - self.now)}s")

    def wake_over(self, pane: dict, wake: dict) -> bool:
        """Whether nothing can come of an Enter any more: its turn shows, or long after it the box is empty."""
        if pane["status"] == "busy" and panes.working(pane["pane_id"]):
            return True
        return (self.now - wake["at"] > SETTLE and not panes.working(pane["pane_id"])
                and panes.composer(panes.capture(pane["pane_id"], colours=True)) == "")

    # -- providers that are signed out ----------------------------------
    def sign_ins(self) -> None:
        """Notice a new sign-in, and do not leave work or the lead with a provider that has none."""
        run = self.run
        for agent in ("claude", "codex"):
            out = run.get(f"signed_out.{agent}")
            if out and panes.login_saved(agent) > out["at"]:
                run.signed_in(agent)
        for pane in run.panes():
            if pane["status"] != "stalled" or pane["detail"] != SIGNED_OUT:
                continue
            if pane["role"] == "worker":
                self.give_up_pane(pane, "reaped")
            elif run.get("orch") == pane["name"]:
                spec = handover.way_out(run, pane["agent"], self.now)
                signed_out = run.get(f"signed_out.{pane['agent']}")
                if spec and signed_out:
                    handover.replace(self, self.why_moving(pane["agent"], spec, "is signed out"), counted=False)
                elif not signed_out:  # A fresh pane reads the new sign-in, or goes where the lead belongs.
                    why = self.why_moving(pane["agent"], spec, "had to sign in again") if spec else f"{pane['agent']} had to sign in again"
                    handover.replace(self, why, counted=False)

    def why_moving(self, agent: str, spec: dict, trouble: str) -> str:
        """Why the lead goes from this provider to another, in words that stay true for the lead that reads them."""
        run = self.run
        back = spec["agent"] == run.config["pools"][run.config["orch"]["pool"]]["agent"]
        out = not handover.has_room(run, agent, self.now)
        if back and not out:
            return f"{agent} {trouble}, and {spec['agent']}, the chosen orch, has room again"
        if out and trouble != "is signed out":
            trouble = "is out of usage"
        return f"{agent} {trouble}, so {spec['agent']}" + (", the chosen orch, leads" if back else " leads for now")

    def shut_lead(self, pane: dict) -> bool:
        """Whether this is a lead that gets no more turns."""
        return self.run.get("orch") == pane["name"] and handover.shut(self.run, pane)

    # -- turns that failed for a passing reason ------------------------
    def recover_stalled(self) -> None:
        for pane in self.run.panes():
            if pane["status"] != "stalled" or not pane["retry_at"]:
                continue
            if self.run.get("orch") == pane["name"] and handover.past_stop(self.run, pane):
                continue
            if self.now < pane["retry_at"]:
                task = self.run.task(pane["task"]) if pane["role"] == "worker" else None
                if self.run.get("orch") == pane["name"]:
                    self.lead_cut_off(pane)
                elif task and task["status"] == "running" and pane["retry_at"] - self.now > PARK_STALLED:
                    # Hours until a limit resets: do not hold memory for it.
                    self.give_up_pane(pane, "reaped")
                continue
            text = f"{panes.BELL} The last turn was cut off ({pane['detail']}). Continue where you left off."
            self.run.set_pane(pane["name"], status="busy", retry_at=None, seen=self.now)
            outcome = news.ring_pane(self.run, pane, text)
            if outcome == "rang":
                continue
            self.run.set_pane(pane["name"], status="stalled", retry_at=pane["retry_at"], seen=pane["seen"])
            if outcome == "dialog" and pane["session"]:
                # A dialog is in the way. Restart the session instead of answering it.
                self.save_screen(pane)
                if pane["role"] == "orch":
                    handover.replace(self, "a dialog blocked it after a cut-off turn")
                else:
                    self.give_up_pane(pane, "dead")
            else:
                self.run.set_pane(pane["name"], retry_at=self.now + 60)

    def lead_cut_off(self, pane: dict) -> None:
        """The lead cannot work. Waiting for its provider would stop everything, so use the other one if it has room."""
        run = self.run
        if pane["failures"] >= 4:  # The provider keeps failing without saying why.
            handover.avoid(run, pane["agent"], self.now)
        elif pane["retry_at"] - self.now <= PARK_STALLED:
            return
        spec = handover.way_out(run, pane["agent"], self.now)
        if spec:
            handover.replace(self, self.why_moving(pane["agent"], spec, "was cut off"), counted=False)
        elif handover.shut(run, pane):
            return  # `handover.stop_lead` says whether it waits here or the run sleeps.
        elif run.get("waiting_told") != pane["retry_at"]:
            run.set("waiting_told", pane["retry_at"])
            run.log("lead", f"{pane['name']} waits for {pane['agent']} until {clock(pane['retry_at'])}")
            run.alert(f"the orch is out of usage and no other provider can take over. It goes on by itself at {clock(pane['retry_at'])}.")

    def give_up_pane(self, pane: dict, pane_status: str) -> None:
        """Close a stalled worker's pane, then settle its task as it stands now."""
        self.close(pane, pane_status)  # Before the lock: it runs tmux.
        lost_worker(self.run, pane["task"], pane["name"], "cut off", self.now)

    def check_quiet(self) -> None:
        for pane in self.run.panes():
            if pane["warned"] or not pane["pane_id"]:
                continue
            quiet = self.now - pane["seen"]
            if pane["status"] == "starting" and quiet > TRUST_GRACE and panes.signed_out(panes.capture(pane["pane_id"]), starting=True):
                self.run.sign_out(pane, 0)
                continue
            if pane["role"] == "orch":
                if pane["status"] == "starting" and quiet > TRUST_GRACE and self.lead_trust(pane):
                    continue
                if pane["status"] == "starting" and quiet > START_GRACE:
                    self.run.set_pane(pane["name"], warned=self.now)
                    self.run.need(pane["name"], f"{pane['name']} has not started. Tell the agent you talk to to look at it. "
                                            "To see it yourself: cortex orch attach")
                continue
            if pane["status"] == "starting" and quiet > TRUST_GRACE and self.ask_trust(pane):
                continue
            if pane["status"] == "starting" and quiet > START_GRACE:
                why = "has not started"
            elif pane["status"] == "busy" and quiet > QUIET_WARNING:
                task = self.run.task(pane["task"]) if pane["task"] else None
                # Also once the time is up: `keep_contracts` ends the wait in this same pass.
                if task and task["status"] == "running" and task["pane"] == pane["name"] and task["waiting"]:
                    continue
                why = f"has shown no progress for {int(quiet // 60)} minutes"
            else:
                continue
            screen = "\n".join(self.save_screen(pane).splitlines()[-12:])
            self.run.set_pane(pane["name"], warned=self.now)
            self.tell(f"{pane['name']} (T{pane['task']}) {why}. Its screen:\n{screen}\n"
                      f"Decide: leave it, `orch say {pane['name']} \"...\"`, or `orch cancel T{pane['task']}`. "
                      "If it asks for a permission, only the user may answer.")

    # -- finished work -------------------------------------------------
    def chase_reports(self) -> None:
        """An idle worker with an unreported task gets asked, then summarised for it."""
        for pane in self.run.panes("worker"):
            task = self.run.task(pane["task"]) if pane["task"] else None
            if pane["status"] != "idle" or not task or task["status"] != "running" or task["pane"] != pane["name"]:
                continue
            if self.run.unread(pane["name"]) or self.now - pane["seen"] < SETTLE or task["waiting"] or task["parking"]:
                continue
            if held.get(self.run, task["num"]):
                continue
            if pane["nags"] < MAX_NAGS:
                self.run.set_pane(pane["name"], nags=pane["nags"] + 1)
                self.run.send(pane["name"], "supervisor",
                              f"T{task['num']} has no report. Finish it, then run `orch report done|blocked|failed`.")
                continue
            self.close(pane, "dead")  # Before the lock: it runs tmux.
            lost_worker(self.run, task["num"], pane["name"], "silent", self.now)

    # -- the contract: someone always owes the next move, by a known time --
    def keep_contracts(self) -> None:
        run = self.run
        for task in run.tasks("running"):
            pane = run.pane(task["pane"])
            if not pane or pane["status"] not in ("busy", "idle") or not task["due"] or self.now < task["due"]:
                continue
            num = task["num"]
            command = held.get(run, num)
            if command and command["text"] == task["waiting"] and self.now < command["deadline"] + 2 * held.LATE:
                continue  # `held.look` wakes for this one, with how it ended.
            if task["parking"]:
                self.close(pane, "reaped")  # Before the lock: it runs tmux.
                lost_worker(run, num, pane["name"], "late", self.now)
            elif task["waiting"]:
                self.type_line(pane, f"{panes.BELL} The wait is over: {task['waiting']}. Continue T{num}, or run orch wait again.")
                run.set_task(num, waiting=held.waiting_on(run, num), due=self.now + self.minutes("worker"))
                run.set_pane(pane["name"], seen=self.now)  # The quiet clock starts again: the wait was no silence.
            elif not task["overdue"]:
                run.set_task(num, overdue=1, due=self.now + LAST_CALL)
                self.type_line(pane, f"{panes.BELL} Word on T{num} is due. Keep working, and run: "
                                     "orch progress \"where it stands\" --next 20m")
            else:
                run.set_task(num, overdue=task["overdue"] + 1, due=self.now + self.minutes("worker"))
                ago = f"{int((self.now - task['progressed']) // 60)} minutes ago: {task['progress']}" if task["progressed"] else "never"
                self.tell(f"T{num} ({pane['name']}) is late and did not answer. Last progress: {ago}. See it with "
                          f"`orch look T{num}`, then leave it, steer it with `orch say T{num} \"...\" --now`, park it or cancel it.")

    def minutes(self, who: str) -> float:
        return self.run.config["contract_minutes"][who] * 60

    def type_line(self, pane: dict, text: str) -> None:
        self.run.set("typing", [*self.run.get("typing", []), [pane["name"], text]])

    def wake_parked(self) -> None:
        for listed in self.run.tasks("parked"):
            with self.run.tx():  # It may have been woken or parked anew since it was listed.
                task = self.run.task(listed["num"])
                if task["status"] == "parked":
                    self.wake_due(task)

    def wake_due(self, task: dict) -> None:
        if task["wake_room"]:
            return  # The patrol brings these back, one at a time.
        if task["wake"] and self.now < task["wake"]:
            return  # Such as a provider's retry time, which a prerequisite already met must not cut short.
        other = self.run.task(task["wake_on"]) if task["wake_on"] else None
        if task["wake"] or other and other["status"] == "accepted" and not other["worktree"]:
            missing = other and other["status"] == "accepted" and lacks(self.run, task["num"], other["num"])
            if missing:
                said = f"{missing}, then `orch wake T{task['num']}`."
                self.run.set_task(task["num"], wake=None, wake_on=None, summary=said)
                self.tell(said)
            else:
                wake(self.run, task)
        elif other and other["status"] == "cancelled":
            num, old = task["num"], other["num"]
            self.run.set(f"cancelled_wake.{num}", old)
            self.run.set_task(num, wake_on=None)
            replacement = self.run.get(f"replacement.{old}")
            command = f"orch cancel T{old} --for " + (f"T{replacement}" if replacement else "REPLACEMENT_TASK")
            self.tell(f"T{num} was parked until T{old}, which was cancelled. Use {command}, or wake or cancel T{num}.")

    def open_checks(self) -> None:
        """Work queued with --check goes from the builder straight to a fresh reviewer. The orch gets the verdict."""
        for task in self.run.tasks("review"):
            num = task["num"]
            with self.run.tx():
                key = f"checking.{num}"
                pool = self.run.get(key)
                if pool is None or self.run.task(num)["status"] != "review":
                    continue
                self.run.set(key, None)
                if report := self.run.get(f"report-notice.{num}"):
                    # Told by way of the verdict, or below: it is not a "done" still owed.
                    self.run.set(f"report-notice.{num}", {**report, "checker": None, "told": True})
            try:
                debate.open_debate(self.run, task, task["title"], 0, None if pool == "auto" else pool)
            except Exception as exc:
                self.tell(f"T{task['num']} is done, but its check could not start ({exc}). Check it yourself."
                          + testrun.on_verdict(self.run, num))

    def write_contracts(self) -> None:
        """One small file per task that says who owes what. Written from the state, never read back."""
        changed = False
        for task in self.run.tasks():
            owner, move, due = self.run.owner(task)
            text = json.dumps({
                "task": f"T{task['num']}", "title": task["title"], "state": task["status"],
                "next_move": {"owner": owner, "what": move, "due": clock(due)},
                "claims": [row["name"] for row in claims.rows(self.run, True, task["num"])],
                "last_progress": {"at": clock(task["progressed"]), "text": task["progress"]},
                "files": {name: str(self.run.task_dir(task["num"]) / f"{name}.md")
                          for name in ("brief", "progress", "findings", "report", "handoff")},
            }, indent=2)
            if self.contracts.get(task["num"]) != text:
                write_atomic(self.run.task_dir(task["num"]) / "contract.json", text + "\n", flush=False)
                self.contracts[task["num"]] = text
                changed = True
        if changed:
            files.index(self.run)
        lessons.write(self.run)  # A report cut off after its commit left this behind.
        write_start(self.run)  # As did a takeover.

    def count_limits(self) -> None:
        """Every two minutes, only where there are limits: add up the run's use and tell the lead of a line reached."""
        run = self.run
        if not run.get("limits"):
            return
        checked = (run.get("limits_use") or {}).get("checked", 0)
        if self.now - checked >= limits.EVERY or checked < run.get("limits_changed", 0):
            limits.refresh(run, self.logs)
        with run.tx():  # A crash between telling and noting it would lose a warning for good.
            for body in limits.warn(run):
                self.tell(body)

    def check_in(self) -> None:
        """Wake an idle orch now and then while work is open, so nothing waits on a message that never came."""
        run = self.run
        pane = run.pane(run.get("orch"))
        if not pane or pane["status"] != "idle" or run.unread("orch") or run.get(news.OFFER) or run.get("rotation") or handover.staying(run, pane):
            return
        lines, owed, shown = [], False, {}
        calm = bool(run.tasks("running")) and self.now - self.quiet_since(pane) < CHECK_ANYWAY and not self.limit_in_the_way()
        for task in run.tasks("running", "parked", "queued", "accepted", *OWED):
            owner, move, due = run.owner(task)
            if owner == "orch" and due and self.now >= due:
                owed = True
                calm = calm and self.kept_open(task)
                shown[str(task["num"])] = task["changed"]
                lines.append(f"- YOU OWE T{task['num']} ({task['status']}): {move}")
            elif task["status"] == "running":
                calm = calm and self.waits_in_time(task)
                ago = f"{int((self.now - task['progressed']) // 60)}m ago: {task['progress']}" if task["progressed"] else "no word yet"
                lines.append(f"- T{task['num']} {task['pool']}: {ago}")
            elif task["status"] == "parked":
                lines.append(f"- T{task['num']} parked: {move}")
        # With no worker running, only an overdue decision is worth a model: a timer needs none.
        # nudge_orch has run first, so its mail stops us above, and a wait for the user stays quiet.
        if not run.tasks("running") and (not owed or run.waiting_on_user()) or calm:
            return
        pace = run.get("pace") or self.minutes("check_in")
        if self.now - self.quiet_since(pane) < (min(pace, self.minutes("orch")) if owed else pace):
            return
        self.tell("Check-in.\n" + "\n".join(lines) + f"\n{capacity_text(run)}\n"
                  "Do what you owe. If a lane looks wrong, `orch look` at it. Otherwise end your turn.")
        run.set("owed_shown", shown)

    def waits_in_time(self, task: dict) -> bool:
        """A worker that said what it waits for and until when, such as its tests. The engine wakes it, so nobody need look."""
        return bool(task["waiting"] and not task["parking"] and not task["overdue"] and task["due"] and self.now < task["due"])

    def kept_open(self, task: dict) -> bool:
        """A finished task the lead has seen and left open while others work, as for a second look by the same reviewer.

        Never one that anybody waits for. The lead has seen it if a check-in named it since, or if it queued work after it.
        """
        run, num = self.run, task["num"]
        if task["status"] != "review" or any(num in claims.waits_on(run, other["num"]) for other in run.tasks("queued", "running", "parked")):
            return False
        later = any(other["created"] > task["changed"] for other in run.tasks("queued", "running", "review"))
        return later or run.get("owed_shown", {}).get(str(num)) == task["changed"]

    def limit_in_the_way(self) -> bool:
        """Whether queued work might start if the lead raised a limit of its own: a pool's or the run's."""
        run, running = self.run, self.run.tasks("running")
        ready = [task for task in run.ready() if not limits.waits(run, task)]
        return bool(ready and len(running) >= run.get("cap", run.config["cap"]) or policy.full_pools(ready, running, pools_now(run)))

    def warming(self, pane: dict) -> dict | None:
        """The rings in a row this lead has had to stay cached, or None once new mail reached it after the last."""
        warm = self.run.get("warm")
        if not warm or warm["pane"] != pane["name"]:
            return None
        news = self.run.row("SELECT count(*) AS n FROM messages WHERE dest='orch' AND delivered > ?", warm["at"])["n"]
        return None if news else warm

    def quiet_since(self, pane: dict) -> float:
        """When the lead last did something of its own. A ring to stay cached must not put off its check-in.

        Somebody working in the pane after the ring is its own again, though the count of rings goes on.
        """
        warm = self.warming(pane)
        if not warm or self.run.get("user_typed", 0) > warm["at"]:
            return pane["seen"]
        return warm["since"]

    def keep_warm(self) -> None:
        """Ring an idle lead shortly before its provider forgets its session, as reading it all again costs far more."""
        run = self.run
        pane = run.pane(run.get("orch"))
        if not pane or pane["status"] != "idle" or run.unread("orch") or run.get(news.OFFER) or any(run.get(key) for key in ("rotation", "proving", "paused")):
            return
        if self.shut_lead(pane) or handover.staying(run, pane):
            return
        warm = self.warming(pane)
        if warm and self.now - warm["at"] < RING_AGAIN:
            return  # Rung just now, and its turn has not shown yet.
        rings = warm["rings"] if warm else 0
        if not policy.keep_warm(self.now - pane["seen"], cache_life(run, pane["agent"]), pane["tokens"],
                                handover.standing(run, pane["agent"], self.now), run.usage(pane["agent"]), self.now, rings):
            return
        codex = pane["agent"] == "codex"
        if codex:  # Busy first, as in `deliver`: a short turn can end before the typing is confirmed.
            run.set_pane(pane["name"], status="busy", seen=self.now)
        # Not through the typing queue: a ring that fails there becomes mail, and this one is worth none.
        if news.ring_pane(run, pane, WARM_LINE) != "rang":
            if codex:
                run.set_pane(pane["name"], status=pane["status"], seen=pane["seen"])
            return  # Try again next pass.
        run.set("warm", {"pane": pane["name"], "rings": rings + 1, "at": self.now, "since": self.quiet_since(pane)})

    def reap(self) -> None:
        for pane in self.run.panes("worker"):
            task = self.run.task(pane["task"]) if pane["task"] else None
            if task and task["status"] == "running" and task["pane"] == pane["name"]:
                continue
            done = pane["status"] in ("idle", "stalled") or not task or task["status"] == "cancelled"
            if done or self.now - task["changed"] > REAP_GRACE:
                with self.run.tx():  # A move in between would get the old session back.
                    task = self.run.task(pane["task"]) if pane["task"] else None
                    stopped = refusal.stopped(self.run, pane["task"]) or {}
                    if task and task["pane"] == pane["name"] and stopped.get("pane") != pane["name"]:
                        self.run.set_task(task["num"], **session_of(pane))
                self.close(pane, "reaped")

    # -- the orch ------------------------------------------------------
    def nudge_orch(self) -> None:
        """Nothing running, nothing queued, goal not finished: ask the orch to move or stop."""
        run = self.run
        pane = run.pane(run.get("orch"))
        waking = any(task["wake"] or task["wake_on"] for task in run.tasks("parked"))
        held_back = [task for task in run.ready() if limits.waits(run, task)]
        moving = (run.tasks("running") or waking or len(run.ready()) > len(held_back) or run.unread("orch") or run.get(news.OFFER) or run.get("rotation")
                  or testrun.numbers(run))
        if not pane or pane["status"] != "idle" or moving or run.waiting_on_user() or handover.staying(run, pane):
            return
        if self.now - pane["seen"] < IDLE_NUDGE:
            return
        waiting = decisions.still_open(run)
        latest = max([run.row("SELECT max(changed) AS at FROM tasks")["at"] or 0,
                      *(item.get("at") or item["asked"] for item in decisions.every(run).values())])
        nudge = run.get("nudge", {"at": -1, "count": 0})
        count = nudge["count"] + 1 if nudge["at"] == latest else 1
        run.set("nudge", {"at": latest, "count": count})
        if waiting:  # Asked once to find other work. After that it really is the user's turn.
            if count == 1:
                self.tell(decisions.carry_on(run))
            return
        if count > MAX_NUDGES:
            run.need("orch", IDLE)
            return
        if held_back:
            names = ", ".join(f"T{task['num']}" for task in held_back)
            self.tell(f"Nothing runs, and what is queued waits at a spending stop line: {names}. "
                      "Move it with `orch move T5 --pool ...`, cancel it, ask the user to raise the limit (`orch ask --kind "
                      "spending`), or run `orch finish` with what is done.")
            return
        self.tell("Nothing is queued or running and the goal is still open. Settle what is waiting and "
                  "queue the next work, or run `orch finish` if it is met. If you do not know what comes next, grill your plan as "
                  "the guide says: find the open choice, gather what settles it, and decide it.")

    # -- starting work -------------------------------------------------
    def under_way(self) -> bool:
        """Whether anything is left that goes on without a lead: a test, a merge, or a queued task with a place."""
        run, now = self.run, time.time()
        if testrun.numbers(run) or any(run.get(f"merge.{task['num']}") == "asked" for task in run.tasks("accepted")):
            return True
        if run.get("paused"):
            return False
        pools, cap = pools_now(run), run.get("cap", run.config["cap"])
        places = {pool["agent"]: policy.worker_limit(cap, run.usage(pool["agent"]), now)[0] for pool in pools.values()}
        for task in run.ready():
            routed = run.get(f"routed.{task['num']}")
            allowed = {routed, *run.get(f"alternates.{task['num']}", [])} if routed else None
            stopped = limits.waits(run, task)
            if (not stopped and policy.choose_tasks([task], [], pools, cap, places)) or (
                    (allowed or not stopped) and policy.stand_in(task, [], pools, places, limits.stopped_pools(run)
                                                                 | refusal.barred(run, task["num"]), allowed, bool(stopped))):
                return True
        return False

    def lead_missing(self) -> bool:
        """After a kill by the system, no worker starts until the lead is back. Not for ever: it may not be able to."""
        run, since = self.run, self.run.get("lead_wanted")
        if not since:
            return False
        pane = handover.lead(run)
        # Not in the pass that saw the kill: its look at the panes may be from before the lead died.
        back = self.now > since and pane and pane["status"] in ("idle", "busy")
        cannot = ({"orch", "asleep"} & set(run.get("needs", {})) or run.get("asleep")
                  or run.get("compare") and not run.get("orch")
                  or not pane and self.now > since and not handover.spec_for_lead(run, self.now))
        if not (back or cannot or self.now - since >= LEAD_WAIT):
            return True
        run.set("lead_wanted", None)
        run.log("start", "workers start again: " + ("the lead is back" if back else "the lead cannot come back now"))
        return False

    def dispatch(self) -> None:
        run = self.run
        run.check_cancelled_waits()
        self.notice_queue()
        if run.get("paused"):
            return
        running = run.tasks("running")
        cap = run.get("cap", run.config["cap"])
        pools = pools_now(run)
        places, holds = {}, []
        for agent in {pool["agent"] for pool in pools.values()}:
            places[agent], why = policy.worker_limit(cap, run.usage(agent), self.now)
            reset = policy.next_reset(run.usage(agent), self.now) if places[agent] == 0 else None
            if reset:
                why += f", nothing new before {time.strftime('%a %H:%M', time.localtime(reset))}"
            if places[agent] < cap:
                holds.append(f"{agent} {places[agent]}/{cap}: {why}")
        fits = run.get("capacity", {}).get("slots")
        if self.now < max(run.get("oom_until", 0), run.get("brake_until", 0)):
            fits = 0
        if self.lead_missing():
            holds.append("memory: no worker starts until the lead is back")
            cap = len(running)
        if fits and running and len(run.panes("orch")) < 2:
            fits -= 1  # Kept free, so a new orch can always start.
        if fits is not None and len(running) + fits < cap:
            holds.append(f"memory: room for {fits} more")
            cap = len(running) + fits
        state = run.get("strain") or {}
        if state.get("level", "easy") != "easy" and len(running) >= 2:  # Two always run: the load may not be ours.
            holds.append(strain_text(run))
            cap = min(cap, len(running))
        run.set("holds", holds)
        # A task sent back for changes waits until its old pane has gone.
        closing = {pane["task"] for pane in run.panes("worker")}
        eligible = [task for task in run.ready() if task["num"] not in closing]
        self.notice_pool_wait(eligible, running, pools, places)
        eligible = policy.keep_building(eligible, running)
        eligible.sort(key=lambda task: -run.get(f"first.{task['num']}", 0))
        shut = limits.stopped_pools(run)
        for task in eligible if len(running) < cap else ():
            routed = run.get(f"routed.{task['num']}")
            allowed = {routed, *run.get(f"alternates.{task['num']}", [])} if routed else None
            barred = shut | refusal.barred(run, task["num"])
            own_stopped = limits.waits(run, task)
            if own_stopped and not allowed:
                continue
            other = policy.stand_in(task, running, pools, places, barred, allowed, bool(own_stopped))
            if other:
                with run.tx():
                    now = run.task(task["num"])
                    if (now["changed"] != task["changed"] or limits.waits(run, now) != own_stopped
                            or other in limits.stopped_pools(run)):
                        return  # The lead changed the task, or a stop line was reached, after dispatch read them.
                    run.log("route", f"T{task['num']} goes to {other}, because {task['pool']} has no place")
                    run.set_task(task["num"], pool=other, session=None)
                    task.update(run.task(task["num"]))
                break
        ready = [task for task in eligible if not limits.waits(run, task)]
        chosen = policy.choose_tasks(ready, running, pools, cap, places)
        if chosen and MEASURE and self.measured != self.now:  # A worker may have set memory aside since the last reading.
            self.measured = 0.0
            self.measure()
            if (run.get("capacity") or {}).get("slots", 1) < 1 or self.lead_missing():
                return
        for task in chosen[:1]:  # One start per tick keeps launches gentle.
            found = run.get("capacity")
            if found:  # Taken now: the next reading may be seconds away.
                run.set("capacity", {**found, "slots": max(0, found["slots"] - 1)})
            if self.start(task, pools[task["pool"]]):
                for skipped in eligible[:eligible.index(task)]:
                    num = skipped["num"]
                    if run.task(num)["status"] == "queued":
                        run.set(f"put_off.{num}", run.get(f"put_off.{num}", 0) + 1)

    def notice_queue(self) -> None:
        done = {task["num"]: task["changed"] for task in self.run.tasks("accepted") if not task["worktree"]}
        for task in self.run.tasks("queued"):
            deps = json.loads(task["deps"])
            if not set(deps) <= set(done):
                continue  # It waits for work it is meant to check.
            age = min([self.queue_age(task), *(self.now - done[dep] for dep in deps)])
            if (task["work_kind"] == "review" or task["debate"]) and age > QUEUE_NOTICE:
                self.queue_notice(task, "review_wait", f"Review T{task['num']} {task['title']} has waited over 2 hours.")

    def queue_age(self, task: dict) -> float:
        return self.now - self.run.queued_since(task)

    def queue_notice(self, task: dict, key: str, body: str) -> None:
        run, num = self.run, task["num"]
        with run.tx(durable=True):
            if run.task(num)["changed"] == task["changed"] and not run.get(f"{key}.{num}"):
                run.set(f"{key}.{num}", True)
                self.tell(body)

    def notice_pool_wait(self, tasks: list[dict], running: list[dict], pools: dict, places: dict) -> None:
        for task in tasks:
            num, pool = task["num"], task["pool"]
            routed = self.run.get(f"routed.{num}")
            if not routed or self.queue_age(task) <= QUEUE_NOTICE:
                continue
            if limits.waits(self.run, task) or not policy.choose_tasks([task], running, pools, len(running) + 1, places):
                command = (f"orch move T{num} --pool POOL" if task["kind"] != "work" or task["model"] or task["effort"]
                           else f"orch move T{num} --pool {pool} --or POOL" if task["session"] or limits.has_run(self.run, num)
                           else f"orch edit T{num} --or POOL")
                self.queue_notice(task, "pool_wait", f"T{num} {task['title']} has waited over 2 hours and {pool} "
                                  f"has no place. To allow another pool: {command}.")

    def start(self, task: dict, pool: dict) -> bool:
        run, num = self.run, task["num"]
        with run.tx():  # It may have been parked or cancelled since it was chosen.
            got = claims.take(run, num) if self.still_ready(task) else None
        if got is None:
            return False  # Somebody was quicker.
        cwd, tree = task["cwd"], run.dir / "worktrees" / f"T{num}"
        made = bool(task["worktree"]) and not tree.is_dir()
        if task["worktree"]:
            try:
                cwd = self.worktree(task)
            except RuntimeError as exc:
                with run.tx():
                    if self.still_ready(task):
                        cwd = str(tree) if run.get(f"base.{num}") and tree.is_dir() else task["cwd"]
                        run.set_task(num, status="failed", summary=str(exc), cwd=cwd)
                        self.tell(f"T{num} could not start: {exc}")
                        return False
                self.give_back(task, got, made)
                return False
        context = None
        try:
            context = briefing.prepare(run, task, cwd)
        except Exception as exc:  # A brief without places is better than work that never starts.
            run.log("error", f"Could not find places for T{num}: {exc}")
            if task["kind"] == "work" and run.config.get("brief_parts") == "on":
                context = {"places": ""}
        with run.tx():  # Still queued, checked where it is set running: a park or cancel may have been acknowledged.
            now = run.task(num)
            starting = self.still_ready(task)
            if starting:
                if context is not None:
                    run.set(f"brief_scope.{num}", context)
                run.file_brief(num, parts=briefing.section(run, now, context) if context is not None else None)
                name, prompt, spec, resume = self.take_up(now, pool, got, cwd)
        if not starting:
            self.give_back(task, got, made)
            return False
        run.log("start", f"T{num} {'reopened its session' if resume else 'started fresh'}")
        try:
            panes.launch(run, name, spec, prompt, cwd, resume, num)
        except RuntimeError as exc:
            self.requeue(run.task(num), run.pane(name), str(exc))
            return False
        return True

    def still_ready(self, task: dict) -> bool:
        run, num = self.run, task["num"]
        now = run.task(num)
        return (now["status"] == "queued" and now["changed"] == task["changed"] and not limits.waits(run, now)
                and not run.undecided(num) and not claims.in_the_way(run, num)
                and all(run.task(dep)["status"] == "accepted" and not run.task(dep)["worktree"]
                        for dep in json.loads(now["deps"])))

    def give_back(self, task: dict, got: list[dict], made: bool) -> None:
        """Undo what `start` took for a task that may not start after all: its claims, and a worktree made just now."""
        run, num = self.run, task["num"]
        with run.tx():
            for row in got:
                run.db.execute("UPDATE claims SET held=NULL WHERE task=? AND name=? AND asked=? AND scope IS NULL",
                               (num, row["name"], row["asked"]))
        tree = run.dir / "worktrees" / f"T{num}"
        # Without --force: Git keeps a checkout that holds anything of its own.
        base = run.get(f"base.{num}")
        if made and files.git(task["cwd"], "worktree", "remove", str(tree))[0]:
            branch = f"orch/{run.name}/T{num}"
            target = (base or {}).get("branch")
            upstream = ("-c", f"branch.{branch}.remote=.", "-c", f"branch.{branch}.merge=refs/heads/{target}") if target else ()
            files.git(task["cwd"], *upstream, "branch", "-d", branch)
            run.set(f"base.{num}", None)
        run.log("start", f"T{num} changed or was held back before it could start")

    def take_up(self, task: dict, pool: dict, got: list[dict], cwd: str) -> tuple[str, str, dict, str | None]:
        """Set a queued task running, and say what to launch for it. Call it in one transaction."""
        run, num = self.run, task["num"]
        run.release_mail(f"T{num}", "earlier worker")  # Before the unread check below.
        folder = run.task_dir(num)
        handoff = folder / "handoff.md"
        resume = task["session"] if task["session"] and self.worth_reopening(task, pool, handoff.is_file()) else None
        spec = {**pool, "role": "worker", "model": task["model"] or pool.get("model"),
                "effort": task["effort"] or pool.get("effort"), "add_tools": panes.task_tools(run, task)}
        notes = [str(folder / name) for name in ("progress.md", "findings.md") if (folder / name).is_file()]
        left = f" Earlier work on this task left notes: read {' and '.join(notes)} before you redo anything." if notes else ""
        if resume and task["feedback"]:
            prompt = f"Your work on T{num} was reviewed and needs changes. Read {folder / 'feedback.md'}, fix it, and report again."
        elif resume and task["debate"] and not task["crashes"] and not task["parking"]:
            prompt = f"The work you did in this session is being challenged. Read {folder / 'brief.md'} and answer it as T{num}."
        elif resume and task["parking"]:
            prompt = f"T{num} was paused and is on again. The brief is {folder / 'brief.md'}. Continue where you stopped, then report."
        elif resume:
            prompt = (f"Your session on T{num} was interrupted. The brief is {folder / 'brief.md'}. "
                      "Check what is already done, finish it, then report." + left)  # A power cut can shorten a session.
        else:
            prompt = f"You are a worker on task T{num}. Read {run.dir / 'guide' / 'worker.md'}, then {folder / 'brief.md'}, and do it."
            if handoff.is_file() and (task["parking"] or not task["debate"]):
                prompt += f" An earlier worker handed it over: read {handoff} and continue from there."
            if task["feedback"]:
                named = [str(folder / name) for name in ("feedback.md", "report.md") if (folder / name).is_file()]
                prompt += f" An earlier attempt was reviewed: read {' and '.join(named)} too."
            elif task["crashes"]:
                prompt += " An earlier attempt was interrupted, so check what is already done first."
            prompt += left
        if pool["agent"] == "codex":  # Said here, as the guide's word on it was missed by most.
            prompt += CODEX_WAIT
        parts = run.get(f"brief_scope.{num}") is not None
        if resume and parts:  # It read the brief before, and choices may have been settled since.
            prompt += f" Read the updated {folder / 'brief.md'} for this start."
        prompt += claims.at_start(run, num, got)
        if not parts or task["debate"]:  # No choices section in its brief.
            prompt += decisions.for_worker(run, num)
        unfiled = [str(path) for path in sorted(folder.glob("report-unfiled-*.md"))]
        if unfiled:
            prompt += f" A report was written but never filed: read {' and '.join(unfiled)}."
        if pool["agent"] == "codex" and run.unread(f"T{num}"):  # No prompt hook there to hand it over.
            prompt += " You have unread mail: run `orch inbox` first."
        if run.config.get("worker_memory", "own") == "report":
            prompt += (" This user lets workers leave memory tools alone, so store nothing in them. Whatever you would have "
                       "stored goes under `## Worth remembering` in your report; the lead stores it once.")
        name = f"w{run.get('workers', 0) + 1}"
        run.set("workers", run.get("workers", 0) + 1)
        # Left in place until this pane has finished a turn, so a launch that fails leaves it to the next one.
        run.set(f"passed.{num}", {"pane": name, "digest": digest(handoff), "resumed": bool(resume)} if handoff.is_file() else None)
        run.db.execute("DELETE FROM kv WHERE key=?", (f"first.{num}",))
        # A park still asked of it is over: waiting for that task ends here, and `set_task` keeps note of it.
        run.set_task(num, status="running", pane=name, cwd=cwd, parking=None, waiting=None, overdue=0, wake_on=None,
                     due=self.now + (task["expect"] or self.minutes("worker")))
        return name, prompt, spec, resume

    def worth_reopening(self, task: dict, pool: dict, handoff: bool) -> bool:
        last, life = last_used(self.run, task), cache_life(self.run, pool["agent"])
        # A debate's brief already names the report, so a fresh defender has what it needs.
        return policy.reopen(task["session_tokens"], self.now - last, life, self.run.config["reopen_tokens"],
                             handoff or bool(task["debate"]))

    def worktree(self, task: dict) -> str:
        """A private checkout, so parallel edits cannot collide."""
        path = self.run.dir / "worktrees" / f"T{task['num']}"
        if path.is_dir():
            if not self.run.get(f"base.{task['num']}"):  # Work done there could never land.
                raise RuntimeError(f"T{task['num']} has a worktree folder at {path}, but the commit it started from was "
                                   "never recorded (creating it failed part way). Take what you want out of it, cancel "
                                   "the task and add it again.")
            # A crash before a requested park brings the task back without a wake, so count that wait too.
            deps = json.loads(task["deps"]) if self.run.get(f"start_base.{task['num']}") else []
            for other in sorted({*self.run.get(f"waited.{task['num']}", []), *filter(None, [task["wake_on"]]), *deps}):
                missing = lacks(self.run, task["num"], other)
                if missing:
                    raise RuntimeError(f"{missing}, then `orch revise T{task['num']} \"continue\"`.")
            return str(path)
        head = files.git(task["cwd"], "rev-parse", "--verify", "--quiet", "HEAD")
        if not head[0]:  # Its work could never be merged.
            raise RuntimeError(f"{task['cwd']} has no commit to start a worktree from. Make a first commit there (or ask "
                               f"the user to), then `orch revise T{task['num']} \"continue\"`.")
        missing = [] if self.run.get(f"from_commit.{task['num']}") else files.uncommitted(task["cwd"])
        if missing:  # Checked when it was queued, but the checkout can have changed since.
            raise RuntimeError(f"Its worktree would not contain these uncommitted changes in {task['cwd']}: "
                               f"{', '.join(missing[:12])}. Commit them (or ask the user to), then "
                               f"`orch revise T{task['num']} \"continue\"`, or cancel it and add it with --from-commit.")
        branch = f"orch/{self.run.name}/T{task['num']}"
        base = self.run.get(f"start_base.{task['num']}")
        commit = []
        if base:
            ref = f"refs/heads/{base['branch']}"
            if not files.git(task["cwd"], "show-ref", "--verify", "--quiet", ref)[0]:
                raise RuntimeError(f"Branch {base['branch']} is gone from {task['cwd']}. Restore it, then "
                                   f"`orch revise T{task['num']} \"continue\"`.")
            commit = [base.get("commit") or ref]
        result = subprocess.run(["git", "-C", task["cwd"], "worktree", "add", "-b", branch, str(path),
                                 *commit],
                                text=True, capture_output=True)
        if result.returncode != 0:
            raise RuntimeError(f"git worktree failed: {result.stderr.strip()[-300:]}")
        if not self.run.get(f"from_commit.{task['num']}"):  # The checkout can change while Git makes the worktree.
            late = files.uncommitted(task["cwd"])
            if (head != files.git(task["cwd"], "rev-parse", "HEAD")
                    or not base and head != files.git(str(path), "rev-parse", "HEAD")):
                late.append("a new commit")
            if late:  # No starting commit is recorded, so nothing will ever work in this folder.
                raise RuntimeError(f"{task['cwd']} changed while the worktree was being made: {', '.join(late[:12])}. No "
                                   f"worker was started there. Commit the changes (or ask the user to), then cancel "
                                   f"T{task['num']} and add it again. The unused folder is {path}.")
        files.remember_base(self.run, task["num"], task["cwd"], str(path))
        return self.worktree(task)  # The same check as at reuse: the checkout may lack what it waited for.

    # -- keys the orch asked for -----------------------------------------
    def press(self, name: str, keys: list[str] | None, expect: str) -> None:
        pane = self.run.pane(name)
        what = "trust its folder" if keys is None else f"press {' '.join(keys)}"
        if not pane or pane["status"] not in LIVE:
            why = "it has closed"
        elif keys is None:
            why = self.say_yes(pane, by_user=expect == "user")
        else:
            why = panes.press(pane["pane_id"], keys, expect)
        self.run.log("keys", f"{name}: {what}" + (f" refused: {why}" if why else ""))
        if why:
            self.tell(f"Could not {what} in {name}: {why}.")
        elif keys is None:
            self.question_closed(name, "the orch answered yes")  # First: the pane may be gone by the next line.
            self.run.set_pane(name, seen=time.time(), warned=0)

    def say_yes(self, pane: dict, by_user: bool = False) -> str:
        """Answer the trust question the orch was shown. One that has changed since is put to it again instead.

        The lead's own yes is remembered, with what it was shown, so the same question need not wake it again. Not if
        that could not all be looked at: a change there would not show.
        """
        shown = self.run.get(f"shown.{pane['name']}")
        why, changed, about = self.press_yes(pane, shown)
        if not changed:
            if not why and about and not by_user and pane["name"] not in self.run.get("needs", {}):
                self.run.set("said_yes", {**self.run.get("said_yes", {}), about: shown})
            return why
        self.ask_trust(pane, again=False)
        return "the folder or what it brings is not what you were shown. Nothing was pressed, and the question follows again"

    def press_yes(self, pane: dict, shown: str | None, asked: str = "") -> tuple[str, bool, str]:
        """Press yes if, at the key, the folder may be answered for and is as `shown`.

        `asked` is the question an earlier yes was about: then it must still be that one, and all of it looked at.
        Returns why not, whether that is because it differs, and the question to remember, '' if not all was seen.
        """
        changed, about = [], [""]

        def refuses(folder: str) -> str:
            cwd = self.stands(pane)
            why = trust.why_not(self.run.config, folder, cwd)
            now, whole = trust.look(folder, cwd)
            key = question(pane, folder, cwd)
            if not why and (not now or now != shown or asked and (key != asked or not whole)):
                changed.append(folder)
                return "the folder or what it brings is not what you were shown"
            about[0] = key if whole else ""
            return why

        why = panes.give_trust(pane["pane_id"], refuses)
        return why, bool(changed), about[0]

    def answer_as_before(self, pane: dict, lines: list[str], folder: str) -> bool:
        """Answer a question the lead has said yes to, if nothing about it differs. Tried once for a pane."""
        run, name, cwd = self.run, pane["name"], self.stands(pane)
        about = question(pane, folder, cwd)
        said = run.get("said_yes", {}).get(about)
        if (pane["role"] != "worker" or not said or name in run.get("as_before", []) or panes.beyond(lines)
                or trust.why_not(run.config, folder, cwd) or trust.look(folder, cwd) != (said, True)):
            return False
        run.set("as_before", [*run.get("as_before", []), name])
        why = self.press_yes(pane, said, about)[0]
        if why:
            run.log("trust", f"{name}: could not answer as before: {why}")
            return False
        run.log("trust", f"{name}: answered as before, the lead having said yes to the same ({folder})")
        run.set_pane(name, seen=time.time(), warned=0)
        return True

    def ask_trust(self, pane: dict, again: bool = True) -> bool:
        """Raise a trust question at once: the orch may answer for this run's folders, the user for any other.

        One the lead has said yes to before is answered here instead, unless `again` is False.
        """
        lines = panes.capture(pane["pane_id"])
        folder = panes.trust_folder(lines)
        if folder is not None and again:
            if self.answer_as_before(pane, lines, folder):
                return True
            lines = panes.capture(pane["pane_id"])  # A failed answer may have moved the cursor, or closed it.
            folder = panes.trust_folder(lines)
        if folder is None:
            return False
        self.run.set_pane(pane["name"], warned=self.now)
        self.run.set("asking", {**self.run.get("asking", {}), pane["name"]: folder})
        cwd = self.stands(pane)
        why = panes.beyond(lines) or trust.why_not(self.run.config, folder, cwd)
        # Taken before the list is made, so a change between the two shows as a change.
        self.run.set(f"shown.{pane['name']}", trust.state(folder, cwd))
        if not why:
            self.tell(f"{pane['name']} (T{pane['task']}) asks whether to trust {folder}. {trust.brings(folder, cwd)} "
                      "Trusting it lets those run. Look at them first, and ask the user if something there is not plainly "
                      f"the project's own. If you see no reason against it, run `orch trust T{pane['task']}`.")
        else:
            named = "" if folder and why.startswith(f"{folder} ") else f" {folder or 'a folder'}"  # Named once, not twice.
            self.run.need(pane["name"], f"{pane['name']} asks whether to trust{named or ' a folder'}, and only you can "
                                        f"answer: {why}. It waits until you do, on its own screen; other work goes on. "
                                        "To get there: cortex orch attach")
            self.tell(f"{pane['name']} (T{pane['task']}) asks to trust {folder or 'a folder'}, which is the user's to answer: "
                      f"{why}. The user has been asked. Keep other work moving.")
        return True

    def lead_trust(self, pane: dict) -> bool:
        """The lead's own trust question: answered once for a pane, if the user said yes to this folder on T3's card and
        nothing about it has changed since, or if a lead of this provider already worked here and the folder brings
        nothing that a yes would let run. Else it is the user's, and they are asked."""
        run, name, given = self.run, pane["name"], self.run.config.get("lead_trust") or {}
        lines = panes.capture(pane["pane_id"])
        folder = panes.trust_folder(lines)
        if folder is None:
            return False
        cwd = run.config["cwd"]

        def refuses(asked: str) -> str:
            if not asked or os.path.realpath(asked) not in (given["folder"], cwd):
                return f"it asks about {asked or 'a folder that cannot be read'}, not {given['folder']}"
            if trust.state(given["folder"], cwd) != given["digest"]:
                return f"{given['folder']} or what it brings has changed since you said yes"
            return trust.why_not(run.config, asked, cwd)

        def barren(asked: str) -> str:
            if not asked or os.path.realpath(asked) != os.path.realpath(cwd):
                return "it asks about another folder than the run's own"
            return ("it brings files that a yes would let run" if any(trust.carried(asked, cwd)) else
                    trust.why_not(run.config, asked, cwd))

        why = ""
        if given.get("agent") == pane["agent"]:
            why = panes.give_trust(pane["pane_id"], refuses)
            if not why:
                run.log("trust", f"{name}: answered with the user's yes ({folder})")
                run.set_pane(name, seen=time.time(), warned=0)
                return True
            run.log("trust", f"{name}: not answered: {why}")
        if self.led_here(pane) and not barren(folder):
            # A folder that the trust of its parent covered loses that once a repository is made in it.
            if not (failed := panes.give_trust(pane["pane_id"], barren)):
                run.log("trust", f"{name}: answered, as the lead before it worked here and nothing in it can run ({folder})")
                run.set_pane(name, seen=time.time(), warned=0)
                return True
            run.log("trust", f"{name}: not answered as for the lead before it: {failed}")
        run.set_pane(name, warned=self.now)
        if self.ask_for_lead(pane, lines, folder):
            return True
        run.need(name, f"{name} asks whether to trust {folder or 'a folder'}, and only you can answer. "
                       f"{f'Your yes was not used: {why}. ' if why else ''}To get there: cortex orch attach")
        return True

    def led_here(self, pane: dict) -> bool:
        """Whether an earlier lead of this run got to work on the same provider, which takes the folder's trust."""
        return bool(self.run.rows("SELECT name FROM panes WHERE role='orch' AND agent=? AND name!=? AND session IS NOT NULL",
                                  pane["agent"], pane["name"]))

    def ask_for_lead(self, pane: dict, lines: list[str], folder: str | None) -> bool:
        """Put the lead's trust question as one of the run's own, which has a card in T3 and takes the user's words
        elsewhere. False where it cannot be shown whole, so that only the lead's own screen will do."""
        run, cwd = self.run, self.run.config["cwd"]
        if not folder or panes.beyond(lines) or trust.why_not(run.config, folder, cwd) or not t3.shown_whole(folder, t3.FIELD_MOST["folder"]):
            return False
        digest = trust.state(folder, cwd)  # Taken before the list is made, so a change between the two shows as a change.
        brings, program = trust.brings(folder, cwd), pane["agent"].capitalize()
        if not digest or trust.too_wide(trust.Path(folder).resolve()):
            return False
        with run.tx(durable=True):
            key = decisions.ask(
                run, f"Trust this folder, so the lead can go on? {program} asks before it starts there.",
                "trusting a folder lets its own settings run commands", kind="trust", name="Trust the folder", folder=folder,
                brings=brings, options=[], pick=f"Allow: {folder}", why="the run works there, and its lead waits for this",
                undo=f"remove the folder from what {program} trusts, in {program}'s own settings")
            run.set("lead_asks", {"pane": pane["name"], "key": key, "folder": folder, "digest": digest})
        decisions.announce(run, key)
        return True

    def lead_answered(self) -> None:
        """Carry the user's answer to a lead's trust question to its screen, or take back one it no longer asks."""
        run, asks = self.run, self.run.get("lead_asks")
        if not asks:
            return
        pane, key, folder, cwd = run.pane(asks["pane"]), asks["key"], asks["folder"], run.config["cwd"]
        item = decisions.every(run)[key]
        if not pane or pane["status"] != "starting" or not pane["pane_id"]:
            run.set("lead_asks", None)
            if item["state"] == "open":
                decisions.withdraw(run, key, "the lead no longer asks")
            return
        if item["state"] == "open":
            return
        if item["state"] == "settled" and item["by"] == "user" and item["answer"] == f"Allow: {folder}":
            run.set("lead_asks", None)

            def refuses(asked: str) -> str:
                if asked != folder:
                    return f"it asks about {asked or 'a folder that cannot be read'}, not {folder}"
                if trust.state(folder, cwd) != asks["digest"]:
                    return f"{folder} or what it brings has changed since you said yes"
                return trust.why_not(run.config, asked, cwd)

            why = panes.give_trust(pane["pane_id"], refuses)
            run.log("trust", f"{pane['name']}: " + (f"not answered: {why}" if why else f"answered with the user's yes to {key} ({folder})"))
            run.set_pane(pane["name"], seen=time.time(), warned=0)  # One that could not be given is asked about anew.
            return
        if asks.get("refused"):
            return  # Kept, as the user may change that answer.
        run.set("lead_asks", {**asks, "refused": True})
        run.need(pane["name"], f"{folder} is not trusted, so {pane['name']} cannot start and the run has no lead. Stop the run, "
                               "or tell the agent you talk to that it may be trusted after all.")

    def stands(self, pane: dict) -> str:
        """The folder the pane was started in, whose hooks a yes would run, whatever the question names."""
        return self.run.task(pane["task"])["cwd"] if pane["task"] else self.run.config["cwd"]

    def question_closed(self, name: str, how: str) -> None:
        """Log that a trust question is over, and drop what the user was asked about it."""
        with self.run.tx():
            asking = self.run.get("asking", {})
            if name in asking:
                self.run.log("trust", f"{name}: {how} ({asking.pop(name) or 'folder not read'})")
                self.run.set("asking", asking)
                self.run.set(f"shown.{name}", None)
                self.run.met(name)

    # -- mail ----------------------------------------------------------
    def deliver(self) -> None:
        """Ring idle panes that have unread mail. Busy panes collect it when their turn ends."""
        self.press_queued()
        self.type_queued()
        for pane in self.run.panes():
            box = self.run.mailbox(pane["name"])
            count = self.run.unread(box) if box else 0
            if not count or pane["status"] not in ("idle", "busy") or self.now - pane["rang"] < RING_AGAIN or self.shut_lead(pane):
                continue
            # A busy pane gets its mail when the turn ends. Ring only if the turn
            # ended without saying so, as it does when a person interrupts it.
            if pane["status"] == "busy" and (self.now - pane["seen"] < BUSY_QUIET or panes.working(pane["pane_id"])):
                continue
            if box == "orch":
                news.ring(self.run, pane, self.now)
                continue
            if pane["agent"] == "codex":  # No prompt hook there, so it fetches its own mail.
                # Busy first: a short turn can end before the typing is confirmed.
                self.run.set_pane(pane["name"], status="busy", seen=self.now)
                if panes.ring(pane["pane_id"], f"{panes.BELL} {count} new message(s). Run: orch inbox") != "rang":
                    self.run.set_pane(pane["name"], status=pane["status"], seen=pane["seen"])
            else:
                panes.ring(pane["pane_id"], news.attached(count))
            self.run.set_pane(pane["name"], rang=self.now)
        self.report_unreached()
        allowed.remind(self)

    def report_unreached(self) -> None:
        """Tell the lead, once, of a worker whose mail does not get in although nothing stands in its way."""
        with self.run.tx():
            before = self.run.get("unreached", {})
            found = {}
            dialogs = {*self.run.get("needs", {}), *self.run.get("asking", {})}  # Those are reported already.
            for pane in self.run.panes("worker"):
                name, num = pane["name"], pane["task"]
                if not num or not self.run.unread(name):
                    continue
                since, told = before.get(name, (None, False))
                waits = (pane["status"] != "idle" or name in dialogs or self.run.task(num)["status"] != "running"
                         or claims.rows(self.run, False, num))
                since = None if waits else since or self.now
                if since and not told and self.now - since >= UNREACHED:
                    told = True
                    self.tell(f"Engine fault: {name} (T{num}) is idle and waits for nothing, but its mail has been unread for "
                              f"{int((self.now - since) // 60)} minutes because typing it in does not work. Look with "
                              f"`orch look T{num}`. An empty prompt there means the engine misreads the screen.")
                found[name] = [since, told]
            if found != before:
                self.run.set("unreached", found)

    def press_queued(self) -> None:
        """Press what was asked for, once. A second press can do harm, so one cut off half way is only reported."""
        run = self.run
        with run.tx():
            left = run.get("pressing")
            if left:
                name, keys, _ = left
                run.set("pressing", None)
                self.tell(f"The engine stopped while answering {name}, so {' '.join(keys or ['the trust answer'])} may not have "
                          "been pressed. Look at its screen before asking again.")
        while run.get("keys"):
            with run.tx(durable=True):  # Off the queue, on disk, before the press.
                queued = run.get("keys")
                run.set("keys", queued[1:])
                run.set("pressing", queued[0])
            self.press(*queued[0])
            run.set("pressing", None)

    def type_queued(self) -> None:
        """A line leaves the queue only once it was typed or turned into mail. A crash may type it twice, never lose it."""
        for line in self.run.get("typing", []):
            name, text = line
            pane = self.run.pane(name)
            outcome = news.ring_pane(self.run, pane, text) if pane and pane["status"] in LIVE else "gone"
            with self.run.tx():
                if outcome in ("dialog", "typing") and text.startswith(panes.BELL):
                    # The engine's own requests must arrive, so they become mail that is rung until read.
                    self.run.send(name, "supervisor", text.removeprefix(panes.BELL).strip())
                elif outcome != "rang":
                    why = {"dialog": "it is showing a dialog", "typing": "somebody is typing there", "gone": "it has closed"}[outcome]
                    self.tell(f"Could not type into {name}: {why}. The text was: {text}")
                queued = self.run.get("typing", [])  # Read again: lines were added while it typed.
                if line in queued:
                    queued.remove(line)
                    self.run.set("typing", queued)


def clock(at: float | None) -> str | None:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(at)) if at else None


def strain_text(run: Run) -> str:
    state = run.get("strain") or {}
    if not state.get("pressure"):
        return "pressure: unknown on this system"
    shown = ", ".join(f"{policy.KINDS[kind]} {percent:.0f}%" for kind, percent in state["pressure"].items())
    note = {"tight": ", so no more workers for now", "strained": ", too much is running: park something"}.get(state["level"], "")
    return f"time spent waiting: {shown}{note}"


def question(pane: dict, folder: str, cwd: str) -> str:
    """What tells one trust question from another, apart from what the folders hold."""
    return json.dumps([pane["agent"], folder, cwd])


def trust_asked(run: Run) -> dict:
    """What the user is asked to trust: for each repository, the folders each provider's work was queued in.

    An older run on disk lists only the providers.
    """
    return {folder: asked if isinstance(asked, dict) else {agent: [folder] for agent in asked}
            for folder, asked in run.get("trust", {}).items()}


def pools_now(run: Run) -> dict:
    """The pools, with any limits the orch has changed."""
    changed = run.get("pool_max", {})
    return {name: {**pool, "max": changed.get(name, pool["max"])} for name, pool in run.config["pools"].items()}


def capacity_text(run: Run) -> str:
    """What is left and how far it is sensible to scale, in a few lines."""
    now, cap = time.time(), run.get("cap", run.config["cap"])
    running = run.tasks("running")
    found, lines = run.get("capacity") or {}, []
    fits = found.get("slots", cap)
    if found:
        lines.append(f"memory: {found['free'] // capacity.MB} MB free of {found['total'] // capacity.MB}, "
                     f"about {found['each'] // capacity.MB} MB a pane, room for {fits} more")
    else:
        lines.append("memory: unknown on this system")
    lines += [f"set aside: {row['mb']} MB by {name} for {row['what']}" for name, row in ((PurePosixPath(key).name, row) for key, row in room.holders().items())]
    for agent in sorted({pool["agent"] for pool in run.config["pools"].values()}):
        limit, why = policy.worker_limit(cap, run.usage(agent), now)
        lines.append(f"{agent}: up to {limit} of {cap} workers ({why})")
    lines.append(strain_text(run))
    lines += limits.plan_lines(run) if run.get("plan_use") else []
    lines += filter(None, [limits.short(run)])
    pools = pools_now(run)
    lines.append("pools: " + ", ".join(f"{name} {sum(task['pool'] == name for task in running)}/{pool['max']}" for name, pool in pools.items()))
    ready = [task for task in run.ready() if not limits.waits(run, task)]
    lines += [f"{hold}. If there is room above: orch scale {hold.split()[0]}=N" for hold in policy.full_pools(ready, running, pools)]
    lines.append(f"running {len(running)} of {cap}; memory allows {len(running) + fits}")
    return "\n".join(lines)


def send_alerts(run: Run) -> None:
    with run.tx():
        alerts = run.get("alerts", [])
        if alerts:
            run.set("alerts", [])
    for text in alerts:
        panes.tmux("display-message", "-t", f"={run.config['session']}:", text.replace("#", "")[:200])
        command = run.config.get("notify")
        if command:
            try:
                subprocess.Popen([*shlex.split(command), text], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            except (OSError, ValueError) as exc:
                run.log("error", f"the notify command failed: {exc}")


def board(run: Run, restarted: bool = False) -> str:
    """The whole run on one screen."""
    now = time.time()
    lines = [f"{run.name}  {run.get('status')}  generation {run.get('generation', 0)}", run.config["goal"].splitlines()[0][:150], ""]
    seen = unwatched(run)
    if seen:
        lines += ["NOT WATCHED", f"  No supervisor pass since {time.strftime('%a %H:%M', time.localtime(seen))}, so nothing starts, "
                  "wakes or gets checked. " + ("It has just been started again." if restarted else "Tell the agent you talk to to "
                                               f"resume the run. Last resort: cortex orch resume {run.name}"), ""]
    result = run.dir / "result.md"
    if run.get("status") == "finished" and result.is_file():
        lines += ["RESULT", result.read_text(encoding="utf-8").strip(), ""]
    needs = run.get("needs", {})
    if needs:
        items = run.get("decisions", {})  # A question's text starts with its number already.
        needs = {key: decisions.plain_need(run, key, text) for key, text in needs.items()}
        lines += ["NEEDS YOU", *(f"  {text}" + (f"  [{decisions.place(items, key)}]" if decisions.place(items, key) else "")
                                 if text.startswith(f"{key} (") else f"  {key}: {text}" for key, text in needs.items()), ""]
    if found := allowed.lines(run):
        lines += ["ALLOWED, NOT DONE YET", *(f"  {line}" for line in found), ""]
    if found := handover.holding(run, now):
        lines += [*found, ""]
    for agent, use in (run.get("use_up") or {}).items():
        if now < use["until"]:
            lines.append(f"{agent}: using it up until {handover.clock(use['until'])}, {use['through']}")
    compared = comparison(run)
    if compared:
        lines += [*compared, ""]
    for agent in sorted({pool["agent"] for pool in run.config["pools"].values()}):
        usage = run.get(f"usage.{agent}") or {}
        parts = [f"{label} {percent:.0f}%" for key, label, _ in policy.WINDOWS
                 if (percent := policy.live_percent(usage.get(key), now)) is not None]
        if parts:
            lines.append(f"{agent} usage: {', '.join(parts)}")
    lines += [f"holding back: {hold}" for hold in run.get("holds", [])]
    found = run.get("capacity")
    if found:
        lines.append(f"memory: {found['free'] // capacity.MB} MB free, room for {found['slots']} more")
    if run.get("paused"):
        lines.append("paused: no new work starts")
    if run.get("pin"):
        lines.append(f"rotation pinned: {run.get('pin')}")
    rotation, proving = run.get("rotation"), run.get("proving")
    if rotation:
        lines.append(f"handover: {run.get('orch') or 'nobody'} still leads until {rotation.get('to') or 'the next orch'} takes over")
    elif proving:
        lines.append(f"handover: {run.get('orch')} leads; {proving['old']} stays open until it has proved itself")
    if run.get("patrol_did"):
        lines.append(f"patrol: {run.get('patrol_did')[-1]}")
    live = run.panes()
    if live:
        lines += ["", "PANES"]
    for pane in live:
        what = f"T{pane['task']}" if pane["task"] else pane["role"]
        engine = "/".join(filter(None, [pane["agent"], pane["model"], pane["effort"]]))
        note = f"  {pane['detail'][:60]}" if pane["status"] in ("attention", "stalled") else ""
        lines.append(f"  {pane['name']:<8} {what:<6} {pane['status']:<10} {pane['tokens'] // 1000:>4}k  {pane['pane_id']:<5} {engine}{note}")
    tasks = run.tasks()
    if tasks:
        lines += ["", "TASKS"]
    for task in tasks:
        needs = json.loads(task["deps"])
        note = f"  after {', '.join(f'T{dep}' for dep in needs)}" if needs and task["status"] == "queued" else ""
        if task["status"] == "queued":
            minutes = max(0, int((now - run.queued_since(task)) // 60))
            age = f"{minutes // 60}h {minutes % 60}m" if minutes >= 60 else f"{minutes}m"
            put_off = run.get(f"put_off.{task['num']}", 0)
            note += f"  [queued {age}, put off {put_off}]"
        if task["status"] == "queued" and run.undecided(task["num"]):
            note += f"  waits for {', '.join(run.undecided(task['num']))}"
        agent = run.config["pools"].get(task["pool"], {}).get("agent")
        if task["status"] == "queued" and run.usage(agent).get("signed_out"):
            note += f"  [waits for you to sign in to {agent}]"
        elif task["status"] == "queued" and (reset := policy.next_reset(run.usage(agent), now)):
            windows = (run.get(f"usage.{agent}") or {}).values()
            word = "resets" if any(isinstance(one, dict) and one.get("resets_at") == reset for one in windows) else "more from"
            note += f"  [waits for {agent} usage, {word} {time.strftime('%a %H:%M', time.localtime(reset))}]"
        if task["status"] == "queued" and (stop := limits.waits(run, task)):
            note += f"  [{stop} is at its stop line; orch move T{task['num']} --pool ...]"
        owner, _move, due = run.owner(task)
        if task["status"] in ("running", "parked", *OWED) or task["worktree"] and task["status"] == "accepted":
            note += f"  [next: {owner}{time.strftime(' by %H:%M', time.localtime(due)) if due else ''}]"
        num = task["num"]
        label = refusal.label(task["status"], run.get(f"declined.{num}"), run.get(f"refused.{num}"))
        lines.append(f"  T{num:<4} {label:<10} {task['pool']:<8} {task['title'][:70]}{note}")
        if task["status"] == "running":
            started = (run.pane(task["pane"]) or {}).get("started", now)
            said = f"{int((now - task['progressed']) // 60)}m ago: {task['progress']}" if task["progressed"] else "no word yet"
            lines.append(f"        {int((now - started) // 60)}m in, {said}"[:130])
        if task["summary"] and task["status"] in ("parked", *OWED):
            lines.append(f"        {task['summary'].splitlines()[0][:110]}")
    held = claims.table(run)
    if held:
        lines += ["", "CLAIMS", *(f"  {line}" for line in held)]
    return "\n".join(lines)
