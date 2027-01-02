"""The user's own T3 thread: what is typed there starts a run and steers it.

T3 keeps one agent process per open thread and calls on it by prompts, which only mean "look now": who said what is
read from T3's stored messages (t3_sender), in order, once each (the thread file of from_t3). Nothing that can be slow
runs on the loop: T3 is asked on a thread of its own, and `orch start|say|stop --from t3` are processes of their own,
which outlive the turn and this agent. Whatever cannot be done is said in the thread.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time

import from_t3
import t3
import t3_sender
import t3_words

HELD = t3.seconds("CORTEX_ORCH_T3_HELD", 5)    # before a failed look is made again, then twice and four times that
QUEUE = t3.seconds("CORTEX_ORCH_T3_QUEUE", 5)  # between two looks at what waits behind the open turn
SLOW = t3.seconds("CORTEX_ORCH_T3_SLOW", 90)   # before the thread says that a command takes longer
LONG_CALL = 60                                 # seconds of one call of the lead before words passed on say so
TRIES = 3                                      # of one message's command, of a look, and of the queue in one turn
BEING_STARTED = 75                             # the exit status of a start that another one is at (`orch.NOT_YET`)
COMMAND = re.compile(r"/[a-z][a-z0-9-]*")
ENGINE_LINE = "Panoptes view:"

NO_RUN = "No run here yet. Write what you want done."
NOT_STARTED = "Not started: another agent sent this, not you. Send it here yourself to start a run."
NOT_YOURS = "Not passed on: another agent sent this, not you."
WAITED = ("Not passed on: this message waited its turn, where an agent can change it. Send it again if you still want "
          "it sent.")
LONG = "Not passed on: this message is too long to check here. Put it in a file and name the file."
HOLDING = "T3 cannot show me who sent this yet, so I hold it."
UNREAD = "Not passed on: T3 did not say who sent this. It is tried again at your next message."
RUN_GOES_ON = "The run goes on. To stop it: /stop."
NOT_YET = "Not passed on yet. It is taken up at your next message."
UNKNOWN = ("There is no {word}. Commands: /status, /needs-me, /stop, and the skills in the menu. To say it to the lead, "
           "leave out the slash.")
SKILL_WAITED = ("Not passed on: while the lead works, T3 keeps a message with a slash waiting, where an agent can change it. "
                "Write it without the slash, for example: use the {skill} skill, and what you want.")
GONE = "The run of this thread, {run}, is no longer on disk. Open a new thread. Not passed on."
NOT_RUNNING = "Run {run} is not running. Nothing to stop."
BUSY = "Not stopped: the run's state cannot be read just now. Send /stop again."
CHECKING_TRUST = "Your tap on Trust and start is being checked: if it is yours, the run starts."
CHECKING = "Your tap on Stop it is being checked: if it is yours, the run stops."
REWOUND = ("This chat was rewound. The lead still has what was passed on before, so a message you send again reaches it "
           "as one more, on top.")
LOST = ("This chat was rewound and I cannot tell which earlier messages here are new, so only what you sent just now is "
        "taken. The lead still has what was passed on before: if something is missing there, send it again.")
# The cards: (the button that acts, what it says below, the other button, what that one says below).
CARDS = {"stop": ("Stop it", "Stops the run. What was done so far is kept.", "Keep it going", "Nothing changes."),
         "carry": ("Carry on", "Takes the run up again with your message.", "Leave it", "Your message is not passed on."),
         "trust": ("Trust and start", "Trusts this folder, then starts the run.", "Don't start", "Nothing changes.")}
UNCLOSED = {"stop": "Not stopped: the card closed. Send /stop again.",
            "carry": "Not passed on: the card closed before it was answered. Send it again to get a new card.",
            "trust": "Not started: the card closed before it was answered. Write here to get a new card."}
UNPROVED = {"stop": "Not stopped: that tap was not shown to be yours.",
            "carry": "Not carried on: that tap was not shown to be yours. Send your message again to get a new card.",
            "trust": "Not started: that tap was not shown to be yours. Write here to get a new card."}
UNTAPPABLE = {"stop": "Not stopped: T3 cannot tell here who taps. In a terminal: cortex orch stop {run}",
              "carry": "Not passed on: T3 cannot tell here who taps, so this finished run cannot be taken up from here. "
                       "Open a new thread for more work."}


# -- what runs beside the loop -------------------------------------------------
class Beside:
    """Something asked on a thread of its own, so that the loop never waits for T3."""

    def __init__(self, work):
        self.result, self.error = None, None
        self.thread = threading.Thread(target=self.run, args=(work,), daemon=True)
        self.thread.start()

    def run(self, work) -> None:
        try:
            self.result = work()
        except Exception as exc:
            self.error = exc

    def done(self) -> bool:
        return not self.thread.is_alive()


def orch_command() -> list[str]:
    """The installed orch, never a run's own `bin/orch`, which marks its caller as a pane."""
    return [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "orch.py")]


def environment() -> dict:
    """As the user's own terminal: no pane's or agent's marks, and without this thread's token, which the run's panes
    must not hold. T3CODE_HOME stays."""
    marks = ("CORTEX_ORCH_PANE", "CORTEX_ORCH_RUN", "CLAUDE_CODE_SESSION_ID", "T3CODE_THREAD_ID", "TMUX", "TMUX_PANE",
             *t3.AGENT_MARKS)
    env = {name: value for name, value in os.environ.items() if name not in marks and not name.startswith("T3_ACP_MCP_")}
    local = os.path.join(os.path.expanduser("~"), ".local", "bin")
    if local not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = os.pathsep.join(filter(None, [env.get("PATH"), local]))
    return env


class Command:
    """One `orch start|say|stop --from t3`: it goes on when the turn, or this agent, does not."""

    def __init__(self, args: list[str], data: dict, cwd: str = "/"):
        import subprocess
        import tempfile
        self.since, self.told = time.monotonic(), False
        self.args, self.data, self.count = args, data, 1  # What it takes to run it again.
        self.out = tempfile.TemporaryFile()  # Files both ways: nothing to block on.
        with tempfile.TemporaryFile() as given:
            given.write(json.dumps(data).encode())
            given.seek(0)
            self.proc = subprocess.Popen([*orch_command(), *args], env=environment(), cwd=cwd, start_new_session=True,
                                         stdin=given, stdout=self.out, stderr=subprocess.STDOUT)

    def ended(self) -> tuple[int, list[str], bool] | None:
        """(exit status, the lines it said, whether it died rather than refused), None while it goes on."""
        status = self.proc.poll()
        if status is None:
            return None
        self.out.seek(0)
        said = self.out.read(t3.MOST).decode(errors="replace")
        self.out.close()
        lines = [t3.clean(line, 600) for line in said.splitlines() if line.strip()]
        return status, lines, status != 0 and (status != 1 or "Traceback" in said)


# -- what is on disk -----------------------------------------------------------
def lane_of(thread: str) -> tuple[str, str] | None:
    """(run, lane) whose thread this is, as a keeper or a start wrote it down."""
    try:
        runs = os.listdir(t3.home())
    except OSError:
        return None
    for run in sorted(runs, reverse=True):
        folder = os.path.join(t3.home(), run)
        if os.path.islink(folder):
            continue
        lanes = t3.read_json(os.path.join(folder, "t3", "threads.json")).get("lanes")
        for lane, record in lanes.items() if isinstance(lanes, dict) else ():
            if isinstance(record, dict) and record.get("id") == thread:
                return run, lane
    return None


def title(view, lane: str, servers: list, ran: str = "", last: str | None = None) -> str:
    """Rename a thread a keeper opened, and return the name. The user's own keeps its title, and a later name of theirs
    stays: with `last`, the name we gave it before, it is renamed only while it still has that one."""
    data = t3.read_json(os.path.join(view.dir, "t3", "threads.json"))
    config = t3.read_json(os.path.join(view.dir, "run.json"))
    task = None if lane == "lead" else int(lane[1:])
    text = config.get("goal", "") if task is None else \
        next((one["title"] for one in view.rows()[1] if one["num"] == task), "")
    started = None
    found = re.search(r"-\d{4}-(\d\d)(\d\d)\d\d(?:-\d+)?$", view.name)
    if found and beside(view.name, data.get("project")):
        started = f"{found[1]}:{found[2]}"
    name = t3_words.thread_title(" ".join(str(text).split()[:10]), task=task, started=started, ran=ran)

    def rename() -> None:
        line = t3_sender.Line(servers)
        if last:
            found = line.call("t3_thread_read", {"threadId": t3_sender.me(line), "view": "messages", "limit": 1,
                                                 "maxCharsPerItem": 1})
            if (found.get("thread") or {}).get("title") != last:
                return
        line.call("t3_thread_update", {"action": "rename", "title": name})

    Beside(rename)
    return name


def beside(run: str, project) -> bool:
    """Whether another run is open in the same T3 project."""
    try:
        others = os.listdir(t3.home())
    except OSError:
        return False
    for other in others:
        folder = os.path.join(t3.home(), other)
        if other == run or os.path.islink(folder) or not project:
            continue
        if t3.read_json(os.path.join(folder, "t3", "threads.json")).get("project") != project:
            continue
        try:
            if t3.View(folder).rows()[0].get("status") == "active":
                return True
        except Exception:
            continue
    return False


# -- the record ------------------------------------------------------------------
def placed(line, thread: str, first: int, earlier: list) -> int:
    """`first`, or just below a message of an earlier prompt that no look got to, as after Stop during the very first
    one. The prompt's words only say where to start reading; who wrote what is still the record's to say."""
    if not earlier:
        return first
    items = t3_sender.page(line, thread, limit=t3_sender.PAGE)[0]
    for texts in earlier:
        found = [one["position"] for one in items if one.get("type") == "user_message" and one["position"] <= first
                 and str(one.get("text", "")).strip() in texts]
        first = min(first, max(found) - 1) if found else first
    return first


def still_up(view) -> bool:
    """Whether the run's tmux session is there, as a stop that was cut off leaves it."""
    import subprocess
    try:
        config = t3.read_json(os.path.join(view.dir, "run.json"))
        saved = view.rows()[0].get("launch_env", config.get("launch_env"))
        env = environment()
        env["PATH"] = config.get("path") or env.get("PATH", "")
        if isinstance(saved, dict):
            for name in t3.LAUNCH_ENV:
                env.pop(name, None)
                if name in saved:
                    env[name] = saved[name]
        socket = env.get("CORTEX_ORCH_TMUX_SOCKET")
        command = ["tmux", *(["-L", socket] if socket else []), "has-session", "-t", f"={config['session']}"]
        return subprocess.run(command, env=env, capture_output=True, timeout=2).returncode == 0
    except Exception:  # Unknown is not up: /stop then says the run is not running.
        return False


def look(line, thread: str | None, prompt: list | None, bound: tuple | None, earlier: list, live,
         claimed: set | None = None) -> dict:
    """Ask T3 which thread this is and what is new in it. Runs beside the loop; `live` says whether its turn is
    still the open one, and one that is not writes nothing."""
    thread = thread or t3_sender.me(line)
    record = from_t3.read(thread)
    known = record and record["run"]
    lane = bound or (None if known else lane_of(thread))
    if bound and (folder := t3.run_dir(bound[0])) and t3.thread_of(folder, bound[1]) not in ("", thread):
        return {"thread": thread, "view": bound, "other": True}  # Another thread that shows the lane: only a view.
    if lane and lane[1] != "lead":
        return {"thread": thread, "view": lane, "other": False}
    if not lane and not known and not (record and (record["goal"] or record["seen"])):
        # A thread that a keeper opened, and nobody's record names now: words in a view start nothing.
        def told(one):
            return t3.ENGINE.fullmatch(t3.unmarked(str(one.get("text", "")).strip()))

        if shown := t3_sender.last_of(line, thread, told):
            return {"thread": thread, "view": (told(shown)[1], told(shown)[2]), "other": True}
    if record is None or record["heard"] is None:
        first = placed(line, thread, t3_sender.first_heard(line, thread, prompt), earlier)
        if not live():
            return {"thread": thread}
        with from_t3.changing(thread) as record:  # At once: what is lost now is found at the next look.
            if record["heard"] is None:
                record["heard"] = first
    record = from_t3.read(thread)
    after, gone, lost = t3_sender.resume_at(line, thread, record["seen"], record["heard"],
                                              None if claimed is None else prompt)
    said = REWOUND if gone or lost else None
    if lost:
        after = placed(line, thread, after, earlier)
        if after >= 0 and t3_sender.last_of(line, thread, lambda one: True, beforePosition=after + 1):
            said = LOST
    messages, row = t3_sender.read_row(line, thread, after, prompt, claimed)
    return {"thread": thread, "view": None, "lane": lane, "messages": messages, "project": row.get("projectId"),
            "rewound": said, "gone": gone, "claimed": claimed}


class Talk:
    """One session of a lead thread, or of a thread that may become one. It lasts as long as the agent does."""

    def __init__(self, agent, session: str):
        self.agent, self.session = agent, session
        self.open, self.ident, self.prompt, self.typed = False, None, [], False
        self.thread, self.run, self.bound = None, None, None
        self.line = self.peeker = None
        self.fetch = self.peek = None
        self.again = None          # When a failed look is made again.
        self.tries = 0             # Looks of this turn that failed.
        self.look_due = False
        self.fresh = True          # Whether the next look is the first of its prompt.
        self.todo: list = []
        self.files: dict = {}      # Attached files, by the id of the message they came with.
        self.command = None        # (Command, what it does, the message) while it goes on.
        self.card = None
        self.starting = "", []     # The words and files of the start that goes on.
        self.peek_at, self.peek_fails, self.behind = 0.0, 0, False
        self.owed: list = []       # To be said, for as long as there is no thread file to keep it in.
        self.unplaced: list = []   # What typed prompts said that no look has got to yet.
        self.turns = 0
        self.claimed: set = set()   # Messages that a typed prompt of this session was about.

    # -- the turn -------------------------------------------------------------
    def begin(self, ident, blocks: list, typed: bool, bound: tuple | None) -> None:
        servers = self.agent.servers.get(self.session, [])
        self.open, self.ident, self.prompt, self.typed, self.bound = True, ident, blocks, typed, bound
        self.line, self.peeker = t3_sender.Line(servers), t3_sender.Line(servers)
        self.tries, self.again, self.fresh, self.todo, self.files = 0, None, True, [], {}
        self.peek_at, self.peek_fails, self.behind = time.monotonic() + QUEUE, 0, False
        self.turns += 1
        if typed:
            self.unplaced = [*self.unplaced, set(t3.asked(blocks))][-20:]
        if bound:
            self.run = bound[0]
        # An engine line in a thread that has no file asks for no look: there is nothing of the user's to find.
        known = bound and (view := self.agent.view(bound[0])) and (thread := t3.thread_of(view.dir))
        self.look_due = bool(typed or not bound or known and os.path.isfile(from_t3.file_of(thread)))
        self.tell_owed()
        self.follow()

    def close(self):
        """The turn ends. Returns the prompt's id when no Turn holds it."""
        if self.card and self.card["stage"] in ("before", "shown"):
            kind, message = self.card["kind"], self.card["message"]
            self.say(UNCLOSED[kind])
            self.card = None
            if kind != "stop":
                self.done(message)
        if self.again is not None and self.tries:
            self.say(UNREAD)
        self.open, self.fetch, self.peek, self.again, self.look_due, self.todo = False, None, None, None, False, []
        ident, self.ident = self.ident, None
        return ident

    def cancelled(self) -> None:
        """Stop, or a message typed: it ends the turn and nothing else."""
        if not self.open:
            return
        if self.command and self.command[1] == "stop":
            self.say("The stop goes on.")
        elif self.card and self.card["kind"] == "stop" and self.card["stage"] == "proving":
            self.say(CHECKING)
        elif self.card and self.card["kind"] == "trust" and self.card["stage"] == "proving":
            self.say(CHECKING_TRUST)
        elif self.command or self.status_of_run() == "active":
            self.say(RUN_GOES_ON)
        elif self.typed and (self.fetch or self.todo or self.look_due or self.again is not None):
            self.say(NOT_YET)
        self.again = None

    def busy(self) -> bool:
        return bool(self.fetch or self.todo or self.command or self.card or self.look_due)

    def alive(self) -> bool:
        """Whether the loop has to tick for this talk."""
        return self.open or bool(self.command or self.card)

    def step(self) -> str | None:
        """Go on with the open turn. None while it goes on, "" for at once again, else why it ended."""
        if self.behind and not (self.fetch or self.todo):
            return "end_turn"  # What waits reaches us only once this turn is over.
        self.advance()
        turn = self.agent.turns.get(self.session)
        holds = self.busy() or self.again is not None
        if not turn:
            return None if holds else "end_turn"
        turn.hold = holds  # No question card while we are at something, and no "Done" before it.
        reason = turn.step()
        return reason if reason == "" or not holds else None

    def advance(self) -> None:
        if self.again is not None and time.monotonic() >= self.again:
            self.again, self.look_due = None, True
        if self.command or self.card:
            return
        if self.fetch:
            if not self.fetch.done():
                return
            fetch, self.fetch = self.fetch, None
            self.looked(fetch)
        while self.todo and not (self.command or self.card):
            message = self.todo.pop(0)
            try:
                self.handle(message)
            except Exception as exc:  # Never silently: what was not done is said.
                self.say(f"Not passed on: {t3.clean(f'{type(exc).__name__}: {exc}', 300)}. Send it again.")
                self.done(message)
        if self.look_due and not (self.todo or self.command or self.card):
            prompt, self.fresh = self.prompt if self.fresh or self.typed else None, False
            line, thread, bound, turn, typed = self.line, self.thread, self.bound, self.turns, self.typed
            earlier = self.unplaced[:-1] if self.typed else list(self.unplaced)
            claimed = set(self.claimed) if typed else None
            self.look_due = False
            self.fetch = Beside(lambda: look(line, thread, prompt, bound, earlier, lambda: turn == self.turns, claimed))

    def looked(self, fetch: Beside) -> None:
        if fetch.error:
            return self.unread(fetch.error)
        found, self.tries = fetch.result, 0
        self.thread, self.unplaced = found["thread"], []
        if found["view"]:
            self.run = None
            if self.typed:
                t3.show(self.session, t3.chunk(t3.only_a_view(found["view"], found["other"])))
            return None
        self.claimed = found["claimed"] or self.claimed
        with from_t3.changing(self.thread) as record:
            if self.session not in record["sessions"]:
                record["sessions"] = [*record["sessions"], self.session][-20:]
            record["cwd"] = record["cwd"] or self.agent.cwds.get(self.session)
            record["project"] = record["project"] or found["project"]
            if found["lane"] and not record["run"]:
                record["run"] = found["lane"][0]
            if found["gone"] and not record["run"]:  # Rewound before any run: what was taken back is no goal.
                record["goal"] = [one for one in record["goal"] if one.get("id") not in found["gone"]]
        self.run = record["run"]
        self.todo = found["messages"]
        people = [one for one in self.todo if one.get("createdBy") == "user"]
        if people and (files := t3_sender.attached(self.prompt, self.thread)):
            named = [one for one in people if "t3-context://" in str(one.get("text"))]
            self.files = {(named or people)[-1].get("messageId"): files}
            self.prompt = []  # Given once.
        self.tell_owed()
        if found["rewound"] and self.run and self.todo:
            self.say(found["rewound"])
        self.follow()
        return None

    def unread(self, error: Exception) -> None:
        if not isinstance(error, t3_sender.Unread):
            self.say(f"Nothing was passed on: {t3.clean(f'{type(error).__name__}: {error}', 300)}")
            return
        if not self.typed:
            return  # Nothing of the user's came with this prompt. The next one looks again.
        self.tries += 1
        if self.tries == 1:
            self.say(HOLDING)
        if self.tries <= TRIES:
            self.again = time.monotonic() + HELD * 2 ** (self.tries - 1)
        else:
            self.say(UNREAD)

    def follow(self) -> None:
        """Show the run in this turn, once the thread has one."""
        if not self.run:
            return
        self.agent.bound[self.session] = self.run, "lead"
        if not self.open or self.session in self.agent.turns or not (view := self.agent.view(self.run)):
            return
        turn = t3.Turn(self.agent, self.session, self.ident, view, "lead", self.agent.servers.get(self.session, []))
        turn.hold = True
        self.agent.turns[self.session], self.ident = turn, None
        self.agent.resume(turn)

    # -- saying ---------------------------------------------------------------
    def say(self, text: str) -> None:
        """In the open turn, else at the start of the next one."""
        if self.open:
            t3.show(self.session, t3.chunk(text + "\n\n"))
            return
        if self.thread:
            try:
                with from_t3.changing(self.thread) as record:
                    record["owed"] = [*record.get("owed", []), text][-5:]
                return
            except (OSError, ValueError):  # The thread's file is damaged: this process keeps it.
                pass
        self.owed.append(text)

    def tell_owed(self) -> None:
        owed, self.owed = self.owed, []
        # A thread without a file, as one that is only a view, gets none by being looked at.
        if self.thread and os.path.isfile(from_t3.file_of(self.thread)):
            try:
                with from_t3.changing(self.thread) as record:
                    owed = [*record.pop("owed", []), *owed]
            except (OSError, ValueError):
                pass  # The look says that the file cannot be read.
        for text in owed:
            self.say(text)

    def done(self, message: dict) -> None:
        """This message is dealt with."""
        with from_t3.changing(self.thread) as record:
            ident = t3_sender.ident_of(message)
            if ident and ident not in record["seen"]:
                record["seen"] = [*record["seen"], ident][-from_t3.SAID:]
            record["heard"] = message["position"]
            record.pop("tries", None)

    # -- one message ------------------------------------------------------------
    def status_of_run(self) -> str | None:
        """The run's status, "unknown" while its database cannot be read, None without a run."""
        view = self.run and self.agent.view(self.run)
        try:
            return view.rows()[0].get("status") if view else None
        except Exception:
            return "unknown"

    def handle(self, message: dict) -> None:
        view = self.run and self.agent.view(self.run)
        key = state = None
        if view:
            key = (t3.read_json(os.path.join(view.dir, "t3", "threads.json")).get("lanes", {}).get("lead") or {}).get("key")
            state = t3.lane_state(view.dir, "lead")
        kind, words = t3_sender.classify(message, key, state)
        if kind in (t3_sender.ANSWER, t3_sender.OURS, t3_sender.CARD) or \
                kind != t3_sender.USER and t3.unmarked(words.strip()).startswith(ENGINE_LINE):
            return self.done(message)
        asked = (from_t3.read(self.thread) or {}).get("trust_cards", [])  # All: the folder may have changed since.
        if words.strip().startswith(tuple(asked)):
            return self.done(message)  # A tap on a card of before a restart comes as words: they are nobody's goal.
        first = words.split(maxsplit=1)[0].lower() if words.split() else ""
        # Words that waited are still a command when they are one of the three and nothing else: code answers those.
        alone = words.strip().lower()
        if alone == first and first.startswith("$") and (first[1:] in t3_words.NOT_HERE or first[1:] in t3_words.skills()):
            first = alone = f"/{first[1:]}"  # A skill by itself is the same either way.
        command = COMMAND.fullmatch(first) and (kind in (t3_sender.USER, t3_sender.OTHER) or
                                                kind == t3_sender.WAITED and (alone in t3.COMMANDS or alone == first))
        if command:
            if first == "/stop":
                return self.ask_stop(message)
            if first in ("/status", "/needs-me"):
                self.say(self.answer(first, proved=kind in (t3_sender.USER, t3_sender.WAITED)))
                return self.done(message)
            skill, known = first[1:], t3_words.skills()
            if skill in known and (kind == t3_sender.USER or kind == t3_sender.WAITED and alone == first):
                return self.pass_on(message, self.with_skills(words, skill))
            if skill in t3_words.NOT_HERE and kind == t3_sender.USER:
                self.say(f"{first} is not for this thread: {t3_words.NOT_HERE[skill]}")
                return self.done(message)
            if kind == t3_sender.USER:
                self.say(UNKNOWN.format(word=first))
                return self.done(message)
        refusal = {t3_sender.OTHER: NOT_YOURS if self.run else NOT_STARTED, t3_sender.WAITED: WAITED,
                   t3_sender.LONG: LONG}.get(kind)
        if refusal:
            if kind == t3_sender.WAITED and COMMAND.fullmatch(first) and first[1:] in t3_words.skills():
                refusal = SKILL_WAITED.format(skill=first[1:])
            self.say(refusal)
            return self.done(message)
        return self.pass_on(message, self.with_skills(words))

    @staticmethod
    def with_skills(words: str, first: str = "") -> str:
        """The words, and under them the file of each skill picked in them. As the line for an attached file: what the
        engine adds is told apart from the user's words."""
        known = t3_words.skills()
        names = dict.fromkeys([*([first] if first else []), *t3_words.picked(words, known)])
        return "\n".join([words, *(f"(Skill picked in T3: read {known[name][0]} and follow it)" for name in names)])

    def answer(self, command: str, proved: bool = False) -> str:
        """/status and /needs-me, for whoever asks. Only a stored message of the user's own (`proved`) brings back a
        held card that two unproved taps put away, so that no agent can make it come again and again. One that waited
        is proof enough: T3 queues every command typed while the lead works, and a card settles nothing."""
        view = self.run and self.agent.view(self.run)
        if not view:
            return NO_RUN
        view.mark = None  # Read again: it was asked for.
        rows = view.rows()
        own = t3.started_here(view.dir)
        if command == "/status":
            config = t3.read_json(os.path.join(view.dir, "run.json"))
            now = t3_words.lead_now(self.lead_doing(view), time.time())
            said = t3_words.status(rows, lead=(config.get("orch") or {}).get("pool"), now=now)
            return t3.in_own_thread(said) if own else said
        if aside := view.dismissed():  # What was put aside comes back.
            kept = {} if proved else {key: one for key, one in aside.items() if one.get("how") == "chat"}
            t3.keep_file(view.dir, "dismissed.json", json.dumps(kept))
        said = t3_words.needs_me(rows)
        return t3.in_own_thread(said) if own else said

    @staticmethod
    def lead_doing(view) -> dict:
        """What the lead is at, {} when it is not at work or that cannot be told."""
        try:
            kv, _, panes = view.rows()
            pane = next((one for one in panes if one["name"] == kv.get("orch")), None)
            return t3.doing(view.transcript(pane)) if pane and pane["status"] == "busy" else {}
        except Exception:  # Only a help.
            return {}

    def busy_with(self) -> list[str]:
        """Said under words passed on while the lead is in one long call: it reads them only when that ends."""
        view = self.run and self.agent.view(self.run)
        found = self.lead_doing(view) if view else {}
        if not found or not found["tool"] or time.time() - found["since"] < LONG_CALL:
            return []
        return ["It is in the middle of something and reads this when that ends. /status says what it is doing."]

    def pass_on(self, message: dict, words: str) -> None:
        if self.run and t3.switched_off():
            self.say(from_t3.NOT_PASSED)
            return self.done(message)
        files = self.files.get(message.get("messageId"), [])
        if not words.strip() and not files:
            self.say("Nothing to pass on: the message has no words.")
            return self.done(message)
        if not self.run:
            return self.start(message, words, files)
        if not (view := self.agent.view(self.run)):
            self.say(GONE.format(run=self.run))
            return self.done(message)
        status = view.rows()[0].get("status")  # Busy raises, and is said: guessing could leave a stopped run lying.
        if status == "finished":
            if from_t3.read(self.thread).get("asked") == message.get("messageId"):  # Asked, and this agent's card is gone.
                self.say(UNCLOSED["carry"])
                return self.done(message)
            return self.ask("carry", message, words, files)
        return self.deliver(message, words, files, resume=status == "stopped")

    # -- the three commands -------------------------------------------------------
    def launch(self, kind: str, message: dict, args: list[str], data: dict, cwd: str = "/") -> None:
        try:
            self.command = Command(args, data, cwd), kind, message
        except OSError as exc:
            self.failed(f"{'Not stopped' if kind == 'stop' else 'Not passed on'}: the command did not start "
                        f"({t3.clean(exc.strerror or str(exc), 200)}).", message)

    def start(self, message: dict, words: str, files: list, trust: dict | None = None) -> None:
        """`trust` is what a proved tap said yes to, when the folder was not trusted yet."""
        self.starting = words, files
        body = "\n".join([words, *(f"(Attached in T3: {path})" for path in files)])
        ident = message["messageId"]
        with from_t3.changing(self.thread) as record:
            goal = [one for one in record["goal"] if isinstance(one, dict)]
            if all(one["id"] != ident for one in goal):
                goal.append({"id": ident, "text": body})
            if len("\n\n".join(one["text"] for one in goal).encode()) > from_t3.GOAL and len(goal) > 1:
                goal = goal[-1:]
                self.say("Your earlier messages are too long to keep as part of the goal: only this one is taken.")
            record["goal"] = goal[-50:]
        chosen = self.agent.choices.get(self.session, {})
        cwd = self.agent.cwds.get(self.session) or record["cwd"] or os.getcwd()
        args = ["start", "--from", "t3", "--stdin", "--cwd", cwd]
        if chosen.get("model") not in (None, "pane"):
            args += ["--orch", chosen["model"]]
        if chosen.get("workers") not in (None, "usual"):
            args += ["--max", chosen["workers"]]
        data = {"thread": self.thread, "project": record["project"], "session": self.session,
                "goal": "\n\n".join(one["text"] for one in record["goal"]),
                "messages": [one["id"] for one in record["goal"]], **({"trust": trust} if trust else {})}
        self.launch("start", message, args, data, cwd)

    def deliver(self, message: dict, words: str, files: list, resume: bool) -> None:
        if len(files) > from_t3.FILES:
            self.say(f"Only the first {from_t3.FILES} attached files are named to the lead.")
        data = {"message": message["messageId"], "text": words, "files": files[:from_t3.FILES], "resume": resume}
        self.launch("resume" if resume else "say", message,
                    ["say", "orch", "--from", "t3", "--run", self.run, "--stdin"], data)

    def failed(self, said: str, message: dict) -> None:
        """A command that died, not one that refused: the message is kept for another try, a few times."""
        with from_t3.changing(self.thread) as record:
            ident, count = record.get("tries") or [None, 0]
            count = count + 1 if ident == message.get("messageId") else 1
            record["tries"] = [message.get("messageId"), count]
        self.todo = []  # Order is kept: nothing after it goes before it. A turn opened since looks again.
        if count < TRIES:
            self.say(f"{said} It is tried again at your next message.")
        else:
            self.say(f"{said} Send it again if you still want it done.")
            self.done(message)

    def finished(self, command: Command, kind: str, message: dict, status: int, lines: list, crashed: bool) -> None:
        said = lines[0] if lines else f"the command failed with exit {status}"
        why = lines[-1] if lines else said
        if kind == "stop":
            # Cut off, the run may be marked stopped with its panes still up. The same stop again ends them.
            if crashed and command.count < TRIES:
                self.launch(kind, message, command.args, command.data)
                if self.command:
                    self.command[0].count = command.count + 1
                return
            self.say(t3.STOPPED if status == 0 else
                     said if not crashed and said.startswith("Not stopped") else
                     f"Not stopped: {(why if crashed else said).rstrip('.')}. Send /stop again.")
            if status == 0 and (turn := self.agent.turns.get(self.session)):
                turn.state["told"] = f"*{t3.STOPPED}*"  # Said: the end of the turn does not say it again.
            return
        if kind == "start":
            if status == 0:
                self.run = (from_t3.read(self.thread) or {}).get("run")
                self.say("\n".join(lines))
                if f"Run {self.run} is already there for this thread." in lines:
                    self.todo.insert(0, message)  # Somebody else's start: these words still have to reach its lead.
                else:
                    self.done(message)
                self.follow()
            elif status == BEING_STARTED:
                self.say(said)
                self.todo, self.look_due, self.again = [], False, time.monotonic() + HELD if self.open else None
            elif not crashed and (asked := (from_t3.read(self.thread) or {}).get("trust")):
                if self.open:
                    return self.ask("trust", message, *self.starting, about={**asked, "said": said})
                self.say(f"Not started: {from_t3.PROGRAMS[asked['agent']]} does not trust {asked['folder']} yet. Write here "
                         "to be asked about it.")
                self.done(message)
            elif not crashed:
                self.say(said if "Not started" in said else f"Not started. {said}")
                self.done(message)
            else:
                self.failed(f"Not started: {why}.", message)
            return
        if status == 0:
            if lines[:1] == ["already delivered"]:
                goal = (from_t3.read(self.thread) or {}).get("goal", [])
                if all(not isinstance(one, dict) or one["id"] != message.get("messageId") for one in goal):
                    self.say("Already passed on to the lead.")
            else:
                again = " The run is taken up again." if kind == "resume" else ""
                self.say("\n".join([f"Passed on to the lead.{again}", *lines[1:], *self.unsettled(message),
                                    *(self.busy_with() if kind == "say" else [])]))
            self.done(message)
        elif not crashed:
            self.say(f"Not passed on: {said}")
            self.done(message)
        else:
            self.failed(f"Not passed on: {why}.", message)

    def unsettled(self, message: dict) -> list[str]:
        """Said under words that name an open held question: typed words settle none, and "passed on" reads as if."""
        view = self.run and self.agent.view(self.run)
        try:
            items = (view.rows()[0].get("decisions") or {}) if view else {}
        except Exception:  # Busy: the line is only a help.
            return []
        words = str(message.get("text") or "")
        named = [key for key, item in items.items() if item.get("state") == "open" and item.get("kind") in t3.SCOPE_FIELDS
                 and re.search(rf"\b{re.escape(key)}\b", words, re.I)]
        return [f"{', '.join(named)} is still open: only a tap on its card settles it."] if named else []

    # -- the cards --------------------------------------------------------------
    def ask_stop(self, message: dict | None = None) -> None:
        """For a stored message, or for a /stop typed into a card's box, which stores none of its own."""
        status = self.status_of_run()
        if not self.run or not (view := self.agent.view(self.run)):
            self.say(NO_RUN)
        elif status == "unknown":
            self.say(BUSY)
        elif status != "active" and not (status == "stopped" and still_up(view)):
            self.say(NOT_RUNNING.format(run=self.run))
        else:
            if message:
                self.done(message)  # The card is what becomes of it: after a restart it is asked for anew.
            return self.ask("stop", message or {})
        return self.done(message) if message else None

    def command_at_card(self, word: str) -> None:
        if word == "/stop":
            self.ask_stop()
        else:
            self.say(self.answer(word))

    def ask(self, kind: str, message: dict, words: str = "", files: list | None = None, about: dict | None = None) -> None:
        """Show a card once T3 has said which requests wait already, so that ours can be told from them."""
        if about:  # There is no run yet, so no turn of one either.
            look = t3.Look(self.agent.servers.get(self.session, []), t3.before_a_card(self.thread))
            self.card = {"kind": kind, "message": message, "words": words, "files": files or [], "stage": "before",
                         "look": look, "closing": None, "about": about}
            return None
        self.follow()
        turn = self.agent.turns.get(self.session)
        if not turn:
            self.say(UNTAPPABLE[kind].format(run=self.run))
            return None if kind == "stop" else self.done(message)
        closing = None
        if form := turn.form:  # One card at a time: the question comes again after ours.
            note, servers, shown = f"{t3.WITHDRAWN}: put aside", turn.servers, form["message"]
            turn.withdrawing(shown, note)
            turn.form = None
            turn.state.pop("card", None)
            closing = Beside(lambda: t3.close_card(servers, shown, note))
        self.card = {"kind": kind, "message": message, "words": words, "files": files or [], "stage": "before",
                     "look": t3.Look(turn.servers, t3.before_a_card(self.thread)), "closing": closing}
        return None

    def show_trust(self) -> None:
        """The card that asks to trust the thread's folder. It belongs to no run, so nothing of one is written."""
        card, about = self.card, self.card["about"]
        text = "\n\n".join(filter(None, [
            f"{from_t3.PROGRAMS[about['agent']]} does not trust this folder yet. Trust it and start the run?",
            t3.fenced(about["folder"]),
            f"The run works in:\n{t3.fenced(about['cwd'])}" if about["cwd"] != about["folder"] else "",
            f"{t3.tame(about['brings'], 6000)} Trusting the folder lets such files run and set permissions. "
            f"{from_t3.PROGRAMS[about['agent']]} remembers it for this folder."]))
        with from_t3.changing(self.thread) as record:
            record["trust_cards"] = [*(one for one in record.get("trust_cards", []) if one != text), text][-10:]
        form = {"control": "trust", "key": "trust", "text": text, "message": text, "yes": CARDS["trust"][0]}
        ident = form["ident"] = self.agent.expect("", self.session, form)
        self.send_card(ident, text, "trust")
        card.update(stage="shown", form=form, look=None,
                    finder=t3.Look(self.agent.servers.get(self.session, []), t3.request_of(text, set(card["look"].result))))

    def send_card(self, ident: str, text: str, kind: str) -> None:
        yes, about, no, other = CARDS[kind]
        choices = [{"const": label, "title": label, "description": more} for label, more in ((yes, about), (no, other))]
        t3.send({"id": ident, "method": "elicitation/create", "params": {
            "sessionId": self.session, "mode": "form", "message": text,
            "requestedSchema": {"type": "object", "properties": {
                "answer": {"type": "string", "title": {"stop": "Stop", "carry": "Carry on", "trust": "Trust"}[kind],
                           "oneOf": choices}}}}})

    def show_card(self, turn) -> None:
        card, view = self.card, turn.view
        view.mark = None
        kv, tasks, _ = view.rows()
        name = t3.clean(view.name, 80)
        if card["kind"] == "stop":
            working = ", ".join(f"T{one['num']}" for one in tasks if one["status"] == "running")
            now = (f"Working now: {working}. What they have done" if working else
                   "No task is working now. What was done")
            if kv.get("status") == "stopped":
                now = "It is marked stopped, but its panes are still up. What was done"
            text = f"Stop run {name}? {now} so far is kept, and writing here takes the run up again."
        else:
            text = f"Run {name} is finished. Take it up again with what you just wrote?"
        yes, _, no, _ = CARDS[card["kind"]]
        form = {"control": card["kind"], "key": card["kind"], "text": text, "message": text, "answerable": False,
                "names": {yes: yes, no: no}, "yes": yes, "life": kv.get("life", 0)}
        known = {*card["look"].result, *(one.get("request") for one in turn.state.get("forms", []))}
        turn.state["forms"] = [*[one for one in turn.state.get("forms", []) if one["message"] != text], form][-10:]
        turn.state["card"], turn.state["control"] = text, form
        turn.form = form
        turn.save()  # Before it is sent: whoever comes next has to know that it may be on screen.
        if card["kind"] == "carry":
            with from_t3.changing(self.thread) as record:
                record["asked"] = card["message"]["messageId"]
        ident = form["ident"] = self.agent.expect(view.name, self.session, form)
        self.send_card(ident, text, card["kind"])
        card.update(stage="shown", form=form, finder=t3.Look(turn.servers, t3.request_of(text, known)), look=None)

    def answered(self, form: dict, reply: dict) -> None:
        """What T3 says to one of our cards."""
        card, result = self.card, reply.get("result") or {}
        action = result.get("action")
        if not card or card.get("form") is not form:
            if action == "accept":
                self.say(UNCLOSED[form["control"]])
            return
        turn = self.agent.turns.get(self.session)
        if turn and turn.form is form:
            turn.form = None
            turn.state.pop("card", None)
            turn.save()
        if action == "accept" and str((result.get("content") or {}).get("answer") or "") == form["yes"]:
            card["stage"] = "proving"
            return
        self.card = None
        if action == "cancel":
            self.say(UNCLOSED[card["kind"]])
        else:
            self.say({"stop": "The run goes on.", "carry": "Left as it is: your message is not passed on.",
                      "trust": "Not started, and the folder is not trusted. What you wrote is kept: write here again to be "
                               "asked again."}[card["kind"]])
        if card["kind"] != "stop":
            self.done(card["message"])
        typed = str((result.get("content") or {}).get("answer__other") or "").split()
        if action == "accept" and typed and typed[0].lower() in t3.COMMANDS:
            self.command_at_card(typed[0].lower())

    def card_step(self) -> None:
        card = self.card
        kind = card["kind"]
        if card["stage"] == "before":
            turn = self.agent.turns.get(self.session)
            if not self.open or not (turn or kind == "trust") or not card["look"].done() \
                    or card["closing"] and not card["closing"].done():
                return
            if card["look"].result is None:
                self.card = None
                self.say(f"Not started. {card['about']['said']}" if kind == "trust" else UNTAPPABLE[kind].format(run=self.run))
                if kind != "stop":
                    self.done(card["message"])
                return
            self.show_trust() if kind == "trust" else self.show_card(turn)
        elif card["stage"] == "proving":
            form, finder = card["form"], card["finder"]
            if card["look"] is None:
                if not finder.done():
                    return
                if finder.result:
                    card["look"] = t3.Look(self.agent.servers.get(self.session, []),
                                           t3.records(self.thread, [finder.result]))
                    return
            elif not card["look"].done():
                return
            record = (card["look"].result or [None])[0] if card["look"] else None
            self.card = None
            if not card["look"] or t3.unproven(record, form["message"], form["yes"]):
                self.say(UNPROVED[kind])
                if kind != "stop":
                    self.done(card["message"])
            elif kind == "stop":
                self.launch("stop", card["message"], ["stop", self.run, "--from", "t3", "--stdin"],
                            {"life": form["life"], "request": finder.result})
            elif kind == "trust":
                tapped = {name: card["about"][name] for name in ("agent", "folder", "digest")}
                self.start(card["message"], card["words"], card["files"], {**tapped, "request": finder.result})
            else:
                self.deliver(card["message"], card["words"], card["files"], resume=True)

    # -- beside the turn ------------------------------------------------------------
    def poll(self) -> None:
        """What goes on whether or not a turn is open."""
        if self.command:
            command, kind, message = self.command
            if ended := command.ended():
                self.command = None
                self.finished(command, kind, message, *ended)
            elif not command.told and time.monotonic() - command.since >= SLOW:
                command.told = True
                what = {"start": "The start", "stop": "The stop"}.get(kind, "Passing it on")
                self.say(f"{what} takes longer than {SLOW:g} s and goes on. You are told here what became of it.")
        if self.card:
            self.card_step()
        if self.open:
            self.watch_queue()

    def watch_queue(self) -> None:
        """While a turn is open, what is typed with a slash, or sent by an agent, waits where we cannot see it."""
        if self.peek:
            if not self.peek.done():
                return
            peek, self.peek = self.peek, None
            if peek.error:
                self.peek_fails += 1
                self.peek_at = time.monotonic() + 6 * QUEUE
                return
            self.peek_at = time.monotonic() + QUEUE
            self.behind = self.behind or peek.result
            return
        if self.peek_fails < TRIES and time.monotonic() >= self.peek_at and self.thread \
                and os.path.isfile(from_t3.file_of(self.thread)):
            line = self.peeker
            self.peek = Beside(lambda: t3_sender.queue_waits(line))
