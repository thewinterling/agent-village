# Agent Village

One place for all the coding agents on your machine. See at a glance who is working, who is done and
who is waiting for you, and answer them without hunting through terminals.

Works with **Claude Code**, **opencode** and **Cursor**.

![agent-top: looking through sessions, answering a permission prompt, and going back to the list](docs/media/agent-top.gif)

There are three views of the same agents, and they always agree:

- **`agent-top`**, in the terminal. The main one: every session in one window, and you type into each as
  if you were in its own terminal.
- **The village**, in the browser. Each agent is a figure, and where it stands says what it is doing.
- **The list**, in the browser. The same as a table.

*The pictures show made-up sessions.*

## Quick start

You need Linux, Python 3.11 or newer, tmux, and Node 24 for the browser views.

```bash
git clone https://github.com/thewinterling/agent-village.git && cd agent-village
uv sync                                          # or: python -m venv .venv && .venv/bin/pip install -e .
(cd web && npm ci && npm run build)              # the browser views

.venv/bin/village-install-hooks                  # have your agents report what they do
.venv/bin/villaged                               # the daemon, http://127.0.0.1:8847
.venv/bin/agent-top                              # in another terminal
```

All your saved sessions are there right away. What a session does *right now* shows for those you start
after installing the hooks, so restart Cursor and any running `claude`. For opencode, run
`opencode service stop` and open it again.

`village-install-hooks --dry-run` prints what it would change, and `--uninstall` takes it out again. It
backs up your settings first and leaves your own hooks alone. See
[what the hooks do](docs/how-it-works.md#the-hooks).

### Keep it running

Run the daemon under systemd, so it comes back after a crash or a reboot. The service file expects this
repo in `~/workspace/agent-village`; change the path in it if yours is elsewhere.

```bash
mkdir -p ~/.config/systemd/user
cp scripts/agent-village.service ~/.config/systemd/user/
systemctl --user enable --now agent-village
```

Nothing is lost while it is down. The agents leave their reports in a folder, and the daemon catches up
when it starts.

## Four groups

Every view sorts the agents the same way, with the last active one on top:

| Group         | Who is in it                                                              |
| ------------- | ------------------------------------------------------------------------- |
| **Needs you** | Waits for an answer, or has finished or failed and you have not looked yet. |
| **Working**   | Gets on without you.                                                      |
| **Idle**      | Finished, and you have seen it.                                           |
| **Sleeping**  | Closed. Claude and opencode sessions stay as long as they are saved, and can be resumed. A Cursor agent sleeps an hour after it finished. |

Opening an agent in one view marks it as read in all of them. Subagents are folded into the agent that
started them, and a question from one puts its parent under **Needs you**.

## agent-top

Keep it open all day. `alt` is the key for everything `agent-top` does itself. All other keys go to the
agent.

| Key              | What it does                                                                   |
| ---------------- | ------------------------------------------------------------------------------ |
| `alt+a`          | Open the next agent that needs you.                                            |
| `alt+↑` `alt+↓`  | Pick an agent. In a chat, go straight to the next one's.                       |
| `alt+→` `alt+←`  | Open the chat, go back to the list.                                            |
| `alt+k` `alt+j`  | Scroll the open chat up or down, a line at a time.                             |
| `alt+/`          | Find any session by name, repo or account, also closed and dismissed ones.     |
| `alt+n`          | New session, of the same kind as the selected one. Asks for the folder: `tab` completes it, `↑↓` go through recent ones. |
| `alt+r`          | Rename.                                                                        |
| `alt+s` `alt+d`  | Stop, dismiss. Both ask first.                                                 |
| `alt+z` `alt+e`  | Show all sleeping sessions, show the selected agent's subagents.               |
| `alt+m` `alt+u`  | Mute the bell, show the token chart.                                           |
| `alt+q`          | Quit. Your agents keep running.                                                |

**Typing.** The chat of a session in tmux is its real terminal, so menus, permission prompts, pasting,
`esc` and `ctrl-c` all work, except that `←` at an empty prompt and `ctrl-z` do nothing. A session outside tmux
can only be read, and the title says why.

**Scrolling.** Use the mouse wheel, `alt+k` and `alt+j` for a line, or `PgUp` and `PgDn` for a page. Typing
or scrolling back down returns to now. A full-screen program like opencode scrolls itself, in steps of its own.
To select text with the mouse, hold `shift` while you drag.

**Resuming.** Open a sleeping session to read it, and press `enter` to go on. It runs in a tmux window
of its own, in the folder it was started in.

**The bell** rings once when an agent starts to need you. If its chat is open, it only rings when you have
pressed no key for a minute. The name of `agent-top`'s tmux window says how many are waiting.

**Background sessions** of Claude (`claude --bg`) open like any other. `alt+s` leaves them alone, and
`claude stop <id>` stops them.

In a window of 140 columns or more, the details are next to the list. `--url` connects to a daemon at
another address.

## In the browser

Open <http://127.0.0.1:8847>.

![The village: agents at desks in the workshop, on park benches, in the cafe and in hotel beds](docs/media/village.webp)

| Place      | What the agent is doing                                                        |
| ---------- | ------------------------------------------------------------------------------ |
| Workshop   | Thinking or working.                                                           |
| Park       | **Waiting for your answer.** `!` when the agent said so, `?` when it is a guess. |
| Infirmary  | Its turn ended in an error.                                                    |
| Library    | Compacting its context.                                                        |
| Cafe       | Finished.                                                                      |
| Hotel      | Sleeping. The newest 24 have a bed.                                            |
| Front door | Arriving or leaving.                                                           |

Hover over a figure for a summary. Click it for its terminal, recent tools, tokens and the command that
resumes it, and to send it a prompt.

![The list with one agent opened next to it](docs/media/list.webp)

## What works with which agent

|                                  | Claude Code | opencode 2 | Cursor           |
| -------------------------------- | ----------- | ---------- | ---------------- |
| See what it is doing             | yes         | yes        | yes              |
| Know when it waits for you       | yes         | yes        | a guess, after 45 seconds of silence |
| Type into it, stop it, resume it | yes         | yes        | no, it lives in the editor |
| Saved sessions                   | all         | all        | the last 12 hours |
| Accounts                         | yes         | no         | no               |

**opencode** runs all its sessions in one server, and a terminal is only a window onto it. So a turn goes
on when you close the terminal, and with several tabs you can type into the one that shows. Stop ends the turn
and closes the terminal, while your other sessions go on. A session you archive or delete in opencode leaves
the village. Sessions of `opencode mini` can be seen but not typed into. Checked with 2.7.0.

## Good to know

**Stop or dismiss?** *Stop* ends what the agent is doing and closes it. The session can be resumed.
*Dismiss* only hides it from the village and touches nothing else. An agent that is still working comes
back with its next step.

**Names.** A session has the name its program gave it. `alt+r` renames it in the village and in opencode or
Claude Code too, for Claude only while it is idle. Claude sessions without a name get a short one from
Haiku, made from your latest prompts through your own `claude` command. `villaged --no-live-titles` turns
that off.

**Accounts.** If you use more than one Claude login, sessions show which one they run under. Give them names
in `~/.agent-village/accounts.json` and restart the daemon:

```json
{ "<organization uuid>": "work", "<organization uuid>": "private" }
```

Without a name you see the first six characters of the id. That is also what to look for under
`organizationUuid` in the transcripts in `~/.claude/projects`.

**Privacy.** Everything stays on your machine, except for the short names from Haiku. The daemon only listens
on `127.0.0.1` and should stay that way, since it shows your prompts and file paths. Other websites in your
browser cannot use it: [how that is prevented](docs/how-it-works.md#why-the-write-endpoints-are-locked-down).

## More

- [How it works](docs/how-it-works.md): hooks, data flow, safety checks, and where to find what in the code.
- [Glossary](GLOSSARY.md): what the words mean here.
- [Specs](specs) and [decisions](docs/adr).

### Working on it

```bash
uv sync --extra dev
.venv/bin/pytest
(cd web && npm test)
pre-commit install --hook-type pre-commit --hook-type commit-msg
python scripts/seed-demo.py --live               # puts made-up agents into your running village
```

Commit messages are `type: subject`, with one of `doc`, `patch`, `fix`, `feat` or `breaking`. The pictures in
`docs/media` are in [Git LFS](https://git-lfs.com). Nothing else needs it.
