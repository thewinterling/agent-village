# agent-top as the main window

Status: resolved

Terms are defined in `GLOSSARY.md`. opencode sessions follow the same rules, see `specs/opencode/spec.md` for where they differ.

## Goal

`agent-top` stays open all day as the one window for overseeing and working in every Claude session, without jumping between tmux panes. The list and the 3D village stay, and never contradict it.

It is for one user on one machine. It stays a client of `villaged`, and says how to start the daemon when it is down.

## Shared rules (all views)

The daemon decides groups, order, unread and colours and sends them. Views do not keep their own copies.

- **Groups, in order:** Needs you, Working, Idle, Sleeping (collapsed). Within a group the last active one is on top, and those that are working keep their place.
- **Needs you:** `waiting`, or finished or failed and unread.
- **Unread:** set when a turn finishes or fails. Cleared when the agent is opened in any view, when it gets a new prompt, or with the next key you press in its open chat, since being on screen does not mean you saw it. In the browser an open drawer in a focused window is enough. Selecting a row does not clear it. Survives a daemon restart.
- **`blocked` becomes `failed`** and means a failed turn only. It has no 2 minute decay. A failed tool call only shows in the tool history. Old history rows must still read correctly.
- **`waiting` for Claude** comes only from what Claude reports. The 90s open-tool guess goes. Cursor keeps its silence guess.
- **Subagents** fold into the parent row as `+N` and can be expanded.
- **Account:** every session overview shows the session's account in front of its name, such as `work` or `private`. Claude records the owner in the transcript, so this covers old sessions too. The names are kept in `~/.agent-village/accounts.json`.
- **Wording:** "dismiss", not "dismiss avatar".
- **Reason:** views show why an agent waits or failed.
- **Prompt safety:** the daemon refuses a prompt while the agent is `waiting`, so a prompt such as `1` cannot answer a permission prompt.

- **What hooks do not tell:** the status Claude Code writes about each running session ends `waiting` as soon as you answer, and ends an interrupted turn.

## Sessions

- Every Claude session with a saved transcript is resumable from `agent-top`. The village adds no time limit. Claude Code's own cleanup decides when a session is gone.
- Closing a session moves it to Sleeping instead of removing it. One that is still open never sleeps, however long it has been idle.
- The list shows as many sleeping sessions as fit, newest first. `alt+/` searches all sessions by name, including those not shown and dismissed ones.
- Opening a closed session shows its chat, and `enter` there resumes it in its original folder, in a new tmux window.
- `alt+n` starts a session: pick a recent folder or type a path. Claude starts there in a new tmux window with the normal settings.
- Subagents and automated runs (`claude -p`, such as the live title calls) do not become sleeping sessions.

## agent-top

- From 140 columns on: list on the left (about 60 columns), details on the right. An open chat hides both and gets the whole window.
- A row shows state, age and name. Repo, model and tokens are in the details, and come back as columns when the list is wide enough.
- **An open chat is the session's own terminal**, drawn live and typed into directly. See `docs/adr/0001-draw-the-session-in-agent-top.md`.
- Agents without a pane (subagents, closed sessions, sessions outside tmux, Cursor) show the details view, with the reason they cannot be typed into. It gains cwd, permission mode, recent tools and files touched.
- **Keys:** `alt` marks a key as agent-top's own. `alt+a` goes to the next agent in Needs you. The README has the full table. `p` goes.
- **Alerts:** one terminal bell when an agent enters Needs you. For the open chat it only rings after a minute without a key. The count shows in the tmux window name. A key mutes the bell.
- The usage chart is hidden until `alt+u`.

## Browser

Consistency only.

- **List:** groups, folded subagents, unread, and a drawer that refreshes itself.
- **3D:** unread and failed follow the shared rules. A failed tool call no longer sends an avatar to the Infirmary. A closed session goes to the Hotel, which shows only the newest that fit its beds.
- The sound follows the alert rule above.

## Build order

1. **Test the real pane** with a real Claude session. It passed, but the drawn terminal that came with #18 was chosen instead. See `docs/adr/0001-draw-the-session-in-agent-top.md`.
2. **Shared rules** in the daemon and all three views, with the local time fix and prompt safety.
3. **The new agent-top:** layout, live terminal, keys, alerts.
4. **Sessions:** keep closed ones, search, resume, start.

## Tests

Existing tests cover behaviour this spec changes on purpose: `blocked` and its decay, the open-tool guess, ordering, and retiring closed sessions. Their expected values change only for those rules, and only once the owner approves this spec.

## Out of scope

New Cursor features, running without the daemon, worktree or model choice when starting a session, new browser features, packaging for other users.

## Facts this rests on

Checked on 2026-12-29.

- 147 saved Claude sessions, the oldest 30 days. 137 have a title and 10 do not. Reading all of them took about 2 seconds.
- 6 to 18 Claude sessions prompted on most workdays, against up to 237 tracked agents.
- A prompt sent while a permission prompt is open: ordinary text is queued and the permission prompt stays open, but a prompt of just `1` approves it.
