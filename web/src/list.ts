/** The plain list view: every agent as a table row, for when the village is too much. */

import { stateColourCss } from "./avatars";
import { ago, dur, esc } from "./hud";
import type { Agent, Group } from "./types";

/** Which parts of the list are unfolded. */
export interface Unfolded {
  parents: Set<string>;
  sleeping: boolean;
}

/**
 * Each group with the agents to show under it, in the daemon's order.
 *
 * Subagents are folded into their parent and the sleeping group is collapsed until opened. The
 * selected agent is always there, so reading a result cannot make its row vanish.
 */
export function visibleGroups(
  agents: Agent[],
  groups: Group[],
  unfolded: Unfolded,
  selected: string | null,
): { group: Group; rows: Agent[] }[] {
  agents = agents.filter((a) => a.state !== "gone"); // dismissed, and only here to be seen leaving the village
  const ids = new Set(agents.map((a) => a.sessionId));
  const shown = (a: Agent): boolean => {
    if (a.sessionId === selected) return true;
    const parent = a.parentSessionId;
    if (parent && ids.has(parent) && !unfolded.parents.has(parent)) return false;
    return unfolded.sleeping || a.group !== "sleeping";
  };
  return groups
    .filter((group) => group.count)
    .map((group) => ({ group, rows: agents.filter((a) => a.group === group.id && shown(a)) }));
}

const tokens = (n: number): string => (n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n));

export function renderList(
  el: HTMLElement,
  agents: Agent[],
  groups: Group[],
  unfolded: Unfolded,
  selected: string | null,
): void {
  if (agents.length === 0) {
    el.innerHTML = '<p class="dim">nobody in the village.</p>';
    return;
  }
  el.innerHTML = `
    <table>
      <thead><tr><th>state</th><th>source</th><th>agent</th><th>repo</th><th>model</th><th>tokens</th><th>last seen</th></tr></thead>
      ${visibleGroups(agents, groups, unfolded, selected).map(({ group, rows }) => `
      <tbody>
        <tr class="group"><th colspan="7" style="color:${stateColourCss(group.colourOf)}">${esc(group.label)} ${group.count}
          ${group.id === "sleeping" ? `<button class="fold" data-sleeping>${unfolded.sleeping ? "hide" : "show"}</button>` : ""}</th></tr>
        ${rows.map((a) => {
          const subagents = agents.filter((c) => c.parentSessionId === a.sessionId).length;
          const colour = stateColourCss(a.state);
          return `
          <tr data-id="${esc(a.sessionId)}"${a.sessionId === selected ? ' class="sel"' : ""}>
            <td style="color:${colour}"><i style="background:${colour}"></i>${esc(a.state)}${a.waitingInferred ? "?" : ""}
              <span class="dim">${dur(a.stateAgeS)}</span></td>
            <td>${esc(a.source)}</td>
            <td>${a.isSubagent ? '<span class="dim">&#8627; </span>' : ""}${a.unread ? '<b class="unread" title="unread">&#9679;</b> ' : ""}${a.account && !a.isSubagent ? `<span class="dim">${esc(a.account)} &middot; </span>` : ""}${esc(a.name)}
              ${subagents ? `<button class="fold" data-fold title="subagents">+${subagents}</button>` : ""}
              <button class="rename" data-rename title="rename">&#9998;</button>
              ${a.why ? `<div style="color:${colour}">${esc(a.why)}</div>` : a.subtitle ? `<div class="dim">${esc(a.subtitle)}</div>` : ""}</td>
            <td>${esc(a.repo ?? "")}${a.gitBranch ? `<div class="dim">${esc(a.gitBranch)}</div>` : ""}</td>
            <td>${esc(a.model ?? "")}</td>
            <td>${tokens(a.tokensIn + a.tokensOut)}</td>
            <td class="dim">${ago(a.lastEventAt)}</td>
          </tr>`;
        })
        .join("")}</tbody>`).join("")}
    </table>`;
}
