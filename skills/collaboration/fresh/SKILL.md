---
schema_version: 1
tags:
  - "collaboration"
  - "continuity"
  - "handoff"
topics:
  - "long chat cost"
  - "context rereading"
  - "fresh thread"
  - "T3 Code thread"
status: seed
created: 2026-12-30
updated: 2026-12-30
sources:
  - "2026-12-30: measured one long chat of 1,034 calls; about 72% of its cost was re-reading its own history"
source_count: 1
aliases:
  - "fresh"
  - "start fresh"
  - "fresh thread"
argument_hint: What should the new thread do next? Name a model to use another one.
skill_id: collaboration/fresh
summary: "Carry a long chat on in a new one: a short note, an everyday model, none of the old history."
model_role: reference
depends_on: []
related:
  - collaboration/handoff
  - harness/panoptes
---

# Fresh

<!-- learned: 2026-12 | project: cortex-harness | model: thinking-model -->

Every call of a chat re-reads the whole chat. This skill moves the work to a new
chat that starts with a short note instead. In T3 Code it opens the new thread itself,
and being asked for it is the go-ahead to start that one thread. Anywhere else the
user pastes the note.

For a handoff file that stays in the project, use `collaboration/handoff`.

## Steps

1. **Come to a clean stop.** Finish or stop what this chat has running. Do not commit
   just for this: say in the note what is uncommitted.
2. **Check what is true now.** Take branch, last commit, changed files and
   unpushed commits from the repository, not from memory. Mark what you did not check as "not checked".
3. **Write the note** in the shape below, under 300 words. Use no pictures; put what they
   showed in words. Point to files instead of copying them. What the user told you
   to do next goes under Goal.
4. **Leave out secrets:** passwords, tokens, keys, cookies, private links. Say where
   the secret is kept, never what it is.
5. **Pick the model.** One the user names wins. Otherwise use the everyday model of the
   vendor this chat runs on. Switch vendor only if this one hit a usage limit or the
   user said so.
   Use the strong model only when the next step is a fault without a known cause or
   a design.
6. **Start the thread** with the command below, or hand over the note ("Without T3 Code").
7. **Tell the user** its title and model in one line, and that this chat can be closed.
   Do no more of the work here, or two chats change the same files.

If the next step is a bounded job that needs no back-and-forth, say so and offer
`harness/panoptes` instead of a new chat.

## The note

```text
Goal: what the user wants next, and how we know it works
State: what runs now and where; branch, last commit, uncommitted files, unpushed commits
Decided: choices and why, so they are not reopened
Open: the fault or question, with the one log line that matters
Tried: what did not work
Rules: what not to touch, and when to ask the user
```

Leave out a line that has nothing to say. Under Rules, copy limits the user set
as they said them. A permission given in this chat does not carry over: write "ask
again before" pushing, deleting or spending.

End the note with: "Read this, check State against the machine, then say in two lines
where we are and carry on with Goal."

## The command

Run it in the project folder. The quoted `'NOTE'` keeps the shell from changing the text.

```bash
t3 thread start --provider PROVIDER --model MODEL --title "Short subject" . - <<'NOTE'
Goal: ...
NOTE
```

| Vendor | `PROVIDER` | Everyday `MODEL` |
| --- | --- | --- |
| Claude | `claudeAgent` | `sonnet` |
| Codex | `codex` | the `model` of the `sol` pool in `assets/pools.json` of `harness/panoptes` |

Leave the effort at its default. The command prints the new thread's id. If it fails or
prints none, run `t3 thread list` in the project folder before trying again, or there
may be two.

## Without T3 Code

When there is no `t3` command, it cannot reach T3 Code, or the user is in a plain
terminal: give the note in one code block and name the model to pick. The user clears the
chat (`/clear` in Claude Code, `/new` in Codex) or opens a new one, and pastes it.

## When to suggest it

Offer it once, in one line, and never start it unasked:

- the subject changes and the chat holds more than about 100,000 tokens
- the user comes back after 2 hours or more, when the provider has likely
  forgotten the chat and charges it in full again
- the chat is close to being compacted, since a compacted chat still starts large
