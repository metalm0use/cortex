"""Overdue orch decisions must reach an idle orch while every worker is parked."""

import json
import os
import time
import unittest
from unittest.mock import patch

import test_engine
from test_engine import handover, orch, supervisor
import patrol  # test_engine put the engine scripts on the path.

# test_engine deletes its base class so it is not collected as a test.
EngineTest = test_engine.WorkerTests.__bases__[0]
panes = test_engine.panes


class LeadTest(EngineTest):
    def setUp(self):
        super().setUp()
        ring = patch.object(panes, "ring", return_value="rang")
        ring.start()
        self.addCleanup(ring.stop)

    def review(self, num, ago=3600):
        self.run_.set_task(num, status="review")
        self.run_.update("tasks", "num", num, changed=time.time() - ago)

    def parked_and_review(self, ago=3600, **park):
        first, second = self.add("report"), self.add("report")
        self.run_.set_task(first, status="parked", **(park or {"wake_on": second}))
        self.review(second, ago)
        return second

    def scan(self, idle=1200):
        # Past the 15 minutes for owed work, short of the 30 minute check-in.
        self.run_.set_pane("orch-g1", status="idle", seen=time.time() - idle)
        self.watch.now = time.time()
        handover.tend(self.watch)
        self.watch.nudge_orch()
        self.watch.check_in()

    def sent(self):
        return [row["body"] for row in self.run_.rows(
            "SELECT body FROM messages WHERE dest='orch' AND sender='supervisor' ORDER BY id")]


class OverdueDecisionTests(LeadTest):
    def assert_owed_once(self, num):
        self.scan()
        self.assertEqual(len(self.sent()), 1, self.sent())
        self.assertIn(f"YOU OWE T{num}", self.sent()[0])
        self.scan()  # Still unread.
        self.assertEqual(len(self.sent()), 1, self.sent())
        self.run_.db.execute("UPDATE messages SET delivered=?", (time.time(),))
        self.run_.db.commit()
        self.scan(idle=60)  # Read, and the orch only just stopped.
        self.assertEqual(len(self.sent()), 1, self.sent())

    def test_a_timer_does_not_hide_an_overdue_review(self):
        self.assert_owed_once(self.parked_and_review(wake=time.time() + 7200))

    def test_a_parked_dependency_does_not_hide_an_overdue_review(self):
        self.assert_owed_once(self.parked_and_review())

    def test_with_nothing_waking_the_idle_nudge_is_the_only_message(self):
        self.review(self.add("report"))
        self.scan()
        self.assertEqual(len(self.sent()), 1, self.sent())
        self.assertIn("Nothing is queued or running", self.sent()[0])

    def test_a_timer_alone_or_a_review_in_time_stays_silent(self):
        first = self.add("report")
        self.run_.set_task(first, status="parked", wake=time.time() + 7200)
        self.scan(idle=9000)
        self.review(self.add("report"), ago=0)
        self.scan(idle=9000)
        self.assertEqual(self.sent(), [])

    def test_rotation_and_a_wait_for_the_user_stay_silent(self):
        self.parked_and_review(wake=time.time() + 7200)
        self.run_.set("rotation", {"to": "orch-g2", "at": time.time(), "handoff": "h"})
        self.scan()
        self.run_.set("rotation", None)
        self.run_.set("needs", {"orch": "waiting"})
        self.scan()
        self.assertEqual(self.sent(), [])
        self.run_.set("needs", {"Q1": "waiting"})  # A question holds up what rests on it, not what the orch owes.
        self.scan()
        self.assertEqual(len(self.sent()), 1)


class NothingToDoTests(LeadTest):
    """A lead is not woken to read that everybody waits. Whatever it could act on still wakes it."""

    def lane(self, **values):
        num = self.add("idle")
        self.run_.set_task(num, **{"status": "running", "waiting": "the tests", "due": time.time() + 1500, **values})
        return num

    def told(self, idle=2400):
        self.run_.db.execute("DELETE FROM messages")
        self.run_.db.commit()
        self.scan(idle)
        return "\n".join(self.sent())

    def test_a_lane_that_waits_in_time_wakes_nobody_for_two_hours(self):
        self.lane()
        self.assertEqual(self.told(), "")
        self.assertIn("Check-in", self.told(idle=7300))

    def test_a_lane_that_works_is_late_or_was_asked_to_park_is_still_looked_at(self):
        num = self.lane()
        for change in ({"waiting": None}, {"due": time.time() - 1}, {"overdue": 1}, {"parking": "for room"}):
            self.run_.set_task(num, **{"waiting": "the tests", "due": time.time() + 1500, "overdue": 0, "parking": None, **change})
            self.assertIn("Check-in", self.told(), change)

    def test_one_lane_at_work_among_waiting_ones_is_enough(self):
        self.lane()
        self.lane(waiting=None)
        self.assertIn("Check-in", self.told())

    def test_a_finished_task_is_named_once_then_left_open(self):
        self.lane()
        done = self.add("report")
        self.review(done)
        self.run_.db.execute("UPDATE tasks SET created=1")
        self.assertIn(f"YOU OWE T{done}", self.told(idle=1200))
        self.assertEqual(self.told(), "")
        self.assertIn(f"YOU OWE T{done}", self.told(idle=7300))
        self.review(done, ago=3000)  # It came back with something new.
        self.assertIn(f"YOU OWE T{done}", self.told(idle=1200))

    def test_work_queued_after_a_report_shows_that_it_was_seen(self):
        done = self.add("report")
        self.review(done)
        self.lane()
        self.assertEqual(self.told(), "")

    def test_a_finished_task_that_others_wait_for_is_raised_again_and_again(self):
        done = self.add("report")
        self.review(done)
        self.lane()
        self.add("report", "--after", f"T{done}")
        for _ in range(2):
            self.assertIn(f"YOU OWE T{done}", self.told(idle=1200))

    def test_a_blocked_or_failed_task_is_raised_again_and_again(self):
        done = self.add("report")
        self.lane()
        for status in ("blocked", "failed"):
            self.run_.set_task(done, status=status)
            self.run_.update("tasks", "num", done, changed=time.time() - 3600)
            for _ in range(2):
                self.assertIn(f"YOU OWE T{done}", self.told(idle=1200))

    def test_with_nobody_at_work_a_finished_task_is_never_left_open(self):
        self.parked_and_review(wake=time.time() + 7200)
        for _ in range(2):
            self.assertIn("YOU OWE", self.told(idle=1200))

    def test_queued_work_behind_a_full_pool_still_wakes_it(self):
        num = self.lane()
        self.add("report")
        pool = self.run_.task(num)["pool"]
        self.run_.set("pool_max", {pool: 1})
        self.assertIn("Check-in", self.told())

    def test_queued_work_behind_the_limit_of_the_run_still_wakes_it(self):
        self.lane()
        self.add("report")
        self.run_.set("cap", 1)
        self.assertIn("Check-in", self.told())

    def test_with_only_the_engine_testing_a_finished_task_is_still_raised(self):
        done, tested = self.add("report"), self.add("report")
        self.review(done)
        self.run_.set_task(tested, status="review")
        self.run_.set(f"testing.{tested}", {"at": time.time()})
        for _ in range(2):
            self.assertIn(f"YOU OWE T{done}", self.told(idle=1200))

    def test_a_late_lane_keeps_the_sooner_reminder(self):
        done = self.add("report")
        self.review(done)
        self.lane(due=time.time() - 1, overdue=1)
        for _ in range(2):
            self.assertIn(f"YOU OWE T{done}", self.told(idle=1200))

    def test_a_review_is_late_only_once_what_it_checks_is_done(self):
        first = self.add("report")
        late = self.add("report", "--after", f"T{first}")
        self.run_.set_task(late, work_kind="review")
        self.run_.set(f"queued_since.{late}", time.time() - 9000)
        self.watch.now = time.time()
        self.watch.notice_queue()
        self.run_.set_task(first, status="accepted")
        self.watch.notice_queue()
        self.assertEqual(self.sent(), [])
        self.watch.now = time.time() + 7300
        self.watch.notice_queue()
        self.assertIn(f"Review T{late}", self.sent()[0])


def said(kind, stop=None, **extra):
    content = "<task-notification>done</task-notification>" if kind == "user" else [{"type": "text", "text": "."}]
    return {"type": kind, "message": {"stop_reason": stop, "content": content}, **extra}


# A turn that ended with a command still running in the background, and what a session file holds after it.
ENDED = [said("user"), said("assistant", "end_turn"), {"type": "system", "subtype": "stop_hook_summary"},
         {"type": "system", "subtype": "turn_duration"}]


class WaitingPaneTests(EngineTest):
    def setUp(self):
        super().setUp()
        self.num = self.add("idle")
        self.until(lambda: self.status(self.num) == "running" and self.run_.pane("w1")["status"] == "idle", "it idles")
        self.acted = []
        act = patch.object(patrol, "act", lambda _watch, pane, _leads, found, *_: self.acted.append((pane["name"], found)) or "")
        act.start()
        self.addCleanup(act.stop)

    def silent(self, entries, pane="w1"):
        """A busy pane that has shown nothing for an hour, with this in its session file."""
        path, old = self.temp / f"{pane}.jsonl", time.time() - 3600
        path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
        os.utime(path, (old, old))
        self.run_.set_pane(pane, status="busy", seen=old, transcript=str(path))

    def walked(self):
        self.acted.clear()
        for _ in range(2):  # One look proves nothing.
            self.run_.set("patrolled", 0)
            self.watch.now = time.time()
            patrol.walk(self.watch)
        return self.acted

    def test_a_running_wait_is_left_alone(self):
        self.silent([said("user")])  # Nothing but the wait says it is well.
        self.run_.set_task(self.num, waiting="the test files", due=time.time() + 1500)
        self.assertEqual(self.walked(), [])

    def test_quiet_warning_waits_until_the_worker_wait_expires(self):
        self.silent([said("user")])
        due = time.time() + 1500
        self.run_.set_task(self.num, waiting="the test files", due=due)
        with patch.object(self.watch, "tell") as tell:
            self.watch.now = due - 1
            self.watch.check_quiet()
            tell.assert_not_called()

            self.watch.now = due
            self.watch.check_quiet()
            tell.assert_not_called()  # The wait ends in this same pass, by ringing the worker.
            self.watch.keep_contracts()
            self.watch.now = due + 1
            self.watch.check_quiet()
            tell.assert_not_called()

            self.watch.now = due + supervisor.QUIET_WARNING + 60  # Silent since the ring too.
            self.watch.check_quiet()
            tell.assert_called_once()
            self.assertIn(f"w1 (T{self.num}) has shown no progress", tell.call_args.args[0])

    def test_an_ended_turn_with_background_work_is_not_interrupted(self):
        self.silent([said("user")])
        with patch.dict(os.environ, {"CORTEX_ORCH_PANE": "w1"}), self.run_.tx():  # As the Stop hook runs it.
            orch.on_stop(self.run_, self.run_.pane("w1"), {"background_tasks": [{"id": "b1"}]})
        self.assertEqual(self.run_.pane("w1")["status"], "busy")
        self.silent(ENDED)
        self.assertEqual(self.walked(), [])

    def test_a_hang_in_a_turn_is_still_caught(self):
        for wait in ({}, {"waiting": "a build", "due": time.time() - 1}):
            for name, entries in (("in a tool's answer", [said("user")]),
                                  ("after a tool", [said("assistant", "tool_use")]),
                                  ("in the turn that finished work started", [*ENDED, said("user")])):
                with self.subTest(name, wait=bool(wait)):
                    self.run_.set("suspects", {})
                    self.run_.set_task(self.num, **{"waiting": None, "due": time.time() + 3600, **wait})
                    self.silent(entries)
                    self.assertEqual(self.walked(), [("w1", "hung")])

    def test_a_helpers_end_is_not_the_workers(self):
        self.silent([said("user"), said("assistant", "end_turn", isSidechain=True)])
        self.assertEqual(self.walked(), [("w1", "hung")])

    def test_a_lead_that_leaves_its_mail_unread_is_still_deaf(self):
        lead = self.run_.get("orch")
        self.silent(ENDED, lead)
        self.assertEqual(self.walked(), [])
        self.run_.send("orch", "user", "hello")
        self.run_.db.execute("UPDATE messages SET created=?", (time.time() - 3600,))
        self.assertEqual(self.walked(), [(lead, "deaf")])


del EngineTest

if __name__ == "__main__":  # Run directly, it must not look like a pass while running nothing.
    unittest.main()
