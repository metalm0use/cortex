"""Claims: one task says "this part is mine for now", and the engine keeps others off it.

File and folder claims survive a pause or a new worker until the changes reach the
project. Shared labels go back when the worker stops, and become wishes for its
next start. A command can also take a claim for just its own lifetime.

A row without `held` is a wish. The names asked for in one call share `asked`: they are
one group, granted together or not at all, so two tasks never sit on half of what the
other needs. Each group of a running task comes on its own; a queued one starts with all
of them or none. A task may then hold one while it waits for another, so nothing is
granted that would close a circle of tasks waiting for each other.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import files

TOO_LONG = 45 * 60  # Someone has waited this long: the orch should look.
LABEL = re.compile(r"[a-z0-9][a-z0-9-]*")


# -- names ------------------------------------------------------------------
def top(folder: str | Path) -> Path:
    """The project around a folder. A worktree is its own project, so names match across checkouts."""
    folder = Path(folder).resolve()
    return next((place for place in (folder, *folder.parents) if (place / ".git").exists()), folder)


def checkouts(folder: str | Path) -> list[Path]:
    """The project around a folder, and the main checkout if that is a worktree of it."""
    home = top(folder)
    link = home / ".git"
    if link.is_file():
        inside = Path(link.read_text(encoding="utf-8").partition("gitdir:")[2].strip())
        if inside.parent.name == "worktrees" and inside.parent.parent.name == ".git":
            return [home, inside.parent.parent.parent.resolve()]
    return [home]


def tidy_name(text: str, folder: str | Path, project: str | Path | None = None) -> str:
    """A path as the project knows it, or a plain label such as `full-tests`. `folder` is where the speaker stands."""
    path = Path(text).expanduser()
    full = path if path.is_absolute() else Path(folder) / path
    if not LABEL.fullmatch(text) or full.exists() or full.is_symlink():
        full = full.resolve()
        return next((full.relative_to(home).as_posix() for home in checkouts(project or folder) if full.is_relative_to(home)), str(full))
    return path.as_posix()


def names_at(words: list[str], folder: str | Path, project: str | Path) -> dict[str, bool]:
    """Keep explicit paths identifiable even after ./, an absolute prefix, or a trailing slash is removed."""
    found: dict[str, bool] = {}
    for word in words:
        name = tidy_name(word, folder, project)
        full = Path(folder) / Path(word).expanduser()
        found[name] = found.get(name, False) or not LABEL.fullmatch(word) or full.exists() or full.is_symlink()
    return found


def overlap(one: str, other: str) -> bool:
    """The same thing, or a folder and something in it. '.' is the whole project."""
    return "." in (one, other) or one == other or one.startswith(other + "/") or other.startswith(one + "/")


# -- who has what -----------------------------------------------------------
def rows(run, held: bool | None, num: int | None = None) -> list[dict]:
    """Claims (or wishes, or with None both) of tasks that are still open."""
    found = run.rows("SELECT claims.*, tasks.status, tasks.worktree, tasks.title FROM claims JOIN tasks ON tasks.num = claims.task "
                     "WHERE (tasks.status != 'cancelled' AND NOT (tasks.status = 'accepted' AND tasks.worktree = 0)) "
                     "OR (scope IS NOT NULL AND held IS NOT NULL) "
                     "ORDER BY asked, task, claims.rowid")  # The names of one call in the order given.
    return [row for row in found if held in (None, bool(row["held"])) and num in (None, row["task"])]


def in_the_way(run, num: int, names: list[str] | None = None) -> list[dict]:
    """Other tasks' claims on what this one wants."""
    if names is None:
        names = [row["name"] for row in rows(run, False, num)]
    return [row for row in rows(run, True) if row["task"] != num and any(overlap(row["name"], name) for name in names)] if names else []


def waits_on(run, num: int) -> set[int]:
    task = run.task(num)
    if task["status"] == "cancelled" or task["status"] == "accepted" and not task["worktree"]:
        return set()
    found = {row["task"] for row in in_the_way(run, num)}
    if task["status"] == "queued" or run.get(f"cancelled_wait.{num}"):
        found |= set(json.loads(task["deps"]))
    if task["status"] in ("running", "parked") and task["wake_on"]:  # Running: asked to park, not yet done.
        found.add(task["wake_on"])
    return found


def closes(run, num: int, names: list[str]) -> list[dict]:
    """Wishes that keep these free names from this task for now.

    Their tasks would then wait for this one, which through what else it wants already waits for them.
    """
    wanted = [row for row in rows(run, False) if row["task"] != num and any(overlap(row["name"], name) for name in names)]
    if not wanted:
        return []
    mine = waits_on(run, num)
    return [row for row in wanted if circle(run, row["task"], mine)]


def ahead(run, num: int) -> tuple[list[int], list[str]]:
    """The tasks that get what this one wants before it does, in the order they will, and the names at issue.

    Only a held claim makes anybody wait. A queued task that merely wants the same goes first only when nothing
    holds it back that does not hold this one back too.
    """
    wishes = rows(run, False)
    wanted = [row["name"] for row in wishes if row["task"] == num]
    if not wanted:
        return [], []

    def shared(names: list[str]) -> set[str]:
        return {mine for mine in wanted if any(overlap(mine, name) for name in names)}

    def wanted_by(other: int) -> set[str]:
        return shared([row["name"] for row in wishes if row["task"] == other])

    landed = {task["num"] for task in run.tasks("accepted") if not task["worktree"]}
    order: list[int] = []
    names: set[str] = set()

    def add(other: int, common: set[str]) -> None:
        if common:
            names.update(common)
            if other not in order:
                order.append(other)

    for row in sorted(in_the_way(run, num), key=lambda row: row["task"]):
        add(row["task"], shared([row["name"]]))

    def consider(other: int, unmet: set[int]) -> None:
        held_back = {row["task"] for row in in_the_way(run, other)} | unmet
        mine = set(order) | (set(json.loads(run.task(num)["deps"])) - landed)
        if held_back <= mine and set(run.undecided(other)) <= set(run.undecided(num)):
            add(other, wanted_by(other))

    for task in run.tasks("running"):  # Served at the next tick, before anything new starts, one group at a time.
        if task["num"] == num:
            continue
        mine = set(order) | (set(json.loads(run.task(num)["deps"])) - landed)
        if set(run.undecided(task["num"])) <= set(run.undecided(num)):
            for names_ in groups(run, task["num"]).values():
                if {row["task"] for row in in_the_way(run, task["num"], names_)} <= mine:
                    add(task["num"], shared(names_))
    for task in sorted(run.tasks("queued"), key=run.queue_order):
        if task["num"] == num:
            break
        consider(task["num"], set(json.loads(task["deps"])) - landed)
    return order, sorted(names)


def circle(run, num: int, others: set[int]) -> bool:
    """Whether any of the others already waits, directly or not, for this task."""
    seen, left = set(), set(others)
    while left:
        at = left.pop()
        if at == num:
            return True
        if at not in seen:
            seen.add(at)
            left |= waits_on(run, at)
    return False


# -- asking and giving back ---------------------------------------------------
def groups(run, num: int) -> dict[float, list[str]]:
    """What a task wishes for, by the call that asked, the earliest first."""
    found: dict[float, list[str]] = {}
    for row in rows(run, False, num):
        found.setdefault(row["asked"], []).append(row["name"])
    return found


def wish(run, num: int, names: list[str], why: str = "", paths: dict[str, bool] | None = None) -> float:
    """Queue these names as one group, and return what marks it.

    A name already wished for brings its whole group along, into the earlier place in line.
    """
    with run.tx():
        joined = {row["asked"] for row in run.rows("SELECT name, asked FROM claims WHERE task=? AND held IS NULL", num)
                  if row["name"] in names}
        asked = min([time.time(), *joined])
        for name in names:
            run.db.execute("INSERT OR IGNORE INTO claims (task,name,why,asked,path) VALUES (?,?,?,?,?)",
                           (num, name, why, asked, (paths or {}).get(name)))
            if paths and paths.get(name):
                run.db.execute("UPDATE claims SET path=1 WHERE task=? AND name=?", (num, name))
        for old in joined:
            run.db.execute("UPDATE claims SET asked=? WHERE task=? AND held IS NULL AND asked=?", (asked, num, old))
    return asked


def yield_labels(run, task: dict) -> None:
    """A stopped worker's labels return to the end of the queue for its next start."""
    num, now = task["num"], time.time()
    # Read the raw rows so this also works for runs closed by earlier versions.
    candidates = run.rows("SELECT name FROM claims WHERE task=? AND held IS NOT NULL AND scope IS NULL AND coalesce(path,0)=0", num)
    if not candidates:
        return
    here = checkouts(task["cwd"])
    base = run.get(f"base.{num}") or {}
    if base.get("repo"):
        here.append(Path(base["repo"]))
    changed = changes(run, task)
    for row in candidates:
        name = row["name"]
        if (not LABEL.fullmatch(name) or any((root / name).exists() or (root / name).is_symlink() for root in here)
                or any(overlap(name, path) for path in changed)):
            run.db.execute("UPDATE claims SET path=1 WHERE task=? AND name=?", (num, name))
        else:
            run.db.execute("UPDATE claims SET held=NULL, asked=?, behind=NULL, note=NULL WHERE task=? AND name=?", (now, num, name))


def finish_scope(run, num: int, scope: str, keep_wish: bool = False) -> list[str]:
    """Give back newly held names, keeping pre-existing claims and any unmerged changes."""
    messages = []
    with run.tx():
        task = run.task(num)
        for row in run.rows("SELECT * FROM claims WHERE task=? AND scope=?", num, scope):
            if row["held"] and row["scope_before"] != "held" and task["status"] != "cancelled":
                try:
                    release(run, task, [row["name"]], scope=scope)
                except ValueError as exc:
                    messages.append(str(exc))
                    run.log("claim", f"T{num}: {exc}")
            elif not row["held"] and not keep_wish and row["scope_before"] != "wanted":
                run.db.execute("DELETE FROM claims WHERE task=? AND name=?", (num, row["name"]))
        run.db.execute("UPDATE claims SET scope=NULL, scope_before=NULL WHERE task=? AND scope=?", (num, scope))
        if task["status"] != "running":
            yield_labels(run, task)
    return messages


def tidy(run) -> None:
    """Closed tasks let go. One that landed keeps its wish, so if it is sent back it has to ask again."""
    import runner

    for row in run.rows("SELECT DISTINCT task,scope FROM claims WHERE scope IS NOT NULL"):
        if not runner.scope_alive(run.task_dir(row["task"]) / row["scope"]):
            finish_scope(run, row["task"], row["scope"])
    for task in run.rows("SELECT * FROM tasks WHERE status IN ('parked','review','accepted','blocked','failed') "
                         "AND num IN (SELECT task FROM claims WHERE held IS NOT NULL AND scope IS NULL AND coalesce(path,0)=0)"):
        yield_labels(run, task)
    run.db.execute("DELETE FROM claims WHERE scope IS NULL AND task IN (SELECT num FROM tasks WHERE status='cancelled')")
    run.db.execute("UPDATE claims SET held=NULL, behind=NULL, note=NULL WHERE held IS NOT NULL AND scope IS NULL AND task IN "
                   "(SELECT num FROM tasks WHERE status='accepted' AND worktree=0)")


def take(run, num: int, group: float | None = None) -> list[dict] | None:
    """Turn wishes into claims: one group's, or all of a task's. None if something is still in the way."""
    with run.tx():
        tidy(run)
        if group is None and run.row("SELECT 1 FROM claims WHERE task=? AND scope IS NOT NULL", num):
            return None
        wanted = [row for row in rows(run, False, num) if group in (None, row["asked"])]
        names = [row["name"] for row in wanted]
        # A task that takes everything waits for no claim after it, so it closes no circle.
        if in_the_way(run, num, names) or group is not None and closes(run, num, names):
            return None
        for name in names:
            run.db.execute("UPDATE claims SET held=? WHERE task=? AND name=?", (time.time(), num, name))
    if wanted:
        run.log("claim", f"T{num} holds {', '.join(names)}")
    return wanted


def first_come(run, num: int, group: float, names: list[str]) -> list[dict]:
    """Earlier wishes for these names that the next pass grants, so their tasks get them first."""
    wishes = rows(run, False)
    calls = dict.fromkeys((row["asked"], row["task"]) for row in wishes if row["status"] == "running" and row["task"] != num)
    taken, found = [], []  # What the pass will have given out by then, and to whom.
    for asked, other in calls:
        if asked >= group:
            break
        theirs = [row for row in wishes if (row["asked"], row["task"]) == (asked, other)]
        wanted = [row["name"] for row in theirs]
        if (in_the_way(run, other, wanted) or closes(run, other, wanted)
                or any(who != other and overlap(one, name) for one in wanted for who, name in taken)):
            continue
        taken += [(other, name) for name in wanted]
        found += [{**row, "first": True} for row in theirs if any(overlap(row["name"], name) for name in names)]
    return found


def ask(run, num: int, names: list[str], why: str = "", *, paths: dict[str, bool] | None = None,
        scope: str | None = None) -> list[dict]:
    """Claim now, or join the queue. Returns what is in the way. Raises ValueError if waiting could never end.

    What is in the way is held claims, or, marked `first`, the wishes of tasks that must get the names before this one.
    """
    with run.tx():
        tidy(run)
        mine = {row["name"]: row for row in rows(run, True, num)}
        old = [name for name in names if name in mine]
        wanted = [name for name in names if name not in mine]
        if any(row["scope"] not in (None, scope) and any(overlap(row["name"], name) for name in names)
               for row in rows(run, None, num)):
            raise ValueError("Another command in this task is already using that claim.")
        holders = {row["task"] for row in in_the_way(run, num, wanted)}
        if circle(run, num, holders):
            who = ", ".join(f"T{holder}" for holder in sorted(holders))
            raise ValueError(f"{who} already waits for you, so waiting for {who} would never end. Give back what you can spare with "
                             "`orch release`, or tell the orch: orch say orch \"...\"")
        blocking = []
        if wanted:
            queued = {row["name"] for row in rows(run, False, num)} if scope else set()
            group = wish(run, num, wanted, why, paths)
            wanted = groups(run, num).get(group, wanted)  # With what it joined: that comes together.
            if scope:
                for name in wanted:
                    run.db.execute("UPDATE claims SET scope=?, scope_before=? WHERE task=? AND name=? AND scope IS NULL",
                                   (scope, "wanted" if name in queued else None, num, name))
            blocking = in_the_way(run, num, wanted) or first_come(run, num, group, wanted)
            if not blocking and take(run, num, group) is None:
                blocking = [{**row, "first": True} for row in closes(run, num, wanted)]
        if not blocking:
            for name in old:
                if paths and paths.get(name):
                    run.db.execute("UPDATE claims SET path=1 WHERE task=? AND name=?", (num, name))
                if scope and mine[name]["scope"] is None:
                    run.db.execute("UPDATE claims SET scope=?, scope_before='held' WHERE task=? AND name=?", (scope, num, name))
    return blocking


def changes(run, task: dict) -> set[str]:
    """What a task changed in its own worktree, by project name."""
    base = run.get(f"base.{task['num']}")
    if not task["worktree"] or not base or not Path(task["cwd"]).is_dir():
        return set()
    found = set()
    for args in (("diff", "--name-only", base["commit"]), ("ls-files", "--others", "--exclude-standard")):
        done, names = files.git(task["cwd"], *args)
        found |= {name for name in names.splitlines() if done and name and "__pycache__" not in name}
    return found


def release(run, task: dict, names: list[str], note: str = "", forced: bool = False, scope: str | None = None) -> list[str]:
    """Give back claims and wishes before the task is over. Raises ValueError where the next one would miss the work."""
    with run.tx():
        num = task["num"]
        mine = {row["name"]: row for row in (*rows(run, True, num), *rows(run, False, num))}
        names = names or list(mine)
        absent = [name for name in names if name not in mine]
        if absent:
            raise ValueError(f"T{num} does not hold {', '.join(absent)}. It has: {', '.join(mine) or 'nothing'}")
        if not forced and any(mine[name]["scope"] not in (None, scope) for name in names):
            raise ValueError("A running command is using that claim. Stop the command to give it back.")
        changed = changes(run, task)
        unseen = [name for name in names if any(overlap(name, path) for path in changed)]
        if unseen and not forced:
            raise ValueError(f"You changed {', '.join(unseen)} in your own worktree, so nobody else can see it yet. "
                             "It is given back by itself once your work is merged.")
        said = f"T{num} gave it back early" + (f": {note}" if note else "") + (". Its changes are not merged yet" if changed else "")
        for row in rows(run, False):
            if row["task"] != num and any(overlap(row["name"], name) for name in names):
                run.db.execute("UPDATE claims SET behind=?, note=? WHERE task=? AND name=?", (num, said, row["task"], row["name"]))
        for name in names:
            run.db.execute("DELETE FROM claims WHERE task=? AND name=?", (num, name))
    run.log("claim", f"T{num} gave back {', '.join(names)}")
    return names


def pass_on(run) -> None:
    """Every tick: note who is waited for, and give what is free to running tasks that asked. Queued ones take theirs at the start."""
    with run.tx():
        tidy(run)
    waiting = rows(run, False)
    for row in waiting:
        blocking = in_the_way(run, row["task"], [row["name"]])
        if blocking and row["behind"] != blocking[0]["task"]:
            run.db.execute("UPDATE claims SET behind=?, note=NULL WHERE task=? AND name=?", (blocking[0]["task"], row["task"], row["name"]))
    # The earliest first, and each looked at again after the grants before it.
    for num, group in dict.fromkeys((row["task"], row["asked"]) for row in waiting if row["status"] == "running"):
        with run.tx():
            got = take(run, num, group) if run.task(num)["status"] == "running" else None
            if got and not all(row["scope"] for row in got):
                run.set_task(num, waiting=None)
                run.send(f"T{num}", "the engine", f"It is your turn. {news(run, num, got)}")


# -- words --------------------------------------------------------------------
def news(run, num: int, got: list[dict]) -> str:
    """What a task now holds, what became of it, and whether its checkout is out of date."""
    said = f"You hold {', '.join(row['name'] for row in got)}."
    for holder in dict.fromkeys(row["behind"] for row in got if row["behind"]):
        note = next((row["note"] for row in got if row["behind"] == holder and row["note"]), None)
        before = run.task(holder)
        said += f" {note}." if note else f" T{holder} ({before['title']}) had it before you and is {before['status']}."
        if (run.task_dir(holder) / "report.md").is_file():
            said += f" Its report: {run.task_dir(holder) / 'report.md'}."
    return said + behind_project(run, run.task(num))


def behind_project(run, task: dict) -> str:
    base = run.get(f"base.{task['num']}")
    if not task["worktree"] or not base or not (Path(task["cwd"]) / ".git").is_file():
        return ""
    done, head = files.git(base["repo"], "rev-parse", "HEAD")
    listed, names = files.git(task["cwd"], "diff", "--name-only", f"HEAD...{head}") if done else (False, "")
    if not listed or not names.strip():
        return ""
    names = names.splitlines()
    more = f" and {len(names) - 6} more" if len(names) > 6 else ""
    return (f" The project has moved on since your checkout ({', '.join(names[:6])}{more}). Commit what you have, then run "
            f"`git merge {head[:12]}` before you edit. If the sandbox refuses, report blocked and say so.")


def at_start(run, num: int, got: list[dict]) -> str:
    """What a worker is told about claims in its first prompt. Nothing, when there are none."""
    said = f" {news(run, num, got)}" if got else ""
    mine = {row["name"] for row in got}
    kept = [row["name"] for row in rows(run, True, num) if row["name"] not in mine]
    if kept:
        said += f" You still hold {', '.join(kept)}."
    others = [f"{row['name']} (T{row['task']})" for row in rows(run, True) if row["task"] != num]
    if others:
        said += f" Claimed by others: {', '.join(others[:12])}. If you need one of those, run `orch claim` first."
    return said


def table(run) -> list[str]:
    found = rows(run, None)  # One look: another process may grant or give back in between two.
    held: dict[int, list[str]] = {}
    wished: dict[tuple[int, float], list[str]] = {}
    for row in found:
        if row["held"]:
            held.setdefault(row["task"], []).append(row["name"])
        else:
            wished.setdefault((row["task"], row["asked"]), []).append(row["name"])
    lines = [f"T{num} holds {', '.join(names)}" for num, names in held.items()]
    for (num, _asked), names in wished.items():
        blocking = sorted({other for other, theirs in held.items()
                           if other != num and any(overlap(one, name) for one in theirs for name in names)})
        lines.append(f"T{num} wants {', '.join(names)}" + (f", held by {', '.join(f'T{one}' for one in blocking)}" if blocking else ""))
    return lines


def trespass(run, task: dict) -> str:
    """Reported work that changed what someone else holds. Claims rest on good manners, so this is where a slip shows."""
    home = top(task["cwd"])
    made = [Path(path).relative_to(home).as_posix() for path in run.get(f"files.{task['num']}", []) if Path(path).is_relative_to(home)]
    hits = {f"{path} (T{row['task']})" for row in rows(run, True) if row["task"] != task["num"]
            for path in made if row["name"] != "." and overlap(row["name"], path)}
    return f"\nIt changed what others hold: {', '.join(sorted(hits)[:10])}. Look before you accept." if hits else ""


def overdue(run, now: float) -> list[tuple[str, str]]:
    """(key, words) for each claim that has kept someone waiting too long."""
    found = {}
    for wanted in rows(run, False):
        for row in in_the_way(run, wanted["task"], [wanted["name"]]):
            since = max(row["held"], wanted["asked"])
            if now - since > TOO_LONG:
                found[f"{row['task']}:{row['name']}:{wanted['task']}"] = (
                    f"T{wanted['task']} has waited {int((now - since) // 60)} minutes for {row['name']}, which T{row['task']} "
                    f"({row['status']}) holds. Settle T{row['task']}, let them go on side by side with `orch release {row['name']} "
                    f"--of T{row['task']}`, or leave it.")
    return list(found.items())
