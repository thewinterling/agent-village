# opencode next to Claude Code

Status: resolved

Terms are defined in `GLOSSARY.md`. The rules in `specs/agent-top-first/spec.md` apply to opencode sessions too, unless this says otherwise. How it is built is in `plan.md`.

## Goal

An opencode session is a full member of the village. All three views show it next to the Claude ones and sort it by the same rules. In `agent-top` you open it, type into it, answer it, close it, find it, resume it and start a new one, exactly as you do with Claude.

## What you can count on

- **State:** working, waiting, compacting, finished and failed come from what opencode reports. Nothing is guessed.
- **Waiting:** a permission prompt and a question both count, and the views say what is asked. With several open at once the session waits until the last one is answered.
- **Interrupting** a turn yourself makes a session idle, not unread. A turn that the server cut short has failed, and says so.
- **Subagents** fold into their parent. A question from one makes the parent need you, because it is asked in the parent's terminal. While one is at work the parent is Working too, since it goes on by itself once the subagent reports back.
- **Names:** the title opencode gave it. Renaming in `agent-top` renames it in opencode too. Renaming in opencode wins over an older name from the village. No titles are generated for opencode sessions, so their prompts go to no other model.
- **Tokens** count in the row, the drawer and the usage chart, once each, also across a restart of the daemon.
- **Every saved session** is there after a start, for as long as opencode lists it. Archiving or deleting one in opencode takes it out of the village. Archived runs (`opencode run --archived`) never appear.

## Where opencode differs

opencode runs all sessions in one background server, and a terminal is only a window onto it. Three things follow.

- **A session has a terminal while one shows it.** A terminal with several tabs shows one session, and only that one can be typed into. The others keep working, and are idle without a terminal afterwards. They sleep once their terminal closes, or after an hour, and `enter` opens them again.
- **Closing the terminal does not end a turn.** The session stays in Working or Needs you until the turn is over.
- **Stop** ends the turn, those of its subagents first, and closes the terminal if there is one. The server goes on, since your other sessions run in it.

## Out of scope

- opencode 1. Its plugins do not run in version 2, and it is no longer developed.
- `opencode mini`, which loads no terminal plugin. Its sessions show up with everything but a terminal to type into.
- Servers on other machines (`opencode --server`, `opencode machine`).
- Answering a permission prompt from the browser.
- Choosing the model or agent when starting a session.

## Facts this rests on

Checked on 2026-12-30 with opencode 2.7.0, driven in a real tmux against a fake model.

- A session's turn goes on in the server after its terminal is closed.
- The server loads a plugin once per project folder, and every copy hears the events of all folders.
- `opencode --session <id>` opens a session from any folder, also one that another terminal shows.
- A subagent that ends, also by an interrupt, wakes the session that started it. So the subagents are ended first and their parent last, even when it was idle.
- Text typed while a permission prompt is open goes to the prompt, and `enter` takes "Allow once". The daemon refuses to type then, as it does for Claude.
