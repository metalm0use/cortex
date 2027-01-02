---
schema_version: 1
tags:
  - "meta"
  - "manifest"
topics:
  - "source catalog"
status: seed
created: 2026-05-31
updated: 2026-12-30
sources: []
source_count: 0
aliases:
  - "source manifest"
skill_id: meta/source-manifest
summary: "Generated manifest of vault notes, scripts, root files, and basic counts."
model_role: reference
depends_on:
  - "meta/contributing"
related:
  - "meta/index"
---

# Source Manifest

<!-- learned: 2026-12 | project: cortex-bootstrap | model: manifest-builder -->

Generated from repository files. Do not hand-edit counts or tables;
rerun `skills/meta/scripts/manifest_builder.py`.

## Counts

- Skill notes: 27
- Script files: 56
- Root files: 5

## Domains

- `collaboration`: 4
- `devops`: 1
- `engineering`: 2
- `forensics`: 2
- `harness`: 1
- `legal`: 4
- `meta`: 7
- `presentation`: 1
- `prompting`: 2
- `security`: 1
- `writing`: 2

## Statuses

- `active`: 1
- `seed`: 26

## Model Roles

- `execution`: 1
- `reference`: 8
- `thinking`: 18

## Review Statuses

- `human-noted`: 2
- `unreviewed`: 25

## Skill Notes

| Path | Skill ID | Status | Model Role | Review | Summary |
| --- | --- | --- | --- | --- | --- |
| `skills/collaboration/catch-up/SKILL.md` | `collaboration/catch-up` | seed | thinking | unreviewed / - | Get the user back into older or unattended work in seconds by checking what is true now, whether it still matters, and what needs them. |
| `skills/collaboration/fresh/SKILL.md` | `collaboration/fresh` | seed | reference | unreviewed / - | Carry a long chat on in a new one: a short note, an everyday model, none of the old history. |
| `skills/collaboration/grill-me/SKILL.md` | `collaboration/grill-me` | seed | thinking | unreviewed / - | Interview the user one question at a time, starting low fidelity, to stress-test a plan until the design tree is resolved. |
| `skills/collaboration/handoff/SKILL.md` | `collaboration/handoff` | seed | thinking | unreviewed / - | Write a redacted project handoff so a fresh agent or developer can continue without duplicating existing artifacts. |
| `skills/devops/docker-patterns/SKILL.md` | `devops/docker-patterns` | seed | reference | human-noted / low | Make Compose stacks conform to the house shape: Komodo env layering, Traefik labels, named volumes, least privilege. |
| `skills/engineering/domain-modeling/SKILL.md` | `engineering/domain-modeling` | seed | thinking | unreviewed / - | Settle what a project's words mean and why its lasting decisions were made, in a short glossary and decision records. |
| `skills/engineering/improve-codebase-architecture/SKILL.md` | `engineering/improve-codebase-architecture` | seed | thinking | unreviewed / - | Find where a codebase's structure makes change hard, and propose refactors that hide more behaviour behind smaller interfaces. |
| `skills/forensics/ja4/SKILL.md` | `forensics/ja4` | seed | reference | unreviewed / - | Interpret JA4-family network fingerprints and avoid common implementation mistakes when working from packet captures or logs. |
| `skills/forensics/pcap/SKILL.md` | `forensics/pcap` | seed | reference | unreviewed / - | Preserve original packet captures and analyze derived copies for network-forensics artifacts, anomalies, and evidence. |
| `skills/harness/panoptes/SKILL.md` | `harness/panoptes` | seed | reference | unreviewed / - | Run long or parallel jobs unattended in tmux: an orch plans and reviews, worker panes on different models do the work, and a supervisor watches. |
| `skills/legal/immigration-case-summary/SKILL.md` | `legal/immigration-case-summary` | seed | thinking | unreviewed / - | Draft attorney-facing immigration case summaries from client facts, procedural history, status, risk flags, and next steps. |
| `skills/legal/immigration-client-letter/SKILL.md` | `legal/immigration-client-letter` | seed | thinking | unreviewed / - | Draft plain-language immigration client letters and emails that explain case developments, next steps, and deadlines. |
| `skills/legal/immigration-rfe-response/SKILL.md` | `legal/immigration-rfe-response` | seed | thinking | unreviewed / - | Draft USCIS RFE, RFIE, and NOID response frameworks with issue maps, attorney briefs, exhibit lists, and evidence gaps. |
| `skills/legal/immigration-visa-brief/SKILL.md` | `legal/immigration-visa-brief` | seed | thinking | unreviewed / - | Draft immigration visa option and strategy briefs that compare candidate categories, risks, timelines, and next steps. |
| `skills/meta/contributing/SKILL.md` | `meta/contributing` | active | thinking | human-noted / high | Protocol for deciding what belongs in the vault, how to update it, and how model roles are separated. |
| `skills/meta/deployment/SKILL.md` | `meta/deployment` | seed | execution | unreviewed / - | Deploy Cortex skills as managed native wrappers while preserving the vault as the source of truth. |
| `skills/meta/index/SKILL.md` | `meta/index` | seed | reference | unreviewed / - | Generated map of vault skills, domains, summaries, and relationships. |
| `skills/meta/orchestration/SKILL.md` | `meta/orchestration` | seed | thinking | unreviewed / - | Coordinate a boss agent that spawns specialized worker subagents and loops them until explicit completion criteria are met. |
| `skills/meta/roles/SKILL.md` | `meta/roles` | seed | thinking | unreviewed / - | Defines the strict split between thinking models that decide and execution models that format, lint, and commit. |
| `skills/meta/skill-authoring/SKILL.md` | `meta/skill-authoring` | seed | thinking | unreviewed / - | Draft Cortex skills after contribution triage, using concise triggers, concrete workflows, and deterministic resources. |
| `skills/meta/source-manifest/SKILL.md` | `meta/source-manifest` | seed | reference | unreviewed / - | Generated manifest of vault notes, scripts, root files, and basic counts. |
| `skills/presentation/frontend-slides/SKILL.md` | `presentation/frontend-slides` | seed | thinking | unreviewed / - | Create polished offline-capable HTML slide decks from a brief, existing content, or PowerPoint source using vendored style presets, fonts and a slide runtime. |
| `skills/prompting/optimize/SKILL.md` | `prompting/optimize` | seed | thinking | unreviewed / - | Orchestrate a critic, rewriter, and evaluator to turn a draft prompt into a measurably stronger one against a fixed checklist and rubric. |
| `skills/prompting/patterns/SKILL.md` | `prompting/patterns` | seed | reference | unreviewed / - | Build and score effective prompts from a fixed component checklist, a pattern catalog, and an anchored quality rubric. |
| `skills/security/review/SKILL.md` | `security/review` | seed | thinking | unreviewed / - | Orchestrate a network-security review: a research worker analyzes the evidence and a report worker writes the findings, looped until complete. |
| `skills/writing/article-writing/SKILL.md` | `writing/article-writing` | seed | thinking | unreviewed / - | Draft and revise long-form articles, guides, essays, tutorials, and newsletters with structure, evidence, and voice discipline. |
| `skills/writing/humanizer/SKILL.md` | `writing/humanizer` | seed | thinking | unreviewed / - | Rewrite AI-shaped prose into clearer human-facing writing while preserving meaning, facts, and the author's intended voice. |

## Scripts

- `.githooks/pre-commit`
- `scripts/install-skills.py`
- `skills/engineering/improve-codebase-architecture/scripts/hotspots.py`
- `skills/harness/panoptes/scripts/allowed.py`
- `skills/harness/panoptes/scripts/briefing.py`
- `skills/harness/panoptes/scripts/capacity.py`
- `skills/harness/panoptes/scripts/claims.py`
- `skills/harness/panoptes/scripts/contact.py`
- `skills/harness/panoptes/scripts/debate.py`
- `skills/harness/panoptes/scripts/decisions.py`
- `skills/harness/panoptes/scripts/digest.py`
- `skills/harness/panoptes/scripts/files.py`
- `skills/harness/panoptes/scripts/from_t3.py`
- `skills/harness/panoptes/scripts/guard.py`
- `skills/harness/panoptes/scripts/handover.py`
- `skills/harness/panoptes/scripts/held.py`
- `skills/harness/panoptes/scripts/keys.py`
- `skills/harness/panoptes/scripts/ledger.py`
- `skills/harness/panoptes/scripts/lessons.py`
- `skills/harness/panoptes/scripts/limits.py`
- `skills/harness/panoptes/scripts/load.py`
- `skills/harness/panoptes/scripts/news.py`
- `skills/harness/panoptes/scripts/orch.py`
- `skills/harness/panoptes/scripts/outside.py`
- `skills/harness/panoptes/scripts/panes.py`
- `skills/harness/panoptes/scripts/patrol.py`
- `skills/harness/panoptes/scripts/places.py`
- `skills/harness/panoptes/scripts/policy.py`
- `skills/harness/panoptes/scripts/project_map.py`
- `skills/harness/panoptes/scripts/refusal.py`
- `skills/harness/panoptes/scripts/room.py`
- `skills/harness/panoptes/scripts/runner.py`
- `skills/harness/panoptes/scripts/spend.py`
- `skills/harness/panoptes/scripts/store.py`
- `skills/harness/panoptes/scripts/supervisor.py`
- `skills/harness/panoptes/scripts/t3.py`
- `skills/harness/panoptes/scripts/t3_lead.py`
- `skills/harness/panoptes/scripts/t3_sender.py`
- `skills/harness/panoptes/scripts/t3_words.py`
- `skills/harness/panoptes/scripts/testrun.py`
- `skills/harness/panoptes/scripts/trust.py`
- `skills/meta/scripts/capture_expertise.py`
- `skills/meta/scripts/commit_skill.py`
- `skills/meta/scripts/docs_smoke.py`
- `skills/meta/scripts/doctor.py`
- `skills/meta/scripts/index_builder.py`
- `skills/meta/scripts/install_hooks.py`
- `skills/meta/scripts/lint_skill.py`
- `skills/meta/scripts/manifest_builder.py`
- `skills/meta/scripts/skill_brief.py`
- `skills/meta/scripts/validate.py`
- `skills/presentation/frontend-slides/scripts/vendor_google_fonts.py`
- `skills/prompting/patterns/scripts/intent_router.py`
- `skills/prompting/patterns/scripts/prompt_lint.py`
- `src/cortex_cli/__init__.py`
- `src/cortex_cli/main.py`

## Root Files

- `README.md`
- `AGENTS.md`
- `.gitignore`
- `pyproject.toml`
- `uv.lock`
