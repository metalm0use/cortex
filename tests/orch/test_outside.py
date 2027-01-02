"""Work done outside the run, handed in: it goes to review like any report, and is no way round the checks."""

import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import test_engine
from test_engine import supervisor  # noqa: F401 - test_engine put the engine scripts on the path.

# test_engine deletes its base class so it is not collected as a test.
EngineTest = test_engine.WorkerTests.__bases__[0]
CONTACT = {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "11111111-2222-3333-4444-555555555555"}


class OutsideTest(EngineTest):
    def setUp(self):
        super().setUp()
        self.cli("pause")  # Queued tasks stay queued, so their work can be done elsewhere.
        self.work = self.temp / "work"
        self.git("init", "-q", "-b", "main")
        self.commit("code.txt", "one\n")
        self.report = self.temp / "outside.md"
        self.report.write_text("Did it by hand.\nChecked with cat.\n")

    def git(self, *args, folder=None):
        done = subprocess.run(["git", "-C", str(folder or self.work), "-c", "user.name=t", "-c",
                               "user.email=t@example.invalid", *args], check=True, capture_output=True, text=True)
        return done.stdout.strip()

    def commit(self, name, text, folder=None):
        ((folder or self.work) / name).write_text(text)
        self.git("add", "-A", folder=folder)
        self.git("commit", "-qm", name, folder=folder)
        return self.git("rev-parse", "HEAD", folder=folder)

    def contact(self, *args, **more):
        with patch.dict(os.environ, {**CONTACT, **more}):
            return self.cli(*args)

    def hand_in(self, num, *more, who=None):
        words = ("accept", f"T{num}", "--done-outside", str(self.report), *more)
        return self.contact(*words) if who is None else self.cli(*words, pane=who)

    def refused(self, num, words, *more):
        before = self.run_.task(num)
        said = self.hand_in(num, *more)
        self.assertEqual(self.code, 1, said)
        self.assertIn(words, said)
        self.assertEqual(self.run_.task(num), before)

    def to_lead(self):
        return [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest='orch' ORDER BY id")]

    def test_it_files_a_report_and_accepts_nothing(self):
        num = self.add("idle", "--claim", "code.txt")
        sha = self.commit("code.txt", "two\n")
        said = self.hand_in(num, "--commit", sha)
        self.assertEqual(self.code, 0, said)
        task = self.run_.task(num)
        self.assertEqual((task["status"], task["pane"], task["summary"]), ("review", None, "Did it by hand."))
        report = (self.run_.task_dir(num) / "report.md").read_text()
        self.assertIn("by the user's contact", report)
        self.assertIn(sha, report)
        self.assertEqual(self.run_.get(f"files.{num}"), [str(self.work / "code.txt")])
        self.assertIn("handed in from outside by the user's contact", (self.run_.dir / "log.md").read_text())
        self.assertTrue(any(f"T{num} was handed in from outside" in body for body in self.to_lead()))
        for words in (("accept", f"T{num}"), ("edit", f"T{num}", "--test", "true")):
            said = self.contact(*words)
            self.assertEqual(self.code, 1, said)
            self.assertIn("handed in from outside", said)
        # A made-up pane name, or the run's own command, does not make the contact the lead.
        said = self.contact("accept", f"T{num}", CORTEX_ORCH_PANE="nobody")
        self.assertEqual(self.code, 1, said)
        said = self.contact("accept", f"T{num}", CORTEX_ORCH_RUN=str(self.run_.dir))
        self.assertEqual(self.code, 1, said)
        self.refused(num, "in review already")
        said = self.cli("accept", f"T{num}", pane="orch-g1")
        self.assertEqual(self.code, 0, said)
        self.assertEqual(self.status(num), "accepted")

    def test_the_user_takes_it_in_their_terminal(self):
        num = self.add("idle")
        self.hand_in(num)
        self.assertIn("nobody knows which files", (self.run_.task_dir(num) / "report.md").read_text())
        said = self.cli("accept", f"T{num}")
        self.assertEqual(self.code, 0, said)

    def test_the_tests_run_and_the_check_opens(self):
        num = self.add("idle", "--test", "grep -q two code.txt", "--check", "sonnet")
        self.commit("code.txt", "two\n")
        self.hand_in(num)
        self.assertEqual(self.code, 0)
        self.assertIsNone(self.run_.get(f"checking.{num}"))  # Not before the tests.
        self.cli("pause", "--off")
        self.until(lambda: self.run_.get(f"tested.{num}") and len(self.run_.tasks()) > 1, "tests, then the check")
        self.assertEqual(self.run_.get(f"tested.{num}")["status"], "passed")
        self.assertEqual(self.run_.tasks()[-1]["kind"], "attack")

    def test_failed_tests_go_to_the_lead_and_send_nobody_to_work(self):
        num = self.add("idle", "--test", "false")
        self.hand_in(num)
        self.until(lambda: self.run_.get(f"tested.{num}"), "the tests end")
        self.assertEqual(self.status(num), "review")
        self.assertTrue(any("Tests failed" in body for body in self.to_lead()))

    def test_a_changed_test_of_handed_in_work_stays_outside(self):
        num = self.add("idle", "--test", "true")
        self.hand_in(num)
        said = self.cli("edit", f"T{num}", "--test", "false", pane="orch-g1")
        self.assertEqual(self.code, 0, said)
        self.until(lambda: self.run_.get(f"tested.{num}"), "the tests end")
        self.assertEqual(self.status(num), "review")

    def test_only_work_without_a_pane_that_nothing_holds(self):
        first = self.add("idle")
        after = self.add("idle", "--after", f"T{first}")
        self.refused(after, f"waits for T{first}")
        asked = self.add("idle")
        self.ask("Which way?", "--blocks", f"T{asked}")
        self.refused(asked, "waits for Q1")
        self.cli("pause", "--off")
        self.until(lambda: self.status(first) == "running", "the worker starts")
        self.refused(first, "orch park")
        self.run_.set_task(first, status="blocked")  # Blocked, but its pane has not closed yet.
        self.refused(first, "still has a pane")
        self.run_.set("status", "finished")
        self.refused(after, "finished")

    def test_not_for_reviews_or_declined_work(self):
        num = self.add("idle")
        self.run_.set_task(num, kind="attack")
        self.refused(num, "debate or check")
        other = self.add("idle")
        self.run_.set_task(other, status="blocked")
        self.run_.set(f"declined.{other}", {"pool": "sonnet", "reason": "no"})
        self.refused(other, "declined or refused")

    def test_what_an_outside_agent_changed_before_handing_in_is_said(self):
        first = self.add("idle")
        num = self.add("idle", "--after", f"T{first}", "--test", "grep -q two code.txt")
        self.contact("edit", f"T{num}", "--after", "", "--no-test")
        self.assertEqual(self.code, 0)
        brief = self.temp / "brief.md"
        brief.write_text("Change the word in code.txt from one to two, and nothing else; say how you checked it.\n")
        self.contact("edit", f"T{num}", "--brief", str(brief))
        self.assertEqual(self.code, 0)
        self.hand_in(num)
        self.assertEqual(self.code, 0)
        for text in ((self.run_.task_dir(num) / "report.md").read_text(), self.to_lead()[-1]):
            for words in ("outside the run's panes changed this task", "test command (was: grep -q two code.txt)",
                          f"prerequisites (were: T{first})", "its brief"):
                self.assertIn(words, text)
        self.cli("revise", f"T{num}", "again", pane="orch-g1")
        self.assertIsNone(self.run_.get(f"edited.{num}"))

    def test_changes_by_the_lead_or_the_user_are_not_remarked_on(self):
        num = self.add("idle", "--test", "true")
        self.cli("edit", f"T{num}", "--test", "false", pane="orch-g1")
        self.cli("edit", f"T{num}", "--no-test")
        self.hand_in(num)
        self.assertNotIn("orch edit", (self.run_.task_dir(num) / "report.md").read_text())

    def test_sending_work_back_does_not_rid_an_outside_agent_of_the_note(self):
        num = self.add("idle", "--test", "true")
        self.contact("edit", f"T{num}", "--no-test")
        self.run_.set_task(num, status="review")
        self.contact("revise", f"T{num}", "I do it by hand")
        self.assertEqual(self.code, 0)
        self.hand_in(num)
        self.assertIn("test command (was: true)", (self.run_.task_dir(num) / "report.md").read_text())

    def test_what_the_lead_or_the_user_sets_again_leaves_the_note(self):
        first = self.add("idle")
        for who in ("orch-g1", None):
            num = self.add("idle", "--after", f"T{first}", "--test", "true")
            self.contact("edit", f"T{num}", "--after", "", "--no-test")
            self.cli("edit", f"T{num}", "--test", "true", pane=who)
            self.assertEqual(self.run_.get(f"edited.{num}"), {"after": [f"T{first}"]})
            self.cli("edit", f"T{num}", "--after", "", pane=who)
            self.assertIsNone(self.run_.get(f"edited.{num}"))

    def test_handed_in_worktree_work_that_is_sent_back_says_where_to_work(self):
        num = self.add("idle", "--worktree")
        self.hand_in(num)
        for words in ("again", "and again"):  # Its brief speaks of a worktree for as long as it lives.
            self.cli("revise", f"T{num}", words, pane="orch-g1")
            feedback = (self.run_.task_dir(num) / "feedback.md").read_text()
            self.assertIn(f"Change it in {self.work}: what the brief says about your own worktree no longer holds", feedback)
            self.run_.set_task(num, status="review")

    def test_an_old_or_reused_commit_is_said_to_be_one(self):
        with patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2001-01-01T00:00:00Z"}):
            old = self.commit("old.txt", "x\n")
        first, second = self.add("idle"), self.add("idle")
        self.hand_in(first, "--commit", old)
        self.assertIn("It was made before this task was queued.", self.to_lead()[-1])
        self.hand_in(second, "--commit", old)
        said = f"made before this task was queued and already handed in for T{first}."
        self.assertIn(said, self.to_lead()[-1])
        self.assertIn(said, (self.run_.task_dir(second) / "report.md").read_text())
        third = self.add("idle")
        self.hand_in(third, "--commit", self.commit("new.txt", "y\n"))
        self.assertNotIn("It was", self.to_lead()[-1])

    def test_the_commit_must_be_in_the_branch(self):
        num = self.add("idle")
        self.git("checkout", "-q", "-b", "aside")
        aside = self.commit("aside.txt", "x\n")
        self.git("checkout", "-q", "main")
        self.refused(num, "not in the history of main", "--commit", aside)
        self.refused(num, "No commit", "--commit", "0" * 40)
        self.refused(num, "No commit", "--commit=--all")
        self.report.write_text(" \n")
        self.refused(num, "empty")
        said = self.cli("accept", f"T{num}", "--commit", aside)
        self.assertIn("--commit goes with --done-outside", said)

    def test_a_worktree_task_that_never_started_is_tested_in_the_checkout(self):
        num = self.add("idle", "--worktree", "--test", "grep -q two code.txt")
        sha = self.commit("code.txt", "two\n")
        self.hand_in(num, "--commit", sha)
        task = self.run_.task(num)
        self.assertEqual((task["worktree"], task["cwd"]), (0, str(self.work)))
        self.until(lambda: self.run_.get(f"tested.{num}"), "the tests end")
        self.assertEqual(self.run_.get(f"tested.{num}")["status"], "passed")
        self.cli("accept", f"T{num}")
        self.assertEqual(self.code, 0)

    def test_a_worktree_with_work_of_its_own_is_not_left_behind(self):
        self.cli("pause", "--off")
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "the worker starts")
        tree = Path(self.run_.task(num)["cwd"])
        self.run_.set_pane(self.run_.task(num)["pane"], status="dead")
        self.run_.set_task(num, status="failed")
        (tree / "new.txt").write_text("x\n")
        self.refused(num, "holds work")
        self.commit("new.txt", "x\n", folder=tree)
        self.refused(num, "holds work")
        self.git("merge", "-q", f"orch/{self.run_.name}/T{num}")
        said = self.hand_in(num)
        self.assertEqual(self.code, 0, said)
        self.assertEqual(self.run_.task(num)["cwd"], str(self.work))

    def test_others_claims_are_named_and_its_own_go_with_acceptance(self):
        other = self.add("idle", "--claim", "code.txt")
        self.cli("pause", "--off")
        self.until(lambda: self.status(other) == "running", "the holder starts")
        num = self.add("idle", "--claim", "code.txt,full-tests")
        sha = self.commit("code.txt", "two\n")
        said = self.hand_in(num, "--commit", sha)
        self.assertIn(f"code.txt (T{other})", said)
        self.cli("accept", f"T{num}", pane="orch-g1")
        self.assertEqual(self.code, 0)
        supervisor.claims.pass_on(self.run_)
        self.assertFalse([row for row in supervisor.claims.rows(self.run_, None) if row["task"] == num])


del EngineTest

if __name__ == "__main__":
    unittest.main()
