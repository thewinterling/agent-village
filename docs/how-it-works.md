# How it works

```
agent  ->  hooks/village-emit.sh   ->  ~/.agent-village/spool/*.json
           hooks/opencode (plugin)               |
                                      villaged (tail + reduce)
                                         |               |
                                     WebSocket        HTTP API
                                         |               |
                                 village and list    agent-top
```

The daemon's core is a pure reducer, `(World, VillageEvent) -> World`, plus a `tick(World, now)` for what
changes with time. Neither has side effects, so the state machine can be tested without a running agent, a
socket or a clock.

On start the daemon reads every saved Claude and opencode session and the last 12 hours of Cursor agents, so
the village is full before any hook has fired. That takes a few seconds. `--backfill-hours` limits how far
back it looks, and 0 turns it off. Sessions that never got a prompt and have no process left are not listed.

## The hooks

Live state comes from hooks, not from the transcripts. A transcript cannot say whether a session is finished or
waiting for you: both look like a file that stopped growing.

`village-install-hooks` merges into `~/.claude/settings.json` and `~/.cursor/hooks.json`, keeps what is there,
and copies both to `~/.agent-village/config-backups/` first. For opencode it links `hooks/opencode` into
`~/.config/opencode/plugins/` and changes no file of yours. `--skip-claude`, `--skip-cursor` and
`--skip-opencode` leave one out.

**They only observe.** Cursor's `beforeShellExecution`, `beforeMCPExecution`, `beforeReadFile`,
`beforeTabFileRead`, `subagentStart` and `preToolUse` are *permission* hooks: a hook on those can block a tool
call, or silently approve one. The village registers on none of them, and `hookinstall.py` raises if anyone adds
one to the list.

`village-emit.sh` runs inside the agent's loop, so it is deliberately dull. It always exits 0, always prints
`{"continue": true}`, and writes one file per event under a temporary name before it moves it into place, so
the daemon never reads half an event. If the disk is full it drops the event rather than disturb the agent.

**opencode** has a plugin that writes the same files, and one small file per terminal that says which session it
shows. Its saved sessions are read from opencode's own database, which is never written to. Why it is done this
way is in [ADR 2](adr/0002-read-opencode-through-a-plugin-and-its-database.md).

**Cursor cannot say that it waits.** It has no event for a permission prompt, and every hook that would reveal one
is a permission hook. So `waiting` is a guess there, after 45 seconds of silence in the middle of a turn. The
views show that: a reported wait gets a `!`, a guess gets a `?`.

## What a terminal shows

For a session in tmux it is read straight off the pane (`tmux capture-pane`, the last 3000 lines, with colours).
Everything else - Cursor agents, sessions outside tmux, closed ones - is rebuilt from what was saved, in Claude
Code's layout: `❯` prompts, `●` replies and tool calls, `⎿` results cut to three lines.

While a chat is open in `agent-top` and nobody looks at its own tmux window, that window is resized to fit. It
gets its size back when you leave. A background session has no pane, so `agent-top` opens a hidden one with
`claude attach` for as long as its chat is open.

`←` at an empty prompt is held back because Claude would move the session to the background, and `ctrl-z` because
it would leave a shell in front that runs whatever is typed next.

## Prompting, stopping, dismissing

**A prompt** is typed into the agent's tmux pane. It is refused while the agent waits: typing `1` at a permission
prompt approves it.

**Stop** sends the agent's process a `SIGINT`, the same as pressing Ctrl-C, so the transcript is saved. An
opencode turn runs in its server, so that is asked to end it first, along with those of its subagents. Right
before the signal, the daemon reads `/proc/<pid>/comm` and refuses unless it says `claude` or `opencode`: pids
get reused, and an old one could be anything by then. A Cursor agent's pid is the whole editor and a subagent's
is its parent's, so neither can be stopped.

**Dismiss** touches nothing outside the village, and lasts across restarts of the daemon. An agent that is still
working comes back with its next event, and a finished one when you prompt or resume it. A session that you move to
the background goes on under a new id, and the old one leaves by itself.

In the browser both need two clicks: the first arms the button, the second acts.

### Why the write endpoints are locked down

Listening on loopback keeps the daemon off the network. It does nothing about the browser on this machine: any
page you visit can send a POST to `127.0.0.1:8847` without you noticing. So every endpoint that changes something
sits behind three independent checks.

| Check         | Stops                                                                                             |
| ------------- | ------------------------------------------------------------------------------------------------- |
| Control token | Everything. A script on another site can call `/api/session` but cannot read the reply.           |
| `Host`        | DNS rebinding, where an attacker's name resolves to 127.0.0.1 but the browser sends their hostname. |
| JSON only     | Simple requests. `application/json` forces a CORS preflight, which this app answers for nobody.    |

The token is made fresh when the daemon starts and is never written to disk.

## Names

A session goes by the name its program gave it. A name you give it in the village comes before that, until you
rename it in Claude Code or opencode. `alt+r` in `agent-top` does both. For Claude it types `/rename` into the
session's terminal, but only while Claude is idle and its prompt is empty. Otherwise the name changes in the
village alone, and a note says so. Renaming in the browser only changes it in the village.

About a third of Claude sessions never get a name. While one of those is active, the daemon asks Haiku for a title
of 3 to 6 words from its latest five prompts whenever a new one arrives, at most once every half hour per session.
The call goes through the `claude` command in print mode, with hooks, tools and settings files off and nothing
saved, so it never shows up as an agent of its own. The name is that title, or else the plan being followed, with
the branch after it unless it is `main` or another default branch. Without the `claude` command on the `PATH`
nothing is asked. opencode names its sessions itself, and their prompts never go to Haiku.

## Where to find what

| Path                              | What                                                                   |
| --------------------------------- | ---------------------------------------------------------------------- |
| `hooks/village-emit.sh`           | The only code that runs inside a Claude or Cursor agent's loop.        |
| `hooks/opencode/`                 | The plugin that does its job in opencode, and says which terminal shows which session. |
| `src/agent_village/adapters.py`   | Claude, opencode and Cursor payloads to one common event.              |
| `src/agent_village/reducer.py`    | The state machine. Pure.                                               |
| `src/agent_village/transcript.py` | Saved Claude and Cursor sessions: titles, tokens, MR links, and the chat. |
| `src/agent_village/opencode.py`   | The same for opencode, from its database.                              |
| `src/agent_village/screen.py`     | Terminal output as styled text, in the shape all views draw.           |
| `src/agent_village/daemon.py`     | Reads the spool, notices dead processes, holds the world.              |
| `src/agent_village/titling.py`    | Session titles from Haiku, off the poll loop.                          |
| `src/agent_village/control.py`    | Stop, dismiss, prompt and pane capture, and the checks on write requests. |
| `src/agent_village/server.py`     | FastAPI, the WebSocket, and the `/table` debug view.                   |
| `src/agent_village/top.py`        | `agent-top`. A client of the daemon's API.                             |
| `src/agent_village/terminal.py`   | An agent's own tmux pane: what it shows, and keys for it.              |
| `web/src/zones.ts`                | The places in the village and who stands where. No three.js, so testable. |

## Tests

CI runs both test suites, the web build, the pre-commit hooks and commitlint.

The places in the village are tested twice: for distance in the world and for distance on the *screen*. Under an
isometric camera, two figures offset by `(+d, +d)` land on the same pixel however far apart they are, so distance
in the world alone would pass a layout that looks like one figure.
