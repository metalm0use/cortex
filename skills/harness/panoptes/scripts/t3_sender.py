"""Who sent a message in a T3 thread: the agent reads T3's stored messages, never the prompt's claim about them.

A message is the user's only when its record says `createdBy: user` through the web or the phone, and it did not wait
in T3's queue, where any agent can rewrite it under the user's name. Whatever cannot be read or understood is not
theirs, and a read that goes wrong moves nothing. Everything here takes and returns plain values: the caller keeps
`heard` in the thread file. The bearer token of T3's tool address is sent to that address only and appears in no
error, log or file.
"""

from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
from urllib.parse import urlsplit

import t3

PAGE = 50                     # items asked for at once
CHARS = 20_000                # characters of one text asked for at once
MOST_BYTES = 60_000           # a longer message is not taken: it belongs in a file
REPLY_BYTES = 8_000_000       # of one answer from T3
PAGES = 1_000                 # a thread that still has more after this many is not answering sensibly
RUNS = 50                     # newest runs T3 gives beside its messages, at most; none unless asked for
# What T3 calls a message that went into a turn as it was sent. The others waited: `queued_turn`,
# `promoted_queued_to_steer`, and whatever a later T3 adds.
AS_SENT = ("turn_start", "steer")
HOSTS = ("127.0.0.1", "localhost")

# The kinds `classify` returns.
ANSWER, OURS, CARD, OTHER, WAITED, LONG, USER = "answer", "ours", "card", "other", "waited", "long", "user"

# T3 0.1.18 says `image` for a picture and `file` for anything else.
ATTACHED = re.compile(r'\[Attached (?:file|image) "[^\n]*" is saved at: ([^\n]+)\]')


class Unread(Exception):
    """T3 could not be asked, or what it said cannot be relied on. The text is ours: nothing T3 sent is in it."""


class Refused(Unread):
    """T3 answered and said no, so asking another way would be the same question."""


def loopback(url) -> tuple[str, int, str] | None:
    """(host, port, path) of a plain http address on this machine. Parsed, since a beginning proves nothing."""
    if not isinstance(url, str) or any(c <= " " or c == "\\" or c >= "\x7f" for c in url):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    host = parts.hostname
    if parts.scheme != "http" or host not in HOSTS or port == 0 \
            or parts.netloc.lower() not in (host, f"{host}:{port}"):
        return None
    return host, port or 80, (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


class Line:
    """T3's tools for this session: a POST to its loopback address takes 10 ms, its own bridge is the other way."""

    def __init__(self, servers: list):
        self.server = next((one for one in servers or [] if isinstance(one, dict) and one.get("name") == "t3-code"), None)
        env = {one.get("name"): one.get("value") for one in (self.server or {}).get("env") or [] if isinstance(one, dict)}
        self._auth = env.get("T3_ACP_MCP_AUTHORIZATION")
        self.address = loopback(env.get("T3_ACP_MCP_ENDPOINT")) if isinstance(self._auth, str) and self._auth else None
        self.session, self.ready, self.count = None, False, 0

    def call(self, tool: str, args: dict) -> dict:
        """What the tool returned, or Unread. Only for calls that may safely be made twice."""
        if not self.server:
            raise Unread("this session has no T3 tools")
        why = None
        if self.address:
            try:
                return self.post_tool(tool, args)
            except Refused:
                raise
            except Exception as exc:  # http.client's own texts can quote a header, so only the kind is kept.
                self.session, self.ready = None, False
                why = str(exc) if type(exc) is Unread else type(exc).__name__
        if not self.server.get("command"):
            raise Unread(f"{tool}: {why or 'no way to reach T3'}")
        found = []
        failed = t3.bridged([self.server], lambda ask: found.append(t3.structured(ask(tool, args))))
        if failed or not found or not isinstance(found[0], dict):
            raise Unread(f"{tool}: T3's bridge did not answer it")
        return found[0]

    def post_tool(self, tool: str, args: dict) -> dict:
        if not self.ready:
            self.post("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "panoptes", "version": "1"}})
            self.post("notifications/initialized", None)
            self.ready = True
        result = self.post("tools/call", {"name": tool, "arguments": args})
        if result.get("isError"):
            raise Refused(f"{tool}: T3 refused it")
        found = t3.structured(result)
        if not isinstance(found, dict):
            raise Unread("an answer of another shape")
        return found

    def post(self, method: str, params: dict | None) -> dict:
        """One POST. http.client takes no proxy from the environment and follows no redirect."""
        import http.client
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            self.count += 1
            message.update(id=self.count, params=params)
        headers = {"Authorization": self._auth, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream"}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        host, port, path = self.address
        connection = http.client.HTTPConnection(host, port, timeout=t3.LIMIT)
        late = None
        try:
            connection.connect()
            # The socket's own limit is per read, which a slow drip never reaches. This one is for the whole call.
            raw = connection.sock
            late = threading.Timer(t3.LIMIT, lambda: shut(raw))
            late.daemon = True
            late.start()
            connection.request("POST", path, json.dumps(message).encode(), headers)
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                raise Unread(f"T3 answered {response.status}")
            self.session = response.getheader("Mcp-Session-Id") or self.session
            if params is None:
                return {}
            reply = answer(response, self.count)
        finally:
            if late:
                late.cancel()
            connection.close()
        if "error" in reply or not isinstance(reply.get("result"), dict):
            raise Unread("T3 answered with an error")
        return reply["result"]


def shut(sock) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def answer(response, ident: int) -> dict:
    """The reply with this id, from a JSON body or from a stream of events, which T3 need not ever close."""
    stream = (response.getheader("Content-Type") or "").startswith("text/event-stream")
    body, size = b"", 0
    while True:
        more = response.read1(65536)
        size += len(more)
        if size > REPLY_BYTES:
            raise Unread("an answer too large to take")
        body += more
        if stream:
            *events, body = re.split(rb"\r?\n\r?\n", body)
            for event in events:
                data = b"\n".join(line[5:].removeprefix(b" ") for line in event.splitlines() if line.startswith(b"data:"))
                reply = json.loads(data) if data else None
                if isinstance(reply, dict) and reply.get("id") == ident and "method" not in reply:
                    return reply
        if not more:
            break
    reply = None if stream or not body else json.loads(body)
    if not isinstance(reply, dict) or reply.get("id") != ident:
        raise Unread("no answer")
    return reply


# -- reading the record -------------------------------------------------------
def me(line: Line) -> str:
    """The thread this session is in."""
    thread = line.call("t3_thread_list", {"limit": 1}).get("currentThreadId")
    if not isinstance(thread, str) or not thread:
        raise Unread("T3 did not say which thread this is")
    return thread


def page(line: Line, thread: str, **more) -> tuple[list, dict]:
    found = line.call("t3_thread_read", {"threadId": thread, "view": "messages", "maxCharsPerItem": CHARS, **more})
    items = found.get("items")
    if not isinstance(items, list) or not all(isinstance(one, dict) and type(one.get("position")) is int for one in items):
        raise Unread("T3 gave messages of another shape")
    return items, found


def items_after(line: Line, thread: str, after: int, asked: dict | None = None) -> tuple[list, dict]:
    """(every item past `after`, in order; T3's row of the thread). A page that does not go forward is Unread.
    `asked` is given when each run of the thread was asked for, of the runs T3 lists."""
    items, row, cursor = [], {}, after
    given = {}  # position -> itemId, to tell a repeat of what was read from something that slid in behind it
    for _ in range(PAGES):
        # Without `afterPosition` T3 gives the newest page, so reading from the start says -1.
        got, found = page(line, thread, limit=PAGE, afterPosition=max(cursor, -1),
                          **({} if asked is None else {"runLimit": RUNS}))
        row = found.get("thread") if isinstance(found.get("thread"), dict) else row
        runs = found.get("recentRuns")
        for run in runs if asked is not None and isinstance(runs, list) else ():
            if isinstance(run, dict) and isinstance(run.get("runId"), str):
                asked[run["runId"]] = run.get("requestedAt")
        last, start = None, cursor
        for item in got:
            at = item["position"]
            if last is not None and at <= last:
                raise Unread("T3 gave messages out of order")
            last = at
            if at > cursor:
                items.append(item)
                given[at] = item.get("itemId")
                cursor = at
            elif at > after and (at not in given or given[at] != item.get("itemId")):
                raise Unread("T3 gave messages out of order")
        if not found.get("hasMore"):
            return items, row
        if cursor == start:
            raise Unread("T3's next page does not advance")
    raise Unread("T3 has no end of messages")


def whole(line: Line, thread: str, item: dict) -> dict:
    """The message with all of its text, or marked `tooLong` and without any."""
    message, text = dict(item), item.get("text")
    part, found, offset = item, {}, 0
    while isinstance(text, str) and len(text.encode("utf-8", "replace")) <= MOST_BYTES and part.get("textTruncated"):
        onward = part.get("nextTextOffset", found.get("nextTextOffset"))
        if type(onward) is not int or onward <= offset or not isinstance(item.get("itemId"), str):
            raise Unread("T3 did not give the rest of a long message")
        offset = onward
        got, found = page(line, thread, itemId=item["itemId"], textOffset=offset)
        part = next((one for one in got if one.get("itemId") == item["itemId"]), None)
        if not part or not isinstance(part.get("text"), str):
            raise Unread("T3 did not give the rest of a long message")
        text += part["text"]
    long = isinstance(text, str) and len(text.encode("utf-8", "replace")) > MOST_BYTES
    message.update(text="" if long else text, textTruncated=False, tooLong=long)
    return message


def read(line: Line, thread: str, after: int, prompt: list | None = None) -> list[dict]:
    """The stored messages past `after`, oldest first, whole. With the blocks of a prompt, a record that has nothing of
    the running turn yet is looked at again for a few seconds, except at T3's restart prompt, which is never stored."""
    return read_row(line, thread, after, prompt)[0]


def read_row(line: Line, thread: str, after: int, prompt: list | None = None,
             claimed: set | None = None) -> tuple[list[dict], dict]:
    """(what `read` gives, T3's row of the thread). `claimed` comes with a prompt that the user typed: the ids of the
    messages that earlier prompts were about, and this prompt's is added. A record that still has nothing of it after
    those seconds is then Unread rather than an empty answer: the words would wait without a word."""
    wait = prompt is not None and not restarted(prompt)
    end = time.monotonic() + t3.PROOF
    while True:
        asked = {}
        items, row = items_after(line, thread, after, asked)
        new = [one for one in items if one.get("type") == "user_message"]
        active = row.get("activeRunId")
        there = any(one.get("runId") == active for one in new) if active else bool(new)
        if there or not wait or time.monotonic() >= end:
            messages = [whole(line, thread, one) for one in new]
            if claimed is not None:
                texts = words_of(prompt)
                mine = next((one for one in messages if (not active or one.get("runId") == active)
                             and str(one.get("text", "")).strip() in texts), None)
                if wait and not there:
                    mine = has_words(line, thread, texts, active, claimed)
                    if not mine:
                        raise Unread("T3 has no record of this message yet")
                if mine:
                    claimed.add(ident_of(mine))
            for one in messages:
                if one.get("createdBy") == "user":
                    one["waited"] = waited(thread, one, asked)
            return messages, row
        time.sleep(0.2)


def ident_of(item: dict):
    """What tells one message from another for good. A position does not: it is only the place in the visible list, and
    a rewind takes items out of that, so the rest count anew."""
    return item.get("messageId") or item.get("itemId")


def last_of(line: Line, thread: str, good, **where) -> dict | None:
    """The newest user message that `good` takes, from the newest page (or `where`) backwards."""
    items, found = page(line, thread, limit=PAGE, **where)
    edge = where.get("beforePosition")
    for _ in range(PAGES):
        for one in reversed(items):
            if one.get("type") == "user_message" and good(one):
                return one
        earlier = found.get("earlierPosition")
        if not items or earlier is None:
            return None
        if type(earlier) is not int or (edge is not None and earlier >= edge):
            raise Unread("T3's earlier page does not go back")
        edge = earlier
        items, found = page(line, thread, limit=PAGE, beforePosition=edge)
    raise Unread("T3 has no start of messages")


def words_of(prompt: list) -> set[str]:
    """What the stored message of this prompt may say: T3 names attached files in the prompt and not in the record."""
    texts = set(t3.asked(prompt))
    return texts | {"\n".join(row for row in one.split("\n") if not ATTACHED.fullmatch(row)).strip() for one in texts}


def has_words(line: Line, thread: str, texts: set, active: str | None, claimed: set) -> dict | None:
    """The stored message that a prompt with nothing new on record repeats, as when a prompt comes a second time: one of
    the running turn that says this and that no earlier prompt was about. Words as short as "go on" are sent again and
    again, so an older message, or any while T3 names no turn, proves nothing."""
    if not active:
        return None
    return last_of(line, thread, lambda one: one.get("runId") == active and ident_of(one) not in claimed
                   and str(one.get("text", "")).strip() in texts)


def resume_at(line: Line, thread: str, seen: list, heard: int, prompt: list | None) -> tuple[int, list, bool]:
    """Where to read on: (the position to read after, ids of handled messages that are gone, whether it cannot be told
    which of the messages before that are new). `prompt` is what the user typed just now, if they did.

    That is after the newest handled message still in the list. With none left, or with a thread file of before that
    kept a position only and a running turn that now sits at or below it, only the running turn is new."""
    if seen:
        known = set(seen)
        if found := last_of(line, thread, lambda one: ident_of(one) in known):
            return found["position"], seen[seen.index(ident_of(found)) + 1:], False
    elif prompt is None or restarted(prompt):
        return heard, [], False
    first = first_heard(line, thread, prompt)
    if not seen and first >= heard:
        return heard, [], False
    return first, list(seen), True


def restarted(prompt: list) -> bool:
    return any(text.startswith(t3.RESTARTED) for text in t3.asked(prompt))


def first_heard(line: Line, thread: str, prompt: list | None = None) -> int:
    """Where a new thread file starts: just below the first message of the running turn, so older ones stay unread."""
    end = time.monotonic() + (0 if prompt is None or restarted(prompt) else t3.PROOF)
    while True:
        items, found = page(line, thread, limit=PAGE)
        row = found.get("thread")
        active = row.get("activeRunId") if isinstance(row, dict) else None
        ours = first_of(line, thread, active, items, found) if active else []
        if ours:
            return min(ours) - 1
        if time.monotonic() >= end:
            if prompt is not None and not restarted(prompt):
                raise Unread("T3 has no record of this message yet")  # Starting past it would lose it.
            return max((one["position"] for one in items), default=-1)
        time.sleep(0.2)


def first_of(line: Line, thread: str, run: str, items: list, found: dict) -> list[int]:
    """The positions of this run's user messages, from the newest page backwards. T3 cuts a page by its size too, so
    after a long reply the newest one need not hold the message the run began with."""
    ours, edge = [], None
    for _ in range(PAGES):
        ours += [one["position"] for one in items if one.get("type") == "user_message" and one.get("runId") == run]
        earlier = found.get("earlierPosition")
        if not items or items[0].get("runId") != run or earlier is None:
            return ours
        if type(earlier) is not int or (edge is not None and earlier >= edge):
            raise Unread("T3's earlier page does not go back")
        edge = earlier
        items, found = page(line, thread, limit=PAGE, beforePosition=edge)
    raise Unread("T3 has no start of messages")


# -- whether it waited --------------------------------------------------------
def t3_home() -> str:
    return os.environ.get("T3CODE_HOME") or os.path.join(os.path.expanduser("~"), ".t3")


def waited(thread: str, message: dict, asked: dict) -> bool:
    """Whether the message may have sat in T3's queue. Nothing need have seen it there.

    One stored at the very moment its run was asked for started that run as it was sent. Any other either waited or
    joined a turn that was open, and only T3's database says which."""
    stored = message.get("updatedAt")
    if stored and stored == asked.get(message.get("runId")):
        return False
    return not as_sent(thread, message.get("messageId"))


def as_sent(thread: str, ident) -> bool:
    """Whether T3's database has the message as a turn's start or a steer. Its tools do not say. Only read."""
    import pathlib
    import sqlite3
    path = os.path.abspath(os.path.join(t3_home(), "userdata", "statev2.sqlite"))
    try:
        database = sqlite3.connect(pathlib.Path(path).as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            found = database.execute(
                "SELECT json_extract(payload_json, '$.inputIntent') FROM orchestration_v2_projection_turn_items "
                "WHERE thread_id = ? AND type = 'user_message' AND json_valid(payload_json) "
                "AND json_extract(payload_json, '$.messageId') = ?", (thread, ident)).fetchall()
        finally:
            database.close()
    except (sqlite3.Error, ValueError, OSError):
        return False
    return bool(found) and all(row[0] in AS_SENT for row in found)


# -- who sent it --------------------------------------------------------------
def classify(message: dict, key: str | None, state: dict | None = None) -> tuple[str, str]:
    """(kind, the record's words) of one stored message; the first that fits. `state` is the lane's, for old cards."""
    ident, text, run = message.get("messageId"), message.get("text"), message.get("runId")
    if not isinstance(ident, str) or not ident or not isinstance(text, str) or message.get("type") != "user_message":
        return OTHER, text if isinstance(text, str) else ""
    if ident.startswith("async-answer:"):
        return ANSWER, text
    line = t3.ENGINE.fullmatch(t3.unmarked(text.strip()))
    if line and key and line[3] == key:
        return OURS, text
    if t3.old_card(state or {}, [text]):
        return CARD, text
    if ident.endswith(":scheduled") or message.get("createdBy") != "user" or message.get("creationSource") not in t3.PEOPLE:
        return OTHER, text
    if message.get("textTruncated") and not message.get("tooLong") or not isinstance(run, str) or not run:
        return OTHER, text
    if message.get("waited") is not False:  # Not proved to have come as it was sent.
        return WAITED, "" if message.get("tooLong") else text
    if message.get("tooLong"):
        return LONG, ""
    return USER, text


def queue_waits(line: Line) -> bool:
    """Whether anything waits behind the open turn: it reaches the thread only once that turn is over."""
    found = line.call("t3_queue", {"action": "list", "limit": 1}).get("items")
    if not isinstance(found, list):
        raise Unread("T3 gave a queue of another shape")
    return bool(found)


# -- attached files -----------------------------------------------------------
def attachments_folder() -> str:
    return os.path.join(t3_home(), "userdata", "attachments")


def attached(prompt: list, thread: str, folder: str | None = None) -> list[str]:
    """The saved files of this thread that the prompt names. The record holds only their names."""
    folder, out = os.path.realpath(folder or attachments_folder()), []
    for block in prompt:
        if not thread or not isinstance(block, dict) or block.get("type") != "text":
            continue
        for row in str(block.get("text", "")).split("\n"):
            found = ATTACHED.fullmatch(row)
            path = found[1] if found else ""
            if not os.path.isabs(path) or ".." in path.split("/") or "\0" in path:
                continue
            real = os.path.realpath(path)
            if os.path.dirname(real) == folder and os.path.basename(real).startswith(thread + "-") \
                    and os.path.basename(path).startswith(thread + "-") and os.path.isfile(real) and real not in out:
                out.append(real)
    return out
