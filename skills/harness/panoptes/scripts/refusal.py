"""A provider that declines a request by policy. Not a stall: asking again is refused again.

Seen on 26 Dec 2026. Codex ends the turn with `task_complete` and `codex_error_info: cyber_policy`. The API of Claude
ends it with `stop_reason: refusal` and a category; Claude Code then tries once more, moves the whole session to an
older model, and if that declines too ends with StopFailure `invalid_request`. While the declined turn is in a
session's history, later requests are refused as well, so whoever continues starts fresh.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

import held
import patrol
import supervisor
from store import LIVE, Run, digest, write_atomic

FLAGGED = re.compile(r"safeguards flagged this message")


def last(pane: dict, said: str = "") -> dict | None:
    """The refusal that ended the pane's last turn: {category, said}. None when it ended any other way.

    `said` is the CLI's own last message, for a session file that is not written yet.
    """
    found = told = None
    if pane["agent"] == "claude" and FLAGGED.search(said):
        category = re.search(r"Details: `\[(\w+)\]`", said)
        told = {"category": category[1] if category else "", "said": said}
    path = patrol.session_file(pane)
    try:
        for entry in patrol.entries(path) if path else ():
            now = codex(entry) if pane["agent"] == "codex" else claude(entry)
            found = found if now is None else now or None
    except OSError:
        pass
    return found or told  # The file may still end with the turn before.


def codex(entry: dict) -> dict | None:
    """The refusal in this record, {} for a record that ends or replaces an earlier one, None for any other."""
    payload = entry.get("payload")
    if not isinstance(payload, dict) or payload.get("type") not in ("task_started", "task_complete", "turn_aborted"):
        return None
    error = payload.get("error")
    code = str(error.get("codex_error_info") or "") if isinstance(error, dict) else ""
    return {"category": code.removesuffix("_policy"), "said": str(error.get("message") or "")} if code.endswith("_policy") else {}


def claude(entry: dict) -> dict | None:
    message = entry.get("message")
    if entry.get("isSidechain") or entry.get("isMeta") or not isinstance(message, dict):
        return None
    if entry.get("type") == "user":
        return {}
    if entry.get("type") != "assistant" or not message.get("stop_reason"):
        return None
    if message["stop_reason"] != "refusal":
        return {}
    details = message.get("stop_details") if isinstance(message.get("stop_details"), dict) else {}
    blocks = message.get("content") if isinstance(message.get("content"), list) else []
    words = " ".join(str(block.get("text") or "") for block in blocks if isinstance(block, dict))
    return {"category": str(details.get("category") or ""), "said": words if FLAGGED.search(words) else str(details.get("explanation") or words)}


def name(found: dict) -> str:
    return f"refused by policy ({found['category'] or 'no category given'})"


def stopped(run: Run, num: int) -> dict | None:
    return run.get(f"declined.{num}") or run.get(f"refused.{num}")


def stops(get, num: int) -> list[dict]:
    """Every time the task was declined or refused: those it was moved on from, then the one that holds it now.

    `get` reads the run's state. `declined.N` and `refused.N` say only what is true now, so a moved task has neither.
    """
    held_now = [{"outcome": outcome, **found} for outcome in ("declined", "refused") if (found := get(f"{outcome}.{num}"))]
    return [*(get(f"stops.{num}") or []), *held_now]


def barred(run: Run, num: int) -> set[str]:
    """The pools that declined or were refused this task, so that nothing gives it to them again."""
    return {stop["pool"] for stop in stops(run.get, num) if stop.get("pool")}


def move_on(run: Run, num: int, pool: str) -> None:
    """Keep the present stop as history, with where the task goes, so nothing takes it for the present state again."""
    *past, now = stops(run.get, num)
    now.update(to=pool, moved=time.time(), fallback=run.get(f"moved_task.{num}"))
    run.set(f"stops.{num}", [*past, now])
    for key in ("declined", "refused", "moved_task", "report"):
        run.set(f"{key}.{num}", None)
    report = run.task_dir(num) / "report.md"
    if report.is_file():  # The next worker writes its own.
        report.replace(report.with_name(f"report-{now['outcome']}-{len(past) + 1}.md"))


def ways_on(num: int) -> str:
    return (f"Keep the brief as filed: do not reword it to get past this. If the stop may be right, or it is unclear whose "
            f"code this is, ask the user. Otherwise give it to another pool with `orch move T{num} --pool NAME`, or close it with `orch cancel T{num}`.")


def label(status: str, declined: dict | None, refused: dict | None) -> str:
    return ("declined" if declined else "refused") if status == "blocked" and (declined or refused) else status


def model_of(run: Run, task: dict, pane: dict) -> str:
    return (task["ran_model"] or pane["model"] or
            run.config["pools"].get(task["pool"], {}).get("model") or pane["agent"])


def stop_task(run: Run, task: dict, pane: dict, outcome: str, summary: str, reason: str, **extra) -> None:
    """Keep the reason and drop the session before the pane is reaped."""
    num, now = task["num"], time.time()
    run.set(f"{outcome}.{num}", {"agent": pane["agent"], "pool": task["pool"], "model": model_of(run, task, pane),
                                "pane": pane["name"], "at": now, "reason": reason, **extra})
    run.set_task(num, status="blocked", summary=summary, session=None, session_tokens=0, waiting=None, parking=None)
    run.mail_done(f"T{num}")
    held.end(run, num)
    run.set_pane(pane["name"], retry_at=None)
    run.log(outcome, f"T{num}: {summary}")


def declined(run: Run, task: dict, pane: dict, reason: str) -> None:
    """Tell the lead what the worker declined, or let its debate report it."""
    num = task["num"]
    summary = f"{model_of(run, task, pane)} declined: {reason}"
    stop_task(run, task, pane, "declined", summary, reason)
    if task["kind"] == "work":
        run.send("orch", pane["name"], f"T{num} {summary}\nReport: {run.task_dir(num) / 'report.md'}\n"
                 f"{ways_on(num)}")


def ended(run: Run, pane: dict, found: dict) -> None:
    """Close the pane's task as blocked and tell the lead, or ask the user when it was the lead itself. No retry."""
    agent, why, said = pane["agent"], name(found), " ".join(found["said"].split())[:700]
    with run.tx(durable=True):
        pane = run.pane(pane["name"])
        if not pane or pane["status"] not in LIVE or pane["status"] == "retiring":
            return
        task = run.task(pane["task"]) if pane["task"] else None
        if pane["role"] == "orch" or not task or task["status"] != "running" or task["pane"] != pane["name"]:
            run.set_pane(pane["name"], status="attention", detail=why, retry_at=None, seen=time.time())
            run.need(pane["name"], f"{pane['name']} was {why}, so it stopped. Tell the agent you talk to what you want done. {agent} said: {said}")
            run.log("refused", f"{pane['name']}: {why}")
            return
        num = task["num"]
        summary = f"{agent} {why}. The work is not finished."
        folder = run.task_dir(num)
        supervisor.keep_unfiled(run, num)
        if not run.get(f"report.{num}"):  # A report of an earlier round stays what it is.
            write_atomic(folder / "report.md", f"{summary}\n\nWhat {agent} said: {said}\n\nWritten by the engine; the worker filed nothing. "
                                               f"What it had made so far is in {folder}, if anything.\n")
            run.set(f"report.{num}", digest(folder / "report.md"))
        stop_task(run, task, pane, "refused", summary, said or why, category=found["category"])
        run.set_pane(pane["name"], status="idle", detail=why, seen=time.time())
        if task["kind"] != "work":
            return  # The debate it belongs to tells the lead.
        run.send("orch", "supervisor",
                 f"T{num} blocked: {agent} {why}. Asking again would be refused again, so nothing is retried. It said: {said}\n"
                 f"{ways_on(num)} Say it in your results, with the link above: only the user can apply for wider access.")


def moved(run: Run, pane: dict) -> str:
    """Once per move: what to say when Claude Code took this session to an older model after a refusal, else ''."""
    path, found = patrol.session_file(pane) if pane["agent"] == "claude" else None, None
    try:
        for entry in patrol.entries(path) if path else ():
            if entry.get("type") == "system" and entry.get("subtype") == "model_refusal_fallback":
                found = entry
    except OSError:
        return ""
    if not found:
        return ""
    before, after, category = str(found.get("originalModel")), str(found.get("fallbackModel")), str(found.get("apiRefusalCategory") or "")
    named = category or "no category given"
    who = f"T{pane['task']}" if pane["task"] else "You"
    said = (f"{who}: {before} declined a request by policy ({named}), so Claude Code went on with the older {after}. "
            + ("Weigh the result as that model's. If the task needed the stronger one, give it to the other provider."
               if pane["task"] else "Rotate at the next clean boundary to lead with the right model again."))
    with run.tx():
        key, mark = f"moved.{pane['name']}", str(found.get("uuid"))
        if run.get(key) == mark:
            return ""
        run.set(key, mark)
        if pane["task"]:
            run.set(f"moved_task.{pane['task']}", {"from": before, "to": after, "category": category, "said": said})
        run.log("refused", f"{pane['name']}: {before} declined ({named}), so Claude Code went on with {after}")
    return said
