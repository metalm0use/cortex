"""A wake reaches the lead only once its own session records the offer."""

import json
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_engine import WorkerTests, orch, panes, patrol, supervisor

EngineTest = WorkerTests.__bases__[0]
del WorkerTests


class NewsTests(EngineTest):
    def wake(self, text):
        name = self.orch_pane()["name"]
        start = len(self.heard(name))
        self.run_.send("orch", "user", text)
        self.until(lambda: text in self.heard(name)[start:] and not self.run_.unread("orch")
                   and self.orch_pane()["status"] == "idle", f"the lead gets {text}")
        return self.heard(name)[start:]

    def bell(self, name):
        """What the engine types into an idle pane that has mail."""
        self.run_.set_pane(name, status="idle", rang=0)
        self.watch.now = time.time()
        with patch.object(panes, "ring", return_value="rang") as ring:
            self.watch.deliver()
        return ring.call_args.args[1]

    def test_a_bell_whose_mail_comes_with_it_sends_nobody_to_fetch_it(self):
        self.run_.send("orch", "user", "for the lead")
        line = self.bell("orch-g1")
        self.assertIn("attached to this line", line)
        self.assertNotIn("Run: orch inbox", line)
        brought = orch.on_prompt(self.run_, self.orch_pane(), {"prompt": line})["hookSpecificOutput"]["additionalContext"]
        self.assertIn("for the lead", brought)
        with patrol.session_file(self.orch_pane()).open("a") as handle:  # As Claude Code records what a hook added.
            handle.write(json.dumps({"type": "attachment", "attachment": {
                "type": "hook_additional_context", "content": [brought]}}) + "\n")
        self.assertIn("No new messages", self.cli("inbox", pane="orch-g1"))

    def test_a_workers_bell_says_the_mail_is_attached_and_unbrought_mail_stays(self):
        num = self.add("idle")
        self.until(lambda: self.status(num) == "running" and self.pane(num)["status"] == "idle", "the worker waits")
        self.run_.set_task(num, waiting="a build", due=time.time() + 900)
        name = self.run_.task(num)["pane"]
        self.run_.send(name, "orch", "for the worker")
        self.assertIn("attached to this line", self.bell(name))
        self.assertIn("for the worker", self.cli("inbox", pane=name))  # No hook ran, so it was never taken.
        self.run_.send(name, "orch", "and another")
        brought = orch.on_prompt(self.run_, self.run_.pane(name), {"prompt": self.bell(name)})
        self.assertIn("and another", brought["hookSpecificOutput"]["additionalContext"])
        self.assertIn("No new messages", self.cli("inbox", pane=name))

    def test_a_bell_says_to_fetch_what_does_not_show_below_it(self):
        for number in range(9):
            self.run_.send("orch", "user", f"note {number}")
        self.assertIn("If fewer than 9 show below it: orch inbox", self.bell("orch-g1"))

    def test_a_nul_cannot_cut_a_message_short(self):
        self.run_.send("orch", "user", "partial\0missing")
        line = self.bell("orch-g1")
        brought = orch.on_prompt(self.run_, self.orch_pane(), {"prompt": line})["hookSpecificOutput"]["additionalContext"]
        self.assertIn("partialmissing", brought)

    def pane(self, num):
        return self.run_.pane(self.run_.task(num)["pane"])

    def test_a_codex_worker_is_still_told_to_fetch_its_mail(self):
        num = self.add("idle", pool="sol")
        self.until(lambda: self.status(num) == "running" and self.pane(num)["status"] == "idle", "the worker waits")
        self.run_.set_task(num, waiting="a build", due=time.time() + 900)
        name = self.run_.task(num)["pane"]
        self.run_.send(name, "orch", "for the worker")
        self.assertIn("Run: orch inbox", self.bell(name))

    def test_wakes_include_only_the_board_lines_that_changed(self):
        self.run_.need("first", "first board change")
        first = self.wake("first letter")
        self.assertIn("Board changes", first)
        self.assertIn("first board change", first)
        self.run_.need("second", "second board change")
        second = self.wake("second letter")
        self.assertIn("second board change", second)
        self.assertNotIn("first board change", second)
        third = self.wake("third letter")
        self.assertNotIn("Board changes", third)
        self.assertNotIn("second letter", third)

    def test_fallback_bells_back_off_and_ring_for_new_mail(self):
        (self.run_.dir / "lose-news").touch()
        (self.run_.dir / "leave-inbox-unread").touch()
        ident = self.run_.send("orch", "user", "please keep this")
        self.until(lambda: "Run: orch inbox" in self.heard("orch-g1"), "the fallback bell", seconds=8)
        self.assertEqual(self.run_.get("news.retry", {}).get("losses"), 2)
        self.assertEqual(self.run_.unread("orch"), 1)
        self.assertIsNone(self.run_.row("SELECT delivered FROM messages WHERE id=?", ident)["delivered"])
        first = self.watch.now
        with patch.object(panes, "ring", return_value="rang") as ring, patch.object(supervisor, "RING_AGAIN", 20):
            def deliver_at(offset, rings):
                self.run_.set_pane("orch-g1", status="idle")
                self.watch.now = first + offset
                self.watch.deliver()
                self.assertEqual(ring.call_count, rings, f"after {offset}s")

            deliver_at(3, 0)
            deliver_at(59, 0)
            deliver_at(60, 1)
            deliver_at(61, 1)
            self.run_.send("orch", "user", "newer letter")
            deliver_at(62, 2)
            self.assertIn("2 new message(s)", ring.call_args.args[1])
            deliver_at(121, 2)
            deliver_at(122, 3)
            deliver_at(241, 3)
            deliver_at(242, 4)
            deliver_at(541, 4)
            deliver_at(542, 5)
            deliver_at(841, 5)
            deliver_at(842, 6)
            self.assertEqual(self.run_.unread("orch"), 2)
        inbox = self.cli("inbox", pane="orch-g1")
        self.assertIn("please keep this", inbox)
        self.assertIn("newer letter", inbox)
        self.assertEqual(self.run_.unread("orch"), 0)

    def test_dead_lead_leaves_the_offer_for_its_successor(self):
        pane = self.orch_pane()
        ident = self.run_.send("orch", "user", "for the next lead")
        offered = orch.on_prompt(self.run_, pane, {"prompt": "[orch] wake"})
        self.assertIn("for the next lead", str(offered))
        self.assertIsNone(self.run_.row("SELECT delivered FROM messages WHERE id=?", ident)["delivered"])
        panes.tmux("kill-pane", "-t", pane["pane_id"])
        self.until(lambda: (next_pane := self.orch_pane()) and next_pane["name"] != pane["name"]
                   and "for the next lead" in self.heard(next_pane["name"])
                   and not self.run_.unread("orch"), "the successor gets the offer")

    def test_lost_file_tail_is_reoffered(self):
        pane = self.orch_pane()
        path = patrol.session_file(pane) or self.temp / "transcript.jsonl"
        self.run_.send("orch", "user", "after a shortened transcript")
        offered = orch.on_prompt(self.run_, pane, {"prompt": "[orch] wake"})
        self.assertIn("[news ", str(offered))
        path.write_text("")
        self.run_.set_pane(pane["name"], status="idle")
        got = orch.on_prompt(self.run_, self.orch_pane(), {"prompt": "[orch] wake"})
        self.assertIn("after a shortened transcript", str(got))
        self.assertNotEqual(offered, got)

    def test_a_stop_hook_that_dies_can_retry_from_idle(self):
        pane = self.orch_pane()
        self.run_.send("orch", "user", "lost after the stop hook committed")
        offered = orch.on_stop(self.run_, pane, {})
        self.assertIn("[news ", str(offered))
        self.assertEqual(self.orch_pane()["status"], "busy")
        self.run_.set("news.offer", {**self.run_.get("news.offer"), "at": time.time() - 61})
        self.run_.set_pane(pane["name"], seen=time.time() - 61)
        self.until(lambda: "lost after the stop hook committed" in self.heard(pane["name"])
                   and not self.run_.unread("orch"), "the dropped stop hook's mail is heard", seconds=6)

    def test_explicit_board_and_brief_start_a_new_view(self):
        self.run_.need("first", "seen in board")
        self.assertIn("seen in board", self.cli("board", pane="orch-g1"))
        self.assertNotIn("Board changes", self.wake("after board"))
        self.run_.need("second", "seen in brief")
        self.assertIn("seen in brief", self.cli("brief", pane="orch-g1"))
        self.run_.need("third", "after both explicit views")
        after = self.wake("after brief")
        self.assertIn("after both explicit views", after)
        self.assertNotIn("seen in board", after)
        self.assertNotIn("seen in brief", after)

    def test_limits_keep_full_text_and_count_unread(self):
        pane = self.orch_pane()
        body = "large " + "♥" * 9000
        for index in range(6):
            self.run_.send("orch", "user", body + str(index))
        hook = orch.on_prompt(self.run_, pane, {"prompt": "[orch] wake"})
        text = hook["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(text), 6000)
        self.assertIn("4 more unread", text)
        files = [line.split("Full message: ", 1)[1] for line in text.splitlines() if "Full message: " in line]
        self.assertEqual(len(files), 2)
        self.assertEqual([Path(path).read_text() for path in files], [body + "0", body + "1"])
        with patrol.session_file(pane).open("a") as handle:
            handle.write(json.dumps({"type": "attachment", "attachment": {
                "type": "hook_additional_context", "content": [text]}}) + "\n")
        orch.on_stop(self.run_, self.orch_pane(), {})
        self.assertEqual(self.run_.unread("orch"), 4)

    def test_warm_ring_keeps_the_board_for_the_next_real_wake(self):
        self.cli("board", pane="orch-g1")
        before = self.run_.get("news.board")
        self.run_.need("new", "board line during warm ring")
        self.watch.now = time.time()
        with patch.object(supervisor.policy, "keep_warm", return_value=True):
            self.watch.keep_warm()
        self.until(lambda: supervisor.WARM_LINE in self.heard("orch-g1")
                   and self.orch_pane()["status"] == "idle", "the warm turn ends")
        self.assertNotIn("board line during warm ring", self.heard("orch-g1"))
        self.assertEqual(self.run_.get("news.board"), before)
        self.assertIn("board line during warm ring", self.wake("a real letter"))


class PasteTests(unittest.TestCase):
    def test_a_tab_becomes_a_space_and_joins_no_words(self):
        with patch.object(panes.subprocess, "run") as load, patch.object(panes, "tmux", return_value=(True, "")):
            load.return_value.returncode = 0
            panes.paste_text("%0", "run git\tstatus\x07")
        self.assertEqual(load.call_args.kwargs["input"], b"run git status")


class CodexNewsTests(EngineTest):
    orch_pool = "astra"
    wake = NewsTests.wake
    test_wakes_include_only_the_board_lines_that_changed = NewsTests.test_wakes_include_only_the_board_lines_that_changed
    test_fallback_bells_back_off_and_ring_for_new_mail = NewsTests.test_fallback_bells_back_off_and_ring_for_new_mail

    def missed_enter(self, compact, edited=False):
        pane = self.orch_pane()
        pasted, box = [], ["› "]
        accepts_enter = False

        def paste(_, text):
            pasted.append(text)
            lines = text.splitlines()
            box[:] = [f"› [Pasted Content {len(text)} chars]"] if compact else [f"› {lines[0]}", *lines[1:]]
            return True

        def enter(*args):
            self.assertEqual(args, ("send-keys", "-t", pane["pane_id"], "Enter"))
            if accepts_enter:
                with patrol.session_file(pane).open("a") as handle:
                    handle.write(json.dumps({"payload": {"type": "user_message", "message": pasted[-1]}}) + "\n")
                box[:] = ["› "]
            return True, ""

        self.run_.send("orch", "user", "a wake with a missed Enter")
        self.watch.now = time.time()
        with patch.object(panes, "capture", side_effect=lambda *args, **kw: list(box)), \
                patch.object(panes, "paste_text", side_effect=paste), patch.object(panes, "tmux", side_effect=enter) as keys, \
                patch.object(panes.time, "sleep"):
            self.watch.deliver()
            self.assertEqual(self.run_.unread("orch"), 1)
            self.assertEqual(len(pasted), 1)
            self.assertEqual(keys.call_count, 4)
            if edited:
                box[:] = ["› [Pasted Content 999 chars]"]
            accepts_enter = True
            self.watch.now += 2
            self.watch.deliver()
            supervisor.news.settle(self.run_)
            self.assertEqual(self.run_.unread("orch"), int(edited))
            self.assertEqual(keys.call_count, 4 if edited else 5)
            self.assertEqual(len(pasted), 1)

    def test_retries_enter_on_its_own_leftover_paste(self):
        self.missed_enter(compact=False)

    def test_retries_enter_on_its_own_compact_paste(self):
        self.missed_enter(compact=True)

    def test_leaves_a_changed_paste_alone(self):
        self.missed_enter(compact=True, edited=True)

    def test_occupied_prompt_is_left_alone_until_it_is_empty(self):
        pane = self.orch_pane()
        ident = pane["pane_id"]
        self.until(lambda: panes.composer(panes.capture(ident)) == "", "the empty prompt is drawn")
        self.assertTrue(panes.tmux("send-keys", "-t", ident, "-l", "a draft")[0])
        self.until(lambda: panes.composer(panes.capture(ident)) == "a draft", "the draft appears")
        self.run_.send("orch", "user", "for after the draft")
        self.watch.now = time.time()
        self.watch.deliver()
        self.assertEqual(panes.composer(panes.capture(ident)), "a draft")
        self.assertEqual(self.run_.unread("orch"), 1)
        self.assertIsNone(self.run_.get("news.offer"))
        panes.tmux("send-keys", "-t", ident, "Enter")
        self.until(lambda: "[news " in self.heard(pane["name"]) and not self.run_.unread("orch"),
                   "the lead gets a paste after finishing the draft", seconds=6)


del EngineTest
