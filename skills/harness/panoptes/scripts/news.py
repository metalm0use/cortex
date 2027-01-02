"""A lead's wake is an offer until its session records what it heard."""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

import panes
import patrol
import refusal
from store import LIVE, Run, quoted, write_atomic

LIMIT = 6000
BOARD_LIMIT = 1500
MESSAGE_LIMIT = 2000
IDLE_LIMIT = 60
FALLBACK_DELAYS = (60, 120, 300)
OFFER = "news.offer"
RETRY = "news.retry"
BOARD = "news.board"
PASTE = "news.paste"
DIALOG = "news.dialog"  # Since when a dialog keeps mail from the lead.
DIALOG_TIME = 60
ENTER = "codex.enter."  # + a pane's name: the engine pressed Enter there, or was about to, and nothing has shown what came of it.


def before_enter(run: Run, pane: dict) -> dict:
    """For `panes.ring`: in a Codex lead a turn the engine started must never pass for the user typing."""
    if pane["agent"] != "codex" or pane["role"] != "orch":
        return {}

    def mark() -> None:
        with run.tx(durable=True):
            run.set(ENTER + pane["name"], {"session": pane["session"], "at": time.time()})

    return {"before": mark}


def entered(run: Run, pane: dict, outcome: str) -> None:
    """The line has left the box, so the wake worked. Anything else is for `watch_codex_turn` to find out."""
    if outcome == "rang" and before_enter(run, pane):
        run.set(ENTER + pane["name"], None)


def ring_pane(run: Run, pane: dict, text: str) -> str:
    outcome = panes.ring(pane["pane_id"], text, **before_enter(run, pane))
    entered(run, pane, outcome)
    return outcome


def attached(count: int) -> str:
    """The line for a Claude pane, whose prompt hook puts the mail under it. It asks for a fetch only for what did not come."""
    return f"{panes.BELL} {count} new message(s), attached to this line. If fewer than {count} show below it: orch inbox"


def reader(pane: dict) -> list:
    return [pane["name"], pane["session"]]


def board_lines(run: Run) -> dict[str, str]:
    """Only facts that change when someone or something acts."""
    lines = {}
    for task in run.tasks():
        num = task["num"]
        owner, move, _due = run.owner(task)
        status = refusal.label(task["status"], run.get(f"declined.{num}"), run.get(f"refused.{num}"))
        details = [f"T{num} {status} · {task['title']}", f"next: {owner}, {move}"]
        if task["status"] == "running" and task["progress"]:
            details.append(task["progress"])
        lines[f"T{num}"] = " · ".join(" ".join(part.split())[:100] for part in details)[:350]
    for pane in run.panes():
        if pane["status"] in ("attention", "stalled", "failed"):
            lines[f"pane:{pane['name']}"] = f"{pane['name']} {pane['status']} · {pane['detail']}"[:350]
    for key, need in run.get("needs", {}).items():
        lines[f"need:{key}"] = f"Needs you ({key}): {need}"[:350]
    return {key: " ".join(line.split()) for key, line in lines.items()}


def remember_board(run: Run, pane: dict | None) -> None:
    """The lead explicitly looked. A receipt for an older view cannot wind this back."""
    if pane and pane["name"] == run.get("orch"):
        run.set(BOARD, {"reader": reader(pane), "lines": board_lines(run), "version": uuid.uuid4().hex})


def board_changes(run: Run, pane: dict) -> tuple[str, dict]:
    saved = run.get(BOARD) or {}
    old = saved["lines"] if saved.get("reader") == reader(pane) else {}
    current = board_lines(run)
    seen = dict(old)
    parts = ["Board changes"]
    used = len(parts[0])
    for key in dict.fromkeys([*old, *current]):
        if old.get(key) == current.get(key):
            continue
        line = "- " + (current[key] if key in current else f"No longer on the board: {old[key]}")
        if used + len(line) + 1 > BOARD_LIMIT:
            break
        parts.append(line)
        used += len(line) + 1
        if key in current:
            seen[key] = current[key]
        else:
            del seen[key]
    return ("\n".join(parts) if len(parts) > 1 else ""), {
        "reader": reader(pane), "lines": seen, "version": saved.get("version"),
    }


def session_mark(pane: dict) -> dict | None:
    path = patrol.session_file(pane)
    if path:
        try:
            with path.open("rb") as handle:
                stat = os.fstat(handle.fileno())
                return {"file": str(path), "inode": [stat.st_dev, stat.st_ino], "offset": stat.st_size}
        except OSError:
            pass
    return None


def receipt(offer: dict, pane: dict) -> bool | None:
    """True on receipt, False while waiting, None if the original tail is gone."""
    path = patrol.session_file(pane)
    if str(path) != offer["file"]:
        return None
    try:
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            if [stat.st_dev, stat.st_ino] != offer["inode"] or stat.st_size < offer["offset"]:
                return None
            token = f"[news {offer['token']}]".encode()
            handle.seek(offer["offset"])
            for line in handle:
                if token in line and line.endswith(b"\n") and received_entry(line, pane["agent"], token):
                    return True
    except OSError:
        return None
    return False


def received_entry(line: bytes, agent: str, token: bytes) -> bool:
    """Accept inbound entries only. Tool output and assistant text can quote the marker."""
    try:
        entry = json.loads(line.decode())
    except (ValueError, UnicodeError):
        return False
    if not isinstance(entry, dict):
        return False
    if agent == "codex":
        payload = entry.get("payload")
        if not isinstance(payload, dict):
            return False
        if payload.get("type") == "user_message":
            text = payload.get("message")
        elif payload.get("type") == "message" and payload.get("role") == "user":
            text = payload.get("content")
        else:
            return False
    elif entry.get("type") == "attachment" and (entry.get("attachment") or {}).get("type") == "hook_additional_context":
        text = entry["attachment"]
    elif entry.get("type") == "user" and entry.get("isMeta"):
        text = (entry.get("message") or {}).get("content")
    else:
        return False
    return token.decode() in json.dumps(text, ensure_ascii=False)


def had(pane: dict, text: str) -> bool:
    """Whether the pane's session file holds this text, however it got there: a hook, the inbox, a refused report."""
    path = patrol.session_file(pane)
    forms = {json.dumps(text, ensure_ascii=plain)[1:-1].encode() for plain in (True, False)}
    try:
        with path.open("rb") as handle:
            return any(form in line for line in handle for form in forms)
    except (OSError, AttributeError):
        return False


def settle(run: Run, ended: str | None = None) -> None:
    """Close a received offer, or leave its mail unread so the next wake can try again."""
    if not run.get(OFFER):
        return
    with run.tx():
        offer = run.get(OFFER)
        if not offer:
            return
        pane = run.pane(run.get("orch"))
        current = pane and pane["status"] in LIVE and reader(pane) == offer["reader"]
        if not current:
            run.set(OFFER, None)
            return
        got = receipt(offer, pane)
        if got:
            run.mark_delivered(offer["ids"])
            snapshot = offer["snapshot"]
            if (run.get(BOARD) or {}).get("version") == snapshot["version"]:
                run.set(BOARD, snapshot)
            run.set(RETRY, None)
            if (run.get(PASTE) or {}).get("token") == offer["token"]:
                run.set(PASTE, None)
        elif got is None or ended == pane["name"] or idle_offer_expired(offer, pane):
            retry = retry_for(run, pane)
            run.set(RETRY, {**retry, "reader": reader(pane), "losses": retry.get("losses", 0) + 1})
        else:
            return
        run.set(OFFER, None)
        run.keep()


def idle_offer_expired(offer: dict, pane: dict) -> bool:
    # A stop hook can die after committing the offer and leave the pane marked busy.
    return time.time() - offer["at"] >= IDLE_LIMIT and (pane["status"] == "idle" or patrol.turn_ended(pane))


def retry_for(run: Run, pane: dict) -> dict:
    saved = run.get(RETRY) or {}
    return saved if saved.get("reader") == reader(pane) else {}


def fallback(run: Run, pane: dict) -> bool:
    return retry_for(run, pane).get("losses", 0) >= 2 or session_mark(pane) is None


def fallback_line(run: Run, pane: dict, now: float) -> tuple[str, dict | None]:
    newest = run.row("SELECT max(id) AS id FROM messages WHERE dest='orch' AND delivered IS NULL")["id"]
    if newest is None:
        return "", None
    prior = retry_for(run, pane).get("bell", {})
    index = 0
    if prior and newest <= prior["newest"]:
        index = prior["index"]
        if now - prior["at"] < FALLBACK_DELAYS[index]:
            return "", None
        index = min(index + 1, len(FALLBACK_DELAYS) - 1)
    return f"{panes.BELL} {run.unread('orch')} new message(s). Run: orch inbox", {
        "newest": newest, "at": now, "index": index,
    }


def inbox(run: Run, pane: dict) -> str | None:
    with run.tx():
        if run.mailbox(pane["name"]) == "orch":
            settle(run)
            run.set(RETRY, None)
        return run.collect(pane["name"])


def offer_news(run: Run, pane: dict, prefix: str = "") -> str:
    """Persist the exact batch before handing its text to a hook or a paste."""
    with run.tx():
        if run.mailbox(pane["name"]) != "orch" or run.get(OFFER):
            return ""
        mark = session_mark(pane)
        if not mark or retry_for(run, pane).get("losses", 0) >= 2:
            return ""
        changed, snapshot = board_changes(run, pane)
        parts = list(filter(None, [prefix, changed]))
        ids = []
        token = uuid.uuid4().hex
        marker = f"[news {token}]"
        count = run.unread("orch")
        remaining = f"{count} more unread. Run: orch inbox"
        used = sum(len(part) + 2 for part in parts) + len(marker)
        for message in run.rows(
            "SELECT id, substr(sender,1,120) AS sender, substr(body,1,?) AS body FROM messages "
            "WHERE dest='orch' AND delivered IS NULL ORDER BY id LIMIT ?", MESSAGE_LIMIT + 1, LIMIT
        ):
            head = f"[from {message['sender']}] "
            ident = message["id"]
            body = quoted(message["body"], message["sender"])
            path = None
            if len(head) + max(len(body), len(message["body"])) > MESSAGE_LIMIT:  # Quoting may also shorten it.
                path = run.dir / "news" / f"{ident}.txt"
                tail = f"\n… Full message: {path}"
                body = body[:max(0, MESSAGE_LIMIT - len(head) - len(tail))] + tail
            text = head + body
            reserve = len(remaining) + 2 if len(ids) + 1 < count else 0
            if used + len(text) + 2 + reserve > LIMIT:
                break
            if path:
                write_atomic(path, quoted(run.row("SELECT body FROM messages WHERE id=?", ident)["body"], message["sender"]), flush=True)
            parts.append(text)
            ids.append(ident)
            used += len(text) + 2
        if not changed and not ids:
            return ""
        if count > len(ids):
            parts.append(f"{count - len(ids)} more unread. Run: orch inbox")
        parts.append(marker)
        run.set(OFFER, {**mark, "token": token, "reader": reader(pane), "ids": ids,
                        "snapshot": snapshot, "at": time.time()})
        run.keep()
        return "\n\n".join(parts)


def dialog_gone(run: Run) -> None:
    if since := run.get(DIALOG):
        run.set(DIALOG, None)
        run.met(since["pane"])


def unreachable(run: Run, pane: dict, result: str, now: float) -> None:
    """A dialog keeps every message from the lead. The user hears of it after a minute; patrol replaces it only later."""
    since = run.get(DIALOG) or {}
    if result != "dialog":
        if since.get("pane") == pane["name"]:
            dialog_gone(run)
    elif since.get("pane") != pane["name"]:
        run.set(DIALOG, {"pane": pane["name"], "at": now})
    elif now - since["at"] >= DIALOG_TIME:
        run.need(pane["name"], f"{pane['name']} leads this run and is showing a dialog, so no message reaches it. Tell the agent you "
                               "talk to to look and say what it asks. To see it yourself: cortex orch attach. If nobody does, a "
                               "new lead takes over after about ten minutes.")


def ring(run: Run, pane: dict, now: float) -> None:
    """One lead bell, or another Enter for a paste still in the box."""
    name = pane["name"]
    with run.tx():
        if run.mailbox(name) != "orch":
            return
        pane = run.pane(name)
        count = run.unread("orch")
        if not count or pane["status"] not in ("idle", "busy"):
            return
        codex = pane["agent"] == "codex"
        pending = run.get(OFFER)
        saved = run.get(PASTE) or {}
        previous = saved["box"] if codex and saved.get("reader") == reader(pane) else None
        if pending and not previous:
            return
        bell = None
        paste = False
        if previous:
            line, paste = "", True
        elif fallback(run, pane):
            line, bell = fallback_line(run, pane, now)
        elif codex:
            line = offer_news(run, pane, f"{panes.BELL} News")
            paste = bool(line)
            if not paste and fallback(run, pane):
                line, bell = fallback_line(run, pane, now)
        else:
            line = attached(count)
        if not line and not previous:
            return
        run.set_pane(name, rang=now)
        pending = run.get(OFFER) if paste else None
    if paste:
        result, stuck = panes.ring_paste(pane["pane_id"], line, previous, **before_enter(run, pane))
    else:
        result, stuck = panes.ring(pane["pane_id"], line, **before_enter(run, pane)), None
    with run.tx():
        entered(run, pane, result)
        current = run.pane(name)
        if run.mailbox(name) != "orch" or reader(current) != reader(pane):
            return
        if stuck:
            token = pending["token"] if pending else saved.get("token")
            run.set(PASTE, {"reader": reader(pane), "token": token, "box": stuck})
            run.keep()
        elif previous and result != "dialog":
            run.set(PASTE, None)
        unreachable(run, pane, result, now)
        if result == "rang":
            if bell:
                if run.unread("orch"):
                    retry = retry_for(run, pane)
                    run.set(RETRY, {**retry, "reader": reader(pane), "bell": bell})
                # The fallback has its own timer, which new mail must be able to bypass.
                if current["rang"] == now:
                    run.set_pane(name, rang=0)
            if codex and current["status"] == pane["status"] and current["seen"] == pane["seen"]:
                # A fast notify can finish the turn while tmux is still checking the screen.
                run.set_pane(name, status="busy", seen=now)
        elif paste and result in ("occupied", "empty", "dialog") and not (previous and result == "dialog"):
            if pending and run.get(OFFER) == pending:
                run.set(OFFER, None)
            if result == "empty" and current["rang"] == now:
                run.set_pane(name, rang=0)
