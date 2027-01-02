"""Held questions on a card: only a tap that T3's own record shows was a person's may settle one.

T3 and its MCP server are stand-ins; `orch ask` and `orch decide` are the real ones.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))  # So `-m unittest tests.orch.test_t3_held` finds them too.
from test_t3 import SCRIPTS, Client, said, words, write
from test_t3_ask import AskCase, options

sys.path.insert(0, str(SCRIPTS))

import decisions  # noqa: E402
import orch  # noqa: E402
import t3  # noqa: E402

# T3's `t3_pending_request` and `t3_thread_read`. The cards on screen are in FAKE_PENDING and the stored answers in
# FAKE_RECORDS. While FAKE_HOLD is there a record is not read; with FAKE_NO_READ there is no such tool.
BRIDGE = """
import json, os, sys, time
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message:
        continue
    result = {}
    if message["method"] == "tools/call":
        name, arguments = message["params"]["name"], message["params"]["arguments"]
        with open(os.environ["FAKE_LOG"], "a") as log:
            log.write(json.dumps(message["params"]) + "\\n")
        refused, found = False, {"sequence": 1}
        with open(os.environ["FAKE_PENDING"]) as handle:
            pending = json.load(handle)
        if name == "t3_thread_read":
            refused = os.path.exists(os.environ["FAKE_NO_READ"])
            while arguments["limit"] > 1 and os.path.exists(os.environ["FAKE_HOLD"]):
                time.sleep(0.05)
            with open(os.environ["FAKE_RECORDS"]) as handle:
                found = {"items": list(json.load(handle).values())}
        elif arguments.get("action") == "list":
            found = {"requestIds": list(pending)}
        elif arguments.get("action") == "read":
            found = {"requestId": arguments["requestId"],
                     "questions": [{"id": "answer", "question": pending[arguments["requestId"]]}]}
        result = {"isError": refused, "content": [{"type": "text", "text": json.dumps(found)}], "structuredContent": found}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""

KINDS = {"trust": "folder", "spending": "amount", "permission": "action", "publishing": "action", "deleting": "action",
         "access": "action"}
EXACT = ("--option", "sonnet=5M: for the work left fits, against it spends more",
         "--option", "keep: for nothing more is spent, against work waits")


class Screen(Client):
    """T3's side: it keeps the forms it was sent, and stores who answered them."""

    def __init__(self, case, **env):
        code = (f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import os, t3\n"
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

    def form(self, number=1, seconds=10, found=True):
        """The form, and unless not `found`, once its id at T3 is on record."""
        end = time.monotonic() + seconds
        while len(self.asked) < number:
            self.case.assertLess(time.monotonic(), end, f"no form {number}: {self.text()!r}")
            self.take(0.05)
        form = self.asked[number - 1]
        while found and not any(one.get("request") == form["id"] for one in self.case.state().get("forms", [])):
            self.case.assertLess(time.monotonic(), end, f"T3's id of form {number} was not saved")
            self.take(0.05)
        return form

    def answer(self, form, label):
        """The reply our agent gets, which looks the same whoever answers."""
        self.pending.pop(form["id"], None)
        self.shown()
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": form["id"], "result":
                                          {"action": "accept", "content": {"answer": label}}}) + "\n")
        self.proc.stdin.flush()

    def tap(self, form, label, who="user", source="web", **more):
        """T3 stores who answered, then tells our agent."""
        self.case.store(form["id"], who, source, f"{form['params']['message']}\n{label}", **more)
        self.answer(form, label)

    def quiet(self, number, seconds=1.0):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.take(0.05)
        self.case.assertEqual(number, len(self.asked), [one["params"]["message"] for one in self.asked])


def labels(form):
    return [one["const"] for one in options(form)]


class HeldCase(AskCase):
    def setUp(self):
        super().setUp()
        (self.temp / "bridge.py").write_text(BRIDGE)
        (self.temp / "records").write_text("{}")
        self.project = self.temp / "project"
        self.project.mkdir()
        pools = {"sonnet": {"agent": "claude", "model": "sonnet", "max": 1, "use": "work", "class": "do"}}
        (self.dir / "run.json").write_text(json.dumps({"t3": "auto", "cwd": str(self.project), "pools": pools}))
        self.db("status", "held")  # Not "active": nothing here may start a supervisor.
        self.env.update(FAKE_RECORDS=str(self.temp / "records"), FAKE_HOLD=str(self.temp / "hold"),
                        FAKE_NO_READ=str(self.temp / "no-read"), CORTEX_ORCH_T3_PROOF="1")
        for name in ("CORTEX_ORCH_PANE", "CORTEX_ORCH_RUN", *t3.AGENT_MARKS):
            self.env.pop(name, None)
        self.line()
        threads = self.dir / "t3" / "threads.json"
        data = json.loads(threads.read_text())
        data["lanes"]["lead"]["id"] = "thread-1"
        threads.write_text(json.dumps(data))

    def store(self, request, who, source, text, **more):
        records = json.loads((self.temp / "records").read_text())
        records[request] = {"messageId": f"async-answer:{request}", "type": "user_message", "createdBy": who,
                            "creationSource": source, "text": text, **more}
        (self.temp / "records").write_text(json.dumps(records))

    def orch(self, *args, env=None):
        out = io.StringIO()
        if args[0] in ("ask", "settle"):  # They find their run as a shell of the run does.
            env = {"CORTEX_ORCH_RUN": str(self.dir), **(env or {})}
        with patch.dict(os.environ, {**self.env, **(env or {})}, clear=True), patch.object(sys, "argv", ["orch", *args]):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                self.code = orch.main()
        return out.getvalue()

    def ask(self, kind, *extra, name=None, pick="allow"):
        """A question of a held kind, asked as the lead asks it."""
        value = {"trust": str(self.project), "spending": "20 EUR, once, for a made-up host"}.get(kind, "/srv/made-up/cache")
        flags = list(extra) or [f"--{KINDS[kind]}", value]
        said = self.orch("ask", "May it?", "--kind", kind, "--name", name or kind.title(), *flags, "--pick", pick,
                         "--why", "the work needs it", "--undo", "take it back", "--only-you", "it is yours")
        self.assertEqual(0, self.code, said)
        return said.split()[0]

    def item(self, key="Q1"):
        return self.kv("decisions")[key]

    def mail(self):
        run = self.run_state()
        found = run.rows("SELECT sender, body FROM messages WHERE dest='orch' ORDER BY id")
        run.db.close()
        return found

    def decided(self):
        run = self.run_state()
        found = run.rows("SELECT body FROM events WHERE kind='decided'")
        run.db.close()
        return [row["body"] for row in found]

    def fresh(self):
        """The same run with nothing asked and nothing shown yet."""
        for key in ("decisions", "needs"):
            self.db(key, {})
        self.db("questions", 0)
        for name in ("lead.json", "dismissed.json"):
            (self.dir / "t3" / name).unlink(missing_ok=True)
        (self.temp / "pending").write_text("{}")
        (self.temp / "records").write_text("{}")
        run = self.run_state()
        with run.tx():
            run.db.execute("DELETE FROM events WHERE kind='decided'")
        run.db.close()

    def open_card(self, kind, *extra, **env):
        self.ask(kind, *extra)
        screen, session, ident = self.start(**env)
        return screen, session, ident, screen.form()

    def start(self, **env):
        screen = Screen(self, **env)
        session = screen.new()
        return screen, session, screen.prompt(session, self.line())

    def refused(self, screen, key="Q1"):
        screen.until("Not recorded")
        self.assertEqual("open", self.item(key)["state"])
        self.assertEqual([], self.decided())


class Asking(HeldCase):
    def refuses(self, needle, kind, *flags, pick="allow"):
        said = self.orch("ask", "May it?", "--kind", kind, "--name", "Thing", *flags, "--pick", pick, "--why", "w",
                         "--undo", "u", "--only-you", "yours")
        self.assertEqual(1, self.code, f"{kind} {flags}: {said}")
        self.assertIn(needle, said)
        self.assertEqual({}, self.kv("decisions", {}))

    def test_a_held_kind_says_exactly_what_is_allowed(self):
        both = ("--option", "Yes: for the job goes on, against it spends", "--option", "No: for safety, against it waits now")
        for kind, field in KINDS.items():
            self.refuses(f"--{field}", kind)
            self.refuses(f"--{field}", kind, *both, pick="Yes")
        self.refuses("--action is not for trust", "trust", "--action", "x")
        self.refuses("go only with a question of kind trust", "taste", "--action", "x", *both, pick="Yes")
        self.refuses("Leave out --option", "deleting", "--action", "/a", *both)
        self.refuses("--pick says", "deleting", "--action", "/a", pick="Yes")
        self.refuses("folder that exists", "trust", "--folder", str(self.temp / "nowhere"))
        self.refuses("goes with --amount", "spending", *EXACT, "--not-included", "x", pick="keep")
        self.refuses("every option the exact change", "spending", *EXACT, "--option",
                     "double it: for speed, against it costs a lot more", pick="keep")
        for bad in ("two\nlines", "a" * 201, "back\u202eward", "zero\u200bwidth", "bell\x07", "odd\u00a0space", "  "):
            for flags in (("--action", bad), ("--action", "/a", "--not-included", bad)):
                self.refuses("--", "deleting", *flags)

    def test_what_is_kept(self):
        link = self.temp / "link"
        link.symlink_to(self.project)
        key = self.ask("trust", "--folder", str(link), "--not-included", "its parent")
        self.assertEqual((str(self.project.resolve()), "its parent", f"Allow: {self.project.resolve()}", []),
                         tuple(self.item(key)[name] for name in ("folder", "not_included", "pick", "options")))
        page = (self.dir / "decisions.md").read_text()
        self.assertIn(f"- Would allow exactly: {self.project.resolve()}", page)
        self.assertIn('for example: "Q1: allow"', page)
        said = self.orch("ask", "Spend?", "--kind", "spending", "--name", "Limit", *EXACT, "--pick", "keep", "--why", "w",
                         "--undo", "u", "--only-you", "money")
        self.assertEqual(0, self.code, said)
        self.assertTrue(self.item("Q2")["exact"])

    def test_a_bare_allow_from_the_terminal_names_what_it_allows(self):
        key = self.ask("deleting")
        self.orch("decide", key, "Allow.", "--run", self.dir.name)
        self.assertEqual("Allow: /srv/made-up/cache", self.item()["answer"])


class Cards(HeldCase):
    def test_one_tap_of_the_user_settles_and_records_who_and_what(self):
        for source in ("web", "mobile"):
            self.fresh()
            screen, _, _, form = self.open_card("trust", "--folder", str(self.project), "--not-included", "the folder above",
                                                CLAUDECODE="1", CORTEX_ORCH_PANE="w9")  # T3's server may have these.
            message = form["params"]["message"]
            folder = str(self.project.resolve())
            self.assertEqual([f"Allow: {folder}", "Don't allow", "Not now"], labels(form))
            self.assertEqual(["answer"], list(form["params"]["requestedSchema"]["properties"]))
            for part in ("Q1 · Trust · run job-1225-000000 needs your answer.", f"```\n{folder}\n```",
                         "Not included:\n```\nthe folder above\n```", "Recommended: allow"):
                self.assertIn(part, message)
            self.assertNotIn("cortex orch", message)
            screen.tap(form, f"Allow: {folder}", source=source)
            screen.until("Recorded: Q1, answered in T3")
            screen.until(f'Q1 (Trust) is settled: Allow: {folder}. To change it, tell the agent you talk to, for example '
                         '"change Q1 to don\'t allow".')
            item = self.item()
            self.assertEqual(("user", "t3", True, f"Allow: {folder}"),
                             (item["by"], item["via"], item["direct"], item["answer"]))
            self.assertEqual([(form["id"], source, f"{message}\nAllow: {folder}")],
                             [(one["request"], one["source"], one["text"]) for one in item["proof"]])
            page = (self.dir / "decisions.md").read_text()
            self.assertIn(f'- Tapped by you on its card in T3 ({source}): "Allow: {folder}"', page)
            self.assertIn(form["id"], page)
            screen.close()

    def not_now(self, screen, ident, form):
        """Tap the third choice: nothing is settled or proved, the turn ends, and no card comes by itself."""
        self.assertEqual("Not now", labels(form)[-1])
        cards = len(screen.asked)
        screen.answer(form, "Not now")  # T3 has no record to look for.
        screen.until("Q1 is still open. It comes back when you write here again.")
        self.assertEqual("end_turn", screen.reply(ident, 20)["stopReason"])
        screen.quiet(cards)
        self.assertEqual(("open", []), (self.item()["state"], self.decided()))
        self.assertEqual([], self.state().get("proving", []))
        self.assertNotIn("refusal", self.state())

    def test_not_now_settles_nothing_for_any_held_kind_and_it_comes_back_when_the_user_writes(self):
        for kind in KINDS:
            with self.subTest(kind):
                self.fresh()
                screen, session, ident, form = self.open_card(kind)
                self.not_now(screen, ident, form)
                screen.prompt(session, "and another thing")
                self.assertIn(f"Q1 · {kind.title()}", screen.form(2)["params"]["message"])
                self.assertEqual("open", self.item()["state"])
                screen.close()

    def test_not_now_on_the_second_card_starts_both_taps_over(self):
        for kind in t3.DOUBLE:
            with self.subTest(kind):
                self.fresh()
                screen, session, ident, first = self.open_card(kind)
                screen.tap(first, labels(first)[0])
                second = screen.form(2)
                self.not_now(screen, ident, second)
                screen.prompt(session, "and another thing")
                again = screen.form(3)
                self.assertEqual(labels(first), labels(again))  # The first card, not the second.
                self.assertEqual("open", self.item()["state"])
                screen.close()

    def test_submit_with_nothing_chosen_is_no_failed_tap(self):
        screen, session, ident, form = self.open_card("access")
        for number in (2, 3, 4):  # Two failed taps would have taken the card away for good.
            screen.answer(form, "")
            screen.until("Nothing was chosen. Q1 is still open.")
            self.assertEqual("end_turn", screen.reply(ident, 20)["stopReason"])
            ident = screen.prompt(session, "and another thing")
            form = screen.form(number)
        self.assertEqual(("open", []), (self.item()["state"], self.decided()))
        self.assertFalse(self.state().get("refused"))
        self.assertNotIn("Not recorded", screen.text())

    def test_any_other_record_leaves_it_open_and_says_so(self):
        ours, unknown = "this answer did not come from you in T3. Q1 is still open.", "T3 could not confirm"
        cases = ((("agent", "mcp"), {}, ours), (("user", "server"), {}, ours), (("agent", "web"), {}, ours),
                 (("user", None), {}, ours), ((None, "web"), {}, ours), (("user", "web"), {"text": "something else"}, ours),
                 (("user", "web"), {"textTruncated": True}, unknown), (None, {}, unknown))
        for who, more, said in cases:
            self.fresh()
            screen, _, _, form = self.open_card("access")
            allow = labels(form)[0]
            if who:
                text = more.get("text", f"{form['params']['message']}\n{allow}")
                self.store(form["id"], *who, text, **{name: value for name, value in more.items() if name != "text"})
            screen.answer(form, allow)
            screen.until(said)
            self.assertEqual("open", self.item()["state"], (who, more))
            self.assertEqual([], self.decided())
            screen.form(2)  # Once more.
            screen.close()

    def test_a_tool_error_on_reading_refuses(self):
        screen, _, _, form = self.open_card("permission")
        (self.temp / "no-read").write_text("")
        screen.tap(form, labels(form)[0])
        self.refused(screen)

    def test_without_the_tool_that_reads_no_button_allows(self):
        (self.temp / "no-read").write_text("")
        self.ask("deleting")
        screen, _, _ = self.start()
        form = screen.form(found=False)
        self.assertEqual(["I will answer in the chat"], labels(form))
        self.assertIn("cannot tell here who taps", form["params"]["message"])
        self.assertNotIn("cortex orch", form["params"]["message"])

    def test_a_tap_before_t3s_id_of_the_card_is_known_is_refused(self):
        self.ask("access")
        screen, _, _ = self.start()
        form = screen.form(found=False)
        screen.pending = {}  # T3 never lists it.
        screen.shown()
        time.sleep(0.1)
        screen.tap(form, labels(form)[0])
        screen.until("could not confirm")
        self.assertEqual("open", self.item()["state"])

    def test_the_record_of_an_earlier_card_cannot_vouch(self):
        screen, _, _, first = self.open_card("access")
        screen.tap(first, labels(first)[0], who="agent", source="mcp")
        screen.until("Not recorded")
        second = screen.form(2)
        self.assertEqual(first["params"]["message"], second["params"]["message"])
        self.store(first["id"], "user", "web", f"{first['params']['message']}\n{labels(first)[0]}")
        screen.answer(second, labels(second)[0])  # No record of this card.
        screen.until("Answer in the chat")
        self.assertEqual("open", self.item()["state"])

    def test_two_refusals_bring_no_third_card(self):
        screen, session, ident, form = self.open_card("spending", "--amount", "20 EUR, once, for a made-up host")
        screen.tap(form, labels(form)[0], who="agent", source="mcp")
        screen.until("Q1 is still open")
        screen.tap(screen.form(2), labels(form)[0], who="user", source="server")
        screen.until("Answer in the chat, in plain words")
        screen.reply(ident)
        for said_ in (self.line(), "what now?", self.line()):
            screen.prompt(session, said_)
            screen.quiet(2)
        self.assertEqual("open", self.item()["state"])

    def test_a_record_that_comes_late_is_waited_for(self):
        screen, _, _, form = self.open_card("permission")
        screen.answer(form, labels(form)[0])
        time.sleep(0.4)
        self.store(form["id"], "user", "web", f"{form['params']['message']}\n{labels(form)[0]}")
        screen.until("Recorded: Q1")

    def test_an_old_card_or_a_typed_message_never_settles(self):
        screen, session, ident, form = self.open_card("trust")
        message, allow = form["params"]["message"], labels(form)[0]
        screen.send("session/cancel", {"sessionId": session})
        screen.reply(ident)
        for typed in ("/yes", message, f"{message}\n{allow}", f"<user_request>\n{message}\n{allow}\n</user_request>"):
            self.store(form["id"], "user", "web", f"{message}\n{allow}")
            screen.prompt(session, typed)
            end = time.monotonic() + 0.5
            while time.monotonic() < end:
                screen.take(0.05)
            self.assertEqual("open", self.item()["state"], typed)
        self.assertEqual([], self.decided())
        self.assertIn("does not count for Q1", screen.text())

    def test_a_scope_that_would_be_hidden_or_cut_gets_no_button_that_allows(self):
        token = "ghp_" + "a1B2" * 8
        for extra in ({"action": f"push with {token}"}, {"action": "a" * 201}, {"action": "x\u200by"},
                      {"action": "fine", "not_included": f"not {token}"}, {}):
            item = {"state": "open", "kind": "publishing", "question": "May it?", **extra}
            self.assertIsNone(t3.held_choices(item), extra)
            params, kept = t3.make_form("job", {"key": "Q1", "text": "Q1", "item": item, "waiting": []}, {})
            field = params["requestedSchema"]["properties"]["answer"]
            self.assertEqual(["I will answer in the chat"], [one["const"] for one in field["oneOf"]], extra)
            self.assertNotIn(token, json.dumps(params))
            self.assertNotIn("cortex orch", params["message"])
            self.assertIn("plain words", params["message"])
            self.assertNotIn("held", kept)

    def test_an_old_question_without_the_field_is_answered_in_the_chat(self):
        self.question(kind="deleting")
        screen, _, _ = self.start()
        form = screen.form(found=False)
        self.assertEqual(["I will answer in the chat"], labels(form))
        self.assertIn("your answer in plain words, and that it is for Q1.", form["params"]["message"])
        kept = self.item()["pick"]  # One of its own options: it must not be shown as "allow".
        self.assertIn(f"Recommended: {kept}\n", form["params"]["message"])

    def test_the_users_own_thread_does_not_send_them_to_another_agent(self):
        held = {"state": "open", "kind": "deleting", "question": "May it?"}
        light = {"state": "open", "kind": "taste", "question": "Which?"}
        for item, unchecked, part in ((held, "", "Typed words here allow nothing, so it stays open. Write here"),
                                      ({**held, "action": "/srv/made-up"}, "no thread",
                                       'To answer it without a card, in a terminal:\n\n```bash\ncortex orch decide Q1 "..." --run job'),
                                      (light, "", "Write your answer here and say that it is for Q1: the lead gets it.")):
            message = t3.make_form("job", {"key": "Q1", "text": "Q1", "item": item, "waiting": []}, {}, 0, unchecked, True)
            self.assertIn(part, message[1]["message"])
            self.assertNotIn("agent you talk to", message[1]["message"])
        for text in ("w1 is showing a dialog. Tell the agent you talk to to look and say what it asks.",
                     "The run's engine keeps dying. Tell the agent you talk to to resume the run; log.md says why.",
                     "The engine hangs. Tell the agent you talk to to stop the run and resume it.",
                     "opus is out: tell the agent you talk to the new stop line for opus, or tell the agent you talk to "
                     "to resume the run.", "w1 stopped. Tell the agent you talk to what you want done.",
                     "Ask the agent you talk to if you cannot get there."):
            said = t3.make_form("job", {"key": "w1", "text": text, "item": {}, "waiting": []}, {}, own=True)[1]["message"]
            self.assertNotIn("agent you talk to", said)
            self.assertIn("rite here", said)
            self.assertNotIn("to to ", said)
            self.assertIn("agent you talk to",  # Elsewhere it stays as it was.
                          t3.make_form("job", {"key": "w1", "text": text, "item": {}, "waiting": []}, {})[1]["message"].lower())

    def test_a_dialog_of_the_lead_itself_is_not_cleared_by_writing(self):
        for why in ("is showing a dialog", "has not started"):
            said = t3.in_own_thread(f"orch-g2 {why}. Tell the agent you talk to to look at it. To see it yourself: attach")
            self.assertEqual(f"orch-g2 {why}. That is the lead itself, so writing here does not get past it. To see it "
                             "yourself: attach", said)

    def test_the_leads_words_cannot_hide_what_follows(self):
        item = {"state": "open", "kind": "deleting", "question": "Tidy <!-- up", "action": "/srv/made-up", "why": "```\nx",
                "pick": "Don't allow"}
        params, _ = t3.make_form("job", {"key": "Q1", "text": "Q1", "item": item, "waiting": []}, {})
        self.assertNotIn("<!--", params["message"])
        self.assertEqual(2, params["message"].count("```"))
        self.assertIn("Recommended: don't allow", params["message"])

    def test_the_head_counts_within_a_group(self):
        self.ask("access", "--action", "/a", "--group", "Release")
        self.ask("access", "--action", "/b", "--group", "Release", name="Second")
        screen, _, _ = self.start()
        self.assertIn("Q1 · Access · 1 of 2 in Release · run job-1225-000000", screen.form()["params"]["message"])

    def test_a_question_with_free_text_only_takes_typed_words(self):
        said = self.orch("ask", "Who is it for?", "--kind", "goal", "--name", "Audience", "--free-text", "who and why",
                         "--why", "tone", "--only-you", "the goal")
        self.assertEqual(0, self.code, said)
        screen, _, _ = self.start()
        form = screen.form(found=False)
        self.assertEqual({"answer": {"type": "string", "title": "Q1"}}, form["params"]["requestedSchema"]["properties"])
        self.assertIn("A useful answer says: who and why", form["params"]["message"])
        screen.answer(form, "people who read on a phone")
        screen.until("Recorded: Q1, answered in T3: people who read on a phone")
        self.assertEqual("people who read on a phone", self.item()["answer"])


    def test_a_key_typed_on_its_card_is_recorded_and_only_in_its_file(self):
        said = self.orch("ask", "What is the key?", "--kind", "goal", "--name", "Key", "--free-text", "the key", "--secret",
                         "--why", "to log in", "--only-you", "your access")
        self.assertEqual(0, self.code, said)
        screen, _, _ = self.start()
        form = screen.form(found=False)
        self.assertIn("private file", form["params"]["message"])
        screen.answer(form, "purple walrus")
        screen.until("Recorded: Q1, answered in T3: Given, and kept in a private file")
        path = self.item()["keys"]
        self.assertEqual("purple walrus\n", open(path).read())
        screen.until("is settled")
        time.sleep(1)
        folder = os.path.dirname(os.path.dirname(path))
        held = [one for base, _, names in os.walk(folder) for one in names if b"walrus" in open(os.path.join(base, one), "rb").read()]
        self.assertEqual(["Q1.txt"], held)


class TwoTaps(HeldCase):
    def first(self, kind="deleting"):
        screen, session, ident, form = self.open_card(kind)
        self.assertEqual("Brings the second card. Nothing is allowed yet.", options(form)[0]["description"])
        screen.tap(form, "Allow: /srv/made-up/cache")
        second = screen.form(2)
        self.assertEqual("open", self.item()["state"], "one tap leaves it open")
        self.assertEqual([], self.decided())
        return screen, session, ident, form, second

    def test_two_checked_taps_settle_and_the_second_names_the_thing(self):
        for kind, verb in (("deleting", "delete"), ("access", "give access to")):
            self.fresh()
            screen, _, _, form, second = self.first(kind)
            yes = f"Yes, {verb}: /srv/made-up/cache"
            self.assertEqual([yes, "No, leave it", "Not now"], labels(second))
            self.assertNotEqual(form["id"], second["id"])
            screen.tap(second, yes)
            screen.until("Recorded: Q1, answered in T3: Allow: /srv/made-up/cache")
            self.assertEqual([form["id"], second["id"]], [one["request"] for one in self.item()["proof"]])
            screen.close()

    def test_publishing_takes_one_tap_of_the_users_and_none_of_an_agents(self):
        screen, _, _, form = self.open_card("publishing")
        self.assertEqual("Allows exactly what the card says, and nothing else.", options(form)[0]["description"])
        screen.tap(form, labels(form)[0], who="agent", source="mcp")
        screen.until("did not come from you in T3")
        self.assertEqual("open", self.item()["state"])
        again = screen.form(2)
        screen.tap(again, "Allow: /srv/made-up/cache")
        screen.until("Recorded: Q1, answered in T3: Allow: /srv/made-up/cache")
        self.assertEqual([again["id"]], [one["request"] for one in self.item()["proof"]])
        screen.quiet(2)

    def test_an_agents_second_tap_does_not_count_and_both_start_over(self):
        screen, _, _, _, second = self.first()
        screen.tap(second, labels(second)[0], who="agent", source="mcp")
        screen.until("did not come from you in T3")
        third = screen.form(3)
        self.assertEqual(["Allow: /srv/made-up/cache", "Don't allow", "Not now"], labels(third))
        self.assertEqual("open", self.item()["state"])
        self.assertEqual([], self.state().get("proving"))

    def test_leave_it_and_dont_allow_settle_as_not_allowed(self):
        screen, _, _, _, second = self.first()
        screen.tap(second, "No, leave it")
        screen.until("Recorded: Q1, answered in T3: Don't allow")
        screen.close()
        self.fresh()
        screen, _, _, form = self.open_card("publishing")
        screen.tap(form, "Don't allow")
        screen.until("Recorded: Q1, answered in T3: Don't allow")
        screen.quiet(1)

    def test_stop_between_the_two_starts_over(self):
        screen, session, ident, _, second = self.first()
        screen.pending.pop(second["id"])
        screen.shown()
        screen.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": second["id"], "result": {"action": "cancel"}}) + "\n")
        screen.send("session/cancel", {"sessionId": session})
        screen.reply(ident)
        screen.prompt(session, "go on")
        self.assertEqual(["Allow: /srv/made-up/cache", "Don't allow", "Not now"], labels(screen.form(3)))
        self.assertEqual([], self.state().get("proving"))

    def test_a_question_withdrawn_between_the_two_takes_no_second_tap(self):
        screen, _, _, _, second = self.first()
        self.orch("settle", "Q1", "--by", "moot", "--why", "the plan changed")
        screen.tap(second, labels(second)[0])
        screen.until("Not recorded")
        self.assertEqual("withdrawn", self.item()["state"])

    def test_our_own_closing_of_a_card_is_not_taken_for_a_tap(self):
        # T3 0.1.18 takes an answer that is none of the buttons and gives the card's agent nothing at all.
        screen, _, _, form = self.open_card("permission")
        self.orch("settle", "Q1", "--by", "moot", "--why", "the plan changed")
        self.ask("permission", "--action", "read the made-up notes", name="Notes")
        end = time.monotonic() + 10
        while '"action": "respond"' not in (self.temp / "calls").read_text():
            self.assertLess(time.monotonic(), end, "the card was not closed")
            screen.take(0.05)
        screen.pending.pop(form["id"], None)
        screen.shown()
        screen.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": form["id"],
                                            "result": {"action": "accept", "content": {}}}) + "\n")
        screen.proc.stdin.flush()
        self.assertEqual(["Allow: read the made-up notes", "Don't allow", "Not now"], labels(screen.form(2)))
        self.assertNotIn("Not recorded", screen.text())
        self.assertFalse(self.state().get("refused"))

    def test_a_restart_between_the_two_starts_over(self):
        screen, session, _, _, second = self.first()
        screen.proc.send_signal(signal.SIGKILL)
        screen.proc.wait()
        again = Screen(self)
        again.load(session)
        (self.temp / "pending").write_text("{}")
        again.prompt(session, self.line())
        again.until("both are asked again")
        self.assertEqual(["Allow: /srv/made-up/cache", "Don't allow", "Not now"], labels(again.form()))
        self.assertEqual("open", self.item()["state"])


class Lost(HeldCase):
    def again(self, screen, session):
        again = Screen(self)
        again.load(session)
        again.prompt(session, self.line())
        return again

    def test_a_crash_between_tap_and_check_leads_to_a_new_check(self):
        for who, expected in (("user", "settled"), ("agent", "open")):
            self.fresh()
            screen, session, _, form = self.open_card("permission")
            (self.temp / "hold").write_text("")
            screen.tap(form, labels(form)[0], who=who, source="web" if who == "user" else "mcp")
            end = time.monotonic() + 5
            while not self.state().get("proving"):
                self.assertLess(time.monotonic(), end)
                time.sleep(0.05)
            screen.proc.send_signal(signal.SIGKILL)
            screen.proc.wait()
            self.assertEqual("open", self.item()["state"])
            (self.temp / "hold").unlink()
            again = self.again(screen, session)
            again.until("Recorded: Q1" if expected == "settled" else "Not recorded")
            self.assertEqual(expected, self.item()["state"])
            again.close()

    def test_a_crash_between_check_and_settle_is_checked_again_and_recorded_once(self):
        screen, session, _, form = self.open_card("permission", FAKE_DIE="1")
        screen.tap(form, labels(form)[0])
        screen.proc.wait(timeout=10)
        self.assertEqual("open", self.item()["state"])
        self.assertTrue(self.state()["proving"])
        again = self.again(screen, session)
        again.until("Recorded: Q1")
        self.assertEqual(1, len(self.decided()))
        again.close()
        third = self.again(again, session)
        third.quiet(0, 1.0)
        self.assertEqual(1, len(self.decided()))


class Deciding(HeldCase):
    """What `decide --from t3` takes, whoever calls it."""

    def evidence(self, key="Q1", taps=None, **change):
        item = self.item(key)
        taps = taps or [tap[0] for tap in t3.held_choices(item)]
        found = [{"requestId": f"r{number}", "createdBy": "user", "creationSource": "web", "text": f"card\n{label}",
                  "at": time.time(), **change} for number, label in enumerate(taps)]
        return {"hash": t3.card_hash(key, item), "evidence": found}

    def decide(self, data, key="Q1", env=None):
        text = data if isinstance(data, str) else json.dumps(data)
        self.db("status", "active")  # So the lead is told. No supervisor is started.
        with patch.object(orch, "answer_from_stdin", lambda: text), patch.object(orch, "ensure_supervisor", lambda run: None):
            return self.orch("decide", key, "--from", "t3", "--run", self.dir.name, "--stdin", env=env)

    def stays(self, needle, data, **how):
        said = self.decide(data, **how)
        self.assertEqual(1, self.code, said)
        self.assertIn(needle, said)
        self.assertEqual("open", self.item()["state"])
        self.assertEqual([], self.decided())

    def test_no_agents_shell_hands_in_a_held_answer(self):
        for number, kind in enumerate(KINDS, 1):
            key = self.ask(kind, name=kind)
            for mark in (*t3.AGENT_MARKS, "CORTEX_ORCH_PANE", "CORTEX_ORCH_RUN"):
                said = self.decide(self.evidence(key), key=key, env={mark: "w9"})
                self.assertEqual(1, self.code, f"{kind} {mark}: {said}")
                self.assertEqual("open", self.item(key)["state"])
            said = self.decide(self.evidence(key), key=key)
            self.assertEqual(0, self.code, said)

    def test_plain_words_a_changed_question_or_thin_evidence_are_refused(self):
        self.ask("deleting")
        for words_ in ("Allow", "Allow: /srv/made-up/cache", "{}", "[1]"):
            self.stays("T3 may not answer Q1", words_)
        good = self.evidence()
        self.stays("These taps do not make an answer", self.evidence(taps=["Allow: /srv/made-up/cache"]))
        self.stays("These taps do not make an answer", self.evidence(taps=["Allow: /other", "Yes, delete: /other"]))
        self.stays("does not show that you answered", self.evidence(createdBy="agent"))
        self.stays("does not show that you answered", self.evidence(creationSource="server"))
        self.stays("does not show that you answered", self.evidence(creationSource=None))
        self.stays("One tap cannot count twice", self.evidence(requestId="r1"))
        for name, value in (("action", "/srv/made-up"), ("question", "Another?"), ("kind", "publishing")):
            was = self.kv("decisions")
            self.db("decisions", {"Q1": {**was["Q1"], name: value}})
            self.stays("has changed since its card was shown", good)
            self.db("decisions", was)
        self.assertEqual(0, self.decide(good) and self.code, good)

    def test_the_lead_is_told_the_exact_scope_and_no_more(self):
        key = self.ask("trust", "--folder", str(self.project), "--not-included", "the folder above")
        folder = str(self.project.resolve())
        self.assertEqual(0, self.decide(self.evidence(key)) and self.code)
        told = self.mail()[-1]
        self.assertEqual("t3", told["sender"])
        for part in ("Q1 (Trust) was answered by the user", f"covers exactly {folder} and nothing else",
                     "not what is above, below or beside it", "Not included: the folder above."):
            self.assertIn(part, told["body"])
        self.fresh()
        self.ask("publishing")
        self.decide(self.evidence(taps=["Don't allow"]))
        self.assertIn("They did not allow: /srv/made-up/cache", self.mail()[-1]["body"])

    def test_an_exact_limit_change_applies_once(self):
        self.ask("spending", *EXACT, pick="keep")
        data = self.evidence(taps=["sonnet=5M"])
        said = self.decide(data)
        self.assertEqual(0, self.code, said)
        self.assertEqual(5e6, self.kv("limits")["sonnet"]["limit"])
        self.assertIn("The limits are changed to that: sonnet=5000000", self.mail()[-1]["body"])
        self.db("limits", {})
        self.decide(data)
        self.assertEqual((1, {}), (self.code, self.kv("limits")))

    def test_a_tap_older_than_the_users_last_change_does_not_apply(self):
        self.ask("spending", *EXACT, pick="keep")
        data = self.evidence(taps=["sonnet=5M"], at=time.time() - 60)
        self.db("limits_said", {"sonnet": {"seq": 1, "at": time.time() - 30, "through": "user"}})
        said = self.decide(data)
        self.assertEqual(0, self.code, said)
        self.assertEqual(("settled", None), (self.item()["state"], self.kv("limits")))
        self.assertIn("Not applied", self.mail()[-1]["body"])

    def test_the_light_kinds_stay_as_they_were(self):
        self.question()
        said = self.decide("Red", env={"CLAUDECODE": "1"})
        self.assertEqual(0, self.code, said)
        self.assertIn("approves no trust", self.mail()[-1]["body"])


if __name__ == "__main__":
    unittest.main()
