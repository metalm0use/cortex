"""A comparison follows its own two reviews, and says only what really happened.

No tick: each test sets what the agents would have done and runs the engine step itself.
"""

import json
import os
import time
import unittest

import test_engine
import test_routing
from test_engine import debate, orch, supervisor

EngineTest = test_engine.WorkerTests.__base__  # test_engine drops the name so it is not collected.


class ComparisonAcceptanceTests(unittest.TestCase):
    def test_a_failed_or_blocked_answer_accepted_between_steps_stays_lost(self):
        route = test_routing.RoutingTests()
        self.addCleanup(route.doCleanups)
        route.setUp()
        for outcome, work in (("failed", route.work), ("blocked", route.other)):
            with self.subTest(outcome=outcome):
                run = route.make(outcome, work)
                run.add_task("first answer", "brief", "opus", str(work), status="review")
                run.add_task("second answer", "brief", "astra", str(work), status=outcome)
                run.set("compare", [1, 2])
                run.set("comparison", {"answers": [1, 2], "debates": []})
                said = route.cli(work, "accept", "T2")
                self.assertEqual(route.code, 0, said)
                self.assertEqual(run.task(2)["status"], "accepted")
                supervisor.Supervisor(run).advance_compare()
                self.assertEqual(run.get("comparison")["debates"], [])
                self.assertIn("COMPARISON: incomplete", supervisor.comparison(run))
                self.assertIn(f"after it ended as {outcome}: no completed answer", "\n".join(supervisor.comparison(run)))
                self.assertTrue(run.get("want_orch"))


class PairedReviewTests(EngineTest):
    def setUp(self):
        super().setUp()
        self.cli("stop", self.run_.name)
        (self.temp / "compared").mkdir()  # Its own folder: two runs in one second would share a name.
        os.chdir(self.temp / "compared")  # Commands act on the run of the folder they are typed in.
        self.cli("start", "--compare", "which is right?", "--cwd", str(self.temp / "compared"))
        os.chdir(self.temp / "compared")  # Put back by the base class.
        self.run_ = next(run for run in orch.all_runs() if run.get("status") == "active")
        self.watch = supervisor.Supervisor(self.run_)

    def step(self):
        self.watch.now = time.time()
        debate.advance(self.run_)
        self.watch.advance_compare()

    def answered(self, *nums):
        for num in nums or (1, 2):
            self.run_.set_task(num, status="review")

    def debates(self):
        return self.run_.rows("SELECT * FROM debates ORDER BY id")

    def paired(self):
        return [row for row in self.debates() if row["task"] in (1, 2) and row["max_rounds"]]

    def reply(self, ident, kind, data):
        for task in self.run_.rows("SELECT * FROM tasks WHERE debate=? AND kind=?", ident, kind):
            (self.run_.task_dir(task["num"]) / "result.json").write_text(json.dumps(data))
            self.run_.set_task(task["num"], status="review")
        self.step()

    def document_check(self):
        path = self.temp / "other.md"
        path.write_text("unrelated")
        return debate.open_debate(self.run_, None, f"The document {path}", 0)

    def mail(self):
        return [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest='orch' ORDER BY id")]

    def board(self):
        return supervisor.board(self.run_)

    def end(self, row):
        self.reply(row["id"], "attack", {"findings": []})

    def test_a_revision_during_the_pair_is_waited_for(self):
        self.answered()
        self.step()
        first, second = self.paired()
        self.end(first)
        self.cli("revise", "T1", "fix the date")
        self.end(second)
        self.assertIsNone(self.run_.get("want_orch"))
        self.assertIn("COMPARISON: in progress", self.board())
        self.assertIn("T1 was sent back after this opened", self.board())
        self.answered(1)
        self.step()
        self.assertTrue(self.run_.get("want_orch"))
        self.assertIn("COMPARISON: complete", self.board())
        self.assertIn(f"D{first['id']} covers the earlier version", self.board())
        self.assertEqual(len(self.debates()), 2)

    def test_a_live_orch_is_not_told_complete_while_a_revision_is_out(self):
        self.run_.set("paused", True)  # No fake workers: the test speaks for them.
        self.run_.set_task(2, status="parked")
        self.until(lambda: self.run_.get("orch") and self.orch_pane()["status"] == "idle", "the orch starts", 40)
        self.answered()
        self.step()
        first, second = self.paired()
        self.end(first)
        self.cli("revise", "T1", "fix the date", pane="orch-g1")
        self.end(second)
        self.assertFalse([body for body in self.mail() if "Comparison complete" in body])
        self.answered(1)
        self.until(lambda: "Comparison complete" in self.heard("orch-g1"), "it is told once both are back", 40)
        self.assertEqual(len([body for body in self.mail() if "Comparison complete" in body]), 1)

    def test_a_revision_that_fails_before_the_handover_is_escalated(self):
        self.answered()
        self.step()
        first, second = self.paired()
        self.end(first)
        self.cli("revise", "T1", "fix the date")
        self.end(second)
        self.run_.set_task(1, status="failed")
        self.step()
        self.step()
        self.assertTrue(self.run_.get("want_orch"))
        self.assertEqual(len([body for body in self.mail() if "Comparison incomplete" in body]), 1)
        self.assertIn("COMPARISON: incomplete", self.board())

    def test_a_revision_that_fails_after_both_debates_ended_is_incomplete(self):
        self.answered()
        self.step()
        for row in self.paired():
            self.end(row)
        self.cli("revise", "T1", "fix the date")
        self.step()
        self.assertIn("COMPARISON: in progress", self.board())
        self.run_.set_task(1, status="failed")
        self.assertIn("COMPARISON: incomplete", self.board())  # Also before the next tick.
        self.step()
        self.cli("accept", "T1")
        self.step()
        self.assertIn("COMPARISON: incomplete", self.board())

    def test_a_completed_unrelated_check_does_not_replace_the_pair(self):
        self.reply(self.document_check(), "attack", {"findings": []})
        self.answered()
        self.step()
        self.assertEqual([row["task"] for row in self.paired()], [1, 2])
        self.assertIsNone(self.run_.get("want_orch"))

    def test_an_open_unrelated_check_neither_replaces_nor_blocks(self):
        self.document_check()
        self.answered()
        self.step()
        pair = self.paired()
        self.assertEqual(len(pair), 2)
        for row in pair:
            self.reply(row["id"], "attack", {"findings": []})
        self.assertTrue(self.run_.get("want_orch"))
        self.assertIn("COMPARISON: complete", self.board())
        self.assertIn("found nothing", self.board())

    def test_abandoned_debates_are_not_called_judged(self):
        self.answered()
        self.step()
        for row in self.paired():
            debate.abandon(self.run_, row["id"], "the reviewer was lost")
        self.step()
        self.assertTrue(self.run_.get("want_orch"))
        charter = (self.run_.dir / "charter.md").read_text()
        self.assertNotIn("most of it is already done", charter)
        self.assertNotIn("attacked,\ndefended and judged", charter)
        self.assertIn("COMPARISON: incomplete", self.board())
        self.assertIn("abandoned at the attack stage", self.board())
        self.assertTrue(any("Comparison incomplete" in body for body in self.mail()))

    def test_conceded_findings_need_no_judge_and_count(self):
        self.answered()
        self.step()
        finding = {"id": "F1", "severity": "major", "claim": "wrong date", "evidence": "a.md:1"}
        for row in self.paired():
            self.reply(row["id"], "attack", {"findings": [finding]})
            self.reply(row["id"], "defend", {"answers": [{"id": "F1", "position": "concede", "reason": "yes"}]})
        text = self.board()
        self.assertIn("COMPARISON: complete", text)
        self.assertIn("no judge was needed", text)
        self.assertIn("upheld: wrong date", text)
        self.assertNotIn("judged by", text)

    def test_a_parked_answer_with_no_wake_is_escalated_once_then_resumes(self):
        self.answered(1)
        self.run_.set_task(2, status="parked", wake=None, wake_on=None)
        self.step()
        self.step()
        self.assertTrue(self.run_.get("want_orch"))
        self.assertEqual(len(self.mail()), 1)
        self.assertIn("T2 is parked with no scheduled wake", self.mail()[0])
        self.assertIn("COMPARISON: incomplete", self.board())
        self.assertEqual(self.debates(), [])
        self.answered(2)  # Recovered: the pair is still debated.
        self.step()
        self.assertEqual([row["task"] for row in self.paired()], [1, 2])
        self.assertIn("COMPARISON: in progress", self.board())

    def test_waiting_on_an_answer_nobody_can_accept_yet_is_escalated(self):
        self.answered(1)
        self.run_.set_task(2, status="parked", wake=None, wake_on=1)
        self.step()
        self.assertTrue(self.run_.get("want_orch"))

    def test_answers_parked_on_each_other_are_escalated(self):
        self.run_.set_task(1, status="parked", wake=None, wake_on=2)
        self.run_.set_task(2, status="parked", wake=None, wake_on=1)
        self.step()
        self.assertTrue(self.run_.get("want_orch"))
        self.assertIn("T1 is parked, waiting for T2 (parked)", self.mail()[0])

    def test_later_debates_and_a_settled_split_are_reported(self):
        self.answered()
        self.step()
        for row in self.paired():
            debate.abandon(self.run_, row["id"], "lost")
        self.step()
        self.cli("debate", "T1", "T2")
        finding = {"id": "F1", "severity": "major", "claim": "wrong date", "evidence": "a.md:1"}
        later = self.debates()[2]["id"]
        self.reply(later, "attack", {"findings": [finding]})
        self.reply(later, "defend", {"answers": [{"id": "F1", "position": "rebut", "reason": "no"}]})
        self.reply(later, "judge", {"rulings": [{"id": "F1", "ruling": "unclear", "reason": "?"}]})
        self.assertIn(f"also D{later} on T1, a separate debate: split", self.board())
        self.assertIn(f"D{later}/verdict.md", self.board())

    def test_a_split_the_user_settled_no_longer_reads_as_open(self):
        self.answered()
        self.step()
        finding = {"id": "F1", "severity": "major", "claim": "wrong date", "evidence": "a.md:1"}
        for row in self.paired():
            self.reply(row["id"], "attack", {"findings": [finding]})
            self.reply(row["id"], "defend", {"answers": [{"id": "F1", "position": "rebut", "reason": "no"}]})
            self.reply(row["id"], "judge", {"rulings": [{"id": "F1", "ruling": "unclear", "reason": "?"}]})
        self.assertIn("open: wrong date", self.board())
        for row in self.paired():
            self.cli("decide", f"D{row['id']}", "the date is right")
        self.assertNotIn("open: wrong date", self.board())
        self.assertIn("settled by the user", self.board())

    def test_a_live_orch_hears_each_step_of_a_recovery(self):
        for num in (1, 2):
            brief = self.run_.task_dir(num) / "brief.md"
            brief.write_text(brief.read_text() + "\nDO: report\n")
        (self.run_.dir / "attack.json").write_text('{"findings": []}')
        self.run_.set_task(2, status="parked")
        self.until(lambda: self.run_.get("orch") and "T2 is parked with no" in self.heard("orch-g1"), "it is told", 40)
        self.cli("wake", "T2")
        self.until(lambda: "Comparison complete" in self.heard("orch-g1"), "the recovered pair is debated", 40)
        self.assertIn("the engine opened D1 and D2", self.heard("orch-g1"))
        self.assertEqual(self.heard("orch-g1").count("Comparison incomplete"), 1)

    def test_a_parked_reviewer_of_the_pair_is_escalated(self):
        self.answered()
        self.step()
        task = self.run_.rows("SELECT * FROM tasks WHERE debate=?", self.paired()[0]["id"])[0]
        self.run_.set_task(task["num"], status="parked", wake=None, wake_on=None)
        self.step()
        self.assertTrue(self.run_.get("want_orch"))
        self.assertIn(f"T{task['num']} is parked with no scheduled wake", self.mail()[0])

    def test_a_timed_wait_wakes_nobody(self):
        self.answered(1)
        self.run_.set_task(2, status="parked", wake=time.time() + 7200, wake_on=None)
        self.step()
        self.assertIsNone(self.run_.get("want_orch"))
        self.assertEqual(self.mail(), [])

    def test_accepting_a_failed_answer_does_not_make_it_an_answer(self):
        self.answered(1)
        self.run_.set_task(2, status="failed")
        self.step()
        self.run_.set_task(2, status="accepted")
        self.step()
        self.assertEqual(self.debates(), [])
        self.assertIn("COMPARISON: incomplete", self.board())
        self.assertIn("ended as failed", self.board())

    def test_an_earlier_check_is_not_denied_or_called_later(self):
        self.answered(1)
        self.reply(debate.open_debate(self.run_, self.run_.task(1), "check it", 0), "attack", {"findings": []})
        text = self.board()
        self.assertIn("no paired debate has started", text)
        self.assertNotIn("neither answer has been challenged", text)
        self.assertIn("a separate check: pass", text)
        self.assertNotIn("a later check", text)

    def test_an_accepted_but_unmerged_task_is_not_called_unaccepted(self):
        other = self.run_.add_task("other", "x", "sonnet", str(self.temp), worktree=1)
        self.run_.set_task(other, status="accepted")
        self.run_.set_task(2, status="parked", wake=None, wake_on=other)
        self.assertIn(f"T2 is parked, waiting for T{other} (accepted)", self.board())
        self.assertNotIn("is accepted, which", self.board())


del EngineTest

if __name__ == "__main__":  # Run directly, it must not look like a pass while running nothing.
    unittest.main()
