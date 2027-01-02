"""The contact is part of the run: noted without ever failing a command, counted apart, never against a limit."""

import io
import json
import os
import sqlite3
import time
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import test_spend
from test_spend import SECRET, claude_line, codex_count, codex_turn

import contact
import limits
import orch
import spend
import store

ME = "11111111-2222-3333-4444-555555555555"
OTHER = "99999999-8888-7777-6666-555555555555"
NOW = 1_000_000


class ContactTest(unittest.TestCase):
    pane = test_spend.SpendTest.pane
    claude_log = test_spend.SpendTest.claude_log
    codex_log = test_spend.SpendTest.codex_log
    run_folder = test_spend.SpendTest.run_folder

    def setUp(self):
        test_spend.SpendTest.setUp(self)
        env = patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.root / "claude")})
        env.start()
        self.addCleanup(env.stop)
        for name in (*orch.AGENT_MARKS, "CLAUDE_CODE_SESSION_ID", "CORTEX_ORCH_PANE"):
            os.environ.pop(name, None)

    def folder(self, name="one", status="finished", events=(NOW, NOW + 500), **config):
        folder = self.run_folder(name, status=status, config=config)
        with closing(sqlite3.connect(folder / "state.db")) as db, db:
            db.execute("INSERT OR REPLACE INTO kv VALUES ('status',?)", (json.dumps(status),))
            if status == "finished":
                db.execute("INSERT INTO kv VALUES ('finished_at',?)", (json.dumps(events[-1]),))
            db.executemany("INSERT INTO events (at,kind,body) VALUES (?,'x','x')", [(at,) for at in events])
        return folder

    def as_agent(self, ident=ME, **more):
        os.environ.update({"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": ident, **more})

    def noted(self, folder):
        return contact.recorded(folder)

    def run_orch(self, *words):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.argv", ["orch", *words]), redirect_stdout(out), redirect_stderr(err):
            code = orch.main()
        return code, out.getvalue(), err.getvalue()

    def session_log(self, ident, *lines, helpers=()):
        folder = self.root / "claude" / "projects" / "p"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{ident}.jsonl").write_text("\n".join(lines) + "\n")
        for number, helper in enumerate(helpers):
            path = folder / ident / "subagents" / f"agent-{number}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(json.dumps({**json.loads(line), "isSidechain": True}) for line in helper) + "\n")

    # -- noting --------------------------------------------------------------
    def test_who_is_noted(self):
        folder = self.folder(status="active")
        contact.note(folder, True, True)  # The user's own terminal.
        self.assertEqual(self.noted(folder), {})
        self.as_agent(CORTEX_ORCH_PANE="orch")
        contact.note(folder, True, True)
        self.assertEqual(self.noted(folder), {})
        del os.environ["CORTEX_ORCH_PANE"]
        os.environ["CORTEX_ORCH_RUN"] = str(folder)  # The run's own shim sets it for whoever uses it.
        contact.note(folder, True, True)
        self.assertEqual(list(self.noted(folder)), [f"claude:{ME}"])

    def test_a_pane_of_the_run_is_never_its_contact(self):
        self.pane("w1", "claude", session=ME)
        folder = self.folder()
        self.as_agent()
        contact.note(folder, True, False)
        self.assertEqual(self.noted(folder), {})

    def test_looking_by_name_does_not_make_a_contact_but_sending_does(self):
        folder = self.folder(events=(NOW, time.time()))  # Just finished.
        self.as_agent()
        for words in (("status", "one"), ("board",)):
            os.environ.pop("CORTEX_ORCH_RUN", None)
            contact.note(folder, False, True)
        self.assertEqual(self.noted(folder), {})
        contact.note(folder, True, True)
        first = self.noted(folder)[f"claude:{ME}"]
        with patch.object(contact.time, "time", return_value=time.time() + contact.AFTER + 60):
            contact.note(folder, False, True)  # Known by now, but far past the finish: the look moves nothing.
        self.assertEqual(self.noted(folder)[f"claude:{ME}"], first)

    def test_looking_at_this_folders_run_unnamed_does(self):
        folder = self.folder(status="active")
        self.as_agent()
        with patch("pathlib.Path.cwd", return_value=self.root):
            contact.note(folder, False, False)
        self.assertIn(f"claude:{ME}", self.noted(folder))

    def test_which_commands_send(self):
        args = orch.build_parser().parse_args
        self.assertIs(contact.sends("limit", args(["limit"])), False)
        self.assertIs(contact.sends("limit", args(["limit", "sonnet=1M"])), True)
        self.assertIs(contact.sends("status", args(["status"])), False)
        self.assertIs(contact.sends("say", args(["say", "hi"])), True)
        for command in ("report", "progress", "list", "ledger", "_hook", "boot", "patrol", "t3"):
            self.assertIsNone(contact.sends(command, None), command)

    def test_a_command_carried_out_notes_and_a_refused_one_does_not(self):
        folder = self.folder(status="active", pools={})
        self.as_agent()
        self.assertEqual(self.run_orch("accept", "T9")[0], 1)
        self.assertEqual(self.noted(folder), {})
        self.assertEqual(self.run_orch("limit", "--run", "one", "nopool=off")[0], 1)
        self.assertEqual(self.noted(folder), {})

    def test_noting_never_fails_a_command(self):
        folder = self.folder()
        self.as_agent()
        with patch.object(contact.sqlite3, "connect", side_effect=sqlite3.OperationalError("locked")):
            contact.note(folder, True, True)
        (folder / "run.json").write_text("not json")
        contact.note(folder, True, False)
        contact.note(self.root / "nowhere", True, True)

    def test_long_after_the_finish_nothing_is_noted_until_the_run_is_resumed(self):
        folder = self.folder()
        self.as_agent()
        contact.note(folder, True, True)  # Such as a merge a week later.
        self.assertEqual(self.noted(folder), {})
        with closing(sqlite3.connect(folder / "state.db")) as db, db:
            db.execute("UPDATE kv SET value='\"active\"' WHERE key='status'")  # finished_at stays.
        contact.note(folder, True, True)
        self.assertIn(f"claude:{ME}", self.noted(folder))

    def test_a_run_stopped_long_ago_is_not_looked_back_into(self):
        now = time.time()
        for name, last, known in (("old", now - 7 * 86400, False), ("fresh", now - 60, True)):
            folder = self.folder(name, status="stopped", events=(last - 500, last))
            self.as_agent()
            contact.note(folder, False, False)
            contact.note(folder, True, True)
            self.assertEqual(f"claude:{ME}" in self.noted(folder), known)

    def test_a_session_counts_from_its_first_command_unless_it_started_the_run(self):
        folder = self.folder(events=(NOW, NOW + 500))
        with closing(sqlite3.connect(folder / "state.db")) as db, db:
            db.execute("UPDATE kv SET value='\"active\"' WHERE key='status'")
        self.session_log(ME, claude_line(NOW + 10, "early"), claude_line(NOW + 400, "later"))
        self.session_log(OTHER, claude_line(NOW + 10, "starting"), claude_line(NOW + 400, "after"))
        self.as_agent(OTHER)
        contact.note(folder, True, True, starts=True)
        contact.note(folder, True, True)
        self.assertEqual(contact.count(folder)["rows"][0]["calls"], 2)
        with closing(sqlite3.connect(folder / "state.db")) as db, db:
            db.execute("UPDATE kv SET value=? WHERE key='contacts'",
                       (json.dumps({f"claude:{ME}": {"first": NOW + 300, "last": NOW + 450}}),))
        self.assertEqual(contact.count(folder)["rows"][0]["calls"], 1)

    # -- counting ------------------------------------------------------------
    def counted(self):
        """A finished run from NOW to NOW+500 with a contact noted last at NOW+600."""
        self.pane("w1", "claude", task=1, transcript=self.claude_log("w1", claude_line(NOW + 10, "pane-1")), seen=400)
        folder = self.folder(pools={"sonnet": {"agent": "claude", "model": "claude-sonnet-5"}})
        with closing(sqlite3.connect(folder / "state.db")) as db, db:
            db.execute("INSERT INTO kv VALUES ('contacts',?)",
                       (json.dumps({f"claude:{ME}": {"first": NOW, "last": NOW + 600}}),))
        self.session_log(
            ME, claude_line(NOW - 50, "before"), claude_line(NOW + 100, "c1", usage=(1, 0, 0, 2)),
            claude_line(NOW + 550, "tail", usage=(4, 0, 0, 8)), claude_line(NOW + 700, "after"),
            claude_line(NOW + 100, "pane-1"),  # Copied: counted with its pane.
            helpers=([claude_line(NOW + 200, "h1", usage=(16, 0, 0, 32)), claude_line(NOW + 100, "c1")],))
        return folder

    def test_contact_and_helpers_are_lines_of_their_own(self):
        folder = self.counted()
        data = spend.collect(folder)
        rows = {row["who"]: row for row in data["contact"]["rows"]}
        self.assertEqual((rows["contact"]["calls"], rows["contact"]["fresh"], rows["contact"]["output"]), (2, 5, 10))
        self.assertEqual((rows["contact's helpers"]["calls"], rows["contact's helpers"]["output"]), (1, 32))
        self.assertEqual(sum(row["calls"] for row in data["rows"]), 1)  # The run's own total has the pane alone.
        out = spend.text(data)
        self.assertIn("never counted against a limit", out)
        self.assertIn("counted in each", out)
        self.assertNotIn(SECRET, out + json.dumps(data))

    def test_never_counted_against_a_limit(self):
        folder = self.counted()
        run = store.Run(folder)
        run.set("limits", {"sonnet": {"limit": 1000.0, "stop": 1500.0, "by": "user"}})
        reading = limits.read(run.rows("SELECT * FROM panes"), "finished", run.config)
        self.assertEqual(reading["use"], limits.read(run.rows("SELECT * FROM panes"), "finished", run.config)["use"])
        used = reading["use"]["claude/sonnet"][0]
        code, out, err = self.run_orch("limit", "--run", "one")
        self.assertEqual(code, 0, err)
        self.assertIn("contact: ", out)
        self.assertIn("not counted against any limit", out)
        self.assertIn(limits.amount("claude", used, False), out)

    def test_a_session_named_by_hand_writes_nothing(self):
        folder = self.folder()
        self.session_log(OTHER, claude_line(NOW + 100, "x"), claude_line(NOW + 700, "y"))
        before = (folder / "state.db").read_bytes()
        code, out, err = self.run_orch("spend", "one", "--json", "--contact-session", OTHER)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["contact"]["rows"][0]["calls"], 1)  # Up to the finish, no further.
        self.assertEqual((folder / "state.db").read_bytes(), before)
        for wrong in ("*/../x", "0" * 36):
            code, out, err = self.run_orch("spend", "one", "--contact-session", wrong)
            self.assertEqual(code, 1)
            self.assertNotIn(SECRET, out + err)

    def test_a_codex_contact(self):
        folder = self.folder()
        self.codex_log(OTHER, codex_turn(), codex_count(NOW + 100, 100, 0, 10))
        rows = contact.count(folder, OTHER)["rows"]
        self.assertEqual((rows[0]["vendor"], rows[0]["calls"]), ("codex", 1))

    def test_a_log_that_is_not_there(self):
        folder = self.folder()
        with closing(sqlite3.connect(folder / "state.db")) as db, db:
            db.execute("INSERT INTO kv VALUES ('contacts',?)", (json.dumps({f"claude:{ME}": {"last": NOW}}),))
        self.assertIn("could not be read", " ".join(contact.lines(folder)))


if __name__ == "__main__":
    unittest.main()
