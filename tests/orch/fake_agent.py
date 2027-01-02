"""Stands in for an agent CLI: runs the real hooks and reads its prompt box, but does no thinking.

A worker obeys the `DO:` line in its brief. The orch only records what it hears.
Started without --settings it stands in for Codex: no hooks, a session file, and
a notice after each turn.
"""

import fcntl
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

args = sys.argv[1:]
prompt = args[-1]
run = Path(os.environ["CORTEX_ORCH_RUN"])
pane = os.environ["CORTEX_ORCH_PANE"]
codex = "--settings" not in args
if codex:
    settings = None
    if args[0] == "resume" and "--add-dir" in args:
        sys.exit("Error: Cannot confirm --add-dir in the current workspace before resuming.")
    session = args[-2] if args[0] == "resume" else str(uuid.uuid4())
else:
    settings = json.loads(Path(args[args.index("--settings") + 1]).read_text())
    session = args[args.index("--resume") + 1] if "--resume" in args else str(uuid.uuid4())
heard = run / "panes" / pane / "heard.txt"
transcript = Path(os.environ["CODEX_HOME"]) / "sessions" / f"rollout-x-{session}.jsonl" if codex else heard.with_name(f"{session}.jsonl")
transcript.parent.mkdir(parents=True, exist_ok=True)
transcript.touch()


def record(entry):
    with transcript.open("a") as handle:
        handle.write(json.dumps(entry) + "\n")


def loses_news(text):
    return "[news " in text and (run / "lose-news").exists()


def fetch_inbox(text):
    if not text.startswith("[orch]") or "Run: orch inbox" not in text or "[news " in text:
        return text
    if (run / "leave-inbox-unread").exists() and pane.startswith("orch"):
        return text
    mail = shell("orch inbox").stdout
    hear(mail)
    return mail if "Pause T" in mail else text


def shell(command, data=None):
    return subprocess.run(command, shell=True, text=True, capture_output=True,
                          input=json.dumps(data) if data is not None else None)


def codex_turn(text):
    lost = loses_news(text)
    if not lost:
        record({"type": "event_msg", "payload": {"type": "user_message", "message": text}})
    record({"payload": {"type": "token_count", "info": {"last_token_usage": {"total_tokens": 1000}}}})
    if not lost:
        if not pane.startswith("orch") and "orch inbox" in text:
            mail = shell("orch inbox").stdout
            hear(mail)
            text = mail if "Pause T" in mail else text
        elif pane.startswith("orch"):
            text = fetch_inbox(text)
        act(text)
    notify = next(json.loads(arg[7:]) for arg in args if arg.startswith("notify="))
    subprocess.run([*notify, json.dumps({"type": "agent-turn-complete", "thread-id": session})])


def hook(event, **data):
    command = settings["hooks"][event][0]["hooks"][0]["command"]
    out = shell(command, {"hook_event_name": event, "session_id": session, "transcript_path": str(transcript), **data})
    if out.returncode or out.stderr:
        (run / "hook-errors.txt").open("a").write(f"{pane} {event}: {out.stderr}\n")
    return json.loads(out.stdout) if out.stdout.strip().startswith("{") else {}


def hear(text):
    with heard.open("a") as handle:
        handle.write(text + "\n")


def status_line():
    tokens = int((run / "tokens").read_text()) if pane.startswith("orch") and (run / "tokens").exists() else 40_000
    with (run / "usage.lock").open("w") as lock:  # Or a test sets a new reading in between, and this old one lands on it.
        fcntl.flock(lock, fcntl.LOCK_EX)
        usage = json.loads((run / "usage.json").read_text()) if (run / "usage.json").exists() else {
            "five_hour": {"used_percentage": 5, "resets_at": time.time() + 9000}}
        shell(settings["statusLine"]["command"], {"context_window": {"total_input_tokens": tokens}, "rate_limits": usage})


def debate_result(kind):
    brief = Path(re.search(r"(\S+brief\.md)", prompt)[1])
    scripted = run / f"{kind}-{'codex' if codex else 'claude'}.json"
    scripted = scripted if scripted.exists() else run / f"{kind}.json"
    path = brief.parent / "out.json"
    path.write_text(scripted.read_text())
    out = shell(f'orch report done -m "{kind}" --data {path}')
    hear(out.stdout + out.stderr)


def act(text):
    if "next generation" in text and not (run / "no-ack").exists():
        out = shell("orch ack --open none --next 'read the board and carry on with the work'")
        if out.returncode:  # Told what it missed, it looks again.
            hear(out.stderr)
            out = shell("orch ack --open none --next 'read the board and carry on with the work'")
        hear(out.stdout)
        if not (run / "no-retire").exists():
            hear(shell("orch pace 20m").stdout + shell("orch retire").stdout)
        return
    if "Pause T" in text and not (run / "no-park").exists():
        path = Path(re.search(r"--file (\S+)", text)[1])
        path.write_text("half done, next is the other half\n")
        hear(shell(f'orch report parked -m "halfway" --file {path}').stdout)
        return
    if "The wait is over" in text:
        shell('orch report done -m "waited"')
        return
    found = re.search(r"(\S+brief\.md)", text)
    if pane.startswith("orch") or not found:
        return
    brief = Path(found[1].rstrip(",")).read_text()
    for kind in ("attack", "defend", "judge"):
        if f"guide/{kind}.md" in brief:
            return debate_result(kind)
    action = re.search(r"DO: (\w+)", brief)[1]
    if action == "report":
        shell('orch report done -m "all good"')
    elif action == "wait":
        hear(shell('orch wait "the build" --time 1m').stdout)
    elif action == "hold":  # Leaves a command with the engine. Codex keeps it running in a shell session of its own.
        asked = ["orch", "wait", "the command", "--time", "10m", "--run", (run / "held-command").read_text()]
        with (run / "panes" / pane / "held.txt").open("w") as out:
            made = subprocess.Popen(asked, stdout=out, stderr=out, start_new_session=codex)
        if not codex:
            made.wait()
    elif action == "idle":
        shell('orch progress "still thinking" --next 20m')
    elif action == "hog":  # Something large that leaves its pane, while the turn goes on.
        shell(f"setsid -f {sys.executable} -c 'import time; held = bytearray(b\"x\" * (80 << 20)); time.sleep(300)' >/dev/null 2>&1")
        time.sleep(600)
    elif action == "crash":
        sys.exit(3)
    elif action == "crash_once" and "interrupted" not in text:
        sys.exit(3)
    elif action == "crash_once":
        shell('orch report done -m "recovered"')
    elif action == "limit":
        hook("StopFailure", error="rate_limit")
        return "failed"
    elif action == "sign_in" and (run / "no-sign-in").exists():
        hook("StopFailure", error="authentication_failed")
        return "failed"
    elif action == "sign_in":
        shell('orch report done -m "signed in"')
    elif action == "commit":
        shell("echo new > made.txt && git add made.txt && git -c user.name=t -c user.email=t@example.invalid commit -qm made")
        shell('orch report done -m "committed"')
    elif action == "leave":
        shell("echo new > left.txt")
        shell('orch report done -m "could not commit"')
    elif action == "work":
        time.sleep(600)


def turn(text):
    if codex:
        return codex_turn(text)
    record({"type": "user", "message": {"content": text}})
    out = hook("UserPromptSubmit", prompt=text)
    mail = out.get("hookSpecificOutput", {}).get("additionalContext", "")
    if not loses_news(mail):
        if mail:
            record({"type": "attachment", "attachment": {"type": "hook_additional_context", "content": [mail]}})
        hear(mail)
    text = mail if "Pause T" in mail else text
    if act(fetch_inbox(text)) == "failed":
        return
    while True:
        status_line()
        record({"type": "assistant", "message": {"content": "my last words", "stop_reason": "end_turn"}})
        out = hook("Stop", last_assistant_message="my last words", background_tasks=[])
        if out.get("decision") != "block":
            return
        reason = out["reason"]
        if not loses_news(reason):
            record({"type": "user", "isMeta": True, "message": {"content": reason}})
            hear(reason)
            if "Pause T" in reason:
                act(reason)


def ask_trust(folder):
    """Claude Code's folder question, starting on No as the real one does."""
    import termios
    import tty
    old, chosen = termios.tcgetattr(0), 0
    tty.setcbreak(0)
    while True:
        rows = [f" {'❯' if index == chosen else ' '} {text}" for index, text in enumerate(("No, exit", "Yes, I trust this repository"))]
        print("\033[H\033[2J Trust this repository?\n\n " + folder + "\n\n" + "\n".join(rows)
              + "\n\n enter to confirm · esc to cancel", flush=True)
        key = os.read(0, 8)
        chosen = 1 if key.endswith(b"B") else 0 if key.endswith(b"A") else chosen
        if key in (b"\n", b"\r"):
            break
    termios.tcsetattr(0, termios.TCSANOW, old)
    print("\033[H\033[2J", end="", flush=True)
    if not chosen:
        sys.exit(1)


if (run / "ask-trust").exists() and not pane.startswith("orch"):
    ask_trust((run / "ask-trust").read_text())
if (run / "ask-trust-lead").exists() and pane.startswith("orch"):
    ask_trust((run / "ask-trust-lead").read_text())
if not codex:
    hook("SessionStart", source="startup")
hear(f"prompt: {prompt}")
turn(prompt)
if codex:
    print("\033[?2004h", end="", flush=True)
while True:
    if (run / f"dialog-{pane}").exists():
        print("Trust this folder?\n ❯ No, exit\n   Yes\n enter to confirm · esc to cancel", flush=True)
    else:
        # Both rules of the input box, with room between them for what is typed, and the cursor back at the prompt.
        print("─" * 30 + "\n❯ " + "\n" * 7 + "─" * 30 + "\033[7A\r\033[2C", end="", flush=True)
    line = sys.stdin.readline()
    if not line:
        break
    if line.startswith("\x1b[200~"):
        chunks = [line.removeprefix("\x1b[200~")]
        while "\x1b[201~" not in chunks[-1]:
            chunks.append(sys.stdin.readline())
            if not chunks[-1]:
                sys.exit(0)
        line = "".join(chunks).split("\x1b[201~", 1)[0]
    print("\033[H\033[2J", end="", flush=True)  # Real CLIs empty the box on submit.
    if not loses_news(line):
        hear(f"typed: {line.strip()}")
    turn(line.strip())
