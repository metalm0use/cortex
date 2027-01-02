# Release notes

## Unreleased

- New skill `fresh`: carries a long chat on in a new one with a short note, on an everyday
  model. In T3 Code it opens the new thread itself; elsewhere you paste the note.
- Starting Panoptes from T3 Code in a folder that Claude or Codex does not trust yet now
  brings a card. One tap trusts that folder and starts the run; no terminal needed.
- A lead that takes over later no longer gets stuck when the folder became a Git repository
  during the run. It goes on by itself if nothing in the folder can run, else one tap does it.
- A finished run keeps its lead for 15 minutes, so a follow-up goes to the same chat instead
  of a new one that reads itself in. It closes sooner when memory is short.
- A Panoptes thread in T3 Code offers your Cortex skills after `/` or `$`, anywhere in a
  message. The lead gets every skill you pick.
- A key or password you give a Panoptes run now stays in a private file. Its log and the
  briefs for workers only say where the file is.
- `/status` in T3 Code says what the lead is doing now and for how long. A message sent
  during a long command says that the lead reads it when the command ends.
- T3 Code shows the model and effort of each Panoptes lead and worker: in the worker's name,
  in the first line of the thread, and in `/status`.
- A share or count next to the word "tokens" in a table is no longer hidden as if it were
  a secret when Panoptes shows it in T3 Code.
- Messages and answers reach a Panoptes lead at once again. An offer that Claude Code shows by
  itself kept them out, and the lead was replaced for it.
- What you allow on a card stays on the board until it is done, and you hear when it is blocked.
- A card can show one exact command. Your tap then lets Panoptes run it, once, also where the
  agent's own safety check would stop it.
- A question about closing or removing something says who uses it now.
- More forms of typed keys are kept out of a run's log, and public fingerprints stay readable.
- `cortex orch patrol` no longer crashes when a run ends just as it is being checked.

## 0.2.0, 28 December 2026

**New: Panoptes** (`cortex orch`), long jobs that run unattended.

- A lead plans and reviews; workers on Claude Code and Codex do the work.
- Paces itself by your usage, memory and machine load. Sleeps and wakes itself.
- Answer its questions on a card in T3 Code, or in plain words in your chat.
- Spending limits per model, only when you set them. Not a hard cap: running
  workers go on past them.

**Changed**

- Start and steer a Panoptes run from one T3 Code thread: the first message is the goal,
  and what you type later reaches the lead. Use `/status` for progress,
  `/needs-me` for open questions and `/stop` to ask to stop the run.
- A lead asks its last question, such as "commit and push?", on a card before the run
  finishes. The run waits for the answer, and the result is shown once.
- Everyday use is `cortex ok` and `cortex install`, with no flags.
- New skills: catch-up, domain-modeling, improve-codebase-architecture.
- frontend-slides is 2 MB instead of 74 MB.
- The Docker skill is cut to the house conventions.

**Removed**

- Redis, Postgres, SQL and Python skills: general advice models know.
- The conflict log, the change logs and the old plans. See `docs/DECISIONS.md`.

**Known limits**

- In a typed answer, only the opening yes or choice is sure to count: "yes, but
  only the old ones" can allow all of them. Cards in T3 do not have this gap.
- After a T3 restart, an old card holds back new ones until tapped or dismissed.
- In an open run, Claude's and Codex's own permission and trust prompts have no card.
  Answer them in the run's panes: `cortex orch attach`.
- Not tried: a run sharing one account with several others.
