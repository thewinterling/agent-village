# Plan: opencode next to Claude Code

**Status:** implemented
**Date:** 2026-12-30
**Scope:** `hooks/opencode`, `src/agent_village`, `web/src`, docs
**Related:** `spec.md` (what and why), `specs/agent-top-first/spec.md`, `docs/adr/0002-read-opencode-through-a-plugin-and-its-database.md`

## Goal

Everything in `spec.md`. Acceptance criteria:

1. With real opencode 2.7.0 in tmux, a prompt, a permission prompt, a question, a subagent, an interrupt and a failure each show the right state in `/api/world`.
2. `agent-top` opens that session live, types into it, and resumes it after its terminal was closed.
3. After a daemon restart the same sessions, titles and token totals are there, and a waiting one still waits.
4. No prompt is typed into a terminal that shows another session, or while anything is asked.
5. Claude and Cursor behave as before: no existing test changes its expectations.

## Non-goals

See "Out of scope" in the spec. Also: tokens of archived runs are not counted.

## Current state (verified)

- **Events:** `hooks/village-emit.sh` writes `{"v","src","ev","ts","pid","p"}`, one file per event. `spool.py` drains them in name order. `adapters.py:81` `parse_record` picks the translation by `src` and knows `claude` and `cursor`.
- **State:** `reducer.py` is pure. Tied to Claude: `:174` (tool starts are reported), `:408` (no 24 h limit). `models.py:252` `is_conversation` and with it `closed` are Claude only.
- **Terminals:** `control.py:81` `running_sessions` and `:90` `reported_status` read `~/.claude/sessions/<pid>.json` (`pid`, `sessionId`, `status`, `statusUpdatedAt`). `control.py:35` allows only processes called `claude`.
- **History:** `daemon.py:167` `backfill` reads every Claude transcript and turns it into events with `transcript.summary_to_events`. `transcript.py:_Chat` draws a chat from Claude's records.
- **agent-top:** `top.py:622` opens only Claude terminals, `:1103` resumes and `:1117` starts only `claude`. `terminal.py:Terminal.start` builds `claude --resume <id>`.
- **Installer:** `hookinstall.py` merges JSON files. opencode loads a plugin folder instead.

What opencode 2.7.0 does is listed under "Assumptions and evidence".

## Design

**Two plugin parts, no new channel.**

- `hooks/opencode/server.js` turns opencode's events into spool files with `src: "opencode"`. It adds what single events leave out: folder, title and parent of the session, and name and input of a tool. It picks fields and never sends tool output. All copies in one server share their state through `globalThis`, so each event is passed on once and in order.
- `hooks/opencode/tui.js` writes `~/.agent-village/opencode/<pid>.json`, in the shape of Claude's own session files, for as long as the terminal shows a session.

**The terminal file is a fact, not an event.** The daemon compares it with the world on every poll. A crash, a daemon restart, a tab switch and two terminals on one session then need no code of their own. Because the shape is Claude's, `running_sessions` and `reported_status` read both folders.

**Open questions are counted.** opencode asks several at once, and a tool that ends must not make a session look busy while another question is open: the next typed prompt would answer it. `Agent.questions` keeps them, and the reducer holds `waiting` until it is empty.

**`opencode.py` reads the database**, read-only, and returns what `transcript.py` returns for Claude: summaries, usage events and chat records. The chat is drawn by the existing `_Chat`.

**Usage is counted once.** Steps arrive as live events and are also in the database. Backfill counts steps finished up to the moment it began, and live events of that session count only after that moment.

Rejected:

- HTTP API and event stream: see the ADR.
- One event for "shown" and one for "left": loses track after a crash or a daemon restart.
- `opencode session list` for history: lists one project only.
- Prompting through the API: a second way to prompt, and typing works the same as for Claude.

## Changes

| File | What |
| --- | --- |
| `hooks/opencode/server.js`, `tui.js` | New. The plugin. |
| `models.py` | `Source.OPENCODE`, `EventKind.ANSWERED`, `Agent.questions`. `is_conversation` for all but Cursor. |
| `adapters.py` | `_from_opencode`. |
| `reducer.py` | Questions, `REMOVED`, a new title replaces an older custom name, the 24 h rule for turns whose server died. |
| `opencode.py` | New. Reads the database. |
| `transcript.py` | `draw_chat(records)` split out of `session_screen`. `transcript_for` returns None for opencode. |
| `control.py` | Folder of the terminal files, allowed process names, stopping through `opencode api`, wording. |
| `daemon.py` | Backfill, `_sync_terminals`, removed sessions, usage counted once, screen, resume command. |
| `titling.py` | Never for opencode. |
| `terminal.py`, `top.py` | Resume and start either program, a row per installed program, rename through `opencode api`, wording. |
| `hookinstall.py` | Links the plugin folder, `--skip-opencode`, `--opencode-plugins`. |
| `web/src/types.ts`, `hud.ts` | The source, and what Stop does. |
| `README.md`, `GLOSSARY.md`, `specs/agent-top-first/spec.md` | opencode where Claude was the only one. |

## Tests

| File | What it pins |
| --- | --- |
| `web/test/opencode-plugin.test.js` | The real plugin files on events recorded from opencode 2.7.0: fields, order, one file per event with several copies loaded, errors swallowed, the terminal file. |
| `tests/fixtures/opencode/` | The recorded events and the spool lines the plugin makes of them. Both test suites use the same files, so the two sides cannot drift apart. |
| `tests/test_opencode.py` | Those spool lines through adapter, reducer and daemon. Backfill, chat and usage from a database with opencode's real schema. Terminals: tabs, closing, restart. Stop and prompt safety. |
| `tests/test_hookinstall.py`, `test_terminal.py`, `test_top.py` | Install and uninstall, `opencode --session`, the second row, resume, rename. |

Run: `.venv/bin/pytest`, `cd web && npx vitest run && npm run build`.

## Commits and release

1. `doc: plan opencode support`
2. `feat: tell the village what opencode is doing`
3. `feat: show opencode sessions in every view`
4. `feat: open, resume and start opencode sessions in agent-top`
5. `feat: install the opencode plugin with the hooks`
6. `doc: describe opencode support`

One PR. After the merge the daemon needs a restart, `village-install-hooks` has to run once, and opencode has to be restarted.

## Verification after implementation

Both test suites and the web build. Then the acceptance criteria above against real opencode in a separate tmux server, home directory and daemon port.

## Assumptions and evidence

All checked by running opencode 2.7.0 on 2026-12-30.

| Assumption | Evidence |
| --- | --- |
| A folder in `~/.config/opencode/plugins` with `server.js` and `tui.js` is loaded, a link to one too | Both parts wrote their files with the repo folder linked in |
| Plain JavaScript without imports from opencode is enough | Same run |
| Each project folder loads its own copy and each copy gets all events | Two folders, every event logged twice |
| `globalThis` is shared between copies | One spool file per event with three folders open |
| Only `session.created` says the folder and parent | Event log |
| `ctx.session.get` fills that in for older sessions | Event log after a server restart |
| The terminal's process is the pane's process | tmux `pane_pid` equals the plugin's `process.pid` |
| It is called `opencode`, the server `opencode.exe` | `/proc/<pid>/comm` |
| `/exit`, SIGINT and closing the pane all run the plugin's cleanup | The file was gone each time |
| The turn goes on after the terminal closed | `session.execution.succeeded` 14 s later |
| The database can be read while the server writes, and while it is stopped | `mode=ro` query in both cases |
| `opencode api session.interrupt` ends a turn, and does nothing to an idle session | `{"interrupted":true}` and `{"interrupted":false}` |

## Risks

- **The database layout changes.** Queries are wrapped, an error is logged once and yields nothing, and live state goes on without it.
- **The plugin disturbs opencode.** It registers no hook, writes small files, and catches every error.
- **A tab switch in the moment a prompt is typed.** The terminal file is at most 250 ms old and the daemon reads it at the same pace. The prompt then lands in the other tab as a normal prompt. The same gap exists today when you `/clear` a Claude session.

## Open questions

None.

## Deviations

- The plugin's test is `.js`: the web project has no types for Node, and the plugin is plain JavaScript.
- Stop interrupts subagents before their parent, and the parent also when it is idle. In the first end-to-end run the interrupted subagent woke its parent, which then ran another turn without a terminal.
- `_sync_terminals` remembers which terminal a session was last in. The plugin removes its file shortly before the process exits, and a poll in between took closing for a tab switch.
- A step that is cut short carries tokens in `session.step.failed`. The end-to-end totals were one step short without it.
- Before typing, the daemon also asks the terminal file whether anything is open. After a restart it does not know how many questions there are.
- The terminal file takes waiting and busy from opencode's session data as well as from the tab, since tabs can be switched off.
- A fork copies the steps of the original with their tokens. Steps from before the session was created do not count.
- A dismissed session comes back when a terminal newly shows it, as a Claude session does when it is resumed.
- A parent counts as working while one of its subagents is. opencode runs them all in the background, so each one made the parent look finished and rang the bell.
- The `SRC` column of `agent-top` went from 6 to 8, since "opencode" was cut off.

## Execution checklist

1. Plugin with its tests, from recorded events.
2. Adapter, model and reducer, tests first.
3. Database reader.
4. Daemon and control.
5. Terminal and agent-top.
6. Installer.
7. Web.
8. Docs.
9. End-to-end run against real opencode.
10. PR, review until nothing is left, merge once CI is green.
