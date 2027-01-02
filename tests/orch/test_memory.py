"""Memory runs short without killing the lead. Real processes and made-up ceilings: the machine is never filled."""

import json
import os
import shlex
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_engine
import test_guard
from test_engine import orch, supervisor
import capacity  # test_engine put the engine scripts on the path.
import guard
import room
import testrun

# test_engine deletes its base class so it is not collected as a test.
EngineTest = test_engine.WorkerTests.__bases__[0]
MB = capacity.MB
HOG = test_guard.HOG.replace("80 << 20", "70 << 20")


def score(pid):
    return int(Path(f"/proc/{pid}/oom_score_adj").read_text())


def holding(mb):
    """A command line for a program that takes this much and says so."""
    return f"{sys.executable} -c {shlex.quote(test_guard.HOG.replace('80 << 20', f'{mb} << 20'))}"


class Panes(test_guard.GuardTest):
    """Panes as test_guard starts them, with a ceiling of a few tens of MB."""

    def setUp(self):
        super().setUp()
        self.ceilings = {}
        self.guard = guard.Guard(self.temp, 768 * MB, 384 * MB, lambda pane: self.ceilings.get(pane, 50 * MB))

    def hogs(self):
        return [thing["pane"] for thing in self.things() if thing["bytes"] > 60 * MB]

    def agent_pid(self, folder):
        return next(pid for pid, row in guard.table().items() if row[3] == ["sh", str(folder / "agent.sh")])


# The tests of the brake are test_guard's and run there.
for name in [name for name in dir(test_guard.GuardTest) if name.startswith("test_")]:
    setattr(Panes, name, None)


class CeilingTests(Panes):
    def test_a_command_over_its_ceiling_is_stopped_and_the_agent_goes_on(self):
        _, folder = self.pane("w1", '"$PY" -c "$HOG" > hog.txt &\nsleep 300\n')
        self.ready(folder / "hog.txt")
        self.guard.look(100)
        self.assertEqual(self.hogs(), ["w1"])  # One look is not enough.
        self.guard.look(101)
        time.sleep(0.1)
        self.assertEqual(self.hogs(), [])
        self.assertTrue(self.agent_lives(folder))
        act = self.guard.did.popleft()
        self.assertEqual((act["pane"], act["ceiling"]), ("w1", 50 * MB))
        self.assertGreater(act["bytes"], 80 * MB)
        self.assertRegex(act["name"], "python")

    def test_a_command_of_several_programs_counts_as_one(self):
        each = 'for n in 1 2 3; do "$PY" -c "$(echo "$HOG" | sed s/80/30/)" > $n.txt & done; wait\n'
        _, folder = self.pane("w1", f"( {each.strip()} ) &\nsleep 300\n")
        for number in "123":
            self.ready(folder / f"{number}.txt")
        self.guard.look(100)
        self.guard.look(101)
        self.assertEqual(len(self.guard.did), 1)
        self.assertTrue(self.agent_lives(folder))

    def test_the_lead_and_what_is_below_its_ceiling_are_left_alone(self):
        _, lead = self.pane("orch-g1", '"$PY" -c "$HOG" > hog.txt &\nsleep 300\n')
        _, roomy = self.pane("w2", '"$PY" -c "$HOG" > hog.txt &\nsleep 300\n')
        self.ceilings["w2"] = 200 * MB
        self.ready(lead / "hog.txt")
        self.ready(roomy / "hog.txt")
        self.guard.look(100)
        self.guard.look(101)
        self.assertFalse(self.guard.did)
        self.ceilings["w2"] = 0  # Given back while it runs: the command keeps what it started under.
        self.guard.look(102)
        self.guard.look(103)
        self.assertFalse(self.guard.did)

    def test_workers_die_before_the_lead_and_their_commands_before_them(self):
        usual = score(os.getpid())
        _, lead = self.pane("orch-g1", '"$PY" -c "$HOG" > hog.txt &\nsleep 300\n')
        _, worker = self.pane("w1", '"$PY" -c "$HOG" > hog.txt &\nsleep 300\n')
        self.ready(lead / "hog.txt")
        self.ready(worker / "hog.txt")
        self.ceilings = {"w1": 0}
        self.guard.look(100)
        hogs = {thing["pane"]: list(thing["pids"]) for thing in self.things() if thing["bytes"] > 60 * MB}
        self.assertEqual(score(self.agent_pid(worker)), max(usual, guard.WORKER_SCORE))
        self.assertEqual([score(pid) for pid in hogs["w1"]], [max(usual, guard.COMMAND_SCORE)] * len(hogs["w1"]))
        self.assertEqual({score(pid) for pid in [self.agent_pid(lead), *hogs["orch-g1"], os.getpid()]}, {usual})


class SettingTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(tempfile.mkdtemp(prefix="orch-test-")).resolve()
        self.addCleanup(test_engine.clear, self.temp)
        for item in (patch.dict(os.environ, CORTEX_ORCH_HOME=str(self.temp / "runs")),
                     patch.object(capacity, "memory", lambda: (900 * MB, 4000 * MB))):
            item.start()
            self.addCleanup(item.stop)

    def ceiling(self, memory, held=None):
        folder = self.temp / "patrol"
        folder.mkdir(exist_ok=True)
        rows = {str(self.temp / "w1"): {"mb": held, "until": time.time() + 60}} if held else {}
        (folder / "rooms.json").write_text(json.dumps(rows))
        return room.ceiling(self.temp, {"memory": memory}, "w1") // MB

    def test_the_ceiling_is_the_setting_or_what_was_set_aside_with_slack(self):
        self.assertEqual(self.ceiling({}), 1500)  # An older run.json has no such setting.
        self.assertEqual(self.ceiling({}, held=2000), 2600)
        self.assertEqual(self.ceiling({}, held=300), 1500)
        self.assertEqual(self.ceiling({"command_mb": 40}), 40)
        self.assertEqual(self.ceiling({"command_mb": 0}, held=2000), 0)
        with patch.object(capacity, "memory", lambda: (9000 * MB, 32000 * MB)):
            self.assertEqual(self.ceiling({}), 12000)

    def test_a_suite_is_heavy_and_one_test_file_is_not(self):
        for command in ("pytest", "pytest -q tests/", "python3 -m pytest -n 4", ".venv/bin/pytest -k slow", "uv run pytest",
                        "python -m unittest", "python3 -m unittest discover -s tests", "python -m unittest tests.a tests.b",
                        "PYTHONPATH=t python3 -m unittest tests.a tests.b", "npx jest", "vitest run", "go test ./...", "make test", "tox"):
            self.assertTrue(room.heavy(command) and room.alone(command), command)
        for command in ("pytest tests/test_a.py", "pytest -q tests/test_a.py::test_b", "python3 -m unittest tests.x",
                        "python -m unittest -v tests/test_a.py", "npx jest src/a.test.js", "grep pytest setup.cfg", "go build ./...",
                        "make docs", "cargo build", "npm run build"):
            self.assertEqual(room.alone(command), "", command)
        self.assertEqual(room.alone("chromium --headless"), "chromium")
        self.assertEqual(room.alone("npm test"), "npm test")

    def test_only_one_starts_while_little_is_free(self):
        self.assertEqual(room.turn({}, "a/w1", "pytest"), "")
        self.assertIn("w1 has just started pytest", room.turn({}, "a/w2", "chromium"))
        self.assertEqual(room.turn({}, "a/w1", "pytest"), "")
        self.assertEqual(room.turn({"memory": {"alone_mb": 500}}, "a/w2", "pytest"), "")
        with patch.object(capacity, "memory", lambda: (1300 * MB, 4000 * MB)):
            self.assertEqual(room.turn({}, "a/w2", "pytest"), "")

    def test_a_suite_that_runs_in_any_pane_holds_the_next(self):
        for words, found in ((["python3", "/v/bin/pytest", "tests"], "pytest"), (["node", "/v/node_modules/.bin/jest"], "jest"),
                             (["/o/chrome --type=renderer --x=/y"], "chrome"), (["npm test"], "npm test"),
                             (["python3", "-m", "pytest", "tests/test_a.py"], ""), (["claude", "run pytest"], "")):
            self.assertEqual(room.running(words), found, words)


class EngineMemoryTests(EngineTest):
    def worker(self):
        num = self.add("idle")
        self.until(lambda: self.run_.task(num)["progress"], "it works")
        self.run_.set_task(num, waiting="a suite", due=time.time() + 900)
        return self.run_.task(num)["pane"]

    def mail(self, dest):
        return "\n".join(row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest=?", dest))

    def test_worker_and_lead_hear_what_passed_its_ceiling(self):
        num = self.add("idle")
        self.until(lambda: self.run_.task(num)["progress"], "it works")
        self.watch.guard.did.append({"why": "ceiling", "pane": "w1", "name": "hog", "bytes": 90 * MB, "ceiling": 40 * MB})
        self.watch.tick()
        for dest in (f"T{num}", "orch"):
            self.assertIn("hog (90 MB, over the ceiling of 40 MB)", self.mail(dest))
        self.assertIn("orch room", self.mail(f"T{num}"))
        self.assertFalse(self.run_.get("brake_until"))  # The machine was not short: others may start.

    def test_a_second_suite_waits_for_the_first(self):
        first, second = self.worker(), self.worker()
        self.run_.config["memory"]["reserve_mb"] = 0
        with patch.object(capacity, "memory", lambda: (1000 * MB, 4000 * MB)):
            for pane in (first, second):
                self.assertIn("set aside", self.cli("room", "100", "tests", pane=pane))
            ask = lambda pane: orch.on_tool(self.run_, self.run_.pane(pane), {"tool_name": "Bash", "tool_input": {"command": "pytest"}})  # noqa: E731
            self.assertIsNone(ask(first))
            self.assertIn("one test suite or browser", str(ask(second)))
            self.assertIn("one test suite or browser", self.cli("wait", "tests", "--time", "1m", "--run", "pytest", pane=second))
            self.assertIn("one test suite or browser", self.cli("room", "100", "tests", "--run", "pytest", pane=second))

    def test_the_engines_own_test_run_waits_too(self):
        self.assertEqual(room.turn({}, "elsewhere/w9", "pytest"), "")
        (self.temp / "work" / "pytest").write_text("exit 0\n")
        with patch.object(capacity, "memory", lambda: (1000 * MB, 4000 * MB)):
            room.turn(self.run_.config, "elsewhere/w9", "pytest")
            num = self.add("report", "--test", "sh -c true; python3 -m unittest discover")
            self.until(lambda: (self.run_.get(f"testing.{num}") or {}).get("since"), "the test is held back")
            self.assertIsNone(self.run_.get(f"testing.{num}")["base"])

    def test_an_engine_test_over_its_ceiling_fails(self):
        self.watch.guard.stop()
        self.watch.guard = guard.Guard(self.run_.dir, 0, 0, lambda pane: 50 * MB if pane.endswith(" tests") else 0)
        self.addCleanup(self.watch.guard.stop)
        self.watch.guard.start()
        num = self.add("report", "--test", f"{holding(80)}; exit 3")
        self.until(lambda: self.run_.get(f"failed.{num}"), "the failure is recorded", 40)
        self.assertIn("over the ceiling of 50 MB", self.run_.get(f"failed.{num}")["why"])

    # -- after a kill by the system
    def killed(self):
        patcher = patch.object(capacity, "oom_kills", lambda: self.watch.oom + 1)
        patcher.start()
        self.watch.now = time.time()
        self.watch.measure()
        patcher.stop()
        self.run_.set("oom_until", 0)  # The few minutes have passed.

    def test_no_worker_starts_until_the_lead_is_back(self):
        self.killed()
        self.run_.set_pane("orch-g1", status="starting", seen=time.time())
        num = self.add("idle")
        for _ in range(4):
            self.watch.tick()
        self.assertEqual(self.status(num), "queued")
        self.assertIn("lead", " ".join(self.run_.get("holds")))
        self.run_.set_pane("orch-g1", status="idle")
        self.until(lambda: self.status(num) == "running", "the worker starts")

    def test_it_does_not_wait_for_a_lead_that_cannot_come_back(self):
        for way in ("need", "time"):
            self.killed()
            self.run_.set_pane("orch-g1", status="starting", seen=time.time())
            num = self.add("idle")
            self.watch.tick()
            self.assertEqual(self.status(num), "queued", way)
            if way == "need":
                self.run_.need("orch", "The orch was closed.")
            else:
                self.run_.set("lead_wanted", time.time() - supervisor.LEAD_WAIT)
            self.until(lambda: self.status(num) == "running", f"the worker starts anyway: {way}")
            self.run_.met("orch")


if __name__ == "__main__":
    unittest.main()
