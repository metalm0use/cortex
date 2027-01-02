"""Checks and debates: other panes test one piece of work.

A check is one fresh reviewer. A debate goes further: a reviewer attacks, the
author's own session defends, and fresh judges from each vendor rule separately
on what is still disputed. If the judges split, the point stays open until new evidence or the user settles it.
The engine runs the exchange; the orch only starts it and reads the verdict.
"""

from __future__ import annotations

import json
import time

import files
import panes
import testrun
from store import Run, write_atomic

SEVERITIES = ("critical", "major", "minor")
RULINGS = ("upheld", "rejected", "unclear")


def check(kind: str, data) -> str | None:
    """Why a debate result is unusable, or None when it is fine."""
    if not isinstance(data, dict):
        return "the result must be a JSON object"
    key = {"attack": "findings", "defend": "answers", "judge": "rulings"}[kind]
    items = data.get(key)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        return f'the result needs a "{key}" list of objects'
    wanted = {
        "attack": ("id", "severity", "claim", "evidence"),
        "defend": ("id", "position", "reason"),
        "judge": ("id", "ruling", "reason"),
    }[kind]
    for item in items:
        wrong = [name for name in wanted if not isinstance(item.get(name), str) or not item[name].strip()]
        if wrong:
            return f'an entry in "{key}" needs plain, non-empty text for: {", ".join(wrong)}'
    ids = [item["id"] for item in items]
    if len(ids) != len(set(ids)):
        return "ids must be unique"
    allowed = {"attack": ("severity", SEVERITIES), "defend": ("position", ("concede", "rebut")),
               "judge": ("ruling", RULINGS)}[kind]
    for item in items:
        if item[allowed[0]] not in allowed[1]:
            return f'"{allowed[0]}" must be one of: {", ".join(allowed[1])}'
    return None


def check_against(run: Run, task: dict, data: dict) -> str | None:
    """Defender and judges must address every open finding, so none is quietly dropped."""
    problem = check(task["kind"], data)
    if problem or task["kind"] == "attack":
        return problem
    row = run.row("SELECT * FROM debates WHERE id=?", task["debate"])
    if task["kind"] == "defend":
        wanted, given = {item["id"] for item in load(run, row, "attack")["findings"]}, data["answers"]
    else:
        wanted, given = disputed(run, row), data["rulings"]
    if wanted != {item["id"] for item in given}:
        return f"cover exactly these ids: {', '.join(sorted(map(str, wanted)))}"
    return None


def disputed(run: Run, row: dict) -> set:
    return {item["id"] for item in load(run, row, "defend")["answers"] if item["position"] == "rebut"}


def folder(run: Run, row: dict):
    return run.dir / "debates" / f"D{row['id']}" / f"round-{row['round']}"


def load(run: Run, row: dict, stage: str) -> dict:
    return json.loads((folder(run, row) / f"{stage}.json").read_text(encoding="utf-8"))


def open_debate(run: Run, task: dict | None, subject: str, rounds: int, reviewer: str | None = None) -> int:
    """Start a debate, or a single check when rounds is 0."""
    pools, review = run.config["pools"], run.config["review"]
    author = pools[task["pool"]]["agent"] if task else pools[run.config["orch"]["pool"]]["agent"]
    roles = {
        "attack": [reviewer or review[author]],
        "defend": [task["pool"] if task else review["codex"]],
        "judge": run.config["judges"],
    }
    with run.tx():
        cursor = run.db.execute(
            "INSERT INTO debates (task,subject,max_rounds,created) VALUES (?,?,?,?)",
            (task["num"] if task else None, subject, rounds, time.time()),
        )
        ident = int(cursor.lastrowid)
        run.set(f"debate.{ident}.roles", roles)
        if pools[roles["attack"][0]]["agent"] == author:
            run.set(f"debate.{ident}.note", "The reviewer was from the same vendor as the author.")
        queue_stage(run, run.row("SELECT * FROM debates WHERE id=?", ident))
    return ident


def open_pair(run: Run, pair: list[dict], focus: str | None, rounds: int) -> list[int]:
    """Debate two answers to one question, each with the other in hand."""
    opened = []
    with run.tx():
        for task, other in (pair, pair[::-1]):
            rival = [run.task_dir(other["num"]) / "report.md", *run.get(f"files.{other['num']}", [])]
            opened.append(open_debate(run, task, (
                f"{focus or task['title']}\n\nA separate answer to the same question is in these files:\n"
                + "".join(f"- {files.identity(str(path))}\n" for path in rival) +
                "Start where the two differ and find out which is right from the sources. Where they agree, that alone "
                "proves nothing."), rounds))
    return opened


def queue_stage(run: Run, row: dict) -> None:
    stage, place = row["stage"], folder(run, row)
    subject = run.task(row["task"]) if row["task"] else None
    # Nobody is told which model wrote what, so a judge cannot favour its own side.
    lines = [f"Read {run.dir / 'guide' / f'{stage}.md'} for your role in review D{row['id']}, round {max(1, row['round'])}.",
             "", "## Under review", "", row["subject"]]
    if subject:
        base = run.task_dir(subject["num"])
        lines += ["", f"- What was asked: {run.brief_source_path(subject['num'])}", f"- What was delivered: {base / 'report.md'}",
                  f"- Working folder: {subject['cwd']}"]
        lines += [f"- Delivered file: {files.identity(path)}" for path in run.get(f"files.{subject['num']}", [])]
        lines += testrun.for_review(run, subject)
    earlier = {"attack": (), "defend": ("attack",), "judge": ("attack", "defend")}[stage]
    lines += [f"- This round's {name}: {place / f'{name}.json'}" for name in earlier]
    if stage == "judge":
        lines += ["", f"Rule only on these ids: {', '.join(sorted(map(str, disputed(run, row))))}. The rest are settled."]
    if row["round"] > 1:
        previous = folder(run, {**row, "round": row["round"] - 1})
        still = ", ".join(str(item["id"]) for item in run.get(f"debate.{row['id']}", []) if item["ruling"] == "open")
        lines += ["", f"Earlier exchange: {previous}. Argue only what is still open, keeping its ids: {still}."]
    extra = {}
    if stage == "defend" and subject:
        # The author answers in its own session: it knows why it did what it did.
        extra = {key: subject[key] for key in ("session", "session_tokens", "model", "effort")}
    for pool in run.get(f"debate.{row['id']}.roles")[stage]:
        num = run.add_task(f"D{row['id']} {stage}", "\n".join(lines) + "\n", pool,
                           subject["cwd"] if subject else run.config["cwd"], kind=stage, debate=row["id"], **extra)
        if subject and (tools := panes.task_tools(run, subject)):  # To open the same sources, or go on with them.
            run.set(f"tools.{num}", tools)


def advance(run: Run) -> None:
    """Move every open debate on. One broken debate must not hold up the rest of the run."""
    for row in run.rows("SELECT * FROM debates WHERE outcome IS NULL"):
        try:
            step(run, row)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            abandon(run, row["id"], f"its stored results could not be used ({exc})")


def step(run: Run, row: dict) -> None:
    """Take one debate a stage further, once its whole current stage has reported."""
    tasks = run.rows("SELECT * FROM tasks WHERE debate=? AND kind=? AND status!='accepted' ORDER BY num",
                     row["id"], row["stage"])
    lost = [task for task in tasks if task["status"] in ("failed", "blocked", "cancelled")]
    if lost:
        abandon(run, row["id"], f"{row['stage']} ended as {lost[0]['status']}: {lost[0]['summary'] or 'no reason given'}")
        return
    if not tasks or any(task["status"] != "review" for task in tasks):
        return
    with run.tx():
        results = []
        for index, task in enumerate(tasks, 1):
            run.set_task(task["num"], status="accepted")
            results.append(json.loads((run.task_dir(task["num"]) / "result.json").read_text(encoding="utf-8")))
            name = f"judge-{index}" if row["stage"] == "judge" else row["stage"]
            write_atomic(folder(run, row) / f"{name}.json", json.dumps(results[-1], indent=2))
        if row["stage"] == "attack" and not row["max_rounds"]:
            checked(run, row, results[0]["findings"])
        elif row["stage"] == "attack" and not results[0]["findings"]:
            conclude(run, row)  # Nothing (more) to argue about.
        elif row["stage"] == "attack":
            move(run, row, stage="defend")
        elif row["stage"] == "defend" and disputed(run, row):
            move(run, row, stage="judge")
        else:  # Judged, or everything was conceded and no judge is needed.
            rule(run, row, [result["rulings"] for result in results] if row["stage"] == "judge" else [])


def move(run: Run, row: dict, **values) -> None:
    run.update("debates", "id", row["id"], **values)
    queue_stage(run, run.row("SELECT * FROM debates WHERE id=?", row["id"]))


def rule(run: Run, row: dict, judges: list[list[dict]]) -> None:
    answers = {item["id"]: item for item in load(run, row, "defend")["answers"]}
    settled = []
    for finding in load(run, row, "attack")["findings"]:
        answer = answers[finding["id"]]
        views = [item for rulings in judges for item in rulings if item["id"] == finding["id"]]
        said = {item["ruling"] for item in views}
        if answer["position"] == "concede":
            ruling, reason = "upheld", f"the author agrees: {answer['reason']}"
        elif len(said) == 1 and "unclear" not in said:
            ruling, reason = said.pop(), " / ".join(item["reason"] for item in views)
        else:
            ruling = "open"
            reason = "; ".join([f"author: {answer['reason']}"] + [
                f"judge {index}: {item['ruling']}, {item['reason']}" for index, item in enumerate(views, 1)])
        settled.append({**{key: finding[key] for key in ("id", "severity", "claim", "evidence")},
                        "ruling": ruling, "reason": reason})
    # A later round replaces only the open points it argued again.
    again = {item["id"] for item in settled}
    kept = [item for item in run.get(f"debate.{row['id']}", []) if item["ruling"] != "open" or item["id"] not in again]
    run.set(f"debate.{row['id']}", kept + settled)
    if row["round"] < row["max_rounds"] and any(item["ruling"] == "open" for item in kept + settled):
        move(run, row, round=row["round"] + 1, stage="attack")
    else:
        conclude(run, row)


def conclude(run: Run, row: dict) -> None:
    points = run.get(f"debate.{row['id']}", [])
    upheld = [item for item in points if item["ruling"] == "upheld"]
    still = [item for item in points if item["ruling"] == "open"]
    parts = []
    if upheld:
        parts.append("Upheld:\n" + "\n".join(f"- [{item['severity']}] {item['claim']} ({item['reason']})" for item in upheld))
    if still:
        parts.append("Still open:\n" + "\n".join(
            f"- [{item['severity']}] {item['claim']}\n  evidence: {item['evidence']}\n  {item['reason']}" for item in still))
        # Kept by code, so a split cannot vanish if the orch forgets to mention it.
        run.need(f"D{row['id']}", ("The judges split on D{0}. Tell the agent you talk to which way to go, for example: "
                                   "\"D{0}: your answer\". Open: {1} Both sides: {2} (For scripts: cortex orch decide D{0} \"...\")").format(
            row["id"], "; ".join(item["claim"] for item in still), run.dir / "debates" / f"D{row['id']}" / "verdict.md"))
    settle(run, row, "revise" if upheld else "split" if still else "pass", "\n\n".join(parts) or "No finding survived.")


def checked(run: Run, row: dict, findings: list[dict]) -> None:
    lines = [f"- [{item['severity']}] {item['claim']} (evidence: {item['evidence']})" for item in findings]
    settle(run, row, "findings" if findings else "pass", "\n".join(lines) or "The reviewer found nothing wrong.")


def settle(run: Run, row: dict, outcome: str, text: str) -> None:
    run.update("debates", "id", row["id"], outcome=outcome)
    path = run.dir / "debates" / f"D{row['id']}" / "verdict.md"
    note = run.get(f"debate.{row['id']}.note")
    text += f"\n\nNote: {note}" if note else ""
    tested = testrun.on_verdict(run, row["task"]) if row["task"] else ""
    write_atomic(path, f"# D{row['id']}: {outcome}\n\n{text}\n")
    about = f" on T{row['task']}" if row["task"] else ""
    back = f"Send it back with `orch revise T{row['task']} --file {path}`." if row["task"] else "Act on it."
    tie = (f"Look for what would break the tie: a test, a source, a trial. If a wrong choice is cheap to undo, settle it on that and "
           f"record why: orch settle D{row['id']} --pick \"...\" --why \"...\" --undo \"...\". Otherwise it stays with the user, who "
           "has been told. Go on with all other work.")
    advice = {
        "pass": "Accept it if you agree.",
        "revise": back,
        "findings": f"These are one reviewer's claims, so confirm them first. {back}",
        "split": f"The judges did not agree. {tie}",
        "abandoned": "No verdict was reached, so review it yourself or start another.",
    }[outcome]
    if outcome == "revise" and "Still open" in text:
        advice += f" On the open points: {tie}"
    run.send("orch", f"review D{row['id']}", f"Verdict{about}: {outcome}. {advice}{tested}\n{text[:2500]}\nFull text: {path}")
    run.log("debate", f"D{row['id']} {outcome}")


def abandon(run: Run, ident: int, why: str) -> None:
    row = run.row("SELECT * FROM debates WHERE id=? AND outcome IS NULL", ident)
    if row:
        with run.tx():
            for task in run.rows("SELECT * FROM tasks WHERE debate=? AND status IN ('queued','running','review')", ident):
                run.set_task(task["num"], status="cancelled")
            settle(run, row, "abandoned", why)
