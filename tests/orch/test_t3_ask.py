"""What the run needs from the user, asked as a form in the lead's thread. T3, its MCP server and `decide` are stand-ins."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))  # So `-m unittest tests.orch.test_t3_ask` finds them too.
from test_t3 import SCRIPTS, Case, Client, said, words, write
from test_t3_keeper import KeeperCase, until

sys.path.insert(0, str(SCRIPTS))

import t3  # noqa: E402

# T3's `t3_pending_request`. What is on screen is in the file FAKE_PENDING. FAKE_MCP: ok, refuse or hang.
BRIDGE = """
import json, os, sys, time
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    result = {}
    if message["method"] == "tools/call":
        arguments = message["params"]["arguments"]
        with open(os.environ["FAKE_LOG"], "a") as log:
            log.write(json.dumps(message["params"]) + "\\n")
        if os.environ["FAKE_MCP"] == "hang":
            time.sleep(60)
        with open(os.environ["FAKE_PENDING"]) as handle:
            pending = json.load(handle)
        if arguments.get("action") == "list":
            found = {"requestIds": list(pending)}
        elif arguments.get("action") == "read":
            found = {"requestId": arguments["requestId"],
                     "questions": [{"id": "answer", "question": pending[arguments["requestId"]]}]}
        else:
            found = {"sequence": 1}
        result = {"isError": os.environ["FAKE_MCP"] == "refuse", "content": [{"type": "text", "text": json.dumps(found)}],
                  "structuredContent": found}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""

# `cortex orch decide KEY --from t3 --run RUN --stdin`, as its contract says. FAKE_DECIDE: ok, fail, hang or late.
DECIDE = """
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
import store
key, run_name = sys.argv[2:4]
answer = sys.stdin.read()
mode = open(os.environ["FAKE_MODE"]).read()
with open(os.environ["FAKE_DECIDED"], "a") as log:
    log.write(json.dumps({"key": key, "run": run_name, "answer": answer, "argv": sys.argv, "env": sorted(os.environ)}) + "\\n")
if mode == "hang":
    time.sleep(60)
if mode == "fail":
    sys.exit("The database is locked.")
run = store.Run(store.home() / run_name)
with run.tx():
    known = run.get("decisions")
    if mode == "late":
        known[key].update(state="settled", by="user", answer="Red")
    item = known[key]
    if item["state"] == "settled":
        run.set("decisions", known)
        run.met(key)
        print(f"{key} is already settled by {item['by']}: {item['answer']}")
        mode = "late"  # A refusal exits 1.
    else:
        item.update(state="settled", by="user", via="t3", answer=answer)
        run.set("decisions", known)
        run.met(key)
if mode == "late":
    sys.exit(1)
"""

OPTIONS = ["Red: for it is loud, against it tires, limits none", "Blue: for it is calm, against it hides, limits none"]


class Screen(Client):
    """T3's side, which also keeps the forms it was sent."""

    def __init__(self, case, **env):
        code = (f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import t3\n"
                f"t3.decide_command = lambda key, run: [sys.executable, {str(case.temp / 'decide.py')!r}, "
                f"{str(SCRIPTS)!r}, key, run]\n"
                "import os\n"
                "def die(*args): raise SystemExit\n"
                "if os.environ.get('FAKE_DIE'): t3.start_decide = die\n"
                "t3.main([])")
        self.asked, self.pending = [], {}
        super().__init__(case, [sys.executable, "-c", code], **env)

    def shown(self):
        (self.case.temp / "pending").write_text(json.dumps(self.pending))

    def take(self, seconds):
        message = super().take(seconds)
        if message and message.get("method") == "elicitation/create":
            self.asked.append(message)
            self.pending[message["id"]] = message["params"]["message"]
            self.shown()
        return message

    def form(self, number=1, seconds=10):
        end = time.monotonic() + seconds
        while len(self.asked) < number:
            self.case.assertLess(time.monotonic(), end, f"no form {number}: {self.text()!r}")
            self.take(0.05)
        return self.asked[number - 1]

    def result(self, form, **result):
        if result.get("action") != "cancel":
            self.pending.pop(form["id"], None)
            self.shown()
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": form["id"], "result": result}) + "\n")
        self.proc.stdin.flush()

    def pick(self, form, **content):
        self.result(form, action="accept", content=content)

    def quiet(self, number, seconds=1.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.take(0.05)
        self.case.assertEqual(number, len(self.asked), [one["params"]["message"] for one in self.asked])


class AskCase(Case):
    def setUp(self):
        super().setUp()
        (self.temp / "bridge.py").write_text(BRIDGE)
        (self.temp / "decide.py").write_text(DECIDE)
        (self.temp / "mode").write_text("ok")
        (self.temp / "pending").write_text("{}")
        self.stand_ins()
        write(self.lead, said(words("hello")))

    def stand_ins(self):
        self.env.update(FAKE_MODE=str(self.temp / "mode"), FAKE_DECIDED=str(self.temp / "decided"),
                        FAKE_PENDING=str(self.temp / "pending"), CORTEX_ORCH_T3_DECIDE="3")

    # -- the run ---------------------------------------------------------
    def kv(self, key, default=None):
        run = self.run_state()
        found = run.get(key, default)
        run.db.close()
        return found

    def need(self, key, text):
        self.db("needs", {**self.kv("needs", {}), key: text})

    def met(self, key):
        self.db("needs", {name: text for name, text in self.kv("needs", {}).items() if name != key})

    def question(self, key="Q1", kind="taste", pick="Blue", asked=1.0, **more):
        item = {"question": f"Which colour for {key}?", "only_you": "It is your taste.", "state": "open", "asked": asked,
                "options": OPTIONS, "pick": pick, "why": "It is calm.", "undo": "Repaint, an hour.", **more}
        if kind:
            item["kind"] = kind
        self.db("decisions", {**self.kv("decisions", {}), key: item})
        self.need(key, f"{item['question']} What rests on it waits; other work goes on.")

    def settle(self, key, answer="Red", by="user"):
        known = self.kv("decisions")
        known[key].update(state="settled", by=by, answer=answer)
        self.db("decisions", known)
        self.met(key)

    def decided(self):
        path = self.temp / "decided"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def mode(self, text):
        (self.temp / "mode").write_text(text)

    def screen(self, **env):
        screen = Screen(self, **env)
        session = screen.new()
        return screen, session

    def start(self, **env):
        screen, session = self.screen(**env)
        return screen, session, screen.prompt(session, self.line())

    def servers_calls(self):
        return [call["arguments"] for call in self.calls()]

    def responded(self, screen, number=1):
        until(self, lambda: sum(one.get("action") == "respond" for one in self.servers_calls()) >= number, "a form closed")
        return [one for one in self.servers_calls() if one.get("action") == "respond"][number - 1]


def options(form):
    return form["params"]["requestedSchema"]["properties"]["answer"]["oneOf"]


class Shown(AskCase):
    def test_a_question_is_a_form_with_the_recommended_first_and_no_secret(self):
        token = "ghp_" + "a1B2" * 8
        self.question(question=f"Use {token} or not?", options=[OPTIONS[0], f"Blue: for {token}, against it, limits none"])
        screen, _, ident = self.start()
        form = screen.form()
        params = form["params"]
        self.assertEqual("form", params["mode"])
        self.assertNotIn(token, json.dumps(form))
        for part in ("Q1 · Use [redacted] or not · run job-1225-000000 needs your answer.", "Why it is yours: It is your taste.", "Recommended: Blue",
                     "Because: It is calm.", "To undo: Repaint", "Other work goes on."):
            self.assertIn(part, params["message"])
        self.assertNotIn("cortex orch", params["message"])
        self.assertEqual([("Blue", "Blue (recommended)"), ("Red", "Red")], [(one["const"], one["title"]) for one in options(form)])
        self.assertEqual("for it is loud, against it tires, limits none", options(form)[1]["description"])
        self.assertIn("answer__other", params["requestedSchema"]["properties"])
        self.assertNotIn("required", params["requestedSchema"])
        screen.still_open(ident)

    def test_a_pick_that_is_no_option_is_put_first(self):
        self.question(pick="Neither, wait a week")
        screen, _, _ = self.start()
        self.assertEqual("Neither, wait a week (recommended)", options(screen.form())[0]["title"])
        self.assertEqual(3, len(options(screen.form())))

    def test_the_question_that_holds_up_most_comes_first_then_the_oldest_then_other_needs(self):
        self.need("engine", "The supervisor keeps dying. See log.md in the run folder, then: cortex orch resume")
        self.question("Q1", asked=2.0)
        self.question("Q2", asked=1.0)
        self.question("Q3", asked=3.0)
        self.task(1, status="queued")
        self.db("rests.1", ["Q3"])
        view = t3.View(str(self.dir))
        self.assertEqual(["Q3", "Q2", "Q1", "engine"], [one["key"] for one in view.wanted()])
        self.assertEqual(["T1"], view.wanted()[0]["waiting"])

    def test_what_may_not_be_answered_has_one_choice_and_never_reaches_decide(self):
        cases = [("Q1", "spend", None), ("Q2", None, None), ("D1", "taste", f'cortex orch decide D1 "..." --run {self.dir.name}')]
        screen, session = self.screen()
        number = 0
        for key, kind, command in cases:
            self.db("needs", {})
            if key == "D1":
                self.db("decisions", {})
                self.need(key, "The judges split.")
            else:
                self.question(key, kind=kind)
            ident = screen.prompt(session, self.line())
            number += 1
            form = screen.form(number)
            message = form["params"]["message"]
            only = "I will answer in the chat" if key.startswith("Q") else "I will see to it"
            self.assertEqual([only], [one["const"] for one in options(form)])
            self.assertNotIn("answer__other", form["params"]["requestedSchema"]["properties"])
            self.assertIn("agent you talk to", message)
            if command:  # Plain words first, the command last.
                self.assertTrue(message.endswith(f"Last resort, in a terminal:\n\n```bash\n{command}\n```"), message)
            else:  # A question is answered in the chat: no command.
                self.assertNotIn("cortex orch", message)
                self.assertIn(f"your answer in plain words, and that it is for {key}.", message)
            screen.pick(form, **({"answer": "Blue"} if number % 2 else {"answer__other": "yes, do it"}))
            screen.until(f"{key} is left with you")
            screen.reply(ident)
        screen.quiet(3)
        self.assertEqual([], self.decided())

    def test_the_other_needs_say_it_in_plain_words_and_name_their_command_last(self):
        run = self.dir.name
        self.db("trust", {"/srv/a b": {"codex": ["/srv/a b"]}})
        for key, text, command in (
                ("codex", "codex is signed out", "codex login"),
                ("orch", "The orch was closed. `cortex orch resume` starts a new one.", f"cortex orch resume {run}"),
                ("engine", "Try: cortex orch stop, then cortex orch resume", f"cortex orch stop {run}\ncortex orch resume {run}"),
                ("w1", "w1 is showing a dialog. Answer it: cortex orch attach", f"cortex orch attach {run}"),
                ("trust /srv/a b", "Work is queued there", "cd '/srv/a b' && codex")):
            _, kept = t3.make_form(run, {"key": key, "text": text, "item": {}, "waiting": []}, self.kv("trust"))
            self.assertTrue(kept["message"].endswith(f"Last resort, in a terminal:\n\n```bash\n{command}\n```"), key)
            self.assertIn("agent you talk to", kept["message"].split("Last resort")[0])
            self.assertFalse(kept["answerable"])


class RightRunRightOption(AskCase):
    def form_of(self, options, pick):
        item = {"state": "open", "kind": "taste", "question": "Which?", "options": options, "pick": pick}
        params, kept = t3.make_form("job", {"key": "Q1", "text": "Which?", "item": item, "waiting": []}, {})
        return params["requestedSchema"]["properties"]["answer"]["oneOf"], kept["names"]

    def test_a_link_to_a_run_is_never_what_is_bound(self):
        link = self.dir.parent / "latest"
        link.unlink(missing_ok=True)
        link.symlink_to(self.dir.name)
        (self.dir / "t3").mkdir(exist_ok=True)
        t3.save(str(self.dir), "lead", {"sessions": ["s"]})
        with patch.dict(os.environ, CORTEX_ORCH_HOME=str(self.dir.parent)):
            self.assertIsNone(t3.run_dir("latest"))
            with patch.object(t3.os, "listdir", side_effect=lambda path, real=os.listdir: sorted(real(path), key=lambda n: n != "latest")):
                self.assertEqual((self.dir.name, "lead"), t3.bound_to("s"))
        self.assertEqual(self.dir.name, t3.View(str(link)).name)

    def test_a_colon_inside_a_name_does_not_end_it(self):
        for first, second in (("10:00", "10:30"), ("http://localhost:3000", "http://build.lan:3000")):
            choices, names = self.form_of([f"{first}: for calm, against late", f"{second}: for calm, against late"], second)
            self.assertEqual([second, first], [one["const"] for one in choices])
            self.assertEqual([second, first], list(names.values()))

    def test_names_of_an_older_record_that_tell_nothing_apart_record_the_whole_option(self):
        options = ["Postgres: managed, for ease", "Postgres: own server, for price", ": no name, for nothing"]
        choices, names = self.form_of(options, "")
        self.assertEqual(options, [names[one["const"]] for one in choices])

    def test_an_exact_name_is_the_pick_before_one_that_differs_in_case(self):
        options = ["rust: the old tool, for calm", "Rust: the language, for safety"]
        self.assertEqual("Rust", self.form_of(options, "Rust")[0][0]["const"])
        self.assertEqual("rust", self.form_of(options[:1], "RUST")[0][0]["const"])
        self.assertEqual("RUST", self.form_of(options, "RUST")[0][0]["const"])

    def test_a_secret_after_the_colon_is_cleaned_before_the_option_is_split(self):
        choices, names = self.form_of(["db_password: hunter2hunter2 for the old login", "new: for a fresh login"], "new")
        self.assertNotIn("hunter2", json.dumps(choices))
        self.assertEqual(["new", "db_password"], list(names.values()))

    def test_files_written_just_now_are_read_again(self):
        view = t3.View(str(self.dir))
        with patch.object(t3, "stamp", return_value=(time.time_ns(), 1)):  # A commit that leaves the mark as it was.
            view.rows()
            self.db("status", "paused")
            self.assertEqual("paused", view.rows()[0]["status"])
        with patch.object(t3, "stamp", return_value=(1, 1)):  # Old files are not read again.
            view.rows()
            self.db("status", "active")
            self.assertEqual("paused", view.rows()[0]["status"])

    def test_an_answer_holding_the_wrapper_is_kept_whole_wrapped_or_not(self):
        state = {"forms": [{"message": "**Q1** which?"}]}
        answer = "Use the <user_request>tag</user_request> colour"
        for sent in (f"**Q1** which?\n{answer}", f"context\n<user_request>\n**Q1** which?\n{answer}\n</user_request>"):
            found = t3.old_card(state, t3.asked([{"type": "text", "text": sent}]))
            self.assertEqual(answer, found and found[1], sent)

    def test_a_run_that_was_cut_off_is_told_to_resume(self):
        one = {"key": "engine", "text": "The run was cut off and cannot go on: tmux is not installed.", "item": {}}
        self.assertIn("cortex orch resume job", t3.command_block("job", one, {}))


class Answered(AskCase):
    def test_an_option_is_recorded_under_its_own_name_and_the_thread_says_so(self):
        self.question()
        screen, _, ident = self.start(CORTEX_ORCH_PANE="w9", CORTEX_ORCH_RUN=str(self.dir), TMUX="x", TMUX_PANE="%1")
        screen.pick(screen.form(), answer="Red")
        screen.until("Recorded: Q1, answered in T3: Red")
        [call] = self.decided()
        self.assertEqual(("Q1", self.dir.name, "Red"), (call["key"], call["run"], call["answer"]))
        self.assertFalse({"CORTEX_ORCH_PANE", "CORTEX_ORCH_RUN", "TMUX", "TMUX_PANE"} & set(call["env"]))
        self.assertEqual("end_turn", screen.reply(ident)["stopReason"])

    def test_the_command_is_the_contracts(self):
        command = t3.decide_command("Q1", "job")
        self.assertEqual([str(SCRIPTS / "orch.py"), "decide", "Q1", "--from", "t3", "--run", "job", "--stdin"], command[1:])

    def test_typed_text_is_recorded_as_typed_also_when_it_equals_a_name(self):
        for typed in ("Green, with a stripe", "Blue (recommended)"):
            self.db("needs", {})
            self.question()
            screen, _, _ = self.start()
            screen.pick(screen.form(), answer__other=typed)
            screen.until(f"answered in T3: {typed}")
            self.assertEqual(typed, self.decided()[-1]["answer"])

    def test_nothing_chosen_is_asked_again_and_never_taken_as_the_advice(self):
        self.question()
        screen, _, _ = self.start()
        screen.pick(screen.form(), answer__other="  ")
        screen.form(2)
        self.assertEqual([], self.decided())

    def test_two_questions_one_after_the_other_each_answer_to_its_own_key(self):
        self.question("Q1", asked=1.0)
        self.question("Q2", asked=2.0)
        screen, _, ident = self.start()
        first = screen.form()
        screen.quiet(1)
        screen.pick(first, answer="Red")
        second = screen.form(2)
        screen.pick(second, answer="Blue")
        screen.reply(ident)
        self.assertEqual([("Q1", "Red"), ("Q2", "Blue")], [(one["key"], one["answer"]) for one in self.decided()])
        self.assertNotEqual(first["id"], second["id"])

    def test_a_command_that_fails_or_hangs_is_told_and_the_question_asked_again(self):
        for mode, why in (("fail", "The database is locked"), ("hang", "no answer from the command in 3s")):
            self.db("needs", {})
            self.question()
            self.mode(mode)
            screen, _, ident = self.start()
            screen.pick(screen.form(), answer="Red")
            screen.until(f"Not recorded: {why}", 10)
            self.assertIn("Q1 is still open", screen.text())
            self.mode("ok")
            screen.pick(screen.form(2), answer="Red")
            screen.until("Recorded: Q1")
            screen.reply(ident)

    def test_a_refusal_says_it_came_late_and_what_the_answer_is(self):
        self.question()
        self.mode("late")
        screen, _, ident = self.start()
        screen.pick(screen.form(), answer="Blue")
        screen.until("Not recorded: Q1 is already settled by user: Red.")
        screen.reply(ident)
        screen.quiet(1)

    def test_a_hanging_command_does_not_hold_the_loop(self):
        self.question()
        self.mode("hang")
        screen, _, _ = self.start()
        screen.pick(screen.form(), answer="Red")
        write(self.lead, said(words("still shown")))
        screen.until("still shown", 2)


class Withdrawn(AskCase):
    def test_a_question_settled_elsewhere_closes_its_form_and_the_turn_goes_on_to_the_next(self):
        self.question("Q1", asked=1.0)
        self.question("Q2", asked=2.0)
        screen, _, ident = self.start()
        first = screen.form()
        self.settle("Q1")
        answered = self.responded(screen)
        self.assertTrue(answered["answers"]["answer"].startswith("Withdrawn by Panoptes: Q1"))
        screen.pick(first, answer__other=answered["answers"]["answer"])
        self.assertIn("Q2 · ", screen.form(2)["params"]["message"])
        screen.still_open(ident)
        self.assertEqual([], self.decided())

    def test_a_need_that_is_met_closes_its_form_and_a_less_urgent_question_keeps_its_own(self):
        self.question("Q1", asked=2.0)
        screen, _, ident = self.start()
        first = screen.form()
        self.question("Q2", asked=1.0)
        screen.quiet(1)
        self.assertEqual([], self.calls())
        self.met("Q1")
        screen.pick(first, answer__other=self.responded(screen)["answers"]["answer"])
        self.assertIn("Q2 · ", screen.form(2)["params"]["message"])

    def test_a_click_at_the_same_moment_still_goes_to_decide_for_its_own_key(self):
        self.question("Q1", asked=1.0)
        self.question("Q2", asked=2.0)
        screen, _, _ = self.start()
        first = screen.form()
        self.settle("Q1")
        self.responded(screen)
        screen.pick(first, answer="Blue")
        screen.until("Not recorded: Q1 is already settled by user: Red.")
        self.assertEqual([("Q1", "Blue")], [(one["key"], one["answer"]) for one in self.decided()])
        self.assertIn("Q2 · ", screen.form(2)["params"]["message"])

    def test_a_form_that_cannot_be_closed_ends_the_turn(self):
        for mode, limit in (("refuse", "30"), ("hang", "1")):  # A refusal ends it at once, not at the limit.
            self.db("needs", {})
            self.question()
            self.mcp = mode
            screen, _, ident = self.start(CORTEX_ORCH_T3_LIMIT=limit)
            screen.form()
            self.settle("Q1")
            self.assertEqual("end_turn", screen.reply(ident)["stopReason"], mode)
            self.assertNotIn("card", self.state())
            self.assertIn("the form stayed open", self.state()["error"], "ended for the failure, not for the silence")

    def test_a_close_that_t3_never_confirms_ends_the_turn(self):
        self.question()
        screen, _, ident = self.start(CORTEX_ORCH_T3_LIMIT="1")
        screen.form()
        self.settle("Q1")
        self.assertEqual("end_turn", screen.reply(ident)["stopReason"])


class Dismissed(AskCase):
    def stop(self, screen, session, form, ident):
        screen.result(form, action="cancel")
        screen.send("session/cancel", {"sessionId": session})
        self.assertEqual("cancelled", screen.reply(ident)["stopReason"])

    def test_stop_keeps_the_form_away_until_the_user_types(self):
        self.question()
        screen, session, ident = self.start()
        self.stop(screen, session, screen.form(), ident)
        self.assertEqual([], t3.View(str(self.dir)).due())
        self.assertEqual("open", self.kv("decisions")["Q1"]["state"])
        screen.prompt(session, self.line())
        screen.quiet(1)
        screen.prompt(session, "what now?")
        self.assertIn("Q1 · ", screen.form(2)["params"]["message"])

    def test_another_need_brings_a_stopped_form_back(self):
        self.question()
        screen, session, ident = self.start()
        self.stop(screen, session, screen.form(), ident)
        self.need("orch", "The orch is idle.")
        screen.prompt(session, self.line())
        self.assertIn("Q1 · ", screen.form(2)["params"]["message"])

    def test_the_terminal_choice_stays_until_the_text_changes(self):
        self.need("orch", "The orch is idle.")
        screen, session, ident = self.start()
        screen.pick(screen.form(), answer="I will see to it")
        screen.reply(ident)
        self.need("w1", "w1 is showing a dialog.")
        screen.prompt(session, self.line())
        self.assertIn("w1 · ", screen.form(2)["params"]["message"])
        self.met("w1")
        screen.pick(screen.asked[1], answer__other=self.responded(screen)["answers"]["answer"])
        self.need("orch", "The orch keeps failing.")
        screen.prompt(session, self.line())
        self.assertIn("orch · ", screen.form(3)["params"]["message"])

    def test_a_need_that_was_met_and_comes_again_is_asked_again(self):
        self.need("orch", "The orch is idle.")
        screen, session, ident = self.start()
        screen.pick(screen.form(), answer="I will see to it")
        screen.reply(ident)
        self.met("orch")
        screen.reply(screen.prompt(session, self.line()))
        self.need("orch", "The orch is idle.")
        screen.prompt(session, self.line())
        self.assertIn("orch · ", screen.form(2)["params"]["message"])

    def test_t3_going_down_is_no_dismissal(self):
        self.question()
        screen, session, _ = self.start()
        screen.result(screen.form(), action="cancel")
        screen.proc.stdin.close()
        screen.proc.wait(timeout=5)
        self.assertEqual(["Q1"], [one["key"] for one in t3.View(str(self.dir)).due()])
        self.assertEqual(screen.asked[0]["params"]["message"], self.state()["card"])


class Restarted(AskCase):
    def killed(self):
        self.question()
        screen, session, _ = self.start()
        message = screen.form()["params"]["message"]
        time.sleep(0.2)
        screen.proc.send_signal(signal.SIGKILL)
        screen.proc.wait()
        again = Screen(self)
        again.pending = dict(screen.pending)  # The card is still on screen.
        again.shown()
        again.load(session)
        return again, session, message

    def test_the_old_card_is_closed_before_the_question_is_asked_again_and_its_echo_is_swallowed(self):
        screen, session, message = self.killed()
        ident = screen.prompt(session, self.line())
        form = screen.form()
        actions = [one["action"] for one in self.servers_calls()]
        self.assertEqual(["list", "read", "respond"], actions)
        text = self.responded(screen)["answers"]["answer"]
        screen.pending = {form["id"]: form["params"]["message"]}
        screen.shown()
        screen.result(form, action="cancel")
        screen.send("session/cancel", {"sessionId": session})
        screen.reply(ident)
        screen.prompt(session, f"<user_request>\n{message}\n{text}\n</user_request>")
        screen.quiet(1)
        self.assertNotIn("only a view", screen.text())
        self.assertEqual([], self.decided())

    def test_a_click_on_the_old_card_is_the_answer(self):
        screen, session, message = self.killed()
        screen.prompt(session, f"{message}\nRed")
        screen.until("Recorded: Q1, answered in T3: Red")
        self.assertNotIn("only a view", screen.text())
        screen.quiet(0)

    def test_text_that_only_resembles_a_card_changes_nothing(self):
        self.question()
        screen, session, ident = self.start()
        form = screen.form()
        message = form["params"]["message"]
        screen.pick(form, answer__other=" ")
        screen.result(screen.form(2), action="cancel")
        screen.send("session/cancel", {"sessionId": session})
        screen.reply(ident)
        for typed in (f"{message[:-1]}\nRed", f"see: {message}\nRed", message, "Red", f"{message} Red"):
            screen.prompt(session, typed)
            screen.until("T3 did not say who sent this")
        self.assertEqual([], self.decided())


class Lost(AskCase):
    """An agent that dies with an answer in hand: it is on record, so the next one sees it through."""

    def test_a_late_answer_is_saved_without_overwriting_the_new_turn(self):
        self.question()
        view = t3.View(str(self.dir))
        old, new = t3.Agent(), t3.Agent()
        old.views[view.name] = new.views[view.name] = view
        with patch.object(t3, "send"), patch.object(old, "record"):
            turn = old.turns["old"] = t3.Turn(old, "old", 1, view, "lead", [])
            turn.asking()
            current = new.turns["new"] = t3.Turn(new, "new", 2, view, "lead", [])
            old.answered(view, turn.form, "Teal", "")
            self.assertEqual([["Q1", "Teal"]], self.state().get("pending"))
            current.save()
            self.assertEqual([["Q1", "Teal"]], self.state().get("pending"))
            self.assertIsNone(self.state().get("card"))
            self.assertEqual("new", self.state()["session"])
            next_turn = t3.Turn(new, "new", 3, view, "lead", [])
            new.resume(next_turn)
            [job] = new.jobs[view.name, "lead"]
            self.assertEqual(("Q1", "Teal"), (job.key, job.answer))

    def test_an_open_turn_keeps_an_outcome_written_by_another_agent(self):
        view = t3.View(str(self.dir))
        old, new = t3.Agent(), t3.Agent()
        old.views[view.name] = view
        current = t3.Turn(new, "new", 1, view, "lead", [])
        old.tell(view.name, "lead", "An answer was recorded.")
        current.save()
        self.assertEqual(["An answer was recorded."], self.state().get("owed"))

    def accepted_then_dead(self):
        self.question()
        screen, session, _ = self.start(FAKE_DIE="1")
        screen.pick(screen.form(), answer__other="Teal")
        screen.proc.wait(timeout=10)
        self.assertEqual(([["Q1", "Teal"]], None), (self.state()["pending"], self.state().get("card")))
        again = Screen(self)
        again.load(session)
        return again, session

    def test_the_next_agent_records_it_and_says_so(self):
        screen, session = self.accepted_then_dead()
        screen.prompt(session, self.line())
        screen.until("Recorded: Q1, answered in T3: Teal")
        self.assertEqual(["Teal"], [one["answer"] for one in self.decided()])
        screen.quiet(0)
        until(self, lambda: not self.state()["pending"], "forgotten once said")

    def test_one_that_was_recorded_is_only_told(self):
        screen, session = self.accepted_then_dead()
        self.settle("Q1", "Teal")
        screen.prompt(session, self.line())
        screen.until("Not recorded" if self.kv("decisions")["Q1"].get("via") else "came late: Q1 is already settled by user: Teal")
        self.assertEqual([], self.decided())


class StuckCard(AskCase):
    def test_a_card_that_will_not_close_is_tried_again_and_then_the_form_is_asked_anyway(self):
        self.question()
        screen, session, _ = self.start()
        screen.form()
        time.sleep(0.2)
        screen.proc.send_signal(signal.SIGKILL)
        screen.proc.wait()
        self.mcp = "refuse"
        again = Screen(self, CORTEX_ORCH_T3_CARD="1")
        again.load(session)
        started = time.monotonic()
        again.prompt(session, self.line())
        again.quiet(0, 1.5)
        self.assertIn("card", self.state())
        again.form()
        self.assertGreater(time.monotonic() - started, 2.5, "after growing pauses")
        self.assertEqual(3, sum(one["action"] == "list" for one in self.servers_calls()))
        self.assertEqual(1, again.text().count("could not be closed"))


class Exact(AskCase):
    def test_an_option_that_only_looks_like_a_withdrawal_is_an_answer(self):
        name = "Withdrawn by Panoptes team"
        self.question(options=[*OPTIONS, f"{name}: for one, against two, limits none"])
        screen, _, _ = self.start()
        screen.pick(screen.form(), answer=name)
        screen.until(f"Recorded: Q1, answered in T3: {name}")

    def test_a_refusal_of_the_same_answer_is_not_called_recorded(self):
        self.question()
        screen, _, _ = self.start()
        form = screen.form()
        self.settle("Q1", "Blue")
        known = self.kv("decisions")
        known["Q1"]["via"] = "t3"
        self.db("decisions", known)
        screen.pick(form, answer="Blue")
        screen.until("Not recorded: Q1 is already settled by user: Blue.")
        self.assertNotIn("*Recorded", screen.text())

    def test_the_old_button_does_not_put_aside_a_need_that_now_reads_otherwise(self):
        self.need("orch", "The orch is idle.")
        screen, _, ident = self.start()
        first = screen.form()
        closed = "The orch was closed. `cortex orch resume` starts a new one."
        self.need("orch", closed)
        self.assertEqual("Withdrawn by Panoptes: orch has changed or no longer waits",
                         self.responded(screen)["answers"]["answer"])
        screen.pick(first, answer="I will see to it")
        second = screen.form(2)["params"]["message"]
        self.assertIn(f"cortex orch resume {self.dir.name}", second)
        self.assertEqual(["orch"], [one["key"] for one in t3.View(str(self.dir)).due()])
        screen.still_open(ident)

    def test_the_choice_puts_aside_only_the_text_that_was_shown(self):
        self.need("orch", "The orch is idle.")
        view = t3.View(str(self.dir))
        view.dismiss("orch", "terminal", "Something it said before.")
        self.assertEqual(["orch"], [one["key"] for one in view.due()])
        view.dismiss("orch", "terminal", "The orch is idle.")
        self.assertEqual([], view.due())

    def test_a_folder_that_holds_a_secret_is_not_in_the_command(self):
        token = "sk-FAKETESTVALUE123"
        _, kept = t3.make_form(self.dir.name, {"key": f"trust /tmp/{token}", "text": f"trust /tmp/{token}", "item": {}, "waiting": []}, {})
        self.assertNotIn(token, kept["message"])
        self.assertIn(f"The folder is named there, not here:\n```bash\ncortex orch status {self.dir.name}\n```", kept["message"])

    def test_the_answer_is_not_on_the_command_line_and_its_files_are_private(self):
        token = "sk-FAKETESTVALUE123"
        self.question(options=[OPTIONS[0], f"{token}: for one, against two, limits none"])
        self.need("w1", "w1 is showing a dialog.")
        screen, _, _ = self.start()
        form = screen.form()
        const = next(one["const"] for one in options(form) if one["const"] not in ("Red", "Blue"))
        self.assertNotIn(token, const)
        screen.pick(form, answer=const)
        screen.until("Recorded")
        [call] = self.decided()
        self.assertEqual(token, call["answer"])
        self.assertNotIn(token, " ".join(call["argv"]))
        screen.pick(screen.form(2), answer="I will see to it")
        screen.until("w1 is left with you")
        for name in ("lead.json", "dismissed.json"):
            self.assertEqual(0, (self.dir / "t3" / name).stat().st_mode & 0o077, name)


class GoneLead(AskCase):
    def test_what_a_run_without_a_lead_needs_stays_in_the_last_leads_thread(self):
        self.question()
        self.need("orch", "The orch keeps failing. See panes/*/last-screen.txt, then `cortex orch resume`.")
        screen, session = self.screen()
        self.db("orch", None)
        self.assertEqual(["orch-g1"], [one for one in [t3.lanes(str(self.dir))["lead"]["pane"]]])
        screen.prompt(session, self.line())
        self.assertIn("Q1 · ", screen.form()["params"]["message"])
        self.db("needs", {})
        self.assertNotIn("lead", t3.lanes(str(self.dir)))


class LetGo(AskCase):
    def test_ended_turns_are_let_go_and_a_late_answer_still_finds_its_question(self):
        self.question()
        sent = []
        with patch.object(t3, "send", sent.append), patch.dict(os.environ, self.env):
            agent = t3.Agent()
            agent.bound["s"] = self.dir.name, "lead"
            turns = []
            for number in range(t3.FORMS + 2):
                agent.prompt(number, "s", [{"type": "text", "text": "Continue where you left off"}])
                agent.turns["s"].asking()
                turns.append(agent.turns["s"])
                agent.stop("s", "cancelled")
            self.assertEqual(t3.FORMS, len(agent.forms))
            self.assertFalse([one for entry in agent.forms.values() for one in entry if isinstance(one, t3.Turn)])
            first, second = list(agent.forms)[:2]
            agent.handle({"id": first, "result": {"action": "cancel"}})
            self.assertNotIn(first, agent.forms)
            with patch.object(t3.Job, "done", return_value=None):
                agent.handle({"id": second, "result": {"action": "accept", "content": {"answer": "Red"}}})
            self.assertEqual([("Q1", "Red")], [(job.key, job.answer) for job in agent.jobs[self.dir.name, "lead"]])


class Kept(AskCase, KeeperCase):
    def setUp(self):
        KeeperCase.setUp(self)
        (self.temp / "decide.py").write_text(DECIDE)
        (self.temp / "mode").write_text("ok")
        (self.temp / "pending").write_text("{}")
        self.stand_ins()

    def lead_up(self, **env):
        self.keeper(**env)
        self.made("lead")
        self.agent()

    def test_a_need_wakes_the_lead_once(self):
        self.lead_up(CORTEX_ORCH_T3_GAP="30")
        self.looks()
        self.assertEqual(0, self.sends())
        self.question()
        until(self, lambda: self.sends(), "woken")
        self.looks()
        self.agent()  # A turn that ended without its form: not at once again.
        self.looks()
        self.assertEqual(1, self.sends())
        self.need("orch", "The orch is idle.")
        until(self, lambda: self.sends() == 2, "another need")

    def test_a_dismissed_need_wakes_nobody_and_typing_is_not_needed_for_a_new_one(self):
        self.question()
        t3.View(str(self.dir)).dismiss("Q1", "stop")
        self.lead_up()
        self.looks(2)
        self.assertEqual(0, self.sends())
        self.need("orch", "The orch is idle.")
        until(self, lambda: self.sends(), "woken")

    def test_a_stopped_run_shows_an_engine_need_and_is_settled_afterwards(self):
        self.lead_up(CORTEX_ORCH_T3_END="60")
        self.need("engine", f"{t3.CUT_OFF} within an hour. See `cortex orch load`, then: cortex orch resume")
        self.db("status", "stopped")
        until(self, lambda: self.sends(), "woken")
        self.assertFalse(t3.lanes(str(self.dir))["lead"]["done"])
        screen, session = self.screen()
        ident = screen.prompt(session, self.thread()["messages"][-1])
        form = screen.form()
        self.assertIn(f"cortex orch resume {self.dir.name}", form["params"]["message"])
        self.looks()
        self.assertEqual(1, self.sends(), "its turn is open")
        screen.pick(form, answer="I will see to it")
        screen.until("Done: the run is stopped")
        screen.reply(ident)
        self.change("lead", settled=True)
        until(self, lambda: self.record().get("settled"), "settled")

    def test_a_run_the_user_stopped_or_that_finished_asks_nothing(self):
        self.question()
        self.need("engine", "The supervisor keeps dying. Then: cortex orch resume")
        for status in ("stopped", "finished"):
            self.db("status", status)
            self.assertEqual([], t3.View(str(self.dir)).wanted(), status)
            self.assertTrue(t3.lanes(str(self.dir))["lead"]["done"])

    def test_the_engine_still_starts_its_stop_with_these_words(self):
        self.assertIn(f'"{t3.CUT_OFF} ', (SCRIPTS / "orch.py").read_text())


class Waiting(KeeperCase):
    """A worker that only waits stays under Working."""

    def setUp(self):
        super().setUp()
        self.worker(status="idle")

    def wait(self, text="the tests", due=600, **values):
        run = self.run_state()
        run.set_task(1, waiting=text, due=time.time() + due if text else None, **values)
        run.db.close()

    def held(self, text="the tests", deadline=600):
        self.db("held.1", {"base": str(self.temp / "held"), "text": text, "deadline": time.time() + deadline})
        self.wait(text)

    def turn(self):
        client = Client(self)
        session = client.new()
        ident = client.prompt(session, self.line("T1"))
        client.until("working")
        return client, session, ident

    def test_a_stated_wait_keeps_the_turn_open_and_is_said_once_and_again_when_it_changes(self):
        self.wait("the reviewer's\nanswer, token=abc123def")
        client, _, ident = self.turn()
        client.until("Waiting for: the reviewer's answer")
        client.still_open(ident, 1.5)
        self.assertEqual(1, client.text().count("Waiting for"))
        self.assertNotIn("abc123", client.text())
        self.wait("the build")
        client.until("Waiting for: the build")
        client.still_open(ident)
        self.assertEqual(2, client.text().count("Waiting for"))
        self.wait(None)
        self.assertEqual("end_turn", client.reply(ident)["stopReason"])

    def test_a_held_command_keeps_it_open_until_it_has_ended_or_run_out(self):
        for end in ("result", "deadline", "parked", "due"):
            with self.subTest(end):
                (self.temp / "held.json").unlink(missing_ok=True)
                self.db("held.1", None)
                self.task(1, pane="w1")
                if end == "due":
                    self.wait("a stated thing", due=2)
                else:
                    self.held()
                client, _, ident = self.turn() if end == "result" else self.again()
                client.still_open(ident)
                if end == "result":
                    (self.temp / "held.json").write_text("{}")
                elif end == "deadline":
                    self.held(deadline=-61)
                elif end == "parked":
                    self.wait(None, status="parked")
                self.assertEqual("end_turn", client.reply(ident)["stopReason"])

    def again(self):
        client = Client(self)
        session = client.new()
        return client, session, client.prompt(session, self.line("T1"))

    def lead_and_worker(self, **env):
        self.keeper(**env)
        self.made("T1")
        self.agent("T1")

    def test_a_waiting_lane_gets_one_turn(self):
        self.lead_and_worker(CORTEX_ORCH_T3_GAP="0.3")
        self.looks()
        self.assertEqual(0, self.sends("T1"))
        self.held()
        until(self, lambda: self.sends("T1"), "a turn for the wait")
        self.agent("T1")  # It came and went: stopped by the user, say.
        self.looks(1.5)
        self.assertEqual(1, self.sends("T1"))
        self.held("another command")
        until(self, lambda: self.sends("T1") == 2, "the wait changed")

    def test_a_wait_seen_in_an_open_turn_sends_nothing_when_that_turn_is_stopped(self):
        self.lead_and_worker()
        self.agent("T1", turn=True)
        self.wait()
        until(self, lambda: self.record("T1").get("waited"), "seen")
        self.agent("T1")
        self.looks(1.5)
        self.assertEqual(0, self.sends("T1"))

    def test_a_turn_whose_agent_went_away_is_opened_again(self):
        self.lead_and_worker(CORTEX_ORCH_T3_GAP="0.5")
        self.agent("T1", turn=True)
        self.wait()
        until(self, lambda: self.record("T1").get("waited"), "seen")
        state = self.state("T1")
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        t3.save(str(self.dir), "T1", {**state, "pid": dead.pid, "seen": time.time()})
        until(self, lambda: self.sends("T1"), "opened again")
        self.agent("T1", turn=True)
        self.looks(1.5)
        self.assertEqual(1, self.sends("T1"))


if __name__ == "__main__":
    unittest.main()
