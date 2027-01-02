---
schema_version: 1
tags:
  - "engineering"
  - "domain-modeling"
  - "documentation"
topics:
  - "domain model"
  - "ubiquitous language"
  - "project glossary"
  - "architecture decision record"
  - "terminology"
status: seed
created: 2026-12-24
updated: 2026-12-24
sources:
  - https://github.com/mattpocock/skills/tree/main/skills/engineering/domain-modeling
source_count: 1
aliases:
  - "domain-modeling"
  - "glossary"
  - "ADR"
  - "decision record"
skill_id: engineering/domain-modeling
summary: "Settle what a project's words mean and why its lasting decisions were made, in a short glossary and decision records."
model_role: thinking
depends_on: []
related:
  - engineering/improve-codebase-architecture
  - collaboration/grill-me
---

# Domain Modeling

<!-- learned: 2026-12 | project: cortex-harness | model: thinking-model -->

Use this skill when people or agents use one word for two things, or two words for one;
when a design discussion turns on what something is; or when writing or changing a
glossary or a decision record. To only read a glossary, just read it.

## Core Rule

One idea, one word, everywhere: in talk, in code, in tests and in documents. Settle a word
when it causes doubt, and write it down at that moment, not at the end.

## Workflow

1. **Find what exists.** Look for `GLOSSARY.md` or `CONTEXT.md`, a map such as
   `GLOSSARY-MAP.md` or `CONTEXT-MAP.md` when there are several areas, and decision
   records, usually in `docs/adr/`. Keep the names and format the project already uses.
   Start a file only when there is something to put in it: `GLOSSARY.md` in the root.
2. **Compare the words with the glossary and the code.** Say where they disagree, with the
   place: "The glossary says a cancelled order can be reopened. `orders.py:88` deletes it.
   Which is right?"
3. **Sharpen vague words.** Offer one exact word and say what it leaves out. If "account"
   could mean the customer or the login, those are two entries.
4. **Try it on a hard case.** Make up a concrete situation at the edge: "Half the order has
   shipped and the customer cancels. What is it now?" A definition that cannot answer is
   not finished.
5. **Write the entry,** then use the word in the code you are changing. Rename the rest
   only if that was asked for.
6. **Record a decision only if all three hold:** it is hard to undo, a later reader would
   wonder why, and there was a real alternative.

If the user is there, ask about meaning and give a recommendation; look facts up yourself.
In unattended work, settle what the code and documents make clear, and record the rest as
an open question with a recommendation.

## Formats

A glossary entry says what something is, in one or two sentences, and which words to avoid:

```markdown
**Order**: A customer's request for goods, from checkout until everything in it has been
delivered or cancelled.
_Avoid_: purchase, transaction
```

Only words with a special meaning in this project belong there. Leave out general
programming words, how things are built, plans and tasks.

A decision record is one numbered file, such as `docs/adr/0007-one-writer.md`:

```markdown
# One process writes the state

Two writers lost updates under load, so only the supervisor writes. We tried file locks
first and dropped them, because a crashed holder blocked everyone.
```

A paragraph is enough. Add rejected options or consequences when a reader would need them.
When a decision changes, follow the project's habit: mark the old record as replaced by
the new one, or remove it and say in the new one what was dropped and why.

## Caveats

- Agents read these files often, so every line costs. Remove entries nobody needs.
- A glossary does not prove what the code does. When they differ, find out which is wrong
  before changing either.

## Completion Criteria

Each doubtful word has one meaning, written where the project keeps them, and the code
that was touched uses it. Each new decision record passes all three tests.
