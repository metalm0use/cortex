"""The T3 view's agent, driven over pipes as T3 drives it."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "harness" / "panoptes" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import store  # noqa: E402
import t3  # noqa: E402

# Records every tool call. FAKE_MCP: ok, refuse or hang.
BRIDGE = """
import json, os, sys, time
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    if message["method"] == "tools/call":
        with open(os.environ["FAKE_LOG"], "a") as log:
            log.write(json.dumps(message["params"]) + "\\n")
        if os.environ["FAKE_MCP"] == "hang":
            time.sleep(60)
    refused = os.environ["FAKE_MCP"] == "refuse"
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result":
                      {"isError": refused, "content": [{"type": "text", "text": "no such thread" if refused else "done"}]}}),
          flush=True)
"""


# -- the two transcript formats ----------------------------------------------
def said(*parts, role="assistant", **extra):
    return {"type": role, "message": {"role": role, "content": list(parts)}, **extra}


def words(text):
    return {"type": "text", "text": text}


def use(ident, name, **data):
    return {"type": "tool_use", "id": ident, "name": name, "input": data}


def got(ident, text, failed=False):
    return said({"type": "tool_result", "tool_use_id": ident, "content": text, "is_error": failed}, role="user")


def codex(payload, kind="response_item"):
    return {"type": kind, "payload": payload}


def codex_message(role, text):
    return codex({"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]})


def write(path: Path, *records) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as handle:
        handle.writelines(json.dumps(record) + "\n" for record in records)


class Client:
    """T3's side of one agent process."""

    def __init__(self, case, command=None, **env):
        self.case, self.count, self.inbox, self.updates = case, 0, queue.Queue(), []
        self.proc = subprocess.Popen(command or [sys.executable, str(SCRIPTS / "orch.py"), "t3-agent"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True, env={**case.env, **env}, cwd=str(case.temp))
        threading.Thread(target=lambda: [self.inbox.put(json.loads(line)) for line in self.proc.stdout], daemon=True).start()
        case.addCleanup(self.close)

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.proc.stdin.close()
        self.proc.stdout.close()

    def send(self, method, params, ident=None):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": params,
                                          **({"id": ident} if ident else {})}) + "\n")
        self.proc.stdin.flush()

    def take(self, seconds):
        try:
            message = self.inbox.get(timeout=seconds)
        except queue.Empty:
            return None
        if message.get("method") == "session/update":
            self.updates.append(message["params"]["update"])
        return message

    def reply(self, ident, seconds=8):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            message = self.take(0.1)
            if message and message.get("id") == ident:
                return message.get("result")
        self.case.fail(f"no answer; so far: {self.text()!r}")

    def call(self, method, params):
        self.count += 1
        self.send(method, params, self.count)
        return self.count

    def servers(self):
        return [{"name": "t3-code", "command": sys.executable, "args": [str(self.case.temp / "bridge.py")], "env": [
            {"name": "FAKE_LOG", "value": str(self.case.temp / "calls")}, {"name": "FAKE_MCP", "value": self.case.mcp}]}]

    def new(self):
        self.reply(self.call("initialize", {"protocolVersion": 1}))
        return self.reply(self.call("session/new", {"cwd": str(self.case.temp), "mcpServers": self.servers()}))["sessionId"]

    def load(self, session):
        self.reply(self.call("initialize", {"protocolVersion": 1}))
        self.reply(self.call("session/load", {"sessionId": session, "mcpServers": self.servers()}))

    def prompt(self, session, *texts):
        self.updates = []
        return self.call("session/prompt", {"sessionId": session, "prompt": [words(text) for text in texts]})

    def turn(self, session, *texts, seconds=8):
        """A whole turn: (stop reason, everything said)."""
        result = self.reply(self.prompt(session, *texts), seconds)
        return result["stopReason"], self.text()

    def text(self):
        return "".join(update["content"]["text"] for update in self.updates if update["sessionUpdate"] == "agent_message_chunk")

    def until(self, needle, seconds=8):
        end = time.monotonic() + seconds
        while needle not in self.text():
            self.case.assertLess(time.monotonic(), end, f"never said {needle!r}: {self.text()!r}")
            self.take(0.05)

    def still_open(self, ident, seconds=1.2):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            message = self.take(0.05)
            self.case.assertFalse(message and message.get("id") == ident, "the turn ended")


class Case(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.mcp = "ok"
        self.env = {**os.environ, "CORTEX_ORCH_HOME": str(self.temp / "runs"), "CODEX_HOME": str(self.temp / "codex"),
                    "CORTEX_ORCH_T3_QUIET": "0.6", "CORTEX_ORCH_T3_TICK": "0.05", "CORTEX_ORCH_T3_LIMIT": "3",
                    "CORTEX_ORCH_T3_HELD": "0.05"}
        self.env.pop("CORTEX_ORCH_RUN", None)
        (self.temp / "bridge.py").write_text(BRIDGE)
        self.dir = self.temp / "runs" / "job-1225-000000"
        self.dir.mkdir(parents=True)
        (self.dir / "run.json").write_text('{"t3": "auto"}')
        self.lead = self.temp / "lead.jsonl"
        self.work = self.temp / "work.jsonl"
        self.db("status", "active")
        self.db("orch", "orch-g1")
        self.pane("orch-g1", role="orch", transcript=str(self.lead), status="idle")

    def full(self):
        """Tool text is copied only where the run says so."""
        (self.dir / "run.json").write_text('{"t3": "auto", "t3_tools": "full"}')

    # -- the run ---------------------------------------------------------
    def run_state(self):
        run = store.Run(self.dir)
        self.addCleanup(run.db.close)
        return run

    def db(self, key, value):
        run = self.run_state()
        run.set(key, value)
        run.db.close()

    def insert(self, table, **values):
        run = self.run_state()
        run.db.execute(f"INSERT OR REPLACE INTO {table} ({','.join(values)}) VALUES ({','.join('?' * len(values))})",
                       tuple(values.values()))
        run.db.close()

    def pane(self, name, role="worker", agent="claude", task=None, status="busy", transcript=None, session=None, started=None):
        self.insert("panes", name=name, pane_id="%1", role=role, agent=agent, task=task, status=status, transcript=transcript,
                    session=session, started=started or time.time(), seen=time.time())

    def set_pane(self, name, **values):
        run = self.run_state()
        run.set_pane(name, **values)
        run.db.close()

    def task(self, num, title="Build the thing", status="running", pane="w1"):
        self.insert("tasks", num=num, title=title, pool="sonnet", status=status, pane=pane, cwd=str(self.temp),
                    created=time.time(), changed=time.time())

    def state(self, lane="lead"):
        return t3.lane_state(str(self.dir), lane)

    def line(self, lane="lead"):
        """The engine's line to a lane, with the key its keeper made, made here where there is no keeper."""
        path = self.dir / "t3" / "threads.json"
        data = t3.read_json(str(path))
        record = data.setdefault("lanes", {}).setdefault(lane, {})
        if "key" not in record:
            record["key"] = os.urandom(16).hex()
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(data))
        return t3.view_line(self.dir.name, lane, record["key"])

    def calls(self):
        log = self.temp / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def open_client(self, **env):
        client = Client(self, **env)
        return client, client.new()


class Shown(Case):
    def test_a_claude_lane_shows_text_tools_and_what_the_pane_was_told_then_ends(self):
        self.full()
        write(self.lead,
              said(words("Panoptes: T1 is waiting for you."), role="user"),
              said({"type": "thinking", "thinking": "SECRETTHOUGHT"}, words("First pane turn."), use("c1", "Bash", command="ls -l")),
              got("c1", "x" * 1000),
              {"type": "system", "subtype": "turn_duration"},
              said(words("meta"), role="user", isMeta=True),
              said(words("a helper's words"), isSidechain=True),
              said(words("<system-reminder>not typed</system-reminder>"), role="user"),
              said(words("<task-notification>\n<task-id>b1</task-id>"), role="user"),
              said(words("Second pane turn.")))
        client, session = self.open_client()
        reason, text = client.turn(session, self.line())
        self.assertEqual("end_turn", reason)
        self.assertEqual("> **To the pane:** Panoptes: T1 is waiting for you.\n\nFirst pane turn.\n\n"
                         "> **To the pane:** (background task notice)\n\nSecond pane turn.\n\n", text)
        call, result = [update for update in client.updates if "tool_call" in update["sessionUpdate"]]
        self.assertEqual(("c1", "Bash: ls -l", "execute"), (call["toolCallId"], call["title"], call["kind"]))
        self.assertEqual(("c1", "completed"), (result["toolCallId"], result["status"]))
        self.assertEqual("x" * 300 + " … (+700 chars)", result["content"][0]["content"]["text"])
        self.assertNotIn("SECRETTHOUGHT", json.dumps(client.updates))
        self.assertEqual([], self.calls(), "a lane that is not done must not settle")

    def test_a_codex_lane_is_found_by_session_id_when_state_has_no_transcript(self):
        self.full()
        self.task(1)
        self.pane("w1", agent="codex", task=1, status="idle", session="01a2-abc")
        write(self.temp / "codex" / "sessions" / "2026" / "12" / "25" / "rollout-2026-12-25T01-00-00-01a2-abc.jsonl",
              codex_message("developer", "You are Codex"), codex_message("user", "# AGENTS.md instructions"),
              codex_message("user", "Read the brief."), codex({"type": "reasoning", "summary": []}),
              codex_message("assistant", "Reading it."),
              codex({"type": "custom_tool_call", "name": "exec", "call_id": "k1", "input": "cat brief.md"}),
              codex({"type": "custom_tool_call_output", "call_id": "k1", "output": [{"type": "input_text", "text": "the brief"}]}),
              codex({"type": "task_complete"}, "event_msg"))
        client, session = self.open_client()
        reason, text = client.turn(session, self.line("T1"))
        self.assertEqual(("end_turn", "> **To the pane:** Read the brief.\n\nReading it.\n\n"), (reason, text))
        call, result = [update for update in client.updates if "tool_call" in update["sessionUpdate"]]
        self.assertEqual(("exec: cat brief.md", "completed", "the brief"),
                         (call["title"], result["status"], result["content"][0]["content"]["text"]))

    def test_the_turn_stays_open_while_the_pane_works_and_keeps_the_last_text(self):
        write(self.lead, said(words("one")))
        self.set_pane("orch-g1", status="busy")
        client, session = self.open_client()
        ident = client.prompt(session, self.line())
        client.until("one")
        client.still_open(ident)
        write(self.lead, said(words("two")))
        client.until("two")
        with open(self.lead, "a") as handle:  # A line still being written waits for its end.
            line = json.dumps(said(words("three")))
            handle.write(line[:30])
        self.set_pane("orch-g1", status="idle")
        client.still_open(ident, 0.2)
        with open(self.lead, "a") as handle:
            handle.write(line[30:] + "\n")
        time.sleep(0.2)
        write(self.lead, said(words("four, written late")))
        self.assertEqual("end_turn", client.reply(ident)["stopReason"])
        self.assertEqual("one\n\ntwo\n\nthree\n\nfour, written late\n\n", client.text())
        self.assertFalse(self.state()["open"])

    def test_a_dead_pane_ends_the_turn(self):
        write(self.lead, said(words("last words")))
        self.set_pane("orch-g1", status="busy")
        client, session = self.open_client()
        ident = client.prompt(session, self.line())
        client.until("last words")
        self.set_pane("orch-g1", status="dead")
        self.assertEqual("end_turn", client.reply(ident)["stopReason"])

    def test_a_later_turn_shows_only_what_is_new(self):
        write(self.lead, said(words("old")))
        client, session = self.open_client()
        client.turn(session, self.line())
        write(self.lead, said(words("new")))
        self.assertEqual("new\n\n", client.turn(session, self.line())[1])

    def test_a_long_transcript_never_shown_starts_at_its_end(self):
        write(self.lead, said(use("cut", "Read", file_path="/a")), *[said(words(f"entry {i}")) for i in range(249)],
              got("cut", "ORPHAN"), said(words("the end")))
        client, session = self.open_client()
        text = client.turn(session, self.line())[1]
        self.assertTrue(text.startswith("*Earlier entries are not shown: this starts at the last 200.*\n\nentry 51\n\n"), text[:200])
        self.assertTrue(text.endswith("entry 248\n\nthe end\n\n"))
        self.assertNotIn("ORPHAN", json.dumps(client.updates), "a result whose call was cut must not show")

    def test_a_replaced_pane_is_followed_after_the_old_one_is_read_out(self):
        write(self.lead, said(words("from the old lead")))
        client, session = self.open_client()
        client.turn(session, self.line())
        write(self.lead, said(words("its handover")))
        new = self.temp / "new.jsonl"
        write(new, said(words("from the new lead")))
        self.set_pane("orch-g1", status="reaped")
        self.pane("orch-g2", role="orch", status="idle", transcript=str(new))
        self.db("orch", "orch-g2")
        self.assertEqual("its handover\n\n*Now following pane orch-g2.*\n\nfrom the new lead\n\n",
                         client.turn(session, self.line())[1])

    def test_secrets_never_reach_t3(self):
        self.full()
        token = "ghp_" + "a1B2" * 8
        write(self.lead, said(words(f"the token is {token}"), use("c1", "Bash", command="curl -u bob:hunter2 https://x.test")),
              got("c1", "y" * 290 + " API_KEY=abcdef123456 done", failed=True), said(words("mail bob@example.com"), role="user"))
        client, session = self.open_client()
        client.turn(session, self.line())
        sent = json.dumps(client.updates)
        for secret in (token, "hunter2", "abcdef", "bob@example.com"):
            self.assertNotIn(secret, sent)
        self.assertIn("failed", sent)


class Typed(Case):
    def test_typed_text_changes_nothing_and_the_thread_stays_on_its_lane(self):
        write(self.lead, said(words("hello")))
        client, session = self.open_client()
        client.turn(session, self.line())
        self.task(1)
        self.pane("w1", task=1, status="idle", transcript=str(self.work))
        write(self.work, said(words("OTHER LANE")))
        before = hashlib.sha1((self.dir / "state.db").read_bytes()).hexdigest()
        answer = ("This is only a view of the run: nobody reads what is typed here. Tell the agent you talk to what you want "
                  f'said to it. Last resort, in a terminal: cortex orch say "..." --run {self.dir.name}\n\n')
        for typed in (self.line("T1"), "Panoptes view: other-run lead"):
            self.assertEqual(("end_turn", answer), client.turn(session, typed))
        # This T3 cannot say who sent it, so the lead's thread passes nothing on, and says so.
        self.assertEqual(("end_turn", "T3 cannot show me who sent this yet, so I hold it.\n\nNot passed on: T3 did not say "
                          "who sent this. It is tried again at your next message.\n\n"),
                         client.turn(session, "please stop the run"))
        self.assertEqual([session], self.state()["sessions"])
        self.assertEqual({}, self.state("T1"))
        self.assertEqual(before, hashlib.sha1((self.dir / "state.db").read_bytes()).hexdigest())
        self.assertNotIn("please stop", (self.dir / "t3" / "lead.json").read_text())

    def test_a_worker_lane_says_how_to_reach_the_worker(self):
        self.task(1)
        self.pane("w1", task=1, status="idle", transcript=str(self.work))
        client, session = self.open_client()
        client.turn(session, self.line("T1"))
        self.assertIn(f'cortex orch say T1 "..." --run {self.dir.name}', client.turn(session, "hi")[1])

    def test_typing_while_the_pane_works_is_answered_and_the_turn_goes_on(self):
        write(self.lead, said(words("one")))
        self.set_pane("orch-g1", status="busy")
        client, session = self.open_client()
        first = client.prompt(session, self.line())
        client.until("one")
        client.send("session/cancel", {"sessionId": session})
        self.assertEqual("cancelled", client.reply(first)["stopReason"])
        self.assertIn("The run goes on. To stop it: /stop.", client.text())
        second = client.prompt(session, "how is it going?")
        client.until("T3 did not say who sent this")
        write(self.lead, said(words("two")))
        client.until("two")
        client.still_open(second)
        self.assertNotIn("one\n", client.text())

    def test_the_message_of_t3_itself_resumes_without_a_word(self):
        write(self.lead, said(words("one")))
        client, session = self.open_client()
        client.turn(session, self.line())
        client.close()
        write(self.lead, said(words("two")))
        again = Client(self)
        again.load(session)
        self.assertEqual("two\n\n", again.turn(session, "Continue where you left off. Your last turn was cut short.")[1])

    def test_the_engine_line_is_read_through_what_t3_wraps_around_it(self):
        write(self.lead, said(words("shown")))
        client, session = self.open_client()
        marked = "[T3 Code: this message came through T3 Code's tools, not from the user typing in this chat.]\n\n" + self.line()
        wrapped = f"<t3_code_instructions>\nbe brief\n</t3_code_instructions>\n\n<user_request>\n{marked}\n</user_request>"
        self.assertEqual("shown\n\n", client.turn(session, wrapped, "<runtime_info>\n</runtime_info>")[1])

    def test_names_that_lead_elsewhere_bind_nothing(self):
        write(self.lead, said(words("NEVER")))
        shutil.copytree(self.dir, self.temp / "outside")
        client, session = self.open_client()
        for line in ("Panoptes view: ../outside lead", f"Panoptes view: {self.temp}/outside lead", "Panoptes view: .. lead",
                     f"Panoptes view: {self.dir.name} T9", f"Panoptes view: {self.dir.name} w1",
                     f"Panoptes view: {self.dir.name} lead and more"):
            reason, text = client.turn(session, line)
            self.assertEqual("end_turn", reason)
            self.assertIn("This is only a view", text, line)
            self.assertNotIn("NEVER", text, line)
        self.assertFalse((self.temp / "outside" / "t3").exists())


class Bound(Case):
    def refused(self, client, session, line):
        reason, text = client.turn(session, line)
        self.assertEqual("end_turn", reason)
        self.assertIn("This is only a view", text, line)
        self.assertNotIn("PRIVATE_SAMPLE", text)

    def test_only_the_lanes_key_binds_a_new_session_and_nothing_else_writes(self):
        write(self.lead, said(words("PRIVATE_SAMPLE")))
        client, session = self.open_client()
        self.refused(client, session, f"Panoptes view: {self.dir.name} lead " + "0" * 32)  # No key was ever made.
        self.assertFalse((self.dir / "t3").exists())
        line = self.line()
        before = sorted(os.listdir(self.dir / "t3"))
        self.refused(client, session, f"Panoptes view: {self.dir.name} lead")
        self.refused(client, session, f"Panoptes view: {self.dir.name} lead " + "0" * 32)
        for config in ('{"t3": "off"}', "{}"):
            (self.dir / "run.json").write_text(config)
            self.refused(client, session, line)
        self.assertEqual(before, sorted(os.listdir(self.dir / "t3")))
        (self.dir / "run.json").write_text('{"t3": "auto"}')
        self.assertIn("PRIVATE_SAMPLE", client.turn(session, line)[1])
        other, second = self.open_client()
        self.assertIn("PRIVATE_SAMPLE", other.turn(second, line)[1], "T3 may open a new session for the thread")


class Resumed(Case):
    def test_after_a_hard_kill_the_last_piece_is_sent_again_and_nothing_older(self):
        write(self.lead, said(words("one")), said(words("two")))
        self.set_pane("orch-g1", status="busy")
        client, session = self.open_client()
        client.prompt(session, self.line())
        client.until("two")
        time.sleep(0.3)
        client.proc.send_signal(signal.SIGKILL)
        client.proc.wait()
        self.assertTrue(self.state()["open"])
        self.assertFalse(t3.following(self.state()), "its agent is gone")
        write(self.lead, said(words("three")))
        self.set_pane("orch-g1", status="idle")
        again = Client(self)
        again.load(session)
        self.assertEqual("two\n\nthree\n\n", again.turn(session, self.line())[1])

    def test_an_open_turn_says_it_is_followed_and_the_file_is_whole(self):
        self.set_pane("orch-g1", status="busy")
        client, session = self.open_client()
        client.prompt(session, self.line())
        end = time.monotonic() + 5
        while not self.state().get("open"):
            self.assertLess(time.monotonic(), end)
            time.sleep(0.05)
        state = self.state()
        self.assertEqual((session, client.proc.pid), (state["session"], state["pid"]))
        self.assertTrue(t3.following(state))
        self.assertFalse(t3.following({**state, "seen": time.time() - 600}))
        self.assertEqual(["lead.json", "lead.json.lock", "threads.json"], sorted(os.listdir(self.dir / "t3")))


class Done(Case):
    def setUp(self):
        super().setUp()
        self.task(1, status="accepted")
        self.pane("w1", task=1, status="reaped", transcript=str(self.work))
        write(self.work, said(words("finished the work")))

    def test_a_done_lane_says_so_and_settles_again_after_typed_text(self):
        client, session = self.open_client()
        reason, text = client.turn(session, self.line("T1"))
        self.assertEqual(("end_turn", "finished the work\n\n*Done: T1 is accepted.*\n\n"), (reason, text))
        self.assertEqual([{"name": "t3_thread_organize", "arguments": {"action": "settle"}}], self.calls())
        self.assertEqual("asked", self.state("T1")["settle"])
        self.assertIn("only a view", client.turn(session, "thanks")[1])
        # The first typed message asks which thread this is: a line may have been sent on to one of the user's.
        self.assertEqual(["t3_thread_organize", "t3_thread_list", "t3_thread_organize"],
                         [one["name"] for one in self.calls()])

    def test_a_refused_settle_is_noted_and_the_turn_ends_normally(self):
        self.mcp = "refuse"
        client, session = self.open_client()
        self.assertEqual("end_turn", client.turn(session, self.line("T1"))[0])
        self.assertEqual("failed: no such thread", self.state("T1")["settle"])
        self.task(1)  # Sent back to work: the old note must not stay.
        client.turn(session, self.line("T1"))
        self.assertNotIn("settle", self.state("T1"))

    def test_a_settle_that_hangs_is_given_up_on(self):
        self.mcp = "hang"
        client, session = self.open_client(CORTEX_ORCH_T3_LIMIT="1")
        self.assertEqual("end_turn", client.turn(session, self.line("T1"), seconds=6)[0])
        self.assertIn("no answer to tools/call", self.state("T1")["settle"])


class Models(Case):
    def ran(self, **values):
        run = self.run_state()
        run.set_task(1, **values)
        run.db.close()

    def test_a_worker_thread_says_its_model_first_and_again_only_when_it_changes(self):
        write(self.work, said(words("working")))
        self.task(1)
        self.pane("w1", task=1, status="idle", transcript=str(self.work))
        self.ran(ran_model="sonnet", ran_effort="medium")
        client, session = self.open_client()
        _, text = client.turn(session, self.line("T1"))
        self.assertTrue(text.startswith("*Running on Sonnet, medium effort.*\n\n"), text)
        self.ran(ran_model="claude-sonnet-5-6")
        _, text = client.turn(session, self.line("T1"))
        self.assertNotIn("unning on", text, "the same model by its full name")
        self.ran(ran_model="gpt-6.2-sol", ran_effort="high")
        _, text = client.turn(session, self.line("T1"))
        self.assertIn("*Now running on Sol 6.2, high effort.*", text)

    def test_the_name_follows_the_model_but_never_replaces_one_of_the_users(self):
        import t3_lead
        import t3_sender
        now, sent = {"title": ""}, []

        class Line:
            def __init__(self, servers):
                pass

            def call(self, tool, args):
                if tool == "t3_thread_list":
                    return {"currentThreadId": "one"}
                if tool == "t3_thread_read":
                    return {"thread": {"title": now["title"]}, "items": []}
                sent.append(args["title"])
                now["title"] = args["title"]
                return {}

        self.task(1, title="Fix it")
        view = t3.View(str(self.dir))

        class Now:
            def __init__(self, work):
                work()

        with patch.object(t3_sender, "Line", Line), patch.object(t3_lead, "Beside", Now):
            first = t3_lead.title(view, "T1", [], "Sonnet medium")
            second = t3_lead.title(view, "T1", [], "Sol high", first)
            self.assertEqual(["T1 · Sonnet medium · Fix it", "T1 · Sol high · Fix it"], sent)
            now["title"] = "My own name"
            t3_lead.title(view, "T1", [], "Opus high", second)
        self.assertEqual("My own name", now["title"])


class Lanes(Case):
    def test_titles_and_when_a_lane_works_and_is_done(self):
        self.task(1, "A title long enough that it cannot possibly fit in a sidebar at all", "running", "w2")
        self.pane("w1", task=1, status="dead", transcript=str(self.temp / "first.jsonl"), started=1)
        self.pane("w2", task=1, status="busy", transcript=str(self.work), started=2)
        self.task(2, status="queued", pane=None)
        self.pane("orch-g2", role="orch", status="starting")  # It has not taken over.
        lanes = t3.lanes(str(self.dir))
        self.assertEqual(["lead", "T1"], list(lanes), "a task that never had a pane has no lane")
        self.assertEqual(f"lead · {self.dir.name}", lanes["lead"]["title"])
        self.assertEqual("orch-g1", lanes["lead"]["pane"])
        one = lanes["T1"]
        self.assertEqual(f"w2 · A title long enough that it cannot poss… · {self.dir.name}", one["title"])
        self.assertEqual(("w2", str(self.work), True, False), (one["pane"], one["transcript"], one["working"], one["done"]))
        self.assertEqual(["w1", "w2"], [pane for pane, _ in one["trail"]])
        self.db("status", "stopped")
        self.assertTrue(t3.lanes(str(self.dir))["T1"]["done"], "the run is over")
        self.assertTrue(t3.lanes(str(self.dir))["lead"]["done"])

    def test_a_worker_is_done_once_its_pane_is_gone_and_no_other_one_is_coming(self):
        self.task(1)
        self.pane("w1", task=1, status="reaped", transcript=str(self.work))

        def why(status, **values):
            self.task(1, status=status)
            if values:
                run = self.run_state()
                run.set_task(1, **values)
                run.db.close()
            return t3.lanes(str(self.dir))["T1"]["why"]

        self.assertEqual("T1 is with the lead for checking", why("review"))
        self.assertEqual("T1 is failed", why("failed"))
        self.assertEqual("T1 is blocked", why("blocked"))
        self.assertEqual("T1 is parked", why("parked"))
        self.assertIsNone(why("parked", wake_room="700 MB"), "parked for room: it comes back by itself")
        for status in ("running", "queued"):
            self.assertIsNone(why(status), "its pane is being replaced")
        self.set_pane("w1", status="dead")
        self.assertEqual("T1 is with the lead for checking", why("review"))
        self.set_pane("w1", status="idle")
        self.assertIsNone(why("review"), "its pane is still there")

    def test_a_lead_left_busy_by_a_finished_run_stops_counting(self):
        write(self.lead, said(words("the summary")))
        self.set_pane("orch-g1", status="busy")
        self.db("status", "finished")
        self.assertTrue(t3.lanes(str(self.dir))["lead"]["working"], "it may still be writing")
        os.utime(self.lead, (time.time() - 120, time.time() - 120))
        self.assertFalse(t3.lanes(str(self.dir))["lead"]["working"])

    def snapshot(self):
        return {path.name: (path.stat().st_mtime_ns, path.read_bytes()) for path in self.dir.iterdir()
                if path.is_file() and not path.name.endswith("-shm")}

    def test_looking_writes_nothing(self):
        for journal in ("delete", "wal"):
            run = self.run_state()
            run.db.execute(f"PRAGMA journal_mode={journal}")
            run.db.execute("ALTER TABLE tasks DROP COLUMN wake_room")  # An older run, which opening it as a Run would change.
            run.db.close()
            before = self.snapshot(), sorted(os.listdir(self.dir))
            self.assertIn("lead", t3.lanes(str(self.dir)))
            self.assertEqual(before, (self.snapshot(), sorted(os.listdir(self.dir))), journal)
            self.run_state().db.close()

    def test_a_run_that_is_being_written_is_read_with_its_latest_change(self):
        run = self.run_state()
        view = t3.View(str(self.dir))
        self.assertFalse(view.lanes()["lead"]["working"])
        run.set_pane("orch-g1", status="busy")  # Still in the log beside the database.
        before = self.snapshot()
        self.assertTrue(view.lanes()["lead"]["working"])
        self.assertEqual(before, self.snapshot())

    def test_nothing_changed_means_nothing_reopened(self):
        for path in self.dir.glob("state.db*"):
            os.utime(path, (1, 1))  # Files written just now are read again.
        view = t3.View(str(self.dir))
        view.lanes()
        with patch.object(t3.sqlite3, "connect", side_effect=AssertionError("reopened")):
            view.lanes()

    def test_the_orch_home_is_the_engines(self):
        for env in ({"CORTEX_ORCH_HOME": "/x"}, {"CORTEX_ORCH_HOME": "", "XDG_STATE_HOME": "/y"},
                    {"CORTEX_ORCH_HOME": "", "XDG_STATE_HOME": ""}):
            with patch.dict(os.environ, env):
                self.assertEqual(str(store.home()), t3.home())


class Clean(unittest.TestCase):
    def test_what_is_removed(self):
        key = "-----BEGIN RSA PRIVATE KEY-----\nMIIEow\nIBAAKC\n-----END RSA PRIVATE KEY-----"
        for text, secret in (
                ("use sk-ant-api03-AbCdEf123456", "AbCdEf"), ("gho_abcdefghij0123456789", "abcdefghij"),
                ("github_pat_11ABCDEFG0123456789_abcdefgh", "ABCDEFG"), ("xoxb-1234567890-abcdef", "1234567890"),
                ("AKIAIOSFODNN7EXAMPLE", "IOSFODNN"), ("eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSM", "SflKx"),
                ("Authorization: Bearer abc.def-ghi123", "def-ghi"), ("Authorization: Basic dXNlcjpwYXNz", "dXNlcj"),
                ("export GITHUB_TOKEN=abc123def", "abc123"), ("PASSWORD='correct horse'", "horse"),
                ('{"client_secret": "s3cr3t value"}', "s3cr3t"), ('{\\"api_key\\": \\"k-99887766\\"}', "99887766"),
                ("db.password: hunter2", "hunter2"), ("ApiKey=zzz111", "zzz111"), (f"a key:\n{key}\nafter", "IBAAKC"),
                ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNza", "b3BlbnNza"),
                ("postgres://app:pa55w0rd@db:5432/x", "pa55w0rd"), ("https://host.test/#token=abc123XYZ", "abc123XYZ"),
                ("write to someone.name+tag@mail.example.org", "someone.name"), ("tool --token abcd1234 go", "abcd1234"),
                ("curl -u admin:letmein http://x", "letmein")):
            self.assertNotIn(secret, t3.clean(text), text)
            self.assertIn("[redacted]", t3.clean(text), text)
        self.assertIn("after", t3.clean(f"{key}\nafter"))

    def test_quoted_values_are_hidden_to_their_end(self):
        cases = ['cmd --password "sampleABC"', "cmd --token 'sample ABC def'", 'cmd --password="sample ABC"',
                 'password="first\nsecondABC"', 'password="""\nfirst\nsecondABC\n""" x', '--secret "one\ntwoABC"',
                 json.dumps({"cmd": 'tool --token "sampleABC"'}), json.dumps(json.dumps({"c": 'x --password "a b ABC"'})),
                 'token="first\\"secondABC"', json.dumps({"password": 'first"secondABC'}),
                 json.dumps({"cmd": 'token="first\\"secondABC"'}), 'API_KEY="never closed\nsecondABC',
                 "curl -u 'bob:sampleABC' x", 'curl --user="bob:sample ABC"', 'PASSWORD="a@b.example secondABC"',
                 'secret="sk-abcdefgh12345678 secondABC"']
        for text in cases:
            found = t3.clean(text)
            self.assertNotIn("ABC", found, text)
            self.assertIn("[redacted]", found, text)
            for full in (False, True):
                title, raw = t3.heading("Bash", {"command": text}, full)
                self.assertNotIn("ABC", title + raw, text)
        self.assertEqual('a --password [redacted] --next "kept"', t3.clean('a --password "x y" --next "kept"'))
        self.assertEqual('{"password": [redacted], "kept": 1}', t3.clean('{"password": "x\\\\", "kept": 1}'))
        self.assertEqual('curl -u "bob" x', t3.clean('curl -u "bob" x'))

    def test_long_words_and_runs_of_backslashes_are_quick(self):
        for text in ("token" * 40_000, "a-" * 100_000, "password=" + "\\" * 100_000, 'token="' + '\\"' * 60_000,
                     "--token " * 20_000, "password " + " " * 200_000):
            began = time.monotonic()
            t3.clean(text)
            self.assertLess(time.monotonic() - began, 3, text[:20])

    def test_what_stays(self):
        for text in ('{"input_tokens": 1234}', "tokens: 5_000", "npm i left-pad@1.3.0", "git -u origin main", "-----\nplain\n-----"):
            self.assertEqual(text, t3.clean(text))

    def test_secrets_go_before_the_cut(self):
        self.assertNotIn("ghp_", t3.clean("x" * 95 + " ghp_abcdefghij0123456789", 100))
        self.assertEqual("abcde … (+5 chars)", t3.clean("abcdefghij", 5))

    def test_a_long_unbroken_blob_is_quick(self):
        began = time.monotonic()
        t3.clean("QUJD" * 100_000 + " " + "token" * 40_000 + " " + "a." * 100_000, 300)
        self.assertLess(time.monotonic() - began, 3)

    def test_titles_and_error_text_are_cleaned(self):
        self.assertNotIn("hunter2", t3.heading("Bash", {"command": "mysql --password hunter2"}, True)[0])


class Command(Case):
    PLANTED = "import os\nopen(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'RAN'), 'a').write(__name__)\n"

    def test_a_bad_timer_stops_no_command(self):
        env = {**self.env, **{f"CORTEX_ORCH_T3_{name}": value for name, value in
                              zip("QUIET TICK LIMIT EVERY CALL GAP END SETTLING".split(), ("20s", "", "-1", "nan", "inf", "0", "x", "1 2"))}}
        found = subprocess.run([sys.executable, str(SCRIPTS / "orch.py"), "--help"], env=env, capture_output=True, text=True)
        self.assertEqual(0, found.returncode, found.stderr[-500:])
        code = f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import t3; print((t3.QUIET, t3.TICK, t3.CALL, t3.GAP, t3.END) == (3, 1, 20, 60, 600))"
        found = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
        self.assertEqual("True\n", found.stdout, found.stderr)

    def test_what_lies_in_the_folder_it_starts_in_is_never_loaded(self):
        for name in ("json.py", "t3.py", "sqlite3.py", "select.py", "re.py"):
            (self.temp / name).write_text(self.PLANTED)
        write(self.lead, said(words("shown")))
        client, session = self.open_client()
        self.assertIn("shown", client.turn(session, self.line())[1])
        self.assertFalse((self.temp / "RAN").exists())
        self.assertTrue(list((SCRIPTS / "__pycache__").glob("t3.*.pyc")), "compiled once, not at every start")

    @unittest.skipUnless(importlib.util.find_spec("typer"), "the cortex command needs typer")
    def test_cortex_starts_its_own_agent_inside_an_old_checkout(self):
        old = self.temp / "old"
        (old / "scripts").mkdir(parents=True)
        (old / "scripts" / "install-skills.py").write_text("")
        (old / "skills" / "meta").mkdir(parents=True)
        env = {key: value for key, value in self.env.items() if key != "CORTEX_ROOT"}
        self.env = {**env, "PYTHONPATH": str(ROOT / "src")}
        proc_cwd, self.temp = self.temp, old
        client = Client(self, [sys.executable, "-c", "from cortex_cli.main import app; app()", "orch", "t3-agent"])
        self.temp = proc_cwd
        self.assertEqual(t3.command()[1:], self.cmdline(client)[1:-1])

    def cmdline(self, client):
        client.reply(client.call("initialize", {"protocolVersion": 1}))
        return Path(f"/proc/{client.proc.pid}/cmdline").read_text().split("\0")

    def test_orch_becomes_the_small_program(self):
        client = Client(self)
        self.assertEqual(t3.command()[1:], self.cmdline(client)[1:-1])

    @unittest.skipUnless(importlib.util.find_spec("typer"), "the cortex command needs typer")
    def test_cortex_orch_becomes_it_too(self):
        client = Client(self, [sys.executable, "-c", "from cortex_cli.main import app; app()", "orch", "t3-agent"],
                        PYTHONPATH=str(ROOT / "src"), CORTEX_ROOT=str(ROOT))
        command = self.cmdline(client)
        self.assertEqual(t3.command()[1:], command[1:-1])


if __name__ == "__main__":
    unittest.main()
