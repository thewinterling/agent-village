# Draw the session's terminal in agent-top

`agent-top` is the one window for working in every Claude session, so it has to show a session and take input for it. We read the session's tmux pane many times a second, draw it over the whole window, and send every key without `alt` straight to it. The alternative was to move the real pane next to the list with `swap-pane`. That was tested and works, and gives native scrolling for free, but it takes the session out of its own window, needs tmux key bindings, cannot show background sessions, and needs repair after a crash.

## Consequences

- Sessions stay in their own windows, and both places can be used at the same time.
- Claude draws for the size of its own window. While a session is open in `agent-top` and nobody looks at its window, that window is resized to fit, and gets its size back afterwards. After a crash the next start does that.
- Keys with `alt` belong to `agent-top`, everything else to Claude. A new `alt` key takes one away from Claude.
- Scrolling back is `agent-top`'s own, except in Claude's full-screen mode.
