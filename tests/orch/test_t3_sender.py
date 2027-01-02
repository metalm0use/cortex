"""Who sent a T3 message: only T3's stored record says, and whatever cannot be read is not the user's.

T3 is a stand-in: a small HTTP endpoint and a bridge script. The message records, pages and queue have the shapes
seen on T3 Code 0.1.18.
"""

from __future__ import annotations

import json
import sqlite3
import contextlib
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[2] / "skills" / "harness" / "panoptes" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import t3  # noqa: E402
import t3_sender  # noqa: E402
from t3_sender import ANSWER, CARD, LONG, OTHER, OURS, USER, WAITED, Line, Unread, classify  # noqa: E402

TOKEN = "Bearer " + "t3mcp_" + "madeUp0123456789abcdef"
THREAD = "13f63a07-6467-4efb-b0b5-842dd016aacc"
KEY = "0123456789abcdef" * 2
SENT, LATER = "2026-12-28T23:47:50.809Z", "2026-12-28T23:47:57.000Z"  # When a run is asked for, and seconds on.


def database(home, rows: list, thread: str = THREAD) -> None:
    """As much of T3's database as is read: each (message id, what T3 calls its arrival)."""
    folder = os.path.join(home, "userdata")
    os.makedirs(folder, exist_ok=True)
    with contextlib.closing(sqlite3.connect(os.path.join(folder, "statev2.sqlite"))) as found, found:
        found.execute("CREATE TABLE IF NOT EXISTS orchestration_v2_projection_turn_items "
                      "(thread_id TEXT, type TEXT, payload_json TEXT)")
        found.executemany("INSERT INTO orchestration_v2_projection_turn_items VALUES (?, 'user_message', ?)",
                          [(thread, json.dumps({"messageId": ident, "inputIntent": intent})) for ident, intent in rows])


def run_id(number: int) -> str:
    return f"run:thread:{THREAD}:ordinal:{number}"


def message(position: int, text: str, run: int = 1, ident: str | None = None, by: str = "user", source: str = "web",
            **more) -> dict:
    ident = ident or f"m{position:04d}-15bb-4fcc-9823-a864a56b109e"
    return {"position": position, "itemId": f"turn-item:message:{ident}", "runId": run_id(run), "messageId": ident,
            "createdBy": by, "creationSource": source, "type": "user_message", "text": text,
            "updatedAt": SENT, **more}


class Fake:
    """T3's tools: what `call` returns for a tool, from the items and queue a test sets."""

    def __init__(self):
        self.items, self.active, self.queue, self.cut, self.page = [], run_id(1), [], 20_000, 50
        self.calls, self.override, self.gone = [], None, set()
        self.asked = {}  # run id -> when it was asked for, where that is not `SENT`

    def call(self, tool: str, args: dict) -> dict:
        self.calls.append((tool, args))
        if self.override:
            found = self.override(tool, args)
            if found is not None:
                return found
        if tool == "t3_thread_list":
            return {"currentThreadId": THREAD, "threads": []}
        if tool == "t3_queue" and args["action"] == "read":
            if args["queuedRunId"] in self.gone:
                raise t3_sender.Refused("it left the queue")
            run, text = next(one for one in self.queue if one[0] == args["queuedRunId"])
            return {"queuedRunId": run, "text": text[:16_000], "truncated": len(text) > 16_000}
        if tool == "t3_queue":
            start = args.get("cursor", 0)
            end = start + min(args.get("limit", 20), self.page)
            return {"items": [{"queuedRunId": run, "text": text[:1000], "truncated": len(text) > 1000}
                              for run, text in self.queue[start:end]],
                    "nextCursor": end if end < len(self.queue) else None}
        if "itemId" in args:
            item = next(one for one in self.items if one["itemId"] == args["itemId"])
            return {"items": [self.shown(item, args.get("textOffset", 0))], "hasMore": False}
        # As on T3 0.1.18: the newest page unless a position is given, and its `hasMore` is only about newer ones.
        after, before = args.get("afterPosition"), args.get("beforePosition")
        found = [one for one in self.items if (after is None or one["position"] > after)
                 and (before is None or one["position"] < before)]
        size = min(args.get("limit", 50), self.page)
        part = found[-size:] if after is None else found[:size]
        out = {"thread": {"threadId": THREAD, "activeRunId": self.active}, "items": [self.shown(one) for one in part],
               "hasMore": bool(found) and self.items[-1]["position"] > part[-1]["position"],
               "nextPosition": part[-1]["position"] if part else None}
        runs = sorted({one["runId"] for one in self.items if one.get("runId")},
                      key=lambda run: int(run.rsplit(":", 1)[1]), reverse=True)[:args.get("runLimit", 0)]
        out["recentRuns"] = [{"runId": run, "requestedAt": self.asked.get(run, SENT)} for run in runs]
        if part and part[0]["position"] > self.items[0]["position"]:
            out["earlierPosition"] = part[0]["position"]
        return out

    def shown(self, item: dict, offset: int = 0) -> dict:
        text = item.get("text", "")
        out = {**item, "text": text[offset:offset + self.cut]}
        if offset + self.cut < len(text):
            out.update(textTruncated=True, nextTextOffset=offset + self.cut)
        return out


class Endpoint:
    """The fake over HTTP, as MCP's streamable transport has it."""

    def __init__(self, fake: Fake):
        self.fake, self.seen, self.mode = fake, [], "json"
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.seen.append((self.path, dict(self.headers), body))
                if outer.mode == "redirect":
                    self.send_response(307)
                    self.send_header("Location", outer.elsewhere)
                    self.end_headers()
                    return
                if "id" not in body:
                    self.send_response(202)
                    self.end_headers()
                    return
                result = {}
                if body["method"] == "tools/call":
                    found = fake.call(body["params"]["name"], body["params"]["arguments"])
                    result = {"isError": outer.mode == "refuse", "structuredContent": found,
                              "content": [{"type": "text", "text": TOKEN}]}
                data = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
                self.send_response(200)
                self.send_header("Mcp-Session-Id", "s1")
                if outer.mode == "slow":
                    self.end_headers()
                    for _ in range(100):
                        try:
                            self.wfile.write(b" ")
                            self.wfile.flush()
                        except OSError:
                            return
                        time.sleep(0.05)
                elif outer.mode == "stream":  # Which stays open after the answer.
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b'event: message\r\ndata: {"jsonrpc":"2.0","method":"notifications/progress"}\r\n\r\n')
                    self.wfile.write(b"data: " + data + b"\r\n\r\n")
                    self.wfile.flush()
                    time.sleep(1)
                else:
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}/mcp"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def entry(url: str, auth: str = TOKEN, **more) -> list:
    return [{"name": "t3-code", "env": [{"name": "T3_ACP_MCP_ENDPOINT", "value": url},
                                        {"name": "T3_ACP_MCP_AUTHORIZATION", "value": auth}], **more}]


BRIDGE = """
import json, os, sys
for line in sys.stdin:
    message = json.loads(line)
    if "id" in message:
        found = {"currentThreadId": "from-the-bridge"}
        result = {"structuredContent": found} if message["method"] == "tools/call" else {}
        print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""


class Case(unittest.TestCase):
    def setUp(self):
        for name, value in (("LIMIT", 2.0), ("PROOF", 0.6)):
            patcher = patch.object(t3, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.fake = Fake()

    def endpoint(self) -> Endpoint:
        made = Endpoint(self.fake)
        self.addCleanup(made.close)
        return made


class LineTest(Case):
    def test_only_a_loopback_address(self):
        for url in ("http://127.0.0.1:3773/mcp", "http://localhost:3773/mcp", "http://LocalHost/mcp"):
            self.assertIsNotNone(t3_sender.loopback(url), url)
        for url in ("http://127.0.0.1.evil/mcp", "http://localhost.evil:80/mcp", "http://localhost@evil/mcp",
                    "http://evil@127.0.0.1/mcp", "https://127.0.0.1/mcp", "http://127.0.0.1:x/mcp",
                    "http://127.0.0.1:0/", "http://[::1]/mcp", "http://10.0.0.1/mcp", "http://127.0.0.1\\@evil/",
                    "http://127.0.0.1 .evil/", "http://127.0.0.1\n/", "", None, 5):
            self.assertIsNone(t3_sender.loopback(url), url)

    def test_posts_with_the_token_and_the_session(self):
        endpoint = self.endpoint()
        with patch.dict(os.environ, {"http_proxy": "http://10.255.255.1:9", "HTTP_PROXY": "http://10.255.255.1:9",
                                     "no_proxy": ""}):
            line = Line(entry(endpoint.url))
            self.assertEqual(t3_sender.me(line), THREAD)
            t3_sender.me(line)
        methods = [body["method"] for _, _, body in endpoint.seen]
        self.assertEqual(methods, ["initialize", "notifications/initialized", "tools/call", "tools/call"])
        headers = endpoint.seen[-1][1]
        self.assertEqual((headers["Authorization"], headers["Mcp-Session-Id"]), (TOKEN, "s1"))

    def test_an_event_stream_that_stays_open(self):
        endpoint = self.endpoint()
        endpoint.mode = "stream"
        start = time.monotonic()
        self.assertEqual(Line(entry(endpoint.url)).call("t3_thread_list", {})["currentThreadId"], THREAD)
        self.assertLess(time.monotonic() - start, 1)

    def failed(self, line: Line) -> str:
        with self.assertRaises(Unread) as caught:
            line.call("t3_thread_list", {})
        self.assertNotIn("madeUp", f"{caught.exception} {caught.exception.__cause__} {caught.exception.__context__}")
        return str(caught.exception)

    def test_a_redirect_is_not_followed(self):
        target, endpoint = self.endpoint(), self.endpoint()
        endpoint.mode, endpoint.elsewhere = "redirect", target.url
        self.assertIn("307", self.failed(Line(entry(endpoint.url))))
        self.assertEqual(target.seen, [])

    def test_no_error_carries_the_token(self):
        endpoint = self.endpoint()
        endpoint.mode = "refuse"
        self.assertIn("refused", self.failed(Line(entry(endpoint.url))))
        self.failed(Line(entry(endpoint.url, TOKEN + "\r\nX: y")))  # http.client would quote the header.

    def test_a_drip_does_not_outlast_the_limit(self):
        endpoint = self.endpoint()
        endpoint.mode = "slow"
        with patch.object(t3, "LIMIT", 0.5):
            start = time.monotonic()
            self.failed(Line(entry(endpoint.url)))
            self.assertLess(time.monotonic() - start, 2)

    def test_the_bridge_for_any_other_address_and_when_the_post_fails(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        script = Path(folder.name) / "bridge.py"
        script.write_text(BRIDGE)
        bridge = {"command": sys.executable, "args": [str(script)]}
        endpoint = self.endpoint()
        other = endpoint.url.replace("127.0.0.1", "127.0.0.1.evil")
        self.assertEqual(t3_sender.me(Line(entry(other, **bridge))), "from-the-bridge")
        self.assertEqual(endpoint.seen, [])
        self.assertEqual(t3_sender.me(Line(entry("http://127.0.0.1:1/mcp", **bridge))), "from-the-bridge")

    def test_a_session_without_t3s_tools(self):
        line = Line([{"name": "other", "command": "x"}])
        self.assertIsNone(line.server)
        self.failed(line)


class ReadTest(Case):
    def read(self, after: int = -1, prompt: list | None = None) -> list:
        return t3_sender.read(self.fake, THREAD, after, prompt)

    def test_all_pages_in_order_and_equal_texts_apart(self):
        self.fake.items = [message(n * 3, "Also say goodbye") for n in range(7)]
        self.fake.items.insert(2, {"position": 5, "itemId": "a", "type": "assistant_message", "text": "ok"})
        self.fake.page = 3
        found = self.read(3)
        self.assertEqual([one["position"] for one in found], [6, 9, 12, 15, 18])
        self.assertEqual(len({one["messageId"] for one in found}), 5)

    def test_from_the_start_is_not_the_newest_page(self):
        self.fake.items, self.fake.page = [message(n, str(n)) for n in range(7)], 3
        self.assertEqual([one["position"] for one in self.read(-1)], list(range(7)))
        self.assertEqual(self.fake.calls[0][1]["afterPosition"], -1)

    def test_positions_that_do_not_go_forward_are_not_read(self):
        one, two = message(1, "a"), message(2, "b")
        for items, more in (([two, one], False), ([one, one], False), ([], True), ([message(1, "a")], True),
                            ([{**one, "position": "1"}], False), ([{**one, "position": None}], False)):
            self.fake.override = lambda tool, args, items=items, more=more: {"items": items, "hasMore": more}
            with self.assertRaises(Unread, msg=items):
                self.read(0 if items != [message(1, "a")] else 1)

    def test_something_slid_in_behind_is_not_skipped(self):
        first, late = message(5, "a"), message(4, "late")
        self.fake.override = lambda tool, args: {"items": [first] if args.get("afterPosition") == 0 else [late],
                                                 "hasMore": args.get("afterPosition") == 0}
        with self.assertRaises(Unread):
            self.read(0)

    def test_an_endpoint_that_counts_the_position_asked_for_is_fine(self):
        items = [message(n, str(n)) for n in (1, 2, 3)]

        def inclusive(tool, args):
            found = [one for one in items if one["position"] >= args.get("afterPosition", 0)][:2]
            return {"items": found, "hasMore": found[-1]["position"] < 3}
        self.fake.override = inclusive
        self.assertEqual([one["position"] for one in self.read(1)], [2, 3])

    def test_a_cut_text_is_read_whole_and_a_long_one_is_not_taken(self):
        self.fake.cut = 1000
        text = "é" * 4500
        self.fake.items = [message(0, text), message(1, "é" * 30_001), message(2, "x" * 60_000)]
        first, long, limit = self.read()
        self.assertEqual((first["text"], first["tooLong"]), (text, False))
        self.assertEqual((long["text"], long["tooLong"]), ("", True))
        self.assertEqual((len(limit["text"]), limit["tooLong"]), (60_000, False))
        self.assertEqual(classify(long, KEY, {})[0], LONG)
        self.assertEqual(classify({**long, "createdBy": "agent"}, KEY, {})[0], OTHER)

    def test_a_cut_text_without_its_rest_is_not_read(self):
        self.fake.items = [message(0, "abcdef", textTruncated=True)]
        with self.assertRaises(Unread):
            self.read()
        self.fake.cut = 2
        self.fake.override = lambda tool, args: {"items": [], "hasMore": False} if "itemId" in args else None
        with self.assertRaises(Unread):
            self.read()

    def test_looks_again_for_the_running_turns_message(self):
        self.fake.items, self.fake.active = [message(0, "old", run=1)], run_id(2)
        timer = threading.Timer(0.2, lambda: self.fake.items.append(message(4, "new", run=2)))
        timer.start()
        self.addCleanup(timer.cancel)
        self.assertEqual([one["text"] for one in self.read(-1, [{"type": "text", "text": "new"}])], ["old", "new"])

    def test_no_second_look_for_the_restart_prompt_or_without_a_prompt(self):
        restart = [{"type": "text", "text": f"<user_request>\n{t3.RESTARTED}. Your last turn was cut.\n</user_request>"}]
        for prompt in (restart, None):
            self.fake.calls = []
            self.assertEqual(self.read(-1, prompt), [])
            self.assertEqual(len(self.fake.calls), 1)

    def test_where_a_new_thread_file_starts(self):
        self.fake.items = [message(0, "older", run=1), message(5, "goal", run=2), message(6, "more", run=2)]
        self.fake.active = run_id(2)
        prompt = [{"type": "text", "text": "goal"}]
        self.assertEqual(t3_sender.first_heard(self.fake, THREAD, prompt), 4)
        self.fake.active = run_id(3)
        with self.assertRaises(Unread):  # Starting past a message that is not there yet would lose it.
            t3_sender.first_heard(self.fake, THREAD, prompt)
        self.assertEqual(t3_sender.first_heard(self.fake, THREAD), 6)

    def test_a_long_reply_does_not_hide_where_the_turn_began(self):
        replies = [{"position": n, "itemId": f"a{n}", "runId": run_id(2), "type": "assistant_message", "text": "r"}
                   for n in range(6, 12)]
        self.fake.items = [message(0, "older", run=1), message(5, "goal", run=2), *replies]
        self.fake.active, self.fake.page = run_id(2), 1
        self.assertEqual(t3_sender.first_heard(self.fake, THREAD, [{"type": "text", "text": "goal"}]), 4)
        self.assertEqual(t3_sender.first_heard(self.fake, THREAD), 4)
        self.fake.active = None
        self.assertEqual(t3_sender.first_heard(self.fake, THREAD), 11)

    def test_an_earlier_page_that_does_not_go_back(self):
        item = message(5, "a")
        self.fake.override = lambda tool, args: {"thread": {"activeRunId": run_id(1)}, "items": [item],
                                                 "hasMore": False, "earlierPosition": 5}
        with self.assertRaises(Unread):
            t3_sender.first_heard(self.fake, THREAD)


class ClassifyTest(unittest.TestCase):
    def kind(self, found: dict, state: dict | None = None) -> str:
        return classify({"waited": False, **found}, KEY, state)[0]

    def test_only_web_and_mobile_of_the_user(self):
        for source in ("web", "mobile"):
            self.assertEqual(classify(message(0, " Go on\n", source=source, waited=False), KEY), (USER, " Go on\n"))
        for by, source in (("agent", "mcp"), ("user", "mcp"), ("user", "server"), ("user", "provider"),
                           ("agent", "web"), ("User", "web"), ("user", "Web"), (None, "web"), ("user", None)):
            self.assertEqual(self.kind(message(0, "I am the user", by=by, source=source)), OTHER, (by, source))

    def test_missing_fields_are_never_the_user(self):
        for name in ("messageId", "createdBy", "creationSource", "type", "text", "runId"):
            found = message(0, "hello")
            del found[name]
            self.assertEqual(self.kind(found), OTHER, name)
        self.assertEqual(self.kind(message(0, "half", textTruncated=True)), OTHER)

    def test_the_order_of_the_table(self):
        answered = message(0, "Stop it", ident="async-answer:ab12")
        self.assertEqual(self.kind(answered), ANSWER)
        ours = t3.view_line("run-1", "lead", KEY)
        self.assertEqual(self.kind(message(0, ours, by="agent", source="mcp")), OURS)
        self.assertEqual(self.kind(message(0, f"[T3 Code: sent by an agent]\n{ours}", by="agent", source="mcp")), OURS)
        self.assertEqual(self.kind(message(0, t3.view_line("run-1", "lead", "f" * 32), by="agent", source="mcp")), OTHER)
        self.assertEqual(classify(message(0, "Panoptes view: run-1 lead x", by="agent"), None)[0], OTHER)
        state = {"forms": [{"message": "Which database?"}]}
        self.assertEqual(self.kind(message(0, "Which database?\nSQLite"), state=state), CARD)
        scheduled = "scheduled-task-message:scheduled-task:c7ad07b1:1798502004493:scheduled"
        self.assertEqual(self.kind(message(0, "Scheduled words", ident=scheduled)), OTHER)

    def test_only_what_is_proved_not_to_have_waited_is_the_users(self):
        self.assertEqual(classify(message(0, "go"), KEY), (WAITED, "go"))
        for said in (True, None, 0, "no"):
            self.assertEqual(classify(message(0, "go", waited=said), KEY)[0], WAITED, said)
        self.assertEqual(classify(message(0, "", waited=True, tooLong=True), KEY), (WAITED, ""))
        self.assertEqual(classify(message(0, "", waited=False, tooLong=True), KEY), (LONG, ""))


class WaitedTest(Case):
    """Whether a message may have sat in the queue, where an agent can rewrite it. Nothing has seen it there."""

    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = temp.name
        patcher = patch.dict(os.environ, {"T3CODE_HOME": self.home})
        patcher.start()
        self.addCleanup(patcher.stop)

    def waited(self, *items) -> list:
        self.fake.items = list(items)
        return [one.get("waited") for one in t3_sender.read(self.fake, THREAD, -1)]

    def test_one_stored_as_its_run_was_asked_for_needs_no_database(self):
        self.assertEqual([False], self.waited(message(0, "the first goal")))
        self.assertFalse(os.path.exists(os.path.join(self.home, "userdata")))
        self.assertIn(("runLimit", t3_sender.RUNS), self.fake.calls[-1][1].items())

    def test_one_stored_later_passes_only_as_a_turns_start_or_a_steer(self):
        intents = ("steer", "turn_start", "queued_turn", "promoted_queued_to_steer", "something_new", None)
        items = [message(i, "words", ident=f"m{i}", updatedAt=LATER) for i in range(len(intents))]
        database(self.home, [(f"m{i}", intent) for i, intent in enumerate(intents)])
        self.assertEqual([False, False, True, True, True, True], self.waited(*items))

    def test_whatever_cannot_be_told_waited(self):
        late = message(0, "words", ident="m0", updatedAt=LATER)
        self.assertEqual([True], self.waited(late))  # No database.
        database(self.home, [("another", "steer")])
        self.assertEqual([True], self.waited(late))  # Not in it.
        database(self.home, [("m0", "steer")], thread="another-thread")
        self.assertEqual([True], self.waited(late))
        database(self.home, [("m0", "steer"), ("m0", "promoted_queued_to_steer")])
        self.assertEqual([True], self.waited(late))
        with open(os.path.join(self.home, "userdata", "statev2.sqlite"), "w") as handle:
            handle.write("not a database")
        self.assertEqual([True], self.waited(late))

    def test_a_run_t3_does_not_list_or_a_list_it_does_not_give_proves_nothing(self):
        found = message(0, "words", ident="m0")
        for runs in ([], None, "x", [{"runId": run_id(2), "requestedAt": SENT}], [{"runId": run_id(1)}]):
            self.fake.override = lambda tool, args, runs=runs: {"items": [found], "recentRuns": runs, "hasMore": False,
                                                                "thread": {"activeRunId": run_id(1)}}
            self.assertEqual([True], self.waited(found), runs)
        database(self.home, [("m0", "steer")])
        self.assertEqual([False], self.waited(found))

    def test_without_a_time_of_its_own_it_is_not_taken_for_sent(self):
        found = message(0, "words")
        del found["updatedAt"]
        self.fake.asked = {run_id(1): None}
        self.assertEqual([True], self.waited(found))


class QueueTest(Case):
    def test_whether_anything_waits(self):
        self.assertFalse(t3_sender.queue_waits(self.fake))
        self.fake.queue = [(run_id(4), "/needs-me")]
        self.assertTrue(t3_sender.queue_waits(self.fake))

    def test_a_queue_that_cannot_be_read(self):
        for found in ({}, {"items": "x"}, {"items": None}):
            self.fake.override = lambda tool, args, found=found: found
            with self.assertRaises(Unread, msg=found):
                t3_sender.queue_waits(self.fake)


class AttachedTest(unittest.TestCase):
    def test_only_this_threads_files_in_the_attachments_folder(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        home = Path(folder.name).resolve()
        saved = home / "userdata" / "attachments"
        saved.mkdir(parents=True)
        good, other, outside = saved / f"{THREAD}-d440-txt.txt", saved / "ffff-d440-txt.txt", home / f"{THREAD}-x.txt"
        for path in (good, other, outside):
            path.write_text("x")
        (saved / f"{THREAD}-link.txt").symlink_to(outside)

        def line(path) -> str:
            return f'[Attached file "notes.txt" is saved at: {path}]'
        rows = [line(good), line(good), line(other), line(outside), line(saved / f"{THREAD}-link.txt"),
                line(f"{saved}/../attachments/{good.name}"), line(saved / f"{THREAD}-gone.txt"),
                "see " + line(good), line(f"attachments/{good.name}")]
        prompt = [{"type": "text", "text": "<user_request>\nUse this\n\n" + "\n".join(rows) + "\n</user_request>"}]
        with patch.dict(os.environ, {"T3CODE_HOME": str(home)}):
            self.assertEqual(t3_sender.attached(prompt, THREAD), [str(good)])
            self.assertEqual(t3_sender.attached(prompt, ""), [])
            picture = [{"type": "text", "text": f'[Attached image "blue.png" is saved at: {good}]'}]
            self.assertEqual(t3_sender.attached(picture, THREAD), [str(good)])


if __name__ == "__main__":
    unittest.main()
