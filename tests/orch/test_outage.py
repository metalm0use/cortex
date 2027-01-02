"""Nothing important is lost when an agent, the engine or the power goes."""

import json
import os
import io
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

import test_engine
from test_engine import orch, panes, supervisor
import lessons  # noqa: E402  (test_engine put the engine scripts on the path)
import store  # noqa: E402

# test_engine removes its base class from the module, so take it from a child.
EngineTest = test_engine.MailTests.__base__

CAUSE = "the hang is the lock taken in store.py, not tmux. " * 12  # Well past the 300 characters a status line keeps.
REPORT = """All done.

## Worth remembering

- `uv` needs --editable here.
- A fence hides headings:
```sh
## not a heading
```
### a sub-heading stays
with its text.

## Continue from here

Nothing left.
"""


class Trace:
    """Every statement, flush and rename, in the order they happened."""

    def __init__(self, test):
        self.events = []
        connect, fsync, replace, sync = sqlite3.connect, os.fsync, os.replace, os.sync

        def traced(*args, **kwargs):
            db = connect(*args, **kwargs)
            db.set_trace_callback(lambda sql: self.events.append(("sql", id(db), " ".join(sql.split()))))
            self.open.append(db)  # So that no two connections ever share an id.
            return db

        def flushed(handle):
            self.events.append(("fsync", os.readlink(f"/proc/self/fd/{handle}")))
            fsync(handle)

        def renamed(old, new, *args, **kwargs):
            self.events.append(("replace", str(new)))
            replace(old, new, *args, **kwargs)

        def everything():
            self.events.append(("sync",))
            sync()

        self.open = []
        for target, name, value in ((store.sqlite3, "connect", traced), (os, "fsync", flushed), (os, "replace", renamed),
                                    (os, "sync", everything)):
            patcher = patch.object(target, name, value)
            patcher.start()
            test.addCleanup(patcher.stop)

    def commits(self) -> list[tuple[bool, str, int, int]]:
        """(FULL, what it wrote, connection, where in the events) for each commit."""
        level, open_, found = {}, {}, []
        for at, event in enumerate(self.events):
            if event[0] != "sql":
                continue
            _, db, sql = event
            if sql.startswith("PRAGMA synchronous="):
                level[db] = sql.endswith("FULL")
            elif sql.startswith("BEGIN"):
                open_[db] = []
            elif sql == "COMMIT":
                found.append((level.get(db, False), "\n".join(open_.pop(db)), db, at))
            elif sql == "ROLLBACK":
                open_.pop(db, None)
            elif sql.split()[0] in ("INSERT", "UPDATE", "DELETE"):
                if db in open_:
                    open_[db].append(sql)
                else:
                    found.append((level.get(db, False), sql, db, at))
        return found


class DurableTests(EngineTest):
    def setUp(self):
        super().setUp()
        self.trace = Trace(self)
        self.run_ = store.Run(self.run_.dir)  # Traced from here on.
        self.watch = supervisor.Supervisor(self.run_)

    def assertOnDisk(self, *fragments):
        """The commit that carries these is FULL, or the same connection flushes straight after it."""
        commits = self.trace.commits()
        for index, (full, wrote, db, _) in enumerate(commits):
            if all(fragment in wrote for fragment in fragments):
                if full:
                    return
                after = [(f, w) for f, w, other, _ in commits[index + 1:] if other == db]
                if after and after[0][0] and "'synced'" in after[0][1]:
                    return
                self.fail(f"committed without a flush: {fragments}\n{wrote}")
        self.fail(f"never committed: {fragments}")

    def running(self):
        num = self.add("work")
        self.until(lambda: self.heard("w1").endswith("\n\n"), "w1 is in its turn")  # Its prompt hook has run.
        self.trace.events.clear()
        return num

    def clear(self):
        self.trace.events.clear()

    def test_a_durable_part_of_an_ordinary_transaction_is_flushed_after_it(self):
        with self.run_.tx():
            self.run_.set("plain", 1)
            self.run_.send("orch", "w1", "hello")
        self.assertEqual([full for full, *_ in self.trace.commits()], [False, True])
        self.clear()
        with self.run_.tx():
            self.run_.set("plain", 2)
        self.assertEqual([full for full, *_ in self.trace.commits()], [False])

    def test_full_is_set_before_begin_and_restored_when_the_body_raises(self):
        with self.assertRaises(KeyError), self.run_.tx(durable=True):
            self.run_.set("lost", 1)
            raise KeyError
        said = [event[2] for event in self.trace.events if event[0] == "sql"]
        self.assertLess(said.index("PRAGMA synchronous=FULL"), said.index("BEGIN IMMEDIATE"))
        self.assertEqual(said[-1], "PRAGMA synchronous=NORMAL")
        self.assertEqual(self.run_.db.execute("PRAGMA synchronous").fetchone()[0], 1)
        self.clear()
        with self.assertRaises(KeyError), self.run_.tx():
            self.run_.keep()
            raise KeyError
        with self.run_.tx():
            self.run_.set("next", 1)
        self.assertEqual([full for full, *_ in self.trace.commits()], [False])

    def test_taking_mail_is_flushed_but_an_empty_box_is_not(self):
        self.run_.take("w1")
        self.assertNotIn(True, [full for full, *_ in self.trace.commits()])
        num = self.running()
        self.run_.send(f"T{num}", "user", "use blue")
        self.clear()
        self.cli("inbox", pane="w1")
        self.assertOnDisk("UPDATE messages SET delivered")
        self.clear()
        self.run_.turn_done("w1")  # The hooks and the Codex notice end a turn this way.
        self.assertOnDisk("UPDATE messages SET handled")

    def test_words_progress_and_typing_are_flushed(self):
        num = self.running()
        self.cli("say", f"T{num}", "use blue")
        self.assertOnDisk("INSERT INTO messages", "use blue")
        self.cli("say", f"T{num}", "stop", "--now")
        self.assertOnDisk("'typing'")
        self.cli("progress", "half done", pane="w1")
        self.assertOnDisk("UPDATE tasks SET", "half done")
        with patch.dict(os.environ, {"CORTEX_ORCH_PANE": "orch-g1"}), self.run_.tx():  # As a hook runs it.
            orch.on_prompt(self.run_, self.orch_pane(), {"prompt": "please keep the old name"})
        self.assertOnDisk("INSERT INTO messages", "keep the old name")

    def test_report_accept_and_cancel_are_flushed(self):
        num = self.running()
        self.cli("report", "done", "-m", "all good", pane="w1")
        self.assertEqual(self.code, 0)
        self.assertOnDisk("UPDATE tasks SET", "'review'")
        self.cli("revise", f"T{num}", "use tabs", pane="orch-g1")
        self.assertOnDisk("UPDATE tasks SET", "use tabs")
        self.cli("cancel", f"T{num}", pane="orch-g1")
        self.assertOnDisk("UPDATE tasks SET", "'cancelled'")
        other = self.add("report")
        self.until(lambda: self.status(other) == "review", "it reports")
        self.clear()
        self.cli("accept", f"T{other}", pane="orch-g1")
        self.assertOnDisk("UPDATE tasks SET", "'accepted'")

    def test_questions_answers_and_rotation_are_flushed(self):
        self.ask("Keep the old flag?")
        self.assertOnDisk("'decisions'", "Keep the old flag?")
        self.clear()
        self.cli("decide", "Q1", "drop", "it")
        # One commit for both: an answer the lead never hears of is as good as lost.
        self.assertOnDisk("'decisions'", "INSERT INTO messages", "drop it")
        self.clear()
        self.cli("settle", "Where do we keep state?", "--option", "SQLite: for one file, against a schema, no limits", "--option",
                 "Files: for plain reading, against races, no limits", "--pick", "SQLite", "--why", "a spike", "--undo",
                 "replace one module", pane="orch-g1")
        self.assertOnDisk("'decisions'", "Where do we keep state?")
        note = self.temp / "handoff.md"
        note.write_text("state " * 50)
        self.clear()
        self.cli("rotate", "--handoff", str(note), pane="orch-g1")
        self.assertOnDisk("'rotation'")

    def test_a_park_is_flushed(self):
        num = self.running()
        other = self.add("report")
        self.clear()
        self.cli("park", f"T{num}", "--until", f"T{other}", pane="orch-g1")
        self.assertOnDisk("UPDATE tasks SET", "parking")
        queued = self.add("report")
        self.clear()
        self.cli("park", f"T{queued}", pane="orch-g1")
        self.assertOnDisk("UPDATE tasks SET", "'parked'")

    def test_a_due_time_set_with_a_finding_is_flushed(self):
        self.running()
        self.cli("progress", "--found", "the cause", "--next", "15m", pane="w1")
        self.assertOnDisk("UPDATE tasks SET", "due")

    def test_what_the_user_types_to_the_lead_is_whole_and_flushed_at_once(self):
        typed = "x" * 6000 + " the last instruction"
        hook = {"hook_event_name": "UserPromptSubmit", "prompt": typed}
        self.clear()
        with patch.dict(os.environ, {"CORTEX_ORCH_PANE": "orch-g1"}), patch.object(sys, "stdin", io.StringIO(json.dumps(hook))), \
                patch.object(orch, "ensure_supervisor"), patch.object(sys, "stdout", io.StringIO()):
            orch.cmd_hook(type("Args", (), {"run": self.run_.name})())
        self.assertEqual(self.run_.row("SELECT body FROM messages WHERE sender='user'")["body"], typed)
        full = [full for full, wrote, *_ in self.trace.commits() if "INSERT INTO messages" in wrote]
        self.assertEqual(full, [True])  # Not a plain commit with a flush after it.

    def test_finish_is_flushed(self):
        self.cli("finish", "all done", pane="orch-g1")
        self.assertOnDisk("'finished_at'", "'status'", "finished")

    def test_a_run_that_cannot_be_read_is_named_and_the_others_go_on(self):
        home = self.run_.dir.parent
        for name, config, state in (("bad-json", "{", None), ("bad-db", '{"cwd": "/", "goal": "g"}', "not a database " * 100)):
            (home / name).mkdir()
            (home / name / "run.json").write_text(config)
            if state:
                (home / name / "state.db").write_text(state)
        said = self.cli("list")
        self.assertEqual(self.code, 0, said)
        for name in (self.run_.name, "bad-json: left out", "bad-db: left out"):
            self.assertIn(name, said)
        with patch.object(orch.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, '{"run": "good", "did": ""}', "")):
            (self.run_.dir / "engine").mkdir(exist_ok=True)
            found = {line["run"]: line for line in orch.patrol_all()}
        self.assertIn("good", found)
        self.assertIn("cannot be read", found["bad-db"]["error"])
        self.assertIn("cannot be read", found["bad-json"]["error"])
        passes = []
        with patch.object(orch, "patrol_all", lambda: passes.append(1)), \
                patch.object(orch.time, "sleep", lambda _: self.run_.set("status", "stopped")):
            orch.cmd__watch(None)
        self.assertEqual(passes, [1])  # The watcher runs on beside the broken ones.

    def test_the_merge_record_is_flushed_after_git_is(self):
        work = self.temp / "work"
        git = ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "start"], check=True)
        for key, value in (("user.name", "t"), ("user.email", "t@example.invalid")):
            subprocess.run([*git, "config", key, value], check=True)
        num = self.add("commit", "--worktree")
        self.until(lambda: self.status(num) == "review", "it reports")
        self.cli("accept", f"T{num}", pane="orch-g1")
        self.clear()
        self.run_.set(f"merge.{num}", "asked")
        self.watch.merge_asked()
        self.assertEqual(self.run_.task(num)["worktree"], 0, self.run_.get(f"merge.{num}"))
        record = (f"'kept.{num}'", "UPDATE tasks SET")  # The record and the task, in one FULL commit.
        self.assertOnDisk(*record)
        at = next(at for full, wrote, _, at in self.trace.commits() if full and all(part in wrote for part in record))
        self.assertIn(("sync",), self.trace.events[:at])  # Git's objects and refs first.

    def test_files_are_on_disk_before_the_report_that_points_at_them(self):
        num = self.running()
        text = self.temp / "report.md"
        text.write_text("done\n\n## Continue from here\n\nnothing\n")
        self.cli("report", "done", "-m", "all good", "--file", str(text), pane="w1")
        events, folder = self.trace.events, self.run_.task_dir(num)
        commit = next(at for full, wrote, _, at in self.trace.commits() if full and "'review'" in wrote)
        for name in ("report.md", "handoff.md"):
            renamed = events.index(("replace", str(folder / name)))
            temp = next(at for at, event in enumerate(events) if event[0] == "fsync" and f"/.{name}." in event[1])
            listed = next(at for at in range(renamed, len(events)) if events[at] == ("fsync", str(folder)))
            self.assertLess(temp, renamed)
            self.assertLess(listed, commit)
        self.assertLess(events.index(("sync",)), commit)  # What the worker and Git wrote themselves.

    def test_progress_findings_and_a_written_up_report_are_flushed(self):
        num = self.running()
        folder = self.run_.task_dir(num)
        self.cli("progress", "half done", "--found", "the cause", pane="w1")
        for name in ("progress.md", "findings.md"):
            self.assertIn(("fsync", str(folder / name)), self.trace.events)
        silent = self.add("nothing")
        self.until(lambda: self.status(silent) == "review", "the silent worker is written up")
        self.assertIn(("replace", str(self.run_.task_dir(silent) / "report.md")), self.trace.events)

    def test_new_folders_are_flushed_and_copies_of_the_state_are_not(self):
        path = self.temp / "new" / "deeper" / "file"
        store.write_atomic(path, "x")
        flushed = [event[1] for event in self.trace.events if event[0] == "fsync"]
        self.assertEqual(flushed[:2], [str(self.temp), str(self.temp / "new")])
        self.assertEqual(flushed[-1], str(path.parent))
        self.clear()
        self.add("report")
        self.until(lambda: self.status(1) == "review", "a whole task goes by")
        flushed = " ".join(event[1] for event in self.trace.events if event[0] == "fsync")
        for name in ("screen.txt", "contract.json", "README.md", "now.json", "settings.json", "launch.sh"):
            self.assertNotIn(name, flushed)

    def test_once_a_minute_a_change_is_flushed_and_nothing_is_not(self):
        def passes(at):
            self.clear()
            self.watch.now = at
            self.watch.flush_state()
            return [full for full, wrote, *_ in self.trace.commits() if "'synced'" in wrote]

        self.assertEqual(passes(1000), [True])
        for key in ("heartbeat", "capacity", "strain", "patrolled"):
            self.run_.set(key, 123)
        self.assertEqual(passes(1100), [])
        self.run_.set("paused", True)  # An ordinary commit, which nobody flushed.
        self.assertEqual(passes(1130), [])  # Not yet a minute.
        self.assertEqual(passes(1200), [True])

    def test_the_pass_does_the_flushing(self):
        with patch.object(supervisor, "FLUSH_EVERY", 0):
            self.run_.set("paused", True)
            self.watch.tick()
        self.assertTrue([1 for full, wrote, *_ in self.trace.commits() if full and "'synced'" in wrote])


class CutOffTests(EngineTest):
    """The engine dies half way through a step, or something lands in the middle of one."""

    def lines(self):
        return [text for _, text in self.run_.get("typing", [])]

    def test_a_line_leaves_the_queue_only_once_it_was_typed(self):
        self.run_.set("typing", [["orch-g1", "use blue"]])
        with patch.object(panes, "ring", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.watch.deliver()
        self.assertEqual(self.lines(), ["use blue"])
        with patch.object(panes, "ring", return_value="rang") as ring:
            self.watch.deliver()
        self.assertEqual((ring.call_args.args[1], self.lines()), ("use blue", []))

    def test_a_line_added_while_it_types_stays(self):
        self.run_.set("typing", [["orch-g1", "first"]])

        def add(_pane, _text):
            self.run_.set("typing", [*self.run_.get("typing"), ["orch-g1", "second"]])
            return "rang"

        with patch.object(panes, "ring", add):
            self.watch.deliver()
        self.assertEqual(self.lines(), ["second"])

    def test_a_press_cut_off_is_reported_and_not_repeated(self):
        self.run_.set("keys", [["orch-g1", ["Down", "Enter"], "words"]])
        with patch.object(self.watch, "press", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.watch.deliver()
        with patch.object(self.watch, "press") as press:
            self.watch.deliver()
            self.watch.deliver()
        self.assertFalse(press.called)
        told = [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE sender='supervisor'")]
        self.assertEqual(len(told), 1, told)
        self.assertIn("Down Enter may not have been pressed", told[0])

    def reopened(self):
        """A task with a handoff whose session is about to be reopened."""
        self.run_.set("paused", True)
        num = self.add("idle")
        path = self.run_.task_dir(num) / "handoff.md"
        path.write_text("state of things\n")
        self.run_.set_task(num, session="the-session", parking=time.time())
        return num, path

    def start(self, num, **how):
        with patch.object(self.watch, "worth_reopening", return_value=True), patch.object(panes, "place", **how):
            self.watch.start(self.run_.task(num), self.run_.config["pools"]["sonnet"])

    def test_a_launch_that_fails_leaves_the_handoff(self):
        num, path = self.reopened()
        self.start(num, side_effect=RuntimeError("no room"))
        self.assertEqual((self.status(num), path.read_text()), ("queued", "state of things\n"))

    def test_the_reopened_session_takes_the_handoff_over_with_its_first_turn(self):
        num, path = self.reopened()
        self.start(num, return_value="%99")
        self.assertTrue(path.exists())  # The supervisor may die here, and the session never come up.
        self.run_.turn_done(self.run_.task(num)["pane"])
        self.assertFalse(path.exists())
        self.assertEqual(path.with_name("handoff-old.md").read_text(), "state of things\n")

    def test_a_handoff_written_in_that_turn_stays(self):
        num, path = self.reopened()
        self.start(num, return_value="%99")
        path.write_text("newer\n")
        self.run_.turn_done(self.run_.task(num)["pane"])
        self.assertEqual(path.read_text(), "newer\n")

    def test_a_park_that_fails_leaves_the_old_handoff(self):
        num = self.add("idle")
        self.until(lambda: self.status(num) == "running" and self.run_.pane("w1")["status"] == "idle", "it idles")
        path = self.run_.task_dir(num) / "handoff.md"
        path.write_text("from the pause before\n")
        log = store.Run.log

        def dies(run, kind, body):
            if "asked to park" in body:
                raise KeyboardInterrupt
            log(run, kind, body)

        with patch.object(store.Run, "log", dies), self.assertRaises(KeyboardInterrupt):
            self.cli("park", f"T{num}", pane="orch-g1")
        self.assertEqual(path.read_text(), "from the pause before\n")
        self.cli("park", f"T{num}", pane="orch-g1")  # Its worker has finished a turn, so now it goes.
        self.assertFalse(path.exists())

    def test_the_plan_of_a_new_lead_outlives_a_death_before_its_file(self):
        note = self.temp / "handoff.md"
        note.write_text("state " * 50)
        self.cli("rotate", "--handoff", str(note), pane="orch-g1")
        self.until(lambda: (self.run_.get("rotation") or {}).get("to"), "a successor starts")
        name = self.run_.get("rotation")["to"]
        with patch.object(supervisor, "write_atomic", side_effect=KeyboardInterrupt), \
                patch.object(orch, "write_atomic", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cli("ack", "--next", "read the parser and fix its lock", "--open", "none", pane=name)
        path = self.run_.dir / "handoffs" / f"{name}-start.md"
        self.assertEqual((self.run_.get("orch"), path.exists()), (name, False))
        self.watch = supervisor.Supervisor(store.find_run())
        self.watch.write_contracts()
        self.assertIn("read the parser and fix its lock", path.read_text())

    def test_no_report_slips_in_between_the_last_look_and_finished(self):
        other = store.Run(self.run_.dir)
        self.addCleanup(other.db.close)
        other.db.execute("PRAGMA busy_timeout=0")
        written, got = orch.write_atomic, []

        def meanwhile(path, *args, **kwargs):
            if path.name == "result.md":  # Past the look for lessons, before the run is finished.
                try:
                    lessons.copy(other, 1, "## Worth remembering\n\n- a late one\n")
                    got.append(True)
                except sqlite3.OperationalError:
                    got.append(False)
            written(path, *args, **kwargs)

        with patch.object(orch, "write_atomic", meanwhile):
            self.cli("finish", "all done", pane="orch-g1")
        self.assertEqual((got, self.run_.get("status")), ([False], "finished"))


class SuccessorTests(EngineTest):
    """A fake worker, the supervisor and the lead are each killed, and the next one is told what was left."""

    def working(self):
        num = self.add("work")
        self.until(lambda: self.heard("w1").endswith("\n\n"), "w1 is in its turn")  # Its prompt hook has run.
        return num, self.run_.task_dir(num)

    def lose_worker(self, keep_session=False):
        if not keep_session:  # Without one the next worker starts fresh.
            self.run_.set_pane("w1", session=None)
        panes.kill(self.run_.pane("w1")["pane_id"])

    def replacement(self, name="w2"):
        self.until(lambda: "prompt:" in self.heard(name), f"{name} starts")
        return self.heard(name)

    def test_brief_points_a_replacement_to_the_files_when_there_is_no_handoff(self):
        self.assertNotIn("No handoff", self.cli("brief"))
        self.run_.send("orch", "user", "keep the old entry point")
        self.assertIn("What the user said\n", self.cli("brief"))
        for name in ("decisions.md", "lessons.md"):
            (self.run_.dir / name).touch()
        self.run_.set("generation", 2)
        said = self.cli("brief")
        for piece in ("No handoff", "decisions.md", "lessons.md", "briefs and reports", "log.md",
                      "What the user said\n", "keep the old entry point"):
            self.assertIn(piece, said)

    def test_brief_dates_an_old_handoff(self):
        path = self.run_.dir / "handoffs" / "for-g2.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text("what g1 knew")
        with self.run_.tx():
            self.run_.set("generation", 3)
            self.run_.set("handoff", str(path))
            self.run_.set("handoff_at", 1234567890)
        said = self.cli("brief")
        self.assertIn(f"Handoff written {lessons.stamp(1234567890)}", said)
        self.assertIn(str(path), said)
        self.assertIn("log.md", said)

    def test_a_replacement_already_leads_and_needs_no_ack(self):
        self.run_.set_pane("orch-g1", exit_code=1)
        panes.kill(self.orch_pane()["pane_id"])
        self.until(lambda: "orch brief" in self.heard("orch-g2"), "another lead starts")
        prompt = self.heard("orch-g2")
        self.assertIn("crashed", prompt)
        self.assertIn("You already lead", prompt)
        self.assertNotIn("last handoff", prompt)
        self.assertIn("You already lead", self.cli("ack", pane="orch-g2"))
        self.assertEqual(self.code, 1)

    def test_a_fresh_worker_is_told_about_progress_and_findings(self):
        num, folder = self.working()
        self.cli("progress", "half done, the parser is left", pane="w1")
        self.cli("progress", "--found", CAUSE, pane="w1")
        self.lose_worker()
        said = self.replacement()
        self.assertIn(str(folder / "progress.md"), said)
        self.assertIn(str(folder / "findings.md"), said)
        self.assertIn(CAUSE.strip(), (folder / "findings.md").read_text())

    def test_nothing_is_named_that_is_not_there(self):
        self.working()
        self.lose_worker()
        said = self.replacement()
        self.assertNotIn("progress.md", said)
        self.assertNotIn("findings.md", said)

    def test_an_interrupted_session_is_told_too(self):
        _, folder = self.working()
        self.cli("progress", "--found", "a dead end", pane="w1")
        self.lose_worker(keep_session=True)
        said = self.replacement()
        self.assertIn("was interrupted", said)
        self.assertIn(str(folder / "findings.md"), said)

    def test_a_new_supervisor_tells_the_next_worker(self):
        _, folder = self.working()
        self.cli("progress", "--found", "the number is 40 ms", pane="w1")
        self.run_.set("paused", True)
        self.lose_worker()
        self.until(lambda: self.run_.task(1)["status"] == "queued", "the loss is noticed")
        # The supervisor dies here, with the task queued and no worker. A new one has only the disk.
        self.watch = supervisor.Supervisor(store.find_run())
        self.run_.set("paused", False)
        self.assertIn(str(folder / "findings.md"), self.replacement())

    def test_a_stopped_and_resumed_run_keeps_them(self):
        _, folder = self.working()
        self.cli("progress", "--found", "a decision", pane="w1")
        self.run_.set_pane("w1", session=None)
        self.cli("stop")
        self.cli("resume")
        self.assertIn(str(folder / "findings.md"), self.replacement())

    def test_a_finding_is_whole_and_leaves_where_it_stands_alone(self):
        num, folder = self.working()
        self.cli("progress", "reading the parser", pane="w1")
        before = self.run_.task(num)
        self.assertIn("findings.md", self.cli("progress", "--found", CAUSE, "--found", "and a second thing", pane="w1"))
        after = self.run_.task(num)
        self.assertEqual([after[key] for key in ("progress", "progressed", "due")],
                         [before[key] for key in ("progress", "progressed", "due")])
        found = (folder / "findings.md").read_text()
        self.assertIn(CAUSE.strip(), found)
        self.assertIn("and a second thing", found)
        self.assertNotIn(CAUSE[:40], (folder / "progress.md").read_text())
        self.assertRegex((folder / "progress.md").read_text(), r"^- \d{4}-\d\d-\d\d \d\d:\d\d reading the parser\n$")
        self.watch.tick()
        self.assertEqual(json.loads((folder / "contract.json").read_text())["files"]["findings"], str(folder / "findings.md"))
        self.run_.set_task(num, progress="moved")  # The index is written when a contract changes.
        self.watch.tick()
        self.assertIn(f"tasks/T{num}/findings.md", (self.run_.dir / "README.md").read_text())

    def test_the_worker_is_told_to_leave_memory_only_if_the_user_says_so(self):
        self.working()
        self.assertNotIn("memory tools", self.heard("w1"))
        self.run_.config["worker_memory"] = "report"
        self.lose_worker()
        said = self.replacement()
        self.assertIn("leave memory tools alone", said)
        self.assertIn("## Worth remembering", said)

    def test_the_default_setting_is_own(self):
        self.assertEqual(self.run_.config["worker_memory"], "own")


class LessonTests(EngineTest):
    def working(self, text=REPORT):
        num = self.add("work")
        self.until(lambda: self.heard("w1").endswith("\n\n"), "w1 is in its turn")  # Its prompt hook has run.
        self.file = self.temp / "report.md"
        self.file.write_text(text)
        return num

    def report(self, pane="w1", outcome="done"):
        return self.cli("report", outcome, "-m", "all good", "--file", str(self.file), pane=pane)

    def lessons(self):
        return [item["text"] for item in lessons.every(self.run_)]

    def page(self):
        path = self.run_.dir / "lessons.md"
        return path.read_text() if path.is_file() else ""

    def test_the_section_is_copied_with_task_and_time(self):
        num = self.working()
        self.report()
        self.assertEqual(len(self.lessons()), 2, self.lessons())
        self.assertIn("## not a heading", self.lessons()[1])
        self.assertIn("### a sub-heading stays", " ".join(self.lessons()))
        self.assertNotIn("Nothing left", self.page())
        self.assertRegex(self.page(), rf"## T{num}, \d{{4}}-\d\d-\d\d \d\d:\d\d: work task")

    def test_a_parked_task_leaves_its_lessons_too(self):
        self.working("handoff\n\n## Worth remembering\n\n- the port is taken at night\n")
        self.cli("report", "parked", "-m", "later", "--until", "2h", "--file", str(self.file), pane="w1")
        self.assertEqual(self.lessons(), ["- the port is taken at night"])

    def test_none_is_no_lesson(self):
        self.working("done\n\n## Worth remembering\n\nNone.\n\n## Continue from here\n\nx\n")
        self.report()
        self.assertEqual(self.lessons(), [])
        self.cli("finish", "done", "--force", pane="orch-g1")
        self.assertEqual(self.code, 0)

    def test_a_second_report_doubles_nothing_and_adds_what_is_new(self):
        num = self.working()
        self.report()
        self.cli("revise", f"T{num}", "again", pane="orch-g1")
        self.until(lambda: self.run_.task(num)["pane"] == "w2" and "prompt:" in self.heard("w2"), "w2 starts")
        self.file.write_text(REPORT.replace("## Continue", "- one more\n\n## Continue").replace("\n\n- one more", "\n- one more"))
        self.report("w2")
        self.assertEqual(self.page().count("--editable"), 1)
        self.assertEqual(self.page().count("- one more"), 1)

    def test_a_report_cut_off_before_its_commit_can_be_filed_again(self):
        num = self.working()
        log = store.Run.log

        def dies(run, kind, body):
            if kind == "report":
                raise KeyboardInterrupt
            log(run, kind, body)

        with patch.object(store.Run, "log", dies), self.assertRaises(KeyboardInterrupt):
            self.report()
        self.assertEqual((self.status(num), self.lessons()), ("running", []))
        self.report()
        self.assertEqual((self.status(num), len(self.lessons())), ("review", 2))

    def test_a_page_left_unwritten_is_written_by_the_supervisor(self):
        self.working()
        with patch.object(lessons, "write", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.report()  # Dies after the commit, before the page.
        self.assertEqual(self.page(), "")
        self.watch = supervisor.Supervisor(store.find_run())
        self.watch.tick()
        self.assertIn("--editable", self.page())

    def test_a_report_the_worker_only_wrote_is_read_too(self):
        num = self.add("nothing")
        (self.run_.task_dir(num) / "report.md").write_text(REPORT)
        self.until(lambda: self.status(num) == "review", "the silent worker is written up")
        self.assertEqual(len(self.lessons()), 2)

    def reported(self):
        num = self.working()
        self.report()
        self.cli("accept", f"T{num}", pane="orch-g1")
        return num

    def test_finish_shows_them_and_records_the_answer(self):
        self.reported()
        said = self.cli("finish", "all done", pane="orch-g1")
        self.assertEqual((self.code, self.run_.get("status")), (1, "active"), said)
        self.assertIn("--editable", said)
        self.assertIn("--remembered", said)
        self.assertFalse((self.run_.dir / "result.md").exists())
        self.cli("finish", "all done", "--remembered", "stored the uv one in ICM", pane="orch-g1")
        self.assertEqual((self.code, self.run_.get("status")), (0, "finished"))
        self.assertIn("stored the uv one in ICM", self.page())
        self.assertNotIn("lessons not stored", self.cli("list"))

    def test_it_refuses_only_once_and_the_list_marks_the_run(self):
        self.reported()
        self.cli("finish", "all done", pane="orch-g1")
        self.assertNotIn("lessons not stored", self.cli("list"))  # Not while the run goes on.
        self.cli("finish", "all done", pane="orch-g1")
        self.assertEqual(self.run_.get("status"), "finished")
        self.assertIn("2 lessons not stored", self.cli("list"))

    def test_an_answer_on_the_first_finish_closes_and_prints_unseen_lessons(self):
        self.reported()
        said = self.cli("finish", "all done", "--remembered", "kept in the project", pane="orch-g1")
        self.assertEqual((self.code, self.run_.get("status")), (0, "finished"), said)
        self.assertIn("--editable", said)
        answer, = self.run_.get("remembered")
        self.assertEqual((answer["said"], len(answer["keys"])), ("kept in the project", 2))
        self.assertEqual(lessons.waiting(self.run_), [])

    def test_the_same_lesson_names_all_its_tasks_once(self):
        first, second = self.add("report"), self.add("report")
        lessons.copy(self.run_, first, "## Worth remembering\n\n- Keep the socket.\n")
        lessons.copy(self.run_, second, "## Worth remembering\n\n1. KEEP   THE SOCKET.\n2. Keep the log.\n")
        lessons.write(self.run_)
        for said in (self.page(), lessons.for_brief(self.run_)):
            self.assertEqual(said.casefold().count("keep the socket."), 1, said)
            self.assertNotIn("KEEP   THE SOCKET", said)
            self.assertIn(f"T{first}, T{second}", said)
            self.assertIn("Keep the log.", said)

    def test_a_lesson_that_comes_later_is_asked_about_again(self):
        self.reported()
        self.cli("finish", "all done", pane="orch-g1")
        with self.run_.tx():
            self.run_.set("remembered", [{"at": 0, "said": "stored", "keys": [i["key"] for i in lessons.every(self.run_)]}])
        lessons.copy(self.run_, 1, "## Worth remembering\n\n- a late one\n")
        said = self.cli("finish", "all done", pane="orch-g1")
        self.assertEqual(self.code, 1, said)
        self.assertIn("a late one", said)
        self.assertNotIn("--editable", said)

    def test_force_is_still_asked_once(self):
        self.working()
        self.report()
        self.assertIn("--editable", self.cli("finish", "enough", "--force", pane="orch-g1"))
        self.cli("finish", "enough", "--force", pane="orch-g1")
        self.assertEqual(self.run_.get("status"), "finished")

    def test_a_new_lead_is_told(self):
        self.reported()
        self.cli("finish", "all done", pane="orch-g1")  # Refused, and then the lead dies.
        panes.kill(self.orch_pane()["pane_id"])
        self.until(lambda: "orch brief" in self.heard("orch-g2"), "another lead starts")
        said = self.cli("brief", pane="orch-g2")
        self.assertIn("Lessons not dealt with", said)
        self.assertIn("--editable", said)
        self.cli("finish", "all done", "--remembered", "stored", pane="orch-g2")
        self.assertNotIn("Lessons not dealt with", self.cli("brief"))


del EngineTest

if __name__ == "__main__":
    unittest.main()
