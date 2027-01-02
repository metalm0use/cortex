"""A worker is only launched where the work it needs is actually present."""

import os
import shlex
import subprocess
import time
import unittest
from unittest.mock import patch

import test_engine  # noqa: I001  (puts the scripts on the path)
import files
import orch
import panes
import supervisor

EngineTest = test_engine.FileTests.__base__  # The module deletes the name.


class InputTests(EngineTest):
    def git(self, *args, folder=None):
        return subprocess.run(["git", "-C", str(folder or self.temp / "work"), *args], check=True, text=True,
                              capture_output=True).stdout.strip()

    def setUp(self):
        identity = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        patcher = patch.dict(os.environ, identity)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()
        self.work = self.temp / "work"
        self.init(self.work)

    def init(self, folder):
        folder.mkdir(exist_ok=True)
        self.git("init", "-q", folder=folder)
        (folder / "base.txt").write_text("base\n")
        self.git("add", ".", folder=folder)
        self.git("commit", "-qm", "first", folder=folder)

    def parked_on(self, *first, action="leave"):
        """A prerequisite in review, and a worktree task parked until it with an edit of its own."""
        needed = self.add(action, "--worktree", *first)
        self.until(lambda: self.status(needed) == "review" and not self.run_.panes("worker"), "it reports")
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        with patch.object(self.watch, "chase_reports", lambda: None):
            self.cli("park", f"T{num}", "--until", f"T{needed}")
            self.until(lambda: self.status(num) == "parked" and not self.run_.panes("worker"), "it parks")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        (tree / "mine.txt").write_text("unfinished\n")
        return needed, num, tree

    def land(self, num):
        self.cli("accept", f"T{num}")
        self.assertIn("merged", self.cli("merge", f"T{num}"))

    def ticks(self, count=4):
        for _ in range(count):
            self.watch.tick()

    def test_a_stale_worktree_is_held_until_it_has_what_it_waited_for(self):
        needed, num, tree = self.parked_on()
        head = self.git("rev-parse", "HEAD", folder=tree)
        self.land(needed)
        landed = self.git("rev-parse", "HEAD")
        self.ticks()
        self.assertEqual(self.status(num), "parked")
        self.assertEqual(self.run_.owner(self.run_.task(num))[0], "orch")
        told = [row for row in self.run_.rows("SELECT body FROM messages") if f"git -C {tree} merge" in row["body"]]
        self.assertEqual(len(told), 1, told)
        self.assertIn(landed, told[0]["body"])
        self.cli("wake", f"T{num}")  # Waking it too early must not launch it either.
        self.ticks()
        self.assertEqual(self.status(num), "failed")
        self.assertIn(landed, self.run_.task(num)["summary"])
        self.assertEqual(self.git("rev-parse", "HEAD", folder=tree), head)
        self.assertEqual((tree / "mine.txt").read_text(), "unfinished\n")
        self.git("merge", "-q", landed, folder=tree)
        self.cli("revise", f"T{num}", "carry on")
        self.until(lambda: self.status(num) == "running", "it runs with the commit")
        self.assertEqual((tree / "mine.txt").read_text(), "unfinished\n")

    def test_a_worktree_that_has_the_commit_wakes_by_itself(self):
        needed, num, tree = self.parked_on(action="commit")
        source = self.run_.dir / "worktrees" / f"T{needed}"
        self.git("merge", "-q", self.git("rev-parse", "HEAD", folder=source), folder=tree)
        self.land(needed)
        self.until(lambda: self.status(num) == "running", "it wakes")

    def test_a_prerequisite_from_another_repository_does_not_hold_it(self):
        self.init(self.temp / "other")
        needed, num, _tree = self.parked_on("--cwd", str(self.temp / "other"))
        self.land(needed)
        self.until(lambda: self.status(num) == "running", "it wakes")

    def added_after_queueing(self, *extra):
        with patch.object(self.watch, "dispatch", lambda: None):
            num = self.add("report", "--worktree", *extra)
        (self.work / "base.txt").write_text("changed\n")
        return num, self.run_.dir / "worktrees" / f"T{num}"

    def test_a_change_made_after_queueing_stops_the_worktree(self):
        num, tree = self.added_after_queueing()
        self.until(lambda: self.status(num) != "queued", "it is dealt with")
        self.assertEqual(self.status(num), "failed")
        self.assertIn("base.txt", self.run_.task(num)["summary"])
        self.assertFalse(tree.exists())
        self.assertEqual(self.git("branch", "--list", f"orch/{self.run_.name}/T{num}"), "")
        self.git("commit", "-qam", "second")
        self.cli("revise", f"T{num}", "try again")
        self.until(lambda: self.status(num) == "review", "it starts from the new commit")
        self.assertEqual((tree / "base.txt").read_text(), "changed\n")

    def test_from_commit_is_remembered(self):
        num, tree = self.added_after_queueing("--from-commit")
        self.until(lambda: self.status(num) == "review", "it starts anyway")
        self.assertEqual((tree / "base.txt").read_text(), "base\n")

    def test_only_real_cache_folders_are_ignored(self):
        for name in ("pkg/__pycache__/x.pyc", "__pycache__notes.md", "new dir/a__pycache__/y.txt"):
            (self.work / name).parent.mkdir(parents=True, exist_ok=True)
            (self.work / name).write_text("x\n")
        self.assertEqual(sorted(files.uncommitted(str(self.work))),
                         ["__pycache__notes.md", "new dir/a__pycache__/y.txt"])


    def test_a_folder_left_by_a_failed_add_is_not_worked_in(self):
        hook = self.work / ".git" / "hooks" / "post-checkout"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        num = self.add("leave", "--worktree")
        self.until(lambda: self.status(num) == "failed", "the add fails")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        self.cli("revise", f"T{num}", "again")
        self.until(lambda: self.status(num) != "queued" and not self.run_.panes("worker"), "it is dealt with")
        self.assertEqual(self.status(num), "failed")
        self.assertIn("never recorded", self.run_.task(num)["summary"])
        self.assertTrue(tree.is_dir())
        self.assertFalse((tree / "left.txt").exists())

    # -- the wait is kept, however the worker comes back ----------------
    def held_at_launch(self, num, tree, sha):
        self.until(lambda: self.status(num) != "queued", "it is dealt with")
        self.assertEqual(self.status(num), "failed", supervisor.board(self.run_))
        self.assertIn(sha, self.run_.task(num)["summary"])
        self.assertEqual((tree / "mine.txt").read_text(), "unfinished\n")

    def test_a_wake_keeps_the_wait_when_the_prerequisite_is_sent_back(self):
        needed, num, tree = self.parked_on()
        self.land(needed)
        sha = self.git("rev-parse", "HEAD")
        self.cli("revise", f"T{needed}", "add a followup")
        self.cli("wake", f"T{num}")
        self.held_at_launch(num, tree, sha)

    def test_a_wake_before_the_merge_keeps_the_wait(self):
        needed, num, tree = self.parked_on()
        self.cli("accept", f"T{needed}")
        self.cli("wake", f"T{num}")
        self.assertIn("merged", self.cli("merge", f"T{needed}"))
        self.held_at_launch(num, tree, self.git("rev-parse", "HEAD"))

    def test_an_early_wake_with_nothing_landed_still_launches(self):
        _needed, num, _tree = self.parked_on()
        self.cli("wake", f"T{num}")
        self.until(lambda: self.status(num) == "running", "it starts")

    def test_a_wait_replaced_by_another_is_still_remembered(self):
        needed = self.add("leave", "--worktree")
        self.until(lambda: self.status(needed) == "review" and not self.run_.panes("worker"), "it reports")
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        (tree / "mine.txt").write_text("unfinished\n")
        (self.temp / "handoff.md").write_text("half way\n")
        (self.run_.dir / "no-park").touch()
        self.cli("park", f"T{num}", "--until", f"T{needed}")
        said = self.cli("report", "parked", "--until", "2h", "--file", str(self.temp / "handoff.md"), pane=self.run_.task(num)["pane"])
        self.assertEqual(self.status(num), "parked", said)
        self.land(needed)
        self.run_.set_task(num, wake=time.time())
        self.until(lambda: self.status(num) != "parked", "its time comes")
        self.held_at_launch(num, tree, self.git("rev-parse", "HEAD"))

    def test_a_crash_before_a_requested_park_keeps_the_wait(self):
        needed = self.add("leave", "--worktree")
        self.until(lambda: self.status(needed) == "review" and not self.run_.panes("worker"), "it reports")
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        (tree / "mine.txt").write_text("unfinished\n")
        (self.run_.dir / "no-park").touch()
        first = self.run_.task(num)["pane"]
        with patch.object(self.watch, "chase_reports", lambda: None):
            self.cli("park", f"T{num}", "--until", f"T{needed}")
            self.land(needed)
            panes.kill(self.run_.pane(first)["pane_id"])
            self.until(lambda: self.status(num) != "running" or self.run_.task(num)["pane"] != first, "it is noticed")
        self.held_at_launch(num, tree, self.git("rev-parse", "HEAD"))

    # -- submodules and checkouts that go away --------------------------
    def with_submodule(self, ignore):
        module = self.temp / "module"
        self.init(module)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(module), "lib")
        self.git("config", "-f", ".gitmodules", "submodule.lib.ignore", ignore)
        self.git("add", ".gitmodules")
        self.git("commit", "-qm", "module")
        return module

    def test_a_submodule_only_change_counts_as_landed(self):
        module = self.with_submodule("all")
        (module / "more.txt").write_text("more\n")
        self.git("add", ".", folder=module)
        self.git("commit", "-qm", "more", folder=module)
        pointer = self.git("rev-parse", "HEAD", folder=module)
        needed = self.add("idle", "--worktree")
        self.until(lambda: self.status(needed) == "running", "it starts")
        source = self.run_.dir / "worktrees" / f"T{needed}"
        self.git("update-index", "--cacheinfo", f"160000,{pointer},lib", folder=source)
        self.git("commit", "-qm", "bump lib", folder=source)
        self.cli("report", "done", "-m", "bumped", pane=self.run_.task(needed)["pane"])
        self.until(lambda: not self.run_.panes("worker"), "it is reaped")
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        with patch.object(self.watch, "chase_reports", lambda: None):
            self.cli("park", f"T{num}", "--until", f"T{needed}")
            self.until(lambda: self.status(num) == "parked" and not self.run_.panes("worker"), "it parks")
        self.land(needed)
        self.ticks()
        self.assertEqual(self.status(num), "parked", supervisor.board(self.run_))
        self.assertIn(self.git("rev-parse", "HEAD"), self.run_.task(num)["summary"])

    def test_a_dirty_submodule_is_not_hidden_by_its_ignore_setting(self):
        self.with_submodule("dirty")
        with patch.object(self.watch, "dispatch", lambda: None):
            num = self.add("report", "--worktree")
        (self.work / "lib" / "base.txt").write_text("not committed\n")
        self.assertEqual(files.uncommitted(str(self.work)), ["lib"])
        self.until(lambda: self.status(num) != "queued", "it is dealt with")
        self.assertEqual(self.status(num), "failed")

    def test_removing_the_checkout_it_landed_in_does_not_release_a_hold(self):
        other = self.temp / "linked"
        self.git("worktree", "add", "-qb", "staging", str(other))
        needed, num, tree = self.parked_on("--cwd", str(other))
        self.land(needed)
        sha = self.git("rev-parse", "HEAD", folder=other)
        self.git("merge", "-q", sha)
        self.ticks()
        self.assertEqual(self.status(num), "parked")
        self.git("worktree", "remove", str(other))
        self.cli("wake", f"T{num}")
        self.held_at_launch(num, tree, sha)

    # -- creating the worktree -------------------------------------------
    def test_a_repository_without_a_commit_gets_no_worker(self):
        blank = self.temp / "blank"
        blank.mkdir()
        self.git("init", "-q", folder=blank)
        num = self.add("report", "--worktree", "--cwd", str(blank))
        self.until(lambda: self.status(num) != "queued", "it is dealt with")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        self.assertEqual(self.status(num), "failed", supervisor.board(self.run_))
        self.assertFalse(tree.exists())
        self.git("commit", "-qm", "first", "--allow-empty", folder=blank)
        self.cli("revise", f"T{num}", "try again")
        self.until(lambda: self.status(num) == "review", "it works once there is a commit")

    def during_creation(self, script, *extra):
        """Queue a task whose `git worktree add` runs `script` in the checkout part way."""
        hook = self.work / ".git" / "hooks" / "post-checkout"
        hook.write_text(f"#!/bin/sh\nunset $(git rev-parse --local-env-vars)\ncd '{self.work}' && {script}\n")
        hook.chmod(0o755)
        num = self.add("report", "--worktree", *extra)
        self.until(lambda: self.status(num) != "queued", "it is dealt with")
        return num, self.run_.dir / "worktrees" / f"T{num}"

    def test_a_change_made_during_creation_holds_the_worktree_back(self):
        for script in ("echo late > late.txt", "echo late > late.txt && git add late.txt && git commit -qm late"):
            with self.subTest(script=script):
                num, tree = self.during_creation(script)
                self.assertEqual(self.status(num), "failed", supervisor.board(self.run_))
                self.assertIn("add it again", self.run_.task(num)["summary"])
                self.assertIsNone(self.run_.get(f"base.{num}"))
                (self.work / ".git" / "hooks" / "post-checkout").unlink()
                self.cli("revise", f"T{num}", "again")
                self.until(lambda: self.status(num) != "queued", "it is dealt with again")
                self.assertEqual(self.status(num), "failed")
                self.assertFalse(self.run_.panes("worker"))
                (self.work / "late.txt").unlink(missing_ok=True)

    def test_the_recorded_start_is_the_worktrees_own_commit(self):
        num, tree = self.during_creation("git commit -qm later --allow-empty", "--from-commit")
        self.assertIn(self.status(num), ("running", "review"))
        self.assertEqual(self.run_.get(f"base.{num}")["commit"], self.git("rev-parse", "HEAD", folder=tree))
        self.assertNotEqual(self.run_.get(f"base.{num}")["commit"], self.git("rev-parse", "HEAD"))

    def test_no_merge_command_while_it_would_overwrite_a_file(self):
        self.held_over_a_file(own_commit=False)

    def test_no_merge_command_for_a_lane_with_its_own_commit(self):
        self.held_over_a_file(own_commit=True)

    def held_over_a_file(self, own_commit):
        needed, num, tree = self.parked_on()
        (tree / ".gitignore").write_text("left.txt\n")
        if own_commit:
            self.git("add", ".gitignore", folder=tree)
            self.git("commit", "-qm", "own", folder=tree)
        (tree / "left.txt").write_text("hours of work\n")
        self.land(needed)
        self.ticks()
        said = self.run_.task(num)["summary"]
        self.assertIn("left.txt", said)
        self.assertIn("Move them out of the way first", said)
        self.assertNotIn("git -C", said)
        self.assertEqual((tree / "left.txt").read_text(), "hours of work\n")
        # Doing what it says ends with the lane running and the file safe.
        (tree / "left.txt").rename(self.temp / "kept")
        self.cli("wake", f"T{num}")
        self.until(lambda: self.status(num) == "failed", "it is held at launch")
        command = self.run_.task(num)["summary"].split("`")[1]
        self.assertTrue(command.startswith("git -C "), command)
        subprocess.run(shlex.split(command) + ["--no-edit"], check=True, capture_output=True)
        self.cli("revise", f"T{num}", "carry on")
        self.until(lambda: self.status(num) == "running", "it runs")
        self.assertEqual((self.temp / "kept").read_text(), "hours of work\n")

    def test_a_file_where_the_commit_has_a_folder_collides_and_the_reverse(self):
        head = self.git("rev-parse", "HEAD")
        (self.work / "a").mkdir()
        (self.work / "a" / "in.txt").write_text("x\n")
        (self.work / "b").write_text("x\n")
        self.git("add", ".")
        self.git("commit", "-qm", "landed")
        tree = self.run_.dir / "worktrees" / "T9"
        self.git("worktree", "add", "-qb", "lane", str(tree), head)
        store = os.path.realpath(self.work / ".git")
        self.run_.set("landed.1", {"store": store, "commit": self.git("rev-parse", "HEAD")})
        (tree / "apart.txt").write_text("mine\n")
        self.assertIn("git -C", supervisor.lacks(self.run_, 9, 1))
        (tree / "a").write_text("mine\n")
        (tree / "b").mkdir()
        (tree / "b" / "mine.txt").write_text("mine\n")
        said = supervisor.lacks(self.run_, 9, 1)
        self.assertIn(": a, b/mine.txt.", said)
        self.assertNotIn("git -C", said)

    # -- a requested park outlives the worker ----------------------------
    def crashed_while_parking(self, until=None, first="review"):
        needed = self.add("leave", "--worktree")
        self.until(lambda: self.status(needed) == "review" and not self.run_.panes("worker"), "it reports")
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        (self.run_.dir / "worktrees" / f"T{num}" / "mine.txt").write_text("unfinished\n")
        (self.run_.dir / "no-park").touch()
        if first == "accepted":
            self.cli("accept", f"T{needed}")
        pane = self.run_.task(num)["pane"]
        with patch.object(self.watch, "chase_reports", lambda: None):
            self.cli("park", f"T{num}", "--until", until or f"T{needed}")
            panes.kill(self.run_.pane(pane)["pane_id"])
            self.until(lambda: self.status(num) != "running" or self.run_.task(num)["pane"] != pane, "it is noticed")
        return needed, num

    def test_a_crash_before_the_prerequisite_lands_leaves_it_parked(self):
        self.parked_until_it_lands("review")

    def test_accepted_but_not_merged_has_not_landed(self):
        self.parked_until_it_lands("accepted")

    def parked_until_it_lands(self, first):
        needed, num = self.crashed_while_parking(first=first)
        self.ticks()
        self.assertEqual(self.status(num), "parked", supervisor.board(self.run_))
        self.assertEqual(self.run_.task(num)["wake_on"], needed)
        if first == "review":
            self.cli("accept", f"T{needed}")
        self.assertIn("merged", self.cli("merge", f"T{needed}"))
        self.until(lambda: self.run_.task(num)["wake_on"] is None, "the landing is seen")
        self.assertEqual(self.status(num), "parked")  # The usual check holds it.
        self.assertIn(self.git("rev-parse", "HEAD"), self.run_.task(num)["summary"])

    def test_a_crash_during_a_timed_park_still_restarts_it(self):
        _needed, num = self.crashed_while_parking(until="1h")
        self.ticks()
        self.assertEqual(self.status(num), "running", supervisor.board(self.run_))

    # -- a requested park outlives a stop ----------------------------------
    def stopped_while_parking(self, until=None, land=False, how="stop"):
        needed = self.add("leave", "--worktree")
        self.until(lambda: self.status(needed) == "review" and not self.run_.panes("worker"), "it reports")
        num = self.add("idle", "--worktree")
        self.until(lambda: self.status(num) == "running", "it starts")
        (self.run_.dir / "worktrees" / f"T{num}" / "mine.txt").write_text("unfinished\n")
        (self.run_.dir / "no-park").touch()
        chase = patch.object(self.watch, "chase_reports", lambda: None)
        chase.start()
        self.addCleanup(chase.stop)
        self.cli("park", f"T{num}", "--until", until or f"T{needed}")
        if land:
            self.land(needed)
        if how == "stop":
            self.cli("stop")
        else:  # The session is gone without a stop, as after a reboot.
            panes.tmux("kill-session", "-t", f"={self.run_.config['session']}")
        self.cli("resume")
        return needed, num

    def parked_after_a_restart(self, how):
        needed, num = self.stopped_while_parking(how=how)
        self.ticks()
        self.assertEqual(self.status(num), "parked", supervisor.board(self.run_))
        self.assertEqual(self.run_.task(num)["wake_on"], needed)
        self.assertFalse(self.run_.panes("worker"))
        self.land(needed)
        self.until(lambda: self.run_.task(num)["wake_on"] is None, "the landing is seen")
        self.assertEqual(self.status(num), "parked")
        sha, tree = self.git("rev-parse", "HEAD"), self.run_.dir / "worktrees" / f"T{num}"
        self.assertIn(sha, self.run_.task(num)["summary"])
        self.git("merge", "-q", sha, folder=tree)
        self.cli("wake", f"T{num}")
        self.until(lambda: self.status(num) == "running", "it runs with the commit")
        self.assertEqual((tree / "mine.txt").read_text(), "unfinished\n")

    def test_a_stop_before_the_handoff_leaves_it_parked(self):
        self.parked_after_a_restart("stop")

    def test_a_lost_session_before_the_handoff_leaves_it_parked(self):
        self.parked_after_a_restart("kill")

    def test_a_stop_after_the_prerequisite_lands_keeps_the_wait(self):
        _needed, num = self.stopped_while_parking(land=True)
        self.held_at_launch(num, self.run_.dir / "worktrees" / f"T{num}", self.git("rev-parse", "HEAD"))

    def test_a_stop_during_a_timed_park_still_restarts_it(self):
        _needed, num = self.stopped_while_parking(until="1h")
        self.until(lambda: self.status(num) == "running", "it starts")

    def test_an_early_wake_after_a_restart_is_not_parked_again(self):
        _needed, num = self.stopped_while_parking()
        self.cli("wake", f"T{num}")
        self.until(lambda: self.status(num) == "running", "it starts")
        self.cli("stop")
        self.cli("resume")
        self.until(lambda: self.status(num) == "running", "it starts again")

    # -- a requested park outlives a long rate limit -----------------------
    def idle_worker(self, park):
        """A prerequisite in review, and a task with an unfinished edit whose turn has ended."""
        needed = self.add("leave", "--worktree")
        self.until(lambda: self.status(needed) == "review" and not self.run_.panes("worker"), "it reports")
        num = self.add("idle", "--worktree", "--or", "sol")
        self.until(lambda: self.status(num) == "running", "it starts")
        pane = self.run_.task(num)["pane"]
        self.until(lambda: self.run_.pane(pane)["status"] == "idle", "its turn ends")
        tree = self.run_.dir / "worktrees" / f"T{num}"
        (tree / "mine.txt").write_text("unfinished\n")
        (self.run_.dir / "no-park").touch()
        chase = patch.object(self.watch, "chase_reports", lambda: None)
        chase.start()
        self.addCleanup(chase.stop)
        if park:
            self.cli("park", f"T{num}", "--until", f"T{needed}")
        return needed, num, tree, pane

    def cut_off(self, park=True):
        """A long rate limit takes the pane before any handoff."""
        needed, num, tree, pane = self.stall("long", park)
        retry = self.run_.pane(pane)["retry_at"]
        self.watch.tick()
        self.assertEqual(self.status(num), "parked", supervisor.board(self.run_))
        return needed, num, tree, retry

    def after(self, when):
        """One supervisor pass at a later time, without the clock being read again."""
        self.watch.now = when + 1
        self.watch.wake_parked()
        self.watch.dispatch()

    def still_waiting(self, needed, num, retry):
        self.after(retry)
        self.assertEqual(self.status(num), "parked", supervisor.board(self.run_))
        self.assertEqual(self.run_.task(num)["wake_on"], needed)
        self.assertFalse(self.run_.panes("worker"))

    def held_then_merged(self, num, tree):
        sha = self.git("rev-parse", "HEAD")
        self.until(lambda: self.run_.task(num)["wake_on"] is None, "the landing is seen")
        self.assertEqual(self.status(num), "parked")
        self.assertIn(f"git -C {tree} merge {sha}", self.run_.task(num)["summary"])
        self.git("merge", "-q", sha, folder=tree)
        self.cli("wake", f"T{num}")
        self.until(lambda: self.status(num) == "running", "it runs with the commit")
        self.assertTrue((tree / "left.txt").exists())
        self.assertEqual((tree / "mine.txt").read_text(), "unfinished\n")

    def test_a_retry_time_does_not_release_an_unmet_wait(self):
        needed, num, tree, retry = self.cut_off()
        self.still_waiting(needed, num, retry)
        self.land(needed)
        self.held_then_merged(num, tree)

    def test_a_retry_time_does_not_release_an_unmerged_prerequisite(self):
        needed, num, tree, retry = self.cut_off()
        self.cli("accept", f"T{needed}")
        self.still_waiting(needed, num, retry)
        self.assertIn("merged", self.cli("merge", f"T{needed}"))
        self.held_then_merged(num, tree)

    def test_a_stop_during_a_long_limit_keeps_the_wait(self):
        needed, num, tree, retry = self.cut_off()
        self.cli("stop")
        self.cli("resume")
        self.still_waiting(needed, num, retry)
        self.land(needed)
        self.held_then_merged(num, tree)

    def test_a_prerequisite_landing_within_a_long_limit_is_still_checked(self):
        needed, num, tree, retry = self.cut_off()
        self.land(needed)
        self.held_then_merged(num, tree)
        self.assertLess(time.time(), retry)

    def test_a_long_limit_without_a_park_is_retried_at_its_time(self):
        _needed, num, _tree, retry = self.cut_off(park=False)
        self.after(retry - 60)
        self.assertEqual(self.status(num), "parked", supervisor.board(self.run_))
        self.after(retry)
        self.assertEqual(self.status(num), "running", supervisor.board(self.run_))

    def test_an_explicit_wake_ends_the_wait_during_a_long_limit(self):
        _needed, num, _tree, _retry = self.cut_off()
        self.run_.set("usage.claude", {})
        self.cli("wake", f"T{num}")
        self.until(lambda: self.status(num) == "running", "it starts")

    # -- a stalled worker's pane is taken while things change --------------
    def take_pane(self, pane, exit_by, during=lambda: None):
        """The supervisor gives up a stalled pane, and `during` happens while it closes."""
        close = self.watch.close

        def closing(*args):
            during()
            close(*args)

        self.watch.now = self.run_.pane(pane)["retry_at"] + 1 if exit_by == "dialog" else time.time()
        with patch.object(self.watch, "close", closing), patch.object(panes, "ring", return_value="dialog"):
            self.watch.recover_stalled()

    def stall(self, exit_by, park=True):
        """A prerequisite in review, and a task whose turn was cut off, for a long or a short time."""
        needed, num, tree, pane = self.idle_worker(park)
        if exit_by == "long":
            self.run_.set("usage.claude", {"five_hour": {"used_percentage": 100, "resets_at": time.time() + 7200}})
        orch.on_stop_failure(self.run_, self.run_.pane(pane), {"error": "rate_limit" if exit_by == "long" else "server_error"})
        return needed, num, tree, pane

    def stays_parked_on(self, needed, num, tree):
        task = self.run_.task(num)
        self.assertEqual((task["status"], task["wake"], task["wake_on"]), ("parked", None, needed))
        self.cli("stop")
        self.cli("resume")
        self.still_waiting(needed, num, time.time() + 7200)
        self.land(needed)
        self.held_then_merged(num, tree)

    def test_a_park_made_while_a_long_limit_closes_the_pane_holds(self):
        needed, num, tree, pane = self.stall("long", park=False)
        self.take_pane(pane, "long", lambda: self.cli("park", f"T{num}", "--until", f"T{needed}"))
        self.stays_parked_on(needed, num, tree)

    def test_a_dialog_restart_keeps_a_requested_park(self):
        needed, num, tree, pane = self.stall("dialog")
        self.take_pane(pane, "dialog")
        self.stays_parked_on(needed, num, tree)

    def test_a_dialog_without_a_park_restarts_the_task(self):
        _needed, num, _tree, pane = self.stall("dialog", park=False)
        self.take_pane(pane, "dialog")
        self.assertEqual(self.status(num), "queued")
        self.until(lambda: self.status(num) == "running", "it starts again")

    def changed_while_closing(self, exit_by, **change):
        _needed, num, _tree, pane = self.stall(exit_by)
        self.take_pane(pane, exit_by, lambda: self.run_.set_task(num, **change))
        task = self.run_.task(num)
        self.assertEqual({key: task[key] for key in change}, change)
        self.assertEqual(task["status"], change.get("status", "running"))

    def test_a_cancel_while_a_long_limit_closes_the_pane_stands(self):
        self.changed_while_closing("long", status="cancelled")

    def test_a_report_while_a_long_limit_closes_the_pane_stands(self):
        self.changed_while_closing("long", status="review")

    def test_a_new_owner_while_a_long_limit_closes_the_pane_stands(self):
        self.changed_while_closing("long", pane="w9")

    def test_a_cancel_while_a_dialog_closes_the_pane_stands(self):
        self.changed_while_closing("dialog", status="cancelled")

    def test_a_report_while_a_dialog_closes_the_pane_stands(self):
        self.changed_while_closing("dialog", status="review")

    def test_a_new_owner_while_a_dialog_closes_the_pane_stands(self):
        self.changed_while_closing("dialog", pane="w9")

    # -- a task changes as its worker goes away ----------------------------
    def command(self, *args):
        said = self.cli(*args)
        self.assertEqual(self.code, 0, said)

    def told(self, num, words):
        return self.run_.rows("SELECT body FROM messages WHERE dest='orch' AND body LIKE ?", f"T{num} {words}%")

    def lose_worker(self, num, pane, during):
        """The pane dies, and `during` happens after the supervisor read the task, before it requeues it."""
        requeue = self.watch.requeue

        def entering(*args):
            during()
            requeue(*args)

        panes.kill(self.run_.pane(pane)["pane_id"])
        with patch.object(self.watch, "requeue", entering):
            self.until(lambda: self.run_.pane(pane)["status"] == "dead", "it is noticed")

    def close_silent(self, pane, during):
        """A worker that stayed silent is closed, and `during` happens while it closes."""
        close = self.watch.close

        def closing(*args):
            during()
            close(*args)

        self.run_.set_pane(pane, nags=supervisor.MAX_NAGS, seen=time.time() - 60)
        with patch.object(self.watch, "close", closing):
            supervisor.Supervisor.chase_reports(self.watch)  # The test's own patch keeps it off otherwise.

    def pass_handoff_deadline(self, num, during):
        close = self.watch.close

        def closing(*args):
            during()
            close(*args)

        self.watch.now = self.run_.task(num)["due"] + 1
        with patch.object(self.watch, "close", closing):
            self.watch.keep_contracts()

    def test_a_park_made_as_a_dead_worker_is_requeued_holds(self):
        needed, num, tree, pane = self.idle_worker(False)
        self.lose_worker(num, pane, lambda: self.command("park", f"T{num}", "--until", f"T{needed}"))
        self.stays_parked_on(needed, num, tree)

    def test_a_park_at_the_last_crash_still_gives_up(self):
        needed, num, _tree, pane = self.idle_worker(False)
        self.run_.set_task(num, crashes=supervisor.MAX_CRASHES - 1)
        self.lose_worker(num, pane, lambda: self.command("park", f"T{num}", "--until", f"T{needed}"))
        self.assertEqual(self.status(num), "failed")

    def test_a_launch_failure_is_still_counted_and_retried(self):
        with patch.object(panes, "place", side_effect=RuntimeError("no room")):
            num = self.add("idle")
            self.watch.tick()
        task = self.run_.task(num)
        self.assertEqual((task["status"], task["crashes"]), ("queued", 1))

    def changed_as_the_worker_goes(self, leave, **change):
        _needed, num, _tree, pane = self.idle_worker(True)
        leave(num, pane, lambda: self.run_.set_task(num, **change))
        task = self.run_.task(num)
        self.assertEqual({key: task[key] for key in change}, change)
        self.assertEqual((task["status"], task["crashes"]), (change.get("status", "running"), 0))
        self.assertFalse(self.told(num, "is parked"))

    def test_a_cancel_as_a_dead_worker_is_requeued_stands(self):
        self.changed_as_the_worker_goes(self.lose_worker, status="cancelled")

    def test_a_report_as_a_dead_worker_is_requeued_stands(self):
        self.changed_as_the_worker_goes(self.lose_worker, status="review")

    def test_a_new_owner_as_a_dead_worker_is_requeued_stands(self):
        self.changed_as_the_worker_goes(self.lose_worker, pane="w9")

    def test_a_cancel_at_the_handoff_deadline_stands(self):
        _needed, num, _tree, _pane = self.idle_worker(True)
        self.pass_handoff_deadline(num, lambda: self.command("cancel", f"T{num}"))
        self.assertEqual(self.status(num), "cancelled")
        self.assertFalse(self.told(num, "is parked"))

    def at_the_deadline(self, num, pane, during):
        self.pass_handoff_deadline(num, during)

    def test_a_report_at_the_handoff_deadline_stands(self):
        self.changed_as_the_worker_goes(self.at_the_deadline, status="review")

    def test_a_new_owner_at_the_handoff_deadline_stands(self):
        self.changed_as_the_worker_goes(self.at_the_deadline, pane="w9")

    def parked_while_silent(self, mail):
        needed, num, tree, pane = self.idle_worker(False)

        def during():
            if mail:
                self.command("say", f"T{num}", "remember this")
            self.command("park", f"T{num}", "--until", f"T{needed}")

        self.close_silent(pane, during)
        self.assertEqual(self.run_.task(num)["crashes"], 0)
        self.assertEqual(self.run_.unread(f"T{num}"), int(mail))
        self.stays_parked_on(needed, num, tree)
        return num

    def test_a_park_made_while_a_silent_worker_closes_holds(self):
        self.parked_while_silent(mail=False)

    def test_late_mail_waits_with_a_park_made_while_a_silent_worker_closes(self):
        num = self.parked_while_silent(mail=True)
        self.until(lambda: not self.run_.unread(f"T{num}"), "the new worker reads it")
        pane = self.run_.task(num)["pane"]
        # The hook marks mail read before the worker has logged it.
        self.until(lambda: "remember this" in self.heard(pane), "the new worker logs it")
        self.assertEqual(self.heard(pane).count("remember this"), 1)

    # -- a cancelled prerequisite never restarts a pending park ------------
    def waits_for_a_decision(self, num):
        self.ticks()
        self.assertEqual((self.status(num), self.run_.task(num)["wake_on"]), ("parked", None), supervisor.board(self.run_))
        self.assertFalse(self.run_.panes("worker"))
        self.assertTrue(self.told(num, "was parked until"))
        self.command("wake", f"T{num}")
        self.until(lambda: self.status(num) == "running", "it starts when asked")

    def test_a_cancel_before_a_stop_leaves_the_park_to_the_orch(self):
        needed, num, _tree, _pane = self.idle_worker(True)
        self.command("cancel", f"T{needed}")
        self.command("stop")
        self.command("resume")
        self.waits_for_a_decision(num)

    def test_a_cancel_before_a_crash_leaves_the_park_to_the_orch(self):
        needed, num, _tree, pane = self.idle_worker(True)
        self.command("cancel", f"T{needed}")
        panes.kill(self.run_.pane(pane)["pane_id"])
        self.waits_for_a_decision(num)

    # -- the supervisor stops between losing a pane and settling its task ---
    def interrupted(self, park):
        needed, num, tree, pane = self.idle_worker(park)
        panes.kill(self.run_.pane(pane)["pane_id"])
        with patch.object(self.watch, "worker_died", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.watch.tick()
        self.assertEqual((self.status(num), self.run_.pane(pane)["status"]), ("running", "dead"))
        return needed, num, tree, pane

    def restart(self):
        self.command("stop")
        self.command("resume")

    def test_an_interrupted_loss_keeps_the_park_across_a_restart(self):
        needed, num, tree, _pane = self.interrupted(True)
        self.restart()
        self.still_waiting(needed, num, time.time())
        self.land(needed)
        self.held_then_merged(num, tree)

    def test_an_interrupted_loss_without_a_park_restarts(self):
        _needed, num, _tree, pane = self.interrupted(False)
        self.restart()
        self.until(lambda: self.status(num) == "running" and self.run_.task(num)["pane"] != pane, "it starts again")

    def stopped_after_interruption(self, **pane_row):
        """The session the task keeps when its dead pane has nothing of its own to give."""
        _needed, num, _tree, pane = self.interrupted(False)
        self.run_.set_task(num, session="saved", session_tokens=7)
        self.run_.set_pane(pane, **pane_row)
        self.command("stop")
        task = self.run_.task(num)
        self.assertEqual((task["status"], task["session"], task["session_tokens"]), ("queued", "saved", 7))

    def test_a_dead_pane_without_a_session_keeps_the_saved_one(self):
        self.stopped_after_interruption(session=None)

    def test_a_pane_of_another_task_gives_no_session(self):
        self.stopped_after_interruption(session="theirs", task=1)

    def test_a_stop_leaves_settled_tasks_with_dead_panes_alone(self):
        needed, num, _tree, _pane = self.interrupted(False)
        self.command("cancel", f"T{num}")
        self.restart()
        self.ticks()
        self.assertEqual((self.status(needed), self.status(num)), ("review", "cancelled"))

    # -- a lane parked before its first start ----------------------------
    def parked_unstarted(self, *first):
        needed = self.add("leave", "--worktree", *first)
        self.until(lambda: self.status(needed) == "review" and not self.run_.panes("worker"), "it reports")
        with patch.object(self.watch, "dispatch", lambda: None):
            num = self.add("idle", "--worktree")
            self.cli("park", f"T{num}", "--until", f"T{needed}")
        self.land(needed)
        return num, self.run_.dir / "worktrees" / f"T{num}"

    def held_until_merged(self, num, tree, sha):
        self.until(lambda: self.status(num) not in ("queued", "parked"), "it is dealt with")
        self.assertEqual(self.status(num), "failed", supervisor.board(self.run_))
        said = self.run_.task(num)["summary"]
        self.assertIn(f"git -C {tree} merge {sha}", said)
        self.assertFalse(self.run_.panes("worker"))
        self.assertEqual(self.run_.task(num)["cwd"], str(tree))  # Accepting must not look at the user's checkout.
        self.git("merge", "-q", sha, folder=tree)
        self.cli("revise", f"T{num}", "carry on")
        self.until(lambda: self.status(num) == "running", "it runs with the commit")

    def test_a_first_start_is_held_when_the_prerequisite_landed_elsewhere(self):
        other = self.temp / "linked"
        self.git("worktree", "add", "-qb", "staging", str(other))
        num, tree = self.parked_unstarted("--cwd", str(other))
        self.held_until_merged(num, tree, self.git("rev-parse", "HEAD", folder=other))

    def test_a_first_start_is_held_when_the_user_has_switched_branch(self):
        self.git("branch", "side")
        num, tree = self.parked_unstarted()
        sha = self.git("rev-parse", "HEAD")
        self.git("switch", "-q", "side")
        self.held_until_merged(num, tree, sha)

    def test_a_first_start_is_not_held_for_another_repository(self):
        self.init(self.temp / "other")
        num, _tree = self.parked_unstarted("--cwd", str(self.temp / "other"))
        self.until(lambda: self.status(num) == "running", "it starts")


del EngineTest

if __name__ == "__main__":
    unittest.main()
