# Patrol and Handover

Read this to understand what the scripts do by themselves, to read their records,
or to change either. Scripts watch and act on facts; models only judge.

## Two patrols, one actor

| Patrol | Runs | May do |
| --- | --- | --- |
| Inside each run | Every minute, in the supervisor | Interrupt, restart or replace panes |
| Around all runs | Every minute, in one background process, or from cron | Bring back a dead or hung supervisor, or a lost tmux session. Never touches panes |

Only the supervisor and `orch ack` change who leads. Two processes that both could
would be the same problem as two orchs.

`cortex orch patrol` does the outer check once. The background process ends when no
run is open and does not survive a restart of the machine. Where cron exists, this
line covers that too:

```text
* * * * * $HOME/.local/bin/cortex orch patrol >/dev/null 2>&1
```

## What counts as stuck

Two patrols in a row must agree. Silence is measured from the session file, not
from what a pane says about itself. In about 16,000 gaps measured inside real
turns, all but one were under 150 seconds.

| Pane | Sign | What happens |
| --- | --- | --- |
| Any | Busy, silent 10 minutes, no tool running | `Escape` and told to go on; 5 more silent minutes: restarted |
| Worker | Busy with a tool running | Left to its deadline |
| Lead | One tool call silent for 15 minutes | As above |
| Lead | Idle, but a message unread for 10 minutes | Replaced |
| Lead | At a permission prompt for 15 minutes, nobody watching | Replaced; the prompt stays unanswered |
| Any | An unexpected dialog | The user is asked |

A pane is left alone while somebody is typing in it.

## Not crushing the machine

The kernel reports how much of the last minute work stood waiting for the
processor, the disk and memory. Load alone misleads: on 2026-12-24 a load of 17 on
four cores looked like a busy processor, but it was the disk (70% waiting, against
17% for the processor).

| State | Any of | What happens |
| --- | --- | --- |
| tight | processor 40%, disk 40%, memory 10% | No new workers beyond two |
| strained, for a minute | processor 75%, disk 65%, memory 25% | The orch gets a ranked list and decides what to park |
| danger | Free memory under a third of the reserve, or something was killed | The orch is asked; a minute later the first lane is parked for it |
| brake | For two seconds: free memory under half the reserve, or everything stood waiting for memory 40% of the time | The largest program a worker started is stopped, never an agent |

The first three are in `pressure` and `memory` in `assets/pools.json`. They are first guesses from one
machine. Easing off takes a clear drop, so the state does not flap. Workers run at
low priority, so the orch, the supervisor and the user's shell stay quick.

### The brake

On 2026-12-25 a headless browser and a test server froze a 4 GB machine without swap
within half a minute, between two patrols. The brake (`scripts/guard.py`) looks every
second in a thread of its own and starts no program to do it. It asks a program to
stop, kills it after two seconds, then waits five before the next one. Agents,
supervisors, `tmux` and whatever stands between them and their pane are never stopped.

Each pane adopts what its agent leaves behind, so a server or browser that detached
itself still has an owner, also after the pane closes. Which process is a pane is
proven by the number and start time its launcher wrote down, never by a name.

What it cannot do:

- Without Linux's `/proc` it does nothing.
- What a container service or another program runs on a worker's behalf is not seen,
  nor a program that detached itself within seconds of its pane closing.
- When something outside the run takes the memory, it can only say so.

Claude workers cannot start a known heavy program without `orch room`. The list and the
ways of starting that it recognises are in `scripts/room.py`; an unusual spelling gets
past it. Codex has no such check, so there it is an instruction. The brake is behind
both. Memory set aside counts for every run on the machine, and ends with its time, the
task or the pane.

### Were we too hard on the machine?

`cortex orch load` answers from the record: the low point, who had the memory, what the
brake stopped, silences while a run was open, and a table by hour. `--hours 48` looks
further back. The lines are in `patrol/load/` in each run: one every ten seconds, every
second when memory is short, kept for 7 days. They hold program names, never arguments.

## After the machine restarts

Put this in the machine's own start-up script, after `tmux` is there:

```text
$HOME/.local/bin/cortex orch boot
```

It starts the outer patrol if any run was open, and that brings the run back. A run
that is cut off again within an hour is stopped for good and asks the user, in case it
was the cause. Without such a line or the cron line above, nothing resumes until
somebody runs `cortex orch resume`.

## Kept worktrees

Merging keeps the worktree and its branch. They are removed
`keep_worktrees_days` (14) after the run finished, counted from its latest
finish, or from the merge if that came later. This looks at finished runs, so it
happens outside a run's own patrol: whenever a run starts, and in the
machine-wide patrol (`cortex orch patrol`, safe for cron).

- Only what a merge recorded is removed. Runs from older versions are not touched.
- A worktree stays if its files, staged changes, commit or branch differ from
  what was merged, if it holds ignored or left-out files (Python caches aside),
  or if it cannot be checked. Git is never forced, and a branch goes only if the
  checkout still holds its work.
- You are told once. `README.md` in the run folder and `orch files` say where it
  is and why, and it is looked at again a day later.

## Parking

1. The worker is asked to stop at a safe point, stop what it started, and write
   `handoff.md`. It has five minutes; after that its pane closes anyway.
2. The session id, files and worktree stay. Nothing is committed or undone.
3. Every parked task has a way back: a time, another task, or room. Room is given
   one lane a patrol after two calm ones, soonest cache expiry first.
4. A recent or small session is reopened. A large old one starts fresh from the
   handoff. Without a handoff the session is always reopened.

## Nothing forgotten

Each patrol also looks for work with nobody behind it: running tasks whose pane is
gone (queued again), parked tasks nothing will wake (the orch is asked), panes that
belong to no work (closed), and processes left by a closed worker (the orch is told
their numbers; they may be a server the goal needs, so they are not killed).
It keeps the windows tidy: the orch window holds the lead and, during a handover, its
successor. Anything else is moved to where it belongs, and a pane the engine did not
open goes to a window called `other`, never closed.
It also tells the orch when a claim has kept another task waiting for 45 minutes.
Claims have no timer: taking one from a live worker costs more than waiting.

## Handover

| Step | Lead | On disk |
| --- | --- | --- |
| `orch rotate` | old | `rotation`, and the new orch's name before its pane opens |
| `orch ack` | new, in one transaction | `orch`, `term` + 1, `proving` |
| `orch retire`, then a turn that ends well | new | `proving` cleared, old pane closed |

If the new lead fails while `proving` is set, the old one leads again, unless its
own context or usage is spent. A message counts as handled when the lead that read
it finishes that turn; otherwise the next lead gets it again. `orch brief` repeats
recent user messages since the last handoff, or from the start if there is none.

## Files

```text
~/.local/state/cortex/orch/<run>/patrol/
  README.md  now.json  YYYY-MM-DD.jsonl (7 days)  hangs/ (last 20)
~/.local/state/cortex/patrol/
  README.md  now.json  patrol.lock
```

Agents should not read the JSONL. The board shows the last thing the patrol did.
