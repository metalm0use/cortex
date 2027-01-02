"""What may reach T3: the short line of a tool call, and the cleaner of the text that is still shown."""

from __future__ import annotations

import json
import time
import unittest
from unittest.mock import patch

from test_t3 import SCRIPTS, Case, codex, got, said, t3, use, words, write

S = "Zq9SECRETvalue123"


class Hidden(unittest.TestCase):
    def gone(self, *texts, secret=S):
        for text in texts:
            found = t3.clean(text)
            self.assertNotIn(secret, found, text)
            self.assertIn("[redacted]", found, text)

    def test_a_key_right_after_an_escape_in_json(self):
        key, gh = "sk-ant-api03-" + "Q" * 24, "ghp_" + "Z" * 30
        for text, secret in ((json.dumps({"cmd": f"cat > k <<E\n{key}\nE"}), key), (json.dumps({"v": f"a\t{gh}"}), gh),
                             (json.dumps(json.dumps({"v": f"keys:\n{gh}\n"})), gh),
                             (json.dumps({"h": "x\nBearer abcdefghij1234567890"}), "abcdefghij1234567890"),
                             (json.dumps({"c": f"x\nDB_PASSWORD={S}\ny"}), S),
                             (json.dumps(json.dumps({"c": f"x\npassword: {S}\ny"})), S)):
            self.gone(text, secret=secret)
        self.assertEqual('{"c": "PASSWORD=[redacted]\\nnext"}', t3.clean(json.dumps({"c": f"PASSWORD={S}\nnext"})))

    def test_an_unquoted_value_goes_to_the_next_blank(self):
        self.gone(*[f"PASSWORD=abc{sign}{S}" for sign in ";,)}&\\"], f"DB_PASSWORD=Tr0ub4dor&{S};battery",
                  f'PASSWORD=ab"c{S}')
        for text, kept in ((f'{{"cmd": "PASSWORD=a;{S}"}}', '{"cmd": "PASSWORD=[redacted]"}'),
                           (f'{{"token":123456{S},"kept":1}}', '{"token":[redacted],"kept":1}'),
                           (f"run(PASSWORD={S}) now", "run(PASSWORD=[redacted]) now")):
            self.assertEqual(kept, t3.clean(text))

    def test_names_are_read_by_their_parts(self):
        self.gone(*[f"{name}={S}" for name in (
            "DB_PASS", "MYSQL_PWD", "PGPASSWORD", "AWS_ACCESS_KEY", "ANTHROPIC_KEY", "SIGNING_KEY", "signingKey", "APIKey",
            "APP_KEY", "STRIPE_KEY", "DB_PW", "credentials", "AWS_CREDENTIALS", "_authToken", "GH_TOKENS", "passphrase",
            "client_secret", "X-Api-Key", "aws_access_key_id", "//registry.test/:_auth", "Pwd")],
                  f"GET https://h/cb?key={S}&x=1", f"https://h/cb?a=1&sig={S}", f"os.environ['API_KEY'] = '{S}'",
                  f"password => '{S}'", f"TOKEN := {S}", f'if token == "{S}":')

    def test_forms_without_name_equals_value(self):
        self.gone(f"Set-Cookie: session={S}; HttpOnly", f"Cookie: a=1; sid={S}", f"curl -H 'Cookie: s={S}' x",
                  f"Authorization: ApiKey {S}", f"Authorization: Splunk {S}", f"authorization: {S}",
                  f'-H "Authorization: Digest username=a, response={S}"', f"mysql -u root -p{S} db", f"mysql -p'{S}' db",
                  f"sshpass -p {S} ssh h", f"sshpass -p{S} ssh h", f"redis-cli -h x -a {S} ping",
                  f"docker login -u me -p {S} r.test", f"curl -uadmin:{S} x", f"openssl enc -passin pass:{S}",
                  f"machine h login me password {S}", f"CREATE USER a IDENTIFIED BY '{S}';", f"<password>{S}</password>",
                  f'{{"name": "API_TOKEN", "value": "{S}"}}', f"- name: DB_PASSWORD\n  value: {S}",
                  f"PASSWORD={{{S}}}", f"SSHPASS={S}", f"**Password:** {S}", f"`API_KEY`: `{S}`", f"ENV API_KEY {S}",
                  f"aws configure set aws_secret_access_key {S}", f"zip -P {S} a.zip", f"htpasswd -b f me {S}",
                  json.dumps({"env": [{"name": "API_TOKEN", "value": S}]}), f"tool --db-password {S}", f"tool --auth-token={S}")

    def test_a_yaml_block(self):
        for sign in ("|", ">-", "|2"):
            text = f"db:\n  password: {sign}\n    {S}\n\n    more{S}\n  host: kept\n"
            self.assertEqual("db:\n  password: [redacted]\n  host: kept\n", t3.clean(text))
        self.gone(json.dumps({"yaml": f"password: |\n  {S}\n"}))

    def test_a_password_as_the_next_item_of_a_list(self):
        for text in (f'["tool", "--password", "{S}"]', f"['mysql', '-p', '{S}']", f'["--token","{S}"]',
                     f'["curl", "-u", "me:{S}"]'):
            for form in (text, json.dumps({"cmd": text}), json.dumps(json.dumps({"cmd": text}))):
                self.gone(form)

    def test_doubled_quotes(self):
        for text in (f"password='it''{S}'", f'password="a""{S}"', f"PASSWORD='it'\\''{S}'"):
            self.gone(text)
        self.assertEqual("password='' next", t3.clean("password='' next"))

    def test_a_long_random_string_and_the_end_of_a_private_key(self):
        secret = "q7RtL2mZx9Kd4WnB8vHc3JpY6sFg1TaE"
        self.gone(f"here it is: {secret}", f"/v1/{secret}/x", secret=secret)
        self.gone(f"b3BlbnNza{S}\n-----END OPENSSH PRIVATE KEY-----\nafter")
        self.assertIn("after", t3.clean("MIIE\n-----END RSA PRIVATE KEY-----\nafter"))

    def test_the_new_patterns_are_quick(self):
        for text in ("mysql " * 30_000, "mysql -p " * 20_000, "password: |\n" * 15_000, "\\" * 200_000, "\\n" * 100_000,
                     'PASSWORD=' + 'a"' * 100_000, "aB3" * 60_000, "cookie: " * 20_000, "authorization: " * 12_000,
                     "name: " * 30_000, "name:x" + " " * 200_000, "--a " * 40_000, "key_" * 50_000 + "=x",
                     "-----END PRIVATE KEY-----" * 5_000, "token=token=" * 17_000, "password=f(" * 18_000, 'a="x""' * 30_000,
                     "password: | " * 16_000, "secret=self.a," * 14_000):
            began = time.monotonic()
            t3.clean(text)
            self.assertLess(time.monotonic() - began, 3, text[:20])


class Readable(unittest.TestCase):
    def test_amounts_of_tokens_in_a_table_stay(self):
        for amount in ("45%", "~45%", "**~45%**", "~35-55%", "74%", "140,000", "163471120", "1.5M", "220k", "<100k"):
            for text in (f"| 1 | A new thread past 100,000 tokens | {amount} | short handoff |", f"| Tokens | {amount} |",
                         f"tokens → {amount}"):
                self.assertEqual(text, t3.clean(text))

    def test_a_secret_beside_the_word_tokens_is_still_hidden(self):
        for secret in ("aB3dE5fG7hJ9kL", "45%aB3dE5fG7hJ9", "1234-abcd-5678-efgh", "9f8e7d6c5b4a39281706"):
            self.assertNotIn(secret, t3.clean(f"| tokens | {secret} |"))
        for name in ("token", "password", "API_TOKENS", "secret"):
            self.assertNotIn("83920174", t3.clean(f"| {name} | 83920174 |"), name)

    def test_ordinary_text_stays(self):
        for text in (
                "primary_key: id", "sort key = name", "the token count: 512", "pass: 12, fail: 0", "max_tokens=4096",
                "keyboard: us", "Key: value", "token_count = 7", "PRIMARY_KEY=id", "SORT_KEY=name", "key=len",
                "input_tokens: usage.input_tokens", "max_tokens=limit", "def f(max_tokens: int = 4096):",
                "TOKEN_FILE=/run/token", "api_key_env: NAME", "PWD=/home/me/work", "password: the one from the vault",
                "Authorization: required before shipping", "Secret: nobody knows yet", "token = None",
                "password: str", "secret: Optional[str] = None", "token = os.environ.get('GITHUB_TOKEN')",
                "api_key=api_key)", "password = args.password", "self.token = token", "secret = load_secret(path)",
                "export TOKEN=$OTHER_TOKEN", "--token <token>", "--password-file /run/pw", 'if key == "enter":',
                "mkdir -p build/out", '["mkdir", "-p", "build/out"]', '["ssh", "-p", "22"]', "docker run -u 1000:1000 x",
                "git push -u origin main:main", "mysql -u root -p db",
                "commit 0f38fea1d2c3b4a5968778695a4b3c2d1e0f9a8b", "id 6f1c2a9e-4b7d-4e8a-9c3f-2d5b8a1e7f04",
                "run projects-1226-163854 wrote tests/orch/test_t3_clean.py", "class HttpResponseSerializerFactory2Test:",
                "test_a_long_unbroken_blob_is_quick_v2", "claude-sonnet-5-6 and gpt-6.3-astra", "bearer authentication",
                "WARM_TOKENS = 40_000", "`password`: str", "the `token`: `string`", "**Note:** the token is read once", "set the_key then", 'tmux("set-option", "-p", "-t", pane)', 'cookie_key = (info["src_ip"], 2)',
                '"cookies": redacted,', 'ssh_signature = b"SSH-"', 'PLAIN_KEY = set("primary".split())',
                'print(f"Cookies: {len(result[\'cookies\'])}")', "total_credentials_found: len(found)",
                "https://fonts.test/s/v25/k3kPo8UDI-q7RtL2mZx9Kd4WnB8vHc3JpY6sFg-vA.woff2"):
            self.assertEqual(text, t3.clean(text))

class Forms(unittest.TestCase):
    """What two reviews found shown."""

    gone = Hidden.gone

    def test_a_name_of_two_words_or_in_markdown_or_short(self):
        self.gone(*[form.format(S) for form in (
            "API key: {}", "**API key:** {}", "The access key: {}", "Secret access key: {}", "Private key: {}",
            "secret key = {}", "**Password**: {}", "`password`: {}", "PASS={}", "PW={}", "DBPASS={}", "dbpass={}",
            "DB_PASS2={}", "DB_PASS_PROD={}", "secret_env={}", "otp: {}", "psk={}", "BASIC_AUTH=admin:{}", "KEY={}",
            '{{"auth": "{}"}}', "passcode: {}", "PresharedKey = {}", "session_key: {}", "secretkeybase: {}",
            "pass\u200bword={}", "password\u00a0=\u00a0{}", "password\uff1a {}")])
        self.gone("PIN=48213977", "PIN: 48213", secret="48213")

    def test_prose_and_tables(self):
        self.gone(*[form.format(S) for form in (
            "The password is {}", "password is `{}`", "I set the password to `{}`", "the new password `{}` works",
            "log in as admin with password {}", "password \u2192 {}", "password -> {}", "password \u2014 {}",
            "| DB_PASSWORD | {} |", "| password | {} |", "DB_PASSWORD    {}", "API_KEY\t{}", "Password:\n```\n{}\n```",
            "Password for admin: {}", "password for admin is {}", "password (prod): {}", "password [prod]: {}",
            "password[0]={}", "SET PASSWORD FOR a = '{}'", "ALTER USER a WITH PASSWORD '{}';", "CREATE USER x PASSWORD '{}'")])
        for text, secret in (("| password | hunterzebra |", "hunterzebra"), ("The password is hunterzebra.", "hunterzebra"),
                             ("Password: swordfish and then press enter", "swordfish")):
            self.gone(text, secret=secret)

    def test_types_signs_calls_lists_and_objects(self):
        self.gone(*[form.replace("X", S) for form in (
            'password: str = "X"', 'const token: string = "X"', 'api_key: Optional[str] = "X"', 'let secret: &str = "X";',
            'var password string = "X"', 'def f(password: str = "X")', 'if (password === "X")', 'password !== "X"',
            "PASSWORD ?= X", 'token ||= "X"', 'token ??= "X"', 'password = b"X"', "PASSWORD=${PASSWORD:-X}",
            'password = ("X")', 'password = str("X")', 'password = Secret("X")', 'password = base64.b64decode("X")',
            'os.environ.get("API_KEY", "X")', 'os.environ.setdefault("API_KEY", "X")', 'password = getenv("Y") or "X"',
            'const apiKey = process.env.API_KEY || "X"', 'password = "abc" + "X"', 'password = (\n  "X"\n)',
            'auth=("admin", "X")', 'HTTPBasicAuth("admin", "X")', 'ds.setPassword("X");', '.password("X")',
            '("password", "X")', 'user, password = "bob", "X"', 'secrets["db"] = "X"', 'passwords = ["a", "X"]',
            '{"tokens": ["X"]}', "tokens = ['X']", '{"password": {"value": "X"}}', "password: {value: X}",
            '{"credentials": {"user": "u", "pass": "X"}}', "API_KEYS=(X b)")])

    def test_yaml(self):
        self.gone(*[form.replace("X", S) for form in (
            "passwords:\n  - X", "passwords:\n- X\n- bX", "secret:\n  value: X", "password:\n  first\n  X",
            "password: &pw X", "password: !!str X", "password: !unsafe 'X'", "password: | # note\n  X\n  b",
            "password: >- # note\n  X")])

    def test_what_only_looks_like_code(self):
        for value in ("Xk9(mQ2vX", "Xk[X", "a.b(X", ":X", "=X", "({X", "$ecret", "self.X", "os.X", "<X>", "[redactedX"):
            self.gone(f"db_password={value.replace('X', S)}", secret=S if "X" in value else "ecret")
        for word in ("supersecretpassword", "monkeybusiness", "mysecretkey"):
            self.gone(f"password={word}", secret=word)

    def test_markup_pairs_addresses_and_shapes(self):
        self.gone(*[form.replace("X", S) for form in (
            "<passphrase>X</passphrase>", "<dbPassword>X</dbPassword>", "<clientSecret>X</clientSecret>",
            '<password type="x">X</password>', "<db:password>X</db:password>", "<password>\nX\n</password>",
            "<password><![CDATA[X]]></password>", "<key>Password</key><string>X</string>",
            '<string name="api_key">X</string>', '<add key="Password" value="X"/>', '<input type="password" value="X">',
            '{"value": "X", "name": "API_TOKEN"}', '{"name": "API_TOKEN", "type": "secret", "value": "X"}',
            '{"key": "API_TOKEN", "val": "X"}', "postgres://u:pa/X@h/db", "postgres://u:p@X@h/db", "https:\\/\\/u:X@h",
            "root:X@tcp(db:3306)/app", "https://h/cb?pw=X", "https://h/?auth=X", "PuTTY-User-Key-File-3: x\nPrivate-Lines: 1\nX")])
        # Each is split after its prefix, or GitHub takes it for a real key and blocks the public copy.
        for text in ("AGE-SECRET-KEY-1" "QQPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L", "shpat_" "0a1b2c3d4e5f60718293a4b5c6d7e8f9",
                     "dop_v1_" + "0a1b2c3d" * 8, "tskey-auth-" "kAb3dE6CNTRL-Gh9jK2mN5pQ8sT1vW4yZ7aB3d",
                     "GOCSPX-" "Ab3dE6gH9jK2-N5pQ8sT1vW4yZ7a", "dckr_pat_" "Ab3dE6gH9jK2mN5pQ8sT1vW4yZ7"):
            self.assertEqual("[redacted]", t3.clean(text))

    def test_commands_that_name_their_password_their_own_way(self):
        self.gone(*[form.replace("X", S) for form in (
            "echo 'X' | sudo -S ls", "echo 'root:X' | chpasswd", "curl -su me:X h", "unzip -P X a.zip", "7z x -pX a.7z",
            "sqlcmd -U sa -P X", "az login -u a -p X", "ldapsearch -x -w X", "redis-cli AUTH X", "vault login X",
            "docker login -u a --password-stdin <<< X", "requirepass X")])

    def test_an_unclosed_quote_ends_at_a_blank_line(self):
        self.assertEqual("token = [redacted]\n\nThe rest.", t3.clean(f'token = "{S}\nmore {S}\n\nThe rest.'))

    def test_slow_texts_of_two_reviews(self):
        for text in ("-----BEGIN " + "PRIVATE KEY " * 16000, "-----END " + "PRIVATE KEY " * 16000,
                     "htpasswd -" + "b" * 190000, "cookie:" * 28000, "authorization:" * 14000, "name:x" + "\t " * 100_000,
                     "auth=('a'," * 20_000, ",password='a'," * 15_000, "password=a(" * 18_000, "secrets:\n- a\n" * 15_000):
            began = time.monotonic()
            t3.clean(text[:200_000])
            self.assertLess(time.monotonic() - began, 3, text[:20])

    def test_ordinary_text_the_reviews_found_damaged(self):
        for text in ("login with password reset link", "run mysql -pager less", "secrets: inherit", "Password: required.",
                     "The auth token: expired", "Token: valid", "identified by the reviewer", "git@github.com:me/repo.git",
                     "| token | what |", "password: reset flow is broken", "the password field is empty",
                     'token = os.environ.get("GITHUB_TOKEN")', "password = getpass()",
                     "token = next_token(stream)", "echo $TOKEN | grep x"):
            self.assertEqual(text, t3.clean(text))


class Short(unittest.TestCase):
    def line(self, name, data):
        call = t3.update("tool", "c", (name, data))
        title = [*call["title"].split(": ", 1), ""]
        self.assertEqual(name, title[0])
        self.assertEqual(title[1], call.get("rawInput", {}).get("command", ""))
        return title[1]

    def test_a_command_is_its_description_or_its_first_plain_words(self):
        for command, line in (
                ("mysql -u root -pX db", "mysql …"), ("git status", "git status"), ("cd /x/y && git log --oneline", "git log …"),
                ("cd 'a b' && cd c && ls src", "ls …"), ("python3 -m unittest a b c d", "python3 -m unittest …"),
                ("one two three four five", "one …"), ("echo 'hunter2'", "echo …"), ("A=hunter2 run", "…"),
                ("cat x>y", "cat …"), ("ls; rm x", "ls …"), ("ls\ncurl hunter2", "ls …"), ("curl https://u:p@h", "curl …"),
                ("vault login hunter2$x", "vault …")):
            self.assertEqual(line, self.line("Bash", {"command": command}), command)
        self.assertEqual("Look around", self.line("Bash", {"command": "x -p hunter2", "description": "Look around"}))
        self.assertEqual("token [redacted]", self.line("Bash", {"command": "x", "description": f"token {'ghp_' + 'a1' * 12}"}))

    def test_no_free_word_of_a_command_is_shown(self):
        for command in ("echo X | sudo -S ls", "vault login X", "redis-cli AUTH X", "rabbitmqctl add_user admin X",
                        "mysqladmin password X", "openssl passwd X", "git X", "npm X", "net user bob X", "printf X"):
            command = command.replace("X", "swordfish")
            self.assertNotIn("swordfish", self.line("Bash", {"command": command}), command)
        for command, line in (("sudo git push -f", "git push …"), ("env timeout 30 rtk git status", "git status"),
                              ("python3 -m unittest test_x", "python3 -m unittest …"), ("nohup sleep 5", "sleep …"),
                              ("docker login -u a", "docker login …")):
            self.assertEqual(line, self.line("Bash", {"command": command}), command)

    def test_a_description_is_for_shells_and_agents_and_is_short(self):
        for name in ("mcp__jira__create_issue", "WebFetch", "Skill"):
            self.assertEqual("", self.line(name, {"description": "hunter2 " * 20}))
        self.assertEqual("x" * 80, self.line("Bash", {"command": "x", "description": "x" * 200}))
        self.assertEqual("y" * 80, self.line("Task", {"description": "y" * 200}))

    def test_codex_passes_the_command_inside_json_or_a_script(self):
        for name, data, line in (
                ("exec_command", json.dumps({"cmd": "git diff -- x"}), "git diff …"),
                ("shell", json.dumps({"command": ["bash", "-lc", "cd /w && cat a.txt"]}), "cat …"),
                ("shell", json.dumps({"command": ["mysql", "-pX"]}), "mysql …"),
                ("shell", json.dumps({"command": ["login", "hunter2 hunter3"]}), "login …"),
                ("exec", "cat brief.md", "cat …"),
                ("exec", 'const r = await tools.exec_command({cmd:"git status -s", workdir:"/w"}); text(r.output)', "git status …"),
                ("exec", 'await tools.write_stdin({session_id: 1, chars: "hunter2\\n"})', ""),
                ("exec_command", "{broken hunter2", "…")):
            self.assertEqual(line, self.line(name, data), data)

    def test_other_tools_show_a_path_or_only_their_name(self):
        for name, data, line in (
                ("Read", {"file_path": "/a/b.py", "limit": 3}, "/a/b.py"),
                ("Write", {"file_path": "/a/.env", "content": "PASSWORD=hunter2"}, "/a/.env"),
                ("Edit", {"file_path": "/a", "old_string": "hunter2", "new_string": "x"}, "/a"),
                ("Grep", {"pattern": "hunter2", "path": "src"}, "src"), ("Glob", {"pattern": "**/hunter2"}, ""),
                ("apply_patch", "*** Begin Patch\n*** Update File: a.py\n+pw = 'hunter2'\n*** End Patch", "a.py"),
                ("mcp__db__query", {"query": "select hunter2", "command": "hunter2"}, ""),
                ("WebFetch", {"url": "https://h/?hunter2", "prompt": "hunter2"}, ""),
                ("Agent", {"prompt": "hunter2", "description": "Check the docs"}, "Check the docs")):
            self.assertEqual(line, self.line(name, data), name)

    def test_the_end_is_said_and_no_output_is_copied(self):
        for output, failed, status in (
                ("hunter2", False, "completed"), ("hunter2", True, "failed"), ("Exit code 1 is in the log", False, "completed"),
                ("Exit code: 0\nOutput:\nx", None, "completed"), ("Exit code: 2\nOutput:\nx", None, "failed"),
                ("Chunk ID: a\nProcess exited with code 1\nOutput:\n", None, "failed"),
                ("Wall time: 1s\nOutput:\nProcess exited with code 1", None, "completed"),
                ('{"output":"x","metadata":{"exit_code":101}}', None, "failed"), ("Script failed\nx", None, "failed")):
            self.assertEqual({"sessionUpdate": "tool_call_update", "toolCallId": "c", "status": status},
                             t3.update("result", "c", (output, failed)), output)


class Setting(Case):
    def shown(self):
        write(self.lead, said(words("hello"), use("c1", "Bash", command="echo 'INPUTTEXT'")), got("c1", "OUTPUTTEXT"))
        client, session = self.open_client()
        client.turn(session, self.line())
        return json.dumps(client.updates)

    def test_no_input_or_output_text_unless_the_setting_says_full(self):
        for config in ('{"t3": "auto"}', '{"t3": "auto", "t3_tools": "short"}', '{"t3": "auto", "t3_tools": "Full"}',
                       '{"t3": "auto", "t3_tools": true}'):
            with self.subTest(config=config):
                (self.dir / "run.json").write_text(config)
                sent = self.shown()
                self.assertNotIn("INPUTTEXT", sent)
                self.assertNotIn("OUTPUTTEXT", sent)
                self.assertIn("Bash: echo", sent)
                self.lead.unlink()

    def test_full_brings_the_text_back_cleaned(self):
        (self.dir / "run.json").write_text('{"t3": "auto", "t3_tools": "full"}')
        sent = self.shown()
        self.assertIn("INPUTTEXT", sent)
        self.assertIn("OUTPUTTEXT", sent)

    def test_the_default_is_short(self):
        pools = json.loads((SCRIPTS.parent / "assets" / "pools.json").read_text())
        self.assertEqual("short", pools["t3_tools"])

    def test_a_failed_codex_command_shows_as_failed(self):
        self.task(1)
        self.pane("w1", agent="codex", task=1, status="idle", session="01a2-abc")
        write(self.temp / "codex" / "sessions" / "rollout-x-01a2-abc.jsonl",
              codex({"type": "function_call", "name": "exec_command", "call_id": "k", "arguments": '{"cmd": "false"}'}),
              codex({"type": "function_call_output", "call_id": "k", "output": "Process exited with code 1\nOutput:\n"}))
        client, session = self.open_client()
        client.turn(session, self.line("T1"))
        self.assertEqual(["failed"], [one["status"] for one in client.updates if one["sessionUpdate"] == "tool_call_update"])

    def script(self, ident):
        return codex({"type": "custom_tool_call", "name": "exec", "call_id": ident, "input": "tools.exec_command({})"})

    def command_end(self, code):
        return codex({"type": "item_completed", "item": {"type": "CommandExecution", "exit_code": code,
                     "command": ["PRIVATE_COMMAND"], "aggregated_output": "PRIVATE_OUTPUT"}}, "event_msg")

    def script_end(self, ident, output="Script completed\nOutput:\nnothing printed"):
        return codex({"type": "custom_tool_call_output", "call_id": ident, "output": output})

    def test_codex_script_uses_command_events_across_steps_and_restart(self):
        self.full()
        write(self.work, self.script("bad"), self.command_end(2), self.command_end(0))
        view = t3.View(str(self.dir))
        with patch.object(t3, "STEP", 1), patch.object(t3, "show") as show:
            turn = t3.Turn(None, "test", 1, view, "lead", [])
            while turn.follow(str(self.work)):
                pass
            write(self.work, self.script_end("bad"),
                  self.script("ok"), self.command_end(0), self.script_end("ok", [
                      {"type": "text", "text": 'Script completed\nOutput:'},
                      {"type": "text", "text": '{"exit_code":9}'}]))
            restarted = t3.Turn(None, "test", 2, view, "lead", [])
            while restarted.follow(str(self.work)):
                pass
        sent = [call.args[1] for call in show.call_args_list]
        self.assertEqual([("bad", "failed"), ("ok", "completed")],
                         [(one["toolCallId"], one["status"]) for one in sent if one["sessionUpdate"] == "tool_call_update"])
        self.assertNotIn("PRIVATE_COMMAND", json.dumps(sent))
        self.assertNotIn("PRIVATE_OUTPUT", json.dumps(sent))

    def test_codex_script_leaves_ambiguous_command_events_unassigned(self):
        wait = codex({"type": "function_call", "name": "wait", "call_id": "wait", "arguments": '{"cell_id":"1"}'})
        waited = codex({"type": "function_call_output", "call_id": "wait", "output": "Script completed\nOutput:"})
        write(self.work, self.script("a"), self.script("b"), self.command_end(2), self.script_end("b"), self.script_end("a"),
              self.script("yielded"), self.script_end("yielded", "Script running with cell ID 1"),
              self.script("unrelated"), self.command_end(2), self.script_end("unrelated"),
              wait, self.command_end(2), waited)
        with patch.object(t3, "show") as show:
            turn = t3.Turn(None, "test", 1, t3.View(str(self.dir)), "lead", [])
            while turn.follow(str(self.work)):
                pass
        self.assertEqual([("b", "completed"), ("a", "completed"), ("yielded", "completed"),
                          ("unrelated", "completed"), ("wait", "failed")],
                         [(one["toolCallId"], one["status"]) for _, one in (call.args for call in show.call_args_list)
                          if one["sessionUpdate"] == "tool_call_update"])


if __name__ == "__main__":
    unittest.main()
