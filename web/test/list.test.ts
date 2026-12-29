/** The list view: the daemon's groups and order, with the quiet parts folded away. */

import { describe, expect, it } from "vitest";

import { visibleGroups } from "../src/list";
import type { Agent, Group, GroupId } from "../src/types";

const agent = (sessionId: string, group: GroupId, parentSessionId: string | null = null): Agent =>
  ({ sessionId, group, parentSessionId }) as Agent;

const group = (id: GroupId, count: number): Group => ({ id, label: id, colourOf: "done", count });

const agents = [
  agent("asks", "needs_you"),
  agent("busy", "working"),
  agent("helper", "working", "busy"),
  agent("old", "sleeping"),
];
const groups = [group("needs_you", 1), group("working", 1), group("idle", 0), group("sleeping", 1)];
const folded = { parents: new Set<string>(), sleeping: false };

const shown = (unfolded = folded, selected: string | null = null): [string, string[]][] =>
  visibleGroups(agents, groups, unfolded, selected).map((g) => [g.group.id, g.rows.map((a) => a.sessionId)]);

describe("visibleGroups", () => {
  it("folds subagents and sleeping agents away, and leaves empty groups out", () => {
    expect(shown()).toEqual([["needs_you", ["asks"]], ["working", ["busy"]], ["sleeping", []]]);
  });

  it("shows them once unfolded, a subagent right after its parent", () => {
    expect(shown({ parents: new Set(["busy"]), sleeping: true })).toEqual([
      ["needs_you", ["asks"]],
      ["working", ["busy", "helper"]],
      ["sleeping", ["old"]],
    ]);
  });

  it("keeps the selected agent on screen even in a folded group", () => {
    expect(shown(folded, "old").at(-1)).toEqual(["sleeping", ["old"]]);
  });

  it("does not lose a subagent whose parent has left", () => {
    const [only] = visibleGroups([agent("orphan", "working", "gone")], [group("working", 1)], folded, null);
    expect(only?.rows.map((a) => a.sessionId)).toEqual(["orphan"]);
  });
});
