"""Work done outside the run, handed in: `orch accept T82 --done-outside REPORT.md`.

It accepts nothing. It files the report as the task's worker would have, so the same tests, check and review follow,
and whoever handed it in from an agent's shell cannot be the one who takes it.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import claims
import files
import held
import lessons
import refusal
import testrun
from store import LIVE, Run, digest, write_atomic

SENDER = "outside"  # Who the lead's mail about it is from, and the pane its tests are owed to: there is none.
OPEN = ("queued", "parked", "blocked", "failed")


class Refused(ValueError):
    """Why it cannot be handed in, and what to do instead."""


def may_take(run: Run, num: int, pane: dict | None, agent: bool) -> None:
    """Only the current orch, or the user in their own terminal, takes what was handed in. `agent`: an agent's shell."""
    if run.get(f"outside.{num}") and not pane and (agent or os.environ.get("CORTEX_ORCH_PANE")):
        raise Refused(f"T{num} was handed in from outside, so an agent outside the run does not take it: the lead reviews "
                      f"it, or the user runs `orch accept T{num}` in their own terminal.")


def check_task(run: Run, task: dict) -> None:
    num, status = task["num"], task["status"]
    if run.get("status") == "finished":
        raise Refused(f"{run.name} is finished, so nobody would review it.")
    if task["kind"] != "work" or task["debate"] or run.row(
            "SELECT id FROM debates WHERE task=? AND outcome IS NULL", num):
        raise Refused(f"T{num} is part of a debate or check. Only a worker's own reasoning counts there.")
    if refusal.stopped(run, num):
        raise Refused(f"T{num} was declined or refused, which handing work in does not undo. {refusal.ways_on(num)}")
    if status not in OPEN:
        ways = {"running": f"`orch park T{num}` first and hand it in once it has parked",
                "review": f"it is in review already: `orch accept T{num}` or `orch revise T{num} \"...\"`"}
        raise Refused(f"T{num} is {status}: " + ways.get(status, "nothing is owed on it") + ".")
    live = [pane["name"] for pane in run.panes() if pane["task"] == num and pane["status"] in LIVE]
    if live:
        raise Refused(f"T{num} still has a pane, {', '.join(live)}. `orch park T{num}`, or wait until it has closed.")
    if run.get(f"cancelled_wait.{num}"):
        raise Refused(task["summary"])
    before = [int(dep) for dep in json.loads(task["deps"])] + ([task["wake_on"]] if task["wake_on"] else [])
    waits = sorted({f"T{dep}" for dep in before
                    if run.task(dep)["status"] != "accepted" or run.task(dep)["worktree"]})
    waits += run.undecided(num)
    if waits:
        raise Refused(f"T{num} still waits for {', '.join(waits)}. Accept (and merge) or answer that first.")


def checkout(run: Run, task: dict) -> str:
    """The folder the outside work has to be in. Refuses while the task's worktree holds work of its own."""
    num = task["num"]
    if not task["worktree"]:
        return task["cwd"]
    tree, base = run.dir / "worktrees" / f"T{num}", run.get(f"base.{num}")
    if not base:
        if tree.exists():
            raise Refused(f"T{num} has a worktree at {tree} whose start was never recorded. Look at it, then cancel "
                          "the task and add it again.")
        return task["cwd"]  # It never started, so it was never anywhere else.
    repo, branch = base["repo"], f"refs/heads/orch/{run.name}/T{num}"
    tip = str(tree) if tree.is_dir() else repo
    ref = "HEAD" if tree.is_dir() else branch
    found = tree.is_dir() or files.git(repo, "show-ref", "--verify", "--quiet", branch)[0]
    ok, head = files.git(tip, "rev-parse", "--verify", "--quiet", ref) if found else (True, "")
    if tree.is_dir() and files.uncommitted(str(tree)) or found and not (
            ok and files.git(repo, "merge-base", "--is-ancestor", head, "HEAD")[0]):
        raise Refused(f"T{num}'s own worktree holds work that the checkout lacks ({tree}). Land it (`orch revise`, then "
                      f"accept and merge) or cancel the task; handing in would leave it behind.")
    return repo


def changed_by(repo: str, sha: str) -> tuple[str, list[str]]:
    """(the commit, the files it changed). It has to be in the history of the checkout's current branch."""
    found, commit = files.git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{sha}^{{commit}}")
    if not found:
        raise Refused(f"No commit {files.shown(sha)} in {repo}.")
    on_branch, branch = files.git(repo, "branch", "--show-current")
    if not on_branch or not branch:
        raise Refused(f"{repo} is on no branch, so there is no saying whether the commit is in it.")
    if not files.git(repo, "merge-base", "--is-ancestor", commit, "HEAD")[0]:
        raise Refused(f"Commit {commit[:12]} is not in the history of {branch}, the branch of {repo}. Merge it first.")
    try:
        parents = files.need(repo, "rev-list", "--parents", "-n", "1", commit).split()[1:]
        sides = (parents[0], commit) if parents else ("--root", commit)
        names = files.need(repo, "diff-tree", "-r", "-z", "--no-renames", "--no-commit-id", "--name-only", *sides,
                           exact=True).split("\0")
        top = files.need(repo, "rev-parse", "--show-toplevel", exact=True)
    except RuntimeError as exc:
        raise Refused(str(exc)) from exc
    return commit, [str(Path(top) / name) for name in names if name]


def remember_edit(run: Run, num: int, was: dict) -> None:
    """Whoever changes what a task must pass and then hands it in has that said beside the work."""
    run.set(f"edited.{num}", {**was, **(run.get(f"edited.{num}") or {})})  # The first of each is what the lead set.


def forget_edit(run: Run, num: int, parts: list[str]) -> None:
    was = run.get(f"edited.{num}") or {}
    run.set(f"edited.{num}", {name: value for name, value in was.items() if name not in parts} or None)


def edits(run: Run, num: int) -> str:
    was = run.get(f"edited.{num}") or {}
    said = []
    if "test" in was:
        said.append(f"its test command (was: {' '.join(was['test'].split())})" if was["test"] else
                    "its test command (it had none)")
    if "after" in was:
        said.append(f"its prerequisites (were: {', '.join(was['after']) or 'none'})")
    if "brief" in was:
        said.append("its brief")
    return (f"An agent outside the run's panes changed this task with `orch edit`: {', '.join(said)}." if said else "")


def made_at(repo: str, commit: str) -> float:
    found, when = files.git(repo, "show", "-s", "--format=%ct", commit, "--")
    return float(when) if found and when.isdigit() else float("inf")


def keep_report(folder: Path) -> None:
    """A worker's earlier report is not written over."""
    report = folder / "report.md"
    if report.is_file():
        number = 1
        while (folder / f"report-earlier-{number}.md").exists():
            number += 1
        report.replace(folder / f"report-earlier-{number}.md")


def hand_in(run: Run, task: dict, text: str, sha: str | None, who: str) -> str:
    """File the report and put the task in review. Says what follows."""
    num = task["num"]
    if not text.strip():
        raise Refused("The report is empty. Say what was done and how it was checked.")
    check_task(run, task)
    repo = checkout(run, task)  # Git may take long, and others must write: all of it before the transaction.
    commit, made = changed_by(repo, sha) if sha else (None, [])
    about = (f"Commit {commit} of {repo}, which changed {len(made)} file(s)." if commit else
             "No commit was named, so nobody knows which files it changed.")
    early = bool(commit) and made_at(repo, commit) < int(task["created"])
    when = time.strftime('%Y-%m-%d %H:%M')
    summary = next((line.lstrip("# ") for line in text.splitlines() if line.strip("# ")), "")[:600]
    with run.tx(durable=True):
        now = run.task(num)
        if now["changed"] != task["changed"]:
            raise Refused(f"T{num} changed meanwhile. Look at it and hand it in again.")
        check_task(run, now)
        testrun.forget(run, num)
        held.end(run, num)
        folder = run.task_dir(num)
        folder.mkdir(parents=True, exist_ok=True)
        keep_report(folder)
        handed = run.get(f"handed.{commit}", []) if commit else []
        remarks = ["made before this task was queued"] if early else []
        if handed:
            remarks.append(f"already handed in for {', '.join(f'T{other}' for other in handed)}")
        if remarks:
            about += f" It was {' and '.join(remarks)}."
        if commit:
            run.set(f"handed.{commit}", sorted({*handed, num}))
        if task["worktree"]:  # Its brief speaks of a worktree for as long as the task lives.
            run.set(f"handed_tree.{num}", True)
        if changed := edits(run, num):
            about += f"\n{changed}"
        quoted = about.replace("\n", "\n> ")
        notice = (f"> Handed in from outside the run by {who}, {when}. No worker of this run did this work.\n"
                  f"> {quoted}\n\n")
        write_atomic(folder / "report.md", notice + text.rstrip() + "\n")
        run.set(f"report.{num}", digest(folder / "report.md"))
        lessons.copy(run, num, text)
        # What the lead has not read yet about the worker that gave up is overtaken.
        run.db.execute("UPDATE messages SET delivered=? WHERE dest='orch' AND delivered IS NULL AND sender=? AND body LIKE ?",
                       (time.time(), now["pane"], f"T{num} %"))
        run.set_task(num, status="review", summary=summary, pane=None, worktree=0, cwd=repo if task["worktree"] else now["cwd"],
                     parking=None, waiting=None, wake=None, wake_on=None, wake_room=None, due=None, overdue=0, crashes=0)
        for key in ("reviewed", "woke", "uncommitted"):
            run.set(f"{key}.{num}", None)
        filed = run.task(num)
        files.record(run, filed, made, None)
        crossed = claims.trespass(run, filed)
        run.set(f"outside.{num}", {"by": who, "at": time.time(), "commit": commit})
        run.log("report", f"T{num} handed in from outside by {who}: {summary}")
        checker = run.get(f"check.{num}")
        report = {"summary": summary, "crossed": crossed, "uncommitted": "", "checker": checker}
        run.set(f"report-notice.{num}", report)
        if testrun.wanted(run, num):
            testrun.reported(run, num, SENDER, summary, crossed, checker, "")
            follows = "Code runs its tests now" + (", then its check opens." if checker else ".")
        elif checker:
            run.set(f"checking.{num}", checker)
            follows = "Its check opens now."
        else:
            follows = f"It is yours to review like any report: orch accept T{num} or orch revise T{num}."
            testrun.told(run, num)
        run.send("orch", SENDER, f"T{num} was handed in from outside by {who}: {summary}\nReport: {folder / 'report.md'}"
                                 f"\n{about}{crossed}\n{follows}")
    return f"T{num} is in review, handed in by {who}. {follows} It is not accepted: the lead or the user takes it.\n{about}{crossed}"
