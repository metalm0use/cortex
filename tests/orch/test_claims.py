"""Claims: who may work on what, and the stream from builders to reviewers."""

import json
import random
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_engine
from test_engine import panes, patrol

import claims  # noqa: E402
import policy  # noqa: E402
import store  # noqa: E402

# test_engine removes its base class from the module, so take it from a child.
EngineTest = test_engine.MailTests.__base__


class RuleTests(unittest.TestCase):
    """The claims alone: a run with running tasks and no panes."""

    def setUp(self):
        memory = "/dev/shm" if Path("/dev/shm").is_dir() else None  # Hundreds of commits: waiting for a disk tells nothing.
        self.temp = Path(tempfile.mkdtemp(prefix="orch-claims-", dir=memory))
        self.addCleanup(shutil.rmtree, self.temp, True)
        (self.temp / "run.json").write_text("{}")
        self.run_ = store.Run(self.temp)
        self.addCleanup(self.run_.db.close)

    def task(self, status="running"):
        num = self.run_.add_task("t", "b", "sonnet", str(self.temp))
        self.run_.set_task(num, status=status)
        return num

    def ask(self, num, *names):
        return claims.ask(self.run_, num, list(names))

    def holds(self, num):
        return sorted(row["name"] for row in claims.rows(self.run_, True, num))

    def wants(self, num):
        return sorted(row["name"] for row in claims.rows(self.run_, False, num))

    def finish(self, num):
        self.run_.set_task(num, status="accepted")
        claims.pass_on(self.run_)

    def test_a_refused_claim_does_not_hold_up_an_unrelated_one(self):
        first, second = self.task(), self.task()
        self.ask(first, "a")
        self.ask(second, "a")
        self.assertEqual(self.ask(second, "b"), [])
        self.assertEqual((self.holds(second), self.wants(second)), (["b"], ["a"]))
        self.assertEqual(claims.table(self.run_)[-1], f"T{second} wants a, held by T{first}")
        self.finish(first)
        self.assertEqual(self.holds(second), ["a", "b"])

    def test_names_asked_for_together_come_together(self):
        first, second = self.task(), self.task()
        self.ask(first, "a")
        self.ask(second, "a", "b")
        claims.pass_on(self.run_)
        self.assertEqual(self.holds(second), [])
        self.finish(first)
        self.assertEqual(self.holds(second), ["a", "b"])

    def test_asking_again_with_more_makes_one_group_in_the_earlier_place(self):
        first, second = self.task(), self.task()
        self.ask(first, "a")
        self.ask(second, "a")
        asked = claims.rows(self.run_, False, second)[0]["asked"]
        self.ask(second, "a", "b")
        claims.pass_on(self.run_)
        self.assertEqual((self.holds(second), {row["asked"] for row in claims.rows(self.run_, False, second)}), ([], {asked}))

    def circle(self, first_free):
        """Two tasks each want a and b in two calls, in opposite order, and both are held by others."""
        one, two, a, b = self.task(), self.task(), self.task(), self.task()
        self.ask(a, "a")
        self.ask(b, "b")
        self.ask(one, "a")
        self.ask(two, "b")
        self.ask(one, "b")
        self.ask(two, "a")
        for holder in ((a, b) if first_free == "a" else (b, a)):
            self.finish(holder)
        claims.pass_on(self.run_)
        served = [num for num in (one, two) if self.holds(num) == ["a", "b"]]
        self.assertEqual(len(served), 1, f"T{one} {self.holds(one)}, T{two} {self.holds(two)}")
        self.finish(served[0])
        other = two if served[0] == one else one
        self.assertEqual(self.holds(other), ["a", "b"])

    def test_a_grant_never_closes_a_circle_when_a_comes_free_first(self):
        self.circle("a")

    def test_a_grant_never_closes_a_circle_when_b_comes_free_first(self):
        self.circle("b")

    def test_a_free_name_waits_behind_a_task_the_asker_already_waits_for(self):
        asker, other, holder = self.task(), self.task(), self.task()
        self.ask(holder, "c")
        self.ask(other, "k")
        self.ask(other, "b", "c")  # b is free, but comes with c.
        self.ask(asker, "k")
        said = self.ask(asker, "b")
        self.assertEqual([(row["task"], row["name"], row["first"]) for row in said], [(other, "b", True)])
        self.assertEqual(self.holds(asker), [])
        self.finish(holder)
        self.assertEqual(self.holds(other), ["b", "c", "k"])
        self.finish(other)
        self.assertEqual(self.holds(asker), ["b", "k"])

    def test_a_task_with_one_group_still_blocked_is_ahead_with_the_other(self):
        busy, holder, waiter, later = self.task(), self.task(), self.task(), self.task("queued")
        self.ask(busy, "x")
        self.ask(holder, "y")
        self.ask(waiter, "x")
        self.ask(waiter, "y")
        claims.wish(self.run_, later, ["y"])
        self.assertEqual(claims.ahead(self.run_, later), ([holder, waiter], ["y"]))

    def test_asking_again_at_once_does_not_pass_the_one_who_waited(self):
        first, second = self.task(), self.task()
        self.ask(first, "x")
        self.ask(second, "x")
        claims.release(self.run_, self.run_.task(first), ["x"])
        said = self.ask(first, "x")
        self.assertEqual([(row["task"], row["name"], row["first"]) for row in said], [(second, "x", True)])
        claims.pass_on(self.run_)
        self.assertEqual((self.holds(second), self.wants(first)), (["x"], ["x"]))

    def test_nobody_waits_for_an_earlier_group_that_cannot_be_granted(self):
        holder, waiter, later = self.task(), self.task(), self.task()
        self.ask(holder, "y")
        self.ask(waiter, "x", "y")
        self.assertEqual(self.ask(later, "x"), [])

    def test_the_table_is_of_one_moment(self):
        first, second = self.task(), self.task()
        self.ask(first, "x")
        self.ask(second, "x")
        other = store.Run(self.temp)
        self.addCleanup(other.db.close)
        real = claims.rows

        def moves_on(run, *args):
            found = real(run, *args)
            if run is self.run_ and claims.rows is not real:
                claims.rows = real
                claims.release(other, other.task(first), ["x"])
                claims.pass_on(other)
            return found

        with patch.object(claims, "rows", moves_on):
            self.assertEqual(claims.table(self.run_), [f"T{first} holds x", f"T{second} wants x, held by T{first}"])

    def test_everybody_is_served_whatever_the_order(self):
        dice = random.Random(7)
        for round_ in range(150):
            calls = {self.task(): [dice.sample("abcd", dice.choice((1, 1, 2))) for _ in range(dice.choice((2, 3)))]
                     for _ in range(4)}
            parks = dice.random
            while calls:
                woke = False
                for num in calls:  # A parked one comes back once the task it waits for is done.
                    task = self.run_.task(num)
                    if task["status"] == "parked" and self.run_.task(task["wake_on"])["status"] == "accepted":
                        self.run_.set_task(num, status="running", wake_on=None)
                        woke = True
                if woke:
                    claims.pass_on(self.run_)  # Give returning workers their labels before they can take a turn.
                able = [num for num, left in calls.items()
                        if self.run_.task(num)["status"] == "running" and (left or not self.wants(num))]
                self.assertTrue(able, f"round {round_}: everybody waits: {claims.table(self.run_)}")
                num = dice.choice(able)
                others = [other for other in calls if other != num]
                if self.run_.task(num)["wake_on"] in others and parks() < 0.5:
                    self.run_.set_task(num, status="parked")  # The handoff is written.
                elif others and parks() < 0.15:
                    other = dice.choice(others)
                    if not claims.circle(self.run_, num, {other}):  # As `orch park` refuses.
                        self.run_.set_task(num, wake_on=other)
                elif calls[num]:
                    try:
                        self.ask(num, *calls[num].pop())
                    except ValueError:
                        pass  # Refused: it does without.
                else:
                    del calls[num]
                    self.finish(num)
                claims.pass_on(self.run_)


class ClaimTests(EngineTest):
    def working(self, *extra, action="idle"):
        num = self.add(action, *extra)
        self.until(lambda: self.status(num) == "running" and self.pane(num)["status"] == "idle", "it works")
        self.run_.set_task(num, waiting="a build", due=time.time() + 900)  # Nobody chases the fakes.
        return num

    def pane(self, num):
        return self.run_.pane(self.run_.task(num)["pane"])

    def by(self, num, *args):
        return self.cli(*args, pane=self.run_.task(num)["pane"])

    def holds(self, num):
        return [row["name"] for row in claims.rows(self.run_, True, num)]

    def prompt(self, num):
        return (self.run_.dir / "panes" / self.run_.task(num)["pane"] / "launch.sh").read_text()

    def repo(self):
        work = self.temp / "work"
        (work / "src").mkdir()
        (work / "src" / "a.py").write_text("one\n")
        for args in (("init", "-q"), ("add", "-A"), ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one")):
            subprocess.run(["git", "-C", str(work), *args], check=True, capture_output=True)
        return work

    def park(self, num, *extra):
        path = self.run_.task_dir(num) / "h.md"
        path.write_text("where it stands")
        return self.by(num, "report", "parked", "-m", "later", "--file", str(path), *extra)

    def test_the_first_gets_it_and_the_next_is_told(self):
        first, second = self.working(), self.working()
        self.assertIn("holds src", self.by(first, "claim", "src", "--why", "a new parser"))
        said = self.by(second, "claim", "src/a.py")
        self.assertIn(f"held by T{first}", said)
        self.assertIn("a new parser", said)
        self.assertEqual(self.holds(second), [])
        self.assertIn(f"T{second} wants src/a.py, held by T{first}", self.cli("board"))
        self.by(first, "release", "src", "-m", "the parser is in b.py now")
        self.until(lambda: self.holds(second) == ["src/a.py"], "it moves on")
        self.until(lambda: "the parser is in b.py now" in self.heard(self.run_.task(second)["pane"]), "the next one hears why")

    def test_all_or_nothing(self):
        first, second = self.working(), self.working()
        self.by(first, "claim", "a")
        self.by(second, "claim", "a", "b")
        self.assertEqual(self.holds(second), [])
        self.assertIn("holds b", self.by(first, "claim", "b"))  # Nobody sits on half.

    def test_queued_work_waits_without_a_pane(self):
        first = self.working("--claim", "src")
        self.assertEqual(self.holds(first), ["src"])
        second = self.add("report", "--claim", "src/a.py,docs")
        for _ in range(3):
            self.watch.tick()
        self.assertEqual(self.status(second), "queued")
        self.assertEqual(len(self.run_.panes("worker")), 1)
        self.assertIn(f"when T{first} is done with src", self.run_.owner(self.run_.task(second))[1])
        self.cli("cancel", f"T{first}")
        self.until(lambda: self.status(second) == "review", "a cancelled task lets go")
        self.assertIn("You hold src/a.py, docs", self.prompt(second))

    def test_a_claim_outlives_its_pane(self):
        num = self.working("--claim", "src/")
        name = self.run_.task(num)["pane"]
        panes.kill(self.run_.pane(name)["pane_id"])
        self.until(lambda: self.run_.task(num)["pane"] != name and self.status(num) == "running", "another worker has it")
        self.assertEqual(self.holds(num), ["src"])
        self.assertIn("You still hold src", self.prompt(num))
        self.park(num, "--until", "2h")
        self.assertEqual(self.holds(num), ["src"])

    def test_work_in_a_worktree_holds_until_it_has_landed(self):
        self.repo()
        first = self.add("report", "--worktree", "--claim", "src")
        self.until(lambda: self.status(first) == "review", "it reports")
        second = self.add("report", "--worktree", "--claim", "src/a.py")
        self.watch.tick()
        self.assertEqual(self.status(second), "queued")
        self.cli("accept", f"T{first}")
        self.watch.tick()
        self.assertEqual(self.status(second), "queued")  # Accepted, but not in the project yet.
        self.cli("merge", f"T{first}")
        self.until(lambda: self.status(second) == "review", "it has landed")

    def test_changed_files_are_not_given_back_unmerged(self):
        self.repo()
        first, second = self.working("--worktree", "--claim", "src,tests-slot"), self.working()
        (Path(self.run_.task(first)["cwd"]) / "src" / "a.py").write_text("two\n")
        self.assertIn("nobody else can see it yet", self.by(first, "release", "src"))
        self.by(second, "claim", "tests-slot", "src")
        self.assertIn("no longer holds tests-slot", self.by(first, "release", "tests-slot"))
        self.assertIn("no longer holds src", self.cli("release", "src", "--of", f"T{first}"))  # The orch may.
        self.until(lambda: "not merged yet" in self.heard(self.run_.task(second)["pane"]), "the next one is warned")

    def test_a_worker_can_leave_until_it_is_its_turn(self):
        first, second = self.working("--claim", "src"), self.working()
        self.assertIn("not waiting for a claim", self.park(second, "--until", "claim"))
        self.by(second, "claim", "src")
        self.park(second, "--until", "claim")
        self.until(lambda: len(self.run_.panes("worker")) == 1, "its pane closes")
        self.assertEqual(self.status(second), "queued")
        self.by(first, "release", "-m", "done with it")
        self.until(lambda: self.status(second) == "running", "it comes back")
        self.assertIn("was paused and is on again", self.prompt(second))
        self.assertIn("done with it", self.prompt(second))

    def test_a_worker_can_leave_with_one_claim_granted_and_one_to_come(self):
        first, second = self.working("--claim", "src"), self.working()
        self.by(second, "claim", "src")
        self.assertIn("holds docs", self.by(second, "claim", "docs/"))
        self.park(second, "--until", "claim")
        self.until(lambda: len(self.run_.panes("worker")) == 1, "its pane closes")
        self.assertEqual((self.status(second), self.holds(second)), ("queued", ["docs"]))
        self.by(first, "release", "-m", "done with it")
        self.until(lambda: self.status(second) == "running", "it comes back")
        self.assertEqual(sorted(self.holds(second)), ["docs", "src"])

    def test_waiting_in_a_circle_is_refused(self):
        first, second = self.working("--claim", "a"), self.working("--claim", "b")
        self.by(first, "claim", "b")
        self.assertIn("would never end", self.by(second, "claim", "a"))
        third = self.working("--claim", "c")
        fourth = self.add("report", "--after", f"T{third}", "--claim", "d")
        self.assertIn("neither would go on", self.cli("park", f"T{third}", "--until", f"T{fourth}"))

    def test_a_task_asked_to_park_until_another_waits_for_it_from_then_on(self):
        first, second = self.working("--claim", "x"), self.working()
        self.cli("park", f"T{first}", "--until", f"T{second}")
        self.assertIn("would never end", self.by(second, "claim", "x"))

    def test_a_park_that_was_never_carried_out_is_over_at_the_next_start(self):
        first = self.add("report", "--claim", "x")
        self.until(lambda: self.status(first) == "review", "it reports")
        second = self.working()
        self.run_.set_task(first, wake_on=second)  # Asked to park, it reported done instead.
        self.cli("revise", f"T{first}", "more")
        self.watch.tick()
        self.assertIsNone(self.run_.task(first)["wake_on"])
        self.assertEqual(self.run_.get(f"waited.{first}"), [second])

    def test_a_revise_that_would_leave_both_waiting_says_how_to_end_it(self):
        first = self.add("report", "--claim", "x/")
        self.until(lambda: self.status(first) == "review", "it reports")
        self.cli("accept", f"T{first}")
        second = self.working("--after", f"T{first}", "--claim", "x/")
        self.park(second, "--until", "30m")
        said = self.cli("revise", f"T{first}", "one more thing")
        self.assertIn(f"orch release x --of T{second}", said)
        self.cli("release", "x", "--of", f"T{second}", pane="orch-g1")
        self.until(lambda: self.status(first) != "queued", "it starts")

    def test_a_revise_says_nothing_of_a_holder_that_can_go_on(self):
        first = self.add("report", "--claim", "x")
        self.until(lambda: self.status(first) == "review", "it reports")
        self.cli("accept", f"T{first}")
        self.working("--after", f"T{first}", "--claim", "x")  # Running: it finishes and lets go.
        self.assertNotIn("orch release", self.cli("revise", f"T{first}", "one more thing"))

    def test_a_claim_that_must_go_to_another_first_says_so(self):
        first, second = self.working(), self.working()
        self.by(first, "claim", "x")
        self.by(second, "claim", "x")
        self.by(first, "release", "x")
        said = self.by(first, "claim", "x")  # Before the engine has passed it on.
        self.assertIn(f"x must go to T{second}", said)
        self.assertNotIn("held by", said)

    def test_landed_work_that_is_sent_back_asks_again(self):
        first = self.add("report", "--claim", "src")
        self.until(lambda: self.status(first) == "review", "it reports")
        self.cli("accept", f"T{first}")
        second = self.working("--claim", "src")
        self.cli("revise", f"T{first}", "one more thing")
        self.watch.tick()
        self.assertEqual((self.status(first), self.holds(first), self.holds(second)), ("queued", [], ["src"]))

    def test_the_orch_hears_of_trespass_and_of_long_waits(self):
        self.repo()
        first = self.working("--claim", "src")
        second = self.working()
        path = self.temp / "work" / "src" / "a.py"
        self.by(second, "claim", "src")
        self.run_.db.execute("UPDATE claims SET held=held-9000, asked=asked-9000")
        for _ in range(3):
            self.run_.set("patrolled", 0)
            self.watch.tick()
        told = lambda: "\n".join(row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest='orch'"))  # noqa: E731
        self.assertEqual(told().count("has waited 150 minutes for src"), 1)
        self.by(second, "report", "done", "-m", "ok", "--made", str(path))
        self.assertIn(f"src/a.py (T{first})", told())

    def test_a_lane_others_wait_for_is_the_last_to_pause(self):
        first, second = self.working("--claim", "src"), self.working()
        self.add("report", "--claim", "src")
        self.watch.now = time.time()
        needed = {lane["num"]: lane["needed"] for lane in patrol.lanes(self.watch)}
        self.assertEqual(needed, {first: True, second: False})

    def test_names_mean_the_same_in_every_checkout(self):
        work = self.repo()
        self.assertEqual(claims.tidy_name("a.py", work / "src"), "src/a.py")
        self.assertEqual(claims.tidy_name("a.py", work / "src", self.temp), "work/src/a.py")  # No Git around it.
        self.assertEqual(claims.tidy_name(str(self.temp), work), str(self.temp.resolve()))
        self.assertEqual(claims.tidy_name("./src/", work), "src")
        tree = self.temp / "tree"
        subprocess.run(["git", "-C", str(work), "worktree", "add", "-q", str(tree)], check=True, capture_output=True)
        for place in (tree / "src" / "a.py", work / "src" / "a.py"):
            self.assertEqual(claims.tidy_name(str(place), tree), "src/a.py")
        self.assertEqual(claims.tidy_name("full-tests", work), "full-tests")
        self.assertEqual([claims.overlap("src", name) for name in ("src/a.py", "src2", ".", "src")], [True, False, True, True])


class StreamTests(EngineTest):
    def windows(self):
        out = panes.tmux("list-panes", "-s", "-t", f"={self.run_.config['session']}", "-F", "#{window_name} #{pane_id}")[1]
        found = {}
        for line in out.splitlines():
            name, ident = line.rsplit(" ", 1)
            found.setdefault(name, set()).add(ident)
        return found

    def test_the_orch_window_holds_only_the_orch(self):
        num = self.add("work")
        self.until(lambda: self.status(num) == "running" and self.run_.pane("w1")["pane_id"], "it works")
        lead, worker = self.run_.pane("orch-g1")["pane_id"], self.run_.pane("w1")["pane_id"]
        stray = panes.tmux("split-window", "-d", "-t", lead, "-P", "-F", "#{pane_id}", "sleep 60")[1]
        panes.tmux("join-pane", "-d", "-s", worker, "-t", lead)
        self.assertEqual(self.windows()["orch"], {lead, worker, stray})
        self.run_.set("patrolled", 0)
        self.watch.tick()
        found = self.windows()
        self.assertEqual((found["orch"], found["workers"], found["other"]), ({lead}, {worker}, {stray}))
        self.assertEqual(panes.tidy_windows(self.run_), [])

    def test_a_build_moves_to_the_provider_with_room(self):
        self.run_.set("usage.claude", {"five_hour": {"used_percentage": 93, "resets_at": time.time() + 9000}})
        self.run_.set("usage.codex", {"five_hour": {"used_percentage": 10, "resets_at": time.time() + 9000}})
        num = self.add("report", "--or", "sol")
        fixed = self.add("report", "--or", "sol", "--effort", "high")
        self.until(lambda: self.status(num) == "review", "it is built")
        self.assertEqual((self.run_.task(num)["pool"], self.run_.task(fixed)["pool"], self.status(fixed)), ("sol", "sonnet", "queued"))

    def test_a_session_is_worth_a_short_wait_only(self):
        pools = {"sonnet": {"agent": "claude", "max": 4, "default": True}, "sol": {"agent": "codex", "max": 3, "default": True},
                 "haiku": {"agent": "claude", "max": 2}}
        task = {"pool": "sonnet", "debate": None, "model": None, "effort": None, "session": "s"}
        busy = [{"pool": "sonnet"}]
        self.assertIsNone(policy.stand_in(task, busy, pools, {"claude": 1, "codex": 2}))
        self.assertEqual(policy.stand_in(task, busy, pools, {"claude": 0, "codex": 2}), "sol")
        self.assertEqual(policy.stand_in({**task, "session": None}, busy, pools, {"claude": 1, "codex": 2}), "sol")
        self.assertIsNone(policy.stand_in({**task, "pool": "haiku"}, busy, pools, {"claude": 0, "codex": 2}))
        self.assertIsNone(policy.stand_in(task, busy, pools, {"claude": 0, "codex": 0}))

    def test_a_build_goes_to_its_check_without_the_orch(self):
        (self.run_.dir / "attack.json").write_text(json.dumps({"findings": []}))
        num = self.add("report", "--check", "opus")
        self.until(lambda: self.run_.rows("SELECT * FROM debates WHERE outcome IS NOT NULL"), "it is checked")
        self.assertEqual([task["pool"] for task in self.run_.tasks()], ["sonnet", "opus"])
        told = [row["body"] for row in self.run_.rows("SELECT body FROM messages WHERE dest='orch'")]
        self.assertFalse([body for body in told if body.startswith(f"T{num} done")])
        self.assertTrue([body for body in told if "Verdict" in body])

    def test_a_thinking_pool_needs_a_reason(self):
        brief = self.temp / "b.md"
        brief.write_text("words " * 20)
        self.assertIn("doing model", self.cli("add", "x", "--pool", "opus", "--brief", str(brief)))
        self.assertIn("queued in opus", self.cli("add", "x", "--pool", "opus", "--why", "choose a design", "--brief", str(brief)))

    def test_reviews_never_take_every_place(self):
        review, build = {"debate": 1}, {"debate": None}
        self.assertEqual(policy.keep_building([review, build], [review]), [build, review])
        self.assertEqual(policy.keep_building([review, build], [build]), [review, build])
        self.assertEqual(policy.keep_building([review, build], []), [review, build])


if __name__ == "__main__":
    unittest.main()
