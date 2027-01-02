# Driving Panes Through tmux

Read this when you change the engine, debug a run by hand, or need to drive an
agent pane outside a run. Inside a run, use the `orch` command: it already does
all of this, and costs far fewer tokens than doing it yourself.

## Let scripts do the watching

Models decide; plain code watches, waits, types and records.

| Need | Command | Instead of |
| --- | --- | --- |
| Map of panes, tasks and usage | `orch board` | `tmux list-panes` and reading each pane |
| A result | wait to be woken, then `orch show T3` | polling, or reading a pane's scrollback |
| A look at one worker | `orch look T3` | `tmux capture-pane` |
| A message | `orch say T3 "..."` | `tmux send-keys` |
| Steering now, or a slash command | `orch say T3 "..." --now` | `tmux send-keys` |
| A worker asking to trust a folder of this run's project | `orch trust T3` | choosing the option by hand |
| A menu, or stopping a turn | `orch keys T3 Escape --expect "..."` | `tmux send-keys` |
| State after a reset | `orch brief` | rereading reports |

Rules that keep an orch cheap:

- End the turn after queueing. An idle orch costs nothing, and mail wakes it.
- Read the report before the diff, and the diff before the files.
- Look at a screen only when a worker is reported stuck.
- Put long text in files and pass the path. Never paste a report into a brief.

## Layout

One tmux session per run, named `orch-<run>`:

| Window | Holds |
| --- | --- |
| `board` | The supervisor process, printing the board |
| `orch` | The current orch, plus its successor during a rotation |
| `workers` | One pane per running task; `workers+` when the first is full |

Address panes by id (`%7`). Ids never change, while indexes shift when a pane
closes. `CORTEX_ORCH_TMUX_SOCKET` selects another tmux server, which the tests
use so they never touch the user's own.

## The tmux calls that matter

```bash
tmux list-panes -s -t "=orch-NAME" -F '#{pane_id} #{pane_dead} #{@orch_label}'
tmux capture-pane -p -t %7                     # what is on screen; add -e for colours
tmux capture-pane -p -S -200 -t %7             # with 200 lines of scrollback
tmux split-window -d -t WINDOW -c DIR -P -F '#{pane_id}' "COMMAND"
tmux set-option -w -t %7 remain-on-exit on     # keep a dead pane's last screen
tmux select-layout -t %7 tiled                 # make room before the next split
tmux kill-pane -t %7
```

`=` before a session name forces an exact match. Without it, tmux accepts a
prefix and may pick another run.

## Typing into an agent pane

1. Capture the screen with `-e`.
2. Find the prompt box: `❯` under a rule line for Claude Code, `›` for Codex.
   If there is none, a dialog is open. **Do not type text.** See the next section.
3. If the box holds text that is not dim, a person is typing. Stop. Dim text is
   only a placeholder.
4. Send the text literally, wait briefly, then send Enter separately:

```bash
tmux send-keys -t %7 -l "one line of text"
sleep 0.2
tmux send-keys -t %7 Enter
```

Send one line only, because a newline submits early. Without `-l`, words such
as `Enter` are read as key names. An Enter that follows long text too quickly is
taken as part of a paste and does not submit, so capture the pane again and
press Enter once more if the text is still in the prompt box. This happened on a
real Codex pane.

A keystroke is not a delivery receipt. The engine saves each message first,
types only a short bell, and rings again until the pane has read it.

## Answering a dialog

| Dialog | Who answers |
| --- | --- |
| Trust this folder: in the run's project, a worktree of it, or given with `--trust` | The orch, with `orch trust` |
| Trust any other folder, or a repository that appeared after the run started | The user |
| Permission to run or change something | The user |
| A menu the orch opened, such as `/model` | The orch, with `orch keys` |

If the folder or what it brings changed after the orch was told, nothing is pressed and it is asked again. The folder
the run started in, or one given with `--trust`, stays the orch's to answer even if a repository is first made in it
later.

By hand: capture, find the pointer (`❯` or `›`), send `Up` or `Down`, capture
again to see that it moved, and only then send `Enter`. Claude Code's trust
question starts on "No, exit", so a bare `Enter` closes the pane.

## Starting each CLI

Set the model and effort at launch, so nothing has to be typed later:

| | Claude Code | Codex |
| --- | --- | --- |
| Model | `--model opus` | `--model gpt-6.3-astra` |
| Effort | `--effort high` | `-c 'model_reasoning_effort="high"'` |
| Resume | `--resume SESSION "prompt"` | `resume ... SESSION "prompt"` |
| Turn ended | `Stop` hook | `notify` program |
| Turn failed | `StopFailure` hook | No signal: the screen stops showing `esc to interrupt` |
| Mail | Handed over by the prompt and `Stop` hooks | A bell once idle, then the agent runs `orch inbox` |
| Context and usage | Status line JSON | `token_count` lines in the session file |
| Compaction | `SessionStart` hook with `compact` | A sudden drop in tokens |

Codex refuses `--add-dir` together with `resume`. Give a resumed session the
folder with `-c 'sandbox_workspace_write.writable_roots=["DIR"]'` instead.

Clear variables such as `CLAUDECODE` and `CODEX_THREAD_ID` before launching, or
the new pane may think it is a child of the session that started it.

## Signs of trouble

| Seen | Meaning |
| --- | --- |
| `attention` on the board | A dialog. See "Answering a dialog" |
| `stalled` | A turn was cut off. It is continued by itself, after a reset if a limit caused it |
| `starting` for over a minute | Look at its screen. Trust questions are reported within seconds |
| `holding back` | Usage or memory is limiting new workers. Do not work around it |
