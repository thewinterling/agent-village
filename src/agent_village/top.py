"""`agent-top`: the village as a btop-style terminal view.

A client of the running daemon, not a second daemon: it reads the same `/api/world` and
`/api/agents/<id>` the browser does and acts through the same control endpoints, so names,
the "what happened" summary, prompts, renames, stop and dismiss all behave exactly as they do
in the web UI. Standard library only - `curses` for the screen, `urllib` for the API.
"""

from __future__ import annotations

import argparse
import curses
import json
import math
import textwrap
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Container, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: The one copy of the colours, shared with the web build.
STATE_COLOUR = {
    state: int(colour[1:], 16)
    for state, colour in json.loads(Path(__file__).with_name("state_colours.json").read_text(encoding="utf-8")).items()
}

ACTION_KEYS = "space subagents  z sleeping  p prompt  r rename  s stop  d dismiss  q quit"
#: The key hint per focus: the list picks whose chat the details pane shows, enter moves into it.
KEYS = {
    False: "↑↓ select  enter read chat  " + ACTION_KEYS,
    True: "↑↓ scroll  PgUp/PgDn page  esc/← back to list  " + ACTION_KEYS,
}
POLL_S = 1.0
DETAIL_POLL_S = 3.0
#: Same pace as the web strip; the series moves a minute at a time.
USAGE_POLL_S = 15.0
#: Rows the token chart gets, eight bar heights each.
CHART_H = 2


# -- talking to the daemon ------------------------------------------------------------------


class Daemon:
    """The daemon's HTTP API. Every failure comes back as `RuntimeError` with a readable reason."""

    def __init__(self, url: str) -> None:
        self.url = url.rstrip("/")
        self._token: str | None = None

    def _call(self, request: urllib.request.Request) -> Any:
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            try:
                reason = json.load(error).get("error")
            except (ValueError, AttributeError):
                reason = None
            raise RuntimeError(reason or f"request failed ({error.code})") from error
        except (urllib.error.URLError, OSError) as error:
            raise RuntimeError(f"daemon unreachable at {self.url}") from error

    def get(self, path: str) -> Any:
        return self._call(urllib.request.Request(self.url + path))

    def post(self, path: str, payload: dict | None = None) -> Any:
        if self._token is None:
            self._token = self.get("/api/session")["token"]
        request = urllib.request.Request(
            self.url + path,
            data=json.dumps(payload or {}).encode(),
            method="POST",
            # No Origin header: the daemon reads that as a non-browser client, which this is.
            headers={"content-type": "application/json", "x-village-token": self._token},
        )
        try:
            return self._call(request)
        except RuntimeError:
            self._token = None  # a restarted daemon has a new one; the next attempt fetches it
            raise

    def act(self, session_id: str, action: str, payload: dict | None = None) -> Any:
        return self.post(f"/api/agents/{urllib.request.quote(session_id, safe='')}/{action}", payload)

    def detail(self, session_id: str) -> dict:
        return self.get(f"/api/agents/{urllib.request.quote(session_id, safe='')}")


# -- what goes on screen, kept free of curses so it can be tested ---------------------------


def visible_rows(
    agents: Sequence[dict],
    groups: Sequence[dict],
    expanded: Container[str] = (),
    sleeping_open: bool = False,
    selected: str | None = None,
) -> list[dict]:
    """The rows of the list: a group (it has a `label`) followed by its agents, in the daemon's order.

    Subagents are folded into their parent and the sleeping group is collapsed until opened.
    The selected agent is always there, so reading a result cannot make its row vanish.
    """
    ids = {a["sessionId"] for a in agents}

    def shown(agent: dict) -> bool:
        if agent["sessionId"] == selected:
            return True
        parent = agent.get("parentSessionId")
        if parent in ids and parent not in expanded:
            return False
        return sleeping_open or agent.get("group") != "sleeping"

    rows: list[dict] = []
    for group in groups:
        if group["count"]:
            rows.append(group)
            rows += [a for a in agents if a.get("group") == group["id"] and shown(a)]
    known = {g["id"] for g in groups}
    return rows + [a for a in agents if a.get("group") not in known]


def dur(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s // 3600}h{(s % 3600) // 60:02d}m"


def tokens(n: int) -> str:
    return f"{n / 1e6:.1f}M" if n >= 1e6 else f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def ago(iso: str | None, now: datetime | None = None) -> str:
    if not iso:
        return ""
    seconds = ((now or datetime.now(UTC)) - datetime.fromisoformat(iso)).total_seconds()
    return "just now" if seconds < 1 else f"{dur(seconds)} ago"


BLOCKS = " ▁▂▃▄▅▆▇█"


def chart(buckets: list[dict], width: int, height: int = CHART_H) -> list[str]:
    """Tokens per bucket as block-character bars, newest on the right, top row first.

    Square root scale, like the web strip, so one compaction does not flatten everything else.
    """
    shown = buckets[-width:] if width > 0 else []
    spent = [int(b.get("in") or 0) + int(b.get("out") or 0) for b in shown]
    peak = max(spent, default=0)
    levels = [0 if not t else max(1, round(math.sqrt(t / peak) * height * 8)) for t in spent]
    return [
        "".join(BLOCKS[min(8, max(0, level - row * 8))] for level in levels).rjust(width)
        for row in reversed(range(height))
    ]


def usage_caption(usage: dict, width: int) -> str:
    shown = (usage.get("buckets") or [])[-width:] if width > 0 else []
    total = sum(int(b.get("in") or 0) + int(b.get("out") or 0) for b in shown)
    if not total:
        return "no token usage in the last few hours"
    return f"{tokens(total)} tokens / {dur(len(shown) * int(usage.get('bucketS') or 60))}"


def stats_line(stats: dict) -> str:
    return (
        f"{stats.get('turns', 0)} turns  {stats.get('toolCalls', 0)} tool calls  "
        f"{stats.get('benchVisits', 0)} bench visits  {stats.get('failures', 0)} failures  today"
    )


def fit(text: str, width: int) -> str:
    """Pad or cut to exactly `width` columns.

    shortcut: counts code points, not terminal cells, so a wide emoji in a name shifts the row
    by a column; upgrade to `wcwidth` if that ever shows up in practice.
    """
    if width <= 0:
        return ""
    return text.ljust(width) if len(text) <= width else text[: width - 1] + "…"


#: (header, width) per column. Width 0 means "whatever is left", and only the name gets that.
COLUMNS = (
    ("STATE", 11),
    ("SRC", 6),
    ("AGE", 7),
    ("NAME", 0),
    ("REPO", 22),
    ("MODEL", 16),
    ("TOK", 7),
    ("SEEN", 12),
)


def column_widths(total: int) -> list[int]:
    fixed = sum(w for _, w in COLUMNS) + len(COLUMNS) - 1
    return [w or max(12, total - fixed) for _, w in COLUMNS]


def row_cells(agent: dict, now: datetime | None = None, subagents: int = 0) -> list[str]:
    state = agent.get("state", "") + ("?" if agent.get("waitingInferred") else "")
    mark = "● " if agent.get("unread") else "↳ " if agent.get("isSubagent") else ""
    if agent.get("account") and not agent.get("isSubagent"):
        mark += f"{agent['account']} · "
    name = mark + (f"+{subagents} " if subagents else "") + (agent.get("name") or agent.get("sessionId", ""))
    repo = agent.get("repo") or ""
    if agent.get("gitBranch"):
        repo = f"{repo}:{agent['gitBranch']}" if repo else agent["gitBranch"]
    return [
        state,
        agent.get("source") or "",
        dur(agent.get("stateAgeS") or 0),
        name,
        repo,
        agent.get("model") or "",
        tokens(int(agent.get("tokensIn") or 0) + int(agent.get("tokensOut") or 0)),
        ago(agent.get("lastEventAt"), now),
    ]


def format_row(cells: list[str], widths: list[int]) -> str:
    return " ".join(fit(cell, width) for cell, width in zip(cells, widths, strict=True))


def detail_lines(d: dict, width: int) -> list[tuple[str, str]]:
    """The drawer as `(style, text)` lines: `title`, `dim`, `head`, `state` or `` for plain."""
    width = max(20, width)
    out: list[tuple[str, str]] = []

    def para(text: str, style: str = "", indent: str = "") -> None:
        for line in textwrap.wrap(text, width, initial_indent=indent, subsequent_indent=" " * len(indent)) or [""]:
            out.append((style, line))

    para(d.get("name") or d.get("sessionId", ""), "title")
    if d.get("subtitle"):
        para(d["subtitle"], "dim")
    chips = [f"{d.get('state')}{' (inferred)' if d.get('waitingInferred') else ''} · {dur(d.get('stateAgeS') or 0)}"]
    chips += [c for c in (d.get("account"), d.get("source"), d.get("model")) if c]
    if d.get("isSubagent"):
        chips.append(f"subagent: {d['agentType']}" if d.get("agentType") else "subagent")
    out.append(("state", "  ".join(chips)))
    if d.get("why"):
        para(d["why"], "state")

    if d.get("prLinks"):
        out += [("", ""), ("head", f"MERGE REQUESTS ({len(d['prLinks'])})")]
        for p in d["prLinks"]:
            out.append(("", f"  {'!' + str(p['number']) if p.get('number') else 'MR'}  {p.get('url')}"))

    narrative = d.get("narrative") or []
    if narrative:
        out += [("", ""), ("head", f"WHAT HAPPENED ({len(narrative)} turn{'s' if len(narrative) != 1 else ''})")]
        for turn in narrative:
            para(turn.get("ask") or "", "", "▸ ")
            para(turn.get("outcome") or "still working on it…", "dim" if not turn.get("outcome") else "", "  ")
            meta = [
                datetime.fromisoformat(turn["at"]).astimezone().strftime("%H:%M") if turn.get("at") else "",
                f"{turn['toolCalls']} tool calls" if turn.get("toolCalls") else "",
            ]
            if any(meta):
                out.append(("dim", "  " + " · ".join(m for m in meta if m)))
    elif d.get("lastPrompt"):
        out += [("", ""), ("head", "LAST PROMPT")]
        para(d["lastPrompt"], "", "  ")

    if d.get("resumeCommand"):
        out += [("", ""), ("head", "RESUME"), ("", "  " + d["resumeCommand"])]
    if not d.get("canPrompt") and d.get("promptBlockedReason"):
        out += [("", "")]
        para("prompt: " + d["promptBlockedReason"], "dim")
    if not d.get("canStop") and d.get("stopBlockedReason"):
        para("stop: " + d["stopBlockedReason"], "dim")
    out += [("", ""), ("dim", d.get("sessionId", ""))]
    return out


def xterm256(rgb: int) -> int:
    """Nearest colour in the xterm 6x6x6 cube, for terminals that cannot redefine colours."""
    levels = (0, 95, 135, 175, 215, 255)

    def nearest(v: int) -> int:
        return min(range(6), key=lambda i: abs(levels[i] - v))

    r, g, b = (rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF
    return 16 + 36 * nearest(r) + 6 * nearest(g) + nearest(b)


# -- the screen -----------------------------------------------------------------------------


class Top:
    #: Parents whose subagents are unfolded, and whether the sleeping group is.
    expanded: frozenset[str] = frozenset()
    sleeping_open = False
    groups: Sequence[dict] = ()

    def __init__(self, screen: curses.window, daemon: Daemon) -> None:
        self.screen = screen
        self.daemon = daemon
        self.agents: list[dict] = []
        self.stats: dict = {}
        self.usage: dict = {}
        self.selected: str | None = None
        self.detail: dict | None = None
        self.focus_detail = False
        self.detail_scroll = 0
        self.detail_h = 10
        self.status = "connecting…"
        self.note = ""
        self._next_poll = 0.0
        self._next_detail = 0.0
        self._next_usage = 0.0
        self._init_colours()

    def _init_colours(self) -> None:
        self.colour: dict[str, int] = {}
        if not curses.has_colors():
            return
        curses.start_color()
        curses.use_default_colors()
        many = curses.COLORS >= 256
        for i, (state, rgb) in enumerate(STATE_COLOUR.items(), start=1):
            curses.init_pair(i, xterm256(rgb) if many else curses.COLOR_CYAN, -1)
            self.colour[state] = curses.color_pair(i)
        curses.init_pair(20, 244 if many else curses.COLOR_WHITE, -1)
        self.colour["dim"] = curses.color_pair(20)
        curses.init_pair(21, 75 if many else curses.COLOR_BLUE, -1)
        self.colour["frame"] = curses.color_pair(21)

    # -- data --

    def poll(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now >= self._next_poll:
            self._next_poll = now + POLL_S
            try:
                world = self.daemon.get("/api/world")
                self.agents = world.get("agents") or []
                self.groups = world.get("groups") or []
                self.stats = world.get("stats") or {}
                self.status = "live"
            except RuntimeError as error:
                self.status = str(error)
            if self.current() is None:
                ids = self.visible_ids()
                self.selected = ids[0] if ids else None
        if now >= self._next_usage:
            self._next_usage = now + USAGE_POLL_S
            try:
                self.usage = self.daemon.get("/api/usage")
            except RuntimeError:
                pass  # keep the last series; the header already says the daemon is unreachable
        if self.selected and (force or now >= self._next_detail):
            self._next_detail = now + DETAIL_POLL_S
            try:
                self.detail = self.daemon.detail(self.selected)
            except RuntimeError as error:
                self.detail = {"sessionId": self.selected, "name": "(unavailable)", "subtitle": str(error)}

    def rows(self) -> list[dict]:
        return visible_rows(self.agents, self.groups, self.expanded, self.sleeping_open, self.selected)

    def visible_ids(self) -> list[str]:
        return [r["sessionId"] for r in self.rows() if "sessionId" in r]

    def current(self) -> dict | None:
        return next((a for a in self.agents if a["sessionId"] == self.selected), None)

    # -- drawing --

    def draw(self) -> None:
        s = self.screen
        s.erase()
        height, width = s.getmaxyx()
        if height < 12 or width < 40:
            s.addstr(0, 0, fit("window too small", width - 1))
            s.refresh()
            return

        self._header(width)
        # The usage footer only once there is room for it next to a usable list.
        foot_h = CHART_H + 3 if height >= 18 else 0
        body_h = height - 2 - foot_h
        list_h = max(5, body_h * 2 // 5)
        self._box(1, 0, list_h, width, f" agents ({len(self.agents)}) ", not self.focus_detail)
        self._table(2, 1, list_h - 2, width - 2)
        self._box(1 + list_h, 0, body_h - list_h, width, " details ", self.focus_detail)
        self._detail(2 + list_h, 2, body_h - list_h - 2, width - 4)
        if foot_h:
            self._footer(1 + body_h, width, foot_h)
        s.addstr(height - 1, 0, fit(self.note or KEYS[self.focus_detail], width - 1), self.colour.get("dim", 0))
        s.refresh()

    def _header(self, width: int) -> None:
        s = self.screen
        s.addstr(0, 0, " Agent Village ", curses.A_BOLD | curses.A_REVERSE)
        x = 16
        for group in self.groups:
            if group["count"] and x < width - 20:
                label = f" ● {group['label']} {group['count']} "
                s.addstr(0, x, label, self.colour.get(group["colourOf"], 0))
                x += len(label)
        status = f" {self.status} "
        live = self.status == "live"
        s.addstr(
            0,
            max(x, width - len(status) - 1),
            fit(status, width - x - 1),
            self.colour["done" if live else "failed"] if self.colour else 0,
        )

    def _footer(self, y: int, width: int, h: int) -> None:
        s = self.screen
        inner = width - 4
        self._box(y, 0, h, width, " usage ")
        caption = usage_caption(self.usage, inner)[:inner]
        s.addstr(y + 1, 2, fit(stats_line(self.stats), max(0, inner - len(caption) - 2)), self.colour.get("dim", 0))
        s.addstr(y + 1, 2 + inner - len(caption), caption, self.colour.get("dim", 0))
        for i, row in enumerate(chart(self.usage.get("buckets") or [], inner)):
            s.addstr(y + 2 + i, 2, row, self.colour.get("frame", 0))

    def _box(self, y: int, x: int, h: int, w: int, title: str, active: bool = True) -> None:
        # Drawn by hand: `border()` takes single-byte characters only, so no rounded corners.
        frame = self.colour.get("frame" if active else "dim", 0)
        s = self.screen
        s.addstr(y, x, "╭" + "─" * (w - 2) + "╮", frame)
        for row in range(y + 1, y + h - 1):
            s.addstr(row, x, "│", frame)
            s.addstr(row, x + w - 1, "│", frame)
        s.addstr(y + h - 1, x, "╰" + "─" * (w - 2) + "╯", frame)
        s.addstr(y, x + 2, title, frame | curses.A_BOLD)

    def _table(self, y: int, x: int, h: int, w: int) -> None:
        s = self.screen
        widths = column_widths(w)
        s.addstr(y, x, format_row([c for c, _ in COLUMNS], widths), curses.A_BOLD | self.colour.get("dim", 0))
        rows = h - 1
        if not self.agents:
            s.addstr(y + 1, x, fit("nobody in the village.", w), self.colour.get("dim", 0))
            return
        lines = self.rows()
        at = next((i for i, r in enumerate(lines) if r.get("sessionId") == self.selected), 0)
        top = max(0, min(at - rows // 2, len(lines) - rows))
        now = datetime.now(UTC)
        subagents = Counter(a.get("parentSessionId") for a in self.agents)
        for i, agent in enumerate(lines[top : top + rows]):
            if "label" in agent:
                folded = "  (z to show)" if agent["id"] == "sleeping" and not self.sleeping_open else ""
                title = f"{agent['label']} {agent['count']}{folded}"
                s.addstr(y + 1 + i, x, fit(title, w), curses.A_BOLD | self.colour.get(agent["colourOf"], 0))
                continue
            line = format_row(row_cells(agent, now, subagents[agent["sessionId"]]), widths)
            chosen = agent["sessionId"] == self.selected
            attr = curses.A_REVERSE if chosen else 0
            s.addstr(y + 1 + i, x, line, attr)
            # The state cell in its colour, the way the web list draws a coloured dot.
            s.addstr(
                y + 1 + i, x, fit(row_cells(agent, now)[0], widths[0]), attr | self.colour.get(agent.get("state"), 0)
            )

    def _detail(self, y: int, x: int, h: int, w: int) -> None:
        if not self.detail:
            self.screen.addstr(y, x, "loading…", self.colour.get("dim", 0))
            return
        lines = detail_lines(self.detail, w)
        self.detail_h = h
        self.detail_scroll = max(0, min(self.detail_scroll, len(lines) - h))
        styles = {
            "title": curses.A_BOLD,
            "dim": self.colour.get("dim", 0),
            "head": curses.A_BOLD | self.colour.get("dim", 0),
            "state": self.colour.get(self.detail.get("state"), 0),
        }
        for i, (style, text) in enumerate(lines[self.detail_scroll : self.detail_scroll + h]):
            self.screen.addstr(y + i, x, fit(text, w), styles.get(style, 0))

    # -- input --

    def ask(self, label: str, initial: str = "") -> str | None:
        """A one-line editor on the bottom row. Enter returns the text, Esc returns None."""
        curses.curs_set(1)
        self.screen.timeout(-1)
        text = list(initial)
        try:
            while True:
                height, width = self.screen.getmaxyx()
                shown = label + "".join(text)
                self.screen.move(height - 1, 0)
                self.screen.clrtoeol()
                self.screen.addstr(height - 1, 0, shown[-(width - 1) :])
                self.screen.refresh()
                key = self.screen.get_wch()
                if key in ("\n", "\r", curses.KEY_ENTER):
                    return "".join(text)
                if key == "\x1b":
                    return None
                if key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                    if text:
                        text.pop()
                elif key == "\x15":  # Ctrl-U, as in a shell
                    text.clear()
                elif isinstance(key, str) and key.isprintable():
                    text.append(key)
        finally:
            curses.curs_set(0)
            self.screen.timeout(int(POLL_S * 1000 / 4))

    def act(self, action: str, payload: dict | None = None, done: str = "") -> None:
        agent = self.current()
        if not agent:
            return
        try:
            self.daemon.act(agent["sessionId"], action, payload)
            self.note = done
        except RuntimeError as error:
            self.note = f"{action}: {error}"
        self.poll(force=True)

    def handle(self, key: int | str) -> bool:
        """One keypress. False means quit."""
        going = self._handle(key)
        # A key pressed inside the pane means you are looking at it. Being on screen does not.
        agent = self.current()
        if going and self.focus_detail and agent and agent.get("unread"):
            self.act("read", done=self.note)
        return going

    def _handle(self, key: int | str) -> bool:
        ids = self.visible_ids()
        at = ids.index(self.selected) if self.selected in ids else 0
        agent = self.current()
        self.note = ""
        match key:
            case "q" | "Q":
                return False
            case "\x1b" | curses.KEY_LEFT | "h":
                self.focus_detail = False
            case "\n" | "\r" | curses.KEY_ENTER | curses.KEY_RIGHT | "l":
                self.focus_detail = True
            # Inside the details pane the arrows scroll the chat; the selection stays put.
            case curses.KEY_UP | "k" if self.focus_detail:
                self.detail_scroll = max(0, self.detail_scroll - 1)
            case curses.KEY_DOWN | "j" if self.focus_detail:
                self.detail_scroll += 1
            case curses.KEY_PPAGE | "b" if self.focus_detail:
                self.detail_scroll = max(0, self.detail_scroll - self.detail_h)
            case curses.KEY_NPAGE | " " if self.focus_detail:
                self.detail_scroll += self.detail_h
            case curses.KEY_HOME | "g" if self.focus_detail:
                self.detail_scroll = 0
            case curses.KEY_END | "G" if self.focus_detail:
                self.detail_scroll = 1 << 30  # clamped to the last page when drawn
            case curses.KEY_UP | "k":
                self._select(ids, at - 1)
            case curses.KEY_DOWN | "j":
                self._select(ids, at + 1)
            case curses.KEY_HOME | "g":
                self._select(ids, 0)
            case curses.KEY_END | "G":
                self._select(ids, len(ids) - 1)
            case " " if agent:
                self.expanded ^= {agent.get("parentSessionId") or agent["sessionId"]}
            case "z":
                self.sleeping_open = not self.sleeping_open
            case "p" if agent:
                text = self.ask(f"prompt {fit(agent['name'], 30).rstrip()} > ")
                if text and text.strip():
                    self.act(
                        "prompt", {"text": text.strip()}, "sent. the agent picks it up when it next reads its input."
                    )
            case "r" if agent:
                name = self.ask("rename (empty for the generated name) > ", agent.get("customTitle") or agent["name"])
                if name is not None:
                    self.act("rename", {"title": name}, "renamed.")
                    self._next_detail = 0
            case "s" if agent:
                if self.ask(f"stop {fit(agent['name'], 40).rstrip()}? Ctrl-C to the process [y/N] ") in ("y", "Y"):
                    self.act("stop", done="signal sent. resume with: claude --resume " + agent["sessionId"])
            case "d" if agent:
                if self.ask(f"dismiss {fit(agent['name'], 40).rstrip()} from view? [y/N] ") in ("y", "Y"):
                    self.act("dismiss", done="dismissed.")
        return True

    def _select(self, ids: list[str], index: int) -> None:
        if ids:
            self.selected = ids[max(0, min(index, len(ids) - 1))]
            self.detail, self.detail_scroll, self._next_detail = None, 0, 0

    def run(self) -> None:
        curses.curs_set(0)
        self.screen.keypad(True)
        self.screen.timeout(int(POLL_S * 1000 / 4))
        while True:
            self.poll()
            self.draw()
            try:
                key = self.screen.get_wch()
            except curses.error:
                continue  # timed out, nothing pressed
            if key == curses.KEY_RESIZE:
                continue
            if not self.handle(key):
                return


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Watch and steer the village from the terminal.")
    parser.add_argument("--url", default="http://127.0.0.1:8847", help="where villaged is listening")
    args = parser.parse_args(argv)
    # Esc should close a pane now, not after curses' default one-second wait for an escape sequence.
    curses.set_escdelay(25)
    curses.wrapper(lambda screen: Top(screen, Daemon(args.url)).run())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
