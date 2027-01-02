"""Only what was reviewed lands, and nothing counts as landed until Git says so."""

import os
import shlex
import shutil
import sqlite3
import subprocess
import time
import unittest
from pathlib import Path

import test_engine  # noqa: I001  (puts the scripts on the path)
import debate
import files
import test_routing

EngineTest = test_engine.FileTests.__base__  # The module deletes the name.


def expire(run, days=15):
    """Finish the run that long ago and let the cleanup look, as a later patrol would."""
    then = time.time() - days * 86400
    run.set("status", "finished")
    run.set("finished_at", then)
    for task in run.tasks():
        if kept := run.get(f"kept.{task['num']}"):
            run.set(f"kept.{task['num']}", {**kept, "at": then, "checked": 0})
    return files.tidy(run, time.time() + 600)


class ReviewedMergeTests(EngineTest):
    def git(self, *args, folder=None):
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        return subprocess.run(["git", "-C", str(folder or self.temp / "work"), *args], check=True, text=True,
                              capture_output=True, env=env).stdout.strip()

    def setUp(self):
        identity = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        patcher = unittest.mock.patch.dict(os.environ, identity)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()
        self.work = self.temp / "work"
        self.git("init", "-q")
        (self.work / "base.txt").write_text("base\n")
        self.git("add", ".")
        self.git("commit", "-qm", "first")

    def reviewed(self, action="leave"):
        """A reported worktree task with a dependent waiting on it."""
        num = self.add(action, "--worktree")
        self.after = self.add("report", "--after", f"T{num}")
        self.until(lambda: self.status(num) == "review" and not self.run_.panes("worker"), "it reports")
        return num, self.run_.dir / "worktrees" / f"T{num}"

    def accept(self, num):
        said = self.cli("accept", f"T{num}")
        self.assertEqual(self.status(num), "accepted", said)
        return said

    def assert_held(self, num):
        for _ in range(3):
            self.watch.tick()
        self.assertEqual(self.status(self.after), "queued")
        self.assertEqual(self.run_.task(num)["worktree"], 1)
        self.cli("finish", "done")
        self.assertNotEqual(self.code, 0)

    def assert_sent_back(self, num, path):
        head = self.git("rev-parse", "HEAD")
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn(path, said)
        self.assertEqual(self.status(num), "review", said)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assert_held(num)

    def test_an_ignored_file_only_an_earlier_report_named_is_still_kept(self):
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        (tree / ".gitignore").write_text("*.bin\n")
        (tree / "data.bin").write_text("hours of work\n")
        self.cli("report", "done", "-m", "made it", "--made", str(tree / "data.bin"), pane=self.run_.task(num)["pane"])
        self.cli("revise", f"T{num}", "one more thing")
        self.until(lambda: self.status(num) == "running", "it goes on")
        self.cli("report", "done", "-m", "done, nothing more to name", pane=self.run_.task(num)["pane"])
        self.assertEqual(self.status(num), "review")
        self.assertIn("data.bin", self.cli("accept", f"T{num}"))
        self.assertEqual(self.status(num), "review")
        (tree / "data.bin").unlink()
        self.accept(num)

    def test_a_file_added_after_the_report_needs_a_second_look(self):
        num, tree = self.reviewed()
        (tree / "late.tmp").write_text("late\n")
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("late.tmp", said)
        self.assertEqual(self.status(num), "review")
        self.assert_held(num)
        self.assertIn("late.tmp", self.accept(num))  # What was approved is shown.
        self.assertIn("merged", self.cli("merge", f"T{num}"))
        self.assertEqual((self.work / "late.tmp").read_text(), "late\n")
        path = self.run_.dir / "map.md"
        self.until(lambda: path.is_file() and "`late.tmp`" in path.read_text(), "the project map is refreshed after merge")

    def test_a_slow_snapshot_does_not_lock_the_run(self):
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        original, wrote = files.snapshot, []

        def slow(run, task):
            other = sqlite3.connect(run.dir / "state.db", timeout=0.2, isolation_level=None)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
                wrote.append(True)
            except sqlite3.OperationalError:
                wrote.append(False)
            finally:
                other.close()
            return original(run, task)

        with unittest.mock.patch.object(files, "snapshot", slow):
            said = self.cli("report", "done", "-m", "x", pane=self.run_.task(num)["pane"])
        self.assertEqual(wrote, [True], said)
        self.assertTrue(self.run_.get(f"reviewed.{num}"), said)

    def test_a_file_added_after_accepting_is_not_landed(self):
        num, tree = self.reviewed()
        self.accept(num)
        (tree / "late.tmp").write_text("late\n")
        self.assert_sent_back(num, "late.tmp")
        self.assertFalse((self.work / "late.tmp").exists())
        self.assertTrue((tree / "late.tmp").is_file())

    def test_a_half_written_merge_is_not_called_untouched(self):
        (self.work / "zdir").mkdir()
        (self.work / "zdir" / "z.txt").write_text("z\n")
        self.git("add", ".")
        self.git("commit", "-qm", "zdir")
        (self.work / "users.txt").write_text("not ours\n")
        brief = self.temp / "brief.md"
        brief.write_text("DO: leave\n" + "word " * 20)
        num = int(self.cli("add", "t", "--pool", "sonnet", "--brief", str(brief), "--worktree", "--from-commit").split()[0][1:])
        self.until(lambda: self.status(num) == "review" and not self.run_.panes("worker"), "it reports")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        (tree / "base.txt").write_text("worker\n")
        (tree / "zdir" / "z.txt").write_text("worker\n")
        self.cli("accept", f"T{num}")
        self.accept(num)
        (self.work / "zdir").chmod(0o500)  # As with a folder somebody else owns.
        self.addCleanup((self.work / "zdir").chmod, 0o755)
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertNotIn("left as it was", said)
        self.assertIn("  base.txt", said)
        self.assertIn("  left.txt", said)
        self.assertNotIn("users.txt", said)
        self.assertEqual((self.work / "base.txt").read_text(), "worker\n")  # Nothing is reset for the user.
        self.assertEqual(self.run_.task(num)["worktree"], 1)

    def test_an_edit_to_the_same_path_is_drift(self):
        num, tree = self.reviewed()
        self.accept(num)
        (tree / "left.txt").write_text("old\n")  # Same size as what was reviewed.
        self.assert_sent_back(num, "left.txt")

    def test_an_ignored_file_in_a_declared_folder_that_partly_lands_is_not_thrown_away(self):
        (self.work / ".gitignore").write_text("*.bin\n__pycache__/\n")
        self.git("add", ".")
        self.git("commit", "-qm", "ignore")
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        for name in ("bundle/index.txt", "bundle/data.bin", "bundle/__pycache__/code.pyc"):
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text(name)
        (tree / "bundle" / "link.bin").symlink_to(self.temp, target_is_directory=True)
        self.after = self.add("report", "--after", f"T{num}")
        self.cli("report", "done", "-m", "made it", "--made", str(tree / "bundle"), pane=self.run_.task(num)["pane"])
        self.cli("revise", f"T{num}", "one more thing")
        self.until(lambda: self.status(num) == "running", "it goes on")
        self.cli("report", "done", "-m", "done, nothing more to name", pane=self.run_.task(num)["pane"])
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("  bundle/data.bin\n", said)
        self.assertIn("  bundle/link.bin\n", said)
        self.assertNotIn("index.txt", said)
        self.assertNotIn("code.pyc", said)
        (tree / "bundle" / "data.bin").unlink()
        (tree / "bundle" / "link.bin").unlink()
        self.accept(num)
        (tree / "bundle" / "data.bin").write_text("made again\n")
        self.assert_sent_back(num, "bundle/data.bin")

    def test_a_file_an_earlier_report_listed_is_not_lost_to_a_later_ignore_rule(self):
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        (tree / "bundle").mkdir()
        for name in ("bundle/data.bin", "bundle/index.txt", "scratch.bin"):
            (tree / name).write_text(name)
        (tree / "base.txt").write_text("changed\n")
        self.after = self.add("report", "--after", f"T{num}")
        self.cli("report", "done", "-m", "made it", pane=self.run_.task(num)["pane"])
        data = str(tree / "bundle" / "data.bin")
        self.assertIn(data, self.run_.get(f"files.{num}"))
        self.cli("revise", f"T{num}", "one more thing")
        self.until(lambda: self.status(num) == "running", "it goes on")
        (tree / ".gitignore").write_text("*.bin\n")
        (tree / "base.txt").write_text("base\n")
        (tree / "scratch.bin").unlink()
        self.cli("report", "done", "-m", "done", pane=self.run_.task(num)["pane"])
        self.assertNotIn(data, self.run_.get(f"files.{num}"))  # The listing is still about this report.
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("  bundle/data.bin\n", said)
        for name in ("index.txt", "base.txt", "scratch.bin"):
            self.assertNotIn(name, said)
        (tree / "bundle" / "data.bin").unlink()
        self.accept(num)
        (tree / "bundle" / "data.bin").write_text("made again\n")
        self.assert_sent_back(num, "bundle/data.bin")

    def test_an_empty_declared_folder_does_not_block(self):
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        (tree / "empty" / "inner").mkdir(parents=True)
        self.cli("report", "done", "-m", "x", "--made", str(tree / "empty"), pane=self.run_.task(num)["pane"])
        self.accept(num)

    def test_a_declared_folder_holding_a_submodule_does_not_block(self):
        module = self.temp / "module"
        module.mkdir()
        self.git("init", "-q", folder=module)
        (module / "m.txt").write_text("m\n")
        self.git("add", ".", folder=module)
        self.git("commit", "-qm", "m", folder=module)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(module), "vendor/lib")
        self.git("commit", "-qm", "submodule")
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        self.git("-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q", folder=tree)
        self.assertTrue((tree / "vendor" / "lib" / "m.txt").is_file())
        self.cli("report", "done", "-m", "x", "--made", str(tree / "vendor"), pane=self.run_.task(num)["pane"])
        self.accept(num)

    def test_a_declared_file_git_ignores_is_not_thrown_away(self):
        (self.work / ".gitignore").write_text("dist/\n*.bin\n")
        self.git("add", ".")
        self.git("commit", "-qm", "ignore")
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        for name in ("dist/out.txt", "one.bin", "src/code.py", "src/__pycache__/code.pyc"):
            (tree / name).parent.mkdir(parents=True, exist_ok=True)
            (tree / name).write_text(name)
        made = [str(tree / name) for name in ("dist", "one.bin", "src")]
        self.cli("report", "done", "-m", "x", *(word for path in made for word in ("--made", path)),
                 pane=self.run_.task(num)["pane"])
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("  dist/out.txt\n", said)
        self.assertIn("  one.bin\n", said)
        self.assertNotIn("  src", said)
        out = self.run_.task_dir(num) / "out"
        out.mkdir(exist_ok=True)
        shutil.move(tree / "dist", out / "dist")
        said = self.cli("accept", f"T{num}")
        self.assertIn("  one.bin\n", said)  # Still there, so still refused.
        self.assertNotIn("  dist/out.txt\n", said)
        shutil.move(tree / "one.bin", out / "one.bin")
        self.accept(num)
        self.assertIn("merged", self.cli("merge", f"T{num}"))
        self.assertTrue((self.work / "src" / "code.py").is_file())

    def test_a_moved_branch_is_drift(self):
        num, tree = self.reviewed("commit")
        self.accept(num)
        self.git("commit", "-q", "--allow-empty", "-m", "moved", folder=tree)
        self.assert_sent_back(num, "HEAD")

    def test_another_branch_checked_out_is_drift(self):
        num, tree = self.reviewed()
        self.accept(num)
        self.git("checkout", "-qb", "elsewhere", folder=tree)
        self.assert_sent_back(num, "elsewhere")

    def test_work_that_cannot_be_staged_is_never_accepted(self):
        num, tree = self.reviewed()
        self.git("init", "-q", str(tree / "nested"))
        (tree / "nested" / "x").write_text("x")
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("nested", said)
        self.assertEqual(self.status(num), "review")
        self.assert_held(num)
        self.assertTrue((tree / "left.txt").is_file())

    def test_staging_that_fails_at_merge_releases_nothing(self):
        num, tree = self.reviewed()
        self.accept(num)
        self.git("init", "-q", str(tree / "nested"))
        (tree / "nested" / "x").write_text("x")
        self.assert_sent_back(num, "nested")
        self.assertTrue((tree / "nested" / "x").is_file())
        self.assertFalse((self.work / "left.txt").exists())

    def test_a_nested_repository_would_not_really_land(self):
        num, tree = self.reviewed()
        self.git("init", "-q", str(tree / "nested"))
        self.git("commit", "-q", "--allow-empty", "-m", "x", folder=tree / "nested")
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("nested", said)
        self.assert_held(num)

    def test_a_vanished_worktree_is_not_a_landed_one(self):
        num, tree = self.reviewed()
        shutil.rmtree(tree)
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertEqual(self.status(num), "review")
        self.assert_held(num)

    def test_a_worktree_without_a_start_commit_is_not_called_missing(self):
        hook = self.work / ".git" / "hooks" / "post-checkout"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        num = self.add("leave", "--worktree")
        self.until(lambda: self.status(num) == "failed", "the checkout fails")
        hook.unlink()
        self.cli("revise", f"T{num}", "again")
        self.until(lambda: self.status(num) == "failed", "the folder left behind is refused")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        (tree / "left.txt").write_text("work somebody left there\n")
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertNotIn("missing", said)
        self.assertIn(str(tree), said)
        self.assertIn("never recorded", said)
        self.assertTrue((tree / "left.txt").is_file())

    def test_reporting_and_accepting_write_nothing_into_the_repository(self):
        num, tree = self.reviewed()
        index = Path(self.git("rev-parse", "--git-path", "index", folder=tree))
        before = index.read_bytes()
        (tree / "new.txt").write_text("only in the worktree\n")
        sealed = [self.work / ".git", *(path for path in (self.work / ".git").rglob("*") if path.is_dir())]
        modes = {path: path.stat().st_mode for path in sealed}
        try:
            for path in sealed:
                path.chmod(0o500)
            files.record(self.run_, self.run_.task(num), [], files.pin(self.run_, self.run_.task(num)))
            self.accept(num)
        finally:
            for path, mode in modes.items():
                path.chmod(mode)
        self.assertEqual(index.read_bytes(), before)
        self.assertIn("merged", self.cli("merge", f"T{num}"))
        self.assertEqual((self.work / "new.txt").read_text(), "only in the worktree\n")
        self.until(lambda: self.status(self.after) == "review", "the dependent starts")

    def test_a_late_change_found_by_the_supervisor_is_listed_again(self):
        num, tree = self.reviewed()
        self.accept(num)
        (tree / "late.tmp").write_text("late\n")
        self.run_.set(f"merge.{num}", "asked")  # As a pane asks. It may have stopped waiting for the answer.
        self.watch.tick()
        self.assertEqual(self.status(num), "review")
        self.assertIn("Not merged", self.cli("board"))
        self.assertFalse((self.work / "left.txt").exists())
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("late.tmp", said)
        self.accept(num)
        self.assertIn("merged", self.cli("merge", f"T{num}"))
        self.assertEqual((self.work / "late.tmp").read_text(), "late\n")

    def test_work_nobody_reported_is_listed_before_it_is_accepted(self):
        num = self.add("nothing", "--worktree")
        self.until(lambda: self.status(num) == "review" and not self.run_.panes("worker"), "it goes quiet")
        (self.run_.dir / "worktrees" / f"T{num}" / "quiet.txt").write_text("x")
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("quiet.txt", said)
        self.accept(num)

    def test_a_task_that_never_got_a_worktree_has_nothing_to_merge(self):
        num = self.add("report", "--worktree")
        self.run_.set_task(num, status="failed")
        self.accept(num)
        self.assertEqual(self.run_.task(num)["worktree"], 0)

    def test_an_odd_file_name_does_not_stop_a_report(self):
        num, tree = self.reviewed()
        Path(os.fsdecode(bytes(tree) + b"/odd-\xff")).write_text("x")
        files.record(self.run_, self.run_.task(num), [], files.pin(self.run_, self.run_.task(num)))
        self.accept(num)
        self.assertIn("merged", self.cli("merge", f"T{num}"))

    def test_a_long_non_ascii_name_does_not_break_accepting(self):
        num, tree = self.reviewed()
        name = "\u3042" * 30 + ".txt"  # Git quotes it, which is longer than a file name may be.
        (tree / name).write_text("x")
        files.record(self.run_, self.run_.task(num), [], files.pin(self.run_, self.run_.task(num)))
        self.accept(num)
        self.assertIn("merged", self.cli("merge", f"T{num}"))
        self.assertTrue((self.work / name).is_file())

    def test_a_merge_can_be_retried_after_a_conflict(self):
        num, tree = self.reviewed()
        self.accept(num)
        (self.work / "left.txt").write_text("mine\n")
        self.git("add", ".")
        self.git("commit", "-qm", "mine")
        self.assertIn("left as it was", self.cli("merge", f"T{num}"))
        self.assert_held(num)
        self.git("reset", "-q", "--hard", "HEAD^")
        self.assertIn("merged", self.cli("merge", f"T{num}"))
        self.assertEqual((self.work / "left.txt").read_text(), "new\n")

    def test_a_stopped_cherry_pick_is_not_accepted(self):
        num, tree = self.reviewed()
        branch = self.git("rev-parse", "--abbrev-ref", "HEAD", folder=tree)

        def commit(text):
            (tree / "made.txt").write_text(text)
            self.git("add", "made.txt", folder=tree)
            self.git("commit", "-qm", text, folder=tree)

        self.git("checkout", "-qb", "side", folder=tree)
        commit("theirs")
        self.git("checkout", "-q", branch, folder=tree)
        commit("ours")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("cherry-pick", "side", folder=tree)
        for _ in range(2):
            said = self.cli("accept", f"T{num}")
            self.assertNotEqual(self.code, 0, said)
            self.assertIn("made.txt", said)
            self.assertIn("unmerged", said)
        self.assert_held(num)

    def test_a_failed_cleanup_is_said_out_loud(self):
        num, tree = self.reviewed()
        self.accept(num)
        self.git("worktree", "lock", str(tree))
        self.assertIn("is kept at", self.cli("merge", f"T{num}"))
        self.assertEqual((self.work / "left.txt").read_text(), "new\n")
        self.assertEqual(self.run_.task(num)["worktree"], 0)  # It did land.
        expire(self.run_)
        self.assertTrue(tree.is_dir())
        self.assertIn("locked", self.run_.get(f"kept.{num}")["why"])

    def test_a_hook_that_rejects_the_commit_keeps_the_work(self):
        num, tree = self.reviewed()
        self.accept(num)
        hook = self.work / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho no thanks >&2\nexit 1\n")
        hook.chmod(0o755)
        self.assertIn("no thanks", self.cli("merge", f"T{num}"))
        self.assert_held(num)
        hook.unlink()
        self.assertIn("merged", self.cli("merge", f"T{num}"))


del EngineTest


class MainCheckoutMergeTests(unittest.TestCase):
    """Use real Git with a disposable run, without starting worker panes."""

    def setUp(self):
        route = test_routing.RoutingTests()
        self.addCleanup(route.doCleanups)
        route.setUp()
        self.route, self.work, self.temp = route, route.work, route.temp
        self.run_ = route.make("one", self.work)
        self.git("init", "-q")
        (self.work / "base.txt").write_text("base\n")
        self.git("add", "base.txt")
        self.git("commit", "-qm", "first")

    def git(self, *args, folder=None):
        return ReviewedMergeTests.git(self, *args, folder=folder or self.work)

    def cli(self, *args):
        said = self.route.cli(self.work, *args)
        self.code = self.route.code
        return said

    checkout_name = None

    def reviewed(self):
        if self.checkout_name:  # Renamed only now: Git cannot add a submodule in a folder with such a name.
            self.work = self.work.rename(self.temp / self.checkout_name)
            patcher = unittest.mock.patch.dict(os.environ, {"CORTEX_ORCH_RUN": str(self.run_.dir)})
            patcher.start()
            self.addCleanup(patcher.stop)
        num = 1
        tree = self.run_.dir / "worktrees" / "T1"
        self.git("worktree", "add", "-qb", "orch/one/T1", str(tree))
        self.run_.add_task("worker", "brief", "sonnet", str(tree), status="review", worktree=1)
        self.run_.add_task("dependent", "brief", "sonnet", str(self.work), deps="[1]")
        files.remember_base(self.run_, num, str(self.work))
        (tree / "left.txt").write_text("worker data")
        task = self.run_.task(num)
        files.record(self.run_, task, [], files.pin(self.run_, task))
        return num, tree

    def accept(self, num):
        said = self.cli("accept", f"T{num}")
        self.assertEqual(self.code, 0, said)

    def assert_held(self, num):
        self.assertEqual(self.run_.ready(), [])
        self.assertEqual(self.run_.task(num)["worktree"], 1)

    def test_merge_refuses_untracked_and_ignored_files(self):
        (self.work / ".gitignore").write_text("private.bin\nblocked/\nlinked\n")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "ignore")
        num, tree = self.reviewed()
        (self.work / "blocked").mkdir()
        (self.work / "linked").symlink_to(self.temp, target_is_directory=True)
        protected = ("left.txt", "private.bin", "blocked/hidden")
        for name in protected:
            (self.work / name).write_text("user data")
        (tree / "private.bin").write_text("worker data")
        (tree / "blocked").write_text("worker file")
        (tree / "linked").mkdir()
        (tree / "linked" / "new").write_text("worker child")
        self.git("add", "-f", "private.bin", "blocked", "linked/new", folder=tree)
        files.record(self.run_, self.run_.task(num), [], files.pin(self.run_, self.run_.task(num)))
        self.accept(num)
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        for name in protected:
            self.assertEqual((self.work / name).read_text(), "user data")
        for name in ("left.txt", "private.bin", "blocked", "linked"):  # As Git lists them.
            self.assertIn(f"\t{name}\n", said)
        self.assertTrue((self.work / "linked").is_symlink())
        self.assertFalse((self.temp / "new").exists())
        self.assert_held(num)

    def test_merge_does_not_autostash_overlapping_user_edits(self):
        num, tree = self.reviewed()
        (tree / "base.txt").write_text("worker\n")
        files.record(self.run_, self.run_.task(num), [], files.pin(self.run_, self.run_.task(num)))
        self.accept(num)
        self.git("config", "merge.autoStash", "true")
        (self.work / "base.txt").write_text("user\n")
        head = self.git("rev-parse", "HEAD")
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual((self.work / "base.txt").read_text(), "user\n")
        self.assertEqual(self.git("stash", "list"), "")
        self.assert_held(num)

    def test_merge_ignores_branch_merge_options(self):
        num, _ = self.reviewed()
        self.accept(num)
        self.git("commit", "-q", "--allow-empty", "-m", "main advanced")
        branch = self.git("branch", "--show-current")
        self.git("config", f"branch.{branch}.mergeOptions", "-s ours")
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertTrue((self.work / "left.txt").is_file(), said)

    def test_accept_settles_the_run_it_checked(self):
        num, _ = self.reviewed()
        other = self.route.make("two", self.work, "stopped")
        other.add_task("other", "brief", "sonnet", str(self.work), status="review")
        original = files.need

        def switch(folder, *args, **kwargs):
            if "--name-status" in args:
                self.run_.set("status", "stopped")
                other.set("status", "active")
            return original(folder, *args, **kwargs)

        with unittest.mock.patch.object(files, "need", switch):
            self.accept(num)
        self.assertEqual(self.run_.task(num)["status"], "accepted")
        self.assertEqual(other.task(num)["status"], "review")

    def test_accept_refuses_a_task_that_was_running_when_selected(self):
        num, _ = self.reviewed()
        self.run_.set_task(num, status="running")
        original = test_engine.orch.task_arg

        def report_while_selecting(run, text):
            task = original(run, text)
            run.set_task(num, status="review")
            return task

        with unittest.mock.patch.object(test_engine.orch, "task_arg", report_while_selecting):
            said = self.cli("accept", f"T{num}")
        self.assertEqual(self.code, 1, said)
        self.assertIn(f"T{num} is running; this needs review or blocked or failed.", said)
        self.assertEqual(self.run_.task(num)["status"], "review")
        self.assert_held(num)

    def test_accept_refuses_if_another_accept_replaces_its_snapshot(self):
        num, tree = self.reviewed()
        original = files.need

        def drift(folder, *args, **kwargs):
            if "--name-status" in args:
                (tree / "late").write_text("unreviewed")
                with unittest.mock.patch.object(files, "need", original):
                    said = self.cli("accept", f"T{num}")
                self.assertEqual(self.code, 1, said)
                self.assertIn("A late", said)
            return original(folder, *args, **kwargs)

        with unittest.mock.patch.object(files, "need", drift):
            said = self.cli("accept", f"T{num}")
        self.assertEqual(self.code, 1, said)
        self.assertEqual(self.run_.task(num)["status"], "review")
        self.assertFalse((self.work / "late").exists())
        self.assert_held(num)

    def test_drift_cannot_replace_a_snapshot_that_was_just_accepted(self):
        num, tree = self.reviewed()
        key = f"reviewed.{num}"
        seen = self.run_.get(key)
        late = tree / "late"
        late.write_text("unreviewed")
        original = files.need

        def accept_first(folder, *args, **kwargs):
            if "--name-status" in args:
                late.unlink()
                with unittest.mock.patch.object(files, "need", original):
                    self.accept(num)
                late.write_text("unreviewed")
            return original(folder, *args, **kwargs)

        with unittest.mock.patch.object(files, "need", accept_first):
            said = self.cli("accept", f"T{num}")
        self.assertEqual(self.code, 1, said)
        self.assertEqual(self.run_.task(num)["status"], "accepted")
        self.assertEqual(self.run_.get(key), seen)

    def test_accept_keeps_the_snapshot_when_listing_drift_fails(self):
        num, tree = self.reviewed()
        key = f"reviewed.{num}"
        seen = self.run_.get(key)
        oid = seen["tree"]
        (self.run_.dir / "snapshots" / "objects" / oid[:2] / oid[2:]).unlink()
        (tree / "late").write_text("unreviewed")
        said = self.cli("accept", f"T{num}")
        self.assertEqual(self.code, 1, said)
        self.assertIn("bad object", said)
        self.assertEqual(self.run_.get(key), seen)
        self.assertEqual(self.run_.task(num)["status"], "review")

    def seal(self, num, tree):
        files.record(self.run_, self.run_.task(num), [], files.pin(self.run_, self.run_.task(num)))
        self.accept(num)

    def commit_main(self, message="main advanced"):
        self.git("add", "-A")
        self.git("commit", "-qm", message)

    def refused(self, num, path, data=b"user data"):
        head = self.git("rev-parse", "HEAD")
        said = self.cli("merge", f"T{num}")
        self.assertEqual((self.work / path).read_bytes(), data, said)
        self.assertNotEqual(self.code, 0, said)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assert_held(num)

    def test_merge_keeps_an_ignored_file_main_stopped_tracking(self):
        (self.work / "conf").write_text("default\n")
        self.commit_main()
        num, tree = self.reviewed()
        (tree / "conf").write_text("worker\n")
        self.seal(num, tree)
        self.git("rm", "-q", "--cached", "conf")
        (self.work / ".gitignore").write_text("conf\n")
        (self.work / "conf").write_text("user data")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "untrack")
        self.refused(num, "conf")

    def check_renamed_folder(self, setting):
        (self.work / "old").mkdir()
        for name in "abc":
            (self.work / "old" / name).write_text(name * 50)
        self.commit_main()
        num, tree = self.reviewed()
        (tree / "old" / "private.bin").write_text("worker data")
        self.git("add", "-f", "old/private.bin", folder=tree)
        self.seal(num, tree)
        self.git("mv", "old", "new")
        (self.work / ".gitignore").write_text("private.bin\n")
        self.commit_main()
        if setting:
            self.git("config", "merge.directoryRenames", setting)
        (self.work / "new" / "private.bin").write_text("user data")
        self.refused(num, "new/private.bin")

    def test_merge_keeps_an_ignored_file_a_folder_rename_would_reach(self):
        self.check_renamed_folder(None)

    def test_merge_keeps_an_ignored_file_when_folder_renames_are_followed(self):
        self.check_renamed_folder("true")

    def test_merge_keeps_ignored_data_that_replaced_a_tracked_folder(self):
        (self.work / "zdir").mkdir()
        (self.work / "zdir" / "z").write_text("z\n")
        self.commit_main()
        num, tree = self.reviewed()
        (tree / "zdir" / "z").write_text("worker\n")
        self.seal(num, tree)
        self.git("commit", "-q", "--allow-empty", "-m", "main advanced")
        shutil.rmtree(self.work / "zdir")
        (self.work / "zdir").write_text("user data")
        (self.work / ".git" / "info" / "exclude").write_text("zdir\n")
        self.refused(num, "zdir")

    def test_merge_keeps_ignored_data_that_replaced_a_tracked_file(self):
        num, tree = self.reviewed()
        (tree / "base.txt").write_text("worker\n")
        self.seal(num, tree)
        self.git("commit", "-q", "--allow-empty", "-m", "main advanced")
        (self.work / "base.txt").unlink()
        (self.work / "base.txt").mkdir()
        (self.work / "base.txt" / "keep").write_text("user data")
        (self.work / ".git" / "info" / "exclude").write_text("base.txt\n")
        self.refused(num, "base.txt/keep")

    def test_merge_keeps_an_ignored_file_on_an_added_path_of_a_diverged_checkout(self):
        num, tree = self.reviewed()
        self.seal(num, tree)
        (self.work / ".gitignore").write_text("left.txt\n")
        self.commit_main()
        (self.work / "left.txt").write_text("user data")
        self.refused(num, "left.txt")

    def test_a_diverged_merge_lands_beside_an_unrelated_local_edit(self):
        num, tree = self.reviewed()
        self.seal(num, tree)
        (self.work / "other").write_text("other\n")
        self.commit_main()
        before, theirs = self.git("rev-parse", "HEAD"), self.git("rev-parse", "HEAD", folder=tree)
        (self.work / "base.txt").write_text("user data")
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertEqual((self.work / "base.txt").read_bytes(), b"user data")
        self.assertEqual((self.work / "left.txt").read_text(), "worker data")
        first, second = self.git("rev-parse", "HEAD^1", "HEAD^2").split()
        self.assertEqual(first, before)
        self.assertNotEqual(second, theirs)  # The engine committed the reviewed work.
        self.assertEqual(self.git("log", "-1", "--format=%s"), "Merge branch 'orch/one/T1'")

    def test_merge_ignores_branch_merge_options_when_the_name_has_an_equals_sign(self):
        self.git("checkout", "-qb", "fix=1")
        num, tree = self.reviewed()
        self.seal(num, tree)
        self.git("commit", "-q", "--allow-empty", "-m", "main advanced")
        self.git("config", "branch.fix=1.mergeOptions", "-s ours")
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertTrue((self.work / "left.txt").is_file(), said)

    def check_report_during_merge(self, late):
        num, tree = self.reviewed()
        self.accept(num)
        head, key, original = self.git("rev-parse", "HEAD"), f"reviewed.{num}", files.need
        newer = []

        def report_again(folder, *args, **kwargs):
            if "--name-status" in args and not newer:
                if late:
                    (tree / "late").write_text("unreviewed")
                newer.append(files.pin(self.run_, self.run_.task(num)))
                self.run_.set_task(num, status="running")  # Revised, and then reported.
                files.record(self.run_, self.run_.task(num), [], newer[0])
                self.run_.set_task(num, status="review")
            return original(folder, *args, **kwargs)

        with unittest.mock.patch.object(files, "need", report_again):
            said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertFalse((self.work / "left.txt").exists())
        self.assertFalse((self.work / "late").exists())
        self.assertEqual(self.run_.get(key), newer[0])
        self.assertEqual(self.run_.task(num)["status"], "review")
        self.assert_held(num)

    def test_merge_does_not_land_new_work_reported_during_its_check(self):
        self.check_report_during_merge(late=True)

    def test_merge_refuses_a_same_content_report_that_arrived_during_its_check(self):
        self.check_report_during_merge(late=False)

    def test_merge_refuses_a_task_revised_while_the_result_was_being_built(self):
        num, _ = self.reviewed()
        self.accept(num)
        self.commit_main_file()
        head, original = self.git("rev-parse", "HEAD"), files.git

        def revise(folder, *args, **kwargs):
            if args[0] == "merge-tree":
                self.run_.set_task(num, status="running")
            return original(folder, *args, **kwargs)

        with unittest.mock.patch.object(files, "git", revise):
            said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("changed during the merge", said)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.run_.task(num)["status"], "running")
        self.assert_held(num)

    def commit_main_file(self):
        (self.work / "other").write_text("other\n")
        self.commit_main()

    def test_a_named_file_that_is_not_utf8_counts_as_part_of_the_work(self):
        num, tree = self.reviewed()
        odd = tree / os.fsdecode(b"odd-\xff")
        odd.write_text("x")
        files.record(self.run_, self.run_.task(num), [str(odd)], files.pin(self.run_, self.run_.task(num)))
        self.accept(num)

    def check_hidden_edit(self, flag):
        num, tree = self.reviewed()
        self.git("update-index", flag, "base.txt", folder=tree)
        (tree / "base.txt").write_text("hidden edit")
        files.record(self.run_, self.run_.task(num), [str(tree / "base.txt")], files.pin(self.run_, self.run_.task(num)))
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("base.txt", said)
        self.assertIn(flag.replace("--", "--no-"), said)
        self.assertEqual((tree / "base.txt").read_text(), "hidden edit")
        self.assert_held(num)
        self.git("update-index", flag.replace("--", "--no-"), "base.txt", folder=tree)
        self.cli("accept", f"T{num}")  # Lists what is now part of it.
        self.accept(num)
        self.assertIn("merged", self.cli("merge", f"T{num}"))
        self.assertEqual((self.work / "base.txt").read_text(), "hidden edit")

    def test_an_edit_marked_assume_unchanged_is_not_thrown_away(self):
        self.check_hidden_edit("--assume-unchanged")

    def test_an_edit_marked_skip_worktree_is_not_thrown_away(self):
        self.check_hidden_edit("--skip-worktree")

    def test_a_hidden_edit_made_after_accepting_stops_the_merge(self):
        num, tree = self.reviewed()
        self.git("update-index", "--assume-unchanged", "base.txt", folder=tree)
        self.accept(num)
        (tree / "base.txt").unlink()
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("base.txt", said)
        self.assert_held(num)

    def test_flags_that_hide_no_edit_do_not_stop_a_merge(self):
        (self.work / "other").write_text("other\n")
        self.commit_main()
        num, tree = self.reviewed()
        self.git("update-index", "--assume-unchanged", "base.txt", folder=tree)
        self.git("update-index", "--skip-worktree", "other", folder=tree)
        (tree / "other").unlink()  # As a sparse checkout leaves it.
        os.utime(tree / "base.txt", (0, 0))
        self.accept(num)
        self.assertIn("merged", self.cli("merge", f"T{num}"))
        self.assertEqual((self.work / "other").read_text(), "other\n")

    def stage(self, tree, name, staged, then):
        (tree / name).write_text(staged)
        self.git("add", name, folder=tree)
        if then is None:
            (tree / name).unlink()
        else:
            (tree / name).write_text(then)

    def check_staged_only(self, name, then):
        num, tree = self.reviewed()
        self.accept(num)
        self.stage(tree, name, "staged only", then)
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn(name, said)
        self.assertEqual(self.git("show", f":{name}", folder=tree), "staged only")
        self.assert_held(num)
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("git restore --staged", said)
        self.assertEqual(self.git("show", f":{name}", folder=tree), "staged only")

    def test_a_change_only_staged_after_accepting_is_not_thrown_away(self):
        self.check_staged_only("base.txt", "base\n")

    def test_a_new_file_only_staged_after_accepting_is_not_thrown_away(self):
        self.check_staged_only("extra", None)

    def test_a_staged_version_of_reviewed_work_is_not_thrown_away(self):
        num, tree = self.reviewed()
        self.accept(num)
        self.stage(tree, "left.txt", "staged only", "worker data")
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("left.txt", said)
        self.assertEqual(self.git("show", ":left.txt", folder=tree), "staged only")
        self.assert_held(num)

    def check_normal_staging(self, prepare, expected, conflict=False):
        num, tree = self.reviewed()
        prepare(tree)
        files.record(self.run_, self.run_.task(num), [], files.pin(self.run_, self.run_.task(num)))
        said = self.cli("accept", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertEqual("older staged version" in said, conflict, said)
        if conflict:  # The first try commits in the worktree, then does not land.
            (self.work / "left.txt").write_text("mine")
            self.assertNotEqual(self.cli("merge", f"T{num}") and self.code, 0)
            (self.work / "left.txt").unlink()
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertEqual((self.work / "base.txt").read_text(), expected)

    def test_staged_work_still_merges(self):
        self.check_normal_staging(lambda tree: self.stage(tree, "base.txt", "new", "new"), "new")

    def test_unstaged_work_still_merges(self):
        self.check_normal_staging(lambda tree: (tree / "base.txt").write_text("new"), "new")

    def test_work_edited_after_staging_still_merges_on_a_second_try(self):
        self.check_normal_staging(lambda tree: self.stage(tree, "base.txt", "draft", "new"), "new", conflict=True)

    def test_intent_to_add_and_a_staged_removal_still_merge(self):
        def prepare(tree):
            (tree / "intended").write_text("x")
            self.git("add", "-N", "intended", folder=tree)
            self.git("rm", "-q", "--cached", "base.txt", folder=tree)
        self.check_normal_staging(prepare, "base\n")

    def ignored_submodule(self):
        module = self.temp / "mod"
        module.mkdir()
        self.git("init", "-q", folder=module)
        self.git("commit", "-q", "--allow-empty", "-m", "one", folder=module)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(module), "lib")
        self.git("config", "-f", ".gitmodules", "submodule.lib.ignore", "all")
        self.commit_main()
        return module

    def test_a_changed_submodule_pointer_is_listed_despite_ignore_all(self):
        self.ignored_submodule()
        num, tree = self.reviewed()
        pointer = self.git("rev-parse", "HEAD")
        self.git("update-index", "--cacheinfo", f"160000,{pointer},lib", folder=tree)
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("M lib", said)
        said = self.cli("accept", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertIn("M lib", said)

    def test_a_moved_submodule_that_add_skips_is_not_left_behind_silently(self):
        self.ignored_submodule()
        num, tree = self.reviewed()
        self.git("-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", folder=tree)
        (tree / "lib" / "scratch").write_text("its own files are not the pointer")
        self.accept(num)
        self.git("commit", "-q", "--allow-empty", "-m", "two", folder=tree / "lib")
        said = self.cli("accept", f"T{num}") if self.run_.task(num)["status"] == "review" else self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("  lib", said)
        self.assertIn("git add -f", said)
        self.git("add", "-f", "lib", folder=tree)
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)  # Looked at first.
        self.assertIn("M lib", said)
        self.assertIn("M lib", self.cli("accept", f"T{num}"))

    def check_draft_moved_between_alike_names(self, first, second):
        num, tree = self.reviewed()
        for name in (first, second):
            (tree / name).write_text("worker data")
        self.stage(tree, first, "draft", "worker data")
        files.record(self.run_, self.run_.task(num), [], files.pin(self.run_, self.run_.task(num)))
        self.accept(num)
        self.git("add", first, folder=tree)
        self.stage(tree, second, "draft", "worker data")
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertEqual(self.git("show", f":{second}", folder=tree), "draft")
        self.assert_held(num)
        return self.cli("accept", f"T{num}")

    def test_a_draft_moved_between_a_carriage_return_and_a_backslash_name_is_seen(self):
        said = self.check_draft_moved_between_alike_names("a\rb", "a\\rb")
        self.assertIn("  a\\\\rb has", said)  # The backslash.
        self.assertIn("  a\\rb no longer", said)  # The carriage return.

    def test_a_draft_moved_between_a_raw_byte_and_a_backslash_name_is_seen(self):
        said = self.check_draft_moved_between_alike_names(os.fsdecode(b"n\xff"), "n\\xff")
        self.assertIn("  n\\\\xff has", said)
        self.assertIn("  n\\xff no longer", said)

    def draft(self, tree):
        self.stage(tree, "left.txt", "staged only", "worker data")

    def reviewed_with_draft(self):
        num, tree = self.reviewed()
        self.draft(tree)
        files.record(self.run_, self.run_.task(num), [], files.pin(self.run_, self.run_.task(num)))
        return num, tree

    def check_draft_return_refused(self, num, tree):
        self.draft(tree)
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("left.txt has a staged version", said)
        self.assertEqual(self.git("show", ":left.txt", folder=tree), "staged only")
        self.assertFalse((self.work / "left.txt").exists())
        self.assert_held(num)

    def test_a_draft_removed_before_accepting_needs_a_second_look(self):
        num, tree = self.reviewed_with_draft()
        self.git("add", "left.txt", folder=tree)
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("left.txt no longer has the staged version", said)
        self.assert_held(num)
        self.accept(num)
        self.check_draft_return_refused(num, tree)

    def test_a_draft_removed_after_accepting_stops_the_merge(self):
        num, tree = self.reviewed_with_draft()
        self.accept(num)
        self.git("add", "left.txt", folder=tree)
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("left.txt no longer has the staged version", said)
        self.assert_held(num)
        self.cli("accept", f"T{num}")
        self.accept(num)
        self.assertIn("merged", self.cli("merge", f"T{num}"))

    def block_commit(self):
        hook = self.work / ".git" / "hooks" / "pre-commit"
        hook.write_text("#!/bin/sh\necho no thanks >&2\nexit 1\n")
        hook.chmod(0o755)
        return hook

    def check_blocked_merge_with_draft(self, returns):
        num, tree = self.reviewed_with_draft()
        self.accept(num)
        hook = self.block_commit()
        self.assertIn("no thanks", self.cli("merge", f"T{num}"))
        self.assert_held(num)
        hook.unlink()
        if returns:  # The first try staged the file, so this is a new draft.
            self.check_draft_return_refused(num, tree)
        else:
            self.assertIn("merged", self.cli("merge", f"T{num}"))
            self.assertEqual((self.work / "left.txt").read_text(), "worker data")

    def test_a_blocked_merge_that_consumed_a_draft_can_be_retried(self):
        self.check_blocked_merge_with_draft(returns=False)

    def test_a_draft_that_returns_after_a_blocked_merge_is_seen(self):
        self.check_blocked_merge_with_draft(returns=True)

    def check_flagged_submodule(self, flag, after):
        self.ignored_submodule()
        pointer = self.git("rev-parse", "HEAD:lib")
        num, tree = self.reviewed()
        self.git("-c", "protocol.file.allow=always", "submodule", "update", "-q", "--init", folder=tree)
        if after:
            self.accept(num)
        self.git("update-index", flag, "lib", folder=tree)
        self.git("commit", "-q", "--allow-empty", "-m", "two", folder=tree / "lib")
        if not after:
            task = self.run_.task(num)
            files.record(self.run_, task, [str(tree / "lib")], files.pin(self.run_, task))
        said = self.cli("merge" if after else "accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("  lib", said)
        self.assertEqual(self.git("rev-parse", "HEAD:lib"), pointer)
        self.assertFalse((self.work / "left.txt").exists())
        self.assert_held(num)
        self.git("update-index", flag.replace("--", "--no-"), "lib", folder=tree)
        self.git("add", "-f", "lib", folder=tree)
        self.cli("accept", f"T{num}")
        self.assertIn("M lib", self.cli("accept", f"T{num}"))

    def test_a_moved_submodule_marked_assume_unchanged_is_seen_at_accept(self):
        self.check_flagged_submodule("--assume-unchanged", after=False)

    def test_a_moved_submodule_marked_assume_unchanged_after_accepting_stops_the_merge(self):
        self.check_flagged_submodule("--assume-unchanged", after=True)

    def test_a_moved_submodule_marked_skip_worktree_stops_the_merge(self):
        self.check_flagged_submodule("--skip-worktree", after=True)

    def test_names_that_print_alike_are_listed_apart(self):
        num, tree = self.reviewed()
        for name in ("a\rb", "a\\rb"):
            (tree / name).write_text("worker data")
        files.record(self.run_, self.run_.task(num), [], files.pin(self.run_, self.run_.task(num)))
        said = self.cli("accept", f"T{num}")
        self.assertIn("  A a\\rb\n", said)  # The carriage return.
        self.assertIn("  A a\\\\rb\n", said)  # The backslash.

    def check_edit_with_unchanged_stat(self, flag):
        num, tree = self.reviewed()
        path = tree / "base.txt"
        self.git("config", "core.trustctime", "false", folder=tree)
        os.utime(path, (100, 100))
        self.git("update-index", "--refresh", folder=tree)
        self.git("update-index", flag, "base.txt", folder=tree)
        path.write_text("edit\n")  # Same size and time as before, so only reading it shows the edit.
        os.utime(path, (100, 100))
        files.record(self.run_, self.run_.task(num), [str(path)], files.pin(self.run_, self.run_.task(num)))
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("base.txt", said)
        self.assertIn("git add --renormalize", said)
        self.assertEqual(path.read_text(), "edit\n")
        self.assert_held(num)
        self.git("update-index", flag.replace("--", "--no-"), "base.txt", folder=tree)
        self.git("add", "--renormalize", "--", "base.txt", folder=tree)  # What the refusal says to do.
        self.cli("accept", f"T{num}")
        self.accept(num)
        self.assertIn("merged", self.cli("merge", f"T{num}"))
        self.assertEqual((self.work / "base.txt").read_text(), "edit\n")

    def test_an_assume_unchanged_edit_that_keeps_size_and_time_is_seen(self):
        self.check_edit_with_unchanged_stat("--assume-unchanged")

    def test_a_skip_worktree_edit_that_keeps_size_and_time_is_seen(self):
        self.check_edit_with_unchanged_stat("--skip-worktree")

    def test_a_flagged_file_written_by_a_commit_hook_stops_the_merge(self):
        num, tree = self.reviewed()
        self.git("update-index", "--assume-unchanged", "base.txt", folder=tree)
        self.accept(num)
        hook = self.work / ".git" / "hooks" / "post-commit"
        hook.write_text("#!/bin/sh\necho generated > base.txt\n")
        hook.chmod(0o755)
        head = self.git("rev-parse", "HEAD")
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("base.txt", said)
        self.assertEqual((tree / "base.txt").read_text(), "generated\n")
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assert_held(num)

    def test_a_nested_repository_is_not_excused_by_a_submodule_path_that_prints_like_it(self):
        num, tree = self.reviewed()
        name = os.fsdecode(b"lib-\xff")
        (tree / ".gitmodules").write_text('[submodule "x"]\n\tpath = "lib-\\\\xff"\n\turl = ./x\n')
        self.git("init", "-q", str(tree / name))
        self.git("commit", "-q", "--allow-empty", "-m", "one", folder=tree / name)
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("Git repository inside", said)
        said.encode()
        self.assert_held(num)

    def merged_with_named(self, name):
        num, tree = self.reviewed()
        (tree / name).write_text("worker")
        files.record(self.run_, self.run_.task(num), [str(tree / name)], files.pin(self.run_, self.run_.task(num)))
        self.accept(num)
        files.index(self.run_)
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        files.index(self.run_)
        return num, (self.run_.dir / "README.md").read_text()

    def check_merged_name(self, name, printed):
        num, readme = self.merged_with_named(name)
        recorded = self.run_.get(f"files.{num}")
        self.assertEqual(recorded, sorted([str(self.work / name), str(self.work / "left.txt")]))
        self.assertTrue(all(os.path.exists(path) for path in recorded))
        self.assertIn(f"/{printed}\n", readme)

    def test_a_merged_name_with_a_carriage_return_is_recorded_as_it_is(self):
        self.check_merged_name("lib\rx", "lib\\rx")

    def test_a_merged_name_that_is_not_utf8_is_recorded_and_listed(self):
        self.check_merged_name(os.fsdecode(b"odd-\xff"), "odd-\\xff")

    def merge_and_change(self, meanwhile):
        """Merge T1, with something else happening to it after Git has landed the work."""
        num, tree = self.reviewed()
        self.accept(num)
        with unittest.mock.patch.object(files.os, "sync", lambda: meanwhile(num)):
            said = self.cli("merge", f"T{num}")
        self.assertEqual((self.work / "left.txt").read_text(), "worker data")
        self.assertIn("was merged", said)
        self.assertIn("needs another merge", said)
        self.assertTrue(self.run_.get("landed.1"))  # Others that wait for it must still get it.
        self.assertIsNone(self.run_.get("kept.1"))
        task = self.run_.task(num)
        self.assertEqual((task["worktree"], task["cwd"]), (1, str(tree)))
        return task

    def test_a_task_revised_while_git_lands_it_keeps_its_worktree(self):
        task = self.merge_and_change(lambda num: self.cli("revise", f"T{num}", "one more thing"))
        self.assertEqual(task["status"], "queued")

    def test_a_task_restarted_while_git_lands_it_is_not_touched(self):
        def restart(num):
            self.cli("revise", f"T{num}", "one more thing")
            self.run_.set_task(num, status="running", session="new-worker")

        task = self.merge_and_change(restart)
        self.assertEqual((task["status"], task["session"]), ("running", "new-worker"))

    def test_a_task_restarted_while_its_worktree_is_checked_is_not_sent_to_review(self):
        num, _ = self.reviewed()
        self.accept(num)

        def restarted(*_args, **_kwargs):
            self.cli("revise", f"T{num}", "one more thing")
            self.run_.set_task(num, status="running")
            raise RuntimeError("changed under the check")

        with unittest.mock.patch.object(files, "approve", restarted):
            said = self.cli("merge", f"T{num}")
        self.assertIn("left as it is now", said)
        self.assertEqual(self.run_.task(num)["status"], "running")

    cached = "__pycache__/tracked.pyc"

    def reviewed_with_tracked_cache(self):
        (self.work / "__pycache__").mkdir()
        (self.work / self.cached).write_text("original")
        self.commit_main()
        return self.reviewed()

    def check_cache_edit(self, flag=None, then="named edit", keep=True):
        num, tree = self.reviewed_with_tracked_cache()
        if flag:
            self.git("update-index", flag, self.cached, folder=tree)
        if then is None:
            (tree / self.cached).unlink()
        else:
            (tree / self.cached).write_text(then)
        task = self.run_.task(num)
        files.record(self.run_, task, [str(tree / self.cached)] if then else [], files.pin(self.run_, task))
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn(self.cached, said)
        self.assertEqual((tree / self.cached).read_text() if then else None, then)
        self.assertEqual((self.work / self.cached).read_text(), "original")
        self.assert_held(num)
        if flag:
            self.git("update-index", flag.replace("--", "--no-"), self.cached, folder=tree)
        if keep:
            how = ("rm", "-q") if then is None else ("add", "-f", "--renormalize")  # As the refusal says.
            self.git(*how, "--", self.cached, folder=tree)
        else:
            self.git("checkout", "-q", "--", self.cached, folder=tree)
        self.cli("accept", f"T{num}")  # What changed since the report is listed first.
        if self.run_.task(num)["status"] != "accepted":
            self.accept(num)
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        expire(self.run_)
        self.assertFalse(tree.exists(), self.run_.get(f"kept.{num}"))
        if keep and then is None:
            self.assertFalse((self.work / self.cached).exists())
        else:
            self.assertEqual((self.work / self.cached).read_text(), then if keep else "original")

    def test_an_edit_to_a_tracked_cache_file_is_not_thrown_away(self):
        self.check_cache_edit()

    def test_a_hidden_edit_to_a_tracked_cache_file_is_not_thrown_away(self):
        self.check_cache_edit("--assume-unchanged")

    def test_a_skipped_edit_to_a_tracked_cache_file_can_be_dropped(self):
        self.check_cache_edit("--skip-worktree", keep=False)

    def test_a_removed_tracked_cache_file_is_not_thrown_away(self):
        self.check_cache_edit(then=None)

    def test_a_cache_edit_made_after_accepting_stops_the_merge(self):
        num, tree = self.reviewed_with_tracked_cache()
        self.accept(num)
        self.git("update-index", "--assume-unchanged", self.cached, folder=tree)
        (tree / self.cached).write_text("late")
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn(self.cached, said)
        self.assertEqual((tree / self.cached).read_text(), "late")
        self.assert_held(num)

    def test_unchanged_tracked_and_new_cache_files_do_not_stop_a_merge(self):
        num, tree = self.reviewed_with_tracked_cache()
        os.utime(tree / self.cached, (0, 0))
        (tree / "__pycache__" / "new.pyc").write_text("output")
        self.accept(num)
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        expire(self.run_)
        self.assertFalse(tree.exists(), self.run_.get(f"kept.{num}"))
        self.assertFalse((self.work / "__pycache__" / "new.pyc").exists())

    def merge_with_hook(self, script):
        """The fast-forward runs a hook, after every check made before the merge."""
        num, tree = self.reviewed()
        self.git("update-index", "--assume-unchanged", "base.txt", folder=tree)
        self.accept(num)
        hook = self.work / ".git" / "hooks" / "post-merge"
        hook.write_text("#!/bin/sh\nunset $(git rev-parse --local-env-vars)\n" + script.format(tree=shlex.quote(str(tree))))
        hook.chmod(0o755)
        return num, tree, self.cli("merge", f"T{num}")

    def assert_landed_and_kept(self, num, tree, said):
        """Returns why the cleanup left the worktree alone."""
        self.assertEqual(self.code, 0, said)
        self.assertIn("is merged into", said)
        self.assertIn(str(tree), said)
        expire(self.run_)
        why = self.run_.get(f"kept.{num}")["why"]
        self.assertNotIn("orch accept", why)
        self.assertEqual((self.work / "left.txt").read_text(), "worker data")
        self.assertTrue(self.git("branch", "--list", f"orch/one/T{num}"))
        self.assertEqual(self.run_.task(num)["worktree"], 0)  # It did land.
        self.assertEqual([task["num"] for task in self.run_.ready()], [2])
        head = self.git("rev-parse", "HEAD")
        self.assertIn("has no worktree to merge", self.cli("merge", f"T{num}"))
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertTrue(tree.is_dir())
        return why

    def test_a_hidden_edit_made_by_a_merge_hook_is_not_thrown_away(self):
        num, tree, said = self.merge_with_hook("echo new > {tree}/base.txt\n")
        self.assertEqual((tree / "base.txt").read_text(), "new\n", said)
        why = self.assert_landed_and_kept(num, tree, said)
        self.assertIn("base.txt", why)
        self.assertNotIn("would delete", why)

    def test_a_staged_edit_made_by_a_merge_hook_is_not_thrown_away(self):
        num, tree, said = self.merge_with_hook(
            "cd {tree} && echo staged > left.txt && git add left.txt && printf 'worker data' > left.txt\n")
        self.assertTrue(tree.is_dir(), said)
        self.assertEqual(self.git("show", ":left.txt", folder=tree), "staged")
        self.assertIn("  left.txt", self.assert_landed_and_kept(num, tree, said))

    def check_unverifiable(self, error):
        original = files.snapshot

        def unreadable(run, task):
            if (self.work / "left.txt").exists():  # Only once it has landed.
                raise error
            return original(run, task)

        num, tree = self.reviewed()
        self.accept(num)
        said = self.cli("merge", f"T{num}")
        with unittest.mock.patch.object(files, "snapshot", unreadable):
            why = self.assert_landed_and_kept(num, tree, said)
        self.assertIn("could not be checked", why)
        self.assertIn(str(error) or type(error).__name__, why)

    def test_a_worktree_that_cannot_be_checked_after_landing_is_kept(self):
        self.check_unverifiable(OSError("disk trouble"))

    def test_a_check_that_fails_without_saying_why_keeps_the_worktree(self):
        self.check_unverifiable(OSError())

    # Each name, and the one line a reviewer may read it as. The last two look alike unless escaped.
    ODD_NAMES = {"a\rb": "a\\rb", "c\r\nd": "c\\r\\nd", "e\nf": "e\\nf",
                 os.fsdecode(b"odd-\xff"): "odd-\\xff", "odd-\\xff": "odd-\\\\xff"}

    def reviewed_with_odd_names(self):
        num, tree = self.reviewed()
        for name in self.ODD_NAMES:
            (tree / name).write_text("odd")
        task = self.run_.task(num)
        files.record(self.run_, task, [], files.pin(self.run_, task))
        return num, tree

    def review_text(self, ident):
        task = self.run_.rows("SELECT * FROM tasks WHERE debate=?", ident)[0]
        return (self.run_.task_dir(task["num"]) / "brief.md").read_text(encoding="utf-8")

    def check_odd_reviews(self, num, folder):
        self.assertLessEqual({str(folder / name) for name in self.ODD_NAMES}, set(self.run_.get(f"files.{num}")))
        with self.run_.tx():
            single = debate.open_debate(self.run_, self.run_.task(num), "check it", 1)
            paired = debate.open_pair(self.run_, [self.run_.task(2), self.run_.task(num)], None, 1)[0]
        for ident, start in ((single, "- Delivered file: "), (paired, "- ")):
            lines = self.review_text(ident).split("\n")
            for said in self.ODD_NAMES.values():
                self.assertEqual(lines.count(f"{start}{folder}/{said}"), 1, said)

    def test_reviews_name_unmerged_files_exactly(self):
        num, tree = self.reviewed_with_odd_names()
        self.assertTrue(all(os.path.exists(path) for path in self.run_.get(f"files.{num}")))
        self.check_odd_reviews(num, tree)

    def test_reviews_name_merged_files_exactly(self):
        num, _ = self.reviewed_with_odd_names()
        self.accept(num)
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertTrue(all(os.path.exists(path) for path in self.run_.get(f"files.{num}")))
        self.check_odd_reviews(num, self.work)

    def test_one_name_holding_a_newline_is_not_listed_as_two_files(self):
        num, tree = self.reviewed()

        def approval():
            task = self.run_.task(num)
            files.record(self.run_, task, [], files.pin(self.run_, task))
            return files.approve(self.run_, task)[0]

        (tree / "foo\n  A goo").write_text("one")
        one = approval()
        (tree / "foo\n  A goo").unlink()
        for name in ("foo", "goo"):
            (tree / name).write_text("two")
        self.assertNotEqual(one, approval())

    def submodule_replaced(self, kind, diverged, path="lib", name=None):
        """The worker turns a submodule (or its parent) into something else while the user has work in it."""
        module = self.temp / "mod"
        module.mkdir()
        self.git("init", "-q", folder=module)
        (module / "base.txt").write_text("base\n")
        self.git("add", ".", folder=module)
        self.git("commit", "-qm", "m", folder=module)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q",
                 *(["--name", name] if name else []), str(module), path)
        self.git("commit", "-qm", "submodule")
        num, tree = self.reviewed()
        top = path.split("/")[0]
        self.git("rm", "-rqf", path, folder=tree)
        shutil.rmtree(tree / top, ignore_errors=True)
        if kind == "link":
            (tree / top).symlink_to("base.txt")
        elif kind == "file":
            (tree / top).write_text("worker")
        self.seal(num, tree)
        if diverged:
            self.git("commit", "-q", "--allow-empty", "-m", "main advanced")
        (self.work / path / "base.txt").write_text("user edit")
        (self.work / path / "secret").write_text("user data")
        with (self.work / ".git" / "modules" / (name or path) / "info" / "exclude").open("a") as out:
            out.write("secret\n")
        return num, tree

    def check_submodule_kept(self, kind, diverged, path="lib", name=None, shown=None):
        num, tree = self.submodule_replaced(kind, diverged, path, name)
        head = self.git("rev-parse", "HEAD")
        said = self.cli("merge", f"T{num}")
        for name, data in (("base.txt", "user edit"), ("secret", "user data")):
            self.assertTrue((self.work / path / name).is_file(), said)
            self.assertEqual((self.work / path / name).read_text(), data, said)
        self.assertNotEqual(self.code, 0, said)
        self.assertIn(shown or path, said)
        said.encode()  # It can be stored and printed.
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertTrue(tree.is_dir())
        self.assert_held(num)

    def test_merge_keeps_a_submodule_replaced_by_a_file(self):
        self.check_submodule_kept("file", False)

    def test_merge_keeps_a_submodule_replaced_by_a_file_when_main_diverged(self):
        self.check_submodule_kept("file", True)

    def test_merge_keeps_a_submodule_replaced_by_a_symlink(self):
        self.check_submodule_kept("link", False)

    def test_merge_keeps_a_submodule_replaced_by_a_symlink_when_main_diverged(self):
        self.check_submodule_kept("link", True)

    def test_merge_keeps_a_submodule_whose_parent_folder_became_a_file(self):
        self.check_submodule_kept("file", False, "deps/lib")

    def test_merge_keeps_a_submodule_whose_path_has_a_carriage_return(self):
        self.check_submodule_kept("file", False, "lib\rx", "lib", "lib\\rx")

    def test_merge_keeps_a_submodule_whose_path_has_a_crlf_when_main_diverged(self):
        self.check_submodule_kept("link", True, "lib\r\nx", "lib", "lib\\r\nx")

    def test_merge_keeps_a_submodule_whose_path_is_not_utf8(self):
        self.check_submodule_kept("file", False, os.fsdecode(b"lib\xff"), "lib", "lib\\xff")

    def test_a_moved_submodule_with_an_odd_path_is_not_called_a_nested_repository(self):
        head = self.git("rev-parse", "HEAD")
        (self.work / ".gitmodules").write_text('[submodule "lib"]\n\tpath = "lib\rx"\n\turl = ./lib\n')
        self.git("add", ".gitmodules")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{head},lib\rx")
        self.git("commit", "-qm", "module")
        num, tree = self.reviewed()
        self.git("update-index", "--cacheinfo", f"160000,{self.git('rev-parse', 'HEAD')},lib\rx", folder=tree)
        files.record(self.run_, self.run_.task(num), [], files.pin(self.run_, self.run_.task(num)))
        said = self.cli("accept", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertIn("M lib\\rx", said)
        self.assertNotIn("\r", said)

    def test_merge_keeps_a_submodule_when_the_checkout_name_ends_in_a_newline(self):
        self.checkout_name = "b\n"
        self.check_submodule_kept("file", False)

    def test_merge_keeps_a_submodule_when_the_checkout_name_ends_in_newlines(self):
        self.checkout_name = "b\n\n"
        self.check_submodule_kept("link", True)

    def test_a_checkout_whose_name_ends_in_newlines_still_merges(self):
        self.checkout_name = "b\n\n"
        num, _ = self.reviewed()
        self.accept(num)
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertEqual(self.run_.get(f"files.{num}"), [str(self.work / "left.txt")])

    def test_merge_of_work_main_already_has_ignores_a_submodule_added_since(self):
        module = self.temp / "mod"
        module.mkdir()
        self.git("init", "-q", folder=module)
        (module / "kept").write_text("module")
        self.git("add", ".", folder=module)
        self.git("commit", "-qm", "m", folder=module)
        num, tree = self.reviewed()
        self.git("add", "left.txt", folder=tree)
        self.git("commit", "-qm", "work", folder=tree)
        self.seal(num, tree)
        self.git("merge", "-q", "orch/one/T1")
        self.git("rm", "-q", "base.txt")
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(module), "base.txt")
        self.git("commit", "-qm", "base is now a submodule")
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertEqual((self.work / "base.txt" / "kept").read_text(), "module")

    def test_merge_still_drops_a_submodule_and_keeps_its_files(self):
        num, _ = self.submodule_replaced("drop", False)
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        self.assertEqual((self.work / "lib" / "secret").read_text(), "user data")

    def check_no_branch(self, detach):
        num, tree = self.reviewed()
        self.accept(num)
        self.commit_main_file()
        detach()
        head, theirs = self.git("rev-parse", "HEAD"), self.git("rev-parse", "HEAD", folder=tree)
        said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("finish the rebase or switch to a branch", said)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("rev-parse", "HEAD", folder=tree), theirs)  # Not even committed there.
        self.assertFalse((self.work / "left.txt").exists())
        self.assert_held(num)

    def test_merge_refuses_a_detached_head(self):
        self.check_no_branch(lambda: self.git("checkout", "-q", "--detach"))

    def test_merge_refuses_in_the_middle_of_a_rebase(self):
        self.check_no_branch(lambda: self.git("-c", "sequence.editor=sed -i s/^pick/edit/", "rebase", "-q", "-i", "HEAD~1"))

    def merge_while(self, word, act):
        """Run `act` just before the engine's Git call that has `word` in it."""
        num, tree = self.reviewed()
        self.accept(num)
        self.commit_main_file()
        original, seen = files.git, []

        def meanwhile(folder, *args, **kwargs):
            if word in args and not seen:
                seen.append(True)
                act()
            return original(folder, *args, **kwargs)

        with unittest.mock.patch.object(files, "git", meanwhile):
            said = self.cli("merge", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("run the merge again", said.lower())
        self.assertFalse((self.work / "left.txt").exists())
        self.assertTrue(tree.is_dir())
        self.assert_held(num)
        return num, said

    def user_commit(self):
        (self.work / "mine").write_text("mine")
        self.git("add", "mine")
        self.git("commit", "-qm", "user commit")

    def test_merge_refuses_a_branch_switched_while_the_result_was_being_built(self):
        # Same commit, so only the branch name shows it.
        num, _ = self.merge_while("commit-tree", lambda: self.git("switch", "-qc", "elsewhere"))
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)

    def test_merge_refuses_a_user_commit_made_while_the_result_was_being_built(self):
        num, said = self.merge_while("commit-tree", self.user_commit)
        self.assertNotIn("could not be put back", said)
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)

    def test_a_user_commit_during_the_fast_forward_is_not_called_a_failed_restore(self):
        num, said = self.merge_while("--ff-only", self.user_commit)
        self.assertNotIn("could not be put back", said)
        self.assertIn("changed while it ran", said)
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)


if __name__ == "__main__":
    unittest.main()
