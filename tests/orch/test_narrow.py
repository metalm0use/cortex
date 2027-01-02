"""A narrow pane: Claude draws the run's title into the rule above its prompt, and mail still has to get there."""

import textwrap
import time
import unittest
from unittest.mock import patch

import test_engine
from test_engine import panes

EngineTest = test_engine.MailTests.__base__

WIDTHS = (30, 40, 64, 120)
NAMES = ("kite-0101-101010", "orchard-inventory-sync-1227-003644")
STATUS = ["  w3 T4  Sonnet 5.6 medium", "  ⏵⏵ auto mode on"]


def titled(width: int, run: str, pane: str = "w3") -> str:
    """The upper rule as Claude draws it: the title fills the right end, and is cut where the pane is too narrow."""
    label = f"{run} {pane}"
    if len(label) + 2 <= width:
        return ("─" * (width - len(label) - 3) + " " if len(label) + 3 <= width else "") + label + " ─"
    return f" {(run + ' ')[:width - 4]}… ─"


def box(width: int, run: str, *typed: str) -> list[str]:
    first, *more = typed or ("",)
    return ["● The tests pass.", "", titled(width, run), f"❯ {first}".rstrip(), *(f"  {line}" for line in more),
            "─" * width, *STATUS]


def wrapped(lines: list[str], width: int) -> list[str]:
    """What tmux shows of lines that are wider than the pane."""
    return [piece.rstrip() for line in lines for piece in
            ([line[at:at + width] for at in range(0, len(line), width)] or [""])]


def folded(lines: list[str], width: int) -> list[str]:
    """What a CLI draws itself in a narrow pane: words wrapped, the indent kept."""
    found = []
    for line in lines:
        indent = " " * (len(line) - len(line.lstrip()))
        found += textwrap.wrap(line, width, subsequent_indent=indent + "  ", drop_whitespace=True) or [""]
    return found


DIALOGS = {
    "folder trust": [" Accessing workspace:", "", " /home/sam/projects/orchard", "",
                     " Quick safety check: Is this a project you created or one you trust?", "",
                     " ❯ 1. Yes, I trust this folder", "   2. No, exit", "", " Enter to confirm · Esc to cancel"],
    "permission": [" Bash command", "", "   rm -r build", "", " Do you want to proceed?", " ❯ 1. Yes",
                   "   2. Yes, and don't ask again for rm commands", "   3. No", "", " Esc to cancel · Tab to amend"],
    "model choice": [" Select model", " Switch between models for this session.", "", "   1. Default",
                     " ❯ 2. Opus", "   3. Haiku", "", " Enter to confirm · Esc to cancel"],
    "a question": [" Which store should the sync use?", "", "❯ 1. SQLite", "     One file, no server.", "  2. Postgres",
                   "", " Enter to select · ↑/↓ to navigate · Esc to cancel"],
}


class NarrowBoxTests(unittest.TestCase):
    def each(self, check):
        for width in WIDTHS:
            for name in NAMES:
                with self.subTest(width=width, name=name):
                    check(width, name)

    def test_an_empty_prompt_is_read_at_every_width(self):
        self.each(lambda width, name: self.assertEqual(panes.composer(box(width, name)), "", box(width, name)))

    def test_typed_and_dim_text_are_read_as_before(self):
        def check(width, name):
            self.assertEqual(panes.composer(box(width, name, "half a thou")), "half a thou")
            self.assertEqual(panes.composer_box(box(width, name, "first", "second"))[:2], ["first", "  second"])
            self.assertEqual(panes.composer(box(width, name, "\x1b[2mTry a prompt\x1b[0m")), "")
        self.each(check)

    def test_rules_wrapped_by_a_pane_made_narrower_still_frame_the_box(self):
        for name in NAMES:
            for width in (30, 40):
                with self.subTest(width=width, name=name):
                    self.assertEqual(panes.composer(wrapped(box(64, name), width)), "")

    def test_an_upper_rule_of_another_width_is_not_believed(self):
        def check(width, name):
            screen = box(width, name)
            screen[2] = screen[2][:-4] + " ─"
            if not screen[2].startswith("──"):
                self.assertIsNone(panes.composer(screen), screen)
        self.each(check)

    def test_a_box_without_its_lower_rule_is_not_one(self):
        self.each(lambda width, name: self.assertIsNone(panes.composer(box(width, name)[:4])))

    def test_no_dialog_reads_as_a_prompt(self):
        for kind, dialog in DIALOGS.items():
            def check(width, name):
                for above in ([], ["─" * width], [titled(width, name)], box(width, name)[:-2]):
                    for shown in (folded(dialog, width), wrapped(dialog, width)):
                        screen = [*above, *shown]
                        self.assertIsNone(panes.composer(screen), (kind, screen))
            self.each(check)

    def test_a_pointer_between_two_rules_with_a_footer_is_a_dialog(self):
        for width in WIDTHS:
            screen = ["─" * width, "❯ Yes", "  No", "─" * width, *folded(["  Enter to select · Esc to cancel"], width)]
            self.assertIsNone(panes.composer(screen), screen)


class UndeliveredMailTests(EngineTest):
    def idle_worker(self):
        num = self.add("idle")
        self.until(lambda: self.status(num) == "running" and self.run_.pane(self.run_.task(num)["pane"])["status"] == "idle",
                   "the worker's turn ends")
        return num, self.run_.task(num)["pane"]

    def told(self):
        return [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest='orch' ORDER BY id")
                if "engine fault" in row["body"].lower()]

    def pass_(self, seconds):
        self.watch.now += seconds
        self.watch.deliver()

    def test_mail_that_cannot_be_typed_is_reported_once_as_a_fault(self):
        num, name = self.idle_worker()
        with patch.object(panes, "ring", return_value="dialog"):
            self.run_.send(f"T{num}", "orch", "use the other file")
            self.watch.now = time.time()
            self.pass_(0)
            self.pass_(119)
            self.assertEqual(self.told(), [])
            self.pass_(2)
            self.pass_(600)
        self.assertEqual(len(self.told()), 1)
        self.assertIn(f"{name} (T{num})", self.told()[0])
        self.assertNotIn("showing a dialog", self.told()[0])

    def test_a_worker_still_waiting_for_a_claim_is_left_to_wait(self):
        num, _name = self.idle_worker()
        self.run_.db.execute("INSERT INTO claims (task,name,why,asked) VALUES (?,?,?,?)", (num, "full-tests", "", time.time()))
        with patch.object(panes, "ring", return_value="dialog"):
            self.run_.send(f"T{num}", "orch", "a note")
            self.watch.now = time.time()
            self.pass_(0)
            self.pass_(600)
            self.assertEqual(self.told(), [])
            self.run_.db.execute("UPDATE claims SET held=? WHERE task=?", (time.time(), num))
            self.pass_(1)
            self.pass_(121)
        self.assertEqual(len(self.told()), 1)

    def test_a_turn_in_between_starts_the_two_minutes_again(self):
        num, name = self.idle_worker()
        with patch.object(panes, "ring", return_value="dialog"), patch.object(panes, "working", return_value=True):
            self.run_.send(f"T{num}", "orch", "a note")
            self.watch.now = time.time()
            self.pass_(0)
            self.run_.set_pane(name, status="busy", seen=self.watch.now)
            self.pass_(100)
            self.run_.set_pane(name, status="idle")
            self.pass_(100)
        self.assertEqual(self.told(), [])


del EngineTest  # Borrowed as a base only; do not collect it twice.

if __name__ == "__main__":
    unittest.main()
