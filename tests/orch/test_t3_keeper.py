"""The T3 view's keeper: the real process against a fake `t3` whose server is a folder, and what the engine does about it."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import test_engine
from test_t3 import SCRIPTS, Case, Client, said, words, write

sys.path.insert(0, str(SCRIPTS))

import capacity  # noqa: E402
import from_t3  # noqa: E402
import orch  # noqa: E402
import room  # noqa: E402
import store  # noqa: E402
import supervisor  # noqa: E402
import t3  # noqa: E402

# test_engine deletes its base class so it is not collected as a test.
EngineTest = test_engine.WorkerTests.__bases__[0]

# Threads are files. `mode`: hang, fail, refuse (sends only), made-hang (make the thread, then hang), late (hang, and make it afterwards).
FAKE = r'''
import json, os, subprocess, sys, time
from pathlib import Path
server = Path(os.environ["FAKE_T3"])
words = sys.argv[1:]
assert words[0] == "thread" and words[2] == "--json", words
verb, rest = words[1], words[3:]
with open(server / "calls", "a") as log:
    log.write(json.dumps({"words": words, "env": sorted(k for k in os.environ if k.startswith(("CORTEX_ORCH", "T3CODE")))}) + "\n")
mode = (server / "mode").read_text() if (server / "mode").exists() else ""


def hang():  # With a child that holds the pipes too.
    subprocess.run([sys.executable, "-c", "import time; time.sleep(60)", str(server)])


def fail(text):
    sys.exit(text)


def thread(ident):
    return server / "threads" / f"{ident}.json"


def put(path, data):
    path.with_suffix(".tmp").write_text(json.dumps(data))
    os.replace(path.with_suffix(".tmp"), path)


def covered(path):
    projects = (server / "projects").read_text().split("\n")
    if not any(path == one or path.startswith(one + "/") or path == "project-1" for one in projects if one):
        fail(f"No T3 Code project matches '{path}'. Pass a project id or a path inside a project.")


def make(title, message):
    ident = f"mcp:{time.time_ns()}"
    put(thread(ident), {"threadId": ident, "projectId": "project-1", "title": title, "settled": False, "messages": [message]})
    return ident


if mode == "hang":
    hang()
if mode == "fail":
    fail("No running T3 Code server uses /nowhere. Start T3 Code, then retry.")
if verb == "list":
    covered(rest[rest.index("--project") + 1])
    rows = [json.loads(path.read_text()) for path in sorted((server / "threads").glob("*.json"))]
    print(json.dumps([{k: v for k, v in row.items() if k != "messages"} if isinstance(row, dict) else row for row in rows]))
elif verb == "start":
    flags = dict(zip(rest[:-2:2], rest[1:-2:2]))
    covered(rest[-2])
    if mode == "late":  # Out of the caller's reach, as T3's own server is.
        subprocess.Popen([sys.executable, "-c", "import json,sys,time,pathlib; time.sleep(1.4); pathlib.Path(sys.argv[1]).write_text(sys.argv[2])",
                          str(thread("mcp:late")), json.dumps({"threadId": "mcp:late", "projectId": "project-1", "title": flags["--title"],
                                                               "settled": False, "messages": [rest[-1]]})],
                         start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (server / "mode").write_text("")
        hang()
    assert flags["--model"] == "pane", flags
    ident = make(flags["--title"], rest[-1])
    with open(server / "providers", "a") as log:
        log.write(flags["--provider"] + "\n")
    if mode == "made-hang":
        (server / "mode").write_text("")
        hang()
    print(json.dumps({"threadId": ident, "projectId": "project-1", "runId": "r"}))
elif verb == "send":
    ident, message = rest
    if mode == "refuse":
        fail("The thread is busy.")
    if not thread(ident).exists():
        fail("The thread was not found.")
    row = json.loads(thread(ident).read_text())
    row.update(settled=False, messages=[*row["messages"], message])
    put(thread(ident), row)
    print(json.dumps({"runId": "r"}))
elif verb == "settle":
    ident, = rest
    if mode == "no-settle":
        fail("Unknown subcommand 'settle' for 't3 thread'")
    put(thread(ident), {**json.loads(thread(ident).read_text()), "settled": True})
    print(json.dumps({"threadId": ident}))
'''
OURS = {"driver": "acpRegistry", "enabled": True,
        "config": {"source": "local", "commandPath": "/opt/bin/cortex", "commandArgs": ["orch", "t3-agent"]}}
QUICK = {"CORTEX_ORCH_T3_EVERY": "0.05", "CORTEX_ORCH_T3_CALL": "1", "CORTEX_ORCH_T3_GAP": "1.5", "CORTEX_ORCH_T3_END": "6",
         "CORTEX_ORCH_T3_SETTLING": "0.3", "CORTEX_ORCH_T3_ABSENT": "0.4"}


def fake_t3(temp: Path, project: Path) -> tuple[Path, dict]:
    """A `t3` alone in its folder, its server, and settings with our provider. Returns the folder for PATH and the environment."""
    bin_dir, server, base = temp / "bin", temp / "server", temp / "t3home"
    for folder in (bin_dir, server / "threads", base / "userdata"):
        folder.mkdir(parents=True, exist_ok=True)
    (bin_dir / "t3").write_text(f"#!{sys.executable}\n{FAKE}")
    (bin_dir / "t3").chmod(0o755)
    (server / "projects").write_text(f"{project}\n")
    settings(base, {"panos": OURS})
    return bin_dir, {"FAKE_T3": str(server), "T3CODE_HOME": str(base), **QUICK}


def settings(base: Path, instances: dict) -> None:
    (base / "userdata" / "settings.json").write_text(json.dumps({"providerInstances": instances}))


def until(case, ready, what, seconds=10):
    end = time.monotonic() + seconds
    while not ready():
        case.assertLess(time.monotonic(), end, f"never: {what}")
        time.sleep(0.03)


def running(mark: str) -> list[int]:
    """Processes with this in their command line."""
    found = []
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if mark.encode() in path.read_bytes() and path.parent.name != str(os.getpid()):
                found.append(int(path.parent.name))
        except OSError:
            pass
    return found


def keepers(folder) -> list[int]:
    return running(f"keep\0{folder}\0")


def kill_all(mark: str) -> None:
    for pid in running(mark):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


class Fake:
    """What a test sees of the fake server and of what the keeper wrote."""

    def threads(self) -> dict[str, dict]:
        return {row["title"]: row for path in (self.server / "threads").glob("*.json") for row in [json.loads(path.read_text())]}

    def thread(self, lane="lead") -> dict:
        ident = self.record(lane).get("id")
        path = self.server / "threads" / f"{ident}.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def sends(self, lane="lead") -> int:
        return sum(call["words"][3] == self.record(lane).get("id") for call in self.calls("send"))

    def change(self, lane, **values) -> None:
        path = self.server / "threads" / f"{self.record(lane)['id']}.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), **values}))

    def calls(self, verb=None) -> list[dict]:
        path = self.server / "calls"
        text = path.read_text() if path.exists() else ""
        rows = [json.loads(line) for line in text.splitlines(True) if line.endswith("\n")]  # The last may be half written.
        return [row for row in rows if verb in (None, row["words"][1])]

    def mode(self, text) -> None:
        (self.server / "mode").write_text(text)

    def record(self, lane="lead") -> dict:
        return t3.read_json(str(self.dir / "t3" / "threads.json")).get("lanes", {}).get(lane, {})

    def status(self) -> str:
        path = self.dir / "t3" / "status"
        return path.read_text() if path.exists() else ""


class KeeperCase(Fake, Case):
    def setUp(self):
        super().setUp()
        self.project = self.temp / "project"
        self.project.mkdir()
        bin_dir, env = fake_t3(self.temp, self.project)
        self.server, self.base = self.temp / "server", self.temp / "t3home"
        self.env.update(env, PATH=str(bin_dir))  # Nothing else: the machine's own `t3` cannot be reached.
        (self.dir / "run.json").write_text(json.dumps({"cwd": str(self.project), "t3": "auto", "path": str(bin_dir)}))
        write(self.lead, said(words("hello")))
        self.addCleanup(kill_all, str(self.temp))

    def worker(self, num=1, name="w1", status="busy", task="running", title="Build the thing"):
        path = self.temp / f"{name}.jsonl"
        write(path, said(words("working")))
        self.pane(name, task=num, status=status, transcript=str(path), started=time.time())
        self.task(num, title=title, status=task, pane=name)
        return path

    def keeper(self, **env) -> subprocess.Popen:
        proc = subprocess.Popen([sys.executable, str(SCRIPTS / "orch.py"), "_t3", str(self.dir)], env={**self.env, **env},
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd=str(self.temp))
        self.addCleanup(self.stop_keeper, proc)
        return proc

    def stop_keeper(self, proc):
        if proc.poll() is None:
            proc.kill()
        errors = proc.communicate()[1].decode()
        self.assertNotIn("Traceback", errors)

    def agent(self, lane="lead", turn=False, read=True):
        """What the agent writes: it has taken the message up, read all there is, and its turn is open or over."""
        found = t3.lanes(str(self.dir))[lane]
        cursors = {path: [os.path.getsize(path)] * 2 for _, path in found["trail"]} if read else {}
        t3.save(str(self.dir), lane, {"session": "s", "sessions": ["s"], "open": turn, "pid": os.getpid(), "seen": time.time(),
                                      "transcript": found["transcript"], "cursors": cursors})

    def made(self, *lanes):
        until(self, lambda: all(self.record(lane).get("id") for lane in lanes), f"threads for {lanes}")

    def looks(self, seconds=0.8):
        """Time for many looks."""
        time.sleep(seconds)


class Threads(KeeperCase):
    def test_every_lane_gets_one_thread_with_the_line_that_binds_it(self):
        self.worker()
        self.keeper(CORTEX_ORCH_PANE="w9", CORTEX_ORCH_RUN=str(self.dir))
        self.made("lead", "T1")
        self.looks()
        for call in self.calls():
            self.assertFalse({"CORTEX_ORCH_PANE", "CORTEX_ORCH_RUN"} & set(call["env"]), "not a pane's to T3")
        name = self.dir.name
        self.assertEqual({f"lead · {name}", f"w1 · Build the thing · {name}"}, set(self.threads()))
        self.assertEqual([self.line("T1")], self.thread("T1")["messages"])
        self.assertEqual(2, len(self.calls("start")))
        self.assertEqual("panos\npanos\n", (self.server / "providers").read_text())
        self.assertEqual(str(self.project), self.calls("start")[0]["words"][-2])
        self.assertEqual("on\n", self.status())
        with patch.dict(os.environ, {"CORTEX_ORCH_HOME": self.env["CORTEX_ORCH_HOME"]}):
            found = from_t3.read(self.record()["id"])
            self.assertEqual((name, "project-1", str(self.project)), (found["run"], found["project"], found["cwd"]))
            self.assertIsNone(from_t3.read(self.record("T1")["id"]), "a worker's thread starts nothing and steers nothing")

    def test_a_start_that_times_out_after_t3_made_the_thread_is_looked_up_not_repeated(self):
        self.mode("made-hang")
        self.keeper()
        self.made("lead")
        self.looks(3)
        self.assertEqual(1, len(self.calls("start")))
        self.assertEqual(1, len(self.threads()))
        self.assertEqual([], running(str(self.server)), "what a hanging `t3` started ends with it")

    def test_a_thread_that_t3_makes_after_the_call_was_given_up_is_not_made_twice(self):
        self.mode("late")
        self.keeper()
        self.made("lead")
        self.assertEqual("mcp:late", self.record()["id"])
        self.assertEqual(1, len(self.calls("start")))

    def test_a_keeper_killed_between_the_call_and_the_record_leaves_one_thread(self):
        self.mode("made-hang")
        first = self.keeper(CORTEX_ORCH_T3_CALL="30")
        until(self, self.threads, "T3 has the thread")
        first.kill()
        first.wait()
        self.assertNotIn("id", self.record())
        [made] = self.threads().values()
        self.assertEqual([self.line()], made["messages"], "the key was on record before the start")
        self.assertRegex(self.record()["key"], r"^[0-9a-f]{32}$")
        kill_all(str(self.server))
        self.keeper()
        self.made("lead")
        self.looks()
        self.assertEqual(1, len(self.calls("start")))
        self.assertEqual(1, len(self.threads()))

    def foreign(self, ident, title):
        row = {"threadId": ident, "projectId": "project-1", "title": title, "settled": False, "messages": []}
        (self.server / "threads" / f"{ident}.json").write_text(json.dumps(row))

    def test_a_thread_somebody_else_gave_the_title_is_never_taken(self):
        title = f"lead · {self.dir.name}"
        self.foreign("foreign", title)
        self.keeper()
        self.made("lead")
        self.assertNotEqual("foreign", self.record()["id"])
        self.assertEqual(1, len(self.calls("start")))
        self.assertEqual([], self.calls("send"))

    def test_an_unanswered_start_does_not_take_an_older_thread_of_the_title_nor_one_of_two_new_ones(self):
        title = f"lead · {self.dir.name}"
        self.foreign("older", title)
        self.mode("made-hang")
        first = self.keeper(CORTEX_ORCH_T3_CALL="30")
        until(self, lambda: len(list((self.server / "threads").glob("*.json"))) == 2, "T3 has the thread")
        first.kill()
        first.wait()
        kill_all(str(self.server))
        self.foreign("twin", title)
        self.keeper()
        until(self, lambda: "2 new threads have its title" in self.status(), "noted")
        self.looks(2)
        self.assertNotIn("id", self.record())
        self.assertEqual(1, len(self.calls("start")))
        (self.server / "threads" / "twin.json").unlink()
        self.made("lead")
        self.assertNotIn(self.record()["id"], ("older", "twin"))

    def test_a_lane_done_while_its_title_has_twins_is_not_left_open(self):
        self.worker(status="idle", task="accepted")
        (self.dir / "t3").mkdir()
        title = f"w1 · Build the thing · {self.dir.name}"
        self.foreign("one", title)
        self.foreign("two", title)
        (self.dir / "t3" / "threads.json").write_text(json.dumps({"lanes": {"T1": {"title": title, "asked": 0, "starts": 1, "before": []}}}))
        self.keeper()
        until(self, lambda: self.record() and not self.record("T1"), "the record is dropped")
        self.assertEqual([], [call for call in self.calls("start") if "w1 · " in " ".join(call["words"])])

    # 13
    def test_a_lane_whose_call_fails_does_not_stop_the_others_and_is_not_hammered(self):
        self.worker()
        self.worker(2, "w2", title="Second")
        (self.temp / "bin" / "t3").write_text(f"#!{sys.executable}\n" + FAKE.replace(
            'assert flags["--model"] == "pane", flags', 'if flags["--title"].startswith("w1 "):\n        fail("Not this one.")'))
        proc = self.keeper(CORTEX_ORCH_T3_EVERY="0.2", CORTEX_ORCH_T3_GAP="30", CORTEX_ORCH_T3_CALL="3")
        self.made("lead", "T2")
        until(self, lambda: "T1: `t3 thread start` failed: Not this one." in self.status(), "noted")
        self.looks(2)
        self.assertIsNone(proc.poll())
        self.assertLessEqual(len([call for call in self.calls("start") if "w1 · " in " ".join(call["words"])]), 3)
        self.assertIn("Not this one", self.status(), "said as long as it holds")

    def test_of_two_keepers_started_at_once_one_stays(self):
        self.worker()
        both = [self.keeper(), self.keeper()]
        self.made("lead", "T1")
        until(self, lambda: [proc.poll() for proc in both].count(None) == 1, "one of them left")
        self.looks()
        self.assertEqual(2, len(self.calls("start")))

    def test_an_archived_or_deleted_thread_is_not_made_again(self):
        self.keeper()
        self.made("lead")
        self.agent()
        (self.server / "threads" / f"{self.record()['id']}.json").unlink()
        self.set_pane("orch-g1", status="busy")
        until(self, lambda: self.record().get("gone"), "noted as gone")
        self.looks(2)
        self.assertEqual(1, len(self.calls("start")))
        self.assertEqual([], self.calls("send"))
        self.assertIn("lead: thread archived or deleted in T3, left alone", self.status())
        self.assertEqual(1, (self.dir / "log.md").read_text().count("left alone"))

    def test_one_list_without_a_thread_or_a_list_with_a_bad_row_does_not_make_it_gone(self):
        self.keeper(CORTEX_ORCH_T3_ABSENT="60")
        self.made("lead")
        self.agent()
        path = self.server / "threads" / f"{self.record()['id']}.json"
        row = path.read_text()
        for bad in ({"title": "no id"}, "text"):
            path.write_text(json.dumps(bad))
            self.set_pane("orch-g1", status="busy")
            until(self, lambda: "printed no list of threads" in self.status(), "a failed read")
            self.assertNotIn("missing", self.record())
            path.write_text(row)
            until(self, lambda: "printed no list" not in self.status(), "read again")
        self.agent(turn=True)
        path.unlink()
        sent = len(self.calls("send"))
        self.agent()
        until(self, lambda: self.record().get("missing", [0, 0])[1] >= 3, "several lists without it")
        self.assertNotIn("gone", self.record(), "not for a minute yet")
        self.assertEqual(sent, len(self.calls("send")))
        path.write_text(row)
        until(self, lambda: len(self.calls("send")) > sent, "it is back and hears of the work")
        self.assertNotIn("missing", self.record())
        self.assertEqual(1, len(self.calls("start")))

    def test_a_new_lead_and_a_new_pane_keep_the_thread_and_its_title(self):
        self.worker()
        self.keeper()
        self.made("lead", "T1")
        before = self.record(), self.record("T1")
        for lane in ("lead", "T1"):
            self.agent(lane)
        second = self.temp / "g2.jsonl"
        write(second, said(words("I lead now")))
        self.pane("orch-g2", role="orch", status="busy", transcript=str(second), started=time.time())
        self.db("orch", "orch-g2")
        self.set_pane("w1", status="dead")
        self.worker(name="w2")
        until(self, lambda: len(self.calls("send")) == 2, "both threads hear of it")
        self.assertEqual({before[0]["id"], before[1]["id"]}, {call["words"][3] for call in self.calls("send")})
        self.assertEqual(before[1]["title"], self.record("T1")["title"])
        self.assertEqual(2, len(self.calls("start")))

    def test_a_task_revised_after_its_thread_was_settled_works_in_the_same_one(self):
        self.worker(status="idle", task="running")
        self.keeper()
        self.made("T1")
        self.agent("T1")
        self.task(1, status="accepted", pane="w1")
        self.change("T1", settled=True)
        until(self, lambda: self.record("T1").get("settled"), "settled")
        ident = self.record("T1")["id"]
        self.worker(name="w2")
        until(self, lambda: len(self.thread("T1")["messages"]) == 2, "it works again")
        self.assertEqual((ident, None), (self.record("T1")["id"], self.record("T1").get("settled")))
        self.assertEqual(1, len([call for call in self.calls("start") if "w1 · " in " ".join(call["words"])]))


class Working(KeeperCase):
    def test_a_working_pane_with_no_turn_gets_a_message_and_no_pile(self):
        self.keeper()
        self.made("lead")
        self.agent()
        self.set_pane("orch-g1", status="busy")
        until(self, lambda: self.calls("send"), "the message")
        self.looks(1)
        self.assertEqual(1, len(self.calls("send")), "not again while it is not taken up")
        until(self, lambda: len(self.calls("send")) == 2, "again after the gap")
        self.assertEqual(self.line(), self.thread()["messages"][-1])
        until(self, lambda: "not taken up" in self.status(), "said so")
        self.assertIn("CORTEX_ORCH_HOME", self.status())
        self.agent(turn=True)  # Taken up, and the turn is open.
        until(self, lambda: self.status() == "on\n", "no longer said")
        count = len(self.calls("send"))
        self.looks(2)
        self.assertEqual(count, len(self.calls("send")), "a followed pane gets nothing")

    def test_a_pane_that_worked_between_two_looks_gets_its_turn_and_a_quiet_one_none(self):
        self.keeper()
        self.made("lead")
        self.agent()
        self.looks(2)
        self.assertEqual([], self.calls("send"))
        write(self.lead, said(words("done in a blink")))
        until(self, lambda: self.calls("send"), "its turn")
        self.agent()
        self.looks(2)
        self.assertEqual(1, len(self.calls("send")))

    def test_a_message_that_t3_refused_goes_again_and_one_to_a_quiet_pane_that_arrived_does_not(self):
        self.keeper(CORTEX_ORCH_T3_GAP="0.4")
        self.made("lead")
        self.agent()
        self.mode("refuse")
        write(self.lead, said(words("more, while T3 refuses")))
        until(self, lambda: self.sends(), "a send was tried")
        self.mode("")
        until(self, lambda: len(self.thread()["messages"]) == 2, "it went after all")
        self.agent(read=False)  # Taken up, though not all of it is read.
        self.looks(2)
        self.assertEqual(2, len(self.thread()["messages"]), "a quiet pane gets no second one once it is taken up")

    def test_a_message_never_taken_up_goes_again_to_a_quiet_pane(self):
        self.keeper(CORTEX_ORCH_T3_GAP="0.4")
        self.made("lead")
        self.agent()
        write(self.lead, said(words("unread")))
        until(self, lambda: self.sends() >= 2, "sent again, though nothing more was written")

    def test_the_real_agent_takes_the_keepers_lines_and_settles_the_thread(self):
        self.worker(status="idle", task="accepted")
        self.task(2, title="Second", status="running", pane="w2")
        path = self.temp / "w2.jsonl"
        write(path, said(words("second's words")))
        self.pane("w2", task=2, status="idle", transcript=str(path), started=time.time())
        self.mode("no-settle")
        self.keeper()
        self.made("T2")
        self.assertEqual({}, self.record("T1"), "done before it ever had a thread")
        client = Client(self)
        session = client.new()
        _, text = client.turn(session, self.thread("T2")["messages"][-1])
        self.assertIn("second's words", text)
        self.task(2, title="Second", status="accepted", pane="w2")
        until(self, lambda: len(self.thread("T2")["messages"]) == 2, "one more message")
        _, text = client.turn(session, self.thread("T2")["messages"][-1])
        self.assertIn("Done: T2 is accepted", text)
        rename, settled = self.calls_of_bridge()  # Renamed once, though two turns have been open.
        self.assertEqual(("t3_thread_update", "rename"), (rename["name"], rename["arguments"]["action"]))
        self.assertRegex(rename["arguments"]["title"], r"^T2 · Second")
        self.assertEqual({"name": "t3_thread_organize", "arguments": {"action": "settle"}}, settled)
        self.change("T2", settled=True)
        until(self, lambda: self.record("T2").get("settled"), "seen to be settled")

    def calls_of_bridge(self):
        return Case.calls(self)


class Settled(KeeperCase):
    def test_a_done_lane_gets_one_more_message_and_is_checked(self):
        self.worker(status="idle")
        self.mode("no-settle")
        self.keeper()
        self.made("T1")
        self.agent("T1", turn=True)
        self.task(1, status="accepted", pane="w1")
        self.looks()
        self.assertEqual(0, self.sends("T1"), "its open turn settles by itself")
        self.agent("T1")
        until(self, lambda: self.sends("T1"), "one more message")
        self.agent("T1")
        self.change("T1", settled=True)
        until(self, lambda: self.record("T1").get("settled"), "seen")
        self.looks(2)
        self.assertEqual(1, self.sends("T1"))

    def test_a_thread_settled_by_its_own_turn_gets_no_message(self):
        self.worker(status="idle")
        self.keeper()
        self.made("T1")
        self.agent("T1", turn=True)
        self.task(1, status="cancelled", pane="w1")
        self.agent("T1")
        self.change("T1", settled=True)
        until(self, lambda: self.record("T1").get("settled"), "seen")
        self.assertEqual(0, self.sends("T1"))

    def test_a_turn_after_it_was_settled_is_settled_again(self):
        self.worker(status="idle")
        self.mode("no-settle")
        self.keeper(CORTEX_ORCH_T3_END="60")
        self.made("T1")
        self.agent("T1", turn=True)
        self.task(1, status="accepted", pane="w1")
        self.agent("T1")
        self.change("T1", settled=True)
        until(self, lambda: self.record("T1").get("settled"), "seen")
        first = self.record("T1")["settled"]
        self.change("T1", settled=False)  # Somebody typed, and cancelled the turn that would have settled it.
        self.agent("T1")
        until(self, lambda: self.sends("T1"), "another turn")
        self.assertFalse(t3.closed(str(self.dir), "T1", self.record("T1")))
        self.agent("T1")
        self.change("T1", settled=True)
        until(self, lambda: self.record("T1").get("settled", 0) > first, "settled again")
        self.looks(2)
        self.assertEqual(1, self.sends("T1"))

    def test_a_thread_that_will_not_settle_is_given_up_after_a_few_tries(self):
        self.worker(status="idle")
        self.mode("no-settle")
        self.keeper(CORTEX_ORCH_T3_GAP="0.2", CORTEX_ORCH_T3_SETTLING="0.05")
        self.made("T1")
        self.agent("T1")
        self.task(1, status="accepted", pane="w1")

        def takes_each():
            if len(self.thread("T1")["messages"]) > 1 + self.taken:
                self.taken += 1
                self.agent("T1")
            return self.record("T1").get("gave_up")

        self.taken = 0
        until(self, takes_each, "given up", 20)
        self.looks(2)
        self.assertEqual(t3.TRIES, self.sends("T1"))
        self.assertIn("T1: thread could not be settled", self.status())


    def reviewed(self, **env):
        """A worker that has reported: its pane is closed and the lead has not accepted yet."""
        path = self.worker(status="idle")
        self.keeper(**env)
        self.made("T1")
        self.agent("T1", turn=True)
        self.set_pane("w1", status="reaped")
        self.task(1, status="review", pane="w1")
        return path

    def test_a_reported_worker_is_settled_without_a_message_and_revised_uses_the_same_thread(self):
        self.reviewed()
        ident = self.record("T1")["id"]
        self.looks()
        self.assertEqual([], self.calls("settle"), "not while its turn is open")
        self.agent("T1")
        until(self, lambda: self.record("T1").get("settled"), "settled")
        self.looks(2)
        self.assertEqual([["thread", "settle", "--json", ident]], [call["words"] for call in self.calls("settle")])
        self.assertTrue(self.thread("T1")["settled"])
        self.assertEqual(0, self.sends("T1"))
        self.worker(name="w2")
        until(self, lambda: self.sends("T1"), "it works again")
        self.assertEqual((ident, None), (self.record("T1")["id"], self.record("T1").get("settled")))

    def test_something_unread_gets_its_turn_and_is_not_settled_from_outside(self):
        path = self.reviewed()
        self.agent("T1")
        write(path, said(words("the last words"), words("and more of them")))
        until(self, lambda: self.sends("T1"), "its turn")
        self.assertEqual([], self.calls("settle"))

    def test_where_t3_cannot_settle_the_agent_is_asked_as_before(self):
        self.mode("no-settle")
        self.reviewed()
        self.agent("T1")
        until(self, lambda: self.sends("T1"), "one more message")
        self.assertEqual(1, len(self.calls("settle")))

    def test_the_users_own_thread_is_neither_made_nor_settled_and_is_closed_once_it_said_done(self):
        (self.dir / "t3").mkdir()
        row = {"threadId": "mine", "projectId": "project-1", "title": "What the user wrote", "settled": False, "messages": []}
        (self.server / "threads" / "mine.json").write_text(json.dumps(row))
        record = {"id": "mine", "key": "0" * 32, "sent": 0, "own": True, "title": ""}
        (self.dir / "t3" / "threads.json").write_text(json.dumps({"project": "project-1", "lanes": {"lead": record}}))
        proc = self.keeper(CORTEX_ORCH_T3_END="60")
        self.set_pane("orch-g1", status="busy")
        until(self, lambda: self.sends(), "fed as any lead's thread")
        self.assertEqual(self.line(), self.thread()["messages"][-1])
        self.agent()
        self.change("lead", settled=True)  # Even so, only "Done" counts.
        self.set_pane("orch-g1", status="idle")
        self.db("status", "finished")
        sent = self.sends()
        until(self, lambda: self.sends() > sent, "a turn in which to say Done")
        self.assertFalse(t3.closed(str(self.dir), "lead", self.record()))
        self.assertIsNone(proc.poll())
        self.agent()
        t3.save(str(self.dir), "lead", {**t3.lane_state(str(self.dir), "lead"), "settle": "own"})
        self.assertEqual(0, proc.wait(timeout=8))
        self.assertTrue(t3.closed(str(self.dir), "lead", self.record()))
        self.assertEqual([], self.calls("start"))
        self.assertEqual([], self.calls("settle"))
        self.assertNotIn("settled", self.record())


class Ending(KeeperCase):
    def test_it_ends_once_the_run_is_over_and_all_is_settled(self):
        for status in ("finished", "stopped"):
            with self.subTest(status):
                self.db("status", "active")
                if self.record():
                    self.change("lead", settled=False)
                proc = self.keeper(CORTEX_ORCH_T3_END="60")  # So that only settling can end it here.
                until(self, lambda: self.record().get("id") and not self.record().get("settled"), "the lane works")
                self.agent()
                self.db("status", status)
                self.looks()
                self.assertIsNone(proc.poll(), "a thread is still to be settled")
                self.change("lead", settled=True)
                self.assertEqual(0, proc.wait(timeout=8))
                self.assertTrue(self.record()["settled"])

    def test_it_gives_up_some_time_after_the_end(self):
        proc = self.keeper(CORTEX_ORCH_T3_END="1", CORTEX_ORCH_T3_GAP="30")
        self.made("lead")
        self.db("status", "finished")
        self.assertEqual(0, proc.wait(timeout=8))
        self.assertFalse(t3.closed(str(self.dir), "lead", self.record()))

    def test_a_run_folder_that_is_gone_ends_it_and_is_not_made_again(self):
        proc = self.keeper()
        self.made("lead")
        shutil.rmtree(self.dir)
        self.assertEqual(0, proc.wait(timeout=8))
        self.assertFalse(self.dir.exists())


class Unable(KeeperCase):
    def ends_with(self, reason):
        proc = self.keeper()
        self.assertEqual(0, proc.wait(timeout=10))
        self.assertIn(reason, self.status())
        self.assertTrue(self.status().startswith("off: "), self.status())
        self.assertTrue((self.dir / "t3" / "later").exists())
        self.assertEqual({}, self.threads())
        self.assertEqual(0, self.keeper().wait(timeout=10))
        self.assertEqual(1, (self.dir / "log.md").read_text().count(reason), "said once")

    def test_no_t3_on_the_runs_path(self):
        (self.temp / "bin" / "t3").unlink()
        self.ends_with("`t3` is not on the run's PATH")

    def test_no_provider_of_ours_that_is_enabled(self):
        other = {"driver": "codex", "enabled": True, "config": {"commandArgs": ["acp"]}}
        settings(self.base, {"codex": other, "panos": {**OURS, "enabled": False}})
        self.ends_with("no enabled provider")
        self.assertEqual([], self.calls())

    def test_a_server_that_does_not_answer(self):
        self.mode("fail")
        self.ends_with("No running T3 Code server")

    def test_a_server_that_hangs(self):
        self.mode("hang")
        self.ends_with("did not answer in 1s")

    def test_no_project_covers_the_runs_folder(self):
        (self.server / "projects").write_text("/somewhere/else\n")
        self.ends_with("No T3 Code project matches")

    def test_an_outage_of_a_keeper_that_worked_is_waited_out(self):
        proc = self.keeper(CORTEX_ORCH_T3_GAP="0.3")
        self.made("lead")
        self.agent()
        self.mode("fail")
        self.set_pane("orch-g1", status="busy")
        self.worker()
        count = len(self.calls("list"))
        until(self, lambda: len(self.calls("list")) >= count + 7, "more looks than it used to take to give up", 20)
        self.assertIsNone(proc.poll())
        self.assertIn("No running T3 Code server", self.status())
        self.assertFalse((self.dir / "t3" / "later").exists())
        self.mode("")
        self.made("T1")
        until(self, lambda: self.status() == "on\n", "on again")

    def test_an_outage_past_the_end_is_left_to_boot(self):
        proc = self.keeper(CORTEX_ORCH_T3_GAP="0.3", CORTEX_ORCH_T3_END="1")
        self.made("lead")
        self.mode("fail")
        self.db("status", "finished")
        self.assertEqual(0, proc.wait(timeout=10))
        self.assertFalse((self.dir / "t3" / "later").exists())


class Stray(KeeperCase):
    def test_a_command_with_too_much_output_is_stopped(self):
        script = self.temp / "bin" / "t3"
        for fd in (1, 2):
            script.write_text(f"#!{sys.executable}\nimport os, time\n"
                              f"for _ in range(256): os.write({fd}, b'x' * 65536)\n"
                              "time.sleep(30)\n")
            with patch.dict(os.environ, {"PATH": str(script.parent)}), patch.object(t3, "CALL", 1):
                self.assertEqual((-1, "", "t3 printed too much output"), t3.ask_t3("thread", "list"))

    def test_a_call_ends_near_its_limit_when_something_outside_its_group_holds_the_pipes(self):
        stray = f"import time; time.sleep(8)  # {self.temp}"
        (self.temp / "bin" / "t3").write_text(f"#!{sys.executable}\nimport subprocess, sys, time\n"
                                              f"subprocess.Popen([sys.executable, '-c', {stray!r}], start_new_session=True)\n"
                                              "time.sleep(30)\n")
        with patch.dict(os.environ, {"PATH": str(self.temp / "bin")}), patch.object(t3, "CALL", 0.5):
            began = time.monotonic()
            self.assertEqual(-1, t3.ask_t3("thread", "list")[0])
        self.assertLess(time.monotonic() - began, 4)


class Waking(KeeperCase):
    """What the engine, boot and the watcher call."""

    def setUp(self):
        super().setUp()
        patcher = patch.dict(os.environ, {**self.env, "PATH": os.environ["PATH"], "CORTEX_ORCH_PANE": "w1",
                                          "CORTEX_ORCH_RUN": str(self.dir)}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = json.loads((self.dir / "run.json").read_text())

    def test_nothing_at_all_happens_when_the_view_is_off_or_unknown(self):
        for config in ({**self.config, "t3": "off"}, {key: value for key, value in self.config.items() if key != "t3"}):
            t3.wake(self.dir, config)
        self.assertFalse((self.dir / "t3").exists())
        self.assertEqual([], keepers(self.dir))

    def test_one_keeper_is_started_without_the_panes_marks(self):
        t3.wake(self.dir, self.config)
        self.made("lead")
        with patch.object(subprocess, "Popen") as started:
            t3.wake(self.dir, self.config)
        self.assertEqual(0, started.call_count, "the one that is there holds the lock")
        self.assertEqual(1, len(keepers(self.dir)))
        self.assertEqual({}, capacity.left_behind(str(self.dir), {"w1"}), "not something a worker left behind")
        for call in self.calls():  # Neither in its calls, and T3's folder reaches them.
            self.assertTrue({"CORTEX_ORCH_HOME", "T3CODE_HOME"} <= set(call["env"]), call["env"])
            self.assertFalse({"CORTEX_ORCH_PANE", "CORTEX_ORCH_RUN"} & set(call["env"]), call["env"])
        self.assertEqual(os.getsid(keepers(self.dir)[0]), keepers(self.dir)[0], "on its own, so a killed tmux session spares it")

    def test_after_it_found_no_way_it_is_only_tried_again_later(self):
        self.mode("fail")
        t3.wake(self.dir, self.config)
        until(self, lambda: (self.dir / "t3" / "later").exists() and not keepers(self.dir), "it left")
        count = len(self.calls())
        t3.wake(self.dir, self.config)
        self.looks()
        self.assertEqual(count, len(self.calls()))
        past = time.time() - t3.LATER - 1
        os.utime(self.dir / "t3" / "later", (past, past))
        self.mode("")
        t3.wake(self.dir, self.config)
        self.made("lead")
        self.assertFalse((self.dir / "t3" / "later").exists())

    def test_a_start_that_cannot_be_made_is_noted_and_raises_nothing(self):
        with patch.object(subprocess, "Popen", side_effect=OSError("no more processes")):
            t3.wake(self.dir, self.config)
            t3.wake(self.dir, self.config)
        self.assertEqual(1, (self.dir / "log.md").read_text().count("no more processes"))
        t3.wake(self.temp / "gone", self.config)
        self.assertFalse((self.temp / "gone").exists())

    def test_ended_runs_with_open_threads_get_a_keeper_again(self):
        (self.dir / "t3").mkdir()
        records = self.dir / "t3" / "threads.json"
        open_one = json.dumps({"lanes": {"lead": {"title": f"lead · {self.dir.name}", "id": "mcp:1"}}})
        records.write_text(open_one)
        with patch.object(t3, "wake") as woken:
            t3.wake_ended()
            self.assertEqual(0, woken.call_count, "its own supervisor looks after an active run")
            self.db("status", "stopped")
            records.write_text(json.dumps({"lanes": {"lead": {"id": "mcp:1", "settled": True}}}))
            t3.wake_ended()
            self.assertEqual(0, woken.call_count, "nothing left to settle")
            records.write_text(open_one)
            old = time.time() - t3.OLDEST - 60
            os.utime(self.dir / "run.json", (old, old))
            t3.wake_ended()
            self.assertEqual(0, woken.call_count, "too old")
            os.utime(self.dir / "run.json")
            t3.wake_ended()
            self.assertEqual([str(self.dir)], [call.args[0] for call in woken.call_args_list])

    def test_only_boot_tries_again_soon_after_a_keeper_found_no_way(self):
        (self.dir / "t3").mkdir()
        (self.dir / "t3" / "threads.json").write_text(json.dumps({"lanes": {"lead": {"title": "x", "id": "mcp:1"}}}))
        (self.dir / "t3" / "later").write_text("")
        self.db("status", "finished")
        with patch.object(subprocess, "Popen") as started:
            self.assertEqual([], t3.wake_ended())
            self.assertEqual(0, started.call_count)
            self.assertEqual([self.dir.name], t3.wake_ended(boot=True))
            self.assertEqual(1, started.call_count)

    def test_boot_starts_a_stopped_run_with_a_need_and_no_threads(self):
        self.db("status", "stopped")
        self.db("needs", {"engine": t3.CUT_OFF + " within an hour."})
        with patch.object(t3, "wake", return_value=True) as wake:
            self.assertEqual([self.dir.name], t3.wake_ended(boot=True))
            wake.assert_called_once_with(str(self.dir), self.config, anyway=True)


class Robustness(KeeperCase):
    def test_an_output_exit_code_counts_only_in_a_standalone_object(self):
        for output, status in (
            ('Exit code: 0\nOutput:\n{"exit_code": 1}', "completed"),
            ('{"result": {"exit_code": 1}}', "completed"),
            ('{"exit_code": 1}\nmore output', "completed"),
            ('{"exit_code" : -2}', "failed"),
            ('{"exit_code": 0}', "completed"),
            ('Exit code: 2\nOutput:\n{}', "failed"),
        ):
            with self.subTest(output=output):
                self.assertEqual(status, t3.update("result", "x", (output, None))["status"])

    def test_decide_uses_the_runs_saved_environment(self):
        path = self.dir / "run.json"
        with patch.dict(os.environ, {"TMUX": "pane", "TMUX_TMPDIR": "/server", "CORTEX_ORCH_TMUX_SOCKET": "foreign",
                                     "CORTEX_ORCH_AGENT_CMD": "server-only"}), patch.object(subprocess, "Popen") as start:
            t3.start_decide(str(self.dir), "Q1", "Red", subprocess.DEVNULL)
            old = start.call_args.kwargs["env"]
            self.assertEqual("foreign", old["CORTEX_ORCH_TMUX_SOCKET"])
            self.assertNotIn("TMUX_TMPDIR", old)
            config = json.loads(path.read_text())
            config["launch_env"] = {"TMUX_TMPDIR": str(self.temp), "CORTEX_ORCH_TMUX_SOCKET": "run-socket"}
            path.write_text(json.dumps(config))
            t3.start_decide(str(self.dir), "Q1", "Red", subprocess.DEVNULL)
            env = start.call_args.kwargs["env"]
            self.assertEqual(str(self.temp), env.get("TMUX_TMPDIR"))
            self.assertEqual("run-socket", env.get("CORTEX_ORCH_TMUX_SOCKET"))
            self.assertNotIn("CORTEX_ORCH_AGENT_CMD", env)
            self.assertNotIn("TMUX", env)
            self.assertEqual(config["path"], env["PATH"])

    def test_settle_does_not_launch_a_different_mcp_server(self):
        with patch.object(t3, "Bridge") as bridge:
            self.assertEqual("T3 gave no MCP server", t3.settle([{"name": "other-t3-tools", "command": "other"}]))
            bridge.assert_not_called()
            own = {"name": "t3-code", "command": "fake"}
            bridge.return_value.call.return_value = {}
            self.assertIsNone(t3.settle([{"name": "other", "command": "other"}, own]))
            bridge.assert_called_once_with(own)

    def test_an_old_turn_cannot_overwrite_the_current_session(self):
        view = t3.View(str(self.dir))
        with patch.object(t3, "send"):
            a = t3.Turn(None, "a", 1, view, "lead", [])
            b = t3.Turn(None, "b", 2, view, "lead", [])
            current = t3.lane_state(view.dir, "lead")
            a.end("cancelled")
            self.assertEqual(current, t3.lane_state(view.dir, "lead"))
            b.end("cancelled")
            current = t3.lane_state(view.dir, "lead")
            self.assertFalse(current["open"])
            a.save()
            self.assertEqual(current, t3.lane_state(view.dir, "lead"))

    def test_a_stale_card_gets_one_cleanup_turn_without_a_need(self):
        folder = str(self.dir)
        keeper = t3.Keeper(folder)
        lane = keeper.view.lanes()["lead"]
        self.agent()
        state = t3.lane_state(folder, "lead")
        t3.save(folder, "lead", {**state, "card": "Old question"})
        record = {"id": "thread-1", "sent": time.time() - 100}
        keeper.records["lead"] = record
        with patch.object(keeper, "there", return_value=True), patch.object(t3, "call") as call:
            keeper.feed("lead", lane, record)
            self.assertEqual(1, call.call_count)
            self.assertEqual("send", call.call_args.args[0])
            record["sent"] -= 90  # Advance past the gap without advancing the agent that never took up the message.
            t3.save(folder, "lead", {**state, "card": "Old question", "seen": record["sent"] - 1})
            keeper.feed("lead", lane, record)
            self.assertEqual(1, call.call_count)


class Engine(Fake, EngineTest):
    def test_start_closes_its_database_even_when_tmux_fails(self):
        opened = []

        def keep(path):
            run = store.Run(path)
            opened.append(run)
            self.addCleanup(run.db.close)
            return run

        with patch.object(orch, "Run", side_effect=keep), \
                patch.object(orch.panes, "tmux", return_value=(False, "no session")):
            said = self.cli("start", "a second goal", "--orch", self.orch_pool)
        self.assertIn("tmux could not start", said)
        [run] = opened
        with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed database"):
            run.get("status")

    def test_reopening_a_session_replaces_the_environment_used_by_decide(self):
        saved = {"CORTEX_ORCH_TMUX_SOCKET": "new-socket", "TMUX_TMPDIR": str(self.temp)}
        with patch.dict(os.environ, saved):
            del os.environ["CORTEX_ORCH_AGENT_CMD"]
            with patch.object(orch.panes, "session_exists", return_value=False), \
                    patch.object(orch.panes, "tmux", return_value=(True, "")):
                orch.resume(self.run_)
        with patch.object(orch.panes, "tmux", return_value=(False, "no session")), \
                self.assertRaisesRegex(orch.Refused, "tmux could not start"):
            orch.open_session(self.run_)
        with patch.object(subprocess, "Popen") as start:
            t3.start_decide(str(self.dir), "Q1", "Red", subprocess.DEVNULL)
        env = start.call_args.kwargs["env"]
        self.assertEqual(saved, {name: env[name] for name in t3.LAUNCH_ENV if name in env})

    def test_run_records_the_environment_used_by_decide(self):
        saved = self.run_.get("launch_env", {})
        for name in ("CORTEX_ORCH_TMUX_SOCKET", "TMUX_TMPDIR", "CORTEX_ORCH_AGENT_CMD"):
            self.assertEqual(os.environ.get(name), saved.get(name), name)

    def test_an_explicit_stop_clears_the_engine_need(self):
        self.run_.set("status", "stopped")
        self.run_.need("engine", t3.CUT_OFF + " within an hour.")
        self.assertTrue(t3.View(str(self.run_.dir)).due())
        self.cli("stop", self.run_.name)
        self.assertEqual(0, self.code)
        self.assertNotIn("engine", self.run_.get("needs"))
        self.assertEqual([], t3.View(str(self.run_.dir)).due())

    def setUp(self):
        super().setUp()
        bin_dir, env = fake_t3(self.temp, self.temp / "work")
        self.server, self.dir = self.temp / "server", self.run_.dir
        patcher = patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run_.config.update(t3="auto", path=str(bin_dir))

    def one_pass(self):
        self.watch.viewed = 0
        before = time.monotonic()
        self.watch.tick()
        return time.monotonic() - before

    def state(self):  # Not the panes: the fake orch takes turns of its own.
        return (self.run_.get("status"), self.run_.rows("SELECT * FROM tasks"),
                self.run_.rows("SELECT * FROM events WHERE kind='error'"), self.run_.get("needs", {}))

    def test_a_hanging_failing_or_missing_t3_neither_delays_a_pass_nor_changes_the_run(self):
        before = self.state()
        for mode in ("hang", "fail", "missing"):
            with self.subTest(mode):
                if mode == "missing":
                    (self.temp / "bin" / "t3").unlink()
                else:
                    self.mode(mode)
                until(self, lambda: not keepers(self.dir), "the last keeper left")
                for name in ("later", "status"):  # Only now: a keeper on its way out still writes them.
                    (self.dir / "t3" / name).unlink(missing_ok=True)
                with patch.dict(os.environ, {"CORTEX_ORCH_T3_CALL": "4"}):  # A pass alone can take a second on a busy machine.
                    self.assertLess(self.one_pass(), 3, "a pass must not wait for `t3`, whose calls hang for four seconds here")
                until(self, lambda: self.status().startswith("off: "), "the keeper says why")
                self.assertEqual(before, self.state())

    def test_the_pass_starts_a_keeper_once_a_minute_which_outlives_the_runs_session(self):
        with patch.object(t3, "wake", wraps=t3.wake) as woken:
            self.watch.viewed = 0
            self.watch.tick()
            self.watch.tick()
        self.assertEqual(1, woken.call_count)
        self.made()
        self.cli("stop")
        time.sleep(0.5)
        self.assertEqual(1, len(keepers(self.dir)))

    def made(self):
        until(self, lambda: self.record().get("id"), "the lead's thread")

    def test_a_finished_run_still_wakes_the_keeper(self):
        self.run_.set("status", "finished")
        self.watch.viewed = 0
        with patch.object(supervisor, "CLOSE_AFTER", 0), patch.object(supervisor, "TICK", 0.05), \
                patch.object(supervisor.panes, "set_up"), patch.object(supervisor.panes, "watched", lambda _run: False), \
                patch.object(t3, "wake") as woken:
            self.watch.loop()
        self.assertEqual(1, woken.call_count)

    def test_boot_wakes_keepers_of_ended_runs_also_when_no_run_is_active(self):
        self.cli("stop")
        with patch.object(t3, "wake_ended", return_value=[]) as woken:
            said = self.cli("boot")
        self.assertIn("No open runs", said)
        self.assertEqual(1, woken.call_count)
        with patch.object(t3, "wake_ended", return_value=["job-1"]) as woken:
            said = self.cli("boot")
        self.assertEqual("Started the T3 view of job-1 again.", said.strip())
        self.assertEqual({"boot": True}, woken.call_args.kwargs)

    def test_the_watcher_wakes_them_too(self):
        self.cli("stop")
        with patch.object(t3, "wake_ended") as woken:
            self.cli("_watch")
        self.assertEqual(1, woken.call_count)

    def test_t3codes_folder_reaches_the_supervisor(self):
        with patch.object(orch, "supervise_command", self.real_command):
            self.assertIn(f"T3CODE_HOME={self.temp / 't3home'}", orch.supervise_command(self.run_))

    def test_the_memory_check_counts_the_agent_t3_will_start(self):
        self.run_.config["memory"].update(reserve_mb=0, pane_mb=100, t3_mb=40)
        memory = (1000 * capacity.MB, 2000 * capacity.MB)
        with patch.object(capacity, "memory", lambda: memory), patch.object(capacity, "tree_bytes", lambda pids: {pid: 0 for pid in pids}):
            self.watch.measured = 0
            self.watch.now = time.time() + 100  # No pane counts as just started.
            self.watch.measure()
            self.assertEqual(100 * capacity.MB, self.run_.get("capacity")["each"], "no thread yet: the view is not known to be on")
            (self.dir / "t3").mkdir(exist_ok=True)
            (self.dir / "t3" / "threads.json").write_text("{}")
            self.watch.measured = 0
            self.watch.measure()
            self.assertEqual(140 * capacity.MB, self.run_.get("capacity")["each"])
            # One pane just started (the orch), so another has that much less to set aside.
            pane = {"name": "w9", "task": 1}
            self.assertIn("860 MB can be given", room.ask(self.run_, pane, 861, "a build", 60))


Engine.real_command = staticmethod(orch.supervise_command)

if __name__ == "__main__":
    unittest.main()
