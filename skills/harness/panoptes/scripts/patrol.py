"""A walk round the grid every minute. No model is involved, so a quiet patrol costs nothing.

It runs inside the supervisor, so only one process ever acts on panes or on who
leads. What it finds goes to the run's own `patrol/` folder. The orch gets a
message only when a worker had to be restarted.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import capacity
import claims
import handover
import news
import panes
import policy
import supervisor
from store import LIVE, Run, digest, write_atomic

EVERY = 60
HUNG = 600              # a busy pane this silent with no tool running. Real turns stay under 150s between entries
SECOND = 300            # after being interrupted and told to go on
LEAD_TOOL = 900         # the lead may not sit in one tool call longer than this; workers have deadlines instead
PROMPT_LIMIT = 900      # a lead stuck at a permission prompt is replaced after this, with the prompt unanswered
UNSTARTED = 300
ASK_AGAIN = 600         # between requests to the orch about a strained machine
CALM = 2                # quiet patrols before paused work comes back
ROOM_LIMIT = 2 * 3600   # paused this long for lack of room, the orch is asked again
LEFT_BEHIND = 180
KEEP_DAYS = 7
KEEP_HANGS = 20

README = """# Patrol

A script walks round this run every minute and writes what it saw here. It uses no model.

- `now.json`: the latest patrol
- `YYYY-MM-DD.jsonl`: one line per patrol, kept for 7 days
- `hangs/`: the screen and facts for each pane that was acted on, last 20 kept

In a line: `quiet` is seconds since the pane's last sign of work, `tool` says whether a command was running,
`owed` lists tasks waiting for the orch, and `did` is what the patrol changed.
"""


# -- what a pane is doing ---------------------------------------------------
def entries(path: Path):
    """The latest entries of a session file, oldest first."""
    with open(path, "rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(0, handle.tell() - 400_000))
        lines = handle.read().decode("utf-8", "replace").splitlines()
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            yield entry


def tool_open(path: Path) -> bool:
    """Whether the session's last turn is waiting for a tool to answer."""
    waiting: set[str] = set()
    for entry in entries(path):
        payload = entry.get("payload")
        if isinstance(payload, dict):  # Codex
            kind = str(payload.get("type"))
            if kind.endswith("_call_output"):
                waiting.discard(payload.get("call_id"))
            elif kind.endswith("_call") and payload.get("call_id"):
                waiting.add(payload["call_id"])
            elif kind in ("task_started", "task_complete", "turn_aborted"):
                waiting.clear()
            continue
        content = (entry.get("message") or {}).get("content")
        if entry.get("type") == "user" and isinstance(content, str):
            waiting.clear()  # A new prompt: whatever was open was interrupted.
        for block in content if isinstance(content, list) else []:
            if block.get("type") == "tool_use":
                waiting.add(block.get("id"))
            elif block.get("type") == "tool_result":
                waiting.discard(block.get("tool_use_id"))
    return bool(waiting)


def turn_ended(pane: dict) -> bool:
    """Whether the session's last turn ended normally and no other has begun.

    The session file says so, not a flag set at the stop: background work that finishes starts a turn of its
    own, without a user's prompt, and a hang in that turn must still be seen.
    """
    path, ended = session_file(pane), False
    try:
        for entry in entries(path) if path else ():
            payload = entry.get("payload")
            if isinstance(payload, dict):  # Codex
                if payload.get("type") in ("task_started", "task_complete", "turn_aborted", "user_message"):
                    ended = payload["type"] == "task_complete"
            elif entry.get("type") in ("user", "assistant") and not entry.get("isSidechain"):
                ended = entry["type"] == "assistant" and (entry.get("message") or {}).get("stop_reason") == "end_turn"
    except OSError:
        return False
    return ended


def session_file(pane: dict) -> Path | None:
    if pane["agent"] == "codex":
        return panes.codex_file(pane["session"]) if pane["session"] else None
    return Path(pane["transcript"]) if pane["transcript"] else None


def examine(pane: dict, now: float) -> tuple[float, bool]:
    """(seconds since the last sign of work, whether a tool is running)."""
    path = session_file(pane)
    try:
        return now - max(pane["seen"], path.stat().st_mtime), tool_open(path)
    except (OSError, AttributeError):
        return now - pane["seen"], False


def judge(leads: bool, status: str, quiet: float, tool: bool, unread: float, interrupted: bool = False) -> str:
    """'' when all is well, else what is wrong. `unread` is the age of the lead's oldest unread message."""
    if status == "busy":
        if tool and not leads:
            return ""  # Its deadline covers a long command.
        return "hung" if quiet >= (SECOND if interrupted else LEAD_TOOL if tool else HUNG) else ""
    if leads and status == "idle" and unread >= HUNG:
        return "deaf"
    if leads and status == "attention" and quiet >= PROMPT_LIMIT:
        return "blocked"
    if leads and status == "starting" and quiet >= UNSTARTED:
        return "unstarted"
    return ""


# -- the walk ---------------------------------------------------------------
def walk(watch) -> None:
    run, now = watch.run, watch.now
    if now - run.get("patrolled", 0) < EVERY:
        return
    run.set("patrolled", now)
    before, after, did, table = run.get("suspects", {}), {}, [], []
    # An offer still counts as unread. A lead that never records arrival can be deaf.
    oldest = run.row("SELECT min(created) AS at FROM messages WHERE dest='orch' AND delivered IS NULL")["at"]
    for pane in run.panes():
        quiet, tool = examine(pane, now)
        name, leads = pane["name"], pane["name"] == run.get("orch")
        table.append({"pane": name, "task": pane["task"], "state": pane["status"], "quiet": int(quiet), "tool": tool,
                      "tokens": pane["tokens"]})
        if pane["role"] == "orch" and not leads or not pane["pane_id"]:
            continue  # Handovers have their own limits.
        old = before.get(name) or {}
        poked = old.get("poked")
        if poked and now - quiet > poked + 30:
            old, poked = {}, None  # It went on working after being interrupted.
        waiting = now - oldest if leads and oldest and not run.get("rotation") else 0
        task = run.task(pane["task"]) if pane["task"] else None
        stated = bool(task and task["status"] == "running" and task["pane"] == name and task["waiting"]
                      and now < (task["due"] or 0))  # Its contract rings it when the wait runs out.
        status = pane["status"]
        if status == "busy" and not tool and turn_ended(pane):
            status = "idle"  # Only background work is left, and keys would interrupt nothing but that.
        found = "" if stated else judge(leads, status, quiet, tool, waiting, bool(poked))
        if not found:
            if poked:
                after[name] = old
            continue
        times = old.get("times", 0) + 1 if old.get("found") == found else 1
        after[name] = {**old, "found": found, "times": times}
        if times < 2:  # One look proves nothing.
            continue
        action = act(watch, pane, leads, found, quiet, bool(poked))
        if action:
            did.append(f"{name}: {action}")
            run.log("patrol", did[-1])
            after[name] = {"poked": now} if action.startswith("interrupted") else {}
    run.set("suspects", after)
    did += [*panes.tidy_windows(run), *relieve(watch), *bring_back(watch), *sweep(watch)]
    record(run, now, table, did)


def act(watch, pane: dict, leads: bool, found: str, quiet: float, poked: bool) -> str:
    run, name, minutes = watch.run, pane["name"], int(quiet // 60)
    lines = panes.capture(pane["pane_id"], colours=True)
    box = panes.composer(lines)
    if panes.watched(run) and (found == "blocked" or box and not box.startswith(panes.BELL)):
        return ""  # Somebody is there.
    if found == "unstarted" and panes.trust_folder(lines) is not None:
        return ""  # The orch or the user has been asked to answer. Another pane would ask the same.
    if found == "hung" and box is None:
        run.set_pane(name, status="attention", detail="it is showing a dialog", seen=watch.now)
        run.need(name, f"{name} is showing a dialog. Tell the agent you talk to to look and say what it asks. "
                       "To see it yourself: cortex orch attach")
        if not leads:
            watch.tell(f"{name} (T{pane['task']}) is showing a dialog. Look with `orch look T{pane['task']}`.")
        return "is showing a dialog, so the user was asked"
    where = evidence(run, pane, lines, {"found": found, "quiet_seconds": int(quiet), "interrupted_before": poked})
    if found == "hung" and not poked:
        panes.tmux("send-keys", "-t", pane["pane_id"], "Escape")
        time.sleep(0.5)
        news.ring_pane(run, pane, f"{panes.BELL} Your turn went silent for {minutes} minutes and was interrupted. "
                                    "Check what is done, then continue where you left off.")
        run.set_pane(name, seen=watch.now)
        return f"interrupted after {minutes} silent minutes and told to go on"
    if leads:
        why = {"hung": "the previous orch stopped responding", "deaf": "the previous orch no longer read its messages",
               "blocked": f"the previous orch was stuck at a prompt nobody answered ({pane['detail'][:150]}). Do not try that "
                          "again: find another way or use `orch ask`",
               "unstarted": "the previous orch never started"}[found]
        handover.replace(watch, why)
        return f"replaced as orch ({found})"
    watch.save_screen(pane)
    watch.close(pane, "dead")
    task = run.task(pane["task"]) if pane["task"] else None
    if task and task["status"] == "running" and task["pane"] == name:
        watch.requeue(task, pane, "it hung")
        watch.tell(f"Patrol restarted T{task['num']}: {name} hung, and interrupting it did not help. Evidence: {where}. "
                   "Nothing is needed from you unless it happens again.")
    return "restarted, because interrupting it did not help"


# -- not crushing the machine ------------------------------------------------
def lanes(watch) -> list[dict]:
    """Every running worker, with what it used since the last patrol and what pausing it would mean."""
    run, now, pids = watch.run, watch.now, panes.pane_pids(watch.run)
    live = [pane for pane in run.panes("worker") if pane["pane_id"] in pids and pane["status"] in ("busy", "idle")]
    work = capacity.tree_work([pids[pane["pane_id"]] for pane in live])
    before, costs = run.get("work", {}), (run.get("capacity") or {}).get("panes", {})
    run.set("work", {pane["name"]: [*work[pids[pane["pane_id"]]], now] for pane in live})
    waited_for = {dep for task in run.tasks("queued") for dep in json.loads(task["deps"])}
    waited_for |= {row["task"] for wish in claims.rows(run, False) for row in claims.in_the_way(run, wish["task"], [wish["name"]])}
    found = []
    for pane in live:
        task = run.task(pane["task"])
        if not task or task["status"] != "running" or task["pane"] != pane["name"] or task["parking"]:
            continue
        seconds, moved = work[pids[pane["pane_id"]]]
        old = before.get(pane["name"]) or [seconds, moved, now - 1]
        span = max(1.0, now - old[2])
        found.append({"num": task["num"], "pane": pane, "tool": examine(pane, now)[1], "needed": task["num"] in waited_for,
                      "cpu": max(0.0, seconds - old[0]) / span * 100, "io": max(0, moved - old[1]) / span / capacity.MB,
                      "memory": costs.get(pane["name"], 0) / capacity.MB, "progress": task["progress"] or "no word yet"})
    return found


def relieve(watch) -> list[str]:
    """Too much is running. The orch chooses what to pause; only a real danger to memory is not left to it."""
    run, now = watch.run, watch.now
    found = lanes(watch)
    state, room = run.get("strain") or {}, run.get("capacity") or {}
    reserve = run.config["memory"]["reserve_mb"] * capacity.MB
    danger = bool(room) and room["free"] < reserve / 3 or now < run.get("oom_until", 0)
    if not danger and (state.get("level") != "strained" or now - state["since"] < EVERY):
        run.set("strain_told", None)
        return []
    parking = [task for task in run.tasks("running") if task["parking"]]
    if parking or len(found) < 2:
        return []  # One at a time: see what each pause gives back. And the last lane always goes on.
    kind = "memory" if danger else state["kind"]
    order = policy.park_order(found, kind)
    told = run.get("strain_told") or {}
    # Danger to memory is news even to an orch that already knows the disk is busy.
    if not told or danger and not told["danger"] or now - told["at"] >= ASK_AGAIN:
        run.set("strain_told", {"at": now, "danger": danger})
        watch.tell(strain_words(watch, order, kind, danger))
        return [f"asked the orch what to park: {policy.KINDS[kind]} is short"]
    if danger and now - told["at"] >= EVERY:
        lane = order[0]
        old = digest(run.task_dir(lane["num"]) / "handoff.md")
        supervisor.park(run, run.task(lane["num"]), "the machine is almost out of memory",
                        {"wake": None, "wake_on": None, "wake_room": now})
        supervisor.set_aside(run, lane["num"], old)
        watch.tell(f"Memory was about to run out, so T{lane['num']} is being parked. It writes a handoff, keeps its session and its "
                   "files, and comes back by itself when there is room. Nothing is needed from you.")
        return [f"T{lane['num']}: parked, because memory was about to run out"]
    return []


def strain_words(watch, order: list[dict], kind: str, danger: bool) -> str:
    run, lines = watch.run, []
    for lane in order[:4]:
        task = run.task(lane["num"])
        warm = int((supervisor.warm_until(run, {**task, "session": lane["pane"]["session"]}) - watch.now) // 60)
        lines.append(f"- T{lane['num']}: processor {lane['cpu']:.0f}%, disk {lane['io']:.1f} MB/s, memory {lane['memory']:.0f} MB, "
                     f"{lane['pane']['tokens'] // 1000}k context, " + (f"cheap to reopen for {warm}m" if warm > 0 else "costly to reopen")
                     + (", a command is running" if lane["tool"] else ", at a safe point") + (", other work waits for it" if lane["needed"] else "")
                     + f". {lane['progress'][:80]}")
    after = ("If nothing changes within a minute, the first one is parked for you." if danger else
             "Slow is not broken: if they finish soon, leave them. Nothing new starts meanwhile.")
    return (f"The machine is short of {policy.KINDS[kind]} ({supervisor.strain_text(run)}). Best to pause first:\n" + "\n".join(lines)
            + f"\nTo pause one: `orch park T{order[0]['num']} \"why\" --until room`. It hands off, closes, and comes back by itself. {after}")


def bring_back(watch) -> list[str]:
    """Paused work returns when the machine is calm: one lane a patrol, the one whose cache runs out soonest first."""
    run, now = watch.run, watch.now
    waiting = [task for task in run.tasks("parked") if task["wake_room"]]
    level = (run.get("strain") or {}).get("level", "easy")
    calm = run.get("calm", 0) + 1 if level == "easy" and now >= run.get("oom_until", 0) else 0
    run.set("calm", calm)
    if not waiting:
        return []
    slots = (run.get("capacity") or {}).get("slots", 1)
    empty = not run.tasks("running") and not run.ready()  # Then nothing of ours is the cause, and waiting helps nobody.
    if slots >= 1 and (calm >= CALM and not any(task["parking"] for task in run.ready()) or empty):
        task = min(waiting, key=lambda task: (supervisor.warm_until(run, task) < now, supervisor.warm_until(run, task)))
        woke = supervisor.wake(run, task)
        return [f"T{task['num']}: woken, there is room again"] if woke else []
    late = [task for task in waiting if now - task["wake_room"] > ROOM_LIMIT]
    for task in late:
        run.set_task(task["num"], wake_room=now)
        watch.tell(f"T{task['num']} has been parked for {ROOM_LIMIT // 3600} hours because the machine never had room. Its handoff is in "
                   f"{run.task_dir(task['num'])}. Let something finish first, wake it now with `orch wake T{task['num']}`, or cancel it.")
    return [f"T{task['num']}: still no room, so the orch was asked" for task in late]


# -- nothing forgotten --------------------------------------------------------
def sweep(watch) -> list[str]:
    """Find work, panes and processes that nobody is responsible for any more."""
    run, now, did = watch.run, watch.now, []
    for task in run.tasks("running"):
        pane = run.pane(task["pane"])
        if (not pane or pane["status"] not in LIVE) and now - task["changed"] > LEFT_BEHIND:
            supervisor.lost_worker(run, task["num"], task["pane"], "gone", now)
            did.append(f"T{task['num']}: {run.task(task['num'])['status']}, because its pane was gone")
    for task in run.tasks("parked"):
        why = supervisor.stranded(run, task)
        if why and run.get(f"stranded.{task['num']}") != why:
            run.set(f"stranded.{task['num']}", why)
            watch.tell(f"{why}. Wake it, park it again with --until, or cancel it.")
            did.append(f"T{task['num']}: parked with nothing to wake it, so the orch was asked")
    late = dict(claims.overdue(run, now))
    for key in late.keys() - set(run.get("claims_told", [])):
        watch.tell(late[key])
        did.append("a claim has kept someone waiting, so the orch was asked")
    run.set("claims_told", sorted(late))
    _, out = panes.tmux("list-panes", "-s", "-t", f"={run.config['session']}", "-F", "#{pane_id} #{pane_start_command}")
    known = {pane["pane_id"] for pane in run.panes()}
    for line in out.splitlines():
        ident, _, command = line.partition(" ")
        if ident not in known and str(run.dir / "panes") in command:
            panes.kill(ident)
            did.append(f"closed {ident}, a pane that no longer belonged to any work")
    names = {pane["name"] for pane in run.panes()}
    closed = {pane["name"] for pane in run.rows("SELECT name, seen FROM panes") if pane["name"] not in names and now - pane["seen"] > LEFT_BEHIND}
    for name, pids in capacity.left_behind(str(run.dir), closed - set(run.get("left_told", []))).items():
        run.set("left_told", [*run.get("left_told", []), name])
        size = sum(capacity.tree_bytes([pid])[pid] for pid in pids) // capacity.MB
        watch.tell(f"{name} has closed, but {len(pids)} processes it started still run ({size} MB): {', '.join(map(str, sorted(pids)[:12]))}. "
                   "If nothing needs them, such as a server the goal asks for, stop them.")
        did.append(f"{name}: left {len(pids)} processes running, so the orch was asked")
    return did


# -- what it writes ---------------------------------------------------------
def evidence(run: Run, pane: dict, lines: list[str], facts: dict) -> Path:
    folder = run.dir / "patrol" / "hangs" / f"{time.strftime('%m%d-%H%M%S')}-{pane['name']}"
    write_atomic(folder / "screen.txt", "\n".join(panes.ANSI.sub("", line) for line in lines) + "\n", flush=False)
    write_atomic(folder / "facts.json", json.dumps({**facts, "task": pane["task"], "session": pane["session"],
                                                    "transcript": pane["transcript"], "tokens": pane["tokens"]}, indent=2) + "\n", flush=False)
    for old in sorted(folder.parent.iterdir())[:-KEEP_HANGS]:
        for path in old.iterdir():
            path.unlink()
        old.rmdir()
    return folder


def record(run: Run, now: float, table: list[dict], did: list[str]) -> None:
    folder = run.dir / "patrol"
    pools: dict[str, int] = {}
    for task in run.tasks("running"):
        pools[task["pool"]] = pools.get(task["pool"], 0) + 1
    found = run.get("capacity") or {}
    usage = {agent: policy.live_percent((run.get(f"usage.{agent}") or {}).get("five_hour"), now)
             for agent in sorted({pool["agent"] for pool in run.config["pools"].values()})}
    line = {
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now)), "lead": run.get("orch"), "term": run.get("term", 0),
        "handover": "proving" if run.get("proving") else "rotating" if run.get("rotation") else None,
        "running": pools, "queued": len(run.tasks("queued")), "holds": run.get("holds", []), "usage_5h": usage,
        "pressure": (run.get("strain") or {}).get("pressure"), "strain": (run.get("strain") or {}).get("level"),
        "parked": [f"T{task['num']}" for task in run.tasks("parked")], "claims": claims.table(run),
        "free_mb": found["free"] >> 20 if found else None, "room": found.get("slots"), "unread": run.unread("orch"),
        "owed": [f"T{task['num']}" for task in run.tasks() if run.owner(task)[0] == "orch"], "panes": table, "did": did,
    }
    if not (folder / "README.md").exists():
        write_atomic(folder / "README.md", README, flush=False)
    write_atomic(folder / "now.json", json.dumps(line, indent=2) + "\n", flush=False)
    today = folder / f"{time.strftime('%Y-%m-%d', time.localtime(now))}.jsonl"
    fresh = not today.exists()
    with open(today, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, separators=(",", ":")) + "\n")
    if fresh:
        for old in sorted(folder.glob("*.jsonl"))[:-KEEP_DAYS]:
            old.unlink()
    if did:
        run.set("patrol_did", [*run.get("patrol_did", []), *did][-5:])
