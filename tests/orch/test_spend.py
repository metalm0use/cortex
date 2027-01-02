"""`orch spend` on small made-up logs of both vendors. It only reads, and never quotes what it read."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[2] / "skills" / "harness" / "panoptes"
sys.path.insert(0, str(SKILL / "scripts"))

import spend  # noqa: E402
import store  # noqa: E402

SECRET = "PRIVATE-TRANSCRIPT-TEXT"


def stamp(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat().replace("+00:00", "Z")


def claude_line(at, ident, model="claude-sonnet-5", tool=None, usage=(10, 1000, 100, 20)):
    block = ({"type": "tool_use", "name": tool[0], "input": {"command": tool[1]}} if tool
             else {"type": "text", "text": SECRET})
    names = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens")
    return json.dumps({"type": "assistant", "timestamp": stamp(at),
                       "message": {"id": ident, "model": model, "usage": dict(zip(names, usage)), "content": [block]}})


def codex_turn(model="gpt-6.2-sol"):
    return json.dumps({"type": "turn_context", "payload": {"model": model}})


def codex_call(command):
    return json.dumps({"type": "response_item", "payload": {"type": "function_call", "name": "shell",
                                                           "arguments": command}})


def codex_count(at, fresh, cached, output):
    total = {"input_tokens": fresh + cached, "cached_input_tokens": cached, "output_tokens": output,
             "total_tokens": fresh + cached + output}
    return json.dumps({"type": "event_msg", "timestamp": stamp(at),
                       "payload": {"type": "token_count", "info": {"total_token_usage": total}}})


class SpendTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.dict(os.environ, {"CORTEX_ORCH_HOME": str(self.root / "runs"),
                                      "CODEX_HOME": str(self.root / "codex")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CORTEX_ORCH_RUN", None)
        self.panes = []

    def codex_log(self, session, *lines):
        path = self.root / "codex" / "sessions" / "2026" / f"rollout-x-{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n")

    def claude_log(self, name, *lines):
        path = self.root / f"{name}.jsonl"
        path.write_text("\n".join(lines) + "\n")
        return str(path)

    def pane(self, name, agent, task=None, started=0, seen=100, **more):
        row = {"name": name, "pane_id": "%1", "role": "orch" if name.startswith("orch") else "worker", "agent": agent,
               "task": task, "started": 1_000_000 + started, "seen": 1_000_000 + seen, "status": "dead", **more}
        self.panes.append(row)

    def run_folder(self, name="one", tasks=((1, "work"), (2, "attack")), status="finished", config=None):
        folder = self.root / "runs" / name
        folder.mkdir(parents=True)
        (folder / "run.json").write_text(json.dumps({"cwd": str(self.root), "goal": "g", **(config or {})}))
        db = sqlite3.connect(folder / "state.db")
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(store.SCHEMA)
        for num, kind in tasks:
            db.execute("INSERT INTO tasks (num,title,pool,kind,cwd,created,changed) VALUES (?,'t','p',?,'/',0,0)",
                       (num, kind))
        for row in self.panes:
            db.execute(f"INSERT INTO panes ({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
        db.execute("INSERT INTO kv VALUES ('status',?)", (json.dumps(status),))
        db.commit()
        db.close()
        return folder

    def rows(self, data, *keys):
        return {tuple(row[key] for key in keys): row for row in data["rows"]}

    def both_vendors(self):
        at = 1_000_000
        path = self.claude_log(
            "c", claude_line(at + 1, "m1", tool=("Bash", f"python -m unittest {SECRET}")),
            claude_line(at + 1, "m1", tool=("Edit", "")),  # The same message's second block.
            claude_line(at + 2, "m2"))
        self.pane("w1", "claude", task=1, session="s", transcript=path)
        self.codex_log("x" * 36, codex_turn(), codex_call(f"rg {SECRET}"), codex_count(at + 3, 100, 900, 50),
                       codex_count(at + 3, 100, 900, 50),  # A repeated snapshot.
                       codex_call("orch inbox"), codex_count(at + 4, 300, 1700, 80))
        self.pane("w2", "codex", task=2, session="x" * 36)

    def test_counts_by_role_model_and_kind_with_a_repeated_message_once(self):
        self.both_vendors()
        data = spend.collect(self.run_folder())
        calls = {v: sum(r["calls"] for r in data["rows"] if r["vendor"] == v) for v in ("claude", "codex")}
        self.assertEqual(calls, {"claude": 2, "codex": 2})  # Not once per line, nor per repeated snapshot.
        rows = self.rows(data, "vendor", "model", "role", "kind")
        edit = rows["claude", "claude-sonnet-5", "building", "edit"]  # Both blocks decide the kind.
        self.assertEqual((edit["calls"], edit["fresh"], edit["cache_read"], edit["cache_write"], edit["output"]),
                         (1, 10, 1000, 100, 20))
        self.assertEqual(rows["claude", "claude-sonnet-5", "building", "no tool: only words"]["calls"], 1)
        read = rows["codex", "gpt-6.2-sol", "attacking", "read, search, git"]
        self.assertEqual((read["calls"], read["fresh"], read["cache_read"], read["output"]), (1, 100, 900, 50))
        look = rows["codex", "gpt-6.2-sol", "attacking", "orch: look"]
        self.assertEqual((look["fresh"], look["cache_read"], look["output"]), (200, 800, 30))
        # 100*50 + 900*2.5 + 50*250 = 19750 and 200*50 + 800*2.5 + 30*250 = 19500.
        self.assertAlmostEqual(read["share"], 19750 / 39250)
        text = spend.text(data)
        self.assertLess(text.index("\nClaude"), text.index("\nCodex"))
        self.assertLess(text.index("cache read"), text.index("share", text.index("\nClaude")))
        self.assertIn("weights inside one model, not a bill; a call is counted whole", text)
        self.assertIn("2026-12-24", text)

    def test_resumed_session_is_split_by_pane_window(self):
        at = 1_000_000
        path = self.claude_log("c", claude_line(at + 10, "m1"), claude_line(at + 60, "m2"),
                               claude_line(at + 500, "m3"))
        self.pane("w1", "claude", task=1, seen=20, transcript=path)
        self.pane("w2", "claude", task=2, started=50, seen=70, transcript=path)
        self.codex_log("y" * 36, codex_turn(), codex_count(at + 10, 5, 0, 1), codex_count(at + 60, 12, 0, 3))
        self.pane("orch-g1", "codex", seen=20, session="y" * 36)
        self.pane("w3", "codex", task=1, started=50, seen=70, session="y" * 36)
        data = spend.collect(self.run_folder())
        rows = self.rows(data, "vendor", "role")
        self.assertEqual([rows["claude", role]["calls"] for role in ("building", "attacking")], [1, 1])
        self.assertEqual(rows["codex", "orch"]["fresh"], 5)
        self.assertEqual(rows["codex", "building"]["fresh"], 7)  # Its own part, not the running total.
        self.assertIn("1 calls outside the time of any pane of this run", data["not_counted"])

    def test_a_running_pane_counts_calls_made_since_it_was_last_seen(self):
        path = self.claude_log("c", claude_line(1_000_500, "m1"))
        self.pane("w1", "claude", task=1, transcript=path)
        self.panes[0]["status"] = "busy"
        self.assertEqual(spend.collect(self.run_folder(status="active"))["rows"][0]["calls"], 1)

    def test_a_history_copied_into_a_second_log_counts_once(self):
        line = claude_line(1_000_001, "m1")
        self.pane("w1", "claude", task=1, transcript=self.claude_log("a", line))
        self.pane("w2", "claude", task=1, transcript=self.claude_log("b", line))
        self.assertEqual(sum(row["calls"] for row in spend.collect(self.run_folder())["rows"]), 1)

    def test_what_cannot_be_counted_is_said_and_nothing_is_quoted(self):
        path = self.claude_log(
            "c", claude_line(1_000_001, "m1"), json.dumps([SECRET]),
            json.dumps({"type": "assistant", "message": {"usage": {"input_tokens": SECRET}, "content": []}}),
            claude_line(1_000_002, "m2", model=f"{SECRET} with spaces"), claude_line(1_000_003, "m3")[:-40])
        self.pane("w1", "claude", task=1, transcript=path)
        self.pane("w2", "claude", task=1, transcript=str(self.root / "gone.jsonl"))
        self.pane("w3", "codex", task=1, session="z" * 36)
        data = spend.collect(self.run_folder())
        missed = data["not_counted"]
        self.assertIn("pane w2: no transcript", missed)
        self.assertIn("pane w3: no session file or ID", missed)
        self.assertIn("1 lines that are not whole records (such as a cut last line)", missed)
        self.assertIn("2 records of an unexpected shape", missed)
        for shown in (spend.text(data), spend.report("one", as_json=True)):
            self.assertNotIn(SECRET, shown)
        self.assertEqual(sum(row["calls"] for row in data["rows"]), 2)

    def test_an_unknown_model_gets_counts_and_no_share(self):
        path = self.claude_log("c", claude_line(1_000_001, "m1", model="nova-1"))
        self.pane("w1", "claude", task=1, transcript=path)
        data = spend.collect(self.run_folder())
        self.assertEqual((data["rows"][0]["output"], data["rows"][0]["share"]), (20, None))
        self.assertIn("shares for nova-1: no weights for it (the tokens are counted)", data["not_counted"])

    def test_weights_of_the_run_win_and_the_built_in_ones_are_the_settings_file(self):
        shipped = json.loads((SKILL / "assets" / "pools.json").read_text())
        self.assertEqual(shipped["spend_weights"], spend.WEIGHTS)
        path = self.claude_log("c", claude_line(1_000_001, "m1", model="nova-1"))
        self.pane("w1", "claude", task=1, transcript=path)
        own = {"dated": "2027-01-01", "source": "s", "models": {"nova-1": [1, 1, 1, 1]}}
        data = spend.collect(self.run_folder(config={"spend_weights": own}))
        self.assertEqual((data["weights"]["dated"], data["rows"][0]["share"]), ("2027-01-01", 1.0))

    def listing(self, folder):
        return sorted((path.name, path.stat().st_size, path.stat().st_mtime_ns) for path in folder.iterdir())

    def test_reading_changes_nothing_in_the_run_folder(self):
        self.both_vendors()
        folder = self.run_folder()
        before = self.listing(folder)
        spend.report("one")
        spend.report(None)  # Choosing a run must not open any for writing either.
        self.assertEqual(self.listing(folder), before)

    def test_a_live_database_is_read_with_its_unmerged_log(self):
        self.both_vendors()
        folder = self.run_folder(status="active")
        writer = sqlite3.connect(folder / "state.db", isolation_level=None)
        self.addCleanup(writer.close)
        writer.execute("UPDATE kv SET value='\"stopped\"' WHERE key='status'")  # Still only in state.db-wal.
        self.assertEqual(spend.collect(folder)["status"], "stopped")

    def test_a_run_of_an_older_version_in_an_engine_without_assets(self):
        path = self.claude_log("c", claude_line(1_000_001, "m1"))
        folder = self.root / "runs" / "old"
        folder.mkdir(parents=True)
        (folder / "run.json").write_text(json.dumps({"cwd": str(self.root), "goal": "g"}))
        db = sqlite3.connect(folder / "state.db")
        db.executescript(
            "CREATE TABLE kv (key TEXT, value TEXT); CREATE TABLE tasks (num INTEGER);"
            "CREATE TABLE panes (name TEXT, role TEXT, agent TEXT, task INTEGER, transcript TEXT, started REAL, seen REAL);"
            "INSERT INTO tasks VALUES (1);")
        db.execute("INSERT INTO panes VALUES ('w1','worker','claude',1,?,1000000,1000100)", (path,))
        db.commit()
        db.close()
        shutil.copytree(SKILL / "scripts", folder / "engine", ignore=shutil.ignore_patterns("__pycache__"))
        done = subprocess.run([sys.executable, "-B", str(folder / "engine" / "orch.py"), "spend", "old", "--json"],
                              capture_output=True, text=True, cwd=self.root)
        self.assertEqual(done.returncode, 0, done.stderr)
        row = json.loads(done.stdout)["rows"][0]
        self.assertEqual((row["role"], row["calls"], row["share"]), ("building", 1, 1.0))

    def test_an_unreadable_state_says_so_without_quoting(self):
        folder = self.root / "runs" / "broken"
        folder.mkdir(parents=True)
        (folder / "run.json").write_text("{}")
        (folder / "state.db").write_text(SECRET * 100)
        with self.assertRaises(spend.Problem) as refused:
            spend.report("broken")
        self.assertEqual(str(refused.exception), "Cannot read the state of broken.")
        with self.assertRaises(spend.Problem):
            spend.report("nobody")


class KindTests(unittest.TestCase):
    def test_only_a_command_that_begins_by_waiting_counts_as_waiting(self):
        for tools in ('"Bash" sleep 60; tail out.txt ', '"Bash" cd /work && sleep 5 ',
                      '"Bash" until grep -q "^OK" log; do sleep 5; done ', 'write_stdin {"session_id": 7}',
                      'exec text(await tools.exec_command({cmd:`rtk proxy sleep 30`}))', 'sleep {"duration_ms":10000}',
                      "exec text(await tools.exec_command({cmd:'rtk sleep 20'}))"):
            self.assertEqual(spend.kind(tools), "wait or poll", tools)
        for tools in ('"Bash" . ./env.sh; ./tap Submit; sleep 8; ./shot a.png ',
                      '"Bash" echo "sleep 30" ', '"Bash" while read item; do deploy "$item"; sleep 2; done ',
                      '"Bash" ./start.sh && sleep 20 && cat server.pid '):
            self.assertNotEqual(spend.kind(tools), "wait or poll", tools)


if __name__ == "__main__":
    unittest.main()
