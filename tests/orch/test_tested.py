"""Tests run by code after a report: the result reaches lead and reviewer once, and stays tied to the files tested."""

import contextlib
import fcntl
import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_engine
from test_engine import orch, supervisor
import capacity  # test_engine put the engine scripts on the path.
import guard
import news
from store import all_runs

# test_engine deletes its base class so it is not collected as a test.
EngineTest = test_engine.WorkerTests.__bases__[0]
MB = capacity.MB
HOG = "import time; held = bytearray(b'x' * (16 << 20)); print('ready', flush=True); time.sleep(300)"


def alive(marker):
    """Processes whose command line names this, zombies left out."""
    found = []
    for folder in Path("/proc").glob("[0-9]*"):
        with contextlib.suppress(OSError, IndexError):
            if marker.encode() in (folder / "cmdline").read_bytes():
                if (folder / "stat").read_text().rsplit(")", 1)[1].split()[0] != "Z":
                    found.append(int(folder.name))
    return found


class TestedTest(EngineTest):
    # -- helpers
    def repo(self, folder=None):
        folder = folder or self.temp / "work"
        git = ["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "init", "-q"], check=True)
        (folder / "code.txt").write_text("one\n")
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-qm", "start"], check=True)

    def with_test(self, command, *extra):
        return self.add("report", "--test", command, *extra)

    def record(self, num, run=None):
        return (run or self.run_).get(f"testing.{num}")

    def result(self, num, run=None):
        return (run or self.run_).get(f"tested.{num}")

    def to_lead(self, run=None):
        return [row["body"] for row in (run or self.run_).rows(
            "SELECT body FROM messages WHERE dest='orch' AND sender<>'user' ORDER BY id")]

    def about(self, num):
        return [body for body in self.to_lead() if body.startswith(f"T{num} ")]

    def said(self, num, seconds=20):
        self.until(lambda: self.about(num), "the lead is told", seconds)
        for _ in range(5):
            self.watch.tick()
        self.assertEqual(len(self.about(num)), 1, self.about(num))
        return self.about(num)[0]

    def running(self, num):
        """Until its command runs."""
        self.until(lambda: (self.record(num) or {}).get("base") and Path(self.record(num)["base"] + ".log").exists()
                   and alive(f"marker-{num}"), "the command runs")
        return Path(self.record(num)["base"])

    def slow(self, num=1, seconds=60):
        """A command that can be found by name, with a child of its own."""
        return f"sleep {seconds} & {shlex.quote(sys.executable)} -c 'import time; time.sleep({seconds})' marker-{num}; wait"

    def brief_of_review(self, num):
        said = self.cli("check", f"T{num}")
        self.assertEqual(self.code, 0, said)
        task = self.run_.tasks()[-1]
        return (self.run_.task_dir(task["num"]) / "brief.md").read_text()

    def tree(self):
        return supervisor.files.state(self.run_, str(self.temp / "work"))

    def test_edit_test_and_brief_keep_the_engines_other_sections(self):
        dep = self.add("idle")
        command = "echo first\r\nprintf '```\n'"
        num = self.add("idle", "--test", command, "--after", f"T{dep}")
        brief = self.run_.task_dir(num) / "brief.md"
        text = brief.read_bytes().decode("utf-8")
        self.assertIn(f"````sh\n{command}\n````", text)
        self.assertIn("before you report", text)
        self.assertIn("in the task's folder", self.run_.get(f"tail.{num}"))
        source = self.temp / "new-brief.md"
        source.write_text("This is a different brief with enough words to be accepted by the engine.\n")
        self.cli("edit", f"T{num}", "--test", "echo second", "--test-time", "2m", "--brief", str(source), pane="orch-g1")
        self.assertEqual(self.code, 0)
        self.assertEqual(self.run_.get(f"test.{num}"), {"command": "echo second", "limit": 120})
        self.cli("edit", f"T{num}", "--brief", str(source))
        self.assertEqual(self.code, 0)
        text = brief.read_text()
        self.assertTrue(text.startswith(source.read_text()))
        self.assertIn("## Builds on", text)
        self.assertIn("## Where things go", text)
        self.assertIn("echo second", text)
        self.assertNotIn("echo first", text)
        self.assertEqual(text.count("## Tests"), 1)
        self.cli("edit", f"T{num}", "--no-test")
        self.assertEqual(self.code, 0)
        self.assertNotIn("## Tests", brief.read_text())
        self.assertEqual(brief.read_text().count("## Where things go"), 1)
        self.assertIsNone(self.run_.get(f"test.{num}"))

    def test_a_running_worker_gets_test_edits_as_task_mail(self):
        num = self.add("idle", "--test", "echo old")
        self.until(lambda: self.status(num) == "running", "the worker starts")
        task = self.run_.task(num)
        self.cli("edit", f"T{num}", "--test", "echo unauthorized", pane=task["pane"])
        self.assertNotEqual(self.code, 0)
        said = self.cli("edit", f"T{num}", "--test", "echo premature", "--brief", str(self.temp / "brief.md"))
        self.assertIn("only queued work", said)
        self.assertNotEqual(self.code, 0)
        self.assertEqual(self.run_.get(f"test.{num}")["command"], "echo old")
        self.cli("edit", f"T{num}", "--test", "echo changed")
        self.assertEqual(self.code, 0)
        self.cli("edit", f"T{num}", "--no-test")
        self.assertEqual(self.code, 0)
        mail = [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest=? ORDER BY id", f"T{num}")]
        self.assertIn("echo changed", mail[-2])
        self.assertIn("removed", mail[-1])

    def test_a_test_edit_needs_an_action_and_work_that_is_still_open(self):
        num = self.add("idle")
        with self.assertRaises(SystemExit) as refused:
            self.cli("edit", f"T{num}", "--no-test", "--test", "true")
        self.assertEqual(refused.exception.code, 2)
        for flags in ((), ("--test-time", "10m"), ("--no-test", "--test-time", "10m")):
            with self.subTest(flags=flags):
                self.cli("edit", f"T{num}", *flags)
                self.assertNotEqual(self.code, 0)
        for status in ("parked", "blocked", "accepted", "cancelled", "failed"):
            with self.subTest(status=status):
                self.run_.set_task(num, status=status)
                self.cli("edit", f"T{num}", "--test", f"echo {status}")
                self.assertEqual(self.code == 0, status in ("parked", "blocked"))
                self.assertIsNone(self.record(num))

    def test_what_a_test_command_decides_is_a_contacts(self):
        self.cli("ask", "Publish it?", "--kind", "publishing", "--name", "Release", "--action", "publish the made-up page",
                 "--pick", "allow", "--why", "w", "--undo", "u", "--only-you", "yours", pane="orch-g1")
        self.assertEqual(self.code, 0)
        engine = shlex.quote(str(Path(orch.__file__)))
        command = (f"CORTEX_ORCH_HOME={shlex.quote(os.environ['CORTEX_ORCH_HOME'])} {shlex.quote(sys.executable)} {engine} "
                   f"decide Q1 allow --run {self.run_.name}")
        with patch.dict(os.environ):  # As in the user's own terminal, which the run may have been started from.
            for mark in orch.AGENT_MARKS:
                os.environ.pop(mark, None)
            num = self.with_test(command)
            self.said(num)
        self.assertEqual("open", self.run_.get("decisions")["Q1"]["state"])
        self.assertIn("--said", (self.run_.task_dir(num) / "tests.md").read_text())

    def test_review_uses_a_new_command_even_after_a_result(self):
        num = self.with_test("echo first")
        self.said(num)
        path = self.run_.task_dir(num) / "tests.md"
        self.assertIn("echo first", path.read_text())
        self.cli("edit", f"T{num}", "--test", "echo second")
        self.assertEqual(self.code, 0)
        self.assertIsNone(self.result(num))
        self.assertFalse(path.exists())
        self.assertIn("due", self.cli("tests", f"T{num}"))
        self.until(lambda: (self.result(num) or {}).get("command") == "echo second", "the replacement passes")
        self.assertIn("echo second", path.read_text())
        self.cli("edit", f"T{num}", "--no-test")
        self.assertEqual(self.code, 0)
        self.assertIsNone(self.result(num))
        self.assertFalse(path.exists())

    def test_a_review_reported_without_a_test_can_get_one(self):
        num = self.add("report")
        self.said(num)
        self.cli("edit", f"T{num}", "--test", "echo added")
        self.assertEqual(self.code, 0)
        self.until(lambda: self.result(num), "the new command ends")
        self.assertEqual(self.result(num)["command"], "echo added")

    def test_edit_stops_a_running_test_and_ignores_its_late_result(self):
        num = self.with_test(self.slow())
        base = self.running(num)
        old = self.record(num)
        self.cli("edit", f"T{num}", "--test", "echo replacement")
        self.assertEqual(self.code, 0)
        with patch.object(orch.testrun.runner, "locked", return_value=False):
            orch.testrun.collect(self.watch, num, old)
        self.assertIsNone(self.result(num))
        self.assertNotEqual(old["id"], self.record(num)["id"])
        self.until(lambda: self.result(num) and not alive(f"marker-{num}"), "the old command stops and the replacement runs")
        self.assertEqual(self.result(num)["command"], "echo replacement")
        self.assertTrue(orch.testrun.runner.file(base, "stop").exists())

    def test_removing_a_due_test_releases_its_report_and_rejects_late_collection(self):
        num = self.with_test(self.slow())
        self.running(num)
        old = self.record(num)
        self.cli("edit", f"T{num}", "--no-test")
        self.assertEqual(self.code, 0)
        with patch.object(orch.testrun.runner, "locked", return_value=False):
            orch.testrun.collect(self.watch, num, old)
        self.assertIsNone(self.result(num))
        self.assertIsNone(self.record(num))
        self.assertIn("done: all good", self.said(num))
        self.assertIn("no test command", self.cli("tests", f"T{num}"))

    def test_a_test_added_and_removed_after_the_lead_was_told_does_not_tell_again(self):
        for test in (None, "echo first"):
            with self.subTest(test):
                num = self.with_test(test) if test else self.add("report")
                self.said(num)
                self.cli("edit", f"T{num}", "--test", "sleep 30")
                self.cli("edit", f"T{num}", "--no-test")
                for _ in range(3):
                    self.watch.tick()
                self.assertEqual(1, len(self.about(num)), self.about(num))

    def test_accept_reads_the_files_outside_its_transaction_and_says_when_the_result_changed(self):
        self.repo()
        for change in (False, True):
            with self.subTest(change):
                num = self.with_test("echo ok")
                self.said(num)
                real, seen = orch.testrun.files.state, []

                def slow(run, folder):
                    other = sqlite3.connect(run.dir / "state.db", timeout=0)
                    try:
                        other.execute("BEGIN IMMEDIATE")  # Others can write meanwhile.
                        if change:
                            other.execute("UPDATE kv SET value='null' WHERE key=?", (f"tested.{num}",))
                        other.commit()
                        seen.append(True)
                    finally:
                        other.close()
                    return real(run, folder)

                with patch.object(orch.testrun.files, "state", slow):
                    out = self.cli("accept", f"T{num}")
                self.assertEqual((0, [True], "accepted"), (self.code, seen, self.status(num)), out)
                self.assertEqual(change, "changed meanwhile" in out, out)
                self.assertEqual(not change, "Tests passed" in out, out)

    # -- 1: passed
    def test_a_pass_reaches_lead_and_reviewer_with_the_state_tested(self):
        self.repo()
        (self.temp / "work" / "new.txt").write_text("untracked\n")
        out = self.temp / "settings.txt"
        num = self.with_test(f"env > {shlex.quote(str(out))}; echo all of them pass")
        message = self.said(num)
        tree = self.tree()[:12]
        self.assertIn(f"T{num} done: all good", message)
        self.assertIn("Tests passed", message)
        self.assertIn(tree, message)
        self.assertNotIn("STALE", message)
        self.assertEqual(self.status(num), "review")
        self.assertIn("all of them pass", self.cli("tests", f"T{num}"))
        names = [line.split("=")[0] for line in out.read_text().splitlines()]
        self.assertIn("PATH", names)
        self.assertEqual([name for name in names if name.startswith(("CORTEX_ORCH_", "TMUX"))], [])
        self.until(lambda: "Tests passed" in self.heard("orch-g1"), "the wake brings it to the lead")
        brief = self.brief_of_review(num)
        self.assertIn("## Tests run by code", brief)
        self.assertIn(tree, brief)
        self.assertIn(f"run `orch tests T{num}`", brief)
        self.assertIn("still holds", self.cli("tests", f"T{num}"))

    def test_a_worktree_is_tested_where_the_work_is(self):
        self.repo()
        num = self.with_test("test -e code.txt", "--worktree")
        message = self.said(num)
        self.assertIn(supervisor.files.state(self.run_, self.run_.task(num)["cwd"])[:12], message)
        self.assertNotIn("STALE", self.cli("tests", f"T{num}"))

    def test_the_report_names_uncommitted_work_with_and_without_tests(self):
        self.repo()
        for args in ((), ("--test", "true")):
            with self.subTest(tested=bool(args)):
                num = self.add("idle", "--worktree", *args)
                self.until(lambda: self.status(num) == "running", "the worktree opens")
                task = self.run_.task(num)
                tree = Path(task["cwd"])
                (tree / "new.txt").write_text("untracked\n")
                self.cli("report", "done", "-m", "ready", pane=task["pane"])
                message = self.said(num)
                self.assertIn("uncommitted changes", message)
                self.assertIn(str(tree), message)
                self.assertIn(f"`orch accept T{num}` then `orch merge T{num}`", message)
                command = next(part for part in message.split("`") if part.startswith("git -C "))
                self.assertIn("?? new.txt", subprocess.check_output(shlex.split(command), text=True))

                git = ["git", "-C", str(tree), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
                subprocess.run([*git, "add", "new.txt"], check=True)
                subprocess.run([*git, "commit", "-qm", "commit before accepting"], check=True)
                self.assertIn("HEAD moved", self.cli("accept", f"T{num}"))
                self.assertEqual(self.status(num), "review")
                self.assertIn("accept again", message)
                self.assertIn("accepted", self.cli("accept", f"T{num}"))

        num = self.add("commit", "--test", "test -e made.txt", "--worktree")
        message = self.said(num)
        self.assertIn("Tests passed", message)
        self.assertNotIn("uncommitted changes", message)

    def test_with_a_check_uncommitted_work_is_told_with_the_verdict(self):
        self.repo()
        (self.run_.dir / "attack.json").write_text('{"findings": []}')
        for args in ((), ("--test", "true")):
            with self.subTest(tested=bool(args)):
                before = len(self.to_lead())
                num = self.add("idle", "--worktree", "--check", "auto", *args)
                self.until(lambda: self.status(num) == "running", "the worktree opens")
                task = self.run_.task(num)
                (Path(task["cwd"]) / "new.txt").write_text("untracked\n")
                self.cli("report", "done", "-m", "ready", pane=task["pane"])
                self.until(lambda: any("Verdict" in body for body in self.to_lead()[before:]), "the verdict arrives")
                told = self.to_lead()[before:]
                self.assertEqual(len(told), 1, told)
                self.assertIn("uncommitted changes", told[0])

    def test_a_check_waits_for_the_result_and_its_verdict_carries_it(self):
        self.repo()
        gate = self.temp / "gate"
        (self.run_.dir / "attack.json").write_text('{"findings": []}')
        num = self.with_test(f"while [ ! -e {gate} ]; do sleep 0.1; done", "--check", "auto")
        self.until(lambda: (self.record(num) or {}).get("base"), "the test runs")
        for _ in range(5):
            self.watch.tick()
        self.assertEqual(self.run_.rows("SELECT id FROM debates"), [])
        self.assertEqual(self.to_lead(), [])
        gate.touch()
        self.until(lambda: any("Verdict" in body for body in self.to_lead()), "the verdict arrives")
        self.assertIn("Tests passed", [body for body in self.to_lead() if "Verdict" in body][0])
        task = self.run_.tasks()[-1]
        self.assertIn(f"run `orch tests T{num}`", (self.run_.task_dir(task["num"]) / "brief.md").read_text())

    def test_the_next_owner_is_the_supervisor_and_a_later_task_is_told_where_to_look(self):
        num = self.with_test("sleep 30")
        later = self.add("report", "--after", f"T{num}")
        self.assertIn(f"orch tests T{num}", (self.run_.task_dir(later) / "brief.md").read_text())
        self.until(lambda: self.status(num) == "review", "it reports")
        self.assertEqual(self.run_.owner(self.run_.task(num))[0], "supervisor")
        self.assertIn("next: supervisor, run its tests", news.board_lines(self.run_)[f"T{num}"])

    # -- 2 and 3: failed
    def test_the_first_failure_goes_back_to_the_builder_and_not_to_the_lead(self):
        num = self.with_test("test -e fixed || { echo NOPE; exit 1; }")
        self.until(lambda: self.status(num) == "running" and self.run_.task(num)["pane"] == "w2", "it is sent back")
        feedback = (self.run_.task_dir(num) / "feedback.md").read_text()
        self.assertIn("NOPE", feedback)
        self.assertIn("exit status 1", feedback)
        self.assertEqual(self.to_lead(), [])
        (self.temp / "work" / "fixed").touch()
        self.cli("report", "done", "-m", "fixed now", pane="w2")
        message = self.said(num)
        self.assertRegex(message, r"^T1 done: (fixed now|all good)\n")  # The stand-in agent in w2 may report first.
        self.assertIn("Tests passed", message)
        self.assertRegex(message, r"They failed before \(exit status 1 after \d+s\) and it was sent back once\.")
        self.assertNotIn("Last lines:\nNOPE", message)

    def test_a_check_verdict_mentions_the_first_failure_without_a_separate_wake(self):
        self.repo()
        (self.run_.dir / "attack.json").write_text('{"findings": []}')
        num = self.with_test("test -e fixed || { echo NOPE; exit 1; }", "--check", "auto")
        self.until(lambda: self.status(num) == "running" and self.run_.task(num)["pane"] == "w2", "it is sent back")
        (self.temp / "work" / "fixed").touch()
        self.cli("report", "done", "-m", "fixed now", pane="w2")
        self.until(lambda: any("Verdict" in body for body in self.to_lead()), "the verdict arrives")
        self.assertEqual(self.about(num), [])
        verdict = next(body for body in self.to_lead() if "Verdict" in body)
        self.assertIn("They failed before (exit status 1", verdict)
        self.assertIn("sent back once", verdict)
        self.assertNotIn("Last lines:\nNOPE", verdict)

    def test_no_result_remembers_the_first_failure(self):
        num = self.with_test("exit 7")
        self.until(lambda: self.status(num) == "running" and self.run_.task(num)["pane"] == "w2", "it is sent back")
        self.cli("report", "done", "-m", "tried again", pane="w2")
        testing = self.record(num)
        self.run_.set(f"testing.{num}", {**testing, "lost": 1})
        orch.testrun.decide(self.run_, num, self.record(num), {
            "status": "no result", "why": "the process was lost", "log": str(self.temp / "missing.log"),
            "command": "exit 7", "tree": None, "moved": False,
        })
        message = self.said(num)
        self.assertIn("Tests gave no result", message)
        self.assertIn("They failed before (exit status 7", message)

    def test_the_second_failure_goes_to_the_lead_and_opens_no_check(self):
        num = self.with_test("echo NOPE; exit 1", "--check", "auto")
        self.until(lambda: self.status(num) == "running" and self.run_.task(num)["pane"] == "w2", "it is sent back")
        self.cli("report", "done", "-m", "tried again", pane="w2")
        message = self.said(num)
        self.assertIn("They failed before", message)
        self.assertIn("No check was opened", message)
        self.assertEqual(self.status(num), "review")
        self.assertEqual(self.run_.rows("SELECT id FROM debates"), [])
        self.assertIsNone(self.run_.get(f"checking.{num}"))
        # The lead's own revise starts the count again.
        self.cli("revise", f"T{num}", "once more")
        self.until(lambda: self.status(num) == "running" and self.run_.task(num)["pane"] == "w3", "it restarts")
        self.run_.db.execute("DELETE FROM messages")
        self.cli("report", "done", "-m", "third", pane="w3")
        self.until(lambda: self.status(num) == "running" and self.run_.task(num)["pane"] == "w4", "sent back again")
        self.assertEqual(self.to_lead(), [])

    def test_removing_the_test_after_a_second_failure_opens_the_requested_check(self):
        self.repo()
        (self.run_.dir / "attack.json").write_text('{"findings": []}')
        num = self.with_test("exit 3", "--check", "auto")
        self.until(lambda: self.status(num) == "running" and self.run_.task(num)["pane"] == "w2", "it is sent back")
        self.cli("report", "done", "-m", "tried again", pane="w2")
        self.assertIn("No check was opened", self.said(num))
        self.cli("edit", f"T{num}", "--no-test")
        self.assertEqual(0, self.code)
        self.assertEqual("auto", self.run_.get(f"checking.{num}"))
        self.until(lambda: self.run_.rows("SELECT id FROM debates WHERE task=?", num), "the requested check opens")

    def test_editing_a_retry_preserves_the_first_reports_note(self):
        num = self.add("idle", "--test", "exit 3")
        self.until(lambda: self.status(num) == "running", "the worker starts")
        first = self.run_.task(num)["pane"]
        self.cli("wait", "the release", "--time", "5m", "--run", "sleep 120", pane=first)
        self.cli("report", "done", "-m", "first report", pane=first)
        self.until(lambda: self.status(num) == "running" and self.run_.task(num)["pane"] != first, "it is sent back")
        self.cli("edit", f"T{num}", "--test", "true")
        pane = self.run_.task(num)["pane"]
        self.cli("report", "done", "-m", "second report", pane=pane)
        if self.status(num) == "running":  # The first report attempt may deliver the edit's task mail.
            self.cli("report", "done", "-m", "second report", pane=pane)
        message = self.said(num)
        self.assertIn("Tests passed", message)
        self.assertIn("its held command was still running and was stopped: sleep 120", message.lower())
        self.assertNotIn("They failed before", message)

    def test_a_command_that_cannot_be_started_is_a_failure_with_its_reason(self):
        folder = self.temp / "gone"
        folder.mkdir()
        num = self.with_test("true", "--cwd", str(folder))
        self.until(lambda: self.status(num) != "queued", "it starts")
        self.run_.set("brake_until", time.time() + 900)  # Nothing is tested until the folder is gone.
        self.until(lambda: self.status(num) == "review" and not self.run_.panes("worker"), "it reports and its pane closes")
        folder.rmdir()
        self.run_.set("brake_until", 0)
        self.until(lambda: self.result(num), "there is a result")
        self.assertEqual(self.result(num)["status"], "failed")
        self.assertIn("Could not start", self.result(num)["why"])

    # -- 4: stale
    def test_files_that_change_after_the_pass_make_it_stale_everywhere(self):
        self.repo()
        num = self.with_test("true")
        self.said(num)
        self.assertNotIn("STALE", self.cli("tests", f"T{num}"))
        (self.temp / "work" / "code.txt").write_text("two\n")
        self.assertIn("STALE", self.cli("tests", f"T{num}"))
        brief = self.brief_of_review(num)
        self.assertIn(f"run `orch tests T{num}`", brief)  # Written without reading the files.
        said = self.cli("tests", f"T{num}", pane=self.run_.tasks()[-1]["pane"])
        self.assertIn("STALE", said)
        self.assertNotIn("still holds", said)
        self.run_.db.execute("UPDATE debates SET outcome='pass'")
        said = self.cli("accept", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertIn("STALE", said)

    def test_a_command_that_changes_a_file_is_stale_from_the_start(self):
        self.repo()
        num = self.with_test("echo more >> code.txt")
        message = self.said(num)
        self.assertIn("STALE: the files changed while the tests ran", message)
        self.assertNotIn("still holds", message)

    def test_an_edit_git_was_told_to_ignore_makes_a_pass_stale(self):
        self.repo()
        work = self.temp / "work"
        (work / "other.txt").write_text("kept\n")
        subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag):
                (work / "code.txt").write_text("one\n")
                num = self.with_test("grep -q one code.txt")
                self.said(num)
                subprocess.run(["git", "-C", str(work), "update-index", f"--{flag}", "code.txt"], check=True)
                self.assertIn("still holds", self.cli("tests", f"T{num}"))  # A flag alone changes nothing.
                (work / "code.txt").write_text("two\n")
                said = self.cli("tests", f"T{num}")
                self.assertIn("STALE", said)
                self.assertNotIn("still holds", said)
                self.assertIn("STALE", self.cli("accept", f"T{num}"))
                subprocess.run(["git", "-C", str(work), "update-index", f"--no-{flag}", "code.txt"], check=True)

    def test_a_git_filter_that_hangs_does_not_hang_the_read(self):
        self.repo()
        work = self.temp / "work"
        (work / ".gitattributes").write_text("code.txt filter=hang\n")
        subprocess.run(["git", "-C", str(work), "config", "filter.hang.clean",
                        f"{shlex.quote(sys.executable)} -c 'import time; time.sleep(20)' marker-filter; cat"], check=True)
        (work / "code.txt").write_text("changed\n")
        began = time.monotonic()
        with patch.object(supervisor.files, "READ_SECONDS", 1):
            self.assertIsNone(self.tree())
        self.assertLess(time.monotonic() - began, 10)
        self.until(lambda: not alive("marker-filter"), "the filter is ended too", 5)

    def test_a_hung_runner_is_ended_though_its_task_has_no_test_any_more(self):
        self.repo()
        work = self.temp / "work"
        (work / ".gitattributes").write_text("code.txt filter=hang\n")
        subprocess.run(["git", "-C", str(work), "config", "filter.hang.clean",
                        f"touch {shlex.quote(str(self.temp / 'entered'))}; sleep 30; cat"], check=True)
        (work / "code.txt").write_text("changed\n")
        num = self.with_test("true")
        self.until(lambda: (self.temp / "entered").exists(), "the files are being read")
        base = Path(self.record(num)["base"])
        self.cli("cancel", f"T{num}")
        self.watch.now = time.time() + 86400
        supervisor.testrun.look(self.watch)
        self.until(lambda: not supervisor.testrun.runner.locked(base), "the runner is gone", 5)

    def test_no_git_is_run_for_a_reviewers_brief_or_a_verdict(self):
        self.repo()
        num = self.with_test("true")
        self.said(num)
        with patch.object(supervisor.files, "git", side_effect=AssertionError("Git in the supervisor's pass")):
            with self.run_.tx():
                brief = "\n".join(supervisor.testrun.for_review(self.run_, self.run_.task(num)))
                verdict = supervisor.testrun.on_verdict(self.run_, num)
        self.assertIn(f"run `orch tests T{num}`", brief)
        self.assertIn(f"`orch tests T{num}` says whether this still holds", verdict)

    def test_the_lead_is_not_told_to_skip_tests_on_the_runners_word(self):
        self.repo()
        num = self.with_test("true")
        self.until(lambda: (self.record(num) or {}).get("base"), "the test starts")
        base = self.record(num)["base"]
        end = time.time() + 15
        while supervisor.testrun.runner.locked(Path(base)):
            self.assertLess(time.time(), end)
            time.sleep(0.05)
        (self.temp / "work" / "code.txt").write_text("after the run\n")
        message = self.said(num)
        self.assertNotIn("No need to run", message)
        self.assertIn(f"`orch tests T{num}` says whether it still holds", message)

    # -- 5: one at a time
    def test_two_runs_test_one_at_a_time(self):
        log = self.temp / "order.log"
        command = f"echo in >> {log}; sleep 2; echo out >> {log}"
        first = self.with_test(command)
        other = self.temp / "other"
        other.mkdir()
        self.cli("start", "another goal", "--cwd", str(other), "--size", "medium", "--long", "--orch", "opus")
        second_run = next(run for run in all_runs() if run.name != self.run_.name)
        second_watch = supervisor.Supervisor(second_run)
        os.chdir(other)
        second = self.with_test(command)
        os.chdir(self.temp / "work")

        def both():
            second_watch.tick()
            return self.result(first) and self.result(second, second_run)

        self.until(both, "both are tested", 40)
        self.assertEqual(log.read_text().split(), ["in", "out", "in", "out"])

    # -- 6: time, loss, restarts
    def test_the_time_limit_is_a_failure_and_ends_everything(self):
        with patch.object(orch, "seconds", lambda _text: 2):
            num = self.with_test(self.slow(), "--test-time", "1m")
        self.until(lambda: self.result(num), "there is a result", 30)
        self.assertEqual(self.result(num)["status"], "failed")
        self.assertIn("time limit", self.result(num)["why"])
        self.assertEqual(alive("marker-1"), [])

    def test_a_lost_runner_runs_once_more_and_is_then_no_result(self):
        num = self.with_test(self.slow())
        seen = []
        for _ in range(2):
            self.until(lambda: self.record(num) and self.record(num)["base"] not in (None, *seen), "it starts")
            base = self.running(num)
            seen.append(str(base))
            launcher = base.parent / "launcher"
            os.kill(int(launcher.read_text().split()[0]), signal.SIGKILL)
        message = self.said(num)
        self.assertIn("no result", message)
        self.assertEqual(self.result(num)["status"], "no result")
        self.assertIsNone(self.run_.get(f"failed.{num}"))
        self.assertEqual(self.status(num), "review")
        self.assertEqual(alive("marker-1"), [])

    def test_a_restarted_supervisor_neither_repeats_nor_loses_the_result(self):
        count = self.temp / "count"
        num = self.with_test(f"echo x >> {count}; sleep 3; echo ok")
        self.until(lambda: count.exists(), "it runs")
        self.watch = supervisor.Supervisor(self.run_)  # While it runs.
        base = self.record(num)["base"]
        end = time.time() + 15
        while not Path(base + ".tested").exists():
            self.assertLess(time.time(), end)
            time.sleep(0.1)
        self.watch = supervisor.Supervisor(self.run_)  # After it ended, before anything was said.
        self.assertIn("Tests passed", self.said(num))
        self.assertEqual(count.read_text(), "x\n")

    def test_stopping_the_run_ends_the_command_and_it_is_run_again_after_resume(self):
        num = self.with_test(self.slow())
        self.running(num)
        self.run_.set("status", "stopped")
        end = time.time() + 15
        while alive("marker-1"):
            self.assertLess(time.time(), end, "the command goes on")
            time.sleep(0.1)
        self.run_.set("status", "active")
        first = self.record(num)["base"]
        self.until(lambda: self.record(num)["base"] not in (None, first), "it starts again")
        self.assertEqual(self.record(num)["lost"], 0)

    def test_what_a_lost_runner_left_is_ended_whatever_becomes_of_the_task(self):
        for action in (("accept",), ("revise", "differently"), ("cancel",)):
            with self.subTest(action[0]):
                self.run_.set("paused", False)
                num = self.add("report", "--test", self.slow(7))
                self.until(lambda: (self.record(num) or {}).get("base") and alive("marker-7"), "it runs")
                base = Path(self.record(num)["base"])
                self.run_.set("paused", True)
                os.kill(int((base.parent / "launcher").read_text().split()[0]), signal.SIGKILL)
                end = time.time() + 5
                while supervisor.testrun.runner.locked(base):
                    self.assertLess(time.time(), end)
                    time.sleep(0.02)
                self.cli(action[0], f"T{num}", *action[1:])  # Before the supervisor has looked.
                self.watch = supervisor.Supervisor(self.run_)  # And after it restarted.
                self.until(lambda: not alive("marker-7"), "what it started is ended", 10)
                self.until(lambda: not self.run_.rows("SELECT key FROM kv WHERE key LIKE 'ran.%' AND value<>'null'"),
                           "and forgotten", 5)
                if action[0] == "revise":
                    self.cli("cancel", f"T{num}")

    def test_a_drop_that_is_rolled_back_leaves_the_test_running(self):
        num = self.with_test(self.slow())
        base = self.running(num)
        with contextlib.suppress(RuntimeError), self.run_.tx():
            supervisor.testrun.drop(self.run_, num)
            raise RuntimeError("abort")
        self.assertTrue(self.record(num))
        self.assertFalse(Path(f"{base}.stop").exists())
        with patch.object(self.run_, "after", lambda act: None):  # Dies right after committing.
            with self.run_.tx():
                supervisor.testrun.drop(self.run_, num)
        self.assertFalse(Path(f"{base}.stop").exists())
        supervisor.testrun.look(self.watch)
        self.until(lambda: not alive("marker-1"), "the next pass stops it", 15)

    def test_a_database_error_does_not_end_the_watch_over_the_command(self):
        testrun = supervisor.testrun
        num = self.add("idle")
        base = self.temp / "injected"
        self.run_.set(f"testing.{num}", {"base": str(base)})
        testrun.runner.file(base, "spec").write_text(json.dumps(
            {"command": "sleep 2; echo through", "cwd": str(self.temp / "work"), "limit": 60}))
        get, calls = testrun.get, []

        def busy(*args):
            calls.append(1)
            if len(calls) == 3:
                raise sqlite3.OperationalError("database is locked")
            return get(*args)

        launcher = self.temp / "launcher"
        with patch.object(testrun, "get", busy):
            testrun.serve(self.run_.dir, num, base)
        launcher.unlink()
        self.run_.set(f"testing.{num}", None)
        self.assertGreaterEqual(len(calls), 3)
        self.assertIn("through", Path(f"{base}.log").read_text())
        self.assertEqual(json.loads(Path(f"{base}.tested").read_text())["code"], 0)

    def test_a_due_test_that_cannot_start_is_told_once_with_the_reason(self):
        patrol = self.run_.dir.parent.parent / "patrol"
        patrol.mkdir(exist_ok=True)
        handle = os.open(patrol / "tests.lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, handle)
        for blocker, words in (("lock", "test lock"), ("memory", "memory slot")):
            with self.subTest(blocker), patch.object(supervisor.testrun, "STARVED", 2):
                fcntl.flock(handle, fcntl.LOCK_EX if blocker == "lock" else fcntl.LOCK_UN)
                num = self.with_test("true")
                self.until(lambda: self.status(num) != "queued", "it starts")
                self.run_.set("brake_until", time.time() + 900)  # Nothing is tested before the case is set up.
                self.until(lambda: self.status(num) == "review" and not self.run_.panes("worker"), "its pane closes")
                slots = patch.object(supervisor.policy, "memory_slots", lambda *_: 0)
                with slots if blocker == "memory" else contextlib.nullcontext():
                    self.run_.set("brake_until", 0)
                    self.until(lambda: any("cannot" in body or "not been able" in body for body in self.about(num)),
                               "the lead is told", 20)
                    for _ in range(10):
                        self.watch.tick()
                    self.assertEqual(len(self.about(num)), 1, self.about(num))
                    self.assertIn(words, self.about(num)[0])
                    self.assertIsNone(self.record(num)["base"])
                    self.assertIsNone(self.result(num))
                    fcntl.flock(handle, fcntl.LOCK_UN)
                self.until(lambda: self.result(num), "it runs once nothing blocks it")

    # -- 7: the supervisor's pass
    def test_the_pass_stays_short_while_a_test_runs(self):
        num = self.with_test(self.slow())
        self.running(num)
        longest = 0.0
        for _ in range(10):
            began = time.monotonic()
            self.watch.tick()
            longest = max(longest, time.monotonic() - began)
        self.assertLess(longest, 2.0)
        self.assertTrue(alive("marker-1"))

    def test_nothing_is_tested_without_memory_to_spare(self):
        count = self.temp / "count"
        num = self.with_test(f"echo x >> {count}")
        self.until(lambda: self.status(num) != "queued", "it starts")
        with patch.object(supervisor.policy, "memory_slots", lambda *_: 0):
            self.until(lambda: self.status(num) == "review" and not self.run_.panes("worker"), "its pane closes")
            for _ in range(5):
                self.watch.tick()
            self.assertIsNone(self.record(num)["base"])
        self.assertIn("Tests passed", self.said(num))

    # -- 8: the brake
    def test_the_brake_stops_the_command_and_it_is_no_result(self):
        hogs = " & ".join(f"{shlex.quote(sys.executable)} -c {shlex.quote(HOG)} marker-1" for _ in range(5))
        num = self.with_test(f"{hogs} & wait")
        self.watch.guard = guard.Guard(self.run_.dir, 768 * MB, 384 * MB)
        for round_ in range(2):
            self.run_.set("brake_until", 0)
            before = (self.record(num) or {}).get("base")
            self.until(lambda: self.record(num) and self.record(num)["base"] not in (None, before), "it starts")
            base = self.running(num)
            end = time.time() + 15
            while Path(f"{base}.log").read_text().count("ready") < 5:
                self.assertLess(time.time(), end)
                time.sleep(0.05)
            runner_pid = int((base.parent / "launcher").read_text().split()[0])
            things = [thing for thing in guard.started(self.run_.dir, guard.table())[0] if thing["pane"] == f"T{num} tests"]
            self.assertEqual(len(things), 1)
            self.assertNotIn(runner_pid, things[0]["pids"])
            self.assertTrue(set(alive("marker-1")) <= set(things[0]["pids"]))
            with patch.object(capacity, "memory", lambda: (300 * MB, 4000 * MB)), patch.object(guard, "stalled", lambda: 0):
                for second in range(3):
                    self.watch.guard.look(1000 * round_ + 100 + second)
            self.assertEqual(alive("marker-1"), [])
            self.until(lambda: not self.record(num) or self.record(num)["base"] is None, "the runner's word is taken")
            self.assertIsNone(self.run_.get(f"failed.{num}"))
        self.assertEqual(self.result(num)["status"], "no result")
        self.assertIn("brake", self.result(num)["why"])
        self.assertTrue(any(f"started by T{num} tests" in body for body in self.to_lead()))
        self.assertFalse(any("Tests passed" in body or "Tests failed" in body for body in self.to_lead()))

    # -- 9: the lead acts while it runs
    def test_accept_revise_and_cancel_end_a_running_test(self):
        for action, status in ((("accept",), "accepted"), (("revise", "differently"), "queued"), (("cancel",), "cancelled")):
            with self.subTest(action[0]):
                num = self.add("report", "--test", self.slow(9))
                self.until(lambda: (self.record(num) or {}).get("base") and alive("marker-9"), "it runs")
                self.run_.set("paused", True)  # So a revised task waits and can be looked at.
                said = self.cli(action[0], f"T{num}", *action[1:])
                self.assertEqual(self.code, 0, said)
                if action[0] == "accept":
                    self.assertIn("had not finished", said)
                end = time.time() + 15
                while alive("marker-9"):
                    self.assertLess(time.time(), end, "the command goes on")
                    time.sleep(0.1)
                for _ in range(5):
                    self.watch.tick()
                self.assertEqual((self.status(num), self.record(num), self.result(num)), (status, None, None))
                self.assertEqual([body for body in self.to_lead() if "Tests " in body], [])
                if status == "queued":
                    self.cli("cancel", f"T{num}")
                self.run_.set("paused", False)

    # -- 10: without a test nothing changes
    def test_without_a_test_the_messages_are_as_before(self):
        num = self.add("report")
        self.until(lambda: self.to_lead(), "the lead is told")
        report = self.run_.task_dir(num) / "report.md"
        self.assertEqual(self.to_lead(), [f"T{num} done: all good\nReport: {report}"])
        self.assertEqual(self.run_.owner(self.run_.task(num))[0], "orch")
        said = self.cli("accept", f"T{num}")
        self.assertEqual(said, f"T{num} accepted\n")
        self.assertEqual(self.run_.rows("SELECT key FROM kv WHERE key LIKE 'test%'"), [])


del EngineTest

if __name__ == "__main__":
    unittest.main()
