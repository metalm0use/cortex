# Cortex CLI Reference

Install once with `uv tool install --editable .` from the checkout; `cortex`
then works from any folder. The vault it acts on is `CORTEX_ROOT`, else the
checkout you are in, else the one it was installed from.

The everyday commands need no flags, verify their own result and are quiet on
success. Previews are opt-in. Only removal asks.

## Commands

| Command | Does | Writes |
| --- | --- | --- |
| `cortex ok` | Check the vault and rebuild generated catalogs. Alias: `cortex validate`. | Index and source manifest. |
| `cortex install [names...]` | Check, install what needs it, verify. | Catalogs and agent packages. |
| `cortex status` | Show which packages need attention. | Nothing. |
| `cortex remove <names>` or `--all` | Remove packages Cortex installed. Never touches the vault. | Agent packages. |
| `cortex orch ...` | Run jobs unattended in tmux. | Run state. |
| `cortex learn <skill> "<claim>"` | Record what a person knows against a skill. | The skill and catalogs. |
| `cortex new "<title>" --domain X` | Write a brief for a new skill. | `.cortex/skill-briefs/`. |

### ok

- `--check`: change nothing; fail if generated files are out of date.
- `--verbose`, `-v`: show every check.

### install

Writes `stale` and `missing` packages for the agents in `config/install.json`
(codex and claude), then verifies. It does not prompt, and installs nothing if
the vault check fails.

- `names`: skill ids, install names, aliases or domains. Default: everything.
  Named installs add only what you name. Use `meta` to include the meta skills,
  and name any skills a deep skill's workers rely on.
- `--agents codex,claude,cursor` or `all`. Cursor needs `--project`.
- `--project PATH`: install into a project (`.cortex/codex/skills`,
  `.cortex/claude/skills`, `.cursor/rules`) instead of your home folder.
- `--pick`: choose from a list (needs a terminal; adds the meta skills).
- `--dry-run`, `-n`: show what would change; write nothing.

Orphans (packages this vault installed whose skill was deleted or renamed) are
pruned only when no names are given.

### status

- `--all`, `-a`: list every skill, not only those needing attention.
- `--agents`, `--project`: as for install.

### remove

- `--all`: every package this vault installed for the selected agents.
- `--yes`, `-y`: do not ask.
- `--agents`, `--project`: as for install.

### orch

```bash
cortex orch start "goal"     # --size small|medium|large, --max N, --file, --long
                             # --orch opus|astra|fable, --use fable
cortex orch start --compare "question"   # both vendors answer, then debate
cortex orch decide Q1 "..."  # answer a question, settle a split, or overturn a choice
cortex orch decide Q1 "..." --said "the user's words"  # an agent answering for them; needed for
                             # trust, permission, spending, publishing, deleting and access
cortex orch decide all       # take every recommendation; an agent's takes only taste, goal, undoable
cortex orch limit astra=40   # a spending limit, only if you want one; alone: spending so far
cortex orch limit --standing sonnet=50M   # the lead may raise up to this without asking
cortex orch pace --use-up claude --until reset   # use up this week; --off takes it back
cortex orch spend            # tokens a run used; your agent (the contact) apart, outside every limit
cortex orch accept T82 --done-outside REPORT.md --commit SHA   # hand in work done outside; it goes to review
cortex orch digest --wait 30m # silent until something changed since you last asked; a sleep is told once
cortex orch status           # one screen: usage, panes, tasks
cortex orch attach           # open it in tmux; Ctrl-b d leaves it running
cortex orch say "..."        # talk to the orch, or to a worker: say T3 "..."
cortex orch patrol           # check every open run and revive what stopped; safe for cron
cortex orch files            # every file the run made, with full paths
cortex orch capacity         # memory and usage left, and how many panes fit
cortex orch stop             # keeps everything
cortex orch resume           # after a stop, a crash or a reboot
cortex orch list
```

`--said` records what an agent says you said; it cannot prove it. In a T3 thread, another agent can edit a message you had queued.

Questions can also be answered on their cards in T3 Code. For trust, permission, spending,
publishing, deleting and access a tap counts only when T3's record shows that you made it
(deleting and access: two taps), and the internal `decide --from t3` command
refuses these from an agent's shell. This stops agents using T3's tools, not a program with
a shell under your own Unix user that sets out to deceive; that is so today as well.

Run it from the folder where the work happens. It needs tmux. Change models and
pools in `~/.config/cortex/orch.json`. See `skills/harness/panoptes/SKILL.md` for
how it works and where a run keeps its files, and `cortex orch --help` for the commands the orch itself uses.

### learn

`cortex learn forensics/pcap "claim"` with optional `--details`, `--reviewer`,
`--domain` (comma-separated expertise domains), `--status` (`human-noted`,
`reviewed`, `disputed`, `needs-refresh`), `--confidence` (`low`, `medium`,
`high`) and `--kind` (`preference`, `operational-experience`,
`domain-expertise`).

### new

`cortex new "Title" --domain forensics` with optional `--task`, `--triggers`,
`--expertise`, `--examples`, `--caveats`, `--outputs` and `--reviewer`.

## Status States

| State | Meaning | `cortex install` |
| --- | --- | --- |
| `current` | Matches the source and generator. | Leaves it. |
| `stale` | Source, companion files, workers or generator changed, or the installed copy was edited. | Rewrites it. |
| `missing` | Not installed. | Writes it. |
| `orphan` | Installed by this vault; its skill is gone or renamed. | Removes it. |
| `unmanaged` | Something Cortex did not create is at the target. | Leaves it. |
| `unsupported` | No known target for this agent and scope. | Skips it. |

Never overwrite an `unmanaged` target without its owner's agreement. Hand edits
to a managed package are replaced by the next install: edit the source instead.

Agent homes are `$CODEX_HOME` (default `~/.codex`) and `$CLAUDE_HOME` (default
`~/.claude`); on Windows, under `%USERPROFILE%`.

## Retired Commands

| Old | Use |
| --- | --- |
| `sync`, `repair`, `finish` | `cortex install` |
| `team` | `cortex install` or `cortex status` |
| `first-run` | `cortex install --pick` |
| `profile` | Edit `config/install.json` |
| `uninstall` | `cortex remove` |
| `cleanup` | `cortex remove --all` |
| `completion` | `cortex --install-completion` |
| `expertise` | `cortex learn` |
| `skill-brief` | `cortex new` |
| `about` | `cortex status` |

## Standard-Library Fallback

For fresh clones and machines without `uv`. Run from the repository root.

```bash
python skills/meta/scripts/validate.py                  # check
python skills/meta/scripts/validate.py --fix-generated  # check and rebuild
python scripts/install-skills.py --action status --profile-file config/install.json
python scripts/install-skills.py --action sync --profile-file config/install.json --yes
python skills/meta/scripts/capture_expertise.py <skill> --claim "..."
python skills/meta/scripts/skill_brief.py --title "..." --domain "..."
```

`python scripts/install-skills.py` with no arguments is interactive. Flags:

- `--action`: `install`, `status`, `sync`, `repair`, `uninstall`, `cleanup`.
- `--skills`, `--categories` (comma-separated, or `all`), `--agents`,
  `--scope global|project`, `--mode wrapper|symlink|copy`, `--project`.
- `--profile-file`: JSON defaults for the flags above.
- `--dry-run`, `--hide-missing`, `--yes`.

Unlike `cortex install`, it always adds the meta skills to a selection and does
not report or prune orphans.
