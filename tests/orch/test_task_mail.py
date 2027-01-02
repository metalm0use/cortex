"""`say T1` is mail for the task, `say w1` is mail for that one pane."""

import sqlite3
import time
import unittest
from unittest.mock import patch

import test_engine
from test_engine import orch, panes, supervisor
import handover  # test_engine put the engine scripts on the path.
import store

# test_engine removes its base class from the module, so take it from a child.
EngineTest = test_engine.MailTests.__base__


class TaskMailTests(EngineTest):
    def test_every_t3_continuation_line_is_quoted(self):
        body = "A choice was recorded\n\nHere is a detail\nOne more detail"
        self.run_.send("orch", "t3", body)
        self.assertEqual("[from t3] A choice was recorded\n> \n> Here is a detail\n> One more detail",
                         self.run_.take("orch"))
        self.run_.send("orch", "user", body)
        self.assertEqual(f"[from user] {body}", self.run_.take("orch"))

    def busy_worker(self, pool="sonnet", *extra):
        """A worker whose opening turn has already collected its mail and will not end."""
        num = self.add("work", *extra, pool=pool)
        # The fake writes what its prompt hook (or first turn) gave it, then sleeps.
        self.until(lambda: self.heard("w1").endswith("\n\n") if pool == "sonnet" else "prompt:" in self.heard("w1"),
                   "w1 is in its turn")
        return num

    def inbox(self, pane):
        return self.cli("inbox", pane=pane)

    def replace_worker(self):
        panes.kill(self.run_.pane("w1")["pane_id"])
        self.until(lambda: self.run_.task(1)["pane"] == "w2", "a replacement starts")

    def idle_replacement(self):
        # The resumed fake sleeps on the brief's `work` again; only its opening prompt matters here.
        self.until(lambda: "prompt:" in self.heard("w2"), "w2 has started")

    def test_task_mail_survives_a_crash_and_is_read_once(self):
        num = self.busy_worker()
        self.cli("say", f"t{num}", "use the blue one")
        self.replace_worker()
        self.until(lambda: "use the blue one" in self.heard("w2"), "the replacement hears it")
        self.assertEqual(self.heard("w2").count("use the blue one"), 1)
        self.assertNotIn("use the blue one", self.heard("w1"))
        self.assertIn("No new messages", self.inbox("w2"))

    def test_task_mail_survives_stop_and_resume(self):
        num = self.busy_worker()
        self.cli("say", f"T{num}", "after the restart")
        self.cli("stop")
        self.cli("resume")
        self.until(lambda: "after the restart" in self.heard("w2"), "the restarted worker hears it")
        self.assertEqual(self.heard("w2").count("after the restart"), 1)
        self.assertNotIn("after the restart", self.heard("w1"))
        self.assertIn("No new messages", self.inbox("w2"))

    def test_only_the_current_worker_can_claim_task_mail(self):
        num = self.busy_worker()
        self.run_.set("paused", True)
        self.cli("say", f"T{num}", "first")
        panes.kill(self.run_.pane("w1")["pane_id"])
        self.until(lambda: self.status(num) == "queued", "the task waits for a new worker")
        self.assertIn("No new messages", self.inbox("w1"))  # Still named on the task, but gone.
        with patch.object(supervisor.Supervisor, "deliver"):
            self.run_.set("paused", False)
            with patch.object(panes, "launch"):  # w2 is recorded on the task but reads nothing yet.
                self.watch.dispatch()
            self.run_.db.execute("INSERT INTO panes (name,pane_id,role,agent,task,status,started,seen) "
                                 "VALUES ('w2','','worker','claude',?,'busy',0,0)", (num,))
            self.assertIn("No new messages", self.inbox("w1"))
            self.assertIn("first", self.inbox("w2"))
            self.assertIn("No new messages", self.inbox("w2"))

    def test_pane_mail_stays_with_its_pane(self):
        self.busy_worker()
        self.cli("say", "w1", "only for that pane")
        self.cli("say", "w1", "type", "this", "--now")
        self.assertEqual(self.run_.get("typing"), [["w1", "type this"]])
        self.run_.set("typing", [])
        self.replace_worker()
        self.idle_replacement()
        self.assertNotIn("only for that pane", self.heard("w2"))
        self.assertIn("No new messages", self.inbox("w2"))
        self.assertEqual(self.run_.unread("w1"), 1)

    def test_task_mail_rings_an_idle_worker(self):
        num = self.add("wait")
        self.until(lambda: (self.run_.pane("w1") or {}).get("status") == "idle", "it waits")
        self.cli("say", f"T{num}", "while you wait")
        self.until(lambda: "while you wait" in self.heard("w1"), "the bell brings it")
        self.assertEqual(self.heard("w1").count("while you wait"), 1)

    def held_back_report(self, pool):
        """Mail sent during the turn that ends in `orch report` reaches that worker first."""
        num = self.busy_worker(pool)
        self.cli("say", f"T{num}", "use blue")
        orch_mail = len(self.run_.rows("SELECT id FROM messages WHERE dest='orch'"))
        said = self.cli("report", "done", "-m", "all good", pane="w1")
        self.assertEqual(self.code, 1, said)
        self.assertIn("REPORT NOT FILED", said)
        self.assertIn("use blue", said)
        self.assertEqual(self.status(num), "running")
        self.assertFalse((self.run_.task_dir(num) / "report.md").exists())
        self.assertEqual(len(self.run_.rows("SELECT id FROM messages WHERE dest='orch'")), orch_mail)
        self.assertEqual(self.run_.unread(f"T{num}"), 0)
        said = self.cli("report", "done", "-m", "all good, in blue", pane="w1")
        self.assertEqual(self.code, 0, said)
        self.assertNotIn("use blue", said)
        self.assertEqual(self.status(num), "review")

    def test_claude_report_waits_for_unread_task_mail(self):
        self.held_back_report("sonnet")

    def test_codex_report_waits_for_unread_task_mail(self):
        self.held_back_report("sol")

    def test_report_waits_until_a_backlog_is_read(self):
        num = self.busy_worker()
        for i in range(10):
            self.cli("say", f"T{num}", f"point {i}.")
        heard = []
        for _ in range(2):
            heard.append(self.cli("report", "done", "-m", "all good", pane="w1"))
            self.assertEqual(self.code, 1, heard[-1])
        self.assertEqual([text.count("point ") for text in heard], [8, 2])
        self.cli("report", "done", "-m", "all good", pane="w1")
        self.assertEqual((self.code, self.status(num)), (0, "review"))

    def test_pane_mail_does_not_hold_back_a_report(self):
        num = self.busy_worker()
        self.cli("say", "w1", "only for the pane")
        said = self.cli("report", "done", "-m", "all good", pane="w1")
        self.assertEqual((self.code, self.status(num)), (0, "review"), said)

    def test_say_is_refused_if_the_report_lands_first(self):
        num = self.busy_worker()
        workers = store.Run.panes

        def report_lands(run, *roles):  # Runs after say has seen the task running, before it sends.
            self.run_.set_task(num, status="review")
            return workers(run, *roles)

        with patch.object(store.Run, "panes", report_lands), patch.object(orch, "ensure_supervisor"):
            said = self.cli("say", f"T{num}", "too late")
        self.assertEqual(self.code, 1, said)
        self.assertIn("was not sent", said)
        self.assertFalse(self.run_.rows("SELECT id FROM messages WHERE body='too late'"))

    def read_and_lose_the_turn(self, pool):
        """The worker reads task mail, and its pane is lost before that turn ends."""
        num = self.busy_worker(pool)
        self.run_.set("paused", True)  # So no bell hands it over first.
        self.cli("say", f"T{num}", "read then lost")
        self.assertIn("read then lost", self.inbox("w1"))
        self.run_.set("paused", False)
        self.replace_worker()
        self.until(lambda: "read then lost" in self.heard("w2"), "the replacement hears it")
        self.assertEqual(self.heard("w2").count("read then lost"), 1)
        self.assertIn("may not have acted on it", self.heard("w2"))
        self.assertIn("No new messages", self.inbox("w2"))

    def test_claude_mail_from_an_unfinished_turn_is_read_again(self):
        self.read_and_lose_the_turn("sonnet")

    def test_codex_mail_from_an_unfinished_turn_is_read_again(self):
        self.read_and_lose_the_turn("sol")

    def test_mail_read_before_a_sign_in_failure_reaches_the_next_worker(self):
        num = self.busy_worker("sonnet", "--or", "sol")  # A named pool has no other unless it is given one.
        self.cli("say", f"T{num}", "new constraint")
        self.assertIn("new constraint", self.inbox("w1"))
        with patch.object(panes, "login_saved", return_value=0), self.run_.tx():
            orch.on_stop_failure(self.run_, self.run_.pane("w1"), {"error": "authentication_failed"})
        self.until(lambda: "new constraint" in self.heard("w2"), "another worker hears it")

    def finished_turn(self, pool):
        num = self.add("wait", pool=pool)
        self.until(lambda: (self.run_.pane("w1") or {}).get("status") == "idle", "it waits")
        self.cli("say", f"T{num}", "dealt with")
        self.until(lambda: "dealt with" in self.heard("w1") and self.run_.pane("w1")["status"] == "idle", "that turn ends")
        self.replace_worker()
        self.idle_replacement()
        self.assertNotIn("dealt with", self.heard("w2"))
        self.assertIn("No new messages", self.inbox("w2"))

    def test_claude_mail_from_a_finished_turn_is_not_replayed(self):
        self.finished_turn("sonnet")

    def test_codex_mail_from_a_finished_turn_is_not_replayed(self):
        self.finished_turn("sol")

    def test_mail_read_before_a_report_is_not_replayed(self):
        num = self.busy_worker()
        self.cli("say", f"T{num}", "use blue")
        self.assertIn("use blue", self.inbox("w1"))
        self.cli("report", "done", "-m", "in blue", pane="w1")
        self.cli("revise", f"T{num}", "again", pane="orch-g1")
        self.until(lambda: "prompt:" in self.heard("w2"), "w2 has started")
        self.assertNotIn("use blue", self.heard("w2"))
        self.assertIn("No new messages", self.inbox("w2"))

    def test_mail_read_under_an_older_version_is_not_replayed(self):
        num = self.busy_worker()
        self.run_.send(f"T{num}", "user", "old news")
        self.run_.db.execute("UPDATE messages SET delivered=1 WHERE body='old news'")
        self.run_.db.execute("PRAGMA user_version=0")  # As an older version left it.
        store.Run(self.run_.dir).db.close()
        self.replace_worker()
        self.idle_replacement()
        self.assertNotIn("old news", self.heard("w2"))
        self.assertIn("No new messages", self.inbox("w2"))

    def test_the_orch_is_told_of_unread_mail_when_a_task_is_given_up(self):
        num = self.busy_worker()
        self.run_.set_task(num, crashes=supervisor.MAX_CRASHES - 1)
        self.cli("say", f"T{num}", "never read")
        panes.kill(self.run_.pane("w1")["pane_id"])
        self.until(lambda: self.status(num) == "failed", "it is given up")
        told = self.run_.rows("SELECT body FROM messages WHERE dest='orch' AND body LIKE ?", f"T{num} failed%")
        self.assertIn("Unread task mail: 1", told[0]["body"])

    def test_the_orch_is_told_of_unfinished_mail_when_a_task_is_given_up(self):
        num = self.busy_worker()
        self.run_.set_task(num, crashes=supervisor.MAX_CRASHES - 1)
        self.cli("say", f"T{num}", "never finished")
        self.inbox("w1")  # Read, but the turn never ends.
        panes.kill(self.run_.pane("w1")["pane_id"])
        self.until(lambda: self.status(num) == "failed", "it is given up")
        told = self.run_.rows("SELECT body FROM messages WHERE dest='orch' AND body LIKE ?", f"T{num} failed%")
        self.assertIn("Unread task mail: 1", told[0]["body"])

    def test_a_dead_worker_report_cannot_take_task_mail(self):
        num = self.busy_worker()
        read = orch.read_text

        def dies_while_reading(value):  # The report was started by a live worker and waits on stdin.
            self.cli("say", f"T{num}", "pending correction")
            panes.kill(self.run_.pane("w1")["pane_id"])
            self.watch.close(self.run_.pane("w1"), "dead")
            return read(value)

        with patch.object(orch, "read_text", dies_while_reading), patch.object(orch, "ensure_supervisor"):
            said = self.cli("report", "done", "-m", "old", pane="w1")
        self.assertEqual(self.code, 1, said)
        self.assertNotIn("pending correction", said)
        self.assertEqual(self.run_.unread(f"T{num}"), 1)
        self.watch.requeue(self.run_.task(num), self.run_.pane("w1"), "its pane exited")
        self.until(lambda: "pending correction" in self.heard("w2"), "the replacement hears it")
        self.assertEqual(self.heard("w2").count("pending correction"), 1)
        self.assertIn("No new messages", self.inbox("w2"))

    def silent_close(self, meanwhile):
        """Run `meanwhile` just before a silent worker is closed, after its mail was checked."""
        num = self.add("nothing")
        close = self.watch.close

        def at_close(pane, status):
            if pane["name"] == "w1" and status == "dead":
                meanwhile(num)
            close(pane, status)

        patcher = patch.object(self.watch, "close", at_close)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.until(lambda: self.run_.pane("w1") and self.run_.pane("w1")["status"] == "dead", "w1 is closed")
        return num

    def test_mail_sent_while_a_silent_worker_closes_is_delivered(self):
        said = []
        num = self.silent_close(lambda num: said.append((self.cli("say", f"T{num}", "last correction"), self.code)))
        self.assertEqual(said[0][1], 0, said)
        self.until(lambda: "last correction" in self.heard("w2"), "a new worker hears it")
        self.until(lambda: self.status(num) == "review", "the silent fallback still ends it")
        self.assertEqual(self.heard("w2").count("last correction"), 1)
        self.assertEqual(self.run_.unread(f"T{num}"), 0)

    def test_a_cancel_while_a_silent_worker_closes_is_kept(self):
        num = self.silent_close(lambda num: self.run_.set_task(num, status="cancelled"))
        self.assertEqual(self.status(num), "cancelled")

    def test_a_report_while_a_silent_worker_closes_is_kept(self):
        num = self.silent_close(lambda num: self.cli("report", "blocked", "-m", "need a key; I recommend asking the user", pane="w1"))
        self.assertEqual((self.status(num), self.run_.task(num)["summary"]), ("blocked", "need a key; I recommend asking the user"))

    def codex_replacement(self, reopen):
        num = self.busy_worker(pool="sol")
        if reopen:
            self.until(lambda: self.run_.pane("w1")["session"], "its session is known")
        self.cli("say", f"T{num}", "codex correction")
        with patch.object(supervisor.Supervisor, "worth_reopening", return_value=reopen), \
                patch.object(supervisor.Supervisor, "deliver"):  # No bell: the opening prompt must be enough.
            self.replace_worker()
            self.until(lambda: "codex correction" in self.heard("w2"), "w2 reads its inbox")
        launch = (self.run_.dir / "panes" / "w2" / "launch.sh").read_text()
        self.assertEqual(" resume " in launch, reopen)
        self.assertIn("orch inbox", launch)
        self.assertEqual(self.heard("w2").count("codex correction"), 1)

    def test_fresh_codex_replacement_is_told_to_read_its_mail(self):
        self.codex_replacement(reopen=False)

    def test_resumed_codex_replacement_is_told_to_read_its_mail(self):
        self.codex_replacement(reopen=True)


class StaleLookTests(EngineTest):
    """Somebody else acts between a look and what follows from it."""

    def parked(self):
        self.run_.set("paused", True)
        num = self.add("work")
        self.run_.set_task(num, status="parked", wake=time.time() - 1)
        return num

    def mail(self, num):
        return [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest=? AND delivered IS NULL", f"T{num}")]

    def test_the_clock_does_not_drop_what_was_said_as_it_struck(self):
        num = self.parked()
        look = self.watch.run.tasks

        def listed(*statuses):
            found = look(*statuses)
            if statuses == ("parked",):
                self.cli("say", f"T{num}", "important change")
            return found

        with patch.object(self.watch.run, "tasks", listed):
            self.watch.wake_parked()
        self.assertEqual((self.status(num), self.mail(num)), ("queued", ["important change"]))

    def test_a_task_woken_as_the_clock_looked_is_not_called_stuck(self):
        self.run_.set("paused", True)
        other, num = self.add("report"), self.add("report")
        self.run_.set_task(other, status="cancelled")
        self.run_.set_task(num, status="parked", wake_on=other)
        look = self.watch.run.tasks

        def listed(*statuses):
            found = look(*statuses)
            if statuses == ("parked",):
                self.cli("wake", f"T{num}", pane="orch-g1")
            return found

        with patch.object(self.watch.run, "tasks", listed):
            self.watch.wake_parked()
        self.assertEqual(self.run_.rows("SELECT body FROM messages WHERE sender='supervisor'"), [])

    def test_a_note_survives_a_second_park_and_wake(self):
        num = self.parked()
        self.cli("say", f"T{num}", "important change")
        self.cli("park", f"T{num}", pane="orch-g1")
        self.cli("wake", f"T{num}", pane="orch-g1")
        self.assertEqual(self.mail(num), ["important change"])

    def test_saying_to_a_task_just_woken_is_mail_for_it(self):
        num = self.parked()
        with patch.object(orch, "need_orch", lambda run: supervisor.wake(run, run.task(num))):
            self.cli("say", f"T{num}", "important change")
        self.assertEqual((self.code, self.status(num), self.mail(num)), (0, "queued", ["important change"]))

    def test_saying_to_a_task_just_cancelled_does_not_bring_it_back(self):
        num = self.parked()
        with patch.object(orch, "need_orch", lambda run: run.set_task(num, status="cancelled")):
            said = self.cli("say", f"T{num}", "important change")
        self.assertEqual((self.code, self.status(num), self.mail(num)), (1, "cancelled", []), said)

    def takeover_during(self, name, action):
        """Another process tries to make a new lead just as `Run.<name>` runs. Whether it could."""
        other = store.Run(self.run_.dir)
        self.addCleanup(other.db.close)
        other.db.execute("PRAGMA busy_timeout=0")
        real, got = getattr(store.Run, name), []

        def interleaved(run, *args, **kwargs):
            if run is not other and not got:
                try:
                    handover.take_lead(other, "orch-g2", "replaced")
                    got.append(True)
                except sqlite3.OperationalError:
                    got.append(False)
            return real(run, *args, **kwargs)

        with patch.object(store.Run, name, interleaved):
            action()
        return got

    def test_no_lead_changes_between_finding_a_mailbox_and_emptying_it(self):
        self.run_.send("orch", "user", "urgent")
        self.assertEqual(self.takeover_during("take", lambda: self.cli("inbox", pane="orch-g1")), [False])

    def test_no_lead_changes_between_a_finished_turn_and_closing_its_mail(self):
        self.run_.send("orch", "user", "urgent")
        self.cli("inbox", pane="orch-g1")
        self.assertEqual(self.takeover_during("mail_done", lambda: self.run_.turn_done("orch-g1")), [False])


del EngineTest  # Borrowed as a base only; do not collect it twice.

if __name__ == "__main__":
    unittest.main()
