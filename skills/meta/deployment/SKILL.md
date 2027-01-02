---
schema_version: 1
tags:
  - "meta"
  - "deployment"
topics:
  - "agent adapters"
  - "skill installation"
status: seed
created: 2026-05-31
updated: 2026-12-23
sources:
  - "user product rule 2026-06-05: first-party guided deployment paths for humans"
  - "frontend-slides offline vendoring 2026-06-05"
  - "offline validation feedback 2026-06-12: dry-run prompts, focused status, managed cleanup"
  - "milestone 7 2026-06-19: agents/ worker subagent emission for deep skills"
  - "user product rule 2026-12-23: one easy command with no flags or prompts on the normal path"
source_count: 5
aliases:
  - "skill deployment"
skill_id: meta/deployment
summary: "Deploy Cortex skills as managed native wrappers while preserving the vault as the source of truth."
model_role: execution
depends_on:
  - meta/contributing
  - meta/index
related:
  - meta/roles
  - meta/orchestration
  - meta/source-manifest
---

# Skill Deployment

<!-- learned: 2026-06 | project: cortex-bootstrap | model: thinking-model -->

Deploy Cortex skills as generated native packages, never as moved source
files. The package gives a runtime first-party discovery; the Cortex
markdown stays the only editable source. Moving files into runtime folders
makes the runtime the source of truth and breaks cross-agent compounding.

## Workflow

<!-- learned: 2026-12 | project: cortex-harness | model: thinking-model -->

```bash
cortex install     # check the vault, write what needs it, verify
cortex status      # what needs attention
cortex remove <names>   # or --all
```

Run `cortex install` after changing a source skill, its metadata,
companion files, workers, model routing or the generator. It takes no
flags on the normal path and does not prompt. `--dry-run` previews, names
narrow the selection, and `--agents` or `--project` change the target.
Defaults are in `config/install.json`. Flags are listed in
`docs/CLI_REFERENCE.md`.

Without the `cortex` command, use the stdlib installer:

```bash
python scripts/install-skills.py --action status --profile-file config/install.json
python scripts/install-skills.py --action sync --profile-file config/install.json --yes
```

If the session cannot write to the agent homes, record the exact command
in the handoff.

## Status And Safety

| State | Meaning |
| --- | --- |
| `current` | Source hash, generator version, resources and workers match. |
| `stale` | Something above changed, or a companion file is missing or edited. |
| `missing` | No package at the target. |
| `orphan` | This vault installed it; the skill is deleted or renamed. |
| `unmanaged` | A target exists without Cortex metadata. |
| `unsupported` | No known target for that agent and scope. |

Managed packages carry a `.cortex-managed` marker and machine-readable
metadata (source skill, path and hash, vault root, commit, target, mode,
resource and worker manifests). Only those may be rewritten or removed.
Unmanaged folders are never touched. Orphan pruning, done by an unnamed
`cortex install`, is limited to packages whose metadata names this vault,
so another vault's packages survive. Drift detection does not cover hand
edits to an installed `SKILL.md`.

## Selection And Core Bundle

Skills can be selected by id, install name, alias or domain; skill IDs stay
`domain/name`. The default is everything, which includes the meta skills
that let a deployed agent find the index and follow the update protocol.
A named `cortex install` adds only what was named (`meta` adds that core);
`--pick` and the stdlib installer always add it.

## Package Shape

- Codex and Claude: a `<name>/SKILL.md` directory under `$CODEX_HOME/skills`
  or `$CLAUDE_HOME/skills`.
- Cursor: project rule files; project scope only.
- Any other runtime: an `AGENTS.md` pointer into the vault.

Codex and Claude are the minimum supported targets on Linux and Windows;
adapters must not require an OS-specific source format.

Packages must be task-first. The description and first screen say what the
skill does, with aliases, topics, domain, leaf name and skill id as trigger
hints. A short footer names the source file and the contribution protocol
and says to run `cortex install` after editing. No long Cortex preamble.

Non-meta packages use short task names (`pcap`, `humanizer`, `handoff`,
`sql`): the first source alias, else the skill id leaf, else `domain-skill`
on collision. Meta packages keep the `cortex-meta-` prefix so they stay out
of the direct command space. When a name changes, installing removes the
older managed package for the same skill and agent.

The Claude adapter adds a `model:` line when the skill's routing class
(`model_tier`, else `model_role`) maps to a model in
`config/model-routing.json`. Inherit emits nothing, and other targets omit
it. See `meta/roles`.

## Companion Resources

`assets/`, `references/`, `scripts/` and `vendor/` beside `SKILL.md` deploy
with it, so skills work offline. Cursor rules get a managed sibling
`<rule>.mdc.resources/` directory. Team-written helpers, such as
`skills/forensics/pcap/scripts/extract_flows.py`, are first-party source.
A package carries scripts but cannot guarantee their dependencies (Scapy,
`tshark`); the skill must document them and how they fail.

## Worker Subagents For Deep Skills

A deep skill that orchestrates multiple agents keeps its worker
definitions in an `agents/` folder beside `SKILL.md`. Unlike `assets/`,
`references/`, `scripts/`, and `vendor/`, `agents/` is not a copied
resource directory: each worker `*.md` is linted separately and compiled
into a native subagent for runtimes that support isolated subagents.

The Claude adapter is the first such target. For each worker it generates
one native subagent file in the Claude agents home (`~/.claude/agents/`
for global scope, `<project>/.cortex/claude/agents/` for project scope),
named `<orchestrator-install-name>__<worker>.md` so workers from different
orchestrators never collide. The generated subagent carries:

- a `model:` line from the worker's routing class (`model_tier`, else
  `model_role`) via the same `config/model-routing.json` map skills use;
- a `skills:` list mapped to deployed native names, plus a `## Skills`
  body pointer naming each referenced skill's invokable handle and source
  id. Skill bodies are never inlined; the worker reaches for the deployed
  skills.

Generated workers count toward package drift. A changed worker source, a
changed routing map, or an on-disk edit marks the orchestrator stale, and
`cortex install` regenerates the workers; `cortex remove` deletes them so
none are left in the agents home. A pre-existing file that Cortex did not
generate is never overwritten. Non-Claude adapters deploy the orchestrator
skill only and degrade to running the worker roles sequentially. See
`meta/orchestration` for the loop contract and `meta/skill-authoring` for
authoring a deep skill plus its workers.

Workers are left out of the skill index and source manifest: they are an
implementation detail of their orchestrator. A worker's `skills:` list is
advisory, since a worker can reach any installed skill. The referenced
skills do have to be installed, so name them too when installing only
some skills.

## Install Modes

Prefer `wrapper`, which writes a managed package into the runtime folder.
Use `symlink` only where directory symlinks are reliable; it points at a
generated package inside the repository, not at the source markdown. Use
`copy` only as a fallback. Never add a `move` mode.

## Changing The Generator

If package shape, naming, trigger metadata, resource copying or hashing
changes, bump `GENERATOR_VERSION` in `scripts/install-skills.py` so older
packages report `stale` and get rewritten.

## Command And Dependency Boundary

<!-- learned: 2026-06 | project: cortex-roadmap | model: thinking-model -->

- Vault health scripts and `scripts/install-skills.py` stay stdlib-only and
  runnable from a fresh clone.
- `cortex` (`src/cortex_cli/`, Typer and Rich, installed with
  `uv tool install --editable .`) wraps them for humans and agents. Do not
  duplicate backend behavior without a reason.
- Keep it small: the common action needs no flags, verifies its result and
  is quiet on success; previews are opt-in; only removal asks. See
  "Human-facing command surfaces" in `meta/contributing`.
- No wizard-only workflows: every interactive choice also has a flag or
  argument.
- Add a dependency only when it reduces operator error or makes output
  easier to act on.

## Feedback Path

Fix the Cortex source, never the generated package. Validate with
`cortex ok`, commit (skill updates through
`skills/meta/scripts/commit_skill.py`), then `cortex install`. Observations
that do not yet justify a skill edit are left
out. An agent that cannot write to the
repository should propose the concrete change to someone who can.
