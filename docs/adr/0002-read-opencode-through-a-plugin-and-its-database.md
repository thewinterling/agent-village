# Read opencode through a plugin and its database

The village has to know what opencode sessions do now, which terminal shows which one, and what was said before the daemon started. opencode has an HTTP API with an event stream that covers most of it, but the daemon would have to find the server, hold its password and keep a connection open to a process that comes and goes. It also says nothing about terminals.

Instead a small plugin runs inside opencode. Its server part writes events to the spool directory the hooks of Claude Code and Cursor use, and its terminal part writes a file saying which session it shows. Everything older is read straight from opencode's SQLite database, opened read-only.

## Consequences

- Live opencode events take the same road as all others, and wait in the spool while the daemon is down.
- The database layout is opencode's own and can change with any release. A query that no longer fits is logged and yields nothing. Live state does not depend on it, but older sessions and the chat of closed ones do.
- The daemon calls `opencode api` for the one thing a file cannot do: ending a turn.
- opencode has to be restarted once after the plugin is installed.
