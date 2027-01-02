# Decisions

What was settled and why, so nobody has to work it out again. How to use things is
in the [README](../README.md) and the skills; Git has the history.

## Principles

- **The repository and local scripts are the source of truth.** Hosted CI, git
  hooks, editor integrations and native skill folders are adapters, never required.
- **Core validation and the fallback installer use the standard library only.**
  Third-party packages are for the `cortex` command, declared in `pyproject.toml`.
- **Codex and Claude are the minimum targets; Linux and Windows are first-class**
  for the vault. Vault source stays vendor-neutral: model and runtime details live
  in adapters and config.
- **One easy command.** The safe, complete action needs no flags. Guided commands
  are for people; flags are the contract for scripts.
- **Human expertise and agent learning are different signals** and are recorded as
  such. Review status is separate from skill maturity.
- **A skill earns its context.** General advice a good model already knows stays
  out. A large third-party format is adapted into Cortex form, not copied in.
  A skill that makes work conform to the owner's taste stays, shortened. Judge it
  by reading it: use counts from one machine miss most of the use.

## Panoptes

- **tmux is the transport, disk is the truth.** Reports, messages and state go to
  disk first. A tmux message only says "look".
- **Models decide, code does the rest.** Watching, waiting, typing, testing and
  recording are plain code, so an idle lead spends nothing. A supervisor decides
  when a pane starts, so fan-out never depends on a model remembering a limit.
- **Fan-out follows real usage, memory and machine pressure**, read from the
  provider's status line, the tightest memory limit (a container's can be far
  below `/proc/meminfo`) and kernel pressure, not load average.
- **Thinking models** (Opus, Astra, Fable if turned on) lead, plan, check and
  judge. **Doing models** (Sonnet, Sol, Haiku) do ordinary work. Six workers is a
  ceiling, not a target.
- **Judges come from both vendors.** A split the lead cannot settle cheaply with
  new evidence goes to the user.
- **Decide, record, go on.** Only what cannot be undone, leaves the machine, costs
  money, changes the goal, needs access or is taste goes to the user.
- **Claims, not locks.** A claim ends with the task's state, never by a timer or
  by a worker remembering.
- **One owner for every next move, and one lead**, changed in one step. The old
  lead stays until the new one has finished a turn.
- **`/stop` always asks for a verified tap.** Another agent can edit a waiting
  message into `/stop` while T3 still lists the user as its sender.
- **T3's stored record identifies the speaker.** A prompt tells the thread to
  look for messages. The record supplies the sender and the words. An edit in
  the first seconds of waiting can still slip through. A program with a shell
  under the same account can still impersonate the user.
- **Rotate before compacting.** Compaction is the fallback for a pinned lead.
- **Close finished panes at once.** A reopened session still reads from cache for
  most of an hour, so an idle pane only holds memory.
- **Nothing about a job goes in the project.** Run state lives in
  `~/.local/state/cortex/orch/`. Every push to `main` publishes a public
  snapshot, so nothing private may be in the tree.

## What the agent CLIs do

Measured on Claude Code 2.1 and Codex 0.180. Check again after a major update.

- Claude's `context_window.used_percentage` is relative to the compact window, not
  the model window. The status line carries the 5-hour and 7-day usage.
- A Stop hook returning `decision: block` delivers text to a busy pane at the end
  of its turn, without keystrokes. Hooks from `--settings` run beside the user's.
- An untrusted folder opens a dialog that starts on "No, exit". So does
  `--add-dir`; scoped permission rules do not. A worktree inherits its
  repository's trust.
- Codex can take a quick Enter as part of a paste, so typing is confirmed.
  `codex resume` refuses `--add-dir`. Codex sends turn notices for side threads.
- A made-up screen in a test proves little: a real trust dialog was worded unlike
  every fixture.

## Lessons from building it

- A cleaner that works by pattern gained leaks from the exceptions that kept code
  readable. Compare old and new on the same secrets.
- A new measure needs its own review: the counting once found a zero that was a
  failed read.
- A total merged by taking the larger of old and new loses spend. Keep what each
  source gave and add up.
- Words looked for anywhere in what the user typed find "allow" inside "don't
  allow". What a tool relays for the user cannot prove what the user typed.
- After a change to a message or a routing rule, run every test file that quotes
  or relies on it.
- A refusal can be tested with no sensitive text, by pointing the real CLI at a
  local stand-in that sends the documented reply.
