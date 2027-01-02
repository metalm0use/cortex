"""A refused claim stops the shell, and scoped commands give back their resources."""

import json
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_engine import SCRIPTS

import claims  # noqa: E402
import room  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402

class ClaimRunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="orch-claim-run-")
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.work = self.temp / "work"
        self.work.mkdir()
        folder = self.temp / "runs" / "example"
        folder.mkdir(parents=True)
        config = {"cwd": str(self.work), "memory": {"reserve_mb": 0, "pane_mb": 1}, "t3": "off"}
        (folder / "run.json").write_text(json.dumps(config))
        self.run_ = store.Run(folder)
        self.addCleanup(self.run_.db.close)
        self.run_.set("status", "active")

    def working(self, **extra):
        num = self.run_.add_task("t", "b", "sonnet", str(self.work), **extra)
        name = f"w{num}"
        now = time.time()
        self.run_.db.execute("INSERT INTO panes (name,pane_id,role,agent,task,status,started,seen) VALUES (?,?,?,?,?,?,?,?)",
                             (name, f"%{num}", "worker", "codex", num, "idle", now, now))
        self.run_.set_task(num, status="running", pane=name)
        return num

    def pane(self, num):
        return self.run_.pane(self.run_.task(num)["pane"])

    def command(self, *args):
        return [sys.executable, str(SCRIPTS / "orch.py"), *args]

    def env(self, num):
        return {**os.environ, "CORTEX_ORCH_RUN": str(self.run_.dir), "CORTEX_ORCH_HOME": str(self.run_.dir.parent),
                "CORTEX_ORCH_PANE": self.pane(num)["name"]}

    def call(self, num, *args):
        return subprocess.run(self.command(*args), env=self.env(num), cwd=self.work, capture_output=True, text=True, timeout=15)

    def launch(self, num, *args):
        child = subprocess.Popen(self.command(*args), env=self.env(num), cwd=self.work, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.clean_child, child)
        return child

    def clean_child(self, child):
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=10)

    def holds(self, num):
        return [row["name"] for row in claims.rows(self.run_, True, num)]

    def wants(self, num):
        return [row["name"] for row in claims.rows(self.run_, False, num)]

    def until(self, ready):
        end = time.monotonic() + 10
        while not ready() and time.monotonic() < end:
            time.sleep(0.02)
        self.assertTrue(ready())

    def rooms(self):
        with patch.dict(os.environ, {"CORTEX_ORCH_HOME": str(self.run_.dir.parent)}):
            return room.holders()

    def test_refusal_stops_the_next_shell_command(self):
        first, second = self.working(), self.working()
        self.assertEqual(self.call(first, "claim", "browser").returncode, 0)
        shell = shlex.join(self.command("claim", "browser")) + " && touch ran"
        refused = subprocess.run(["sh", "-c", shell], env=self.env(second), cwd=self.work, capture_output=True, text=True, timeout=15)
        self.assertFalse((self.work / "ran").exists())
        self.assertEqual(refused.returncode, 75)
        self.assertIn("Not yet.", refused.stdout)
        self.assertEqual(self.wants(second), ["browser"])
        self.assertEqual(self.call(second, "claim").returncode, 2)

    def test_run_preserves_an_old_claim_and_returns_the_command_status(self):
        num = self.working()
        self.assertEqual(self.call(num, "claim", "browser").returncode, 0)
        result = self.call(num, "claim", "browser", "full-tests", "--run", "printf 'child output\n'; exit 23")
        self.assertEqual(result.returncode, 23, result.stderr)
        self.assertIn("child output", result.stdout)
        self.assertEqual(self.holds(num), ["browser"])

    def test_refused_run_queues_and_does_not_start(self):
        first, second = self.working(), self.working()
        claims.ask(self.run_, first, ["browser"])
        result = self.call(second, "claim", "browser", "--run", "touch ran", "--wait", "0m")
        self.assertEqual(result.returncode, 75, result.stderr)
        self.assertFalse((self.work / "ran").exists())
        claims.release(self.run_, self.run_.task(first), ["browser"])
        claims.pass_on(self.run_)
        self.assertEqual(self.holds(second), ["browser"])
        self.assertFalse((self.work / "ran").exists())

    def test_wait_runs_at_the_workers_turn(self):
        first, second = self.working(), self.working()
        claims.ask(self.run_, first, ["browser"])
        child = self.launch(second, "claim", "browser", "--wait", "1m", "--run", "touch ran")
        self.until(lambda: self.wants(second) == ["browser"])
        self.assertFalse((self.work / "ran").exists())
        claims.release(self.run_, self.run_.task(first), ["browser"])
        claims.pass_on(self.run_)
        out, err = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 0, out + err)
        self.assertTrue((self.work / "ran").exists())
        self.assertEqual(self.holds(second), [])

    def test_killing_orch_returns_the_claim_and_stops_its_command(self):
        first, second = self.working(), self.working()
        child = self.launch(first, "claim", "browser", "--run", "sleep 60 & echo $! > child; wait")
        pid_file = self.work / "child"
        self.until(lambda: pid_file.exists() and pid_file.read_text().strip())
        self.assertEqual(self.call(second, "claim", "browser").returncode, 75)
        child.kill()
        child.wait(timeout=10)
        self.assertEqual(child.returncode, -signal.SIGKILL)
        claims.pass_on(self.run_)
        self.assertEqual((self.holds(first), self.holds(second)), ([], ["browser"]))
        stat = Path(f"/proc/{pid_file.read_text().strip()}/stat")

        def stopped():
            try:
                return stat.read_text().rsplit(")", 1)[1].split()[0] == "Z"
            except FileNotFoundError:
                return True

        self.until(stopped)

    def test_interruption_returns_the_claim(self):
        num = self.working()
        child = self.launch(num, "claim", "browser", "--run", "touch ran; sleep 60")
        self.until(lambda: (self.work / "ran").exists())
        child.send_signal(signal.SIGTERM)
        out, err = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 128 + signal.SIGTERM, out + err)
        self.assertEqual(self.holds(num), [])

    def test_killed_waiter_does_not_take_a_claim_later(self):
        first, second = self.working(), self.working()
        claims.ask(self.run_, first, ["browser", "full-tests"])
        claims.ask(self.run_, second, ["full-tests"])
        child = self.launch(second, "claim", "browser", "full-tests", "--wait", "1m", "--run", "touch ran")
        self.until(lambda: "browser" in self.wants(second))
        child.kill()
        child.wait(timeout=10)
        claims.release(self.run_, self.run_.task(first), ["browser", "full-tests"])
        claims.pass_on(self.run_)
        self.assertEqual(self.holds(second), ["full-tests"])
        self.assertFalse((self.work / "ran").exists())

    def test_worktree_files_stay_claimed_until_merge(self):
        for args in (("init", "-q"), ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "--allow-empty", "-qm", "base")):
            subprocess.run(["git", *args], cwd=self.work, check=True, capture_output=True)
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=self.work, text=True).strip()
        num = self.working(worktree=1)
        self.run_.set(f"base.{num}", {"commit": commit, "repo": str(self.work)})
        result = self.call(num, "claim", "src/new.py", "browser", "--run", "mkdir src && touch src/new.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nobody else can see it yet", result.stderr)
        self.run_.set_task(num, status="review")
        self.assertEqual(self.holds(num), ["src/new.py"])

    def test_paused_or_reported_task_returns_labels_and_asks_again(self):
        for status in ("parked", "review", "accepted", "failed"):
            with self.subTest(status=status):
                first, second = self.working(worktree=1), self.working()
                label = f"browser-{status}"
                with_path = [label, f"src/{status}.py", f"./new-{status}"]
                self.assertEqual(self.call(first, "claim", *with_path).returncode, 0)
                claims.ask(self.run_, second, [label])
                self.run_.set_task(first, status=status)
                claims.pass_on(self.run_)
                self.assertCountEqual(self.holds(first), [f"src/{status}.py", f"new-{status}"])
                self.assertEqual(self.holds(second), [label])
                self.run_.set_task(first, status="queued")
                self.assertIsNone(claims.take(self.run_, first))
                claims.release(self.run_, self.run_.task(second), [label])
                self.assertEqual([row["name"] for row in claims.take(self.run_, first)], [label])

    def test_pane_loss_returns_labels_and_stops_a_running_command(self):
        first, second = self.working(), self.working()
        claims.ask(self.run_, first, ["full-tests"])
        claims.ask(self.run_, second, ["full-tests"])
        child = self.launch(first, "claim", "browser", "--run", "touch ran; sleep 60")
        self.until(lambda: (self.work / "ran").exists())
        supervisor.lost_worker(self.run_, first, self.pane(first)["name"], "gone")
        out, err = child.communicate(timeout=10)
        self.assertEqual(child.returncode, 128 + signal.SIGTERM, out + err)
        claims.pass_on(self.run_)
        self.assertEqual(self.holds(first), [])
        self.assertEqual(self.holds(second), ["full-tests"])
        self.assertEqual(self.wants(first), ["full-tests"])

    def test_room_command_gives_back_memory_and_preserves_an_earlier_reservation(self):
        num = self.working()
        result = self.call(num, "room", "1", "a small job", "--run", "exit 17")
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(self.rooms(), {})
        self.assertEqual(self.call(num, "room", "1", "earlier").returncode, 0)
        before = self.rooms()
        self.assertTrue(before)
        self.assertEqual(self.call(num, "room", "2", "another job", "--run", "exit 0").returncode, 0)
        self.assertEqual(self.rooms(), before)
        self.assertEqual(self.call(num, "room", "--done").returncode, 0)
        self.assertEqual(self.rooms(), {})

    def test_room_refusal_does_not_run_and_killed_command_releases_memory(self):
        num = self.working()
        child = self.launch(num, "room", "1", "a small job", "--run", "touch ran; sleep 60")
        self.until(lambda: (self.work / "ran").exists())
        self.assertTrue(self.rooms())
        refusal = self.call(num, "room", "1", "another job", "--run", "touch repeated")
        self.assertEqual(refusal.returncode, 75, refusal.stderr)
        self.assertFalse((self.work / "repeated").exists())
        child.kill()
        child.wait(timeout=10)
        self.assertEqual(self.rooms(), {})


if __name__ == "__main__":
    unittest.main()
