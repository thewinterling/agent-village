# Show the session's real tmux pane in agent-top

`agent-top` is the one window for working in every Claude session, so it has to show a session and take input for it. We move the session's real tmux pane next to the list with `swap-pane` and leave a placeholder in its own window, instead of drawing a copy of the screen and forwarding keys. The real pane gives permission prompts, slash commands, multi-line input and colours for free, while a copy would mean rebuilding each of them.

## Consequences

- `agent-top` must run inside tmux, and only sessions in tmux can be opened this way.
- An opened session is missing from its own window until it is swapped back. `agent-top` does that when you switch or quit, and on its next start after a crash.
- Claude receives every key while focused, so leaving the session needs tmux key bindings that work without the prefix.
- Claude ignores keys pressed right after a dialog appears, so anything that types into a pane must not assume the first key landed.

Tested on 2026-12-29 with Claude Code 2.1.358 and tmux 3.4: resizing, a multi-line draft, answering a permission prompt, leaving with `Alt+a`, swapping back, and recovery after the list pane was killed.
