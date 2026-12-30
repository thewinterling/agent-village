// Agent Village's part in opencode's background server: tells the village what every session is doing.
//
// It only watches. It answers no question, changes no prompt and registers no hook, and whatever goes
// wrong in here is swallowed, because it runs inside a server that all of your sessions share.
//
// One JSON file per event, in the spool directory `village-emit.sh` writes to as well and in the same
// shape. `src/agent_village/adapters.py` says what each event means.

import { mkdirSync, renameSync, writeFileSync } from "node:fs"
import { homedir } from "node:os"
import { join } from "node:path"

/** Enough for anything a view shows. A pasted log or a written file is not worth spooling. */
const MAX_TEXT = 4000

const text = (value) => (typeof value === "string" ? value.slice(0, MAX_TEXT) : undefined)

/** What of each event the village needs, next to whose it is. An event that is not here is ignored. */
const FIELDS = {
  "session.created": (d) => ({ model: d.model?.id, agent_type: d.parentID && d.agent }),
  "session.renamed": () => ({}),
  "session.moved": () => ({}),
  "session.archived": () => ({}),
  "session.unarchived": () => undefined,
  "session.deleted": () => ({}),
  // Also how a finished subagent reports back, and how a compaction is asked for. Neither is a prompt.
  "session.inbox.enqueued": (d) => d.item?.type === "user" && { prompt: text(d.item.payload?.text) },
  "session.execution.started": () => ({}),
  "session.execution.succeeded": () => ({}),
  "session.execution.interrupted": (d) => ({ reason: d.reason }),
  "session.execution.failed": (d) => ({ reason: text(d.error?.message) }),
  "session.step.started": (d) => ({ model: d.model?.id }),
  "session.step.ended": (d) => ({ tokens: d.tokens }),
  "session.step.failed": (d) => ({ tokens: d.tokens }),
  "session.text.ended": (d) => ({ text: text(d.text) }),
  "session.tool.called": (d, tool) => ({ tool_id: d.id, ...tool }),
  "session.tool.success": (d, tool) => ({ tool_id: d.id, ...tool }),
  "session.tool.failed": (d, tool) => ({ tool_id: d.id, reason: text(d.error?.message), ...tool }),
  "session.compaction.started": () => ({}),
  "session.compaction.ended": (d) => ({ tokens: d.tokens }),
  "session.compaction.failed": (d) => ({ tokens: d.tokens }),
  "permission.asked": (d) => ({ question_id: d.id, action: d.action, resources: d.resources }),
  "permission.replied": (d) => ({ question_id: d.requestID }),
  "form.created": (d) => ({
    question_id: d.form.id,
    question: text(d.form.fields?.[0]?.description ?? d.form.title),
  }),
  "form.replied": (d) => ({ question_id: d.id }),
  "form.cancelled": (d) => ({ question_id: d.id }),
}

/** Its name comes with one event and its input with the next, so both are kept until the call is over. */
const TOOL_NAMED = "session.tool.input.started"
const TOOL_OVER = new Set(["session.tool.success", "session.tool.failed"])

/**
 * What all copies of this plugin in one server share. opencode loads one per project folder, and each of
 * them hears the events of every folder.
 */
const shared = (globalThis[Symbol.for("agent-village")] ??= {
  seen: new Set(),
  sessions: new Map(),
  tools: new Map(),
  /** The event being passed on. Two copies at work at once would mix up the order. */
  busy: Promise.resolve(),
  lastMs: 0,
  n: 0,
})

function isNew(id) {
  if (shared.seen.has(id)) return false
  shared.seen.add(id)
  if (shared.seen.size > 2000) shared.seen.delete(shared.seen.values().next().value)
  return true
}

/** What is known of a session after this event: folder, name, parent. Only `session.created` says so itself. */
async function sessionOf(ctx, type, id, data) {
  const { sessions } = shared
  if (type === "session.created") sessions.set(id, data)
  else if (!sessions.has(id)) {
    // Not remembered when it fails, so the next event asks again.
    const known = await ctx.session.get({ sessionID: id }).catch(() => undefined)
    if (known) sessions.set(id, known)
  }
  if (type === "session.renamed" || type === "session.moved") sessions.set(id, { ...sessions.get(id), ...data })
  if (type === "session.archived") sessions.set(id, { ...sessions.get(id), time: { archived: true } })
  if (type === "session.unarchived") sessions.set(id, { ...sessions.get(id), time: {} })
  const session = sessions.get(id)
  if (type === "session.deleted") sessions.delete(id)
  return session
}

function toolOf(type, data) {
  const { tools } = shared
  if (type === "session.tool.called") {
    const strings = Object.entries(data.input ?? {}).filter(([, value]) => typeof value === "string")
    const input = Object.fromEntries(strings.map(([key, value]) => [key, value.slice(0, 500)]))
    tools.set(data.id, { ...tools.get(data.id), tool_input: input })
  }
  const tool = tools.get(data.id)
  if (TOOL_OVER.has(type)) tools.delete(data.id)
  return tool
}

function write(spool, record) {
  // The daemon reads the files in the order of their names, so two in one millisecond need a number.
  const ms = Math.max(Date.now(), shared.lastMs)
  shared.n = ms === shared.lastMs ? shared.n + 1 : 0
  shared.lastMs = ms
  const name = `${(ms / 1000).toFixed(3)}${String(shared.n).padStart(3, "0")}-oc${process.pid}`
  const unfinished = join(spool, `.wip-${name}`)
  mkdirSync(spool, { recursive: true })
  writeFileSync(unfinished, JSON.stringify(record) + "\n")
  renameSync(unfinished, join(spool, `${name}.json`)) // atomic, so the daemon never reads half an event
}

export default {
  id: "agent-village.server",
  setup(ctx) {
    const spool = process.env.AGENT_VILLAGE_SPOOL || join(homedir(), ".agent-village", "spool")
    const stop = new AbortController()

    async function pass(event) {
      const { type, data } = event
      if (type === TOOL_NAMED) return void shared.tools.set(data.id, { tool: data.name })
      const fields = FIELDS[type](data, toolOf(type, data))
      const id = data.sessionID ?? data.form?.sessionID
      const session = await sessionOf(ctx, type, id, data)
      // An archived one is out of sight in opencode as well. `opencode run --archived` starts that way.
      if (!fields || (session?.time?.archived && type !== "session.archived")) return
      const whose = {
        session_id: id,
        parent_id: session?.parentID,
        cwd: session?.location?.directory,
        title: session?.title,
      }
      const payload = { ...whose, ...fields }
      write(spool, { v: 1, src: "opencode", ev: type, ts: event.created / 1000, pid: null, p: payload })
    }

    const listen = async () => {
      const types = [...Object.keys(FIELDS), TOOL_NAMED]
      for await (const event of ctx.event.subscribe({ types, signal: stop.signal })) {
        if (!isNew(event.id)) continue
        shared.busy = shared.busy.then(() => pass(event)).catch(() => {}) // a full disk must not cost you the rest
      }
    }
    listen().catch(() => {}) // also how the stream ends when it is aborted
    return () => stop.abort()
  },
}
