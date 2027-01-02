"""`orch attach` finds what is live; other commands keep choosing as they did."""

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[2] / "skills" / "harness" / "panoptes"
sys.path.insert(0, str(SKILL / "scripts"))

import orch  # noqa: E402
import store  # noqa: E402


class AttachTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.here, self.away = self.root / "here", self.root / "away"
        self.here.mkdir()
        self.away.mkdir()
        self.sessions, self.attached, self.age = set(), [], 0
        env = patch.dict(os.environ, {"CORTEX_ORCH_HOME": str(self.root / "runs")})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CORTEX_ORCH_RUN", None)
        os.environ.pop("TMUX", None)
        for target, stand_in in ((orch.panes, {"session_exists": lambda run: run.name in self.sessions}),
                                 (orch.os, {"execvp": lambda _file, command: self.attached.append(command[-1])})):
            for name, value in stand_in.items():
                patched = patch.object(target, name, value)
                patched.start()
                self.addCleanup(patched.stop)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.here)

    def make(self, name, where=None, status="active", session=True):
        """A run; each one made is newer than the one before."""
        folder = self.root / "runs" / name
        folder.mkdir(parents=True)
        (folder / "run.json").write_text(json.dumps({"cwd": str(where or self.here), "session": name, "goal": "g"}))
        self.age += 1
        os.utime(folder / "run.json", (self.age, self.age))
        run = store.Run(folder)
        run.set("status", status)
        if session:
            self.sessions.add(name)
        return run

    def attach(self, name=None):
        """What was printed, or the refusal."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                orch.cmd_attach(argparse.Namespace(run=name))
            except orch.Refused as exc:
                return str(exc)
        return out.getvalue()

    def test_this_folders_live_run_is_taken_over_a_newer_one_elsewhere(self):
        self.make("mine")
        self.make("other", where=self.away)
        self.assertEqual(self.attach(), "")
        self.assertEqual(self.attached, ["=mine"])

    def test_the_only_live_run_elsewhere_is_taken_and_named(self):
        self.make("done", status="finished", session=False)
        self.make("other", where=self.away)
        said = self.attach()
        self.assertEqual(self.attached, ["=other"])
        self.assertIn(f"Attaching to the only live one: other ({self.away})", said)
        self.assertNotIn("resume", said)

    def test_several_live_runs_are_listed(self):
        self.make("one", where=self.away)
        self.make("two", where=self.away)
        said = self.attach()
        self.assertIn("cortex orch attach one", said)
        self.assertIn("cortex orch attach two", said)
        self.assertEqual(self.attached, [])

    def test_several_live_runs_here_are_listed_without_those_elsewhere(self):
        self.make("one")
        self.make("two")
        self.make("far", where=self.away)
        said = self.attach()
        self.assertIn("attach one", said)
        self.assertIn("attach two", said)
        self.assertNotIn("far", said)
        self.assertEqual(self.attached, [])

    def test_with_none_live_the_last_here_finished_and_resume_is_not_offered(self):
        self.make("early", status="stopped", session=False)
        run = self.make("late", status="finished")  # Its session stays open after finishing.
        (run.dir / "result.md").write_text("done\n")
        said = self.attach()
        self.assertIn(f"late ({self.here}) has finished. Its result: {run.dir / 'result.md'}", said)
        self.assertNotIn("resume", said)
        self.assertEqual(self.attached, [])

    def test_a_run_that_stopped_unfinished_is_offered_resume(self):
        for name, status in (("stopped", "stopped"), ("cut", "active")):  # `cut`: its tmux session is gone.
            self.make(name, status=status, session=False)
            said = self.attach()
            self.assertIn(f"cortex orch resume {name}", said)
            self.assertEqual(self.attach(name), said.removeprefix("No run is live. The last one here: "))
        self.assertEqual(self.attached, [])

    def test_a_named_run_that_is_not_live_gets_the_same_answer_even_beside_a_live_one(self):
        self.make("done", status="finished")
        self.make("open")
        self.assertIn("has finished", self.attach("done"))
        self.assertEqual(self.attached, [])
        self.assertIn("No run named nobody.", self.attach("nobody"))

    def test_none_at_all_or_none_here(self):
        self.assertIn("No runs yet", self.attach())
        self.make("far", where=self.away, status="finished", session=False)
        self.assertIn("none belongs to this folder", self.attach())

    def test_inside_a_pane_of_a_run_it_is_that_run(self):
        own = self.make("own", where=self.away)
        self.make("local")
        os.environ["CORTEX_ORCH_RUN"] = str(own.dir)
        self.attach()
        self.assertEqual(self.attached, ["=own"])
        own.set("status", "finished")
        self.assertIn("own (", self.attach())
        self.assertEqual(self.attached, ["=own"])

    def test_reading_commands_choose_as_before(self):
        self.make("done", status="finished", session=False)
        self.make("other", where=self.away)
        self.assertEqual(orch.pick(None, reading=True).name, "done")


if __name__ == "__main__":
    unittest.main()
