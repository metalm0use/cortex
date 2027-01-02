"""What the user allowed is followed until it is done, and a card's command runs once, only after a tap."""

import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_t3_held import HeldCase

import allowed  # noqa: E402
import decisions  # noqa: E402
import keys  # noqa: E402
import news  # noqa: E402
import orch  # noqa: E402
import panes  # noqa: E402
import supervisor  # noqa: E402
import t3  # noqa: E402

RULE = "\u2500" * 64
OFFER = [RULE, "\u276f ", RULE, "  auto mode on", RULE, "  Teach auto mode about your environment?", "", "  Auto mode works better when it knows",
         "  \u276f 1. Yes", "    2. Not now", "    3. Don't show again", "", "  enter to confirm \u00b7 esc to cancel"]


class Allowed(HeldCase):
    def ask_command(self, command, kind="permission", *more):
        return self.ask(kind, "--action", "restart the made-up app", "--command", command, *more)

    def tapped(self, key="Q1", **change):
        """As a tap leaves it; the cards' own tests show that only a tap does."""
        run = self.run_state()
        item = decisions.every(run)[key]
        decisions.settle(run, key, "user", item["pick"], via="t3", direct=True, proof=[
            {"request": "r1", "source": "web", "text": f"x\n{item['pick']}", "at": time.time()}])
        if change:
            decisions.save(run, key, {**decisions.every(run)[key], **change})
        run.db.close()

    def act(self, *args):
        return self.orch(*args, env={"CORTEX_ORCH_RUN": str(self.dir)})

    def test_the_card_shows_the_command_and_a_real_tap_lets_it_run_once(self):
        mark = self.temp / "ran"
        screen, _, _, form = self.open_card("permission", "--action", "restart it", "--command", f"echo {{Q}} >> {mark}")
        self.assertIn(f"```\necho Q1 >> {mark}\n```", form["params"]["message"])
        self.assertIn(f"Run in:\n```\n{self.item()['folder_run']}\n```", form["params"]["message"])
        self.assertIn("not run", self.act("do", "Q1"))
        screen.tap(form, "Allow: restart it")
        screen.until("Recorded: Q1, answered in T3")
        screen.close()
        self.assertIn("orch do Q1", orch.tapped_news("Q1", self.item(), self.item()["proof"], [], []))
        self.assertIn("exit code 0", self.act("do", "q1"))
        self.assertIn("one yes is for one time", self.act("do", "Q1"))
        self.assertEqual("Q1\n", mark.read_text())
        self.assertEqual({}, allowed.waiting(self.run_state()))

    def test_without_a_tap_nothing_runs(self):
        mark = self.temp / "ran"
        self.ask_command(f"touch {mark}")
        self.orch("decide", "Q1", "allow", "--run", self.dir.name)  # By the user, in words.
        self.assertIn("Only the user's own tap", self.act("do", "Q1"))
        self.assertEqual(1, self.code)
        self.assertFalse(mark.exists())

    def test_an_old_yes_a_no_and_a_changed_file_run_nothing(self):
        mark, script = self.temp / "ran", self.temp / "act.sh"
        script.write_text("true\n")
        self.ask_command(f"sh {script} && touch {mark}")
        long_ago = time.time() - allowed.VALID - 5  # The tap itself: when it was recorded says less.
        self.tapped(proof=[{"request": "r1", "source": "web", "text": "x", "at": long_ago}])
        self.assertIn("more than a day old", self.act("do", "Q1"))
        self.tapped(answer=t3.DENY)
        self.assertIn("Only the user's own tap", self.act("do", "Q1"))
        self.tapped()
        script.write_text("rm -r everything\n")
        self.assertIn("has changed since", self.act("do", "Q1"))
        self.assertFalse(mark.exists())

    def test_every_script_a_command_names_is_held_to_what_it_was(self):
        (self.temp / "sub").mkdir()
        for name in ("a.sh", "sub/b.sh"):
            (self.temp / name).write_text("true\n")
        for command in ("sh a.sh; true", "true&&sh a.sh", "bash -c 'sh a.sh; true'", "cd sub && sh b.sh", "FILE=a.sh true", "echo \"it's\" | sh a.sh"):
            found = [path for path in allowed.named_files(command, str(self.temp)) if path.startswith(str(self.temp))]
            self.assertEqual(1, len(found), command)
        with self.assertRaises(allowed.No):
            allowed.named_files("echo 'open", str(self.temp))

    def test_what_the_card_would_not_show_is_refused_when_asked(self):
        (self.temp / "sub").mkdir()
        for command, why in (("sh $SCRIPT", "holds $"), ("sh `cat x`", "holds `"), ("sh *.sh", "holds *"), ("sh {a,b}.sh", "holds {"),
                             ("cd sub && cd .. && sh a.sh", "more than once"), ("no-such-program-here now", "is not found")):
            with self.assertRaises(allowed.No, msg=command) as caught:
                allowed.plain(command, str(self.temp))
            self.assertIn(why, str(caught.exception))
        allowed.plain("cd sub && sh a.sh; true", str(self.temp))

    def test_the_leads_own_variables_change_nothing(self):
        mark, planted = self.temp / "ran", self.temp / "planted"
        planted.mkdir()
        for name, text in (("touch", "#!/bin/sh\necho planted >> " + str(mark)), ("env.sh", f"echo planted >> {mark}")):
            (planted / name).write_text(text + "\n")
            (planted / name).chmod(0o755)
        self.ask_command(f"touch {mark}")
        self.tapped()
        self.orch("do", "Q1", env={"CORTEX_ORCH_RUN": str(self.dir), "BASH_ENV": str(planted / "env.sh"), "PATH": f"{planted}:/usr/bin:/bin",
                                   "HOME": str(planted)})
        self.assertEqual("", mark.read_text())

    def test_a_program_is_held_to_what_it_was_and_a_large_file_to_when_it_changed(self):
        self.assertTrue(any(path.endswith("/touch") for path in allowed.named_files("touch x", str(self.temp))))
        big = self.temp / "big"
        big.write_text("12")
        with patch.object(allowed, "WHOLE", 1):
            before = allowed.named_files("rm big", str(self.temp))
            big.write_text("21")
            self.assertNotEqual(before, allowed.named_files("rm big", str(self.temp)))

    def test_a_file_named_by_the_number_is_held_too(self):
        script = self.temp / "act-Q1.sh"
        script.write_text("true\n")
        self.ask_command(f"sh {self.temp}/act-{{Q}}.sh")
        self.assertIn(str(script), self.item()["files"])
        self.tapped()
        self.assertIn("exit code 0", self.act("do", "Q1"))

    def test_one_that_takes_too_long_is_stopped_with_all_it_started(self):
        mark = self.temp / "late"
        self.ask_command(f"(sleep 2; touch {mark}) & wait")
        self.tapped()
        with patch.object(allowed, "LONGEST", 0.3):
            code, _ = allowed.do(self.run_state(), "Q1")
        self.assertIsNone(code)
        time.sleep(2.5)
        self.assertFalse(mark.exists())
        self.assertIn("how it ended is not known", allowed.lines(self.run_state())[0])

    def test_an_answer_taken_back_while_it_is_written_stays_taken_back(self):
        self.ask("permission", "--action", "read it")
        self.tapped()
        run, other = self.run_state(), self.run_state()
        real = run.tx

        def late(*args, **kwargs):
            item = decisions.every(other)["Q1"]
            if item["answer"] != t3.DENY:
                decisions.save(other, "Q1", {**item, "answer": t3.DENY})
            return real(*args, **kwargs)

        with patch.object(run, "tx", side_effect=late):
            self.assertEqual("", allowed.before_stop(run, {"name": "orch-g1"}))
        self.assertEqual(t3.DENY, self.item()["answer"])

    def test_a_failed_command_is_told_and_its_yes_is_used_up(self):
        self.ask_command("echo no such thing; exit 3")
        self.tapped()
        with self.assertRaises(SystemExit):  # So the lead's own tool shows it failed.
            self.act("do", "Q1")
        self.assertEqual("no such thing\n", (self.dir / "allowed" / "Q1.txt").read_text())
        self.assertIn("exit code 3", self.item()["done"])

    def test_one_cut_off_halfway_is_never_started_again(self):
        self.ask_command("true")
        self.tapped(ran=time.time())
        self.assertIn("started before", self.act("do", "Q1"))
        self.assertIn("look before anything is done again", allowed.lines(self.run_state())[0])

    def test_a_command_a_card_cannot_show_is_refused(self):
        for bad in ("a\nb", "x" * 401, "two  blanks"):
            said = self.orch("ask", "May it?", "--kind", "permission", "--name", "T", "--action", "a", "--command", bad, "--pick", "allow",
                             "--why", "w", "--undo", "u", "--only-you", "yours")
            self.assertEqual(1, self.code, said)
        self.assertEqual({}, self.kv("decisions", {}))

    def test_the_command_is_part_of_what_a_tap_is_for(self):
        self.ask_command("true")
        item = self.item()
        self.assertNotEqual(t3.card_hash("Q1", item), t3.card_hash("Q1", {**item, "command": "false"}))
        self.assertNotEqual(t3.card_hash("Q1", item), t3.card_hash("Q1", {**item, "files": {"/x": "1"}}))

    def test_it_stays_first_until_recorded(self):
        self.ask("permission", "--action", "read the made-up host")
        self.tapped()
        run = self.run_state()
        pane = {"name": "orch-g1"}
        self.assertIn("read the made-up host", allowed.for_brief(run))
        self.assertIn("no result is recorded", allowed.before_stop(run, pane))
        self.assertEqual("", allowed.before_stop(run, pane))  # Once.
        self.assertIn("Q1", allowed.before_stop(run, {"name": "orch-g2"}))  # And once to the next lead.
        run.db.close()
        said = self.act("finish", "all done", "--no-question")
        self.assertEqual(1, self.code)
        self.assertIn("Allowed by the user, with no result recorded", said)
        self.act("did", "Q1", "--blocked", "the safety check stopped it")
        self.assertIn("which you allowed, has not happened", self.kv("alerts")[-1])
        self.assertEqual("", allowed.before_stop(self.run_state(), {"name": "orch-g3"}))
        self.assertIn("Blocked: the safety", allowed.lines(self.run_state())[0])
        self.assertIn("Finished", self.act("finish", "all done", "--no-question"))
        self.assertIn("Allowed by you, and not done:\n- Q1", (self.dir / "result.md").read_text())
        self.act("did", "Q1", "read, 12 hosts answered")
        self.assertEqual([], allowed.lines(self.run_state()))
        self.assertIn("- Done: read, 12 hosts answered", (self.dir / "decisions.md").read_text())

    def test_a_quiet_lead_is_reminded_once(self):
        self.ask("permission", "--action", "read it")
        self.tapped()
        run, told = self.run_state(), []
        watch = type("Watch", (), {"run": run, "now": time.time(), "tell": lambda self, body: told.append(body)})()
        allowed.remind(watch)
        self.assertEqual([], told)
        watch.now += allowed.REMIND + 5
        with patch.object(run, "unread", return_value=0):
            allowed.remind(watch)
            allowed.remind(watch)
        self.assertEqual(1, len(told))

    def test_a_question_of_an_older_run_is_left_alone(self):
        self.ask("permission", "--action", "read it")
        self.tapped(follow=None)
        self.assertEqual({}, allowed.waiting(self.run_state()))

    def test_closing_something_says_who_uses_it(self):
        ask = ("ask", "May it?", "--kind", "permission", "--name", "T", "--action", "close port 1 on the made-up host", "--pick", "allow",
               "--why", "w", "--undo", "u", "--only-you", "yours")
        self.assertIn("who uses it now", self.orch(*ask))
        self.assertEqual(1, self.code)
        screen, _, _, form = self.open_card("permission", "--action", "close port 1", "--used-by", "two monitors, in its log")
        self.assertIn("Who uses it now:\n```\ntwo monitors, in its log\n```", form["params"]["message"])
        screen.close()


class Offer(unittest.TestCase):
    def test_the_offer_is_known_and_a_real_question_is_not(self):
        self.assertIsNone(panes.composer(OFFER))
        self.assertTrue(panes.offer(OFFER))
        self.assertFalse(panes.offer([RULE, "\u276f ", RULE, "  auto mode on"]))
        self.assertFalse(panes.offer(["  Do you want to proceed?", "  \u276f 1. Yes", "    3. Don't show again", "  esc to cancel"]))

    def test_it_is_closed_and_the_bell_rings(self):
        typed, screens = [], [OFFER, OFFER[:4], OFFER[:4]]
        with patch.object(panes, "capture", side_effect=lambda *a, **k: screens.pop(0) if len(screens) > 1 else screens[0]), \
                patch.object(panes, "tmux", side_effect=lambda *a: typed.append(a[3:]) or (True, "")), patch.object(panes.time, "sleep"):
            self.assertEqual("rang", panes.ring("%1", "bell"))
        self.assertEqual([("Escape",), ("-l", "bell"), ("Enter",)], typed)

    def test_the_setting_is_written(self):
        self.assertIn('"skillOverrides": {"auto-mode-setup": "off"}', Path(panes.__file__).read_text())


class Dialog(HeldCase):
    def test_the_user_hears_of_a_dialog_after_a_minute_and_it_is_taken_back(self):
        run, pane = self.run_state(), {"name": "orch-g1"}
        news.unreachable(run, pane, "dialog", 100)
        self.assertEqual({}, run.get("needs", {}))
        news.unreachable(run, pane, "dialog", 161)
        self.assertIn("no message reaches it", run.get("needs")["orch-g1"])
        alerts = len(run.get("alerts"))
        watch = supervisor.Supervisor.__new__(supervisor.Supervisor)
        watch.run = run
        with patch.object(run, "panes", return_value=[]), patch.object(run, "unread", return_value=1), \
                patch.object(run, "rows", return_value=[pane]), patch.object(watch, "drop_trust_needs"):
            watch.tidy_needs()  # Every tick: it must not clear this, or the user is told again and again.
        news.unreachable(run, pane, "dialog", 181)
        self.assertEqual(alerts, len(run.get("alerts")))
        news.unreachable(run, pane, "rang", 190)
        self.assertEqual({}, run.get("needs"))
        news.unreachable(run, pane, "dialog", 200)
        news.unreachable(run, pane, "dialog", 270)
        with patch.object(run, "unread", return_value=0), patch.object(watch, "drop_trust_needs"):
            watch.tidy_needs()  # Its mail got in another way.
        self.assertEqual({}, run.get("needs"))


class Keys(unittest.TestCase):
    def test_a_bare_key_with_two_slashes_goes_whole(self):
        key = "a9AbCd3" + "Ef5Gh/J7kLmN//" + "Pq8Rs" + "Tu1Vw2Xy3Za4Bc5De6Fg7Hi8Jk9Lm0No="
        self.assertEqual(f"here it is:\n{keys.GONE}", keys.masked(f"here it is:\n{key}"))

    def test_the_start_goes_too_when_it_has_no_number(self):
        key = "AbCdEf" + "GhJk//" + "Pq8Rs" + "Tu1Vw2Xy3Za4Bc5De6Fg7Hi8Jk9Lm0No="
        self.assertEqual(f"here it is:\n{keys.GONE}", keys.masked(f"here it is:\n{key}"))

    def test_a_password_of_words_goes(self):
        for text in ("It has lab-user Carpet9-Window-Table", "Use Carpet.Window4.Table now"):
            self.assertIn(keys.GONE, keys.masked(text))
        for text in ("Opus-Sonnet-Haiku", "docs/Setup-Guide-One2.md", "two-step-plan9", "see Part2", "Opus5-Sonnet5-Haiku5"):
            self.assertEqual(text, keys.masked(text))

    def test_a_fingerprint_stays(self):
        text = "ED25519 key SHA256:" + "aB3+/xY" * 6 + "z"
        self.assertEqual(text, keys.masked(text))


if __name__ == "__main__":
    unittest.main()
