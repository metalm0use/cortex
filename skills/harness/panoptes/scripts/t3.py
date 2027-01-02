"""A run seen in T3 Code: one thread per lane, which shows what one pane does.

The run's state.db is the truth and is only read. What the view remembers is in
`$run/t3/`. What the run needs from the user is asked in the lead's thread, and an
answer goes to the run through `cortex orch decide`. A question of an ANSWERABLE
kind takes what the card gets back. One of the held kinds (trust, permission,
spending, publishing, deleting, access) takes only a button of a live card, after
T3's own record says that a person tapped it on the web or a phone, and twice for
the DOUBLE kinds. Nothing else from T3 counts as the user. This stops agents using
T3's tools, not a program with a shell under the same Unix user that sets out to
deceive. T3 keeps one agent process per open thread, so this imports little.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import select
import sqlite3
import sys
import time

# -- what is shown -----------------------------------------------------------
LAST = 200                        # entries shown of a transcript that was never shown
TEXT, TOOL, QUOTE = 4000, 300, 200  # characters kept of each
MOST = 200_000                    # characters looked at, which is far more than is ever kept
LATE = 60                         # once a run is over nothing marks its lead idle, so only a transcript this fresh counts
RETRY = 5                         # seconds between searches for a Codex record that is not there yet
YOUNG = 2                         # seconds in which a written file may change, or its commit appear, with no new mark

# The kinds of question that whatever T3 hands back may settle. Any program of this Unix user can type there, so what
# cannot be undone, leaves the machine, costs money or gives access is not among them, and neither is a question without
# a kind.
ANSWERABLE = ("taste", "goal", "undoable")
# The kinds that are the user's alone, each with the field of the question that says exactly what is allowed. A card
# settles one only as `held_choices` offers it and T3's record of the tap proves.
SCOPE_FIELDS = {"trust": "folder", "spending": "amount", "permission": "action", "publishing": "action", "deleting": "action",
          "access": "action"}
DOUBLE = {"deleting": "delete", "access": "give access to"}  # Kinds that take a second tap.
FIELD_MOST = {"folder": 300, "amount": 200, "action": 200, "not_included": 200, "used_by": 300, "command": 400, "folder_run": 300}
DENY, LEAVE = "Don't allow", "No, leave it"
PEOPLE = ("web", "mobile")  # Where T3 says a person's own answer came from.
COMMANDS = ("/status", "/needs-me", "/stop")  # What the user's own thread answers without the lead.
AGENT_MARKS = ("CLAUDECODE", "CODEX_THREAD_ID", "AI_AGENT")  # An agent's shell carries one of these.
# How orch.py starts the one need of a run that the engine stopped itself; one the user stopped asks for nothing.
CUT_OFF = "The run was cut off twice"
TERMINAL = "I will see to it"  # The one choice of a card that settles nothing.
CHAT = "I will answer in the chat"
NOT_NOW = "Not now"  # On every card of a held question: records nothing, and frees the message box.
STOPPED = "Stopped. Write here to take it up again."  # In the user's own thread.
WITHDRAWN = "Withdrawn by Panoptes"  # What a form we close is answered with, which T3 may hand back as a prompt.

# What is hidden is found in a shadow of the text in which an escape inside JSON is the line end or blank it stands for,
# and as long as it was, so that places fit both. Each pattern starts only where a word or a run of backslashes does, and
# looks no further back than a bound, or a long unbroken blob takes quadratic time.
ESCAPE = re.compile(r"(?<!\\)\\+[nrt]")
# Marks that are not seen, which would cut a name in two, and the blank that does not break a line.
UNSEEN = {0x200b: None, 0x200c: None, 0x200d: None, 0x2060: None, 0xfeff: None, 0xa0: " "}
# A quote, also escaped inside another string: its backslashes say how deeply.
OPEN = r"""(\\*)(\"{3}|'{3}|["'])"""
# A value: after a quote, all up to its partner; else up to the next white space. Only its first character is matched
# here: many names may share one unbroken run, which is then walked once for all of them.
ANY = re.compile(OPEN + r"|\S")
RUN = re.compile(r"\S*")
LOOKED = 500  # characters of an unquoted value that are asked about
# Where an unquoted value ends before that: the quote of the string around it, or the next key of compact JSON.
AROUND = re.compile(r"""(?<!\\)\\*["'](?=[,;:)\]}>&|]|$)|,(?=\\*["'][\w.-]*\\*["']:)""")
# One command of a line, and not much of it.
SAME = r"[^\n;|&]{0,300}?\s"
# NAME=value and "name": "value". The name is taken whole and asked about afterwards: looking for the keyword
# inside the pattern takes quadratic time on a long word. A key may also be named in two or three words.
NAME = (r"(?<![\w-])((?i:(?:(?:api|access|secret|private|signing|encryption|master|license|client|auth)[ \t]+){1,2}key)"
        r"(?![\w-])|[\w-]+)")
# What a type may look like between a name and its value: password: str = "...".
TYPED = (r"(?::[ \t]*(?:Optional\[[^\[\]\n]{0,40}\]|&?(?:'\w+ )?(?:str|string|String|bytes|SecretStr)|Option<[^<>\n]{0,40}>"
         r"|[A-Z][A-Za-z]{0,30}(?:\[[^\[\]\n]{0,40}\])?(?=[ \t]))(?:[ \t]*\|[ \t]*(?:None|null|undefined))?[ \t]*=(?!=)"
         r"|(?<=[ \t])(?:string|String|str|&str)[ \t]*=(?!=))")
NAMED = (re.compile(
    NAME + r"""((?:\\*["'`])?(?:\*\*|__)?"""   # the name's closing quote, and markdown around it
    # which one is meant: password[0], password (prod), password for admin
    # (a subscript that names a secret is left to be found as the name)
    r"""(?:\]|\[(?:\d{1,4}|["'](?![\w-]{0,40}(?i:key|token|pass|secret|pwd|auth|cred))[^\[\]\n"']{0,40}["'])\]|[ \t]+(?:\([^()\n]{0,30}\)|\[[^\[\]\n]{0,30}\]|(?i:for)[ \t]+[\w.@'-]{1,40}))?"""
    r"\s*(?:" + TYPED + r"|===|!==|==|!=|:=|=>|\?=|\+=|\|\|=|\?\?=|[:=：])"
    r"\s*(?:(?:\*\*|__)[ \t]+)?(?:```[\w-]*[ \t]*\n\s*)?"   # a code block under the name
    # A YAML anchor or tag before the value.
    r"(?:(?:[&!]{1,2}[A-Za-z][\w.-]{0,30}[ \t]+){1,2}(?=\S+[ \t]*(?:#|\n|\Z)))?)"),
    re.compile(r"(?i)(?:(?:basic|bearer|token|apikey)\s+(?!\s))?(?:[bfru]{1,2}(?=[\"']))?(?:" + OPEN + r"|\S)"))
# The same without a sign, in prose and in tables: the password is X, | password | X |, a tab between two columns.
TOLD_OF = re.compile(
    NAME + r"""([`*"']{0,3}(?:[ \t]+for[ \t]+[\w.@'-]{1,40})?(?:[ \t]*(?:\||->|→|—|–)[ \t]*"""
    r"""|[ \t]+to(?=[ \t]+`)[ \t]+|[ \t]+(?i:is|was)[ \t]+(?:(?i:now|set to)[ \t]+)?|[ \t]+)(?:\*\*|__)?)""")
# {"name": "API_TOKEN", "value": "..."}, also over two lines of YAML, with a field or two between, or the other way round.
PAIR = re.compile(r"""(?i)(?<![\w-])(?:name|key)\\*["']?\s*[:=]\s*\\*["']?([\w.-]+)\\*["']?\s*(?:,\s*)?"""
                  r"""(?:\\*["']?(?!val)[a-z]{1,20}\\*["']?\s*:\s*\\*["']?[\w.-]{0,60}\\*["']?\s*,\s*){0,2}"""
                  r"""\\*["']?val(?:ue)?\\*["']?\s*[:=]\s*""")
RIAP = re.compile(r"""(?i)(?<![\w-])value\\*["']?\s*[:=]\s*\\*["']([^"'\\\n]{1,200})\\*["']\s*,\s*"""
                  r"""\\*["']?(?:name|key)\\*["']?\s*[:=]\s*\\*["']?([\w.-]+)""")
# Markup: (name, value) of an element, or of the two elements or attributes that hold one.
MARKUP = [re.compile(pattern) for pattern in (
    r"<(?:[\w-]{1,30}:)?([\w-]+)(?:\s[^<>]{0,100})?>\s*(?:<!\[CDATA\[)?([^<>\n]{1,300}?)(?:\]\]>)?\s*</",
    r"""(?:name|key)=["']([\w.-]+)["']\s*>\s*([^<>\n]{1,300})</""",
    r"""<key>([\w.-]+)</key>\s*<string>([^<>\n]{1,300})</""",
    r"""type=["'](password)["'][^<>]{0,100}?value=["']([^"'<>\n]{1,300})""",
)]
# A flag and what follows it, also as the next item of a list.
NEXT = r"""(\\*["']\s*,\s*|[ =]+)"""
FLAG = re.compile(r"(?<![\w-])--?([A-Za-z][\w-]*)" + NEXT + r"(?!-)")
USER = re.compile(r"(?<![\w-])(?:-u|--user|--proxy-user)" + NEXT)
LISTED = re.compile(r"""(?<![\w-])-p\\*["']\s*,\s*(?=\\*["'])""")
# Where a command or code says its password in its own way.
TOLD = [re.compile(pattern) for pattern in (
    r"\b(?:mysql\w*|mariadb[\w-]*)\b" + SAME + r"-p(?!ager\b)(?=[^\s-])",
    r"\bsshpass\b" + SAME + r"-p\s*",
    r"\b(?:docker|podman|helm registry)\s+login\b" + SAME + r"-p[ =]*",
    r"\bredis-cli\b" + SAME + r"-a\s+",
    r"\bcurl\b" + SAME + r"-[A-Za-z]{0,4}u[ \t]*(?=[^\s=:-]+:)",
    r"(?<![\w-])-pass(?:in|out)?\s+pass:",
    r"\bmachine\s+\S{1,200}\s+login\s+\S{1,100}\s+password\s+",  # .netrc
    r"\b(?:zip|unzip|sqlcmd)\b" + SAME + r"-P\s+",
    r"\b(?:7z|mongo\w*|az login)\b" + SAME + r"-p[ =]*(?=[^\s-])",
    r"\bldapsearch\b" + SAME + r"-w\s+",
    r"\bredis-cli\b" + SAME + r"AUTH\s+",
    r"\bvault\s+login\s+(?=[^\s-]*\d)",
    r"(?i)(?:token|password|passwd)[\w-]{0,20}[^\n;|&<]{0,100}<<<[ \t]*",
    r"\becho[ \t]+(?=[^\n|]{1,200}\|[ \t]*(?:sudo[ \t]+-S|chpasswd))",
    r"\bhtpasswd\s+-\w{0,8}b\w{0,8}\s+\S{1,200}\s+\S{1,100}\s+",
    r"""(?i)\bidentified\s+by\s+(?=["']|\S{0,100}[\d!@#$%^&*])|(?-i:IDENTIFIED\s+BY\s+)""",
    r"(?m)^[ \t]*(?:requirepass|masterauth)[ \t]+",
    r"""(?i)(?:\bset_?|(?<![\w-]))(?:password|passwd|passphrase|apikey|api_key|token|secret)\(\s*(?=["'])""",
    r"""(?:\bauth\s*=\s*|Auth)\(\s*(?:"[^"\n]{0,80}"|'[^'\n]{0,80}'|\w{1,40})\s*,\s*""",
    r""",[ \t]*(?:password|passwd|token|secret)\s*=\s*(?:"[^"\n]{0,80}"|'[^'\n]{0,80}')\s*,\s*""",
)]
# A quoted name and the quoted value given with it: os.environ.get("API_KEY", "...").
GIVEN = re.compile(r"""(?m)(?:\(\s*|^[ \t]*)\\*["']([\w-]+)\\*["']\s*,\s*(?=\\*["'])""")
# A variable given its value after a blank.
SET = re.compile(r"(?<![\w-])(?:ENV|setenv|configure set)\s+([A-Za-z]\w*_\w+)[ \t]+(?!=)")
# Recognised by their own look. What is in the group goes, or all of it where there is none.
SHAPES = [re.compile(pattern, re.S) for pattern in (
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY[A-Z ]{0,40}-----.*?(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY[A-Z ]{0,40}-----|\Z)",
    r"://([^/\s\"'@]+)@",
    # A password that holds / or @, and the address as JSON may write it.
    r":(?:\\?/){2}[^/\s\"'@:]{0,100}:((?!\d+/)[^\s\"'\\]{1,200})@[\w.-]",
    r"(?<![\w/.-])[\w.-]+:([^\s:@/\"']{1,100})@tcp\(",
    r"#token=([^\s\"'&]+)",
    r"PuTTY-User-Key-File.{0,2000}?Private-Lines: \d+\s+((?:[A-Za-z0-9+/=]+\s*){1,100})",
    r"(?<![A-Za-z0-9])(?:sk-[A-Za-z0-9_-]{8,}|[sr]k_(?:live|test)_[A-Za-z0-9]{10,}|whsec_[A-Za-z0-9]{10,}"
    r"|gh[pousr]_[A-Za-z0-9]{10,}|github_pat_\w{20,}|glpat-[\w-]{16,}|npm_[A-Za-z0-9]{30,}|hf_[A-Za-z]{30,}"
    r"|xox[a-z]-[\w-]{8,}|A[KS]IA[0-9A-Z]{12,}|AIza[\w-]{30,}|ya29\.[\w-]{20,}|SG\.[\w-]{16,}\.[\w-]{16,}"
    r"|eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*|AGE-SECRET-KEY-1[A-Z0-9]{20,}|(?:shpat|shpss|sbp|dckr_pat)_[\w-]{16,}"
    r"|dop_v1_[0-9a-f]{40,}|tskey-[\w-]{16,}|GOCSPX-[\w-]{16,}|xapp-\d-[\w-]{16,}|xoxe\.[\w.-]{16,})",
    r"hooks\.slack\.com/services/([\w/]+)|discord(?:app)?\.com/api/webhooks/([\w/-]+)",
    r"(?<![\w:])(?:bot)?\d{8,10}:[A-Za-z0-9_-]{35}",
    r"(?i)(?<![A-Za-z0-9])bearer\s+((?![a-z]{8,19}(?![\w.+/=~-]))[A-Za-z0-9_.+/=~-]{8,})",
    r"(?<![\w.+-])[\w.+-]+@(?:[\w-]+\.)+[A-Za-z]{2,}(?![A-Za-z]|:[\w.~-]{0,100}/)",  # not git@host:folder/
    r"(?i)(?<![A-Za-z])(?:set-)?cookie\\*[\"']?\s*:\s*\\*[\"']?([^\s\"'=;]{1,200}=[^\"'\r\n]*)",
    r"(?i)authorization\\*[\"']?\]?\s*[:=]\s*\\*[\"']?(digest [^\r\n]+|(?:[\w-]+ +)?"
    r"(?=[^\s\"'\\,;]{0,200}(?:\d|[=+/._~-]|(?-i:[a-z][A-Z])))[^\s\"'\\,;]{6,})",
)]
# A long string that may be a key with no name: see random(). One in the name of a file with an extension is left.
LONG = re.compile(r"(?<![A-Za-z0-9+=])[A-Za-z0-9+=]{24,}")
FILE = re.compile(r"[\w+=-]{0,200}\.[A-Za-z][A-Za-z0-9]{0,7}(?![\w.])")
# A name is read by its parts: DB_PASS, signingKey, AWS_ACCESS_KEY.
PART = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
SECRET_PART = re.compile(r"(?:password|passwd|passphrase|passcode|pwd|secret|token|apikey|secretkey|secretkeybase|accesskey"
                         r"|privatekey|presharedkey|psk|authkey|mnemonic|credential|cred|cookie|authorization|sshpass)s?$")
# Names too short or too common to say enough: a secret only after = or where the value looks like one.
SHORT = set("pass pw pin pincode otp salt auth".split())
NOT_PASS = set("bypass compass surpass encompass overpass underpass trespass".split())
STAGE = set("prod dev test staging".split())  # DB_PASS_PROD and DB_PASS2 are read as DB_PASS.
# The word before "key" that makes it a secret one, and in an ENV_NAME the few that do not.
KEYED = set("access api secret private signing sign encryption encrypt client auth master account deploy jwt hmac"
            " anthropic openai app admin storage subscription consumer webhook license preshared".split())
# and those that are as often a word of the program's own: secret only where the value looks like one.
LOOK_KEYED = set("session shared root service tls ssh user functions".split())
PLAIN_KEY = set("primary sort foreign cache partition public unique idempotency routing shard hash lookup group index row"
                " map hot short arrow enter escape".split())
# A last part that says the name is about a secret and does not hold one.
ABOUT = set("file path dir env name names type kind count len length size limit policy url uri endpoint field var prefix"
            " suffix ttl expiry expires at usage budget min max re regex pattern stdin helper source found total".split())
# Words that follow such a name in ordinary writing.
COMMON = set("a an the is are was not no none nobody it its this that these one see use used from in on to for of and or if"
             " when what which who how your my our their must should can will required missing expired valid invalid empty"
             " wrong changed handled inherit reset flow field value user name here there set ok yes never optional utf-8 ascii"
             " replace".split())
# Values that are no secret whatever the name: empty ones, types, references and placeholders. Few and strict: a
# reference has no digit, a placeholder none either, and what opens a bracket goes on with a quote or nothing.
NOTHING = re.compile(r"(?:(?i:none|null|nil|true|false|undefined|inherit|str|string|int|bytes|bool|float|number)"
                     r"|Optional\[[A-Za-z]*\]?|-+|\|\|?|\$\{\w*\}|\$\{\{|\$\([a-z_]*|\$[A-Z_][A-Z0-9_]*|\$(?:[a-z]+_)+[a-z]+"
                     r"|%\w+%|<[A-Za-z_. -]*>|\*+|\.\.\.|…|[=:]+|\d{1,3}|\[redacted\]?|redacted"
                     r"|[\[\](){}]*(?:b?[\"'].*)?|[\[({][A-Za-z_]+(?:\[[\"'].*|,)|[\[({]+[\^\\?].*|\{[a-z_.]+\}.*"
                     r"|(?:self|cls|args|os|process|config|settings|options|opts)(?:\.[A-Za-z_]+)+)[,;:)\]}]*")
# How many tokens, in words or a table: 45%, ~35-55%, 140,000, 1.5M. A unit and nothing after it.
AMOUNT = re.compile(r"[~≈<>+]?\d{1,3}(?:[\d,._]{0,12}\d)?(?:[-–]\d{1,3}(?:[\d,._]{0,12}\d)?)?(?:%|[kKmMbB])?")
# What code writes for a value: a call or an item of something, which has to be closed.
CALLED = re.compile(r"(?:\{)?[A-Za-z_]+(?:\.[A-Za-z_]\w*)*[(\[]")
BRACKET = re.compile(r"[\[\](){}]")
SECRETISH = re.compile(r"\d|[!@#$%^&*+=~?<>|\\/]|[a-z][A-Z]")
# An expression under a secret name that may hold the value further in than its first mark.
HOLDS = re.compile(r"""[\[({]|[\w.]+[(\[]|(?:"[^"\n]{0,200}"|'[^'\n]{0,200}'|[\w.$]+)[ \t]*(?:\+|\|\||\?\?|or\b)""")
PIECE = re.compile(r"""(\\*)(["'])(?:((?:(?!\1\2)[^\n]){0,300}?)\1\2)?|[\[({]|[\])}]|[\n;,]|[^\s,;()\[\]{}:"'=]+""")
BLANK_LINE = re.compile(r"\n[ \t\r]*\n")


def kind_of(name: str) -> str | None:
    """"long" for a name that says it holds a secret, "short" for one that may."""
    parts = [part.lower() for part in PART.findall(name)]
    while len(parts) > 1 and (parts[-1].isdigit() or parts[-1] in STAGE):
        parts.pop()
    if not parts or len(parts) > 1 and parts[-1] in ABOUT:
        return None
    # A signature is one in a URL (Signature=, X-Amz-Signature=); in code it is mostly what a function takes.
    if any(SECRET_PART.search(part) or part == "sig" for part in parts) or name == "_auth" or \
            parts[-1] == "signature" and (len(parts) == 1 or parts[0] == "x"):
        return "long"
    if len(parts) > 1 and parts[-1] in ("pass", "pw"):
        return "long"
    at = next((i for i, part in enumerate(parts) if part in ("key", "keys")), 0)
    if at > 0 and (parts[at - 1] in KEYED or name.isupper() and parts[at - 1] not in PLAIN_KEY):
        return "long"
    if at > 0 and parts[at - 1] in LOOK_KEYED:
        return "look"
    if parts[-1] in SHORT or parts[-1].endswith("pass") and parts[-1] not in NOT_PASS or name == "KEY":
        return "short"
    return None


def secret_name(name: str) -> bool:
    return kind_of(name) is not None


def shuts(text: str, at: int) -> bool:
    """Whether the first bracket from here is closed again, not far on."""
    depth = 0
    for found in BRACKET.finditer(text, at, at + LOOKED):
        depth += 1 if found[0] in "([{" else -1
        if depth <= 0:
            return depth == 0
    return False


def password_like(name: str) -> bool:
    return name.lower().endswith(("password", "passwd", "passphrase", "passcode", "pwd", "pass", "pw"))


def named(found: re.Match, value: str, quote: str | None, text: str, end: int, start: int) -> bool:
    name, sign = found[1], found[2]
    equals, colon = "=" in sign, sign.rstrip(" \t\r\n*_`").endswith((":", "："))
    kind = kind_of(name)
    if not kind:
        # A name such as api_key_env holds the name of a variable, so anything else under it is taken for the secret.
        parts = [part.lower() for part in PART.findall(name)]
        if parts[-1:] == ["env"] and secret_name("_".join(parts[:-1])):
            return not re.fullmatch(r"[A-Z_][A-Z0-9_]*\W*", value) and not NOTHING.fullmatch(value)
        if text[found.start() - 1:found.start()] not in ("?", "&"):
            return False
        return name in ("key", "sig") or name in ("code", "auth", "pw") and bool(SECRETISH.search(value))
    if quote:
        return value.strip() != "" and (kind == "long" or kind == "short" and equals or bool(SECRETISH.search(value)))
    if name.lower().endswith("tokens") and (re.fullmatch(r"[\d_.]+[,;:)\]}]*", value) or
                                            not (name.isupper() or len(value) >= 12 and re.search(r"\d", value))):
        return False  # A count, not a secret.
    value = value.strip("`")  # As markdown marks code.
    if NOTHING.fullmatch(value) or name.upper() in ("PWD", "OLDPWD") and value.startswith("/"):
        return False
    bare = value.rstrip(".,;:)]}")
    if bare.lstrip("$").lower() == name.lower() or colon and bare.lower() in COMMON:
        return False
    if (kind == "look" or kind == "short" and not equals) and not SECRETISH.search(bare):
        return False
    called = CALLED.match(value)
    # Under an ENV_NAME only a call that is given a string or nothing.
    if called and (not name.isupper() or re.match(r"""$|[rbf]?["']|[\[{)]""", value[called.end():])) \
            and shuts(text, start):
        return False
    # Prose goes on: "secret: nobody knows". Not after password, where the next word may well be it.
    return not (colon and not name.isupper() and not password_like(name) and value.isalpha()
                and re.compile(r" +[A-Za-z]").match(text, end))


def told(found: re.Match, value: str, quote: str | None, text: str, end: int, start: int) -> bool:
    """Whether what follows a name without a sign is its value."""
    name, sign = found[1], found[2].strip("`*_\"'")
    marked = bool(quote) or value.startswith("`")
    bare = value.strip("`*_\"'.,;:)!?")
    if not bare or bare.startswith("-") or NOTHING.fullmatch(bare) or bare.lower() in COMMON or secret_name(bare) \
            or re.fullmatch(r"[~.]{0,2}/[a-z0-9_./-]*", bare) or name.lower() == "tokens" and AMOUNT.fullmatch(bare):
        return False
    looks = marked or len(bare) >= 4 and bool(SECRETISH.search(bare))
    if "|" in sign:  # A cell of a table.
        return bool(re.compile(r"[`*_ \t]*\|").match(text, end)) or looks and kind_of(name) == "long"
    if sign.strip().lower().startswith(("is", "was")):
        return looks or password_like(name) and value.endswith(".") and not text[end:end + 2].strip()
    if sign.strip():  # An arrow or a dash.
        return looks
    # A blank alone: after password, or as between two columns.
    return looks and (password_like(name) or "\t" in sign or "  " in sign) and kind_of(name) == "long"


def held(text: str):
    """(start, end) of the strings and likely values inside what stands under a secret name."""
    at, done = 0, 0
    while found := NAMED[0].search(text, at):
        at = found.end()
        start = at
        # Not FIELD_KEYS = [...]: a name that is secret only for being written like a variable of the environment.
        if start < done or kind_of(found[1].lower()) != "long" or not HOLDS.match(text, start):
            continue
        depth = 0
        for piece in PIECE.finditer(text, start, start + LOOKED):
            one, done = piece[0], piece.end()
            if one[-1] in "\"'" and piece[2]:
                if piece[3] is None:  # Never closed: the rest of the line.
                    if depth:
                        end = text.find("\n", done)
                        yield done, min(end if end >= 0 else len(text), done + LOOKED)
                    break
                value, before = piece[3], text[max(start, piece.start() - 40):piece.start()].rstrip()
                key = re.search(r"([\w-]+)\s*=$", before)
                if not (re.match(r"\s*\\*:(?!\w)|\s*:", text[done:done + 8])  # a key
                        or re.search(r"[\w\])]\[$", before)  # an index
                        or text[done:done + 1] == "."  # something is done with it: "a b".split()
                        or key and not secret_name(key[1])
                        or re.fullmatch(r"[A-Z][A-Z0-9_]*|[~.]{0,2}/[a-z0-9_./-]*|.*[:?]\s*", value)
                        or not re.search(r"[A-Za-z0-9]", value) or NOTHING.fullmatch(value)
                        or value.lower() in COMMON or secret_name(value)):
                    yield piece.start() + len(piece[1]) + 1, done - len(piece[1]) - 1
            elif one in "([{":
                depth += 1
            elif one in ")]}":
                depth -= 1
                if depth < 0:
                    break
            elif one in "\n;,":
                if depth <= 0:
                    break
            elif depth and SECRETISH.search(one) and re.search(r"\d", one) and not NOTHING.fullmatch(one) \
                    and not re.fullmatch(r"[A-Za-z_]+(?:\.\w+)*", one) and text[done:done + 1] not in ("(", "["):
                yield piece.span()


def flagged(found: re.Match, value: str, quote: str | None, *_) -> bool:
    if found[1].startswith("no-") or not (quote or not NOTHING.fullmatch(value)):
        return False
    return kind_of(found[1]) == "long" or bool(SECRETISH.search(value))


def closing(text: str, at: int, quote: str, slashes: int) -> int:
    """Where a quoted value ends: after the same quote behind as many backslashes."""
    start = at
    while (at := text.find(quote, at)) >= 0:
        before = at
        while before > start and text[before - 1] == "\\":
            before -= 1
        at += len(quote)
        if (at - len(quote) - before) % (2 * slashes + 2) != slashes:
            continue
        if len(quote) == 1 and text.startswith(quote, at):  # 'it''s': a doubled quote is part of the value.
            at += 1
        elif quote == "'" and text.startswith("\\''", at):  # and so is the shell's 'it'\''s'.
            at += 3
        else:
            return at
    found = BLANK_LINE.search(text, start)  # One never closed takes the rest of its paragraph.
    return found.start() if found else len(text)


def block(text: str, name: int, at: int) -> int:
    """Where a YAML block under the name ends: before the first line that is not further in than the name's. A list may
    stand no further in than its name."""
    line = text.rfind("\n", 0, name) + 1
    indent = len(text[line:name]) - len(text[line:name].lstrip(" -"))
    end = at
    while (start := text.find("\n", end)) >= 0:
        stop = text.find("\n", start + 1)
        row = text[start + 1:stop if stop >= 0 else len(text)]
        deep = len(row) - len(row.lstrip(" "))
        if row.strip() and deep <= indent and not (deep == indent and row.lstrip().startswith("- ")):
            break
        end = start + 1 + len(row)
    return end


# The first line of a block that holds a secret: an item of a list, a field, or one word with more under it.
NESTED = re.compile(r"-[ \t]+\S+[ \t]*(?=\n|\Z)|[\w-]+:(?:[ \t]+\S+)?[ \t]*(?=\n|\Z)|\S+[ \t]*\n[ \t]+\S+[ \t]*(?=\n|\Z)")


def values(text: str, name: re.Pattern, secret, value: re.Pattern = ANY, wanted=None):
    """(start, end) of the value after each wanted name: quoted ones over lines and escaped quotes."""
    at, run, stop, last = 0, 0, 0, 0  # run: where the unbroken run ends. stop: where the unquoted value last looked for ends, and last: without what follows it.
    while found := name.search(text, at):
        at = found.end()
        if wanted and not wanted(found[1]):
            continue
        got = value.match(text, at)
        if not got:
            continue
        quote = got[got.lastindex] if got.lastindex else None
        if quote:
            end = closing(text, got.end(), quote, len(got[got.lastindex - 1]))
            inside = text[got.end():end].rstrip("\\\"'")
        else:
            start = got.end() - 1
            if start >= stop:
                if start >= run:
                    run = RUN.match(text, start).end()
                around = AROUND.search(text, start, run)
                stop = last = around.start() if around else run
                while last > start and text[last - 1] in ",;)]}`":
                    last -= 1
            end, inside = last, text[start:min(stop, start + LOOKED)]
            if ":" in found[0] and re.fullmatch(r"[|>][-+\d]*", inside):
                end = block(text, found.start(), end)
                inside = text[got.end():end].strip()
            elif found[0].rstrip().endswith(":") and "\n" in found[0] and NESTED.match(text, start):
                first = text.find("\n", start)
                below = block(text, found.start(), first) if first >= 0 else len(text)
                if below > start and (inside == "-" or SECRETISH.search(text, start, below)):
                    end, inside = below, text[start:min(below, start + LOOKED)]
        if end > at and secret(found, inside, quote, text, end, got.end() - (not quote)):
            yield at, end
            at = end


def random(word: str) -> bool:
    """Whether a long string reads as made by chance. Commit ids, UUIDs, names and paths do not: they lack a case or a
    digit, or change kind far less often."""
    kinds = ["a" if one.islower() else "A" if one.isupper() else "1" for one in word if one.isalnum()]
    return {"a", "A", "1"} <= set(kinds) and sum(one != other for one, other in zip(kinds, kinds[1:])) > len(kinds) * .4


def secrets(text: str):
    """(start, end) of all that must not be shown."""
    for pattern in SHAPES:
        for found in pattern.finditer(text):
            yield found.span(found.lastindex or 0)
    for found in LONG.finditer(text):
        if random(found[0]) and not FILE.match(text, found.end()):
            yield found.span()
    # The end of a key whose start came in an earlier message.
    end = re.search(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY[A-Z ]{0,40}-----", text)
    if end and "-----BEGIN" not in text[:end.start()]:
        yield 0, end.end()
    yield from values(text, NAMED[0], named, NAMED[1])
    yield from held(text)
    yield from values(text, TOLD_OF, told, wanted=secret_name)
    yield from values(text, PAIR, lambda *_: True, wanted=secret_name)
    for found in RIAP.finditer(text):
        if secret_name(found[2]):
            yield found.span(1)
    for pattern in MARKUP:
        for found in pattern.finditer(text):
            if secret_name(found[1]) and not NOTHING.fullmatch(found[2]):
                yield found.span(2)
    yield from values(text, GIVEN, lambda found, value, *_: not (NOTHING.fullmatch(value) or value.lower() in COMMON
                                                                 or secret_name(value)),
                      wanted=lambda name: kind_of(name) == "long" and not name.endswith("s"))
    yield from values(text, FLAG, flagged, wanted=secret_name)
    yield from values(text, SET, lambda found, value, *_: not NOTHING.fullmatch(value), wanted=secret_name)
    yield from values(text, USER, lambda found, value, *_: ":" in value and not re.fullmatch(r"\d+:\d+", value))
    # -p is also a port, a folder, and what comes before another flag.
    yield from values(text, LISTED, lambda found, value, *_: not re.fullmatch(r"-.*|.*/.*|[\d:.]+", value))
    for pattern in TOLD:
        yield from values(text, pattern, lambda found, value, *_: not NOTHING.fullmatch(value))


def clean(text, cut: int | None = None) -> str:
    """Without secrets, then cut: never the other way round, or half a secret slips through."""
    text = str(text).translate(UNSEEN)
    more = max(0, len(text) - MOST)
    text = text[:MOST]
    shadow = ESCAPE.sub(lambda found: " " * (len(found[0]) - 1) + ("\t" if found[0][-1] == "t" else "\n"), text)
    spans: list[list[int]] = []
    for start, end in sorted(secrets(shadow)):
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
    kept, done = [], 0
    for start, end in spans:
        kept += [text[done:start], "[redacted]"]
        done = end
    text = "".join(kept) + text[done:]
    if cut and len(text) + more > cut:
        return f"{text[:cut]} … (+{len(text) + more - cut} chars)"
    return text


def home() -> str:
    """As store.home(), which is too much to import here."""
    if os.environ.get("CORTEX_ORCH_HOME"):
        return os.environ["CORTEX_ORCH_HOME"]
    state = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return os.path.join(state, "cortex", "orch")


def run_dir(name: str) -> str | None:
    """The folder of a run named by one folder name in the orch home, else None."""
    if not re.fullmatch(r"\w[\w.-]*", name) or ".." in name:
        return None
    path = os.path.join(home(), name)  # Not a link such as `latest`: what is bound to it would follow it to the next run.
    return path if not os.path.islink(path) and os.path.isfile(os.path.join(path, "state.db")) else None


def seconds(name: str, default: float) -> float:
    """A timer from the environment. Every command of the engine imports this, so a bad one must not stop any."""
    try:
        found = float(os.environ.get(name) or default)
    except ValueError:
        return default
    return found if 0 < found < float("inf") else default


def stamp(path: str) -> tuple | None:
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_mtime_ns, found.st_size


def lead_ran(kv: dict, pane: dict) -> tuple:
    """(model, effort) of a lead: what its own status line last said, else what it was started with."""
    said = kv.get("lead_ran") or {}
    said = said if said.get("pane") == pane.get("name") else {}
    return said.get("model") or pane.get("model"), said.get("effort") or pane.get("effort")


def task_ran(task: dict, pane: dict) -> tuple:
    """(model, effort) of a task's latest worker."""
    return task.get("ran_model") or pane.get("model"), task.get("ran_effort") or pane.get("effort")


class View:
    """One run, read only, with what has not changed remembered from the last look."""

    def __init__(self, folder: str):
        # A run reached through `latest` still goes by its own name.
        self.dir = os.path.realpath(folder) if os.path.islink(folder) else str(folder)
        self.name = os.path.basename(os.path.normpath(self.dir))
        self.mark, self.found = None, ({}, [], [])
        self.codex: dict[str, tuple[str | None, float]] = {}

    def rows(self) -> tuple[dict, list, list]:
        """(kv, tasks, panes). Raises sqlite3.Error when it cannot be read just now."""
        path = os.path.join(self.dir, "state.db")
        mark = stamp(path), stamp(path + "-wal")
        if mark == self.mark:
            return self.found
        # With no log beside it the file is whole, and opening it as immutable creates nothing.
        uri = path.replace("%", "%25").replace("?", "%3f").replace("#", "%23")
        db = sqlite3.connect(f"file:{uri}?mode=ro{'' if mark[1] else '&immutable=1'}", uri=True, timeout=2)
        try:
            db.row_factory = sqlite3.Row
            kv = {row["key"]: json.loads(row["value"])
                  for row in db.execute("SELECT key, value FROM kv WHERE key IN ('status', 'finished_at', 'orch', 'needs', 'decisions',"
                                        " 'trust', 'launch_env', 'asleep', 'life', 'lead_ran') OR key LIKE 'rests.%' OR key LIKE 'held.%'")}
            # All columns: a run of an older version lacks some, and naming one of those would fail.
            tasks = [dict(row) for row in db.execute("SELECT * FROM tasks ORDER BY num")]
            panes = [dict(row) for row in db.execute("SELECT * FROM panes ORDER BY started")]
        finally:
            db.close()
        # As git does with its index: what was read from files written just now is read again at the next look.
        young = any(one and time.time() - one[0] / 1e9 < YOUNG for one in mark)
        self.mark, self.found = None if young else mark, (kv, tasks, panes)
        return self.found

    def transcript(self, pane: dict) -> str | None:
        if pane["agent"] != "codex":
            return pane["transcript"] or None
        session = pane["session"]  # Its record is found by session id, as panes.codex_file does.
        if not session:
            return None
        path, looked = self.codex.get(session, (None, 0.0))
        if not path and time.monotonic() - looked >= RETRY:
            import glob
            root = os.path.join(os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex"), "sessions")
            path = max(glob.glob(os.path.join(glob.escape(root), "**", f"rollout-*{glob.escape(session)}.jsonl"),
                                 recursive=True), default=None)
            self.codex[session] = path, time.monotonic()
        return path

    def wanted(self) -> list[dict]:
        """What the run needs from the user: {key, text, item, waiting}. Open questions first, the one that holds up
        the most unfinished tasks first, then the oldest; then every other need."""
        kv, tasks, panes = self.rows()
        needs, status = kv.get("needs") or {}, kv.get("status")
        if status == "finished" or status == "stopped" and not needs.get("engine", "").startswith(CUT_OFF):
            return []
        dead = {pane["name"] for pane in panes} if status == "stopped" else set()  # Their dialogs went with them.
        known = kv.get("decisions") or {}
        found = []
        for key, text in needs.items():
            item = known.get(key) or {}
            waiting = [f"T{task['num']}" for task in tasks if task["status"] not in ("accepted", "cancelled")
                       and key in (kv.get(f"rests.{task['num']}") or [])]
            if key not in dead and item.get("state") != "settled":
                found.append({"key": key, "text": text, "item": item, "waiting": waiting, "items": known})
        return sorted(found, key=lambda one: (0, -len(one["waiting"]), one["item"].get("asked", 0))
                      if one["item"].get("state") == "open" else (1, 0, 0))

    def dismissed(self) -> dict:
        return read_json(os.path.join(self.dir, "t3", "dismissed.json"))

    def due(self) -> list[dict]:
        """What is wanted and was not put aside: what a form is shown for."""
        aside = self.dismissed()
        return [one for one in self.wanted() if aside.get(one["key"], {}).get("text") != one["text"]]

    def dismiss(self, key: str, how: str, shown: str | None = None) -> None:
        """Put a need aside until its text changes, and with how "stop" also until another one appears. `shown` is the
        text the user saw, which may not be its text any more."""
        try:
            wanted = self.wanted()
        except sqlite3.Error:
            return  # Busy: it is asked again, which loses nothing.
        for one in wanted:
            if one["key"] == key:
                aside = {**self.dismissed(), key: {"text": one["text"] if shown is None else shown, "how": how, "had": [other["key"] for other in wanted]}}
                keep_file(self.dir, "dismissed.json", json.dumps(aside))

    def forget(self) -> None:
        """Drop what no longer keeps anything aside."""
        aside = self.dismissed()
        if aside:
            texts = {one["key"]: one["text"] for one in self.wanted()}
            kept = {key: one for key, one in aside.items()
                    if texts.get(key) == one["text"] and not (one["how"] == "stop" and set(texts) - set(one["had"]))}
            if kept != aside:
                keep_file(self.dir, "dismissed.json", json.dumps(kept))

    def waits(self, task: dict, pane: dict) -> str | None:
        """What a running task whose pane rests says it waits for, while that wait can still wake it."""
        if task["status"] != "running" or not task["waiting"] or pane["status"] not in ("busy", "idle"):
            return None
        held = self.rows()[0].get(f"held.{task['num']}")
        if held:  # A command with a result, or long past its limit, is over though nobody has said so.
            over = os.path.exists(held["base"] + ".json") or time.time() > held["deadline"] + 60
        else:
            over = time.time() > (task["due"] or 0)
        return None if over else " ".join(clean(task["waiting"], QUOTE).split())

    def lanes(self) -> dict[str, dict]:
        """By lane name: title, the pane it shows now, its transcript, the trail of all transcripts, working, done."""
        kv, tasks, panes = self.rows()
        status = kv.get("status")
        over = status in ("finished", "stopped")
        found = {}

        def lane(name: str, shown: list, pane: dict, title: str, why: str | None, ran: tuple) -> None:
            paths = [self.transcript(one) for one in shown]
            trail = [(one["name"], path) for i, (one, path) in enumerate(zip(shown, paths)) if path and path not in paths[i + 1:]]
            busy = pane["status"] == "busy"
            if busy and over:
                mark = stamp(trail[-1][1]) if trail else None
                busy = bool(mark) and time.time() - mark[0] / 1e9 < LATE
            found[name] = {"lane": name, "title": clean(title), "pane": pane["name"], "agent": pane["agent"],
                           "transcript": trail[-1][1] if trail else None, "trail": trail, "working": busy, "ran": ran,
                           "done": why is not None, "why": why}

        leads = [pane for pane in panes if pane["role"] == "orch"]
        names = [pane["name"] for pane in leads]
        current = kv.get("orch")
        # A successor that has not taken over is not the lead yet. With the lead gone, what the run needs stays in its thread.
        asleep = None if over else kv.get("asleep")  # Its thread stays, and says until when.
        upto = leads[:names.index(current) + 1] if current in names else leads if leads and (asleep or self.wanted()) else []
        if upto:
            head = asleep and ("asleep until " + time.strftime("%a %H:%M", time.localtime(asleep["until"]))
                               if asleep["until"] else "asleep until you act")
            lane("lead", upto, upto[-1], f"lead · {self.name}" + (f" · {head}" if head else ""),
                 f"the run is {status}" if over and not self.due() else None, lead_ran(kv, upto[-1]))
            if head:
                found["lead"]["asleep"] = clean(f"{head}: {'; '.join(dict.fromkeys(asleep['why'].values()))}")
        for task in tasks:
            shown = [pane for pane in panes if pane["task"] == task["num"]]
            if not shown:
                continue
            now = next((pane for pane in shown if pane["name"] == task["pane"]), shown[-1])
            shown = shown[:shown.index(now) + 1]
            # With its pane gone, a task nobody is about to work on leaves its thread nothing to show. One that is
            # running or queued gets a new pane, and so does one parked for room, as soon as there is some.
            left = (now["status"] in ("dead", "reaped") and task["status"] not in ("running", "queued")
                    and not (task["status"] == "parked" and task.get("wake_room")))
            why = (f"T{task['num']} is {task['status']}" if task["status"] in ("accepted", "cancelled", "failed")
                   else f"the run is {status}" if over
                   else f"T{task['num']} is {'with the lead for checking' if task['status'] == 'review' else task['status']}"
                   if left else None)
            title = clean(task["title"])
            title = title if len(title) <= 40 else title[:39].rstrip() + "…"
            lane(f"T{task['num']}", shown, now, f"{now['name']} · {title} · {self.name}", why, task_ran(task, now))
            found[f"T{task['num']}"]["waits"] = None if why else self.waits(task, now)
        return found


def lanes(folder: str) -> dict[str, dict]:
    return View(folder).lanes()


def flat(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(part.get("text") or f"[{part.get('type')}]" for part in content or [] if isinstance(part, dict))


def said(text: str) -> str | None:
    """What a pane was told, or None for what its own program put there."""
    text = text.strip()
    if text.startswith("<task-notification>"):
        return "(background task notice)"
    return None if not text or text.startswith(("<system-reminder>", "<local-command-")) else text


def events(record: dict):
    """(kind, call id, data) of one transcript entry. kind: in, text, tool or result. Thinking is not shown."""
    if "payload" in record:  # Codex
        payload = record["payload"]
        what = payload.get("type")
        if record.get("type") != "response_item":
            return
        if what == "message" and payload.get("role") in ("assistant", "user"):
            text = flat([{"text": part.get("text")} for part in payload.get("content") or []]).strip()
            if payload["role"] == "user":
                if text and not text.startswith(("<", "# AGENTS")):
                    yield "in", None, text
            elif text:
                yield "text", None, text
        elif what in ("function_call", "custom_tool_call"):
            yield "tool", payload["call_id"], (payload.get("name", "tool"), payload.get("input") or payload.get("arguments") or "")
        elif what in ("function_call_output", "custom_tool_call_output"):
            yield "result", payload["call_id"], (flat(payload.get("output")), None)  # Codex marks no error.
        return
    if record.get("isMeta") or record.get("isSidechain") or record.get("isCompactSummary"):
        return
    kind = record.get("type")
    if kind == "attachment" and record["attachment"].get("type") == "queued_command":
        text = said(flat(record["attachment"].get("prompt")))
        if text:
            yield "in", None, text
    elif kind in ("user", "assistant"):
        content = (record.get("message") or {}).get("content")
        for part in [{"type": "text", "text": content}] if isinstance(content, str) else content or []:
            if part["type"] == "text":
                text = part["text"].strip() if kind == "assistant" else said(part["text"])
                if text:
                    yield "text" if kind == "assistant" else "in", None, text
            elif part["type"] == "tool_use":
                yield "tool", part["id"], (part["name"], part.get("input"))
            elif part["type"] == "tool_result":
                yield "result", part["tool_use_id"], (flat(part.get("content")), bool(part.get("is_error")))


def command_marks(record: dict, found: list, commands: tuple) -> tuple:
    """Carry Codex script outcomes between lines. A command event has no tool call id."""
    calls, cells = commands
    payload = record.get("payload", {})
    if record.get("type") == "event_msg" and payload.get("type") == "item_completed":
        item = payload.get("item") or {}
        code = item.get("exit_code")
        if item.get("type") == "CommandExecution" and type(code) is int and code and len(calls) == 1:
            ident, (name, cell, failed) = next(iter(calls.items()))
            if name == "exec" and not cells or name == "wait" and cells == {cell}:
                return {ident: (name, cell, True)}, cells
    if record.get("type") != "response_item" or not found:
        return commands
    kind, ident, data = found[0]
    if kind == "tool":
        name, arguments = data
        script = "exec" if payload.get("type") == "custom_tool_call" and name == "exec" else ""
        cell = None
        if name == "wait" and cells:
            try:
                cell = str(json.loads(arguments).get("cell_id"))
            except (ValueError, TypeError, AttributeError):
                pass
            if cell in cells:
                script = "wait"
        return {**calls, ident: (script, cell, False)}, cells
    if kind == "result" and ident in calls:
        name, cell, failed = calls[ident]
        calls = {key: value for key, value in calls.items() if key != ident}
        if name:
            output, _ = data
            if yielded := re.match(r"Script running with cell ID (\S+)", output):
                cells = cells | {yielded[1]}
            elif name == "wait":
                cells = cells - {cell}
            found[0] = kind, ident, (output, failed or output.startswith("Script failed"))
        return calls, cells
    return commands


def entries(path: str, offset: int = 0, commands: tuple | None = None):
    """(start, end, events, command state) of each whole line after offset."""
    with open(path, "rb") as handle:
        handle.seek(offset)
        for line in handle:
            if not line.endswith(b"\n"):
                return
            start, offset = offset, offset + len(line)
            try:
                record = json.loads(line)
                found = list(events(record))
                if commands is not None:
                    commands = command_marks(record, found, commands)
            except (ValueError, KeyError, TypeError, AttributeError):
                found = []
            yield start, offset, found, commands


def spoke_since(path: str | None, since: float | None) -> bool:
    """Whether the agent wrote a message after this time. Its last ones are enough to look at."""
    from datetime import datetime
    if not path or not since:
        return False
    try:
        with open(path, "rb") as handle:
            handle.seek(max(0, os.path.getsize(path) - MOST))
            lines = handle.read().splitlines()
    except OSError:
        return False
    for line in reversed(lines):
        try:
            record = json.loads(line)
            if datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp() < since:
                return False
            if any(kind == "text" for kind, *_ in events(record)):
                return True
        except (ValueError, KeyError, TypeError, AttributeError):  # Cut, or an entry without a time.
            continue
    return False


def doing(path: str | None) -> dict:
    """What an agent at work is at, from the end of its transcript: {"tool": (name, input) or None, "since", "said"}.

    T3 shows a call as begun, but not for how long, and a turn opened later does not show it at all."""
    from datetime import datetime
    try:
        with open(path or "", "rb") as handle:
            handle.seek(max(0, os.path.getsize(path) - MOST))
            lines = handle.read().splitlines()
    except OSError:
        return {}
    calls, last, spoken = {}, None, ""
    for line in lines:
        try:
            record = json.loads(line)
            found = list(events(record))
            at = datetime.fromisoformat(record["timestamp"].replace("Z", "+00:00")).timestamp()
        except (ValueError, KeyError, TypeError, AttributeError):  # Cut, or an entry without a time.
            continue
        for kind, ident, data in found:
            last = at
            if kind == "tool":
                calls[ident] = data, at
            elif kind == "result":
                calls.pop(ident, None)
            elif kind == "in":
                calls, spoken = {}, ""  # A new turn: what was cut off before it goes on no more.
            else:
                spoken = data
    if not last:
        return {}
    tool, since = min(calls.values(), key=lambda one: one[1]) if calls else (None, last)
    return {"tool": tool, "since": since, "said": spoken}


def tail(path: str) -> tuple[int, set]:
    """Where the last LAST entries begin, and the calls cut off before there, whose results must not show."""
    starts: list[tuple[int, list]] = []
    for start, _, found, _ in entries(path):
        if found:
            starts.append((start, [ident for kind, ident, _ in found if kind == "tool"]))
    if len(starts) <= LAST:
        return 0, set()
    return starts[-LAST][0], {ident for _, calls in starts[:-LAST] for ident in calls}


# What a tool call did, from what is known to be harmless: nothing is taken out of the rest, which is never copied.
FILE_TOOLS = ("Read", "Edit", "MultiEdit", "Write", "NotebookEdit")
SHELLS = ("Bash", "exec", "exec_command", "shell", "shell_command", "local_shell")
PATCHED = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$", re.M)
AGENTS = ("Agent", "Task")
CODE_MODE = re.compile(r"""\bcmd["']?\s*:\s*(["'`])((?:\\.|(?!\1)[^\\])*)\1""")  # Codex calls its shell from a script.
# Programs that run another, which is the one to name.
WRAPPER = re.compile(r"[ \t]*(?:sudo|env|nohup|rtk(?: proxy)?|timeout[ \t]+\d+[smhd]?)[ \t]+(?=[A-Za-z._/])")
MODULE = re.compile(r"[ \t]+-m[ \t]+([A-Za-z_][\w.]*)(?=[ \t\r\n;&|]|$)")
# The second word of a command is shown only where it is one of these: any other word may be a secret.
SUBCOMMANDS = {program: set(words.split()) for programs, words in (
    ("git", "add am apply bisect blame branch checkout cherry-pick clean clone commit config describe diff fetch grep init log"
            " ls-files merge mv pull push rebase remote reset restore rev-parse rm show stash status submodule switch tag"
            " worktree"),
    ("npm pnpm yarn", "add audit build ci exec init install link list ls outdated publish remove run start test uninstall"
                      " update"),
    ("cargo", "add bench build check clean clippy doc fmt init install new publish run test tree update"),
    ("docker podman", "build compose cp exec images inspect login logs ps pull push restart rm rmi run start stop"),
    ("pip pip3 uv", "add build check download freeze install list lock pip publish remove run show sync tool uninstall venv"),
    ("cortex", "install ok orch orient skill"),
    ("orch", "add ask capacity claim decide progress release report resume room say start status stop t3 wait"),
    ("icm", "health recall recall-context store topics update"),
    ("systemctl", "daemon-reload disable enable is-active list-units reload restart start status stop"),
) for program in programs.split()}
CD = re.compile(r"""\s*cd\s+(?:"[^"\n]*"|'[^'\n]*'|[^\s;&|"']+)[ \t]*(?:&&|;|\n)\s*""")
WORD = re.compile(r"[ \t]*([A-Za-z0-9._/][A-Za-z0-9._/-]*)(?=[ \t\r\n;&|]|$)")
# Codex says how a command ended above its output, or in the JSON of it.
EXITED = re.compile(r"^(?:(?:Exit code:?|Process exited with code) *-?[1-9]|Script failed)", re.M)


def leading(command) -> str:
    """The program a command starts with, and its subcommand where that is a known one; … says that there is more."""
    if isinstance(command, list):
        if len(command) == 3 and str(command[0]).endswith("sh") and command[1] in ("-c", "-lc"):
            command = command[2]
        else:
            import shlex
            command = shlex.join(map(str, command))
    command = str(command or "")[:MOST].strip()
    at, words = 0, []
    while found := CD.match(command, at) or WRAPPER.match(command, at):
        at = found.end()
    if found := WORD.match(command, at):
        program, at = found[1], found.end()
        words.append(program)
        second = WORD.match(command, at)
        module = program in ("python", "python3") and MODULE.match(command, at)
        if module:
            words += ["-m", module[1]]
            at = module.end()
        elif second and second[1] in SUBCOMMANDS.get(program, ()):
            words.append(second[1])
            at = second.end()
    return " ".join([*words, "…"] if command[at:].strip() else words)


def brief(name: str, data) -> str:
    """The short line of a tool call, or nothing."""
    args = data
    if isinstance(data, str) and data.lstrip().startswith("{"):
        try:
            args = json.loads(data)
        except (ValueError, RecursionError):
            args = None
    args = args if isinstance(args, dict) else {}
    if name in FILE_TOOLS:
        return str(args.get("file_path") or args.get("notebook_path") or "")
    if name == "apply_patch":
        return " ".join(PATCHED.findall(str(args.get("input") or data)[:MOST]))
    if name in ("Grep", "Glob"):
        return str(args.get("path") or "")
    if name not in SHELLS + AGENTS:  # Another tool's description may be all it was given to write.
        return ""
    said = args.get("description")
    if said or name in AGENTS:
        return str(said or "")
    command = args.get("command") or args.get("cmd")
    if not args and isinstance(data, str):
        found = CODE_MODE.search(data[:MOST])
        command = found[2] if found else "" if "tools." in data else data
    return leading(command)


def exited(output: str) -> bool:
    """Whether a Codex result says a command failed."""
    if output.lstrip().startswith("{"):
        try:
            result = json.loads(output)
        except (ValueError, RecursionError):
            return False
        inner = result.get("metadata")  # Codex puts it there beside the output.
        code = result.get("exit_code", inner.get("exit_code") if isinstance(inner, dict) else None)
        return type(code) is int and code != 0
    return bool(EXITED.search(output[:MOST].split("\nOutput:", 1)[0]))


def heading(name: str, data, full: bool = False) -> tuple[str, str]:
    """(title, what else is shown of the input) of a tool call."""
    if not full:
        line = " ".join(clean(brief(name, data)).split())
        if name in SHELLS + AGENTS:
            line = line[:80]
        return f"{clean(name, 80)}: {line[:80]}" if line else clean(name, 80), line[:TOOL]
    if isinstance(data, dict):
        main = next((data[key] for key in ("command", "file_path", "pattern", "description", "query", "prompt") if data.get(key)),
                    None)
        data = main or json.dumps(data, ensure_ascii=False)
    text = clean(data, TOOL)
    first = text.strip().splitlines()[0][:80] if text.strip() else ""
    return f"{clean(name, 80)}: {first}", text


def chunk(text: str) -> dict:
    return {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}


# What the engine types to a lead: its opening prompt and its bells. Nobody's words, so the user's own thread leaves them out.
ENGINE_INPUT = re.compile(r"\[orch\]|You are orch[\w-]* of run ")


def update(kind: str, ident: str | None, data, full: bool = False) -> dict:
    """One event as an ACP session update. Unless full, no input and no output of a tool is copied."""
    if kind == "in":
        text = " ".join(clean(data, QUOTE).split())
        return chunk(f"> **To the pane:** {text}\n\n")
    if kind == "text":
        return chunk(clean(data, TEXT) + "\n\n")
    if kind == "tool":
        title, text = heading(*data, full)
        sort = {"Bash": "execute", "exec": "execute", "Read": "read", "Grep": "read", "Glob": "read", "Edit": "edit",
                "Write": "edit"}.get(data[0], "other")
        return {"sessionUpdate": "tool_call", "toolCallId": ident, "title": title, "kind": sort, "status": "in_progress",
                **({"rawInput": {"command": text}} if text else {})}
    output, failed = data
    ended = "failed" if failed or failed is None and exited(output) else "completed"
    return {"sessionUpdate": "tool_call_update", "toolCallId": ident, "status": ended,
            **({"content": [{"type": "content", "content": {"type": "text", "text": clean(output, TOOL)}}]} if full else {})}


# -- what is asked -----------------------------------------------------------
def split_option(option: str) -> tuple[str, str]:
    """(name, about) of "NAME: about". A name ends only at a colon before white space or the end: "10:30" is one."""
    name, *about = re.split(r":(?=\s|$)", str(option), maxsplit=1)
    return name.strip(), "".join(about).strip()


def command_block(run: str, one: dict, trust: dict) -> str:
    """What to type in a terminal for this need, as the last resort."""
    import shlex
    key, text = one["key"], one["text"]
    if one["item"] or re.fullmatch(r"D\d+", key):
        lines = [f'cortex orch decide {key} "..." --run {run}']
    elif key.startswith("trust "):
        folder = key[6:]
        lines = [f"cd {shlex.quote(folder)} && {agent}" for agent in sorted(trust.get(folder) or ["claude"])]
    elif key == "claude":
        lines = ["claude   # then type /login"]
    elif key == "codex":
        lines = ["codex login"]
    elif key == "asleep":
        lines = [f"cortex orch status {run}"]  # It names each way to wake the run.
    elif "cortex orch stop" in text:
        lines = [f"cortex orch stop {run}", f"cortex orch resume {run}"]
    elif "cortex orch resume" in text or text.startswith("The run was cut off"):
        lines = [f"cortex orch resume {run}"]
    else:
        lines = [f"cortex orch attach {run}"]
    above = []
    if any(clean(part) != part for part in [key, *lines]):  # A folder may hold what must not be shown.
        above, lines = ["The folder is named there, not here:"], [f"cortex orch status {run}"]
    return "\n".join([*above, "```bash", *lines, "```"])


# Marks and spaces that are not seen or turn the text round, beyond what Unicode's categories say.
UNSEEN_TOO = frozenset((0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, *range(0x180B, 0x1810), 0x2800, 0x3164, 0xFFA0,
                        *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)))


def unshowable(text: str) -> str:
    """What in a line a card would not show as it is, or could pass for something else, such as "U+200B", else "". Also
    two blanks in a row, a mark laid over a letter and a letter written right to left."""
    import unicodedata
    if found := unseen(text):
        return found
    if "  " in text:
        return "two blanks in a row"
    for one in text:
        if unicodedata.category(one) in ("Mn", "Me") or unicodedata.bidirectional(one) in ("R", "AL", "AN"):
            return f"U+{ord(one):04X}"
    return ""


def unseen(text: str) -> str:
    """The first character of a line that is not seen or turns the text round, else "". """
    import unicodedata
    for one in text:
        sort = unicodedata.category(one)
        if sort[0] == "C" or sort in ("Zl", "Zp") or sort == "Zs" and one != " " or ord(one) in UNSEEN_TOO:
            return f"U+{ord(one):04X}"
    return ""


def shown_whole(text: str, most: int) -> bool:
    """Whether a card shows all of a text as it is: nothing hidden in it, taken out of it or cut off."""
    return len(text) <= most and not unshowable(text) and clean(text) == text


def held_choices(item: dict) -> list[list[str]] | None:
    """The buttons of each tap of a question of a held kind, or None when none of them may allow anything.

    Where the options are exact limit changes, one tap picks one. Else the first button allows what the field says."""
    kind = item.get("kind")
    if item.get("exact") and kind == "spending":
        names = [split_option(option)[0] for option in item.get("options") or []]
        whole = names and len(set(names)) == len(names) and all(name and shown_whole(name, 200) for name in names)
        return [names] if whole else None
    field = SCOPE_FIELDS.get(kind)
    value = item.get(field) if field else None
    if not isinstance(value, str) or not value:
        return None
    if not all(shown_whole(str(item.get(name) or ""), FIELD_MOST[name]) for name in (field, "not_included", "used_by", "command", "folder_run")):
        return None
    taps = [[f"Allow: {value}", DENY]]
    if kind in DOUBLE:
        taps.append([f"Yes, {DOUBLE[kind]}: {value}", LEAVE])
    return taps if all(clean(label) == label for tap in taps for label in tap) else None


def card_hash(key: str, item: dict) -> str:
    """Of what a card of a held question shows and offers, so that a tap never settles another question than that."""
    import hashlib
    seen = [key, *(item.get(name) for name in ("kind", "question", "folder", "amount", "action", "not_included", "options",
                                                "exact"))]
    seen += [item["brings"]] if item.get("brings") else []  # Apart, so that older cards keep their hash.
    seen += [[name, item[name], item.get("folder_run"), item.get("files")] for name in ("used_by", "command") if item.get(name)]
    return hashlib.sha256(json.dumps(seen).encode()).hexdigest()


def tame(text, cut: int) -> str:
    """The lead's words on a card of a held question: one line, and nothing that could hide or recast what follows."""
    return " ".join(clean(text, cut).split()).replace("<", "\u2039").replace("```", "\'\'\'").replace("~~~", "\'\'\'")


def short_name(item: dict) -> str:
    """The question's short name. Cleaned first: a name cut from a question could hold half of a secret."""
    import decisions
    return clean(decisions.name_of({"name": item.get("name"), "question": clean(item.get("question", ""))}), 80)


def fenced(text: str) -> str:
    """Shown as it is written."""
    marks = "`" * max([3, *(len(found) + 1 for found in re.findall("`+", text))])
    return f"{marks}\n{text}\n{marks}"


def exact_lines(item: dict, tap: int) -> list[str]:
    """What exactly would be allowed, in full."""
    if item.get("exact"):
        names = "\n".join(split_option(option)[0] for option in item["options"])
        return [f"Each button is the exact change it makes:\n{fenced(names)}"]
    field = SCOPE_FIELDS[item["kind"]]
    called = {"folder": "The folder to trust, this one only and nothing above, below or beside it:",
              "amount": "The amount:", "action": "What would be allowed:"}[field]
    lines = [f"{called}\n{fenced(item[field])}"]
    if item.get("not_included"):
        lines.append(f"Not included:\n{fenced(item['not_included'])}")
    if item.get("used_by"):
        lines.append(f"Who uses it now:\n{fenced(item['used_by'])}")
    if item.get("command"):
        lines.append(f"Your yes lets Panoptes run exactly this, once, past the agent's own safety check:\n{fenced(item['command'])}")
        lines.append(f"Run in:\n{fenced(item['folder_run'])}")
    if item["kind"] in DOUBLE and not tap:
        lines.append("Allow brings a second card. Nothing is allowed until you tap that one too.")
    return lines


def make_form(run: str, one: dict, trust: dict, tap: int = 0, unchecked: str = "", own: bool = False) -> tuple[dict, dict]:
    """(the parameters of the elicitation, what is kept to read its answer). `tap` 1 is the second card of a DOUBLE
    kind, `unchecked` says why T3 cannot be asked who taps, and `own` that it is shown in the thread the user started
    the run from, where what they write reaches the lead."""
    key, item = one["key"], one["item"]
    name = clean(key, 80)
    question = bool(item) and bool(re.fullmatch(r"Q\d+", key))
    open_ = question and item.get("state") == "open"
    held = open_ and item.get("kind") in SCOPE_FIELDS
    light = open_ and item.get("kind") in ANSWERABLE
    taps = held_choices(item) if held and not unchecked else None
    raws = [str(raw) for raw in item.get("options") or []] if light else []
    free = light and not raws and bool(item.get("free_text"))
    head = [name]  # No markup: T3 also shows a card as one plain line, where stars would show.
    if item:
        import decisions
        items = one.get("items") or {key: item}
        head += [tame(short_name(item), 80), tame(decisions.place(items, key), 80) if key in items else ""]
    head = " · ".join(filter(None, [*head, f"run {run}"]))
    choices, names = [], {}
    if light:
        called = [split_option(raw)[0] for raw in raws]
        # (what is recorded, the name shown, about it). Cleaned whole, then split, or a secret after the colon passes.
        # An older record's name that does not tell which option is meant gives way to the whole option.
        options = [(name if name and called.count(name) == 1 else raw, *split_option(clean(raw))) for name, raw in zip(called, raws)]
        pick = str(item.get("pick") or "").strip()
        meant = {pick, split_option(pick)[0]} - {""}
        found = [i for i, name in enumerate(called) if name in meant]
        if not found:  # "rust" and "Rust" may both be options, so only a single one is taken for the pick.
            found = [i for i, name in enumerate(called) if name.casefold() in {one.casefold() for one in meant}]
            found = found if len(found) == 1 else []
        if found:
            options.insert(0, options.pop(found[0]))
        elif pick:
            options.insert(0, (pick, clean(pick), "The recommendation."))
        for option, shown, about in options:
            const = base = " ".join(clean(shown, 80).split()) or "Option"
            number = 1
            while const in names or const in (TERMINAL, CHAT):
                number += 1
                const = f"{base} ({number})"
            names[const] = option
            title = f"{const} (recommended)" if pick and not choices else const
            choices.append({"const": const, "title": title, "description": " ".join(clean(about, 400).split())})
    elif taps:
        about = [split_option(clean(str(option)))[1] for option in item.get("options") or []] if item.get("exact") else \
            ["Brings the second card. Nothing is allowed yet.", "Nothing is allowed."] if len(taps) > 1 and not tap else \
            ["Allows exactly what the card says, and nothing else.", "Nothing is allowed."] if not tap else \
            ["The second and last tap: this allows it.", "Nothing is allowed."]
        for label, more in zip(taps[tap], about):
            names[label] = label
            choices.append({"const": label, "title": label, "description": " ".join(more.split())[:400]})
        if NOT_NOW not in names:  # Not in `names`: it answers nothing.
            choices.append({"const": NOT_NOW, "title": NOT_NOW,
                            "description": "Records nothing. It comes back when you next write here."})
    answerable = bool(choices) and light or free
    if not (choices or free):
        only = CHAT if question else TERMINAL
        choices = [{"const": only, "title": only, "description": "Records nothing in the run."}]
    head += " needs your answer." if answerable or taps else " needs you."
    if held:
        lines = [head, "The second and last step: tap the button that names it, or leave it." if tap else tame(item.get("question", ""), 600)]
        if taps:
            lines += exact_lines(item, tap)
            if item.get("brings"):
                lines.append(tame(item["brings"], 6000))
        for field, label in (("only_you", "Why it is yours"), ("pick", "Recommended"), ("why", "Because"), ("undo", "To undo")):
            if item.get(field) and not (tap and field == "only_you"):
                said = str(item[field])
                if field == "pick" and not item.get("exact"):  # Only Allow and Don't allow go by a short word.
                    said = "don\'t allow" if said == DENY else "allow" if said.startswith("Allow: ") else said
                lines.append(f"{label}: {tame(said, 400)}")
    elif item:
        lines = [head, clean(item.get("question", ""), 600)]
        if item.get("free_text") and light:
            lines.append(f"A useful answer says: {clean(item['free_text'], 400)}")
            if item.get("secret"):
                lines.append("Your answer goes into a private file on this machine. The log and the briefs only say where. "
                             "T3 keeps what you type in this chat.")
        lines += [f"{label}: {clean(item[field], 400)}" for field, label in
                  (("only_you", "Why it is yours"), ("pick", "Recommended"), ("why", "Because"), ("undo", "To undo")) if item.get(field)]
    else:
        lines = [head, clean(one["text"], 1000)]
    if item:  # Tasks are often queued after the question, and the form is not drawn again for them.
        lines.append(f"Waiting for it: {', '.join(one['waiting'])}; other work goes on." if one["waiting"] else "Other work goes on.")
    if not (answerable or taps):
        if question:  # Never a command: plain words in the chat answer it.
            vague = held and not (item.get("exact") or item.get(SCOPE_FIELDS[item["kind"]]))
            why = (unchecked and "T3 cannot tell here who taps, so no button can allow it." or
                   vague and "It was asked without saying exactly what would be allowed, so no button can allow it." or
                   held and "Not all of what would be allowed can be shown here, so no button can allow it." or
                   "This one has no card.")
            if not own:
                lines += [why, f"Tell the agent you talk to your answer in plain words, and that it is for {name}."]
            elif not held:
                lines += [why, f"Write your answer here and say that it is for {name}: the lead gets it."]
            elif unchecked:
                lines += [why, "Typed words here allow nothing, so it stays open. To answer it without a card, in a terminal:"
                               f"\n\n{command_block(run, one, trust)}"]
            else:
                lines += [why, "Typed words here allow nothing, so it stays open. Write here and the lead gets it: it can "
                               "ask again with exactly what would be allowed, which brings a button."]
        else:
            if own:
                lines = [in_own_thread(line) for line in lines]
            if "agent you talk to" not in one["text"]:
                ask = "which way to go, in your own words." if item else "what you want done."
                lines.append(f"{'Write here' if own else 'Tell the agent you talk to'} {ask}")
            lines.append(f"Last resort, in a terminal:\n\n{command_block(run, one, trust)}")
    message = "\n\n".join(lines).strip()
    title = name
    if free:
        fields = {"answer": {"type": "string", "title": title}}
    else:
        fields = {"answer": {"type": "string", "title": title, "oneOf": choices}}
        if light:
            fields["answer__other"] = {"type": "string", "title": "Your own answer"}
    kept = {"key": key, "text": one["text"], "message": message, "answerable": answerable, "names": names}
    if free:
        kept["free"] = True
    if taps:
        kept.update(held=True, hash=card_hash(key, item), tap=tap, want=len(taps), exact=bool(item.get("exact")))
    return {"mode": "form", "message": message, "requestedSchema": {"type": "object", "properties": fields}}, kept


def old_card(state: dict, texts: list[str]) -> tuple[dict, str] | None:
    """(the form, the answer) of a prompt T3 makes of a card it was still showing: its whole message, then the answer."""
    found = [(one, text[len(one["message"]) + 1:]) for one in state.get("forms", []) for text in [*texts, *map(unmarked, texts)]
             if text.startswith(one["message"] + "\n")]
    return max(found, key=lambda pair: len(pair[0]["message"]), default=None)


def decide_command(key: str, run: str) -> list[str]:
    here = os.path.dirname(os.path.abspath(__file__))
    return [sys.executable, os.path.join(here, "orch.py"), "decide", key, "--from", "t3", "--run", run, "--stdin"]


LAUNCH_ENV = ("CORTEX_ORCH_TMUX_SOCKET", "TMUX_TMPDIR", "CORTEX_ORCH_AGENT_CMD")


def start_decide(folder: str, key: str, answer: str, out):
    """`cortex orch decide` as from the user's terminal: without any pane's marks, and on its own.

    The answer goes on stdin, as an option's name may be a secret the form did not show, and arguments can be read."""
    import subprocess
    import tempfile
    env = {name: value for name, value in os.environ.items()  # T3's server may have been started from an agent's shell.
           if name not in ("CORTEX_ORCH_PANE", "CORTEX_ORCH_RUN", *AGENT_MARKS) and not name.startswith("TMUX")}
    config = read_json(os.path.join(folder, "run.json"))
    env["PATH"] = config.get("path") or env.get("PATH", "")
    saved = View(folder).rows()[0].get("launch_env", config.get("launch_env"))
    if isinstance(saved, dict):  # Old runs may have these in run.json or nowhere.
        for name in LAUNCH_ENV:
            env.pop(name, None)
            if name in saved:
                env[name] = saved[name]
    with tempfile.TemporaryFile() as given:  # A file: writing it cannot block, and only its owner can read it.
        given.write(answer.encode(errors="replace"))
        given.seek(0)
        return subprocess.Popen(decide_command(key, os.path.basename(folder)), env=env, cwd="/", start_new_session=True,
                                stdin=given, stdout=out, stderr=subprocess.STDOUT)


class Job:
    """One answer on its way to the run."""

    def __init__(self, key: str, answer: str, said: str | None = None, held: dict | None = None):
        """`answer` goes to the command; `said` is what should then be on record, where that is not the same."""
        self.key, self.answer, self.said = key, answer, answer if said is None else said
        self.held, self.notes = held, []
        self.proc = self.out = None
        self.again = self.refused = False  # Again: an earlier agent may have sent it already.

    def done(self, folder: str) -> str | None:
        """None while it goes on, else why it may not have been recorded, "" when the command said nothing against it."""
        if not self.proc:
            import tempfile
            self.out, self.deadline = tempfile.TemporaryFile(), time.monotonic() + DECIDE  # A file: nothing to block on.
            try:
                self.proc = start_decide(folder, self.key, self.answer, self.out)
            except (OSError, ValueError) as exc:
                return clean(f"the command did not start: {exc}", TOOL)
        status = self.proc.poll()
        if status is None:
            if time.monotonic() < self.deadline:
                return None
            import signal
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                pass
            self.proc.wait()
            return f"no answer from the command in {DECIDE:g}s"
        if not status:
            if self.held:  # Beyond its first line: what the answer changed, such as a limit.
                self.out.seek(0)
                self.notes = [clean(line, TOOL) for line in self.out.read(MOST).decode(errors="replace").splitlines()[1:]]
            return ""
        self.out.seek(0)
        said = self.out.read(MOST).decode(errors="replace").strip()
        self.refused = status == 1 and "Traceback" not in said  # Its own word, not a death.
        lines = said.splitlines()
        return clean(lines[-1] if lines else f"the command failed with exit {status}", TOOL)


def outcome(job: Job, item: dict, why: str, tell: str = "tell the agent you talk to") -> str:
    """What the thread says: a refusal as the command gave it, else as the database has it."""
    if item.get("state") == "settled" and not job.refused:
        answer = clean(item.get("answer", ""), 600)
        import keys  # Here: it imports this file.
        if item.get("via") == "t3" and (item.get("answer") == job.said or keys.holds(item, job.said)):
            import decisions
            said = {**item, "name": short_name(item), "answer": answer, "was": clean(item.get("was") or "", 600),
                    "options": [clean(option) for option in item.get("options") or []]}
            again = clean(decisions.settled_line(job.key, said, tell), 1500)
            return "".join(f"{one}\n\n" for one in (f"*Recorded: {job.key}, answered in T3: {answer}*", again, *job.notes))
        return f"*Not recorded, it came late: {job.key} is already settled by {item.get('by')}: {answer}*\n\n"
    still = f" {job.key} is still open." if item.get("state") == "open" else ""
    return f"*Not recorded: {why.rstrip('.') or 'the run does not have it'}.{still}*\n\n"


# -- the agent T3 starts -----------------------------------------------------
QUIET = seconds("CORTEX_ORCH_T3_QUIET", 3)  # Claude Code writes an entry up to some seconds late.
TICK = seconds("CORTEX_ORCH_T3_TICK", 1)
LIMIT = seconds("CORTEX_ORCH_T3_LIMIT", 15)  # for the settle call, and for one that closes a form
DECIDE = seconds("CORTEX_ORCH_T3_DECIDE", 30)  # for the command that records an answer
PROOF = seconds("CORTEX_ORCH_T3_PROOF", 5)  # to find a card's id at T3, and for T3 to have the record of a tap
CARD = seconds("CORTEX_ORCH_T3_CARD", 2)  # before a card that would not close is tried again, then twice as long
CARD_TRIES = 3    # after which the next form is asked anyway: a hidden question is worse than two cards
FORMS = 20        # requests T3 has not answered that are remembered
BACK = 10         # pages of messages read back for the record of a tap
RESULT = 4000     # characters shown of a finished run's result
STEP = 100        # transcript lines between two looks at what T3 says
ALIVE = 5         # seconds between marks that a turn is still followed
STALE = 30        # a mark older than this is from an agent that no longer looks
ENGINE = re.compile(r"Panoptes view: (\S+) (lead|T[1-9]\d*) ([0-9a-f]{32})")
RESTARTED = "Continue where you left off"  # T3's own, after it restarted under an open turn.


def view_line(run: str, lane: str, key: str) -> str:
    """The message that binds a thread to a lane, and that opens its next turn. The key shows the keeper wrote it."""
    return f"Panoptes view: {run} {lane} {key}"


def bindable(folder: str, lane: str, key: str) -> bool:
    """Whether a run has the view on and this is the key its keeper made for the lane. Reads nothing of any pane."""
    record = read_json(os.path.join(folder, "t3", "threads.json")).get("lanes", {}).get(lane, {})
    return read_json(os.path.join(folder, "run.json")).get("t3") == "auto" and record.get("key") == key


def state_path(folder: str, lane: str) -> str:
    return os.path.join(folder, "t3", f"{lane}.json")


def lane_state(folder: str, lane: str) -> dict:
    """What the agent of a lane last wrote: session, cursors, transcript, open, pid, seen, settle, error."""
    try:
        with open(state_path(folder, lane), encoding="utf-8") as handle:
            found = json.load(handle)
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def following(state: dict) -> bool:
    """Whether a turn is open and its agent still looks."""
    if not state.get("open") or time.time() - state.get("seen", 0) > STALE:
        return False
    try:
        os.kill(state["pid"], 0)
    except (OSError, KeyError, TypeError):
        return False
    return True


def private(path: str, flags: int) -> int:
    """For open(): answers and option names are kept unshortened, for their owner only."""
    return os.open(path, flags, 0o600)


def save(folder: str, lane: str, state: dict) -> None:
    path = state_path(folder, lane)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = f"{path}.{os.getpid()}.tmp"
    with open(temp, "w", encoding="utf-8", opener=private) as handle:
        json.dump(state, handle)
    os.replace(temp, path)


@contextlib.contextmanager
def locked_lane(folder: str, lane: str):
    import fcntl
    path = state_path(folder, lane)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "a", opener=private) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield lane_state(folder, lane)


def bound_to(session: str) -> tuple[str, str] | None:
    """(run, lane) a session of an earlier agent process was bound to."""
    try:
        runs = os.listdir(home())
    except OSError:
        return None
    for run in runs:
        folder = os.path.join(home(), run)
        if os.path.islink(folder):
            continue
        try:
            names = os.listdir(os.path.join(folder, "t3"))
        except OSError:
            continue
        for name in names:
            lane = name[:-5]
            if name.endswith(".json") and re.fullmatch(r"lead|T\d+", lane) and session in lane_state(folder, lane).get("sessions", []):
                return run, lane
    return None


def asked(blocks: list) -> list[str]:
    """The texts that could be the message itself: without what T3 wraps around it, and as it came."""
    texts = [block.get("text", "") for block in blocks if isinstance(block, dict) and block.get("type") == "text"]
    whole = "\n".join(texts)
    if "<user_request>" in whole:  # The outermost pair: an answer may hold the same words, wrapped or not.
        texts.insert(0, whole.split("<user_request>", 1)[1].rsplit("</user_request>", 1)[0])
    return [text.strip() for text in texts if text.strip()]


def unmarked(text: str) -> str:
    """Without the note T3 puts before a message an agent sent."""
    if text.startswith("[T3 Code:") and "]" in text:
        return text.split("]", 1)[1].strip()
    return text


# What a need of the engine says of "the agent you talk to", and what is true where the user writes to the lead itself.
# In order: the first that fits.
OWN_WORDS = (
    ("only its card or your chat agent takes the answer", "only a tap on its card settles it"),
    ("answer through your chat agent", "write here about it"),
    ("tell the agent you talk to to stop the run and resume it", "send /stop, then write here to resume it"),
    ("tell the agent you talk to to resume the run", "to resume the run, send /stop and then write here"),
    ("tell the agent you talk to to resume it", "to resume it, send /stop and then write here"),
    ("tell the agent you talk to the new stop line", "write here, and the lead asks you on a card for the new stop line"),
    ("tell the agent you talk to to ", "write here to have the lead "),
    ("tell the agent you talk to", "write here"),
    ("ask the agent you talk to", "write here"),
    ("is said to the agent you talk to", "is written here"),
)


# The pane that is in the way is the lead's own, so what is written here does not get past it.
OWN_LEAD = re.compile(r"(\borch-g\d+ (?:is showing a dialog|has not started)\. )Tell the agent you talk to to [^.]*\.")


def in_own_thread(text: str) -> str:
    text = OWN_LEAD.sub(lambda found: found[1] + "That is the lead itself, so writing here does not get past it.", text)
    for said, true in OWN_WORDS:
        text = re.sub(re.escape(said), lambda found, true=true:
                      true[0].upper() + true[1:] if found[0][0].isupper() else true, text, flags=re.IGNORECASE)
    return text


def started_here(folder: str) -> bool:
    """Whether the run was started from a thread of the user's, which is then its lead's."""
    lead = read_json(os.path.join(folder, "t3", "threads.json")).get("lanes", {}).get("lead")
    return bool(lead and lead.get("own"))


def only_a_view(bound: tuple[str, str] | None, other: bool = False) -> str:
    """`other`: the run's lane has another thread than this one."""
    run, lane = bound or ("RUN", "lead")
    folder = bound and run_dir(run)
    if folder and (other or started_here(folder)):  # That is where the user writes.
        return ("This is only a view of the run: nobody reads what is typed here. Write in the run's own thread, where "
                "the lead gets it, or in a new thread for new work.\n\n")
    to = "" if lane == "lead" else f" {lane}"
    return ("This is only a view of the run: nobody reads what is typed here. Tell the agent you talk to what you want said "
            f'to it. Last resort, in a terminal: cortex orch say{to} "..." --run {run}\n\n')


def send(message: dict) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
    sys.stdout.flush()


def show(session: str, change: dict) -> None:
    send({"method": "session/update", "params": {"sessionId": session, "update": change}})


class Bridge:
    """A short talk with the MCP server T3 hands over, which is how a thread changes itself."""

    def __init__(self, server: dict):
        import subprocess
        env = {**os.environ, **{one["name"]: one["value"] for one in server.get("env") or []}}
        self.proc = subprocess.Popen([server["command"], *server.get("args", [])], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
        self.deadline, self.count, self.rest = time.monotonic() + LIMIT, 0, b""

    def write(self, message: dict) -> None:
        self.proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
        self.proc.stdin.flush()

    def call(self, method: str, params: dict) -> dict:
        self.count += 1
        self.write({"id": self.count, "method": method, "params": params})
        while True:
            while b"\n" in self.rest:
                line, self.rest = self.rest.split(b"\n", 1)
                reply = json.loads(line)
                if reply.get("id") == self.count and "method" not in reply:
                    if "error" in reply:
                        raise OSError(f"{method}: {reply['error']}")
                    return reply.get("result") or {}
            left = self.deadline - time.monotonic()
            if left <= 0 or not select.select([self.proc.stdout], [], [], left)[0]:
                raise OSError(f"no answer to {method} in {LIMIT:g}s")
            more = os.read(self.proc.stdout.fileno(), 65536)
            if not more:
                raise OSError("the bridge closed")
            self.rest += more

    def close(self) -> None:
        self.proc.kill()
        self.proc.wait()


def bridged(servers: list, work) -> str | None:
    """Do work(call a tool of T3) over the MCP server T3 gave. Says why when that did not work."""
    server = next((one for one in servers or [] if one.get("name") == "t3-code" and one.get("command")), None)
    if not server:
        return "T3 gave no MCP server"
    bridge = None
    try:
        bridge = Bridge(server)
        bridge.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                   "clientInfo": {"name": "panoptes", "version": "1"}})
        bridge.write({"method": "notifications/initialized"})

        def tool(name: str, arguments: dict) -> dict:
            result = bridge.call("tools/call", {"name": name, "arguments": arguments})
            if result.get("isError"):
                raise OSError(flat(result.get("content")) or "refused")
            return result

        work(tool)
        return None
    except Exception as exc:  # Whatever is wrong with the bridge, the turn still has to end.
        return clean(str(exc) if type(exc) is OSError else f"{type(exc).__name__}: {exc}", TOOL)
    finally:
        if bridge:
            bridge.close()


def settle(servers: list) -> str | None:
    """Ask T3 to settle this thread once the turn ends."""
    return bridged(servers, lambda tool: tool("t3_thread_organize", {"action": "settle"}))


def close_card(servers: list, message: str, text: str) -> str | None:
    """Close the form with this message, by answering it through T3's own tool. One not found is closed already."""
    def work(tool) -> None:
        def ask(**arguments) -> dict:
            result = tool("t3_pending_request", arguments)
            return result.get("structuredContent") or json.loads(flat(result.get("content")))

        for ident in ask(action="list").get("requestIds") or []:
            questions = ask(action="read", requestId=ident).get("questions") or []
            if questions and str(questions[0].get("question", "")).strip() == message:
                ask(action="respond", requestId=ident, answers={questions[0]["id"]: text})

    return bridged(servers, work)


def whose(servers: list, folder: str, run: str, lane: str) -> str:
    """Of a thread that an engine line bound, which any agent can read and send on: "used" when the user already used
    it and it is not this lane's, so it must be let go; "other" when the lane has another thread on record and nothing
    shows this one as the user's, so it is only a view; "" when it is the lane's, or nothing says otherwise. A thread
    in doubt is never let go: that could start a run.

    Asked when the user writes, not when the line comes: a new keeper's thread gets its line before its id is on
    record. Where T3 does not say in time which thread this is, the binding stays, and `t3_lead.look` still keeps words
    from another's lead."""
    import from_t3  # Here: they import this file.
    import t3_lead
    import t3_sender
    asked = t3_lead.Beside(lambda: t3_sender.me(t3_sender.Line(servers)))
    asked.thread.join(2)
    if not asked.done() or not asked.result:
        return ""
    lanes = thread_of(folder, lane)
    if lanes == asked.result:
        return ""
    try:
        own = from_t3.read(asked.result)
    except (OSError, ValueError):
        own = None  # It shows nothing, and `t3_lead.look` says that it cannot be read.
    if own and (own["run"] not in (None, run) or own["goal"] or own["seen"]):
        return "used"
    return "other" if lanes else ""


# -- what a tap proves --------------------------------------------------------
def thread_of(folder: str, lane: str = "lead") -> str:
    """A lane's thread, the lead's unless said, as the keeper made it."""
    record = read_json(os.path.join(folder, "t3", "threads.json")).get("lanes", {}).get(lane, {})
    return str(record.get("id") or "")


class Look:
    """Something asked of T3 beside the main loop, so that neither another thread nor Stop waits for it."""

    def __init__(self, servers: list, work):
        import threading
        self.result, self.error = None, None
        self.thread = threading.Thread(target=self.run, args=(servers, work), daemon=True)
        self.thread.start()

    def run(self, servers: list, work) -> None:
        found = []
        self.error = bridged(servers, lambda tool: found.append(work(tool)))
        self.result = found[0] if found and not self.error else None

    def done(self) -> bool:
        return not self.thread.is_alive()


def structured(result: dict) -> dict:
    return result.get("structuredContent") or json.loads(flat(result.get("content")))


def requests(tool, **arguments) -> dict:
    return structured(tool("t3_pending_request", arguments))


def before_a_card(thread: str):
    """The requests that wait already. It also tries the tool that reads the record: without it no tap can be checked."""
    def work(tool) -> list:
        tool("t3_thread_read", {"threadId": thread, "view": "messages", "limit": 1})
        return requests(tool, action="list").get("requestIds") or []
    return work


def request_of(message: str, known: set):
    """The request T3 made of the card just shown: one not known before, whose question is our message."""
    def work(tool) -> str | None:
        end = time.monotonic() + PROOF
        while True:
            ours = []
            for ident in requests(tool, action="list").get("requestIds") or []:
                if ident not in known:
                    questions = requests(tool, action="read", requestId=ident).get("questions") or []
                    if questions and str(questions[0].get("question", "")).strip() == message:
                        ours.append(ident)
            if ours or time.monotonic() >= end:
                return ours[0] if len(ours) == 1 else None
            time.sleep(0.2)
    return work


def records(thread: str, idents: list):
    """What T3 has stored as the answers to these requests, None where it has nothing yet after a few seconds.

    T3 cuts a page by its size too, so after a long reply the newest one need not hold the tap: older ones are read."""
    def work(tool) -> list:
        end = time.monotonic() + PROOF
        wanted = [f"async-answer:{ident}" for ident in idents]
        while True:
            items, before = {}, None
            for _ in range(BACK):
                read = structured(tool("t3_thread_read", {
                    "threadId": thread, "view": "messages", "limit": 20, "maxCharsPerItem": 20_000,
                    **({} if before is None else {"beforePosition": before})}))
                for item in read.get("items") or []:
                    items.setdefault(item.get("messageId"), item)
                earlier = read.get("earlierPosition")
                if all(one in items for one in wanted) or type(earlier) is not int or \
                        (before is not None and earlier >= before):
                    break
                before = earlier
            found = [items.get(one) for one in wanted]
            if all(found) or time.monotonic() >= end:
                return found
            time.sleep(0.3)
    return work


def unproven(record: dict | None, message: str, label: str) -> tuple[str, bool] | None:
    """None when T3's record shows that a person tapped this button of this card, else (why not, whether T3 says
    that the answer was another's)."""
    if not record:
        return "T3 has no record of the answer", False
    if record.get("createdBy") != "user" or record.get("creationSource") not in PEOPLE:
        return f"T3 has it from {record.get('createdBy')} through {record.get('creationSource')}", True
    if record.get("textTruncated"):
        return "T3 gave only a part of the record", False
    if record.get("text") != f"{message}\n{label}":
        return "the record reads otherwise than the card and the button", True
    return None


def mark_of(entry: dict) -> str:
    """What tells one set of taps that waits to be checked from another."""
    return entry["taps"][0]["request"]


def said_by(entry: dict) -> str:
    """What the run should have on record after these taps."""
    last = entry["taps"][-1]["label"]
    return last if entry.get("exact") else DENY if last in (DENY, LEAVE) else entry["taps"][0]["label"]


def complete(entry: dict) -> bool:
    return len(entry["taps"]) >= entry["want"] or not entry.get("exact") and entry["taps"][-1]["label"] == DENY


class Turn:
    """One open T3 turn: it follows its lane until it has caught up and the pane is at rest."""

    SHARED = ("card", "card_tries", "owed", "pending", "proving", "refused")

    def __init__(self, agent: "Agent", session: str, ident, view: View, lane: str, servers: list):
        self.session, self.id, self.view, self.lane, self.servers = session, ident, view, lane, servers
        self.agent, self.form = agent, None  # The form that is open in T3, one at most.
        self.retry = 0.0                     # When a card that would not close is tried again.
        self.listing = None                  # (which card, the Look) for what waits before a held card is shown.
        self.hold = False                    # The thread is at something: no question card and no "Done" just yet.
        self.planned, self.planned_at = None, None
        with locked_lane(view.dir, lane) as state:
            if session not in state.get("sessions", []) or state.get("session") != session:
                # A thread that has shown nothing of this lane starts like a new one. What was asked stays on record.
                state = {**{name: state[name] for name in ("forms", *self.SHARED) if name in state},
                         "sessions": [*[one for one in state.get("sessions", []) if one != session], session]}
            elif state.get("open"):  # Cut off: the last piece may never have reached T3, so it goes again.
                for cursor in state.get("cursors", {}).values():
                    cursor[0] = cursor[1]
            self.state = {**state, "session": session, "open": True, "pid": os.getpid(), "seen": time.time()}
            self.state.setdefault("cursors", {})
            for stale in ("settle", "error"):  # What an earlier turn noted is no longer so.
                self.state.pop(stale, None)
            self.shared = {name: self.state.get(name) for name in self.SHARED}
            save(view.dir, lane, self.state)
        self.skip: set = set()
        self.commands: dict = {}
        self.read: tuple | None = None   # What the transcript looked like when it was last read to its end.
        self.active = time.monotonic()   # The last time there was something new, or the pane worked.
        if owed := self.state.pop("owed", []):  # What became of an answer while no turn was open.
            for text in owed:
                self.say(text)
            self.save()

    def share(self, current: dict, keep_edits: bool = False) -> None:
        """Bring in other agents' edits. An open turn can edit a field it still has the latest copy of."""
        for name in self.SHARED:
            if keep_edits and self.state.get(name) != self.shared[name] and current.get(name) == self.shared[name]:
                continue
            if name in current:
                self.state[name] = current[name]
            else:
                self.state.pop(name, None)
        self.shared = {name: self.state.get(name) for name in self.SHARED}

    def save(self) -> None:
        folder, lane = self.view.dir, self.lane
        with locked_lane(folder, lane) as current:
            if (current.get("session"), current.get("pid")) == (self.session, os.getpid()):
                self.share(current, keep_edits=True)
                save(folder, lane, self.state)

    def say(self, text: str) -> None:
        show(self.session, chunk(text))

    def follow(self, path: str) -> bool:
        """Send what is new in one transcript. True while there may be more."""
        cursors = self.state["cursors"]
        mark = stamp(path)
        if mark is None or (path, mark) == self.read:
            return False
        if path not in cursors:
            offset, self.skip = tail(path)
            if offset:
                self.say(f"*Earlier entries are not shown: this starts at the last {LAST}.*\n\n")
            cursors[path] = [offset, offset]
            self.save()
        offset = cursors[path][0]
        if mark[1] < offset:  # Written anew.
            offset = 0
            cursors[path] = [0, 0]
            self.commands.pop(path, None)
        anchor = cursors[path][2] if len(cursors[path]) > 2 else 0
        commands = self.commands.get(path)
        if commands is None:
            commands = {}, set()
            if anchor < offset:
                for _, end, _, commands in entries(path, anchor, commands):
                    if end >= offset:
                        break
        lines = 0
        full = read_json(os.path.join(self.view.dir, "run.json")).get("t3_tools") == "full"  # Anything else means short.
        own = self.own()
        for start, offset, found, after in entries(path, offset, commands):
            shown = [event for event in found if event[0] != "result" or event[1] not in self.skip]
            if own:
                shown = [event for event in shown if event[0] != "in" or not ENGINE_INPUT.match(event[2])]
            for event in shown:
                show(self.session, update(*event, full=full))
            if shown:
                if not any(commands):
                    anchor = start  # Replay from before outstanding calls, including across a restart.
                cursors[path] = [offset, start, anchor]  # A kill in between sends it twice, never not at all.
                self.state["seen"] = time.time()
                self.save()
                self.active = time.monotonic()
            else:
                cursors[path][0] = offset
            self.commands[path] = commands = after
            lines += 1
            if lines == STEP:
                return True
        self.read = path, mark
        if lines:
            self.save()
        return False

    def asking(self) -> bool | None:
        """See to what the run needs from the user. True while that keeps the turn open, None when the turn has to end."""
        if self.lane != "lead":
            return False
        view, form, agent = self.view, self.form, self.agent
        if form and form.get("control"):  # `t3_lead` sees to its own card.
            return True
        view.forget()
        where = view.name, self.lane
        if where in agent.jobs or where in agent.proofs:
            return True
        if form:
            if not form.get("request") and (look := agent.finders.get(form.get("ident"))) and look.done() and look.result:
                form["request"] = look.result  # On record before any tap of it is weighed.
                self.save()
            if since := form.get("closing"):
                return True if time.monotonic() - since < LIMIT else None
            # Less urgent or not, it keeps its form, as long as the need reads the same.
            if any((one["key"], one["text"]) == (form["key"], form["text"]) for one in view.wanted()):
                return True
            failed = self.withdraw(form["message"], f"{WITHDRAWN}: {form['key']} has changed or no longer waits")
            if failed:  # The end of the turn closes it too.
                self.state["error"] = f"the form stayed open: {failed}"
                return None
            form["closing"] = time.monotonic()
            if form.get("tap"):
                agent.drop_second(view)
            return True
        if self.hold:
            return False
        if (card := self.state.get("card")) and not self.clear(card):
            return True
        due = view.due()
        if second := agent.second.get(where):  # The second card comes at once, for the very question of the first.
            same = [one for one in view.wanted()
                    if one["key"] == second["key"] and card_hash(one["key"], one["item"]) == second["hash"]]
            if not same:
                agent.drop_second(view)
            due = same or due
        if not due:
            return False
        tap, unchecked, known = int(where in agent.second), "", []
        if due[0]["item"].get("state") == "open" and held_choices(due[0]["item"]):
            if not (thread := thread_of(view.dir)):
                unchecked = "the lead's thread is not on record"
            else:
                wanted = due[0]["key"], card_hash(due[0]["key"], due[0]["item"]), tap
                if not self.listing or self.listing[0] != wanted:
                    self.listing = wanted, Look(self.servers, before_a_card(thread))
                if not self.listing[1].done():
                    return True
                look, self.listing = self.listing[1], None
                if look.result is None:
                    unchecked = self.state["error"] = look.error or "T3 gave no list"
                else:
                    known = look.result
        if tap and unchecked:
            agent.drop_second(view)
            tap = 0
        params, self.form = make_form(view.name, due[0], view.rows()[0].get("trust") or {}, tap, unchecked, self.own())
        same = [one for one in self.state.get("forms", []) if one["message"] == params["message"]]
        if withdrawn := [text for one in same for text in one.get("withdrawn", [])]:  # Its echo may still be on the way.
            self.form["withdrawn"] = withdrawn
        self.state["forms"] = [*[one for one in self.state.get("forms", []) if one not in same], self.form][-10:]
        self.state["card"] = params["message"]
        self.save()  # Before it is sent: whoever comes next has to know that it may be on screen.
        ident = self.form["ident"] = self.agent.expect(self.view.name, self.session, self.form)
        send({"id": ident, "method": "elicitation/create", "params": {"sessionId": self.session, **params}})
        if self.form.get("held"):
            used = {one.get("request") for one in self.state["forms"]}
            self.agent.finders[ident] = Look(self.servers, request_of(self.form["message"], {*known, *used}))
            while len(self.agent.finders) > FORMS:
                del self.agent.finders[next(iter(self.agent.finders))]
        return True

    def withdraw(self, message: str, text: str) -> str | None:
        """Close a card with this text, which is on record first: only that very text is ever taken for our own."""
        self.withdrawing(message, text)
        return close_card(self.servers, message, text)

    def withdrawing(self, message: str, text: str) -> None:
        """Note that a card is about to be closed with this text."""
        for one in self.state.get("forms", []):
            if one["message"] == message and text not in one.get("withdrawn", []):
                one["withdrawn"] = [*one.get("withdrawn", []), text]
        self.save()
        for *_, one in self.agent.forms.values():
            if one["message"] == message:
                one["closed"] = True

    def clear(self, card: str) -> bool:
        """Close an earlier card, which would stand before any new one. False while it is to be tried again."""
        if time.monotonic() < self.retry:
            return False
        if failed := self.withdraw(card, f"{WITHDRAWN}: this card is out of date"):
            tries = self.state["card_tries"] = self.state.get("card_tries", 0) + 1
            if tries == 1:
                self.say(f"*An earlier form could not be closed: {failed}. Trying again.*\n\n")
            self.save()
            if tries < CARD_TRIES:
                self.retry = time.monotonic() + CARD * 2 ** (tries - 1)
                return False
        self.state.pop("card", None)
        self.state.pop("card_tries", None)
        self.save()
        return True

    def step(self) -> str | None:
        """Look once. None while the turn goes on, "" for at once again, else why it ended."""
        try:
            asking = self.asking()
            lane = self.view.lanes().get(self.lane)
            self.models(lane)
            self.name()
            self.plan()
        except sqlite3.Error:
            if os.path.isfile(os.path.join(self.view.dir, "state.db")):
                return None  # Busy: look again.
            lane = None
        own = self.own()
        if lane is None:
            if own:  # A run just started, or cut short: the user's thread is not a view that lost its pane.
                if self.hold:
                    return None
                status = self.view.rows()[0].get("status")
                if status in ("finished", "stopped"):
                    self.done({"why": f"the run is {status}"}, own)
                return "end_turn"
            self.say("*This lane is no longer in the run.*\n\n")
            return "end_turn"
        paths = [path for _, path in lane["trail"]]
        path = self.state.get("transcript") or lane["transcript"]
        if path:
            if self.state.get("transcript") != path:
                self.state["transcript"] = path
            if self.follow(path):
                return ""
            after = paths[paths.index(path) + 1:] if path in paths else paths[-1:]
            if after and after[0] != path:
                pane = next(name for name, one in lane["trail"] if one == after[0])
                if not own:  # In the user's thread it is still just the lead.
                    self.say(f"*Now following pane {pane}.*\n\n")
                self.state["transcript"], self.skip = after[0], set()
                self.save()
                return ""
        if asking is None:
            return "end_turn"
        waits = lane.get("waits")
        if waits != self.state.get("waits"):  # Once for each wait.
            if waits:
                self.say(f"*Waiting for: {waits}*\n\n")
            self.state["waits"] = waits
            self.save()
        if (slept := lane.get("asleep")) != self.state.get("asleep"):
            if slept:
                self.say(f"*The run is {slept}*\n\n")
            self.state["asleep"] = slept
            self.save()
        if asking or waits or lane["working"]:
            self.active = time.monotonic()
        if self.hold or time.monotonic() - self.active < QUIET:
            if time.time() - self.state["seen"] >= ALIVE:
                self.state["seen"] = time.time()
                self.save()
            return None
        if lane["done"]:
            self.done(lane, own)
        else:
            self.state.pop("told", None)
        return "end_turn"

    def done(self, lane: dict, own: bool) -> None:
        """What a turn says of a lane that is over. The user's own thread is where they read the result, so it is never
        settled by us: that it was told is what `closed` goes by."""
        status = self.view.rows()[0].get("status")
        if self.lane == "lead" and status == "finished":
            self.result(own)
        said = f"*{STOPPED}*" if own and status == "stopped" else f"*Done: {lane['why']}.*"
        if not own:
            self.say(f"{said}\n\n")
            failed = settle(self.servers)
            self.state["settle"] = f"failed: {failed}" if failed else "asked"
            return
        if self.state.get("told") != said:  # Once: the thread stays in use.
            self.say(f"{said}\n\n")
            self.state["told"] = said
        self.state["settle"] = "own"

    def result(self, own: bool) -> None:
        """The finished run's own summary, once for each time it is written. Where the lead's own last message says it,
        in the user's thread, not again."""
        path = os.path.join(self.view.dir, "result.md")
        mark = stamp(path)
        if mark is None or list(mark) == self.state.get("result"):
            return
        if own and spoke_since(self.state.get("transcript"), self.view.rows()[0].get("finished_at")):
            self.state["result"] = list(mark)
            return
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                text = handle.read(MOST)
        except OSError:
            return
        self.say(f"{clean(text.strip(), RESULT)}\n\n")
        self.state["result"] = list(mark)

    def own(self) -> bool:
        """Whether this is the thread the user opened themselves."""
        if self.lane != "lead":
            return False
        record = read_json(os.path.join(self.view.dir, "t3", "threads.json")).get("lanes", {}).get("lead")
        return bool(record and record.get("own"))

    def models(self, lane: dict | None) -> None:
        """Say which model and effort the lane runs on: first of all, and again when that changes."""
        if not lane:
            return
        import t3_words  # Here: it imports this file.
        ran, had = list(t3_words.model_parts(*lane["ran"])), self.state.get("ran")
        if not ran[0] or ran == had or had and self.state.get("transcript") not in (None, lane["transcript"]):
            return  # Of a new pane only once what the one before it wrote is shown.
        # A pane starts as `opus` and then says `claude-opus-5-6`: that is no change.
        if same := had and not any(old and new and old != new for old, new in zip(had, ran)):
            ran = [new or old for old, new in zip(had, ran)]
            if ran == had:
                return
        self.state["ran"] = ran
        self.save()
        if not same:
            self.say(f"*{'Now running' if had else 'Ran' if lane['done'] else 'Running'} on {t3_words.model_line(*ran)}.*\n\n")

    def name(self) -> None:
        """Give a thread a keeper opened its short title, once the keeper has its id, and again for another model."""
        import t3_words  # Here: it imports this file.
        label = t3_words.model_short(*self.state.get("ran") or ("", "", ""))
        if self.state.get("named") and (not self.state.get("title") or self.state.get("titled_for") == label):
            return
        record = read_json(os.path.join(self.view.dir, "t3", "threads.json")).get("lanes", {}).get(self.lane) or {}
        if record.get("own"):
            self.state["named"] = True  # The user's: it keeps its title.
        if not record.get("id") or record.get("own"):
            return
        try:
            import t3_lead  # Here: it imports this file.
            self.state["title"] = t3_lead.title(self.view, self.lane, self.servers, label, self.state.get("title"))
        except sqlite3.Error:
            return  # Busy: the next look.
        except Exception as exc:  # A title is nothing to end a turn over.
            self.state["error"] = clean(f"not renamed: {type(exc).__name__}: {exc}", TOOL)
        self.state.update(named=True, titled_for=label)
        self.save()

    def plan(self) -> None:
        """The tasks, in the lead's thread: at the start of a turn, and when they change."""
        if self.lane != "lead":
            return
        import t3_words  # Here: it imports this file.
        entries = t3_words.plan(self.view.rows()[1])
        if entries and t3_words.plan_due(entries, self.planned, self.planned_at, time.monotonic()):
            show(self.session, {"sessionUpdate": "plan", "entries": entries})
            self.planned, self.planned_at = entries, time.monotonic()

    def end(self, reason: str) -> None:
        if self.form:  # The end of a turn closes its form.
            self.state.pop("card", None)
            if self.form.get("tap"):
                self.agent.drop_second(self.view)
        self.state.update(open=False, seen=time.time())
        self.save()
        send({"id": self.id, "result": {"stopReason": reason}})


class Agent:
    def __init__(self):
        self.servers: dict[str, list] = {}
        self.bound: dict[str, tuple[str, str]] = {}
        self.unsure: set[str] = set()  # Bound by a line or by what an earlier agent wrote: see `whose`.
        self.elsewhere: set[str] = set()  # Bound to a lane that has another thread: see `whose`.
        self.views: dict[str, View] = {}
        self.turns: dict[str, Turn] = {}
        self.forms: dict[str, tuple] = {}  # By request id: (run, session, form) of what T3 has not answered yet.
        self.jobs: dict[tuple, list[Job]] = {}  # By (run, lane): answers on their way, the first one running.
        self.finders: dict[str, Look] = {}  # By request id of our card: the search for T3's own id of it.
        self.proofs: dict[tuple, dict] = {}  # By (run, lane): taps whose record is being read.
        self.second: dict[tuple, dict] = {}  # By (run, lane): a proved first tap that waits for the second.
        self.talks: dict = {}   # By session: the lead threads, as `t3_lead.Talk`.
        self.cwds: dict[str, str] = {}
        self.choices: dict[str, dict] = {}  # By session: who leads and how many workers, for a start.
        self.count = 0

    def expect(self, run: str, session: str, asked_form: dict) -> str:
        self.count += 1
        ident = f"panoptes-{os.getpid()}-{self.count}"
        self.forms[ident] = run, session, asked_form
        while len(self.forms) > FORMS:
            del self.forms[next(iter(self.forms))]
        return ident

    def reply(self, ident: str, message: dict) -> None:
        """What T3 says to a form."""
        run, session, asked_form = self.forms.pop(ident)
        if asked_form.get("control"):
            if talk := self.talks.get(session):
                talk.answered(asked_form, message)
            return
        result = message.get("result") or {}
        action = result.get("action")
        if action == "cancel":  # Stop, or T3 going down: only what comes next tells.
            asked_form["closing"] = time.monotonic()
            if asked_form.get("tap") and (view := self.view(run)):
                self.drop_second(view)
            return
        turn = self.turns.get(session)
        if turn and turn.form is asked_form:
            turn.form = None
        view = self.view(run)
        if not view:
            return
        if action != "accept":  # Declined or refused: asking again would only repeat it.
            if asked_form.get("tap"):
                self.drop_second(view)
            self.answered_card(view, asked_form)
            view.dismiss(asked_form["key"], "terminal", asked_form.get("text"))
            self.tell(run, "lead", f"*T3 could not show the form for {clean(asked_form['key'], 80)}.*\n\n")
            return
        content = result.get("content") or {}
        typed, option = str(content.get("answer__other") or ""), str(content.get("answer") or "")
        if asked_form.get("closed") and not (typed or option):
            # Our own closing of a card with buttons only: T3 does not hand back a text that is none of them.
            self.answered_card(view, asked_form)
            return
        # While a card is up, T3's message box answers it: a command typed there is a command, not an answer.
        word = (typed.split() or [""])[0].lower()
        if word in COMMANDS and (talk := self.talks.get(session)):
            self.answered_card(view, asked_form)
            if asked_form.get("tap"):
                self.drop_second(view)
            view.dismiss(asked_form["key"], "terminal", asked_form.get("text"))  # Until the user writes again.
            talk.command_at_card(word)
            return
        if asked_form.get("held"):
            self.tapped(view, asked_form, session, typed, option)
        elif asked_form.get("free"):
            self.answered(view, asked_form, typed or option, "")
        else:
            self.answered(view, asked_form, typed, option)

    def change(self, run: str, lane: str, edit) -> None:
        """Keep an answer, outcome or answered card even if a different agent has the lane."""
        turn = next((one for one in self.turns.values() if (one.view.name, one.lane) == (run, lane)), None)
        folder = self.views[run].dir
        with locked_lane(folder, lane) as state:
            edit(state)
            save(folder, lane, state)
            if turn:
                turn.share(state)

    def answered_card(self, view: View, asked_form: dict, pending: list | None = None) -> None:
        """Take an answered card off the record, and in the same write keep an answer that is still to be recorded."""
        def edit(state: dict) -> None:
            if state.get("card") == asked_form["message"]:
                state.pop("card")
                state.pop("card_tries", None)
            if pending:
                state["pending"] = [*state.get("pending", []), pending]

        self.change(view.name, "lead", edit)

    def answered(self, view: View, asked_form: dict, typed: str, option: str) -> None:
        key = asked_form["key"]
        if (typed or option) in asked_form.get("withdrawn", []):
            self.answered_card(view, asked_form)  # Our own.
            return
        if not asked_form["answerable"]:
            self.answered_card(view, asked_form)
            view.dismiss(key, "terminal", asked_form.get("text"))
            left = "stays open. /needs-me shows it again" if started_here(view.dir) else \
                "is left with you: tell the agent you talk to"
            self.tell(view.name, "lead", f"*{clean(key, 80)} {left}.*\n\n")
            return
        answer = typed.strip() or asked_form["names"].get(option, "")
        # Nothing chosen is nothing to record: `decide` would take it for the advice.
        self.answered_card(view, asked_form, [key, answer] if answer else None)
        if answer:
            self.jobs.setdefault((view.name, "lead"), []).append(Job(key, answer))
            self.record()

    # -- a held question: nothing counts until T3's record shows who tapped ------
    def tapped(self, view: View, asked_form: dict, session: str, typed: str, option: str) -> None:
        """A button of a live card of a held question."""
        where, key = (view.name, "lead"), asked_form["key"]
        if (typed or option) in asked_form.get("withdrawn", []):
            self.answered_card(view, asked_form)  # Our own.
            return
        finder = self.finders.pop(asked_form.get("ident"), None)
        empty = not (typed or option)  # Submit with nothing chosen: no tap, so no failed proof to count against the card.
        # Neither settles anything, so no proof is due.
        if empty or option == NOT_NOW and not typed and option not in asked_form["names"]:
            self.answered_card(view, asked_form)
            if asked_form["tap"]:
                self.drop_second(view)  # Both taps start over.
            view.dismiss(key, "later", asked_form["text"])  # Until the user writes, or asks with /needs-me.
            more = ", or with /needs-me" if started_here(view.dir) else ""
            said = "Nothing was chosen. " if empty else ""
            self.tell(view.name, "lead", f"*{said}{clean(key, 80)} is still open. It comes back when you write here again{more}.*\n\n")
            return
        request = asked_form.get("request") or finder and finder.done() and finder.result
        entry = self.second.pop(where, None) if asked_form["tap"] else {
            "key": key, "hash": asked_form["hash"], "want": asked_form["want"], "exact": asked_form["exact"],
            "text": asked_form["text"], "taps": []}
        self.answered_card(view, asked_form)
        why = ("the answer is not one of the buttons" if typed or option not in asked_form["names"] else
               "the tap came before T3's id of the card was known" if not request else
               "the first tap is no longer there" if not entry or entry["hash"] != asked_form["hash"] else "")
        if why:
            if entry and entry["taps"]:
                self.forget(view, entry)
            self.refuse(view, key, asked_form["hash"], asked_form["text"], why)
            return
        entry["taps"].append({"request": request, "label": option, "message": asked_form["message"], "at": time.time()})
        self.prove(view, entry, self.servers.get(session, []))

    def forget(self, view: View, entry: dict) -> None:
        def edit(state: dict) -> None:
            state["proving"] = [one for one in state.get("proving", []) if mark_of(one) != mark_of(entry)]

        self.change(view.name, "lead", edit)

    def drop_second(self, view: View) -> None:
        """Both taps start over."""
        if entry := self.second.pop((view.name, "lead"), None):
            self.forget(view, entry)

    def prove(self, view: View, entry: dict, servers: list) -> None:
        """Keep the taps on record, then read T3's: a crash leads to a new check, never to a blind settle."""
        def edit(state: dict) -> None:
            state["proving"] = [*[one for one in state.get("proving", []) if mark_of(one) != mark_of(entry)], entry]

        self.change(view.name, "lead", edit)
        look = Look(servers, records(thread_of(view.dir), [tap["request"] for tap in entry["taps"]]))
        self.proofs[view.name, "lead"] = {"entry": entry, "look": look, "stopped": False}

    def weigh(self) -> None:
        """See to the records that have been read."""
        for where, waiting in list(self.proofs.items()):
            if not waiting["look"].done():
                continue
            del self.proofs[where]
            view, entry, found = self.views[where[0]], waiting["entry"], waiting["look"].result
            taps, evidence = entry["taps"], []
            for tap, record in zip(taps, found or [None] * len(taps)):
                if why := unproven(record, tap["message"], tap["label"]):
                    self.forget(view, entry)
                    self.refuse(view, entry["key"], entry["hash"], entry["text"], waiting["look"].error or why[0], why[1])
                    break
                evidence.append({"requestId": tap["request"], "createdBy": record["createdBy"],
                                 "creationSource": record["creationSource"], "text": record["text"], "at": tap["at"]})
            else:
                if not complete(entry):
                    if waiting["stopped"]:
                        self.forget(view, entry)
                    else:
                        self.second[where] = entry
                    continue
                payload = json.dumps({"hash": entry["hash"], "evidence": evidence})
                self.jobs.setdefault(where, []).append(Job(entry["key"], payload, said_by(entry), entry))
                self.record()

    def refuse(self, view: View, key: str, mark: str, text: str, why: str, another: bool = False) -> None:
        """Say that a tap did not count. The card comes once more; after a second time the chat is the way."""
        count = 0

        def edit(state: dict) -> None:
            nonlocal count
            refused = state.get("refused", {})
            count = refused.get(f"{key} {mark}", 0) + 1
            state.update(refused={**refused, f"{key} {mark}": count}, refusal=why)

        self.second.pop((view.name, "lead"), None)
        self.change(view.name, "lead", edit)
        said = "this answer did not come from you in T3" if another else "T3 could not confirm that this answer came from you"
        more = ""
        if count >= 2:
            view.dismiss(key, "chat", text)
            more = (" Answer in the chat, in plain words: tell the agent you talk to. Or send /needs-me to get the card "
                    "again.") if not started_here(view.dir) else \
                (" Typed words here allow nothing. Send /needs-me to get the card again, or answer in a terminal: "
                 f'cortex orch decide {key} "..." --run {view.name}')
        self.tell(view.name, "lead", f"*Not recorded: {said}. {clean(key, 80)} is still open.{more}*\n\n")

    def resume(self, turn: Turn) -> None:
        """Take up the answers an earlier agent accepted and did not see through."""
        if turn.lane != "lead":
            return
        where = turn.view.name, "lead"
        for key, answer in turn.state.get("pending", []):
            jobs = self.jobs.setdefault(where, [])
            if not any((job.key, job.answer) == (key, answer) for job in jobs):
                jobs.append(Job(key, answer))
                jobs[-1].again = True
        for entry in list(turn.state.get("proving", [])):
            held = [job.held for job in self.jobs.get(where, []) if job.held]
            held += [one["entry"] for one in (self.proofs.get(where),) if one]
            if any(mark_of(one) == mark_of(entry) for one in (*held, *filter(None, [self.second.get(where)]))):
                continue
            try:
                item = (turn.view.rows()[0].get("decisions") or {}).get(entry["key"]) or {}
            except sqlite3.Error:
                item = {"state": "open"}
            if item.get("state") != "open":  # Recorded already, or settled another way: only told.
                jobs = self.jobs.setdefault(where, [])
                jobs.append(Job(entry["key"], "", said_by(entry), entry))
                jobs[-1].again = True
            elif not complete(entry):
                self.forget(turn.view, entry)
                turn.say(f"*The view started again between the two taps of {clean(entry['key'], 80)}, so both are asked again.*\n\n")
            else:
                self.prove(turn.view, entry, turn.servers)

    def tell(self, run: str, lane: str, text: str, done: list | None = None, held: dict | None = None) -> None:
        """Say it in the lane's open turn, or at the start of its next one. `done` is the answer it is the outcome of."""
        turn = next((one for one in self.turns.values() if (one.view.name, one.lane) == (run, lane)), None)
        if lane == "lead" and started_here(self.views[run].dir):
            text = in_own_thread(text)
        if turn:
            turn.say(text)

        def edit(state: dict) -> None:
            if not turn:
                state["owed"] = [*state.get("owed", []), text][-5:]
            if done:
                state["pending"] = [one for one in state.get("pending", []) if one != done]
            if held:
                state["proving"] = [one for one in state.get("proving", []) if mark_of(one) != mark_of(held)]

        self.change(run, lane, edit)

    def record(self) -> None:
        """Start the answers that wait, and report those that are through."""
        for (run, lane), jobs in list(self.jobs.items()):
            view, job = self.views[run], jobs[0]
            try:
                known = (view.rows()[0].get("decisions") or {}).get(job.key, {})
                if job.again and known.get("state") != "open":  # Look first: it may be recorded already.
                    why = ""
                else:
                    job.again = False
                    why = job.done(view.dir)
                if why is None:
                    continue
                item = (view.rows()[0].get("decisions") or {}).get(job.key) or {}
            except sqlite3.Error:
                continue  # Busy: look again.
            jobs.pop(0)
            if not jobs:
                del self.jobs[run, lane]
            lead = read_json(os.path.join(view.dir, "t3", "threads.json")).get("lanes", {}).get("lead") or {}
            # In the thread the run was started from, the user writes to the lead right there.
            change = "write here and the lead asks you again (typed words alone change no held answer)" if job.held else \
                "write it here"
            own = (change,) if lead.get("own") else ()
            self.tell(run, lane, outcome(job, item, why, *own), [job.key, job.answer], job.held)

    def view(self, run: str) -> View | None:
        folder = run_dir(run)
        return self.views.setdefault(run, View(folder)) if folder else None

    def stop(self, session: str, reason: str) -> None:
        talk = self.talks.get(session)
        ident = talk.close() if talk and talk.open else None
        turn = self.turns.pop(session, None)
        if turn:
            turn.end(reason)
        elif ident is not None:
            send({"id": ident, "result": {"stopReason": reason}})

    def prompt(self, ident, session: str, blocks: list) -> None:
        self.stop(session, "cancelled")
        texts = asked(blocks)
        line = next((match for text in texts if (match := ENGINE.fullmatch(unmarked(text)))), None)
        bound = self.bound.get(session)
        if not bound and line:
            folder = run_dir(line[1])
            view = self.view(line[1]) if folder and bindable(folder, line[2], line[3]) else None
            try:
                if view and line[2] in view.lanes():
                    bound = self.bound[session] = (line[1], line[2])
                    self.unsure.add(session)
            except sqlite3.Error:
                pass
        view = self.view(bound[0]) if bound else None
        ours = bool(line) and (line[1], line[2]) == bound
        card = old_card(lane_state(view.dir, "lead"), texts) if view and bound[1] == "lead" else None
        ourselves = ours or any(text.startswith((RESTARTED, WITHDRAWN)) for text in texts)
        engine = any(unmarked(text).startswith("Panoptes view:") for text in texts)
        tools = any(isinstance(one, dict) and one.get("name") == "t3-code" for one in self.servers.get(session) or [])
        if bound and session in self.unsure and tools and not (card or ourselves or engine):
            self.unsure.discard(session)  # The user writes: whose lane is this thread, really?
            found = whose(self.servers[session], view.dir, *bound)
            if found == "used":
                del self.bound[session]
                self.talks.pop(session, None)
                bound = view = None
            elif found:
                self.elsewhere.add(session)
        # The thread the user writes in, or may: never a worker's, and never for an engine line that binds nothing.
        lead = tools and (not bound or bound[1] == "lead") and (ours or not engine)
        if not lead and not card and not ours and not any(text.startswith(RESTARTED) for text in texts):
            if bound or tools:  # A session without T3's tools lists models or writes titles: it is told nothing.
                show(session, chunk(only_a_view(bound, session in self.elsewhere)))
        if not card and not ourselves and view and bound[1] == "lead" and view.dismissed():
            # The user is back: ask again, but no third held card.
            chat = {key: one for key, one in view.dismissed().items() if one.get("how") == "chat"}
            keep_file(view.dir, "dismissed.json", json.dumps(chat))
        if lead:
            import t3_lead  # Here: it imports this file.
            talk = self.talks.get(session) or self.talks.setdefault(session, t3_lead.Talk(self, session))
            talk.begin(ident, blocks, not card and not ourselves and not engine, bound)
            turn = self.turns.get(session)
        elif view:
            turn = self.turns[session] = Turn(self, session, ident, view, bound[1], self.servers.get(session, []))
            self.resume(turn)
        else:
            send({"id": ident, "result": {"stopReason": "end_turn"}})
            return
        if card and turn:  # Answered: that card is closed. Our own words coming back change nothing.
            asked_form, answer = card
            if asked_form.get("control"):  # Good only while it was on screen.
                if lead:
                    turn.say(f"{t3_lead.UNCLOSED[asked_form['control']]}\n\n")
                return
            if not asked_form.get("held"):
                self.answered(view, asked_form, "" if answer in asked_form["names"] else answer, answer)
                return
            # A held question takes only the tap of a live card: a prompt is whatever anybody typed.
            self.answered_card(view, asked_form)
            if answer != NOT_NOW and answer not in asked_form.get("withdrawn", []):
                turn.say(f"*Not recorded: an answer to a card whose turn is over, or typed here, does not count for "
                         f"{clean(asked_form['key'], 80)}.*\n\n")

    def handle(self, message: dict) -> None:
        method, ident, params = message.get("method"), message.get("id"), message.get("params") or {}
        session = params.get("sessionId")
        if method is None and ident in self.forms:
            self.reply(ident, message)
        elif method == "session/prompt":
            self.prompt(ident, session, params.get("prompt") or [])
        elif method == "session/cancel":
            if talk := self.talks.get(session):
                talk.cancelled()
            turn = self.turns.get(session)
            if turn and turn.form and not turn.form.get("control"):  # Stop with a form open: the user put it aside.
                turn.view.dismiss(turn.form["key"], "stop", turn.form["text"])
            if turn and turn.lane == "lead":  # Stop between two taps starts them over.
                self.drop_second(turn.view)
                if waiting := self.proofs.get((turn.view.name, "lead")):
                    waiting["stopped"] = True
            self.stop(session, "cancelled")
        elif ident is None or not method:
            return
        elif method == "initialize":
            send({"id": ident, "result": {
                "protocolVersion": 1, "authMethods": [], "agentInfo": {"name": "panoptes", "title": "Panoptes", "version": "1"},
                "agentCapabilities": {"loadSession": True, "sessionCapabilities": {"list": {}, "resume": {}}}}})
        elif method == "session/new":
            session = f"panoptes-{time.time_ns()}-{os.getpid()}"
            self.opened(ident, session, params, {"sessionId": session})
        elif method in ("session/load", "session/resume"):
            found = bound_to(session)
            if found:
                self.bound[session] = found
                self.unsure.add(session)
            self.opened(ident, session, params, {})
        elif method == "session/set_config_option":
            import t3_words  # Here: it imports this file.
            chosen = self.choices.setdefault(session, {})
            chosen[params.get("configId")] = params.get("value")  # It counts at the next start only.
            send({"id": ident, "result": {"configOptions": t3_words.offers(chosen)}})
        elif method == "session/list":
            send({"id": ident, "result": {"sessions": []}})
        elif method.startswith("session/"):
            send({"id": ident, "result": {}})
        else:
            send({"id": ident, "error": {"code": -32601, "message": "not supported"}})

    def opened(self, ident, session: str, params: dict, result: dict) -> None:
        """A new or loaded session: keep what it was given, and offer the leaders and the commands."""
        import t3_words  # Here: it imports this file.
        self.servers[session] = params.get("mcpServers")
        if params.get("cwd"):
            self.cwds[session] = params["cwd"]
        send({"id": ident, "result": {**result, "configOptions": t3_words.offers(self.choices.get(session))}})
        show(session, t3_words.available_commands())

    def tick(self) -> bool:
        """One look for every open turn. True when one has more to send at once."""
        again = False
        self.weigh()
        self.record()
        for session, talk in list(self.talks.items()):
            try:
                talk.poll()
                reason = talk.step() if talk.open else None
            except Exception as exc:  # A turn that cannot go on must still end, and say why.
                talk.say(f"*The view failed: {clean(f'{type(exc).__name__}: {exc}', TOOL)}. Your last message may not "
                         "have been passed on.*")
                talk.command = talk.card = talk.peek = None
                reason = "end_turn"
            if reason:
                self.stop(session, reason)
            again = again or reason == ""
        for session, turn in list(self.turns.items()):
            if (talk := self.talks.get(session)) and talk.open:
                continue
            try:
                reason = turn.step()
            except Exception as exc:  # A turn that cannot go on must still end, and say why.
                turn.state["error"] = clean(f"{type(exc).__name__}: {exc}", TOOL)
                turn.say(f"*The view failed: {turn.state['error']}*\n\n")
                reason = "end_turn"
            if reason:
                self.stop(session, reason)
            again = again or reason == ""
        return again

    def serve(self, source: int = 0) -> None:
        rest, again, due = b"", False, 0.0
        while True:
            busy = self.turns or self.jobs or self.proofs or any(talk.alive() for talk in self.talks.values())
            wait = 0 if again else max(0.0, due - time.monotonic()) if busy else None
            if select.select([source], [], [], wait)[0]:
                more = os.read(source, 65536)
                if not more:
                    return  # T3 is gone. An open turn stays marked open, so its last piece goes again.
                rest += more
                while b"\n" in rest:
                    line, rest = rest.split(b"\n", 1)
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    self.handle(message)
                    due = 0.0
            if (self.turns or self.jobs or self.proofs or any(talk.alive() for talk in self.talks.values())) \
                    and (again or time.monotonic() >= due):
                again = self.tick()
                due = time.monotonic() + TICK


# -- keeping the threads -----------------------------------------------------
EVERY = seconds("CORTEX_ORCH_T3_EVERY", 3)        # seconds between two looks
CALL = seconds("CORTEX_ORCH_T3_CALL", 20)         # for one t3 command
CALL_BYTES = 8 << 20                             # stdout and stderr together, for one t3 command
GAP = seconds("CORTEX_ORCH_T3_GAP", 60)           # before a message not taken up goes again, then twice as long
END = seconds("CORTEX_ORCH_T3_END", 600)          # how long after the run ended one keeper goes on
SETTLING = seconds("CORTEX_ORCH_T3_SETTLING", 5)  # T3 settles a thread only once the turn has ended
ABSENT = seconds("CORTEX_ORCH_T3_ABSENT", 60)  # a thread is gone once three lists over this long have not had it
TRIES = 4             # messages to get one thread settled
LATER = 600           # before the engine starts a keeper again after one that could not start to work
OLDEST = 14 * 86400   # ended runs older than this are left as they are


class Failed(Exception):
    """T3 cannot be used just now."""


class Unanswered(Failed):
    """Not even the threads can be listed, so no lane can be looked at."""


def read_json(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as handle:
            found = json.load(handle)
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def keep_file(folder: str, name: str, text: str) -> None:
    """Write $run/t3/<name> whole. It never makes a run folder again that is gone."""
    path = os.path.join(folder, "t3", name)
    try:
        os.mkdir(os.path.dirname(path))
    except FileExistsError:
        pass
    temp = f"{path}.{os.getpid()}.tmp"
    with open(temp, "w", encoding="utf-8", opener=private) as handle:
        handle.write(text)
    os.replace(temp, path)


def note(folder: str, text: str) -> None:
    """One line on how the view is doing, in t3/status, and in log.md when it changes to something worth saying."""
    line = " ".join(clean(text, TOOL).split())
    try:
        with open(os.path.join(folder, "t3", "status"), encoding="utf-8") as handle:
            if handle.read() == line + "\n":
                return
    except OSError:
        pass
    keep_file(folder, "status", line + "\n")
    if line != "on":
        with open(os.path.join(folder, "log.md"), "a", encoding="utf-8") as handle:
            handle.write(f"- {time.strftime('%m-%d %H:%M:%S')} t3: {line}\n")


def take(folder: str) -> int | None:
    """The lock that says a keeper has this run, or None when another one does."""
    import fcntl
    handle = os.open(os.path.join(folder, "t3", "keeper.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(handle)
        return None
    return handle


def wake(folder, config: dict, anyway: bool = False) -> bool:
    """All the engine does: see that a run's keeper is there. It starts one on its own, and neither waits nor fails.
    True when it started one. anyway: also soon after a keeper found no way."""
    if config.get("t3") != "auto":
        return False
    folder = str(folder)
    try:
        try:
            if not anyway and time.time() - os.stat(os.path.join(folder, "t3", "later")).st_mtime < LATER:
                return False
        except FileNotFoundError:
            pass
        try:
            os.mkdir(os.path.join(folder, "t3"))
        except FileExistsError:
            pass
        lock = take(folder)
        if lock is None:
            return False
        os.close(lock)
        import subprocess
        # Without the pane's marks it is nobody's leftover process, and it may outlive the run's tmux session.
        env = {key: value for key, value in os.environ.items()
               if key not in ("CORTEX_ORCH_PANE", "CORTEX_ORCH_RUN", "TMUX", "TMUX_PANE")}
        env["PATH"] = config.get("path") or env.get("PATH", "")
        subprocess.Popen(command("keep", folder), env=env, cwd="/", start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception as exc:  # The view must never harm a run.
        try:
            note(folder, f"no keeper could be started: {type(exc).__name__}: {exc}")
        except Exception:
            pass
    return False


def closed(folder: str, lane: str, record: dict) -> bool:
    """Whether nothing is left to do for a done lane. A turn since it was seen settled brought its thread back.
    The user's own thread is never settled by us: there it is enough that the last turn has said "Done"."""
    if record.get("gone") or record.get("gave_up"):
        return True
    if record.get("own"):
        state = lane_state(folder, lane)  # `settle` is noted after "Done", and the next turn drops it.
        return "settle" in state and not state.get("open")
    return "settled" in record and lane_state(folder, lane).get("seen", 0) <= record["settled"]


def wake_ended(boot: bool = False) -> list[str]:
    """For the watcher and boot: ended runs with a thread to settle or a need to show get their keeper back."""
    started = []
    try:
        names = os.listdir(home())
    except OSError:
        return started
    for name in names:
        folder = os.path.join(home(), name)
        try:
            if os.path.islink(folder) or time.time() - os.stat(os.path.join(folder, "run.json")).st_mtime > OLDEST:
                continue
            config = read_json(os.path.join(folder, "run.json"))
            if config.get("t3") != "auto":
                continue
            view = View(folder)
            if view.rows()[0].get("status") not in ("finished", "stopped"):
                continue
            records = read_json(os.path.join(folder, "t3", "threads.json")).get("lanes", {})
            if all(closed(folder, lane, one) for lane, one in records.items()) and not (
                    view.due() and "lead" in view.lanes() and not records.get("lead", {}).get("gone")):
                continue
            if wake(folder, config, anyway=boot):
                started.append(name)
        except Exception:  # One broken run must not keep the others waiting.
            continue
    return started


def extra_mb(folder, config: dict) -> int:
    """What the view adds to a pane that is still to come: the agent T3 starts for its thread."""
    if config.get("t3") != "auto" or not os.path.isfile(os.path.join(str(folder), "t3", "threads.json")):
        return 0
    return config.get("memory", {}).get("t3_mb", 0)


def provider() -> str | None:
    """The id of T3's enabled provider that runs our agent. Its settings are only read."""
    instances = read_json(settings_path()).get("providerInstances")
    for name, one in instances.items() if isinstance(instances, dict) else ():
        if ours(one) and one.get("enabled", True):
            return name
    return None


def ask_t3(*args: str) -> tuple[int, str, str]:
    """(exit status, stdout, stderr) of a t3 command. Status -1, and why in stderr, when it did not run to its end."""
    import selectors
    import signal
    import subprocess
    env = {key: value for key, value in os.environ.items() if key not in ("CORTEX_ORCH_PANE", "CORTEX_ORCH_RUN")}
    try:  # Its own process group: what it started holds the pipes too, and must end with it.
        proc = subprocess.Popen([installed("t3") or "t3", *args], env=env, start_new_session=True, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        return -1, "", f"t3 did not start: {exc.strerror}"
    try:
        deadline = time.monotonic() + CALL
        pipes = {proc.stdout: bytearray(), proc.stderr: bytearray()}
        count = 0
        with selectors.DefaultSelector() as reading:
            for pipe in pipes:
                reading.register(pipe, selectors.EVENT_READ)
            while reading.get_map():
                left = deadline - time.monotonic()
                if left <= 0 or not (ready := reading.select(left)):
                    raise subprocess.TimeoutExpired(args, CALL)
                for key, _ in ready:
                    data = os.read(key.fd, min(65536, CALL_BYTES - count + 1))
                    if not data:
                        reading.unregister(key.fileobj)
                        continue
                    count += len(data)
                    if count > CALL_BYTES:
                        raise Failed("t3 printed too much output")
                    pipes[key.fileobj].extend(data)
        proc.wait(timeout=max(0, deadline - time.monotonic()))
    except BaseException as exc:  # Also Ctrl-C, which its own group does not hear.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        if isinstance(exc, Failed):
            return -1, "", str(exc)
        if not isinstance(exc, subprocess.TimeoutExpired):
            raise
        return -1, "", f"t3 did not answer in {CALL:g}s"
    finally:
        proc.stdout.close()
        proc.stderr.close()
    out, err = (buffer.decode(errors="replace") for buffer in pipes.values())
    return proc.returncode, out, err


def call(*words: str):
    """One `t3 thread` command with --json, and what it printed. Raises Failed."""
    status, out, err = ask_t3("thread", words[0], "--json", *words[1:])
    what = f"`t3 thread {words[0]}`"
    if status:
        raise Failed(f"{what} failed: {first_line(err.strip() or out.strip() or f'exit {status}')}")
    try:
        return json.loads(out)
    except ValueError:
        raise Failed(f"{what} did not print JSON") from None


class Keeper:
    """Keeps one thread for every lane of a run. t3/threads.json is written before and after each thing it asks of T3."""

    def __init__(self, folder: str):
        self.dir, self.view = folder, View(folder)
        self.cwd = read_json(os.path.join(folder, "run.json")).get("cwd") or folder
        self.data = read_json(os.path.join(folder, "t3", "threads.json"))
        self.records: dict[str, dict] = self.data.setdefault("lanes", {})
        self.provider: str | None = None
        self.listed: dict | None = None  # T3's threads, asked for at most once a look.
        self.failing: dict[str, tuple[int, float, str]] = {}  # By lane: failures in a row, when to look again, why.

    def save(self) -> None:
        keep_file(self.dir, "threads.json", json.dumps(self.data, indent=1))

    def threads(self) -> dict[str, dict]:
        """By id: the project's threads that are neither archived nor deleted."""
        if self.listed is None:
            try:
                found = call("list", "--project", self.data.get("project") or self.cwd)
            except Failed as exc:
                raise Unanswered(str(exc)) from None
            # A row that cannot be read may be any thread's, so none may be taken for missing.
            if not isinstance(found, list) or not all(isinstance(one, dict) and isinstance(one.get("threadId"), str) for one in found):
                raise Unanswered("`t3 thread list` printed no list of threads")
            self.listed = {one["threadId"]: one for one in found}
        return self.listed

    def unable(self) -> str | None:
        """Why there can be no view of this run, or None."""
        if not installed("t3"):
            return "`t3` is not on the run's PATH"
        self.provider = provider()
        if not self.provider:
            return ("T3's settings have no enabled provider that runs `cortex orch t3-agent`. Tell the agent you talk to to set it up "
                    "(last resort: cortex orch t3 setup)")
        try:
            self.threads()  # Also says whether the server answers and a project covers the run's folder.
        except Failed as exc:
            return str(exc)
        return None

    def look(self) -> bool:
        """One look at every lane. True when no thread is left to make or settle, and nothing is left to ask."""
        self.listed = None
        self.view.forget()
        lanes = self.view.lanes()
        for name, lane in lanes.items():
            times, until, _ = self.failing.get(name, (0, 0.0, ""))
            if time.monotonic() < until:
                continue
            try:
                self.keep(name, lane)
            except Unanswered:
                raise
            except Failed as exc:  # This lane only: the others are still looked at.
                wait = min(EVERY * 2 ** (times + 1), max(EVERY, GAP))
                self.failing[name] = times + 1, time.monotonic() + wait, str(exc)
        if "lead" in lanes and self.view.due() and not self.records.get("lead", {}).get("gone"):
            return False
        return all(name not in self.records or closed(self.dir, name, self.records[name])
                   for name, lane in lanes.items() if lane["done"])

    def keep(self, name: str, lane: dict) -> None:
        record = self.records.get(name)
        if record and record.get("gone"):
            return
        if record and not lane["done"] and any(key in record for key in ("settled", "gave_up", "tries", "settling")):
            for key in ("settled", "gave_up", "tries", "settling"):  # Resumed or revised: the same thread works again.
                record.pop(key, None)
            self.save()
        if not record or not record.get("id"):
            if record or not lane["done"] and (lane["working"] or lane["transcript"] or name == "lead" and self.view.due()):
                self.make(name, lane, record or {"title": " ".join(lane["title"].split())})
        elif lane["done"]:
            self.settle(name, lane, record)
        else:
            self.feed(name, lane, record)

    def titled(self, record: dict) -> list[str]:
        """The threads with this title that were not there when its thread was asked for."""
        return [ident for ident, thread in self.threads().items()
                if thread.get("title") == record["title"] and ident not in record.get("before", [])]

    def make(self, name: str, lane: dict, record: dict) -> None:
        """Start the thread of a lane, or find the one of a start that was not answered. A title, once tried, stays."""
        if "asked" in record:  # Only then can a title tell anything: anybody may give a thread any title.
            found = self.titled(record)
            twins = len(found) if len(found) > 1 else 0
            if record.get("twins", 0) != twins:
                record["twins"] = twins
                self.save()
            if twins and not lane["done"]:
                return  # Which one is ours cannot be told, and another would make it worse.
            if len(found) == 1:
                record.update(id=found[0], sent=record.pop("asked"))
                for key in ("before", "twins"):
                    record.pop(key, None)
                self.records[name] = record
                self.data.setdefault("project", self.threads()[found[0]].get("projectId"))
                self.failing.pop(name, None)
                self.save()
                self.bind(name, record)
                return
        wait = min(GAP / 2 * 2 ** max(0, record.get("starts", 1) - 1), LATER)
        if "asked" in record and time.time() - record["asked"] < CALL + wait:
            return  # T3 may still be making it, after we stopped waiting for its answer.
        if lane["done"]:
            del self.records[name]  # Done before it ever had a thread.
            self.failing.pop(name, None)
            self.save()
            return
        before = [ident for ident, thread in self.threads().items() if thread.get("title") == record["title"]]
        self.records[name] = record
        record.update(asked=time.time(), starts=record.get("starts", 0) + 1, mark=self.unread(name, lane)[0], before=before)
        line = self.line(name, record)
        self.save()  # The key is on record before the line that carries it goes out.
        made = call("start", "--provider", self.provider, "--model", "pane", "--title", record["title"], self.cwd, line)
        if not isinstance(made, dict) or not isinstance(made.get("threadId"), str):
            raise Failed("`t3 thread start` printed no thread id")
        record.update(id=made["threadId"], sent=record.pop("asked"))
        record.pop("starts")
        record.pop("before")
        self.failing.pop(name, None)
        self.data.setdefault("project", made.get("projectId"))
        self.listed = None
        self.save()
        self.bind(name, record)

    def bind(self, name: str, record: dict) -> None:
        """A lead's thread is on file as this run's, so that words typed there can never start a second one."""
        if name != "lead":
            return
        try:
            import from_t3  # Here only: it imports this file.
            with from_t3.changing(record["id"]) as thread:
                if not thread["run"]:  # Set once, never changed.
                    thread.update(run=self.view.name, project=self.data.get("project"), cwd=self.cwd)
        except Exception as exc:  # The view must never harm a run, and this thread is there either way.
            note(self.dir, f"the lead's thread is not on file: {type(exc).__name__}: {exc}")

    def line(self, name: str, record: dict) -> str:
        """The engine's message to this lane's thread, with the lane's key, made here when there is none yet."""
        if "key" not in record:
            record["key"] = os.urandom(16).hex()
        return view_line(self.view.name, name, record["key"])

    def there(self, name: str, record: dict) -> dict | None:
        """T3's row of a lane's thread. One the user archived or deleted is not made again."""
        found = self.threads().get(record["id"])
        if found:
            if record.pop("missing", None):
                self.save()
            return found
        since, lists = record.get("missing") or (time.time(), 0)
        record["missing"] = [since, lists + 1]
        if lists + 1 >= 3 and time.time() - since >= ABSENT:  # One list without it proves little.
            record["gone"] = "archived or deleted in T3"
        self.save()
        return None

    def unread(self, name: str, lane: dict) -> tuple[list | None, bool]:
        """([transcript, size] of where the lane stands, whether there is more than its agent has read)."""
        state = lane_state(self.dir, name)
        paths = [path for _, path in lane["trail"]]
        start = paths.index(state["transcript"]) if state.get("transcript") in paths else max(0, len(paths) - 1)
        mark, more = None, False
        for path in paths[start:]:
            found = stamp(path)
            if found:
                mark = [path, found[1]]
                more = more or found[1] > state.get("cursors", {}).get(path, [0])[0]
        return mark, more

    def waiting(self, name: str, record: dict) -> tuple[bool, bool]:
        """(a message is out and too young to send another, the last one was taken up)."""
        taken = lane_state(self.dir, name).get("seen", 0) >= record.get("sent", 0)
        if taken and record.pop("missed", None):
            self.save()
        gap = min(GAP * 2 ** record.get("missed", 0), LATER)
        return not taken and time.time() - record.get("sent", 0) < gap, taken

    def message(self, name: str, record: dict, mark: list | None, taken: bool) -> None:
        if not taken:
            record["missed"] = record.get("missed", 0) + 1
        record.update(sent=time.time(), mark=mark)
        line = self.line(name, record)
        self.save()  # Before the call: one that times out may have arrived, and T3 queues what comes twice.
        try:
            call("send", record["id"], line)
        except Failed:
            del record["mark"]  # It may not have arrived, so what there is still counts as new, once the gap has passed.
            self.save()
            raise
        self.failing.pop(name, None)

    def feed(self, name: str, lane: dict, record: dict) -> None:
        """Open a turn when the pane works, or worked since the last one."""
        state, waits = lane_state(self.dir, name), lane.get("waits")
        if waits != record.get("waited") and (not waits or following(state)):
            record["waited"] = waits  # Over, or in an open turn already.
            self.save()
        if following(state):
            self.failing.pop(name, None)  # The thread works, whatever the last call said.
            return
        early, taken = self.waiting(name, record)
        mark, more = self.unread(name, lane)
        needs = sorted([one["key"], one["text"]] for one in self.view.due()) if name == "lead" else []
        # The same needs are not asked for again at once, should a turn for them end without its form.
        asks = bool(needs) and (needs != record.get("for") or time.time() - record.get("sent", 0) >= GAP)
        cleanup = name == "lead" and taken and bool(state.get("card"))
        # A quiet pane gets no second message for what one already taken up was about.
        # A wait gets one turn, and another when that message was not taken up or the turn's agent went away.
        rests = bool(waits) and (waits != record.get("waited") or not taken or
                                 bool(state.get("open")) and time.time() - record.get("sent", 0) >= GAP)
        slept = lane.get("asleep")  # One turn says it, and another when its words change.
        dozed = bool(slept) and (slept != record.get("slept") or not taken)
        if early or not (asks or cleanup or rests or dozed or lane["working"]
                         or more and (not taken or mark != record.get("mark"))):
            return
        if self.there(name, record):
            record.update({"for": needs, "waited": waits, "slept": slept})
            self.message(name, record, mark, taken)

    def settle(self, name: str, lane: dict, record: dict) -> None:
        """The agent settles its thread at the end of a turn. See that it did. If not, settle a worker's thread from here
        when its agent has read all, and otherwise give the agent another turn. The user's own only gets the turn."""
        state = lane_state(self.dir, name)
        if closed(self.dir, name, record) or following(state) or time.time() - state.get("seen", 0) < SETTLING:
            return
        early, taken = self.waiting(name, record)
        if early or time.time() - record.get("checked", 0) < max(SETTLING, GAP / 4):
            return
        found = self.there(name, record)
        if not found:
            return
        record["checked"] = time.time()
        own = record.get("own")
        if found.get("settled") and not own:
            record["settled"] = record["checked"]
            self.failing.pop(name, None)
            self.save()
            return
        record.pop("settled", None)
        if time.time() - record.get("settling", 0) >= GAP * 2 ** max(0, record.get("tries", 0) - 1):
            mark, more = self.unread(name, lane)
            # A T3 that fails here or lacks the command leaves it to the agent, as before there was one.
            if name != "lead" and not more and not lane["working"] and not ask_t3("thread", "settle", "--json", record["id"])[0]:
                record["settled"] = time.time()
                self.failing.pop(name, None)
            elif record.get("tries", 0) >= TRIES:
                record["gave_up"] = "its turn never said Done" if own else state.get("settle") or "not settled"
            else:
                record.update(tries=record.get("tries", 0) + 1, settling=time.time())
                self.message(name, record, mark, taken)
        self.save()

    def report(self) -> None:
        said = []
        late = [name for name, one in self.records.items() if not closed(self.dir, name, one) and one.get("id")
                and lane_state(self.dir, name).get("seen", 0) < one.get("sent", 0) and
                (one.get("missed") or time.time() - one["sent"] >= GAP)]
        if late:
            said.append(f"a message to {', '.join(late)} was not taken up: does T3's environment have the same CORTEX_ORCH_HOME?")
        said += [f"{name}: no thread yet, {one['starts']} tries" for name, one in self.records.items() if one.get("starts", 0) > 1]
        said += [f"{name}: {why}" for name, (_, _, why) in self.failing.items()]
        said += [f"{name}: {one['twins']} new threads have its title, so none is taken"
                 for name, one in self.records.items() if one.get("twins")]
        said += [f"{name}: thread {one['gone']}, left alone" for name, one in self.records.items() if one.get("gone")]
        said += [f"{name}: {one['gave_up']}" if one.get("own") else f"{name}: thread could not be settled ({one['gave_up']})"
                 for name, one in self.records.items() if one.get("gave_up")]
        note(self.dir, "; ".join(said) or "on")

    def run(self) -> None:
        later = os.path.join(self.dir, "t3", "later")
        why = self.unable()
        if why:
            note(self.dir, f"off: {why}")
            keep_file(self.dir, "later", "")
            return
        if os.path.isfile(later):
            os.unlink(later)
        self.save()
        fails, over = 0, None
        while os.path.isfile(os.path.join(self.dir, "state.db")):
            wait = EVERY
            try:
                ended = self.view.rows()[0].get("status") in ("finished", "stopped")
                over = (over or time.monotonic()) if ended else None
                done = self.look()
                fails = 0
                self.report()
                if ended and done:
                    return
            except Failed as exc:  # It worked before, so this passes: look less often, and do not give up.
                fails += 1
                note(self.dir, str(exc))
                wait = min(EVERY * 2 ** min(fails, 30), max(EVERY, GAP))
            except sqlite3.Error:
                pass  # Busy: look again.
            if over and time.monotonic() - over > END:
                return  # boot and the next run's watcher take up what is left.
            time.sleep(wait)


def keep(run: str) -> None:
    """The keeper of one run, given by name or folder. A second one leaves at once."""
    folder = os.path.abspath(run) if os.path.isdir(run) else run_dir(run)
    if not folder or not os.path.isfile(os.path.join(folder, "state.db")):
        sys.exit(f"no run {run}")
    try:
        os.mkdir(os.path.join(folder, "t3"))
    except FileExistsError:
        pass
    for _ in range(3):  # wake() holds the lock for an instant to see whether it is free.
        if take(folder) is not None:  # Held until the process ends.
            try:
                Keeper(folder).run()
            except FileNotFoundError:
                if os.path.isdir(folder):
                    raise
            return
        time.sleep(0.1)


# -- setup -------------------------------------------------------------------
ENTRY = "panoptes"
ARGS = ["orch", "t3-agent"]
SPACE = " \t\r\n"
NO_PROJECT = "No T3 Code project matches"


class Stop(Exception):
    """Nothing can be changed, and why."""


def settings_path() -> str:
    base = os.environ.get("T3CODE_HOME") or os.path.join("~", ".t3")
    return os.path.join(os.path.abspath(os.path.expanduser(base)), "userdata", "settings.json")


def read_bytes(path: str) -> bytes | None:
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Stop(f"Cannot read {path}: {exc.strerror}. Nothing changed.") from exc


def read_settings(path: str) -> tuple[bytes | None, str, dict]:
    """(bytes, text, data) of the settings; a file T3 has not written yet counts as empty."""
    raw = read_bytes(path)
    if raw is None:
        if not os.path.isdir(os.path.dirname(path)) or os.path.islink(path):
            raise Stop(f"T3 Code has no settings at {path}. Start T3 Code once, or set T3CODE_HOME to its folder.")
        return None, "{}\n", {}

    def refuse(_):
        raise ValueError("a number JSON does not have")

    try:
        text = raw.decode("utf-8")
        data = json.loads(text, parse_constant=refuse)
    except ValueError as exc:  # T3 also takes comments and trailing commas, which are not edited here.
        line = f" (line {exc.lineno})" if isinstance(exc, json.JSONDecodeError) else ""
        raise Stop(f"{path} is not plain JSON{line}. Nothing changed.") from None
    if not isinstance(data, dict):
        raise Stop(f"{path} does not hold a JSON object. Nothing changed.")
    if not isinstance(data.get("providerInstances", {}), dict):
        raise Stop(f'"providerInstances" in {path} is not an object. Nothing changed.')
    for keys in ((), ("providerInstances",)):
        if not keys or keys[0] in data:
            names = [member[0] for member in members(text, keys)[1]]
            if len(names) != len(set(names)):
                raise Stop(f"{path} has the same key twice. Nothing changed.")
    return raw, text, data


# The file is edited as text, so that all but our own part stays byte for byte as it was.
def past(text: str, at: int, also: str = "") -> int:
    while text[at] in SPACE + also:
        at += 1
    return at


def members(text: str, keys: tuple) -> tuple[int, list, int]:
    """(where the object at this key path opens, [(key, key start, value start, value end)], where it closes)."""
    decoder = json.JSONDecoder()
    at = past(text, 0)
    for depth in range(len(keys) + 1):
        opened, found = at, []
        at = past(text, at + 1)
        while text[at] != "}":
            name, end = decoder.raw_decode(text, at)
            value = past(text, past(text, end) + 1)  # over the colon
            end = decoder.raw_decode(text, value)[1]
            found.append((name, at, value, end))
            at = past(text, end, ",")
        if depth < len(keys):
            at = next(value for name, _, value, _ in reversed(found) if name == keys[depth])
    return opened, found, at


def layout(text: str) -> tuple[str, str]:
    """(one step of indentation, the line end). No step for a file that is all on one line."""
    newline = "\r\n" if "\r\n" in text else "\n"
    step = re.search(r'\n([ \t]+)"', text)
    if step:
        return step[1], newline
    return ("" if "\n" not in text.strip() and members(text, ())[1] else "  "), newline


def dump(text: str, value, depth: int) -> str:
    step, newline = layout(text)
    return json.dumps(value, ensure_ascii=False, indent=step or None).replace("\n", newline + step * depth)


def add(text: str, keys: tuple, name: str, value) -> str:
    """With one more member, put first: then no line of another one changes."""
    step, newline = layout(text)
    opened, found, closed = members(text, keys)
    member = f"{json.dumps(name)}: {dump(text, value, len(keys) + 1)}"
    before = newline + step * (len(keys) + 1) if step else ""
    if found:
        return text[:opened + 1] + before + member + ("," if step else ", ") + text[opened + 1:]
    after = newline + step * len(keys) if step else ""
    return text[:opened + 1] + before + member + after + text[closed:]


def put(text: str, keys: tuple, value) -> str:
    """With the value at this key path replaced, or added."""
    found = [member for member in members(text, keys[:-1])[1] if member[0] == keys[-1]]
    if not found:
        return add(text, keys[:-1], keys[-1], value)
    _, _, start, end = found[0]
    return text[:start] + dump(text, value, len(keys)) + text[end:]


def drop(text: str, keys: tuple) -> str:
    opened, found, closed = members(text, keys[:-1])
    at = next(i for i, member in enumerate(found) if member[0] == keys[-1])
    if len(found) == 1:
        return text[:opened + 1] + text[closed:]
    if at + 1 < len(found):
        return text[:found[at][1]] + text[found[at + 1][1]:]
    return text[:found[at - 1][3]] + text[found[at][3]:]


def part(text: str, keys: tuple, sign: str, name: str, value) -> str:
    """One member as a small diff, under the line that opens its object. Nothing of the file itself is printed."""
    opened, found, _ = members(text, keys)
    above = f'"{keys[-1]}": {{' if keys else "{"
    lines = f"{json.dumps(name)}: {json.dumps(value, ensure_ascii=False, indent=2)}".splitlines()
    if any(member[0] != name for member in found):
        lines[-1] += ","
    return "\n".join([f"    @@ line {text.count(chr(10), 0, opened) + 1} @@", "       " + "  " * len(keys) + above,
                      *(f"    {sign}  {'  ' * len(keys)}{line}" for line in lines)])


def shown(entry: dict) -> dict:
    """Our entry without what was put in beside our own keys, which may be secret."""
    config = {key: value if key in ("source", "commandPath", "commandArgs") else "…" for key, value in entry["config"].items()}
    return {key: config if key == "config" else value if key in ("driver", "displayName", "enabled") else "…"
            for key, value in entry.items()}


def ours(entry) -> bool:
    if not isinstance(entry, dict) or entry.get("driver") != "acpRegistry":
        return False
    config = entry.get("config")
    return isinstance(config, dict) and config.get("source") == "local" and config.get("commandArgs") == ARGS


def installed(name: str) -> str | None:
    import shutil  # Here: the agent T3 keeps per thread would carry it for nothing.
    found = shutil.which(name)
    return os.path.abspath(found) if found else None


def first_line(text: str) -> str:
    return clean(text.splitlines()[0] if text else "no message", TOOL)


def covered(folder: str) -> tuple[bool | None, str]:
    """Whether a T3 project holds this folder. None when T3 could not say, and why."""
    if not installed("t3"):
        return None, "t3 is not on your PATH"
    status, out, err = ask_t3("thread", "list", "--project", folder, "--json")
    out = (out + err).strip()
    if status == 0:
        return True, ""
    return (False, "") if NO_PROJECT in out else (None, first_line(out))


def record_path(path: str) -> str:
    return os.path.join(os.path.dirname(path), "panoptes-setup.json")


def read_record(path: str) -> dict:
    """What setup added, so that undo takes back that and no more."""
    try:
        with open(record_path(path), encoding="utf-8") as handle:
            found = json.load(handle)
    except (OSError, ValueError):
        found = None
    found = found if isinstance(found, dict) else {}
    entry = found.get("entry") if isinstance(found.get("entry"), dict) else None
    return {"section": bool(found.get("section")), "projects": list(found.get("projects") or []), "entry": entry}


def write_record(path: str, record: dict) -> None:
    target = record_path(path)
    if not record["section"] and not record["projects"] and not record["entry"]:
        if os.path.exists(target):
            os.remove(target)
        return
    with open(target + ".tmp", "w", encoding="utf-8") as handle:
        json.dump(record, handle)
    os.replace(target + ".tmp", target)


def backup_path(path: str) -> str:
    base = f"{path}.backup-{time.strftime('%Y%m%d-%H%M%S')}"
    found, number = base, 1
    while os.path.lexists(found):
        number += 1
        found = f"{base}-{number}"
    return found


def create(path: str, data: bytes, mode: int) -> None:
    """A new file, never over one that is there, with this mode from the first byte on."""
    handle = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(handle, "wb") as out:
        os.fchmod(handle, mode)
        out.write(data)
        out.flush()
        os.fsync(handle)


def write_settings(path: str, before: bytes | None, text: str, backup: str) -> None:
    """Back up, then replace in one step, unless the file is no longer what was shown."""
    target = os.path.realpath(path)  # A link stays a link.
    changed = Stop(f"{path} changed while you were asked. Nothing changed: run it again.")
    temp = f"{target}.{os.getpid()}.tmp"
    try:
        if read_bytes(path) != before:
            raise changed
        mode = 0o600
        if before is not None:
            mode = os.stat(target).st_mode & 0o7777
            create(backup, before, mode & 0o600)  # A copy is nobody else's to read, whatever the file allows.
        create(temp, text.encode("utf-8"), mode)
        try:
            if read_bytes(path) != before:
                raise changed
            os.replace(temp, target)
        finally:
            if os.path.exists(temp):
                os.remove(temp)
    except OSError as exc:
        raise Stop(f"Could not write {path}: {exc.strerror}. It is as it was.") from exc


def agreed(yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        print("Nothing changed: there is no terminal to ask in. Add --yes to make this change.")
        return False
    try:
        answer = input("Make this change? [y/N] ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if answer.strip().lower() in ("y", "yes"):
        return True
    print("Nothing changed.")
    return False


def changed_lines(text: str, changes: list) -> tuple[str, list[str]]:
    """Our entry with these fields, each (keys, old, new), and the diff. None stands for a field that is not there."""
    lines, made = [], text
    for keys, old, value in changes:
        where = ("providerInstances", ENTRY, *keys)
        made = drop(made, where) if value is None else put(made, where, value)
        lines += [f'    -  "{".".join(keys)}": {json.dumps(old)}', f'    +  "{".".join(keys)}": {json.dumps(value)}']
    if lines:
        line = text.count("\n", 0, members(text, ("providerInstances", ENTRY))[0]) + 1
        lines = [f"    @@ line {line} @@", f'       in "providerInstances", our entry "{ENTRY}":', *lines]
    return made, lines


def field(entry: dict, name: str):
    return entry.get("enabled") if name == "enabled" else entry["config"].get("commandPath")


FIELDS = {"enabled": ("enabled",), "config.commandPath": ("config", "commandPath")}


def plan_entry(path: str, text: str, data: dict, cortex: str) -> tuple[str, list[str], dict | None]:
    """(the settings with our entry in place, the diff of it, what undo has to know). No diff: it is there already."""
    section = data.get("providerInstances")
    entry = (section or {}).get(ENTRY)
    new = {"driver": "acpRegistry", "displayName": "Panoptes", "enabled": True,
           "config": {"source": "local", "commandPath": cortex, "commandArgs": ARGS}}
    if section is None:
        return (add(text, (), "providerInstances", {ENTRY: new}), [part(text, (), "+", "providerInstances", {ENTRY: new})],
                {"made": True})
    if ENTRY not in section:
        return (add(text, ("providerInstances",), ENTRY, new), [part(text, ("providerInstances",), "+", ENTRY, new)],
                {"made": True})
    if not ours(entry):
        raise Stop(f'{path} already has a provider named "{ENTRY}" that this did not make. It is left alone. '
                   "Rename or remove it in T3 Code, then run this again.")
    changes = [(keys, old, value) for keys, old, value in
               ((("enabled",), entry.get("enabled", True), True),
                (("config", "commandPath"), entry["config"].get("commandPath"), cortex)) if old != value]
    made, lines = changed_lines(text, changes)
    return made, lines, {"changed": {".".join(keys): [old, value] for keys, old, value in changes}} if changes else None


def make(yes: bool) -> bool:
    import shlex
    cortex = installed("cortex")
    if not cortex:
        raise Stop("There is no `cortex` command on your PATH, and T3 Code needs its full path. Install it, then run this again.")
    path, folder = settings_path(), os.getcwd()
    before, text, data = read_settings(path)
    made, diff, did = plan_entry(path, text, data, cortex)
    there, why = covered(folder)
    unknown = f"Could not ask T3 Code whether a project covers {folder}: {why}\n" \
              "Start T3 Code and run this again, so that one is added if none does." if there is None else ""
    if not diff and there is not False:
        print(f'Already set up: {path} has the "{ENTRY}" provider.')
        print(unknown or f"A T3 Code project covers {folder}.")
        return True
    backup = backup_path(path)
    if diff:
        print(f"This changes T3 Code's settings:\n  {path}\n")
        print("\n".join(diff))
        print(f"\nBackup of the file as it is now: {backup}" if before is not None
              else "\nThe file does not exist yet, so there is nothing to back up.")
    else:
        print(f'{path} has the "{ENTRY}" provider already.')
    add_project = ["project", "add", folder]
    if there is False:
        print(f"No T3 Code project covers this folder. One is added with:\n  t3 {shlex.join(add_project)}")
    elif unknown:
        print(unknown)
    print("T3 Code will show: one thread for each pane of a run, with what the pane says and the tools it uses.\n"
          "T3 Code will keep: a second copy of that, shortened, secrets removed by pattern, so not perfectly.\n"
          "Steering: what a run needs from you is asked there. Questions of taste, of the goal or that can be undone take your\n"
          "answer; trust, permission, spending, publishing, deleting and access only a button you tap yourself on the web or a\n"
          "phone. Nothing else typed there reaches a run: tell the agent you talk to (last resort: `cortex orch say`).")
    if not agreed(yes):
        return False
    record = read_record(path)
    if diff:
        write_settings(path, before, made, backup)
        record["section"] = record["section"] or "providerInstances" not in data
        known = record["entry"] or {}
        if "made" in did:
            record["entry"] = did
        elif "made" not in known:  # The first old value is the user's; the last new one is what setup left.
            fields = known.get("changed", {})
            for name, (old, new) in did["changed"].items():
                fields[name] = [fields[name][0] if name in fields else old, new]
            record["entry"] = {"changed": fields}
        write_record(path, record)
        print("Done. T3 Code reads the file again by itself: no restart needed.")
    if there is False:
        status, out, err = ask_t3(*add_project)
        out = (out + err).strip()
        added = re.search(r"Added project ([\w-]+)", out)
        if status == 0:
            record["projects"].append({"id": added[1] if added else folder, "path": folder})
            write_record(path, record)
            print(f"Added the T3 Code project for {folder}.")
        elif "ProjectAlreadyExists" in out:
            print(f"T3 Code has a project for {folder} already.")
        else:
            print(f"The project was not added: {first_line(out)}")
            return False
    return True


def undo(yes: bool) -> bool:
    import shlex
    path = settings_path()
    before, text, data = read_settings(path)
    record = read_record(path)
    entry = data.get("providerInstances", {}).get(ENTRY)
    made, diff = text, []
    known = record["entry"] or {}
    if ours(entry) and known.get("made"):
        made = drop(text, ("providerInstances", ENTRY))
        diff = [part(text, ("providerInstances",), "-", ENTRY, shown(entry))]
        if record["section"] and list(data["providerInstances"]) == [ENTRY]:
            made = drop(made, ("providerInstances",))
            diff = [part(text, (), "-", "providerInstances", {ENTRY: shown(entry)})]
    elif ours(entry) and known.get("changed"):  # It was there before: only what setup changed goes back, if it still is so.
        back = [(FIELDS[name], new, old) for name, (old, new) in known["changed"].items()
                if name in FIELDS and field(entry, name) == new]
        made, diff = changed_lines(text, back)
        if len(back) < len(known["changed"]):
            print(f'What was changed in the provider "{ENTRY}" since setup stays as it is.')
    elif ours(entry):
        print(f'The provider "{ENTRY}" in {path} was there before setup, or there is no record that setup made it: it stays.')
    elif entry is not None:
        print(f'The provider named "{ENTRY}" in {path} is not one setup made: it stays.')
    if not diff and not record["projects"]:
        print("Nothing to undo.")
        return True
    backup = backup_path(path)
    if diff:
        print(f"This changes T3 Code's settings:\n  {path}\n")
        print("\n".join(diff))
        print(f"\nBackup of the file as it is now: {backup}")
    for project in record["projects"]:
        print(f"Removes the T3 Code project setup added for {project['path']}, if it has no threads:\n"
              f"  t3 {shlex.join(['project', 'remove', project['id']])}")
    if not agreed(yes):
        return False
    if diff:
        write_settings(path, before, made, backup)
        print("Done. T3 Code reads the file again by itself: no restart needed.")
    record["section"], record["entry"] = False, None
    kept = []
    for project in record["projects"]:
        status, out, err = ask_t3("project", "remove", project["id"])
        out = (out + err).strip()
        if status == 0:
            print(f"Removed the project for {project['path']}.")
        elif "not found" in out.lower() or "NotFound" in out:
            print(f"The project for {project['path']} is gone already.")
        else:
            kept.append(project)
            said = re.search(r"\w*Error: (.*)", out)
            print(f"The project for {project['path']} stays: T3 Code would not remove it "
                  f"({first_line(said[1] if said else out)})\n"
                  "  One with threads is never removed from here: delete its threads in T3 Code, then run undo again.")
    record["projects"] = kept
    write_record(path, record)
    return not kept


def switched_off() -> bool:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    try:
        with open(os.path.join(base, "cortex", "orch.json"), encoding="utf-8") as handle:
            return json.load(handle).get("t3") == "off"
    except (OSError, ValueError, AttributeError):
        return False


def check() -> bool:
    """Say whether the view would work for a run in this folder, and if not, what is missing."""
    path, folder, cortex = settings_path(), os.getcwd(), installed("cortex")
    missing = []
    if switched_off():
        missing.append('the view is switched off: "t3": "off" in cortex/orch.json')
    if not cortex:
        missing.append("there is no `cortex` command on your PATH")
    try:
        data = read_settings(path)[2]
        entry = data.get("providerInstances", {}).get(ENTRY)
        if entry is None:
            missing.append(f'{path} has no "{ENTRY}" provider: run `cortex orch t3 setup`')
        elif not ours(entry):
            missing.append(f'the provider "{ENTRY}" in {path} is not one setup made')
        elif entry.get("enabled") is False:
            missing.append(f'the "{ENTRY}" provider is disabled: run `cortex orch t3 setup`')
        elif not os.access(str(entry["config"].get("commandPath")), os.X_OK):
            missing.append(f'the "{ENTRY}" provider starts a `cortex` that is not there: run `cortex orch t3 setup`')
    except Stop as exc:
        missing.append(str(exc))
    there, why = covered(folder)
    if there is False:
        missing.append(f"no T3 Code project covers {folder}: run `cortex orch t3 setup` here")
    elif there is None:
        missing.append(f"T3 Code could not be asked: {why}")
    if not missing:
        print(f"The T3 view would work for a run in {folder}.")
        return True
    print(f"The T3 view would not work for a run in {folder}:")
    for one in missing:
        print(f"  - {one}")
    return False


def setup(step: str | None, yes: bool = False) -> bool:
    """`cortex orch t3 [setup|undo]`. False when it did not end as asked."""
    return make(yes) if step == "setup" else undo(yes) if step == "undo" else check()


def command(*args: str) -> list[str]:
    """How to start the agent, or with ("keep", folder) the keeper: imported, so that the cached bytecode is used and
    nothing is compiled at every start. -I and the path: whatever lies in the folder it is started in is not loaded."""
    here = os.path.dirname(os.path.abspath(__file__))
    start = f"import sys; sys.path = [p for p in sys.path if p] + [{here!r}]; import t3; t3.main(sys.argv[1:])"
    return [sys.executable, "-I", "-S", "-c", start, *args]


def main(args: list[str]) -> None:
    if args[:1] == ["keep"] and args[1:]:
        keep(args[1])
    else:
        try:
            Agent().serve()
        except (BrokenPipeError, KeyboardInterrupt):
            os._exit(0)  # Nobody is left to tell.


if __name__ == "__main__":
    main(sys.argv[1:])
