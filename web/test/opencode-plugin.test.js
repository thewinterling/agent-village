/**
 * The opencode plugin, on events recorded from opencode 2.7.0.
 *
 * What it writes is compared with `spool.jsonl`, which the Python tests read as their input. So neither
 * side can change the format without the other noticing. JavaScript, like the plugin: the web build has
 * no types for Node.
 */
import { mkdtempSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const FIXTURES = join(import.meta.dirname, "../../tests/fixtures/opencode");
const lines = (name) =>
  readFileSync(join(FIXTURES, name), "utf8").trim().split("\n").map((line) => JSON.parse(line));

const RECORDED = lines("events.jsonl");
const SHOP = RECORDED[0].data.sessionID;

let home;

beforeEach(() => {
  home = mkdtempSync(join(tmpdir(), "village-"));
  vi.stubEnv("HOME", home);
  vi.stubEnv("AGENT_VILLAGE_SPOOL", "");
  vi.resetModules();
  delete globalThis[Symbol.for("agent-village")];
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.useRealTimers();
  rmSync(home, { recursive: true, force: true });
});

/** One loaded copy of the server part, fed with events the way opencode's stream does it. */
async function load(events, known = {}) {
  const { default: plugin } = await import("../../hooks/opencode/server.js");
  return plugin.setup({
    event: {
      async *subscribe({ types }) {
        for (const event of events) if (types.includes(event.type)) yield structuredClone(event);
      },
    },
    session: {
      get: async ({ sessionID }) => {
        if (!known[sessionID]) throw new Error("SessionNotFoundError");
        return known[sessionID];
      },
    },
  });
}

const spool = () => join(home, ".agent-village/spool");
const written = (folder = spool()) =>
  readdirSync(folder).sort().map((name) => JSON.parse(readFileSync(join(folder, name), "utf8")));
const settled = () => new Promise((resolve) => setTimeout(resolve, 60));

const event = (id, type, data) => ({ id, created: 1000, type, data });

describe("the server part", () => {
  it("passes on what the village needs of every event, in order", async () => {
    await load(RECORDED);
    await settled();
    expect(written()).toEqual(lines("spool.jsonl"));
  });

  it("passes each event on once, however many project folders have loaded it", async () => {
    for (let copy = 0; copy < 3; copy++) {
      await load(RECORDED);
      vi.resetModules(); // opencode may load the file anew for each folder
    }
    await settled();
    expect(written()).toEqual(lines("spool.jsonl"));
  });

  it("names files so that they sort by time, next to those of the hook script", async () => {
    await load(RECORDED);
    await settled();
    for (const name of readdirSync(spool())) expect(name).toMatch(/^\d{10}\.\d{6}-oc\d+\.json$/);
  });

  it("honours the same spool setting as the hook script", async () => {
    const elsewhere = join(home, "elsewhere");
    vi.stubEnv("AGENT_VILLAGE_SPOOL", elsewhere);
    await load(RECORDED.slice(0, 1));
    await settled();
    expect(written(elsewhere)).toHaveLength(1);
  });

  it("looks up whose event it is when the session is older than the server", async () => {
    const child = { parentID: "ses_parent", title: "look around", location: { directory: "/w" }, time: {} };
    await load([event("1", "session.execution.started", { sessionID: "ses_child" })], { ses_child: child });
    await settled();
    expect(written()[0].p).toEqual({
      session_id: "ses_child", parent_id: "ses_parent", cwd: "/w", title: "look around",
    });
  });

  it("still says what happened when the session cannot be looked up", async () => {
    await load([event("1", "session.execution.started", { sessionID: "ses_x" })]);
    await settled();
    expect(written()[0].p).toEqual({ session_id: "ses_x" });
  });

  it("says nothing about an archived session until it is brought back", async () => {
    await load([
      event("1", "session.archived", { sessionID: "ses_a" }),
      event("2", "session.execution.started", { sessionID: "ses_a" }),
      event("3", "session.unarchived", { sessionID: "ses_a" }),
      event("4", "session.execution.succeeded", { sessionID: "ses_a" }),
    ], { ses_a: { title: "a", time: {} } });
    await settled();
    expect(written().map((r) => r.ev)).toEqual(["session.archived", "session.execution.succeeded"]);
  });

  it("reports what a step has spent that was cut short", async () => {
    const tokens = { input: 1000, output: 50, reasoning: 0, cache: { read: 0, write: 0 } };
    const error = { type: "aborted", message: "Step interrupted" };
    await load([event("1", "session.step.failed", { sessionID: "ses_a", error, rawFinish: "tool_calls", tokens })]);
    await settled();
    expect(written()[0].p).toEqual({ session_id: "ses_a", tokens });
  });

  it("cuts long text and leaves out what a tool returned", async () => {
    await load([
      event("1", "session.text.ended", { sessionID: "ses_a", text: "x".repeat(100_000) }),
      event("2", "session.tool.input.started", { sessionID: "ses_a", id: "t", name: "write" }),
      event("3", "session.tool.called", { sessionID: "ses_a", id: "t", input: { path: "a", content: "y".repeat(9000) } }),
      event("4", "session.tool.success", { sessionID: "ses_a", id: "t", content: [{ type: "text", text: "secret" }] }),
    ]);
    await settled();
    const files = written();
    expect(files[0].p.text).toHaveLength(4000);
    expect(files[2].p).toEqual({
      session_id: "ses_a", tool_id: "t", tool: "write", tool_input: { path: "a", content: "y".repeat(500) },
    });
  });

  it("keeps quiet when nothing can be written, and goes on with the next event", async () => {
    vi.stubEnv("AGENT_VILLAGE_SPOOL", "/dev/null/spool");
    const stop = await load(RECORDED);
    await settled(); // an unhandled rejection would fail the test run
    expect(() => stop()).not.toThrow();
  });
});

describe("the terminal part", () => {
  const file = () => join(home, ".agent-village/opencode", `${process.pid}.json`);
  const read = () => JSON.parse(readFileSync(file(), "utf8"));

  /** A terminal whose route and tabs the test changes. `sessions` is what opencode knows without tabs. */
  async function open(ui, sessions = {}) {
    vi.useFakeTimers({ now: 5000 });
    const { default: plugin } = await import("../../hooks/opencode/tui.js");
    return plugin.setup({
      data: {
        session: {
          family: (id) => (sessions[id] ? Object.keys(sessions) : undefined),
          status: (id) => sessions[id]?.status ?? "idle",
          permission: { list: (id) => sessions[id]?.permissions },
          form: { list: (id) => sessions[id]?.forms },
        },
      },
      ui: {
        router: { current: () => ui.route },
        tabs: { enabled: () => ui.tabs !== undefined, list: () => ui.tabs },
      },
    });
  }

  it("says which session it shows and what that one is doing", async () => {
    const ui = { route: { type: "session", sessionID: SHOP }, tabs: [{ sessionID: SHOP, busy: true }] };
    await open(ui);
    expect(read()).toEqual({ pid: process.pid, sessionId: SHOP, status: "busy", statusUpdatedAt: 5000 });

    ui.tabs = [{ sessionID: SHOP, busy: true, attention: true }];
    vi.advanceTimersByTime(250);
    expect(read()).toMatchObject({ status: "waiting", statusUpdatedAt: 5250 });

    ui.tabs = [{ sessionID: SHOP }];
    vi.advanceTimersByTime(250);
    expect(read()).toMatchObject({ status: "idle", statusUpdatedAt: 5500 });
  });

  it.each([
    ["waiting", { [SHOP]: { status: "running", permissions: [{}] } }],
    ["waiting", { [SHOP]: { status: "running", permissions: [], forms: [{}] } }],
    ["waiting", { [SHOP]: { status: "idle" }, ses_child: { status: "running", permissions: [{}] } }],
    ["busy", { [SHOP]: { status: "running", permissions: [], forms: [] } }],
    ["idle", { [SHOP]: { status: "idle", permissions: [], forms: [] } }],
  ])("says it is %s also when opencode is set to show no tabs", async (status, sessions) => {
    await open({ route: { type: "session", sessionID: SHOP } }, sessions);
    expect(read().status).toBe(status);
  });

  it("follows a switch to another tab, and is gone while no session shows", async () => {
    const ui = { route: { type: "session", sessionID: SHOP }, tabs: [] };
    await open(ui);
    ui.route = { type: "session", sessionID: "ses_other" };
    vi.advanceTimersByTime(250);
    expect(read().sessionId).toBe("ses_other");
    ui.route = { type: "home" };
    vi.advanceTimersByTime(250);
    expect(read).toThrow("ENOENT");
  });

  it("only writes when something changed", async () => {
    await open({ route: { type: "session", sessionID: SHOP }, tabs: [] });
    writeFileSync(file(), '"untouched"');
    vi.advanceTimersByTime(2000);
    expect(read()).toBe("untouched");
  });

  it("takes the file along when the terminal closes", async () => {
    const close = await open({ route: { type: "session", sessionID: SHOP }, tabs: [] });
    close();
    expect(read).toThrow("ENOENT");
    vi.advanceTimersByTime(1000);
    expect(read).toThrow("ENOENT");
  });

  it("survives a terminal it does not understand", async () => {
    const close = await open({ route: undefined });
    vi.advanceTimersByTime(1000);
    expect(() => close()).not.toThrow();
  });
});
