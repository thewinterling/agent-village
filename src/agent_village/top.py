"""`agent-top`: the village as a btop-style terminal view.

A client of the running daemon, not a second daemon: it reads the same `/api/world` and
`/api/agents/<id>` the browser does and acts through the same control endpoints, so names,
the session's output, renames, stop and dismiss all behave exactly as they do in the web UI. The
one thing that skips the daemon is an open chat: that is the agent's own tmux pane, see terminal.py.
Standard library only - `curses` for the screen, `urllib` for the API.
"""

from __future__ import annotations

import argparse
import contextlib
import curses
import glob
import json
import math
import os
import re
import select
import shutil
import sys
import textwrap
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from .control import background_job
from .screen import Line, nearest_256
from .terminal import Frame, Terminal

#: The header's counts, most urgent first. Kept in step with `STATE_ORDER` in web/src/hud.ts.
STATE_ORDER = ("waiting", "blocked", "working", "thinking", "compacting", "done", "sleeping")

NEEDS_YOU = ("waiting", "blocked")
MID_TURN = (*NEEDS_YOU, "working", "thinking", "compacting")
#: States in which Claude sits at its prompt with nothing to do.
IDLE = ("done", "sleeping", "spawning")

#: Kept in step with `STATE_COLOUR` in web/src/zones.ts.
STATE_COLOUR = {
    "spawning": 0xC3CAD8,
    "thinking": 0xB0B4FF,
    "working": 0x8FC4FF,
    "waiting": 0xFFD089,
    "blocked": 0xFF9AA2,
    "compacting": 0xD2A8FF,
    "done": 0x87E6B0,
    "sleeping": 0x7E86B5,
    "gone": 0x6A7183,
}

#: The list's last row, which starts a session instead of opening one. Selected like an agent.
NEW = "new"
NEW_ROW = "+ new claude session"
ACTION_KEYS = "n new  r rename  s stop  d dismiss  u usage  q quit"
LIST_KEYS = "alt + ↑↓ select  → open chat  " + ACTION_KEYS
CHAT_KEYS = "alt + ← list  ↑↓ other agent  " + ACTION_KEYS
#: What the keys without alt do in an open chat: they are Claude's, except for paging.
LIVE_KEYS = "PgUp/PgDn scroll  the rest goes to Claude    " + CHAT_KEYS
SCROLLED_KEYS = "PgUp/PgDn scroll  type to return to now    " + CHAT_KEYS
READ_ONLY_KEYS = "↑↓ PgUp/PgDn Home/End scroll    " + CHAT_KEYS
#: Has the terminal mark pastes, so a pasted newline is text and not enter. "h" on, "l" off.
BRACKETED_PASTE = "\x1b[?2004{}"
#: The screen runs in raw mode, so this is a key like any other and reaches Claude in a chat.
CTRL_C = "\x03"
ENTER = ("\n", "\r", curses.KEY_ENTER)
POLL_S = 1.0
#: How long one wait for a key lasts, so the screen keeps refreshing while nobody types.
TICK_MS = 250
#: How often an open chat is redrawn, and how soon after a key, so typing does not feel delayed.
LIVE_S = 0.1
ECHO_S = 0.02
#: Alt marks a key as agent-top's own, in the list and in a chat, where Claude has the plain ones.
ALT_UP, ALT_DOWN, ALT_RIGHT, ALT_LEFT = (b"\x1b[1;3" + arrow for arrow in (b"A", b"B", b"C", b"D"))
#: What curses calls them.
ALT_ARROW_NAMES = {b"kUP3": ALT_UP, b"kDN3": ALT_DOWN, b"kRIT3": ALT_RIGHT, b"kLFT3": ALT_LEFT}
ALT_N, ALT_R, ALT_S, ALT_D, ALT_U, ALT_Q = ALT_LETTERS = tuple(b"\x1b" + bytes([c]) for c in b"nrsduq")
#: The ones a live chat keeps. There is nothing further right, so Claude gets that arrow.
OURS = re.compile(rb"\x1b(?:\[1;3[ABD]|[nrsduq])")
LEFTS = re.compile(rb"(?:\x1b[\[O]D)+")
PAGE_UP, PAGE_DOWN = b"\x1b[5~", b"\x1b[6~"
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
        return self._call(request)

    def act(self, session_id: str, action: str, payload: dict | None = None) -> Any:
        return self.post(f"/api/agents/{urllib.request.quote(session_id, safe='')}/{action}", payload)

    def detail(self, session_id: str) -> dict:
        return self.get(f"/api/agents/{urllib.request.quote(session_id, safe='')}")


# -- what goes on screen, kept free of curses so it can be tested ---------------------------


def order(agents: list[dict]) -> list[dict]:
    """Last active first. Those in the middle of a turn are active now, so they lead, newest session first.

    Those are not told apart by their last event: with two at work it changes hands every second, and
    so would their rows.

    Leaves out dismissed and ended ones, which the daemon keeps a moment longer for the village to show
    them leave. Also leftovers: no prompt was ever sent and no process is behind them, as after `/clear`.
    """
    shown = [a for a in agents if a.get("state") != "gone" and (a.get("lastPrompt") or a.get("pid"))]

    def recency(agent: dict) -> tuple:
        now = agent.get("state") in MID_TURN
        return now, "" if now else agent.get("lastEventAt") or "", agent.get("spawnedAt") or "", agent["sessionId"]

    return sorted(shown, key=recency, reverse=True)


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


#: What a narrow table gives up first, so the name keeps at least `MIN_NAME` columns.
DROP_ORDER = ("SEEN", "TOK", "MODEL", "SRC", "REPO")
MIN_NAME = 18


def column_widths(total: int) -> list[int]:
    """A width per column, 0 for the ones there is no room for."""
    widths = dict(COLUMNS)
    drop = iter(DROP_ORDER)
    while (left := total - sum(w + 1 for w in widths.values() if w)) < MIN_NAME and (column := next(drop, None)):
        widths[column] = 0
    return [max(MIN_NAME, left) if name == "NAME" else width for name, width in widths.items()]


def row_cells(agent: dict, now: datetime | None = None) -> list[str]:
    state = agent.get("state", "") + ("?" if agent.get("waitingInferred") else "")
    name = ("↳ " if agent.get("isSubagent") else "") + (agent.get("name") or agent.get("sessionId", ""))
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
    return " ".join(fit(cell, width) for cell, width in zip(cells, widths, strict=True) if width)


#: Span styles for the drawer's own lines, in the same shape as the terminal's (see screen.py).
DIM = {"fg": 244}
HEAD = {"b": 1, "fg": 244}


def wrap(line: Line, width: int) -> list[Line]:
    """Cut a styled line into rows of at most `width` columns, keeping each span's style."""
    rows: list[Line] = [[]]
    room = width
    for span in line:
        text = span["t"].expandtabs(4)
        while text:
            if not room:
                rows.append([])
                room = width
            rows[-1].append({**span, "t": text[:room]})
            room -= len(text[:room])
            text = text[len(rows[-1][-1]["t"]) :]
    return rows


def fold(line: Line, width: int) -> list[Line]:
    """`wrap`, but a horizontal rule is cut: it is as wide as the agent's own terminal, and would double up."""
    rows = wrap(line, width)
    return rows[:1] if line and line[0]["t"].startswith("───") else rows


def input_view(text: str, at: int, width: int, height: int) -> tuple[list[str], int, int]:
    """A text field as rows, scrolled so the cursor shows, plus the cursor's row and column."""
    text = "❯ " + text
    rows = [text[i : i + width] for i in range(0, len(text) + 1, width)]  # + 1: the cursor needs a cell too
    y, x = divmod(at + 2, width)
    top = max(0, y - height + 1)
    return rows[top : top + height], y - top, x


def edit(text: str, at: int, key: int | str | bytes | None) -> tuple[str, int]:
    """A text field after one keypress: its text and cursor. Keys that do not edit change nothing."""
    match key:
        case curses.KEY_LEFT:
            return text, max(0, at - 1)
        case curses.KEY_RIGHT:
            return text, min(len(text), at + 1)
        case curses.KEY_HOME | "\x01":  # Ctrl-A, Ctrl-E, Ctrl-U and Ctrl-W, as in a shell
            return text, 0
        case curses.KEY_END | "\x05":
            return text, len(text)
        case "\x15":
            return "", 0
        case "\x17":
            before = text[:at].rstrip()
            before = before[: before.rfind(" ") + 1]
            return before + text[at:], len(before)
        case curses.KEY_BACKSPACE | "\x7f" | "\b" if at:
            return text[: at - 1] + text[at:], at - 1
        case curses.KEY_DC:
            return text[:at] + text[at + 1 :], at
        case str() if key.isprintable():
            return text[:at] + key + text[at:], at + len(key)
    return text, at


def complete_folder(text: str) -> str:
    """What tab makes of a half-typed folder: as much as all the matches agree on, as in a shell."""
    matches = glob.glob(glob.escape(os.path.expanduser(text)) + "*/")
    return os.path.commonprefix(matches) or text


def detail_lines(d: dict, width: int) -> list[Line]:
    """The drawer as styled lines: who the agent is, then its terminal, newest at the bottom."""
    width = max(20, width)
    out: list[Line] = []

    def para(text: str, style: dict | None = None, indent: str = "") -> None:
        for line in textwrap.wrap(text, width, initial_indent=indent, subsequent_indent=" " * len(indent)) or [""]:
            out.append([{"t": line, **(style or {})}])

    para(d.get("name") or d.get("sessionId", ""), {"b": 1})
    if d.get("subtitle"):
        para(d["subtitle"], DIM)
    chips = [f"{d.get('state')}{' (inferred)' if d.get('waitingInferred') else ''} · {dur(d.get('stateAgeS') or 0)}"]
    chips += [c for c in (d.get("source"), d.get("model")) if c]
    if d.get("isSubagent"):
        chips.append(f"subagent: {d['agentType']}" if d.get("agentType") else "subagent")
    rgb = STATE_COLOUR.get(d.get("state") or "")
    para("  ".join(chips), {"fg": xterm256(rgb)} if rgb is not None else None)

    if d.get("prLinks"):
        out += [[], [{"t": f"MERGE REQUESTS ({len(d['prLinks'])})", **HEAD}]]
        for p in d["prLinks"]:
            para(f"  {'!' + str(p['number']) if p.get('number') else 'MR'}  {p.get('url')}")
    if d.get("resumeCommand"):
        out += [[], [{"t": "RESUME", **HEAD}]]
        para("  " + d["resumeCommand"])
    if not d.get("canPrompt") and d.get("promptBlockedReason"):
        out.append([])
        para("prompt: " + d["promptBlockedReason"], DIM)
    if not d.get("canStop") and d.get("stopBlockedReason"):
        para("stop: " + d["stopBlockedReason"], DIM)
    out += [[], [{"t": d.get("sessionId", ""), **DIM}]]

    screen = d.get("screen") or {}
    if screen.get("lines"):
        head = "TERMINAL" if screen.get("source") == "tmux" else "TERMINAL (rebuilt from the transcript)"
        out.append([])
        para(head, HEAD)
        for line in screen["lines"]:
            out += fold(line, width)
    elif d.get("lastPrompt"):
        out += [[], [{"t": "LAST PROMPT", **HEAD}]]
        para(d["lastPrompt"], None, "  ")
    return out


def xterm256(rgb: int) -> int:
    """Nearest colour in the xterm 6x6x6 cube, for terminals that cannot redefine colours."""
    return nearest_256((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF)


# -- the screen -----------------------------------------------------------------------------


class Top:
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
        #: Keep the newest terminal output in view, the way a terminal does.
        self.follow = True
        #: The token chart along the bottom. Off by default so the chat gets the rows; `u` toggles.
        self.show_usage = False
        #: The open chat's tmux pane, or None when it can only be read. And its scrollback as it
        #: was when scrolling up began, so the text holds still while you read.
        self.terminal: Terminal | None = None
        self.history: list[Line] = []
        self.alternate = False
        self.detail_h = 10
        #: The scroll position that shows the newest line, as of the last draw.
        self.detail_bottom = 0
        self._pairs: dict[tuple[int, int], int] = {}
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
                self.agents = order(world.get("agents") or [])
                self.stats = world.get("stats") or {}
                self.status = "live"
            except RuntimeError as error:
                self.status = str(error)
            ids = self._ids()
            # An open chat stays on its agent even when that one leaves, or keys would go to another.
            if self.selected not in ids and not self.focus_detail:
                self.selected = self.detail = None
                self._select(ids, 0)
            if self.focus_detail and not self.terminal:
                self._attach()
            elif self.terminal:
                # The session behind a terminal changes: a new one is not known yet, and `/clear` starts over.
                mine = [a for a in self.agents if a.get("pid") == self.terminal.pid and not a.get("isSubagent")]
                if mine:
                    self.selected = max(mine, key=lambda a: a.get("lastEventAt") or "")["sessionId"]
        if now >= self._next_usage:
            self._next_usage = now + USAGE_POLL_S
            try:
                self.usage = self.daemon.get("/api/usage")
            except RuntimeError:
                pass  # keep the last series; the header already says the daemon is unreachable
        if self.selected not in (None, NEW) and not self.terminal and (force or now >= self._next_detail):
            self._next_detail = now + POLL_S
            try:
                self.detail = self.daemon.detail(self.selected)
            except RuntimeError as error:
                self.detail = {"sessionId": self.selected, "name": "(unavailable)", "subtitle": str(error)}

    def _ids(self) -> list[str]:
        """What can be selected: every agent, and in the list the row for a new session."""
        return [a["sessionId"] for a in self.agents] + ([] if self.focus_detail else [NEW])

    def current(self) -> dict | None:
        return next((a for a in self.agents if a["sessionId"] == self.selected), None)

    def _attach(self) -> None:
        """Open the selected agent's own terminal, if it has one."""
        self.terminal = self._terminal_of(self.current() or {})

    def _open_chat(self) -> None:
        """Open the selected agent's chat, one that runs in the background included.

        `poll` keeps trying `_attach`, but not this: each try starts a process.
        """
        self._detach()
        self._attach()
        claude = shutil.which("claude")
        if self.terminal or not claude or not (job := background_job(self.selected or "")):
            return
        height, width = self.screen.getmaxyx()
        self.terminal = Terminal.attach(job, claude, (width, height - 2))

    def _detach(self) -> None:
        if self.terminal:
            self.terminal.close()
        self.terminal = None

    def _terminal_of(self, agent: dict) -> Terminal | None:
        # Cursor's pid is the shared editor and a subagent's is its parent's, so neither is its own.
        if agent.get("pid") and agent.get("source") == "claude" and not agent.get("isSubagent"):
            return Terminal.open(agent["pid"])
        return None

    # -- drawing --

    def draw(self) -> None:
        self._paint()
        self.screen.refresh()

    def _paint(self) -> bool:
        """Everything but the final refresh, so a dialog can go on top. False when there is no room."""
        s = self.screen
        s.erase()
        if not (self.terminal and self.follow):  # hiding it for each live redraw would make it flicker
            curses.curs_set(0)
        height, width = s.getmaxyx()
        if height < 12 or width < 40:
            s.addstr(0, 0, fit("window too small", width - 1))
            return False

        self._header(width)
        # The usage footer only once there is room for it next to a usable list.
        foot_h = CHART_H + 3 if self.show_usage and height >= 18 else 0
        body_h = height - 2 - foot_h
        if foot_h:
            self._footer(1 + body_h, width, foot_h)
        keys = LIST_KEYS
        if self.focus_detail:
            keys = READ_ONLY_KEYS if not self.terminal else LIVE_KEYS if self.follow else SCROLLED_KEYS
        s.addstr(height - 1, 0, fit(self.note or keys, width - 1), 0 if self.note else self.colour.get("dim", 0))
        if self.focus_detail:
            # Reading a chat hides the list, so the session gets every row there is.
            self._chat(1, body_h, width)
            return True
        # Roomy even when it is short, and up to half the window when it is long.
        list_h = max(5, body_h * 2 // 5, min(len(self.agents) + 4, body_h // 2))
        self._box(1, 0, list_h, width, f" agents ({len(self.agents)}) ")
        self._table(2, 1, list_h - 2, width - 2)
        self._box(1 + list_h, 0, body_h - list_h, width, " details ", False)
        self._detail(2 + list_h, 2, body_h - list_h - 2, width - 4)
        return True

    def _chat(self, y: int, h: int, w: int) -> None:
        """The open chat: the agent's own terminal, or its transcript when there is none to show.

        No side borders: the agent's terminal is often exactly this wide, and would wrap for them.
        """
        frame = self.terminal.view() if self.terminal and self.follow else None
        if self.terminal and self.follow and not frame:
            self._ended()
        agent, detail = self.current(), self.detail or {}
        title = f" {fit((agent or detail).get('name') or '', w // 2).rstrip()} · "
        title += (
            f"{agent['state']} {dur(agent.get('stateAgeS') or 0)} "
            if agent
            else "starting "
            if self.terminal
            else "gone "
        )
        cursor = None
        if frame:
            cursor = self._live(frame, y + 1, h - 1, w)
        else:
            if self.terminal:
                self._scroll(self.history, y + 1, 0, h - 1, w)
            else:
                self._detail(y + 1, 0, h - 1, w)
                if detail.get("canPrompt") is False:
                    title += f"· read only: {detail.get('promptBlockedReason')} "
            if below := self.detail_bottom - self.detail_scroll:
                title += f"· ↓ {below} more line{'s' if below != 1 else ''} "
        self._rule(y, w, title)
        if cursor:  # last, since drawing anything moves it
            curses.curs_set(1)
            self.screen.move(*cursor)

    def _live(self, frame: Frame, y: int, h: int, w: int) -> tuple[int, int]:
        """The pane as it is now, or its end when it does not all fit. Returns where its cursor is."""
        self.alternate, self.detail_h = frame.alternate, h
        rows: list[Line] = []
        at = 0
        blank: list[Line] = [[]] * (frame.cursor_y + 1 - len(frame.lines))
        for i, line in enumerate(frame.lines + blank):
            folded = fold(line, w)
            if i == frame.cursor_y:
                at = len(rows) + min(frame.cursor_x // w, len(folded) - 1)
            rows += folded
        top = min(at, max(0, len(rows) - h))
        self._rows(rows[top : top + h], y, 0, w)
        return y + at - top, frame.cursor_x % w

    def _rule(self, y: int, w: int, title: str = "") -> None:
        self.screen.addstr(y, 0, ("──" + title)[:w].ljust(w, "─"), self.colour.get("frame", 0))

    def _popup(self, title: str, body: str, keys: str, field: tuple[str, int] | None = None) -> None:
        """A dialog in the middle of the window, with a text field when given its text and cursor."""
        s = self.screen
        if self._paint():
            height, width = s.getmaxyx()
            w = min(72, width - 4)
            text = textwrap.wrap(body, w - 4)
            rows, cursor_y, cursor_x = input_view(*field, w - 4, 3) if field else ([], 0, 0)
            lines = [*text, *rows, "", keys]
            y, x = (height - len(lines) - 2) // 2, (width - w) // 2
            self._box(y, x, len(lines) + 2, w, f" {title} ")
            for i, line in enumerate(lines, start=1):
                s.addstr(y + i, x + 1, fit(" " + line, w - 2))
            curses.curs_set(1 if field else 0)
            if field:
                s.move(y + 1 + len(text) + cursor_y, x + 2 + cursor_x)
        s.refresh()

    def _header(self, width: int) -> None:
        s = self.screen
        s.addstr(0, 0, " Agent Village ", curses.A_BOLD | curses.A_REVERSE)
        x = 16
        counts = Counter(agent["state"] for agent in self.agents)
        for state in STATE_ORDER:
            if counts[state] and x < width - 20:
                label = f" ● {state} {counts[state]} "
                s.addstr(0, x, label, self.colour.get(state, 0))
                x += len(label)
        status = f" {self.status} "
        live = self.status == "live"
        x = max(x, width - len(status) - 1)
        s.addstr(
            0,
            x,
            fit(status, width - x - 1),
            self.colour["done" if live else "blocked"] if self.colour else 0,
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
        s.addstr(y, x + 2, title[: w - 4], frame | curses.A_BOLD)

    def _table(self, y: int, x: int, h: int, w: int) -> None:
        s = self.screen
        widths = column_widths(w)
        s.addstr(y, x, format_row([c for c, _ in COLUMNS], widths), curses.A_BOLD | self.colour.get("dim", 0))
        rows = h - 1
        ids = self._ids()
        at = ids.index(self.selected) if self.selected in ids else 0
        top = max(0, min(at - rows // 2, len(ids) - rows))
        now = datetime.now(UTC)
        if len(ids) <= top + rows:
            attr = curses.A_REVERSE if self.selected == NEW else self.colour.get("dim", 0)
            gap = 1 if len(ids) < rows else 0  # set apart from the agents when there is room
            s.addstr(y + len(ids) - top + gap, x, fit(NEW_ROW, w), attr)
        for i, agent in enumerate(self.agents[top : top + rows]):
            line = format_row(row_cells(agent, now), widths)
            chosen = agent["sessionId"] == self.selected
            attr = curses.A_REVERSE if chosen else 0
            if agent.get("state") in NEEDS_YOU:  # it need not be on top, so the whole row has to stand out
                attr |= curses.A_BOLD | self.colour.get(agent["state"], 0)
            s.addstr(y + 1 + i, x, line, attr)
            # The state cell in its colour, the way the web list draws a coloured dot.
            s.addstr(
                y + 1 + i, x, fit(row_cells(agent, now)[0], widths[0]), attr | self.colour.get(agent.get("state"), 0)
            )

    def _detail(self, y: int, x: int, h: int, w: int) -> None:
        """The selected agent's drawer."""
        if self.detail:
            lines = detail_lines(self.detail, w)
        else:
            text = "alt + → asks for a folder and starts Claude there." if self.selected == NEW else "loading…"
            lines = [[{"t": text, **DIM}]]
        self._scroll(lines, y, x, h, w)

    def _scroll(self, lines: list[Line], y: int, x: int, h: int, w: int) -> None:
        """The part of `lines` that is scrolled into view."""
        self.detail_h = h
        bottom = self.detail_bottom = max(0, len(lines) - h)
        # Like a terminal: stay on the newest output until you scroll up, and again once back down.
        if self.follow or self.detail_scroll >= bottom:
            self.detail_scroll, self.follow = bottom, True
        self._rows(lines[self.detail_scroll : self.detail_scroll + h], y, x, w)

    def _rows(self, lines: list[Line], y: int, x: int, w: int) -> None:
        for i, line in enumerate(lines):
            col = x
            for span in line:
                text = span["t"][: x + w - col]
                with contextlib.suppress(curses.error):  # wide characters can run off the end of the window
                    self.screen.addstr(y + i, col, text, self._attr(span))
                col += len(text)

    def _attr(self, span: dict) -> int:
        """A span's style as a curses attribute. Colour pairs are made on first use."""
        attr = 0
        for key, flag in (
            ("b", curses.A_BOLD),
            ("d", curses.A_DIM),
            ("i", curses.A_ITALIC),
            ("u", curses.A_UNDERLINE),
            ("r", curses.A_REVERSE),
        ):
            if span.get(key):
                attr |= flag
        colours = (span.get("fg", -1), span.get("bg", -1))
        if colours == (-1, -1) or not curses.has_colors():
            return attr
        if colours not in self._pairs:
            pair = len(self._pairs) + 32  # above the fixed pairs `_init_colours` sets up
            try:
                curses.init_pair(pair, *colours)
                self._pairs[colours] = curses.color_pair(pair)
            except (curses.error, ValueError, OverflowError):
                self._pairs[colours] = 0  # out of pairs, or a colour this terminal lacks
        return attr | self._pairs[colours]

    # -- input --

    def _key(self) -> int | str | bytes | None:
        """The next keypress, or None when there was none. A paste comes back whole, as one line.

        A key with alt comes back as the bytes a live chat reads for it.

        curses hands over sequences it does not know one character at a time, starting with Esc.
        Bracketed paste is one, and read as keys its first newline would send half a prompt.
        """
        try:
            key = self.screen.get_wch()
        except curses.error:
            return None
        if isinstance(key, int):
            return ALT_ARROW_NAMES.get(curses.keyname(key), key)
        if key != "\x1b":
            return key
        rest = ""
        self.screen.timeout(0)
        try:
            while not rest.endswith("\x1b[201~"):
                if rest == "[200~":
                    self.screen.timeout(500)  # a long paste arrives in pieces
                more = self.screen.get_wch()
                rest += more if isinstance(more, str) else ""
        except curses.error:
            pass
        finally:
            self.screen.timeout(TICK_MS)
        if rest.startswith("[200~"):
            text = rest.removeprefix("[200~").removesuffix("\x1b[201~")
            return "".join(c if c.isprintable() else " " for c in text)
        if (sequence := b"\x1b" + rest.encode()) in (*ALT_ARROW_NAMES.values(), *ALT_LETTERS):
            return sequence
        return None if rest else "\x1b"

    def ask(
        self, title: str, body: str, text: str, enter: str = "save", complete: Callable[[str], str] | None = None
    ) -> str | None:
        """A dialog with a text field. Enter returns the text, Esc returns None, Tab completes it if that is given."""
        keys = f"enter {enter}   esc cancel   ctrl-u clear" + ("   tab complete" if complete else "")
        at = len(text)
        while True:
            self._popup(title, body, keys, (text, at))
            key = self._key()
            if key in ENTER:
                return text
            if key in ("\x1b", CTRL_C):
                return None
            if key == "\t" and complete:
                text = complete(text)
                at = len(text)
            text, at = edit(text, at, key)

    def confirm(self, title: str, body: str) -> bool:
        """A dialog that only `y` says yes to."""
        while True:
            self._popup(title, body, "y yes   any other key cancels")
            key = self._key()
            if key not in (None, curses.KEY_RESIZE):
                return key in ("y", "Y")

    def act(self, action: str, payload: dict | None = None, done: str = "") -> str | None:
        """Do something to the selected agent. Returns why it failed, or None when it worked."""
        failed = None
        try:
            self.daemon.act(self.selected, action, payload)
        except RuntimeError as error:
            failed = f"{action}: {error}"
        self.note = failed or done
        self.poll(force=True)
        return failed

    def handle(self, key: int | str | bytes) -> bool:
        """One keypress outside a live chat. False means quit."""
        self.note = ""
        if key == CTRL_C:
            return False
        if isinstance(key, bytes):
            return self._command(key)
        if self.focus_detail:
            self._chat_key(key)
        return True

    def _command(self, key: bytes) -> bool:
        """A key with alt. It does the same in the list and in a chat. False means quit."""
        agent = self.current()
        if key == ALT_Q:
            return False
        if key == ALT_U:
            self.show_usage = not self.show_usage
        elif key == ALT_N:
            self._new_session()
        elif key not in ALT_LETTERS:
            self._go(key)
        elif not agent:
            pass  # the rest needs somebody to do it to
        elif key == ALT_R:
            self._rename(agent)
        elif key == ALT_S:
            if self.confirm(f"stop {agent['name']}?", "Sends Ctrl-C to its process. The session can be resumed."):
                self.act("stop", done="signal sent. resume with: claude --resume " + agent["sessionId"])
        elif (
            self.confirm(f"dismiss {agent['name']}?", "Only hides it here. A running agent comes back.")
            and self.act("dismiss", done="dismissed.") is None
        ):
            self._leave()
        return True

    def _rename(self, agent: dict) -> None:
        """Rename an agent here, and in Claude Code when that can be done without getting in the way."""
        name = self.ask("rename", "Leave it empty for the generated name.", agent.get("customTitle") or agent["name"])
        if name is None or self.act("rename", {"title": name}, "renamed.") or not name.strip():
            return
        agent = self.current() or agent  # as it is now: it may have started working while the dialog was open
        terminal = self.terminal or self._terminal_of(agent)
        if not terminal:
            self.note = "renamed only here: this session has no terminal to tell claude in."
        elif agent["state"] in IDLE and terminal.command("/rename " + " ".join(name.split())):
            self.note = "renamed, in claude too."
        else:
            self.note = "renamed only here: claude is busy or has text in its prompt. rename again once it is idle."

    def _new_session(self) -> None:
        """Ask for a folder, start Claude there and open it."""
        claude = shutil.which("claude")
        if not claude:
            self.note = "new session: there is no claude on the PATH."
            return
        # The selected agent's folder, or on the row for a new session the last active one's.
        nearby = self.current() or (self.agents[0] if self.agents else {})
        body, folder = "Claude starts in this folder.", nearby.get("cwd") or os.getcwd()
        while True:
            folder = self.ask("new session", body, folder, "start", complete_folder)
            if folder is None:
                return
            path = os.path.abspath(os.path.expanduser(folder.strip()))
            if os.path.isdir(path):
                break
            body = "There is no such folder."
        terminal = Terminal.start(path, claude)
        if not terminal:
            self.note = "new session: tmux could not open a window."
            return
        # The daemon hears of it from its first hook, and `poll` picks it up from there.
        self._detach()
        self.selected, self.detail = None, {"name": "new session"}
        self.focus_detail, self.terminal, self.follow = True, terminal, True

    def _go(self, key: bytes) -> None:
        """Alt with an arrow: up and down pick the agent, right opens its chat, left goes back to the list."""
        if key == ALT_LEFT:
            self._leave()
            return
        if key == ALT_RIGHT:
            if self.selected == NEW:
                self._new_session()
                return
            if self.focus_detail or not self.current():
                return
            self.focus_detail = True
        elif not self._move(-1 if key == ALT_UP else 1):
            return
        if self.focus_detail:
            self._open_chat()

    def _chat_key(self, key: int | str) -> None:
        """A keypress in a chat that can only be read."""
        match key:
            case curses.KEY_UP:
                self.detail_scroll, self.follow = max(0, self.detail_scroll - 1), False
            case curses.KEY_DOWN:
                self.detail_scroll += 1
            case curses.KEY_PPAGE:
                self.detail_scroll, self.follow = max(0, self.detail_scroll - self.detail_h), False
            case curses.KEY_NPAGE:
                self.detail_scroll += self.detail_h
            case curses.KEY_HOME:
                self.detail_scroll, self.follow = 0, False
            case curses.KEY_END:
                self.follow = True

    def type(self, data: bytes) -> bool:
        """Bytes typed in a live chat. Claude gets them as they are, bar ours. False means quit."""
        self.note = ""
        ours = OURS.search(data)
        data, rest = (data[: ours.start()], data[ours.end() :]) if ours else (data, b"")
        pages = re.fullmatch(rb"(?:\x1b\[[56]~)+", data)
        if pages and not self.alternate:
            self._page(data.count(PAGE_DOWN) - data.count(PAGE_UP))
        elif LEFTS.fullmatch(data) and (frame := self.terminal.view()) and frame.at_empty_prompt():
            # Claude takes it as "move this session to the background", easily done by accident here.
            self.note = "alt+← goes back to the list. ← alone would move this session to the background."
        elif data:
            self.follow = True
            # curses has the arrows send their "application" form; Claude's pane expects the plain one.
            if not self.terminal.send(re.sub(rb"\x1bO([A-DFH])", b"\x1b[\\1", data)):
                self._ended()
        if ours:
            if not self._command(ours[0]):
                return False
            if rest and self.terminal:
                return self.type(rest)
        return True

    def _page(self, pages: int) -> None:
        """Scroll the live chat. Its scrollback is read once, when leaving the newest output."""
        if self.follow:
            frame = self.terminal.view(history=True) if pages < 0 else None
            if not frame:
                return
            width = self.screen.getmaxyx()[1]
            self.history = [row for line in frame.lines for row in fold(line, width)]
            self.detail_scroll = max(0, len(self.history) - self.detail_h)
            self.follow = False
        self.detail_scroll = max(0, self.detail_scroll + pages * self.detail_h)

    def _ended(self) -> None:
        self._detach()
        self.follow, self._next_detail = True, 0
        self.note = "claude has ended here. this is what the session left behind."

    def _leave(self) -> None:
        self._detach()
        self.focus_detail, self.follow, self._next_detail = False, True, 0

    def _move(self, by: int) -> bool:
        """Select the agent `by` rows down. False when there is none, or it is where we already are."""
        ids = self._ids()
        before = self.selected
        self._select(ids, ids.index(before) + by if before in ids else 0)
        return self.selected != before

    def _select(self, ids: list[str], index: int) -> None:
        if ids:
            self.selected = ids[max(0, min(index, len(ids) - 1))]
            self.detail, self.detail_scroll, self._next_detail, self.follow = None, 0, 0, True

    def run(self) -> None:
        self.screen.keypad(True)
        self.screen.timeout(TICK_MS)
        # Raw and untranslated, so ctrl-c and enter reach Claude as the bytes they are.
        curses.raw()
        curses.nonl()
        try:
            self._loop()
        finally:
            self._detach()

    def _loop(self) -> None:
        wait = LIVE_S
        while True:
            self.poll()
            self.draw()
            if self.terminal:
                data = self._typed(wait)
                wait = ECHO_S if data else LIVE_S
                if data and not self.type(data):
                    return
                continue
            key = self._key()
            if key not in (None, curses.KEY_RESIZE) and not self.handle(key):
                return

    def _typed(self, wait: float) -> bytes:
        """Whatever was typed within `wait` seconds, past curses, which would take keys apart."""
        size = os.get_terminal_size()
        if (size.lines, size.columns) != self.screen.getmaxyx():
            curses.resizeterm(size.lines, size.columns)  # normally done by the curses read this replaces
        return os.read(sys.stdin.fileno(), 65536) if select.select([sys.stdin], [], [], wait)[0] else b""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Watch and steer the village from the terminal.")
    parser.add_argument("--url", default="http://127.0.0.1:8847", help="where villaged is listening")
    args = parser.parse_args(argv)
    # Esc should close a pane now, not after curses' default one-second wait for an escape sequence.
    curses.set_escdelay(25)
    print(BRACKETED_PASTE.format("h"), end="", flush=True)
    try:
        curses.wrapper(lambda screen: Top(screen, Daemon(args.url)).run())
    finally:
        print(BRACKETED_PASTE.format("l"), end="", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
