"""A provider that declines by policy: once is enough. The shapes were recorded on 26 Dec 2026, Claude's from a local stand-in API."""

import json
import subprocess
import threading
import time
import unittest
import unittest.mock

import test_engine  # noqa: I001  (puts the scripts on the path)
import ledger
import orch
import refusal
import store

EngineTest = test_engine.LimitTests.__base__

WORDS = ("API Error: Opus 4.8's safeguards flagged this message. Our intentionally broad safeguards allow us to deliver more capabilities "
         "faster, but can sometimes flag legitimate cybersecurity work. Learn more: https://support.claude.com/en/articles/14604842\n\n"
         "Details: `[cyber]`\n\nMessage ID: msg_x")
DETAILS = {"type": "refusal", "category": "cyber", "explanation": "This request was declined because it could enable cyber harm."}
MOVED = {"type": "system", "subtype": "model_refusal_fallback", "originalModel": "claude-opus-5-6", "fallbackModel": "claude-opus-4-8",
         "apiRefusalCategory": "cyber", "uuid": "u1"}
CODEX = {"message": "This content was flagged for possible cybersecurity risk. Apply for Daybreak access via https://platform.openai.com/x",
         "codex_error_info": "cyber_policy"}


def answer(reason, text="I will start by", **more):
    return {"type": "assistant", "message": {"role": "assistant", "stop_reason": reason, "content": [{"type": "text", "text": text}], **more}}


def turn(what, **more):
    return {"type": "event_msg", "payload": {"type": what, **more}}


class RefusalTests(EngineTest):
    def worker(self, agent="claude", kind="work"):
        """A task whose worker is in the middle of a turn, as rows and a session file, with no pane."""
        num = self.run_.add_task("review it", "a brief", "opus", str(self.temp / "work"), kind=kind)
        self.run_.task_dir(num).mkdir(parents=True, exist_ok=True)
        folder = self.temp / "codex" / "sessions"
        folder.mkdir(parents=True, exist_ok=True)
        self.file = folder / "rollout-x-s1.jsonl"
        with self.run_.tx():
            self.run_.db.execute("INSERT INTO panes(name,pane_id,role,agent,task,status,session,transcript,started,seen) "
                                 "VALUES ('w1','%99','worker',?,?,'busy','s1',?,?,?)",
                                 (agent, num, str(self.file), time.time() - 900, time.time() - 900))
        self.run_.set_task(num, status="running", pane="w1", session="s1")
        return num

    def wrote(self, *entries):
        with self.file.open("a") as handle:
            handle.write("".join(json.dumps(entry) + "\n" for entry in entries))

    def mail(self):
        return [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest='orch'")]

    def blocked(self, num, words):
        task, pane = self.run_.task(num), self.run_.pane("w1")
        self.assertEqual((task["status"], task["session"], pane["retry_at"]), ("blocked", None, None))
        told, = [body for body in self.mail() if body.startswith(f"T{num} blocked")]
        self.assertIn("(cyber)", told)
        self.assertIn(words, told)
        self.assertIn(words, (self.run_.task_dir(num) / "report.md").read_text())

    def test_claude_is_not_asked_again(self):
        num = self.worker()
        self.wrote(answer("refusal", stop_details=DETAILS), MOVED, answer("refusal", WORDS, stop_details=DETAILS))
        orch.on_stop_failure(self.run_, self.run_.pane("w1"), {"error": "invalid_request", "last_assistant_message": WORDS})
        self.blocked(num, "https://support.claude.com/en/articles/14604842")
        self.assertEqual(self.run_.get("needs", {}), {})  # Nothing here is the user's to answer.
        row, = [row for row in ledger.collect(self.run_.name)["rows"] if row["task"] == f"T{num}"]
        self.assertEqual((row["refused"]["category"], row["moved"]["to"]), ("cyber", "claude-opus-4-8"))

    def test_the_clis_own_words_are_enough_when_the_file_is_late(self):
        num = self.worker()
        orch.on_stop_failure(self.run_, self.run_.pane("w1"), {"error": "invalid_request", "last_assistant_message": WORDS})
        self.blocked(num, "https://support.claude.com")

    def test_another_invalid_request_still_needs_the_user(self):
        num = self.worker()
        self.wrote(answer("refusal", stop_details=DETAILS), {"type": "user", "message": {"role": "user", "content": "go on"}})
        orch.on_stop_failure(self.run_, self.run_.pane("w1"), {"error": "invalid_request", "last_assistant_message": "prompt is too long"})
        self.assertEqual((self.run_.task(num)["status"], self.run_.pane("w1")["status"]), ("running", "attention"))

    def test_codex_is_not_asked_again(self):
        num = self.worker("codex")
        self.wrote(turn("task_started"), turn("task_complete", last_agent_message=None, error=CODEX))
        self.look()
        self.blocked(num, "https://platform.openai.com/x")

    def look(self):
        with unittest.mock.patch.object(refusal.patrol.panes, "working", return_value=False), \
                unittest.mock.patch.object(refusal.patrol.panes, "capture", return_value=""), \
                unittest.mock.patch.object(refusal.patrol.panes, "composer", return_value=""):
            self.watch.now = time.time()
            self.watch.watch_codex_turn(self.run_.pane("w1"))

    def test_any_other_cut_off_turn_is_still_tried_again(self):
        num = self.worker("codex")
        self.wrote(turn("task_complete", error=CODEX), turn("task_started"), turn("turn_aborted"))
        self.look()
        self.assertEqual((self.run_.task(num)["status"], self.run_.pane("w1")["status"]), ("running", "stalled"))
        self.assertTrue(self.run_.pane("w1")["retry_at"])

    def test_the_refused_session_is_not_picked_up_when_its_pane_closes(self):
        num = self.worker("codex")
        self.wrote(turn("task_complete", error=CODEX))
        self.look()
        self.watch.reap()
        self.assertEqual((self.run_.task(num)["session"], self.run_.pane("w1")["status"] in ("idle", "stalled")), (None, False))

    def test_a_report_nobody_filed_is_kept(self):
        num = self.worker("codex")
        (self.run_.task_dir(num) / "report.md").write_text("half a review")
        self.wrote(turn("task_complete", error=CODEX))
        self.look()
        kept, = self.run_.task_dir(num).glob("report-unfiled-*.md")
        self.assertEqual(kept.read_text(), "half a review")

    def test_a_debate_is_told_by_the_debate(self):
        num = self.worker("codex", kind="attack")
        self.wrote(turn("task_complete", error=CODEX))
        self.look()
        self.assertEqual((self.run_.task(num)["status"], self.mail()), ("blocked", []))

    def test_a_lead_that_is_refused_asks_the_user(self):
        orch.on_stop_failure(self.run_, self.orch_pane(), {"error": "invalid_request", "last_assistant_message": WORDS})
        self.assertEqual(self.orch_pane()["status"], "attention")
        self.assertIn("refused by policy (cyber)", self.run_.get("needs")["orch-g1"])

    def test_the_lead_hears_once_that_an_older_model_went_on(self):
        num = self.worker()
        self.wrote(answer("refusal", stop_details=DETAILS), MOVED, answer("end_turn"))
        for _ in range(2):
            orch.on_stop(self.run_, self.run_.pane("w1"), {"background_tasks": [1], "last_assistant_message": "x"})
        told, = self.mail()
        self.assertIn(f"T{num}: claude-opus-5-6 declined", told)
        self.assertIn("the older claude-opus-4-8", told)
        self.assertEqual(self.run_.task(num)["status"], "running")

    def test_a_report_says_that_an_older_model_wrote_it(self):
        num = self.worker()
        self.wrote(MOVED)
        self.cli("report", "done", "-m", "all reviewed", pane="w1")
        told, = [body for body in self.mail() if "all reviewed" in body]
        self.assertIn("the older claude-opus-4-8", told)
        self.assertEqual(self.run_.task(num)["status"], "review")

    def test_a_worker_can_decline_without_a_handoff(self):
        num = self.worker()
        self.run_.set_task(num, ran_model="claude-example")
        self.run_.set_pane("w1", tokens=self.run_.config["reopen_tokens"]["cold"])
        reason = "The work exceeds the scope I can accept."
        report = self.temp / "decline.md"
        report.write_text("I stopped before taking any action.")
        self.assertIn("Report filed", self.cli("report", "declined", "-m", reason, "--file", str(report), pane="w1"))
        self.run_.set_pane("w1", status="idle")
        self.watch.reap()
        task = self.run_.task(num)
        self.assertEqual((task["status"], task["session"], task["session_tokens"]), ("blocked", None, 0))
        self.assertEqual(self.run_.pane("w1")["status"], "reaped")
        self.assertFalse((self.run_.task_dir(num) / "handoff.md").exists())
        self.assertEqual((self.run_.task_dir(num) / "report.md").read_text(), report.read_text())
        self.assertIn(f"claude-example declined: {reason}", self.mail()[0])
        for command in ("board", "status"):
            self.assertRegex(self.cli(command), rf"T{num}\s+declined")
        data = json.loads(ledger.report(self.run_.name, as_json=True))
        row, = data["rows"]
        self.assertEqual(row["status"], "declined")
        self.assertIsNone(row["refused"])
        mark = row["declined"]
        self.assertEqual({key: mark[key] for key in ("agent", "pool", "model", "pane", "reason")},
                         {"agent": "claude", "pool": "opus", "model": "claude-example", "pane": "w1", "reason": reason})
        self.assertGreater(mark["at"], 0)
        self.assertRegex(ledger.text(data), r"declined\s")
        self.assertIn("opus already declined", self.cli("move", f"T{num}", "--pool", "opus"))
        self.assertIn(f"orch move T{num}", self.cli("revise", f"T{num}", "go again"))
        self.assertIn(f"orch move T{num}", self.run_.owner(self.run_.task(num))[1])
        self.cli("cancel", f"T{num}")
        data = ledger.collect(self.run_.name)
        row, = data["rows"]
        self.assertEqual((row["status"], row["declined"]), ("cancelled", mark))
        self.assertIn(f"T{num}: opus declined.", ledger.text(data))

    def test_unread_mail_holds_back_a_decline(self):
        num = self.worker()
        self.run_.send(f"T{num}", "orch", "Read this first.")
        args = ("report", "declined", "-m", "I decline.")
        self.assertIn("REPORT NOT FILED", self.cli(*args, pane="w1"))
        self.assertEqual(self.run_.task(num)["status"], "running")
        self.assertIsNone(self.run_.get(f"declined.{num}"))
        self.assertIn("Give the reason", self.cli("report", "declined", pane="w1"))
        self.assertIn("Report filed", self.cli(*args, pane="w1"))

    def test_a_decline_stops_a_debate(self):
        num = self.worker(kind="attack")
        debate = self.run_.db.execute("INSERT INTO debates(subject,max_rounds,created) VALUES ('Review',1,?)",
                                      (time.time(),)).lastrowid
        self.run_.set_task(num, debate=debate)
        self.cli("report", "declined", "-m", "I decline.", pane="w1")
        self.assertEqual((self.run_.task(num)["status"], self.mail()), ("blocked", []))
        orch.debate.advance(self.run_)
        self.assertEqual(self.run_.row("SELECT outcome FROM debates WHERE id=?", debate)["outcome"], "abandoned")

    def test_a_refused_task_is_moved_and_the_old_stop_is_only_history(self):
        num = self.worker("codex")
        self.run_.set_task(num, pool="sol", model="old", effort="high")
        self.wrote(turn("task_complete", error=CODEX))
        self.look()
        self.assertIn(f"orch move T{num} --pool", self.mail()[0])
        self.assertIn("do not reword it", self.mail()[0])
        self.assertRegex(self.cli("board"), rf"T{num}\s+refused")
        self.assertIn(f"T{num} queued in sonnet", self.cli("move", f"T{num}", "--pool", "sonnet"))
        task = self.run_.task(num)
        self.assertEqual((task["status"], task["session"], task["model"], task["effort"], task["pane"]),
                         ("queued", None, None, None, None))
        self.run_.set_pane("w1", session="s1", status="idle")  # The old pane closes only now.
        self.watch.reap()
        self.assertIsNone(self.run_.task(num)["session"])
        self.assertIn("You have no task", self.cli("report", "done", "-m", "late", pane="w1"))
        self.assertNotRegex(self.cli("board"), rf"T{num}\s+(refused|blocked)")
        self.assertIn("sol already declined or was refused", self.cli("move", f"T{num}", "--pool", "sol"))
        self.assertEqual(refusal.barred(self.run_, num), {"sol"})
        self.run_.set_task(num, status="blocked")  # An ordinary one, of the next worker.
        self.assertNotRegex(self.cli("board"), rf"T{num}\s+refused")
        self.assertIn("accept, revise", self.run_.owner(self.run_.task(num))[1])
        self.assertIn(f"T{num} sent back", self.cli("revise", f"T{num}", "go again"))
        self.run_.set_task(num, status="accepted")
        data = ledger.collect(self.run_.name)
        row, = data["rows"]
        self.assertEqual((row["status"], row["declined"], row["refused"]), ("accepted", None, None))
        self.assertIn(f"T{num}: sol was refused; moved to sonnet.", ledger.text(data))

    def test_every_decline_of_a_task_is_kept(self):
        num = self.worker()
        self.cli("report", "declined", "-m", "I decline.", pane="w1")
        self.cli("move", f"T{num}", "--pool", "sol")
        kept, = self.run_.task_dir(num).glob("report-declined-1.md")
        self.assertIn("I decline.", kept.read_text())
        self.run_.set_pane("w1", status="reaped")
        self.run_.db.execute("INSERT INTO panes(name,pane_id,role,agent,task,status,started,seen) "
                             "VALUES ('w2','%98','worker','codex',?,'busy',?,?)", (num, time.time(), time.time()))
        self.run_.set_task(num, status="running", pane="w2")
        self.cli("report", "declined", "-m", "Nor I.", pane="w2")
        self.assertEqual(refusal.barred(self.run_, num), {"opus", "sol"})
        self.assertEqual([(stop["pool"], stop.get("to")) for stop in refusal.stops(self.run_.get, num)],
                         [("opus", "sol"), ("sol", None)])
        for pool in ("opus", "sol"):
            self.assertIn("already declined", self.cli("move", f"T{num}", "--pool", pool))
        self.assertIn(f"T{num} queued in sonnet", self.cli("move", f"T{num}", "--pool", "sonnet"))

    def test_the_engine_never_stands_in_with_a_pool_that_declined(self):
        num = self.add("report", "--or", "sol")
        self.run_.set(f"stops.{num}", [{"outcome": "declined", "pool": "sol", "to": "sonnet"}])
        self.run_.set("usage.claude", {"five_hour": {"used_percentage": 100, "resets_at": time.time() + 3600}})
        self.watch.now = time.time()
        self.watch.dispatch()
        self.assertEqual((self.run_.task(num)["pool"], self.status(num)), ("sonnet", "queued"))

    def test_a_decline_cannot_be_accepted_and_moving_it_keeps_the_brief(self):
        num = self.worker()
        (self.run_.task_dir(num) / "feedback.md").write_text("redo")
        self.run_.set_task(num, feedback="redo")
        dep = self.add("next", "--after", f"T{num}")
        self.cli("report", "declined", "-m", "I decline.", pane="w1")
        self.assertIn("Move or cancel it", self.cli("accept", f"T{num}"))
        self.assertEqual((self.status(num), [task["num"] for task in self.run_.ready() if task["num"] == dep]), ("blocked", []))
        self.cli("move", f"T{num}", "--pool", "sol")
        brief = self.temp / "new.md"
        brief.write_text("A replacement brief with enough words in it to pass the check for thin briefs.")
        self.run_.set(f"tail.{num}", "")
        self.assertIn("never started", self.cli("edit", f"T{num}", "--brief", str(brief)))
        with self.run_.tx():
            _, prompt, _, _ = self.watch.take_up(self.run_.task(num), self.run_.config["pools"]["sol"], [], str(self.temp))
        self.assertIn("feedback.md", prompt)
        self.assertNotIn("report.md", prompt)

    def test_a_late_reap_does_not_give_a_moved_task_its_old_session(self):
        num = self.worker()
        self.cli("report", "declined", "-m", "I decline.", pane="w1")
        self.run_.set_pane("w1", status="idle", session="OLD")
        real, movers = refusal.stopped, []

        def move():
            other = store.Run(self.run_.dir)
            with other.tx():
                refusal.move_on(other, num, "sol")
                other.set_task(num, status="queued", pool="sol", pane=None, session=None)
            other.db.close()

        def meanwhile(run, number):
            if not movers:
                movers.append(threading.Thread(target=move))
                movers[0].start()
                movers[0].join(1)  # Held up where the reap holds the run.
            return real(run, number)

        with unittest.mock.patch.object(refusal, "stopped", side_effect=meanwhile), \
                unittest.mock.patch.object(self.watch, "close"):
            self.watch.reap()
        movers[0].join(30)
        self.assertEqual((self.run_.task(num)["pool"], self.run_.task(num)["session"]), ("sol", None))

    def test_a_queued_debate_task_moves_only_within_its_provider(self):
        debate = self.run_.db.execute("INSERT INTO debates(subject,max_rounds,created) VALUES ('Review',1,?)",
                                      (time.time(),)).lastrowid
        num = self.run_.add_task("judge", "a brief", "opus", str(self.temp / "work"), kind="judge", debate=debate)
        self.assertIn("same provider", self.cli("move", f"T{num}", "--pool", "sol"))
        self.assertIn(f"T{num} queued in sonnet", self.cli("move", f"T{num}", "--pool", "sonnet"))

    def test_a_debate_task_that_declined_is_not_moved(self):
        num = self.worker(kind="attack")
        debate = self.run_.db.execute("INSERT INTO debates(subject,max_rounds,created) VALUES ('Review',1,?)",
                                      (time.time(),)).lastrowid
        self.run_.set_task(num, debate=debate)
        self.cli("report", "declined", "-m", "I decline.", pane="w1")
        self.assertIn("orch check", self.cli("move", f"T{num}", "--pool", "sol"))
        self.assertEqual(self.run_.task(num)["status"], "blocked")

    def test_move_keeps_the_task_and_starts_fresh_in_the_chosen_pool(self):
        dep = self.add("first")
        num = self.add("next", "--after", f"T{dep}", "--model", "old", "--effort", "high", "--claim", "review",
                       "--check", "opus", "--test", "true")
        run = self.run_
        run.set_task(num, session="old-id", session_tokens=100)
        brief = run.task_dir(num) / "brief.md"
        saved = (brief.read_bytes(), run.get(f"test.{num}"), run.get(f"check.{num}"), orch.claims.rows(run, False, num))
        self.assertIn(f"T{num} queued in sol", self.cli("move", f"T{num}", "--pool", "sol"))
        task = run.task(num)
        self.assertEqual((task["status"], task["pool"], task["session"], task["model"], task["effort"]),
                         ("queued", "sol", None, None, None))
        self.assertEqual(json.loads(task["deps"]), [dep])
        self.assertEqual(saved, (brief.read_bytes(), run.get(f"test.{num}"), run.get(f"check.{num}"),
                                 orch.claims.rows(run, False, num)))
        run.set_task(dep, status="accepted")
        run.set("usage.codex", {"signed_out": True})
        self.watch.dispatch()
        self.assertEqual((run.task(num)["status"], run.task(num)["pool"]), ("queued", "sol"))

    def test_move_checks_the_pool_rules_and_task_status(self):
        num = self.add("next")
        self.run_.set_task(num, worktree=1)
        move = ("move", f"T{num}", "--pool", "opus")
        self.assertIn("--why", self.cli(*move))
        self.assertIn("--hard", self.cli(*move, "--why", "design"))
        self.assertIn(f"T{num} queued in opus", self.cli(*move, "--why", "design", "--hard"))
        self.run_.set_task(num, status="running")
        self.assertIn(f"orch say T{num}", self.cli("move", f"T{num}", "--pool", "sonnet"))

    def test_add_needs_a_repository_for_a_worktree_even_with_from_commit(self):
        brief = self.temp / "brief.md"
        brief.write_text("This brief has enough words in it to pass the check for thin briefs.")
        args = ("add", "a task", "--brief", str(brief), "--worktree", "--from-commit")
        self.assertIn("Add --cwd with the repository's folder", self.cli(*args))
        self.assertEqual(self.run_.tasks(), [])
        repo = self.temp / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        self.assertIn("T1 queued", self.cli(*args, "--cwd", str(repo)))


if __name__ == "__main__":
    unittest.main()
