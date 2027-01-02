"""One ending for a lost worker: what a task becomes, and that a supervisor dying while it decides loses nothing."""

import json
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_inputs  # noqa: I001  (puts the scripts on the path)
import claims
import lessons
import orch
import panes
import patrol
import supervisor
from store import Run

WHYS = ("crashed", "silent", "late", "cut off", "stopped", "gone")
PARKS = ("no", "until a task", "until a time")
RETRY = 7200


class TableTests(unittest.TestCase):
    """`lost_worker` alone, on rows made by hand."""

    def run_with(self, parked="no", kind="work", session="from-pane", retry=None, status="dead"):
        folder = Path(tempfile.mkdtemp(prefix="orch-endings-"))
        self.addCleanup(shutil.rmtree, folder, True)
        (folder / "run.json").write_text(json.dumps({}))
        run = Run(folder)
        self.addCleanup(run.db.close)
        needed = run.add_task("needed", "brief", "sonnet", str(folder))
        num = run.add_task("lost", "brief", "sonnet", str(folder), kind=kind)
        now = time.time()
        park = {"no": {}, "until a task": {"wake_on": needed}, "until a time": {"wake": now + 600}}[parked]
        run.set_task(num, status="running", pane="w1", session="from-task", session_tokens=7, waiting="a build",
                     due=now + 300, **({"parking": now, **park} if park else {}))
        run.db.execute("INSERT INTO panes (name,pane_id,role,agent,task,status,detail,session,tokens,retry_at,started,seen) "
                       "VALUES ('w1','','worker','claude',?,?,'rate_limit',?,99,?,?,?)",
                       (num, status, session, retry and now + retry, now, now))
        return run, num, needed, now

    def ending(self, why, **case):
        mail = case.pop("mail", False)
        run, num, needed, now = self.run_with(**case)
        if mail:
            run.send(f"T{num}", "user", "one more thing")
        supervisor.lost_worker(run, num, "w1", why, now, "it broke")
        return run, run.task(num), needed, now

    def test_why_by_parked_by_mail_by_kind(self):
        silent = {("work", False): "review", ("work", True): "queued",
                  ("attack", False): "queued", ("attack", True): "queued"}  # Never a review without a verdict.
        ends = {  # why: not parked, parked until a task, parked until a time
            "crashed": ("queued", "parked", "queued"),
            "silent": (silent, "parked", silent),
            "late": ("parked", "parked", "parked"),
            "cut off": ("retry", "parked", "retry"),
            "stopped": ("queued", "parked", "queued"),
            "gone": ("queued", "parked", "queued"),
        }
        for why in WHYS:
            for parked, end in zip(PARKS, ends[why]):
                for mail in (False, True):
                    for kind in ("work", "attack"):
                        with self.subTest(why=why, parked=parked, mail=mail, kind=kind):
                            run, task, needed, now = self.ending(why, parked=parked, kind=kind, mail=mail,
                                                                 retry=RETRY if why == "cut off" else None)
                            expect = end[kind, mail] if end is silent else end
                            crashed = why == "crashed" or end is silent and kind == "attack" and not mail
                            self.assertEqual(task["status"], "parked" if expect == "retry" else expect)
                            self.assertEqual(task["crashes"], int(crashed))
                            self.assertEqual((task["session"], task["session_tokens"]), ("from-pane", 99))
                            self.assertIsNone(task["waiting"])
                            self.assertEqual(run.unread(f"T{task['num']}"), int(mail))
                            if task["status"] != "parked":
                                continue
                            self.assertIsNone(task["parking"])
                            if parked == "until a task":
                                self.assertEqual((task["wake_on"], task["wake"]), (needed, None))
                            elif expect == "retry":
                                self.assertAlmostEqual(task["wake"], now + RETRY, delta=1)
                            elif parked == "until a time":
                                self.assertAlmostEqual(task["wake"], now + 600, delta=1)

    def test_a_pane_without_a_session_leaves_the_task_its_own(self):
        for why in WHYS:
            with self.subTest(why=why):
                _run, task, _needed, _now = self.ending(why, session=None)
                self.assertEqual((task["session"], task["session_tokens"]), ("from-task", 7))

    def test_a_reaped_pane_without_a_session_leaves_the_task_its_own(self):
        run, num, _needed, _now = self.run_with(session=None, status="idle")
        run.set_task(num, status="review")
        watch = supervisor.Supervisor(run)
        watch.now = time.time()
        watch.reap()
        task = run.task(num)
        self.assertEqual((task["session"], task["session_tokens"]), ("from-task", 7))

    def test_a_met_prerequisite_does_not_cut_a_retry_time_short(self):
        run, num, needed, now = self.run_with(retry=RETRY)
        run.set_task(needed, status="accepted")
        run.set_task(num, parking=now, wake_on=needed)
        watch = supervisor.Supervisor(run)
        watch.now = now
        supervisor.lost_worker(run, num, "w1", "cut off", now)
        watch.wake_parked()
        task = run.task(num)
        self.assertEqual((task["status"], task["wake_on"]), ("parked", needed))  # Its worktree check hangs on it.
        watch.now = now + RETRY + 1
        watch.wake_parked()
        self.assertEqual(run.task(num)["status"], "queued")

    def test_mail_read_and_not_finished_goes_to_the_next_worker(self):
        for why in WHYS:
            with self.subTest(why=why):
                run, num, _needed, now = self.run_with()
                run.send(f"T{num}", "user", "use blue")
                run.db.execute("UPDATE messages SET delivered=1")
                supervisor.lost_worker(run, num, "w1", why, now)
                self.assertEqual(run.unread(f"T{num}"), 1)
                self.assertNotEqual(run.task(num)["status"], "review")

    def test_the_last_crash_gives_up_even_when_parked(self):
        run, num, _needed, now = self.run_with(parked="until a task")
        run.set_task(num, crashes=supervisor.MAX_CRASHES - 1)
        supervisor.lost_worker(run, num, "w1", "crashed", now, "it broke")
        self.assertEqual((run.task(num)["status"], run.task(num)["session"]), ("failed", "from-pane"))

    def test_only_the_tasks_running_worker_can_end_it(self):
        for change in ({"status": "cancelled"}, {"status": "review"}, {"pane": "w9"}):
            with self.subTest(change=change):
                run, num, _needed, now = self.run_with()
                run.set_task(num, **change)
                before = run.task(num)
                supervisor.lost_worker(run, num, "w1", "crashed", now)
                self.assertEqual(run.task(num), before)

    def test_it_joins_the_callers_transaction(self):
        run, num, _needed, now = self.run_with()
        with self.assertRaises(KeyboardInterrupt), run.tx():
            supervisor.lost_worker(run, num, "w1", "crashed", now)
            raise KeyboardInterrupt
        self.assertEqual((run.task(num)["status"], run.task(num)["crashes"]), ("running", 0))

    def test_a_retry_time_outlasts_a_wait_for_room(self):
        run, num, _needed, now = self.run_with(retry=RETRY)
        run.set_task(num, parking=now, wake_room=now)
        supervisor.lost_worker(run, num, "w1", "cut off", now)
        task = run.task(num)
        self.assertEqual((task["status"], task["wake_room"]), ("parked", None))
        self.assertAlmostEqual(task["wake"], now + RETRY, delta=1)

    def test_a_closed_panes_retry_time_is_kept_by_whoever_finds_it(self):
        for why, status, expect in (("gone", "reaped", "parked"), ("stopped", "reaped", "parked"),
                                    ("stopped", "stalled", "queued")):  # A resume is the user saying go.
            with self.subTest(why=why, status=status):
                _run, task, _needed, _now = self.ending(why, retry=RETRY, status=status)
                self.assertEqual(task["status"], expect)


class Killed(BaseException):
    """The supervisor process dies here."""


def die(*_args, **_kwargs):
    raise Killed


class GapTests(test_inputs.InputTests):
    """For every caller: the supervisor dies after the pane is closed and before its task is settled.

    "half" is a death between killing the pane and writing that down, "closed" one after. The next supervisor
    notices the first as a dead pane and the second in its sweep.
    """

    def dies(self, action, point):
        close = self.watch.close

        def half(pane, _status):
            panes.kill(pane["pane_id"])
            raise Killed

        def closed(pane, status):
            close(pane, status)
            raise Killed

        with patch.object(self.watch, "close", half if point == "half" else closed), self.assertRaises(Killed):
            action()

    def next_supervisor(self, num, point):
        self.assertEqual(self.status(num), "running")
        self.watch = supervisor.Supervisor(self.run_)
        self.watch.now = time.time()
        if point == "half":
            self.watch.notice_dead(panes.pane_states(self.run_))
        else:
            self.watch.now += patrol.LEFT_BEHIND + 5
            patrol.sweep(self.watch)
        return self.run_.task(num)

    def with_session(self, pane):
        self.run_.set_pane(pane, session="the-session", tokens=1234)

    def kept(self, task, status, crashes=0):
        self.assertEqual((task["status"], task["crashes"], task["session"], task["session_tokens"]),
                         (status, crashes, "the-session", 1234), supervisor.board(self.run_))

    def gap(self, make, check):
        """Run one caller's case at both points, each in a run of its own."""
        for number, point in enumerate(("half", "closed")):
            if number:
                self.doCleanups()
                self.setUp()
            with self.subTest(point=point):
                num, action = make()
                self.dies(action, point)
                check(self.next_supervisor(num, point), point)

    def stalled(self, exit_by, park):
        def make():
            needed, num, _tree, pane = self.stall(exit_by, park)
            self.with_session(pane)
            self.needed = needed
            if exit_by == "dialog":  # Its retry time has come, which is when the dialog is found.
                self.run_.set_pane(pane, retry_at=time.time() - 1)

            def recover():
                with patch.object(panes, "ring", return_value="dialog"):
                    self.watch.recover_stalled()

            self.watch.now = time.time()
            return num, recover
        return make

    def test_a_long_limit(self):
        def check(task, _point):
            self.kept(task, "parked")
            self.assertGreater(task["wake"], time.time() + 3600)

        self.gap(self.stalled("long", park=False), check)

    def test_a_long_limit_with_a_park(self):  # probe_gap.py: it restarted without its session, its prerequisite in review.
        def check(task, _point):
            self.kept(task, "parked")
            self.assertEqual((task["wake_on"], task["wake"]), (self.needed, None))
            self.watch.wake_parked()
            self.watch.dispatch()
            self.assertEqual(self.status(task["num"]), "parked")

        self.gap(self.stalled("long", park=True), check)

    def test_a_dialog(self):
        self.gap(self.stalled("dialog", park=False), lambda task, _point: self.kept(task, "queued"))

    def test_a_sign_out(self):
        def make():
            _needed, num, _tree, pane = self.idle_worker(False)
            self.with_session(pane)
            orch.on_stop_failure(self.run_, self.run_.pane(pane), {"error": "authentication_failed"})
            self.watch.now = time.time()
            return num, self.watch.sign_ins

        self.gap(make, lambda task, _point: self.kept(task, "queued"))

    def silent(self, kind):
        def make():
            _needed, num, _tree, pane = self.idle_worker(False)
            self.with_session(pane)
            self.run_.set_task(num, kind=kind)
            self.run_.set_pane(pane, nags=supervisor.MAX_NAGS, seen=time.time() - 60)
            self.watch.now = time.time()
            return num, lambda: supervisor.Supervisor.chase_reports(self.watch)
        return make

    def silently(self, task, point):
        # Half way, the pane looks like any that exited, so it counts. Nothing is lost by that, and no verdict is made up.
        self.kept(task, "queued", crashes=int(point == "half"))

    def test_a_silent_worker(self):
        self.gap(self.silent("work"), self.silently)

    def test_a_silent_check(self):
        self.gap(self.silent("attack"), self.silently)

    def test_a_missed_handoff(self):
        def make():
            _needed, num, _tree, pane = self.idle_worker(False)
            self.cli("park", f"T{num}", "--until", "1h")
            self.with_session(pane)
            self.wake_at = self.run_.task(num)["wake"]
            self.run_.set_task(num, due=time.time() - 1)
            self.watch.now = time.time()
            return num, self.watch.keep_contracts

        def check(task, _point):
            self.kept(task, "parked")
            self.assertEqual(task["wake"], self.wake_at)

        self.gap(make, check)

    def test_a_hung_worker(self):
        def make():
            _needed, num, _tree, pane = self.idle_worker(False)
            self.with_session(pane)
            self.watch.now = time.time()
            def hung():
                with patch.object(panes, "composer", return_value=""):  # A prompt box, so no dialog is assumed.
                    patrol.act(self.watch, self.run_.pane(pane), False, "hung", 9999, True)

            return num, hung

        # It did hang, so the half-way death may count it.
        self.gap(make, lambda task, point: self.kept(task, "queued", crashes=int(point == "half")))

    def test_a_worker_that_exited(self):
        _needed, num, _tree, pane = self.idle_worker(False)
        self.with_session(pane)
        panes.kill(self.run_.pane(pane)["pane_id"])
        with patch.object(supervisor, "lost_worker", die), self.assertRaises(Killed):
            self.watch.tick()
        self.kept(self.next_supervisor(num, "closed"), "queued")

    def test_a_launch_that_failed(self):
        with patch.object(panes, "place", side_effect=RuntimeError("no room")), patch.object(self.watch, "requeue", die):
            num = self.add("idle")
            with self.assertRaises(Killed):
                self.watch.tick()
        task = self.next_supervisor(num, "closed")
        self.assertEqual((task["status"], task["crashes"]), ("queued", 0))

    def test_a_stop_after_a_limit_took_the_pane(self):
        num, action = self.stalled("long", park=False)()
        self.dies(action, "closed")
        self.cli("stop")
        self.cli("resume")
        self.kept(self.run_.task(num), "parked")

    def test_a_stop_cut_off_part_way_settles_nothing_and_can_be_repeated(self):
        _needed, num, _tree, pane = self.idle_worker(False)
        self.with_session(pane)
        other = self.add("idle")
        self.until(lambda: self.status(other) == "running", "a second worker")
        ending, seen = supervisor.lost_worker, []

        def second_dies(*args):
            if seen:
                raise Killed
            seen.append(ending(*args))

        with patch.object(supervisor, "lost_worker", second_dies), self.assertRaises(Killed):
            orch.shelve(self.run_)
        self.assertEqual([self.status(num), self.status(other)], ["running", "running"])
        orch.shelve(self.run_)
        self.kept(self.run_.task(num), "queued")


REPORT = "done\n\n## Worth remembering\n\n- the lock is in store.py\n\n## Continue from here\n\nnext\n"


class LostReportTests(test_inputs.InputTests):
    def working(self):
        num = self.add("work")
        self.until(lambda: self.heard("w1").endswith("\n\n"), "w1 is in its turn")  # Its prompt hook has run.
        return num

    def test_a_report_never_filed_is_kept_and_named_to_the_next_worker(self):
        num = self.working()
        path = self.temp / "report.md"
        path.write_text(REPORT)
        # The report is written and the engine dies before it is filed.
        with patch.object(lessons, "copy", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.cli("report", "done", "-m", "all good", "--file", str(path), pane="w1")
        self.run_.set_pane("w1", session=None)
        panes.kill(self.run_.pane("w1")["pane_id"])
        self.until(lambda: "prompt:" in self.heard("w2"), "w2 starts")
        self.assertEqual([item["text"] for item in lessons.every(self.run_)], ["- the lock is in store.py"])
        kept = list(self.run_.task_dir(num).glob("report-unfiled-*.md"))
        self.assertEqual([one.read_text() for one in kept], [REPORT])
        self.assertIn(str(kept[0]), self.heard("w2"))
        self.cli("report", "done", "-m", "second attempt", pane="w2")
        self.assertEqual(kept[0].read_text(), REPORT)

    def test_a_filed_report_is_not_called_unfiled(self):
        num = self.working()
        self.cli("report", "done", "-m", "all good", pane="w1")
        supervisor.keep_unfiled(self.run_, num)
        self.assertEqual(list(self.run_.task_dir(num).glob("report-unfiled-*.md")), [])

    def test_a_filed_report_keeps_the_tasks_session(self):
        num = self.working()
        self.run_.set_task(num, session="from-task", session_tokens=7)
        self.run_.set_pane("w1", session=None)
        self.cli("report", "done", "-m", "all good", pane="w1")
        task = self.run_.task(num)
        self.assertEqual((task["session"], task["session_tokens"]), ("from-task", 7))

    def chosen(self, *extra):
        """A queued task, as `dispatch` holds it when it goes to start it."""
        self.run_.set("paused", True)
        self.add("report")
        num = self.add("idle", "--claim", "parser.py", *extra)
        return num, self.run_.task(num), self.run_.config["pools"]["sonnet"]

    def held(self, num):
        return [row["name"] for row in claims.rows(self.run_, True, num)]

    def test_a_park_acknowledged_before_the_start_holds(self):
        num, row, pool = self.chosen()
        self.cli("park", f"T{num}", "--until", "T1")
        with patch.object(panes, "launch") as launch:
            self.watch.start(row, pool)
        self.assertEqual((self.status(num), launch.called, self.held(num)), ("parked", False, []))

    def test_a_park_while_the_worktree_is_made_leaves_none_behind(self):
        num, row, pool = self.chosen("--worktree")
        make = self.watch.worktree

        def made_then_parked(task):
            path = make(task)
            self.cli("park", f"T{num}", "--until", "T1")
            return path

        with patch.object(self.watch, "worktree", made_then_parked), patch.object(panes, "launch") as launch:
            self.watch.start(row, pool)
        task = self.run_.task(num)
        self.assertEqual((task["status"], launch.called, self.held(num), task["cwd"]), ("parked", False, [], row["cwd"]))
        self.assertFalse((self.run_.dir / "worktrees" / f"T{num}").exists())
        self.assertIsNone(self.run_.get(f"base.{num}"))
        self.assertEqual(self.git("branch", "--list", "orch/*"), "")
        self.run_.set_task(num, status="queued")  # It can be started again as if nothing had happened.
        with patch.object(panes, "launch") as launch:
            self.watch.start(self.run_.task(num), pool)
        self.assertEqual((self.status(num), launch.called, self.held(num)), ("running", True, ["parser.py"]))


for _name in dir(test_inputs.InputTests):
    if _name.startswith("test_") and _name not in LostReportTests.__dict__:
        setattr(LostReportTests, _name, None)


for _name in dir(test_inputs.InputTests):  # Its helpers are wanted here, its tests are not.
    if _name.startswith("test_") and _name not in GapTests.__dict__:
        setattr(GapTests, _name, None)


if __name__ == "__main__":
    unittest.main()
