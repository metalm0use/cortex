"""A merged worktree stays for some days after its run has finished, and goes only if nothing in it would be lost."""

import contextlib
import fcntl
import os
import shutil
import sqlite3
import time
import unittest
import unittest.mock

import test_engine  # noqa: I001  (puts the scripts on the path)
import claims
import files
import supervisor
import test_merge
from store import Run

orch = test_engine.orch
Base = test_merge.MainCheckoutMergeTests
expire = test_merge.expire
borrowed = Base.__dict__
del Base  # Or its own tests would run here again.


class KeptTests(unittest.TestCase):
    setUp, git, cli, reviewed, accept = (borrowed[name] for name in ("setUp", "git", "cli", "reviewed", "accept"))
    checkout_name = None

    def merged(self, prepare=None, made=()):
        num, tree = self.reviewed()
        self.run_.set_task(num, session="worktree-session", session_tokens=5)
        if prepare:
            prepare(tree)
        task = self.run_.task(num)
        files.record(self.run_, task, [str(tree / name) for name in made], files.pin(self.run_, task))
        self.accept(num)
        said = self.cli("merge", f"T{num}")
        self.assertEqual(self.code, 0, said)
        return num, tree

    def branch(self):
        return self.git("branch", "--list", "orch/one/T1")

    def kept(self):
        return self.run_.get("kept.1")

    def assert_gone(self, tree):
        self.assertFalse(tree.exists(), self.kept())
        self.assertEqual(self.branch(), "")
        self.assertNotIn(str(tree), self.git("worktree", "list"))
        self.assertIsNone(self.kept())

    def assert_stays(self, tree, *words):
        self.assertTrue(tree.is_dir())
        self.assertTrue(self.branch())
        for word in words:
            self.assertIn(word, self.kept()["why"])

    def assert_only_the_branch_is_left(self, tree, alerts):
        self.assertFalse(tree.exists())
        self.assertTrue(self.branch())
        self.assertEqual(len(self.run_.get("alerts", [])), alerts)
        files.index(self.run_)
        readme = (self.run_.dir / "README.md").read_text()
        self.assertIn("kept branch: orch/one/T1", readme)
        self.assertNotIn("kept worktree", readme)

    def ignore(self, pattern):
        (self.work / ".gitignore").write_text(pattern + "\n")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "ignore")

    # -- merging --------------------------------------------------------
    def test_merging_keeps_the_worktree_and_shows_where(self):
        num, tree = self.merged()
        self.assertTrue(tree.is_dir())
        self.assertTrue(self.branch())
        task = self.run_.task(num)
        self.assertEqual((task["worktree"], task["cwd"], task["session"]), (0, str(self.work), None))
        self.assertEqual(self.kept()["commit"], self.git("rev-parse", "HEAD", folder=tree))
        self.assertIn(f"kept worktree: {tree}", self.cli("files"))
        files.index(self.run_)
        self.assertIn(f"kept worktree: {tree}", (self.run_.dir / "README.md").read_text())

    def test_a_claim_on_merged_files_is_free(self):
        self.assertEqual(claims.ask(self.run_, 1, ["left.txt"], ""), [])
        self.merged()
        self.assertEqual(claims.ask(self.run_, 2, ["left.txt"], ""), [])

    def test_a_merge_killed_before_it_was_recorded_is_recorded_by_the_next(self):
        num, tree = self.reviewed()
        self.accept(num)
        with unittest.mock.patch.object(self.run_, "set_task", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                files.merge(self.run_, self.run_.task(num))
        self.assertEqual((self.work / "left.txt").read_text(), "worker data")  # Landed, and nothing says so.
        self.assertEqual((self.run_.task(num)["status"], self.run_.task(num)["worktree"]), ("accepted", 1))
        self.assertIsNone(self.kept())
        self.assertIsNone(self.run_.get("landed.1"))
        self.assertIn("is merged", self.cli("merge", f"T{num}"))
        self.assertEqual(self.run_.task(num)["worktree"], 0)
        self.assertEqual(self.run_.get("files.1"), [str(self.work / "left.txt")])
        self.assertTrue(self.run_.get("landed.1"))
        expire(self.run_)
        self.assert_gone(tree)

    def test_git_is_on_disk_before_the_merge_is_recorded(self):
        num, _ = self.reviewed()
        self.accept(num)
        order, git, put, move = [], files.git, self.run_.set, self.run_.set_task

        def checked(folder, *args, **kwargs):
            if args[:2] == ("merge-base", "--is-ancestor") and args[-1] == "HEAD":
                order.append("landed in HEAD")
            return git(folder, *args, **kwargs)

        def noted(key, value):
            if key in ("landed.1", "kept.1"):
                order.append(key)
            put(key, value)

        def moved(task, **values):
            order.append("task")
            move(task, **values)

        with unittest.mock.patch.object(files, "git", checked), unittest.mock.patch.object(self.run_, "set", noted), \
                unittest.mock.patch.object(self.run_, "set_task", moved), \
                unittest.mock.patch.object(files.os, "sync", lambda: order.append("sync")):
            files.merge(self.run_, self.run_.task(num))
        self.assertEqual(order[-5:], ["landed in HEAD", "sync", "landed.1", "kept.1", "task"])

    def test_a_revised_merged_task_never_enters_the_kept_worktree(self):
        num, tree = self.merged()
        self.cli("revise", f"T{num}", "more")
        self.assertIn(f"never in the kept copy at {tree}", (self.run_.task_dir(num) / "feedback.md").read_text())
        watch = supervisor.Supervisor(self.run_)
        watch.now = time.time()
        with unittest.mock.patch.object(supervisor.panes, "launch") as launch:
            watch.start(self.run_.task(num), self.run_.config["pools"]["sonnet"])
        _, _, _, _, cwd, resume, _ = launch.call_args.args
        self.assertEqual((cwd, resume), (str(self.work), None))

    def test_a_kept_folder_does_not_hold_a_merged_task_back(self):
        self.merged()
        self.git("commit", "-q", "--allow-empty", "-m", "later work")
        self.run_.set("landed.9", {"store": self.kept()["repo"], "commit": self.git("rev-parse", "HEAD")})
        self.assertIsNone(supervisor.lacks(self.run_, 1, 9))

    # -- when it may go -------------------------------------------------
    def test_it_goes_only_after_the_set_days(self):
        _, tree = self.merged()
        expire(self.run_, days=13)  # A run whose settings lack the key keeps them for 14.
        self.assertTrue(tree.is_dir())
        expire(self.run_, days=15)
        self.assert_gone(tree)

    def test_the_setting_changes_the_days(self):
        _, tree = self.merged()
        self.run_.config["keep_worktrees_days"] = 30
        expire(self.run_, days=29)
        self.assertTrue(tree.is_dir())
        expire(self.run_, days=31)
        self.assert_gone(tree)

    def test_the_shipped_settings_name_the_days(self):
        self.assertEqual(orch.load_config(self.work)["keep_worktrees_days"], 14)

    def old(self, status="finished"):
        then = time.time() - 40 * 86400
        self.run_.set("finished_at", then)
        self.run_.set("status", status)
        self.run_.set("kept.1", {**self.kept(), "at": then})

    def test_a_run_that_is_not_finished_is_left_alone(self):
        _, tree = self.merged()
        for status in ("active", "stopped"):
            self.old(status)
            files.tidy_all()
            self.assertTrue(tree.is_dir(), status)
        self.old()
        files.tidy_all()
        self.assert_gone(tree)

    def test_a_merge_after_the_finish_gets_its_full_time(self):
        _, tree = self.merged()
        self.run_.set("status", "finished")
        self.run_.set("finished_at", time.time() - 40 * 86400)
        files.tidy_all()
        self.assertTrue(tree.is_dir())

    def test_finishing_again_starts_the_time_again(self):
        _, tree = self.merged()
        self.old("active")  # Resumed long after its first finish.
        said = self.cli("finish", "--force", "done again")
        self.assertEqual(self.code, 0, said)
        self.assertGreater(self.run_.get("finished_at"), time.time() - 60)
        files.tidy_all()
        self.assertTrue(tree.is_dir())

    def test_the_finish_time_is_written_before_the_status(self):
        self.merged()
        wrote, original = [], Run.set

        def noted(run, key, value):
            wrote.append(key)
            original(run, key, value)

        with unittest.mock.patch.object(Run, "set", noted):
            self.cli("finish", "--force", "done")
        self.assertLess(wrote.index("finished_at"), wrote.index("status"))

    def test_a_run_from_an_older_version_is_never_touched(self):
        num, tree = self.reviewed()
        self.run_.set_task(num, status="accepted", worktree=0)  # Merged, with no record of what to keep.
        self.run_.set("status", "finished")
        self.run_.set("finished_at", time.time() - 400 * 86400)
        files.tidy_all()
        self.assertTrue((tree / "left.txt").is_file())
        self.assertTrue(self.branch())

    def test_a_run_resumed_while_its_worktree_is_checked_keeps_it(self):
        _, tree = self.merged()
        original = files.snapshot

        def resumed(run, task):
            found = original(run, task)
            Run(run.dir).set("status", "active")
            return found

        with unittest.mock.patch.object(files, "snapshot", resumed):
            expire(self.run_)
        self.assertTrue(tree.is_dir())
        self.assertNotIn("why", self.kept())

    def test_a_resume_cannot_happen_in_the_middle_of_a_removal(self):
        _, tree = self.merged()
        original, got_in = files.need, []

        def meanwhile(folder, *args, **kwargs):
            if args[:2] == ("worktree", "remove"):
                other = sqlite3.connect(self.run_.dir / "state.db", timeout=0.2, isolation_level=None)
                try:
                    other.execute("BEGIN IMMEDIATE")
                    got_in.append(True)
                except sqlite3.OperationalError:
                    got_in.append(False)
                finally:
                    other.close()
            return original(folder, *args, **kwargs)

        with unittest.mock.patch.object(files, "need", meanwhile):
            expire(self.run_)
        self.assertEqual(got_in, [False])
        self.assert_gone(tree)

    # -- what stops it --------------------------------------------------
    def test_an_ignored_file_stays_even_when_the_whole_worktree_was_named(self):
        self.ignore("*.bin")
        _, tree = self.merged(lambda tree: (tree / "data.bin").write_text("hours of work"), made=["."])
        expire(self.run_)
        self.assert_stays(tree, "  data.bin")
        self.assertEqual((tree / "data.bin").read_text(), "hours of work")
        files.index(self.run_)
        readme = (self.run_.dir / "README.md").read_text()
        self.assertIn(f"kept worktree: {tree}", readme)
        self.assertIn("data.bin", readme)

    def test_a_file_a_hook_recreates_after_the_merge_stays(self):
        self.ignore("*.log")
        hook = self.work / ".git" / "hooks" / "post-merge"
        hook.write_text(f"#!/bin/sh\necho again > '{self.run_.dir}/worktrees/T1/hook.log'\n")
        hook.chmod(0o755)
        _, tree = self.merged()
        expire(self.run_)
        self.assert_stays(tree, "  hook.log")

    def test_many_leftovers_are_counted_not_listed(self):
        self.ignore("*.bin")
        _, tree = self.merged()
        for number in range(25):
            (tree / f"{number:02}.bin").write_text("x")
        expire(self.run_)
        self.assert_stays(tree, "  19.bin", "and 5 more")
        self.assertNotIn("20.bin", self.kept()["why"])

    def test_caches_alone_do_not_keep_it(self):
        self.ignore("__pycache__/")

        def cache(tree):
            (tree / "__pycache__").mkdir()
            (tree / "__pycache__" / "code.pyc").write_text("x")

        _, tree = self.merged(cache)
        expire(self.run_)
        self.assert_gone(tree)

    def test_a_worktree_the_user_removed_takes_only_its_branch_along(self):
        for how in ("git", "by hand"):
            with self.subTest(how):
                if how == "by hand":
                    self.doCleanups()
                    self.setUp()
                _, tree = self.merged()
                if how == "git":
                    self.git("worktree", "remove", str(tree))
                else:
                    shutil.rmtree(tree)
                expire(self.run_)
                self.assert_gone(tree)

    def test_a_branch_checked_out_elsewhere_is_left_there(self):
        _, tree = self.merged()
        self.git("worktree", "remove", str(tree))
        self.git("checkout", "-q", "orch/one/T1")
        alerts = len(self.run_.get("alerts", []))
        self.assertFalse(expire(self.run_))
        self.assert_only_the_branch_is_left(tree, alerts)
        self.assertIn("orch/one/T1", self.kept()["why"])

    def test_a_moved_branch_stays(self):
        _, tree = self.merged()
        self.git("commit", "-q", "--allow-empty", "-m", "more work", folder=tree)
        expire(self.run_)
        self.assert_stays(tree, "differ")
        self.git("worktree", "remove", str(tree))  # The branch alone still holds that commit.
        self.run_.set("kept.1", {**self.kept(), "checked": 0})
        files.tidy_all()
        self.assertTrue(self.branch())
        self.assertIn("moved", self.kept()["why"])

    def test_work_taken_back_out_of_the_checkout_keeps_its_branch(self):
        _, tree = self.merged()
        self.git("reset", "-q", "--hard", "HEAD^")
        alerts = len(self.run_.get("alerts", []))
        self.assertFalse(expire(self.run_))
        self.assert_only_the_branch_is_left(tree, alerts)
        self.assertIn("not fully merged", self.kept()["why"])

    def test_a_repository_that_has_gone_does_no_harm(self):
        _, tree = self.merged()
        self.work.rename(self.temp / "moved")
        expire(self.run_)
        self.assertTrue((tree / "left.txt").is_file())
        self.assertTrue(self.kept()["why"])

    def test_nothing_is_said_when_folder_and_repository_are_both_gone(self):
        _, tree = self.merged()
        shutil.rmtree(tree)
        self.work.rename(self.temp / "moved")
        self.assertFalse(expire(self.run_))
        self.assertIsNone(self.kept())

    def test_it_is_said_once(self):
        self.ignore("*.bin")
        _, tree = self.merged(lambda tree: (tree / "data.bin").write_text("x"))
        before = len(self.run_.get("alerts", []))
        self.assertTrue(expire(self.run_))
        self.assertFalse(expire(self.run_))  # Looked at again, and nothing new to say.
        self.assertEqual(len(self.run_.get("alerts", [])), before + 1)
        (tree / "data.bin").unlink()
        expire(self.run_)
        self.assert_gone(tree)

    def test_one_that_stays_is_looked_at_again_only_a_day_later(self):
        self.ignore("*.bin")
        _, tree = self.merged(lambda tree: (tree / "data.bin").write_text("x"))
        expire(self.run_)
        (tree / "data.bin").unlink()
        files.tidy_all()
        self.assertTrue(tree.is_dir())
        self.run_.set("kept.1", {**self.kept(), "checked": time.time() - 90000})
        files.tidy_all()
        self.assert_gone(tree)

    # -- who cleans -----------------------------------------------------
    def test_one_broken_run_does_not_stop_the_others(self):
        _, tree = self.merged()
        self.old()
        for name, settings in (("0-bad-settings", "{"), ("0-bad-database", "{}")):
            broken = self.run_.dir.parent / name
            broken.mkdir()
            (broken / "run.json").write_text(settings)
            (broken / "state.db").write_text("not a database, " * 100)
        with contextlib.redirect_stderr(None):
            files.tidy_all()
        self.assert_gone(tree)

    def test_the_machine_wide_patrol_cleans_finished_runs_and_alerts(self):
        self.ignore("*.bin")
        _, tree = self.merged(lambda tree: (tree / "data.bin").write_text("x"))
        self.old()
        with unittest.mock.patch.object(supervisor, "send_alerts") as send:
            orch.patrol_all()
        self.assertEqual([call.args[0].dir for call in send.call_args_list], [self.run_.dir])
        (tree / "data.bin").unlink()
        self.run_.set("kept.1", {**self.kept(), "checked": 0})
        orch.patrol_all()
        self.assert_gone(tree)

    def test_starting_a_watch_cleans_even_while_another_watches(self):
        _, tree = self.merged()
        self.old()
        orch.patrol_home().mkdir(parents=True, exist_ok=True)
        with open(orch.patrol_home() / "patrol.lock", "a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            orch.cmd__watch(None)
        self.assert_gone(tree)


    # -- nothing unmerged is lost ------------------------------------
    def test_only_compiled_files_count_as_a_cache(self):
        self.ignore("__pycache__/")

        def cache(tree):
            (tree / "__pycache__").mkdir()
            (tree / "__pycache__" / "code.pyc").write_text("x")

        _, tree = self.merged(cache)
        (tree / "__pycache__" / "notes.md").write_text("only copy")
        expire(self.run_)
        self.assert_stays(tree, "__pycache__/notes.md")

    def test_a_named_file_in_a_cache_folder_is_not_left_behind(self):
        self.ignore("__pycache__/")
        num, tree = self.reviewed()
        (tree / "notes" / "__pycache__").mkdir(parents=True)
        (tree / "notes" / "__pycache__" / "found.md").write_text("only copy")
        task = self.run_.task(num)
        files.record(self.run_, task, [str(tree / "notes")], files.pin(self.run_, task))
        said = self.cli("accept", f"T{num}")
        self.assertNotEqual(self.code, 0, said)
        self.assertIn("notes/__pycache__/found.md", said)

    def test_a_link_in_place_of_the_kept_worktree_is_not_followed(self):
        _, tree = self.merged()
        moved = self.temp / "users-folder"
        self.git("worktree", "move", str(tree), str(moved))
        tree.symlink_to(moved)
        expire(self.run_)
        self.assertTrue((moved / "left.txt").is_file())
        self.assertIn("through a link", self.kept()["why"])

    def test_a_link_above_the_kept_worktree_is_not_followed(self):
        _, tree = self.merged()
        moved = self.temp / "users-folder"
        tree.parent.rename(moved)
        tree.parent.symlink_to(moved)
        expire(self.run_)
        self.assertTrue((moved / "T1" / "left.txt").is_file())
        self.assertIn("through a link", self.kept()["why"])

    def test_a_folder_git_does_not_list_there_stays(self):
        _, tree = self.merged()
        moved = self.temp / "users-folder"
        self.git("worktree", "move", str(tree), str(moved))
        moved.rename(tree)  # Git still says it is at the other place.
        expire(self.run_)
        self.assertTrue((tree / "left.txt").is_file())
        self.assertIn("does not list", self.kept()["why"])

    def lost_commit(self, tree):
        self.git("checkout", "-q", "--detach", folder=tree)
        self.git("commit", "-q", "--allow-empty", "-m", "only here", folder=tree)
        return self.git("rev-parse", "HEAD", folder=tree)

    def test_a_commit_only_the_head_log_reaches_keeps_the_worktree(self):
        _, tree = self.merged()
        sha = self.lost_commit(tree)
        self.git("checkout", "-q", "orch/one/T1", folder=tree)
        expire(self.run_)
        self.assert_stays(tree, sha[:12])

    def test_a_commit_made_while_the_worktree_is_checked_keeps_it(self):
        _, tree = self.merged()
        real, made = files.differs, []

        def meanwhile(*args):
            why = real(*args)
            made.append(self.lost_commit(tree))
            return why

        with unittest.mock.patch.object(files, "differs", meanwhile):
            expire(self.run_)
        self.assert_stays(tree, made[0][:12])

    def test_a_commit_in_a_worktree_deleted_by_hand_keeps_gits_entry(self):
        _, tree = self.merged()
        sha = self.lost_commit(tree)
        self.git("checkout", "-q", "orch/one/T1", folder=tree)
        shutil.rmtree(tree)
        expire(self.run_)
        self.assertIn(str(tree), self.git("worktree", "list"))
        self.assertIn(sha[:12], self.kept()["why"])

    def test_another_repository_at_the_checkouts_path_keeps_its_branch(self):
        main, sibling = self.work, self.temp / "sibling"
        self.git("worktree", "add", "-qb", "sibling", str(sibling))
        self.work = sibling
        named = unittest.mock.patch.dict(os.environ, {"CORTEX_ORCH_RUN": str(self.run_.dir)})
        named.start()
        self.addCleanup(named.stop)
        _, tree = self.merged()
        self.git("worktree", "move", str(sibling), str(self.temp / "old"), folder=main)
        sibling.mkdir()
        self.git("init", "-q", folder=sibling)
        self.git("commit", "-q", "--allow-empty", "-m", "unrelated", folder=sibling)
        self.git("branch", "orch/one/T1", folder=sibling)
        self.work = main
        expire(self.run_)
        self.assertTrue(self.git("branch", "--list", "orch/one/T1", folder=sibling))
        self.assertTrue(self.branch())  # Main does not hold the work, so it is kept there.
        self.assertFalse(tree.exists())


if __name__ == "__main__":
    unittest.main()
