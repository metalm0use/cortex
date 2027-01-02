---
schema_version: 1
tags:
  - "engineering"
  - "architecture"
  - "refactoring"
topics:
  - "codebase architecture"
  - "deep modules"
  - "module design"
  - "refactoring candidates"
  - "technical debt"
  - "testability"
  - "code hot spots"
status: seed
created: 2026-12-24
updated: 2026-12-24
sources:
  - https://github.com/mattpocock/skills/tree/main/skills/engineering/improve-codebase-architecture
  - https://github.com/mattpocock/skills/tree/main/skills/engineering/codebase-design
source_count: 2
aliases:
  - "improve-codebase-architecture"
  - "architecture review"
  - "codebase design"
  - "deepen modules"
skill_id: engineering/improve-codebase-architecture
summary: "Find where a codebase's structure makes change hard, and propose refactors that hide more behaviour behind smaller interfaces."
model_role: thinking
depends_on: []
related:
  - engineering/domain-modeling
  - collaboration/grill-me
  - harness/panoptes
---

# Improve Codebase Architecture

<!-- learned: 2026-12 | project: cortex-harness | model: thinking-model -->

Use this skill when code has become hard to change, test or find your way around, when
several people or agents keep colliding in the same files, or when the user asks for an
architecture review. It produces a short ranked list of refactors, then works out the
chosen one. It does not refactor on its own initiative.

## Core Rule

Look for **deepening**: turn shallow modules into deep ones. A deep module does a lot
behind an interface that takes little to learn. Test every suspicion with the
**deletion test**: imagine the module gone. If its complexity would reappear in many
callers, it earns its place. If the complexity would vanish, it only passed things
through.

## Words To Use

Use these consistently, so that findings can be compared:

| Word | Meaning |
| --- | --- |
| Module | Anything with an interface and an implementation: a function, a file, a package |
| Interface | Everything a caller must know: types, order of calls, errors, settings, limits. Not only the signature |
| Depth | How much behaviour a caller gets for each thing it must learn |
| Seam | The place where behaviour can be swapped without editing there |
| Adapter | Something concrete that fits a seam |
| Locality | Change, knowledge and bugs sit in one place |

- **The interface is the test surface.** If a test must reach past it, the module probably
  has the wrong shape.
- **One adapter is a guess, two make a seam.** Do not add a seam until something varies.
- Size alone proves nothing. A long file behind a small interface can be deep, and ten
  tidy small files can be shallow.

## Workflow

1. **Choose where to look.** If the user named an area, take it. Otherwise find where
   change happens, because structure pays off only where people keep working:

   ```bash
   python skills/engineering/improve-codebase-architecture/scripts/hotspots.py PATH
   ```

   It lists the code files changed most, and pairs that change together (`--all` adds
   documents). In an installed skill,
   the script is in `scripts/` beside this file. Change is a hint, not a finding.
2. **Learn the language.** Read the project's glossary (`GLOSSARY.md` or `CONTEXT.md`) and
   the decision records for that area, usually `docs/adr/`.
3. **Read the code and note friction.** A fresh agent may do this if the area is large.
   - Understanding one idea means jumping between many files.
   - An interface is nearly as complicated as what it hides.
   - Small functions were split out for tests, but bugs live in how they are combined.
   - One change always touches the same two modules, so knowledge leaks between them.
   - Important behaviour cannot be tested through the interface.
4. **Write up at most five candidates,** best first. Each has: files, the problem with one
   real example, the change in plain words, what gets easier to change and to test, a
   small before and after sketch, what it costs and risks, and a strength: strong, worth
   exploring, or speculative. Say so if nothing is worth doing.
5. **Pick one.** Recommend it with a reason. The user chooses, or, in unattended work, the
   agent in charge chooses and records it. Do not design interfaces before this.
6. **Work it out.** Go through constraints, what sits behind the interface, dependencies
   and which tests survive, as `collaboration/grill-me` describes. Update the glossary
   through `engineering/domain-modeling` when a module gets a new name.
7. **Change it in small steps** that each keep the tests passing. Test through the new
   interface, then delete the old tests that only covered the shallow parts.

Write the report as markdown in the conversation or in the task's own folder, not in the
project. If the user wants a page, make one self-contained HTML file that loads nothing
from the network, since code structure can be private.

## Caveats

- A candidate that contradicts a decision record is worth raising only if the friction is
  real now. Name the record and say what has changed.
- When a candidate is turned down for a lasting reason, offer to record it, so the next
  review does not suggest it again.
- Large refactors collide with work in progress. Check open branches and running tasks
  first, and wait or claim the files.

## Required Follow-On Reading

- Read `references/deepening.md` in this skill's folder before designing the interface of
  a chosen candidate, or when it depends on a database, network or outside service.

## Completion Criteria

The candidates are ranked, each has evidence from the code, and one is recommended or
none is. If one was carried out, the tests pass through the new interface and the old
shallow tests are gone.
