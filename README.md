# Agent Village

A Sims-style overview of every Claude Code, opencode and Cursor agent running on this machine.

Each agent is an avatar in an isometric 3D village. Where it stands tells you what it is doing:

| Zone       | State                 | Meaning                                              |
| ---------- | --------------------- | ---------------------------------------------------- |
| Workshop   | `thinking`, `working` | Busy. Nothing needed from you.                       |
| Park bench | `waiting`             | **Needs your answer** - a permission prompt or question. |
| Infirmary  | `failed`              | The turn ended in an error. Stays until you read it. |
| Library    | `compacting`          | Compacting its context.                              |
| Cafe       | `done`                | Finished its turn.                                   |
| Hotel      | `sleeping`            | Closed, or a Cursor agent done for an hour. Newest 24. |
| Front door | `spawning`, `gone`    | Arriving or leaving.                                 |

Every view sorts agents into the same groups: **Needs you** (waiting, or finished or failed and
still unread), **Working**, **Idle** and **Sleeping**. The last active one is on top of its group.
Opening an agent in any view marks it read in all of them. Subagents are folded into their parent.

A Claude or opencode session stays for as long as its program keeps it saved. Closing it only puts it
to sleep, and `agent-top` can resume it.

Hover an avatar for a summary card; click for the full drawer (the agent's terminal, recent
tools, token spend, and the command that resumes it, ready to copy).

The terminal is exactly what the agent printed: for a session running in tmux it is read
straight off the pane (`tmux capture-pane`, last 3000 lines, colours kept). Everything else -
Cursor agents, sessions outside tmux, closed ones - is rebuilt from what was saved, in Claude
Code's layout: `❯` prompts, `●` replies and tool calls, `⎿` results cut to three lines.

## Running it

```bash
uv sync                       # or: python -m venv .venv && .venv/bin/pip install -e '.[dev]'
cd web && npm install && npm run build && cd ..
.venv/bin/villaged            # http://127.0.0.1:8847
```

`villaged` binds to loopback and should stay that way: the event stream carries prompt text and
file paths out of your work repos.

On start it backfills every saved Claude and opencode session and the last 12 hours of Cursor agents, so the village is populated before any hook has fired. That takes a few seconds.
`--backfill-hours` limits how far back it looks, and 0 turns it off.

### From the terminal

`agent-top` is the same village as a btop-style list, for when a browser is one window too
many. It talks to the running daemon, so it shows the same names and terminal and offers the same
actions:

```bash
.venv/bin/agent-top           # --url if villaged is not on 127.0.0.1:8847
```

`alt` is the prefix for everything `agent-top` does itself, in the list and in a chat alike:

| Key                | What                                                                            |
| ------------------ | ------------------------------------------------------------------------------- |
| `alt+↑↓`           | Pick the agent. In a chat, go straight to the next one's.                       |
| `alt+a`            | Open the next agent that needs you.                                             |
| `alt+/`            | Find any session by name, repo or account, closed and dismissed ones included.  |
| `alt+→`, `alt+←`   | Open the chat, go back to the list.                                             |
| `alt+n`            | New session, of the same kind as the selected one. Asks for a folder, `tab`     |
|                    | completes it, `↑↓` go through recent ones. Opens the chat.                      |
|                    | `alt+→` on one of the list's last rows does the same for Claude or opencode.    |
| `alt+r`            | Rename, in opencode too, and in Claude Code when it is idle.                    |
| `alt+s`, `alt+d`   | Stop, dismiss. Both ask first, and only `y` goes ahead.                         |
| `alt+z`, `alt+e`   | Show all sleeping sessions, the selected agent's subagents.                     |
| `alt+m`            | Mute the bell.                                                                  |
| `alt+u`            | Show or hide the token usage chart, hidden by default.                          |
| `alt+q`            | Quit.                                                                           |

The chat of a session in tmux is its own terminal, live: you type into the agent's own prompt,
and every key without `alt` works as it does there, from `shift+tab` and `/` menus to permission
dialogs and pastes. That includes `esc` and `ctrl-c`, which interrupt it. There are three
exceptions: `←` at an empty prompt does nothing, where Claude would move the session to the
background. `PgUp`/`PgDn` scroll, until you type something. `ctrl-z` is ignored, since it would
leave a shell in front that runs whatever is typed next. Other `alt` keys go to the agent as well.

A session that runs in the background (`claude --bg`, or `←` in Claude) works the same. It has no pane,
so `agent-top` opens a hidden one with `claude attach` for as long as its chat is open. `alt+s` leaves
it alone: its process is a service shared by all background sessions. `claude stop <id>` stops it.

An open chat has the window to itself. In a window of 140 columns or more the details are next to
the list instead of under it, and faded while you are in the list. While a session is open and you
are not looking at its own window, that window is resized to fit, so the agent draws for the size you
see. It gets its size back when you leave.

The terminal bell rings once when an agent starts needing you. If its chat is open, it only rings
once you have pressed no key for a minute. The name of `agent-top`'s tmux window says how many do.

Opening a closed session shows its chat, and `enter` resumes it in the folder it was started in, in a
tmux window of its own. The list shows as many of them as fit, newest first.

Other sessions are read only, with the reason in the title. `↑↓`, `PgUp`/`PgDn` and `Home`/`End`
scroll them.

A new session runs in a tmux window of its own, which closes when the agent exits. Sessions that never
got a prompt and have no process left are not listed. A narrow window drops the less important
columns to keep the names readable.

### Keeping it up

A village that dies with the shell you started it from is not much of a village. Run it under
systemd so it comes back after a crash or a reboot:

```bash
mkdir -p ~/.config/systemd/user
cp scripts/agent-village.service ~/.config/systemd/user/
systemctl --user enable --now agent-village
systemctl --user status agent-village
```

Events are never lost while it is down: `village-emit.sh` writes to the spool directory whether
or not anything is listening, and the daemon drains whatever accumulated when it next starts.

## Wiring up the hooks

Live state comes from agent hooks, not from tailing transcripts. A transcript cannot tell you
whether a session is finished or waiting for you - both look like a file that stopped growing.

```bash
.venv/bin/village-install-hooks --dry-run   # print the merged config, change nothing
.venv/bin/village-install-hooks             # merge in, after backing both files up
.venv/bin/village-install-hooks --uninstall # remove just the village entries
```

The installer merges into `~/.claude/settings.json` and `~/.cursor/hooks.json`, keeping whatever
is already there, and copies both files to `~/.agent-village/config-backups/` first. For opencode it
links `hooks/opencode` into `~/.config/opencode/plugins/` and changes no file of yours. `--skip-claude`,
`--skip-cursor` and `--skip-opencode` leave one out.

**It registers on observational events only.** Cursor's `beforeShellExecution`,
`beforeMCPExecution`, `beforeReadFile`, `beforeTabFileRead`, `subagentStart` and `preToolUse` are
*permission* hooks: a hook on those can block a tool call, or silently auto-approve one. The
village registers on none of them, and `hookinstall.py` raises if anyone adds one to the list.

Hooks apply to sessions started after the install. Restart Cursor and any running `claude` to
pick them up. For opencode, run `opencode service stop` and open it again.

### opencode

Version 2 is supported, checked with 2.7.0. All its sessions run in one background server and a
terminal is only a window onto it, which shows in three places:

- A turn goes on when you close its terminal. The session stays in **Working** until it is over.
- With several tabs in one terminal, you can type into the one it shows. The others keep working. Once
  done they have no terminal, and `enter` in `agent-top` opens one.
- **Stop** ends the turn and closes the terminal. The server and your other sessions go on.

Sessions you archive or delete in opencode leave the village. Those of `opencode mini` are shown, but
cannot be typed into, because it loads no terminal plugin.

## Prompting agents

A prompt is typed into the agent's tmux pane. It is refused while the agent is `waiting`: typing
`1` at a permission prompt approves it.

## Stopping and dismissing agents

The drawer has two buttons, and they do very different things.

**Stop** sends the agent's process a `SIGINT` - the same Ctrl-C you would type yourself, so the
transcript is flushed and the session stays resumable with the command shown just above the
button. An opencode turn runs in its server, so that is asked to end it first, along with those of
its subagents. A Cursor agent's recorded pid is the shared editor
process, so the button is greyed out there with the reason spelled out. Subagents are refused
too: they share their parent's process.

Immediately before signalling, the daemon reads `/proc/<pid>/comm` and refuses unless it says
`claude` or `opencode`. Pids get recycled, and a stale one could be anything by then.

**Dismiss** retires the avatar and touches nothing outside the village. It is the safe one, and
the only action available on a Cursor agent. The row leaves `agent-top` at once and stays away, also
when the daemon restarts. Note that it does not make an agent stop: one that is still working
reappears on its next hook event, and a finished one when you prompt it again.

A session you move to the background goes on under a new id. The old one then leaves by itself.

Both need two clicks - the first arms the button, the second acts.

### Why these endpoints are locked down

Binding to loopback keeps the daemon off the network. It does nothing about the browser already
running on this machine: any page you visit can POST to `127.0.0.1:8847` without you noticing.
A loopback server that signals processes needs its own front door, so the two write endpoints
sit behind three independent gates.

| Gate            | Stops                                                                      |
| --------------- | --------------------------------------------------------------------------- |
| Control token   | Everything. A cross-origin script can call `/api/session` but cannot read the reply. |
| `Host` check    | DNS rebinding, where an attacker's name resolves to 127.0.0.1 but the browser still sends their hostname. |
| JSON-only       | Simple requests. Requiring `application/json` forces a CORS preflight, which this app answers for nobody. |

The token is minted fresh at daemon start and never written to disk.

## How it fits together

```
agent  ->  hooks/village-emit.sh  ->  ~/.agent-village/spool/*.json
                                            |
                                     villaged (tail + reduce)
                                            |
                              WebSocket  ->  three.js village
```

In opencode a plugin (`hooks/opencode`) writes the same files. Its saved sessions are read from
opencode's own database, never written to.

`village-emit.sh` runs inside the live agent loop, so it is deliberately dull: it always exits 0,
always prints `{"continue": true}`, writes one file per event under a temp name and `mv`s it into
place so the daemon never reads a half-written event. If the disk is full or the spool is
unwritable it drops the event rather than disturbing the agent.

The daemon's core is a pure reducer, `(World, VillageEvent) -> World`, plus a `tick(World, now)`
for time-based transitions. Both are side-effect free, which is why the state machine can be
tested without a running agent, a socket, or a clock.

### Accounts

If you use more than one Claude login, each session shows which one it runs under. Name them in
`~/.agent-village/accounts.json` and restart the daemon. Without a name you see the first six
characters of the id, which is also what to look for in `organizationUuid` in the transcripts.

```json
{ "<organization uuid>": "work", "<organization uuid>": "private" }
```

### Names

A session goes by the name Claude Code gave it, exactly as it is there. A name you give it in the
village comes before that, until you `/rename` it in Claude Code. `alt+r` in `agent-top` does both:
it also types `/rename` into the session's terminal, but only while Claude is idle and its prompt is
empty. Otherwise the name changes in the village alone, and a note says so. Renaming in the browser
never reaches Claude Code. An opencode session takes its name from opencode the same way, and `alt+r`
renames it there at any time.

A third of Claude sessions never get a name. While one of those is active, the daemon asks Haiku for a
3-6 word title from its latest five prompts whenever a new one arrives, at most once every half
hour per session. The call goes through the `claude` CLI in print mode, with hooks, tools and
settings files off and nothing saved, so it never shows up as an agent of its own. The name is
that live title, or else the plan being followed, with the branch after it unless it is `main`
or another default branch. `villaged --no-live-titles` turns it off; without the `claude` CLI on
`PATH` it does nothing.

### Known gap: Cursor cannot report "waiting"

Cursor has no permission-prompt event, and every "before" hook that would reveal one is a
permission hook we refuse to touch. So a Cursor agent's `waiting` state is **inferred** from a
mid-turn silence of 45 seconds. The UI shows that honestly: a reported wait gets a `!` bubble, an
inferred one gets `?`.

## Layout

| Path                            | What                                                       |
| ------------------------------- | ---------------------------------------------------------- |
| `hooks/village-emit.sh`         | The only code that runs inside a Claude or Cursor agent's loop. |
| `hooks/opencode/`               | The plugin that does its job in opencode, and says which terminal shows which session. |
| `src/agent_village/adapters.py` | Claude, opencode and Cursor payloads -> one normalised event. |
| `src/agent_village/reducer.py`  | The state machine. Pure.                                   |
| `src/agent_village/transcript.py` | Backfill, enrichment (titles, token counts, MR links), and the chat rebuilt from a transcript. |
| `src/agent_village/opencode.py` | The same for opencode, from its database.                  |
| `src/agent_village/screen.py`   | Terminal output as styled spans, the shape both front ends draw. |
| `src/agent_village/daemon.py`   | Spool tailer, reaper, snapshot.                            |
| `src/agent_village/titling.py` | Live session titles from Haiku, off the poll loop.         |
| `src/agent_village/control.py`  | Stop, dismiss, prompt and pane capture, plus the request guard on the write endpoints. |
| `src/agent_village/server.py`   | FastAPI, WebSocket fan-out, `/table` debug view.           |
| `src/agent_village/top.py`      | `agent-top`, the terminal view. A client of the daemon's API. |
| `src/agent_village/terminal.py` | An agent's own tmux pane: what it shows, and keys for it.  |
| `web/src/zones.ts`              | Zone geometry and slot assignment. No three.js, so testable. |

## Tests

```bash
.venv/bin/pytest          # 634 tests
cd web && npx vitest run  # 136 tests
```

CI (`.github/workflows/ci.yml`) runs both suites plus the web build, the pre-commit hooks
(ruff, whitespace, YAML/TOML/JSON syntax) and commitlint over a PR's commits. Run the same
hooks locally on every commit:

```bash
pre-commit install --hook-type pre-commit --hook-type commit-msg
```

Commit messages are `type: subject` with `type` one of `doc`, `patch`, `fix`, `feat`, `breaking`.

Zone layout is tested twice: once for world-space distance and once for *screen*-space distance.
Under an isometric camera two avatars offset by `(+d, +d)` sit on the camera's view axis and
project to the same pixel however far apart they really are, so world-space distance alone will
happily pass a layout that renders as one avatar.
