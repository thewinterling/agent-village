// Agent Village's part in opencode's terminal: tells the village which session it is showing.
//
// The server knows every session but not where you see it. The village needs that to type into the right
// terminal, and never into one that shows something else. One file per terminal, named after its process
// and in the shape of Claude Code's own `~/.claude/sessions/<pid>.json`. It goes when the terminal does.

import { mkdirSync, renameSync, rmSync, writeFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"

/** The same pace the daemon reads at. */
const EVERY_MS = 250

function showing(ctx) {
  const route = ctx.ui.router.current()
  if (route.type !== "session") return undefined
  const { sessionID } = route
  const tab = ctx.ui.tabs.enabled() ? ctx.ui.tabs.list().find((t) => t.sessionID === sessionID) : undefined
  // The tab knows it all, but tabs can be switched off. Both count subagents, which ask in this terminal too.
  const { family, status: stateOf, permission, form } = ctx.data.session
  const all = family(sessionID) ?? [sessionID]
  const asks = tab?.attention || all.some((id) => permission.list(id)?.length || form.list(id)?.length)
  const status = asks ? "waiting" : tab?.busy || all.some((id) => stateOf(id) === "running") ? "busy" : "idle"
  return { sessionId: sessionID, status }
}

export default {
  id: "agent-village.tui",
  setup(ctx) {
    const folder = join(homedir(), ".agent-village", "opencode")
    const file = join(folder, `${process.pid}.json`)
    let last

    function look() {
      try {
        const now = showing(ctx)
        const key = JSON.stringify(now)
        if (key === last) return
        if (now) {
          mkdirSync(folder, { recursive: true })
          writeFileSync(`${file}.wip`, JSON.stringify({ pid: process.pid, ...now, statusUpdatedAt: Date.now() }))
          renameSync(`${file}.wip`, file)
        } else rmSync(file, { force: true })
        last = key
      } catch {
        // The next look tries again. Nothing here is worth disturbing the terminal for.
      }
    }

    look()
    const timer = setInterval(look, EVERY_MS)
    return () => {
      clearInterval(timer)
      rmSync(file, { force: true })
    }
  },
}
