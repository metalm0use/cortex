# Cortex

Cortex is two things behind one command:

- **A skill vault.** Reusable knowledge for AI agents, kept as markdown in
  git. A fresh agent inherits project habits, hard-won fixes and domain
  caveats without anyone rebuilding the story from chat history.
- **An agent harness.** `cortex orch` runs long jobs unattended in tmux.

There is no vector database, hidden memory service or vendor-specific source
format. Codex and Claude are the main targets (Cursor works per project), and
the vault is meant to work on Linux and Windows.

## Setup

Python 3.10+, git and [uv](https://docs.astral.sh/uv/):

```bash
git clone git@github.com:[redacted-repo]/cortex.git
cd cortex
uv tool install --editable .
cortex ok
cortex install
```

`cortex` is now on your `PATH` and works from any folder. `--editable` means
`git pull` updates it. Outside the checkout it uses the vault it was installed
from; set `CORTEX_ROOT` to pick another.

No `uv`? Everything essential runs on the standard library:

```bash
python skills/meta/scripts/validate.py
python scripts/install-skills.py --action sync --profile-file config/install.json --yes
```

## Daily Loop

```bash
cortex ok        # check the vault, rebuild the generated catalogs
cortex install   # check, then bring agent skill folders up to date
```

Both take no flags on the normal path and verify their own result.
`cortex install` does not prompt: it writes stale and missing packages, prunes
packages whose skill was deleted or renamed, and leaves alone anything Cortex
did not create. Preview with `cortex install --dry-run`.

```bash
cortex install pcap ja4       # only these skills (names or domains)
cortex install --pick         # choose from a list
cortex status                 # what needs attention (--all lists everything)
cortex remove pcap            # remove installed packages; asks first
```

Defaults live in [config/install.json](config/install.json), and the model
each skill runs on in
[config/model-routing.json](config/model-routing.json); see
[config/README.md](config/README.md). Every command and flag is in
[docs/CLI_REFERENCE.md](docs/CLI_REFERENCE.md).

## Panoptes

Needs tmux and Claude Code or Codex. First open your project folder in each one
you will use and accept its trust prompt. Then, from that folder, say what you
want done:

```bash
cortex orch start "migrate the billing tests to pytest"
cortex orch start --compare "is this migration plan safe? see ./plan.md"
cortex orch status    # also: attach, say, files, stop, resume, list
```

Once it has started, you can walk away.

One pane, the orch, plans and reviews. It can be Opus (Claude) or Astra
(Codex, `--orch astra`), and it picks a model for each task. Worker panes run the
real Claude Code and Codex. Plain code watches them all, so models spend tokens
only on thinking.

- **Stronger answers.** One vendor can check the other. In a debate, one attacks,
  the author defends, and a fresh judge from each rules. If they split, you decide.
- **It looks after itself.** Finished panes close, crashed ones recover, and stuck
  ones are chased. New ones start only while memory and usage limits allow.
- **Nothing to clean up.** Plans, reports and handoffs stay out of your project.
  `cortex orch files` lists everything the run made.

Run state lives in
`~/.local/state/cortex/orch/`, outside your repo. Models and pools:
[skills/harness/panoptes/SKILL.md](skills/harness/panoptes/SKILL.md). Design and build
decisions: [docs/DECISIONS.md](docs/DECISIONS.md).

## Point An Agent At Cortex

Installed skills are found natively. To have an agent use and improve the vault
itself, add this to a project's `AGENTS.md` (or paste it into a session), with
`<cortex>` set to your checkout:

```markdown
Use Cortex for this work.

Before changing files, read:
- `<cortex>/skills/meta/index/SKILL.md`
- `<cortex>/skills/meta/contributing/SKILL.md`

Use relevant skills from the index and name them briefly when they guide the
work. If you learn something reusable, triage it through the contributing
skill: update or create a skill, or leave it out if it is only
session context. After changing Cortex, run `cortex ok` before committing and
`cortex install` after changing skill source.
```

Prompts that work well:

```text
Use Cortex and tell me which skills are relevant before you implement.
We learned something reusable. Triage it through the contribution protocol.
Interview me about <topic>, then draft or update a Cortex skill from it.
Write a project handoff with the Cortex handoff skill.
```

## How Knowledge Gets In

The bar: would a cold agent, with no session context, do meaningfully better on
a similar problem with this? [The contribution
protocol](skills/meta/contributing/SKILL.md) covers triage, updating before
creating, conflicts and deprecation.

Experts never need to edit markdown. They can say it to an agent, or record it
directly:

```bash
cortex learn forensics/pcap "Prioritize metadata and flow behavior before payload assumptions." --reviewer "packet analyst" --confidence high
cortex new "Encrypted traffic triage" --domain forensics
```

`learn` adds an attributed review note to an existing skill. `new` writes a
brief under `.cortex/skill-briefs/` (ignored by git) for an agent to turn into
a skill.

Review skill changes like source code. Keep secrets, credentials, private
customer details and one-off incident facts out of skills. For a team, start
with one project and the few skills people will feel immediately.

Other helpers, run from the repo root:

```bash
python skills/meta/scripts/commit_skill.py <skill file> "skill(domain/name): what changed"
python skills/meta/scripts/install_hooks.py   # optional pre-commit validation
```

## Repository Map

```text
skills/<domain>/<name>/SKILL.md   the vault; scripts/, references/, assets/,
                                  vendor/ and agents/ sit beside it
skills/meta/                      protocol, index, deployment and vault scripts
skills/harness/panoptes/          Panoptes, the orch engine
src/cortex_cli/                   the cortex command
scripts/install-skills.py         dependency-free installer
config/                           install defaults and model routing
docs/                             CLI reference and decisions
tests/                            uv run --with pytest python -m pytest -q
```

## Links

- [Skill index](skills/meta/index/SKILL.md): every skill, generated.
- [Contribution protocol](skills/meta/contributing/SKILL.md)
- [Deployment](skills/meta/deployment/SKILL.md): how packages are generated.
- [CLI reference](docs/CLI_REFERENCE.md)
- [Decisions](docs/DECISIONS.md): what was settled and why.
- [Release notes](CHANGELOG.md)
- [Intro to agentic AI](docs/AGENTIC_AI_INTRO_V2.html): offline slide deck.
