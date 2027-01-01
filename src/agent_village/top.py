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
import signal
import sys
import textwrap
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable, Container, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .control import RESUME_FLAG, Refused, background_job, opencode_api, running_sessions
from .screen import Line, nearest_256
from .terminal import Frame, Terminal, WindowName, restore_sizes

#: States in which an agent sits at its prompt with nothing to do.
IDLE = ("done", "failed", "sleeping", "spawning")

#: The one copy of the colours, shared with the web build.
STATE_COLOUR = {
    state: int(colour[1:], 16)
    for state, colour in json.loads(Path(__file__).with_name("state_colours.json").read_text(encoding="utf-8")).items()
}

#: The list's last rows, which start a session instead of opening one, and what they start. Selected like an agent.
NEW = "new"
NEW_ROWS = {NEW: "claude", "new opencode": "opencode"}
ACTION_KEYS = (
    "a needs you  / find  n new  r rename  s stop  d dismiss  z sleeping  e subagents  m mute  u usage  q quit"
)
LIST_KEYS = "alt + ↑↓ select  → open chat  " + ACTION_KEYS
CHAT_KEYS = "alt + ← list  ↑↓ other agent  k/j scroll  " + ACTION_KEYS
#: What the keys without alt do in an open chat: they are the agent's, except for scrolling.
LIVE_KEYS = "PgUp/PgDn scroll  the rest goes to the agent    " + CHAT_KEYS
SCROLLED_KEYS = "PgUp/PgDn scroll  type to return to now    " + CHAT_KEYS
READ_ONLY_KEYS = "↑↓ PgUp/PgDn Home/End scroll    " + CHAT_KEYS
#: Has the terminal mark pastes, so a pasted newline is text and not enter. "h" on, "l" off.
BRACKETED_PASTE = "\x1b[?2004{}"
#: The screen runs in raw mode, so this is a key like any other and reaches the agent in a chat.
CTRL_C = "\x03"
ENTER = ("\n", "\r", curses.KEY_ENTER)
POLL_S = 1.0
#: How long one wait for a key lasts, so the screen keeps refreshing while nobody types.
TICK_MS = 250
#: How often an open chat is redrawn, and how soon after a key, so typing does not feel delayed.
LIVE_S = 0.1
ECHO_S = 0.02
#: Alt marks a key as agent-top's own, in the list and in a chat, where the agent has the plain ones.
ALT_UP, ALT_DOWN, ALT_RIGHT, ALT_LEFT = (b"\x1b[1;3" + arrow for arrow in (b"A", b"B", b"C", b"D"))
#: What curses calls them.
ALT_ARROW_NAMES = {b"kUP3": ALT_UP, b"kDN3": ALT_DOWN, b"kRIT3": ALT_RIGHT, b"kLFT3": ALT_LEFT}
LETTERS = "nrsduqazemkj/"
ALT_LETTERS = tuple(f"\x1b{c}".encode() for c in LETTERS)
ALT_N, ALT_R, ALT_S, ALT_D, ALT_U, ALT_Q, ALT_A, ALT_Z, ALT_E, ALT_M, ALT_K, ALT_J, ALT_SLASH = ALT_LETTERS
#: The ones a live chat keeps. There is nothing further right, so the agent gets that arrow.
#: The two that scroll are held down, so several may come at once.
OURS = re.compile(rf"(?:\x1b[kj])+|\x1b(?:\[1;3[ABD]|[{LETTERS}])".encode())
LEFTS = re.compile(rb"(?:\x1b[\[O]D)+")
PAGE_UP, PAGE_DOWN = b"\x1b[5~", b"\x1b[6~"
SCROLLS = re.compile(rb"(?:\x1b\[[56]~)+")
#: A mouse event in a live chat, in the terminal's newer form or its older one, which counts from 32.
MOUSE = re.compile(rb"\x1b\[(?:<(\d+);\d+;\d+[Mm]|M(.)..)", re.DOTALL)
#: The start of one whose end has not arrived yet.
HALF_MOUSE = re.compile(rb"\x1b(?:\[(?:<[\d;]*|M.{0,2})?)?\Z", re.DOTALL)
#: The wheel's two directions, as `_key` returns them. No key of curses is negative.
WHEEL_UP, WHEEL_DOWN = -1, -2
#: Lines per notch of the wheel.
NOTCH = 3
#: How long to wait after an esc for the rest of a sequence.
ESC_MS = 25
#: Without a key for this long you may have walked away, so an open chat rings the bell like any other.
AWAY_S = 60.0
#: Same pace as the web strip; the series moves a minute at a time.
USAGE_POLL_S = 15.0
#: From this width on, the details are next to the list instead of under it.
SIDE_BY_SIDE = 140
LIST_W = 62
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

    def detail(self, session_id: str, screen: bool = True) -> dict:
        return self.get(
            f"/api/agents/{urllib.request.quote(session_id, safe='')}" + ("" if screen else "?screen=false")
        )


# -- what goes on screen, kept free of curses so it can be tested ---------------------------


def visible_rows(
    agents: Sequence[dict],
    groups: Sequence[dict],
    expanded: Container[str] = (),
    sleeping_open: bool = False,
    selected: str | None = None,
    room: int = 0,
) -> list[dict]:
    """The rows of the list: a group (it has a `label`) followed by its agents, in the daemon's order.

    Subagents are folded into their parent. The sleeping group shows its newest `room` agents until
    it is opened. The selected agent is always there, so reading a result cannot make its row vanish.
    Dismissed ones are left out, which the daemon keeps a moment longer for the village to show them leave.
    """
    agents = [a for a in agents if a.get("state") != "gone"]
    ids = {a["sessionId"] for a in agents}
    asleep = [a["sessionId"] for a in agents if a.get("group") == "sleeping" and a.get("parentSessionId") not in ids]
    awake = {*asleep[: max(0, room)]}

    def shown(agent: dict) -> bool:
        if agent["sessionId"] == selected:
            return True
        parent = agent.get("parentSessionId")
        if parent in ids and parent not in expanded:
            return False
        return sleeping_open or agent.get("group") != "sleeping" or (parent or agent["sessionId"]) in awake

    rows: list[dict] = []
    for group in groups:
        if group["count"]:
            rows.append(group)
            rows += [a for a in agents if a.get("group") == group["id"] and shown(a)]
    known = {g["id"] for g in groups}
    return rows + [a for a in agents if a.get("group") not in known]


def matching(sessions: list[dict], text: str) -> list[dict]:
    """The sessions that have every typed word in their name, repo or account."""
    words = text.lower().split()
    return [s for s in sessions if all(w in f"{s['name']} {s.get('repo')} {s.get('account')}".lower() for w in words)]


def dur(seconds: float) -> str:
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m{s % 60:02d}s"
    if s < 86400:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    return f"{s // 86400}d{(s % 86400) // 3600:02d}h"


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
    ("SRC", 8),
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
    return " ".join(fit(cell, width) for cell, width in zip(cells, widths, strict=True) if width)


#: Span styles for the drawer's own lines, in the same shape as the terminal's (see screen.py).
TEXT = {"fg": 252}
DIM = {"fg": 244}
HEAD = {"b": 1, "fg": 110}
#: Behind the selected row. A white one would outshine everything else.
BAR = {"bg": 238}


def state_style(state: str | None) -> dict:
    rgb = STATE_COLOUR.get(state or "")
    return TEXT if rgb is None else {"fg": xterm256(rgb)}


def faded(span: dict) -> dict:
    """A span for a pane you are not in: plain text in grey, and what has a colour keeps it, but dimmer."""
    return {**DIM, **span, "b": 0, "d": 1 if "fg" in span else 0}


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
    return fact_lines(d, width) + chat_lines(d, width)


def fact_lines(d: dict, width: int) -> list[Line]:
    """What there is to know about an agent."""
    width = max(20, width)
    out: list[Line] = []

    def para(text: str, style: dict = TEXT, indent: str = "") -> None:
        for line in textwrap.wrap(text, width, initial_indent=indent, subsequent_indent=" " * len(indent)) or [""]:
            out.append([{"t": line, **style}])

    colour = state_style(d.get("state"))
    para(d.get("name") or d.get("sessionId", ""), {**TEXT, "b": 1})
    about = [d.get("account"), d.get("source"), d.get("model"), d.get("permissionMode")]
    about.append(f"{tokens(int(d.get('tokensIn') or 0) + int(d.get('tokensOut') or 0))} tokens")
    if d.get("isSubagent"):
        about.append(f"subagent: {d['agentType']}" if d.get("agentType") else "subagent")
    state = [
        {"t": f"● {d.get('state')}{' (inferred)' if d.get('waitingInferred') else ''}", **colour, "b": 1},
        {"t": f" {dur(d.get('stateAgeS') or 0)}", **colour},
        {"t": "   " + " · ".join(a for a in about if a), **DIM},
    ]
    out += wrap(state, width)
    if d.get("why"):
        para(d["why"], colour)
    if d.get("subtitle"):
        para(d["subtitle"], DIM)
    if d.get("cwd"):
        branch = [{"t": f"  on {d['gitBranch']}", **HEAD, "b": 0}] if d.get("gitBranch") else []
        out += wrap([{"t": d["cwd"], **DIM}, *branch], width)

    if d.get("prLinks"):
        out += [[], [{"t": f"MERGE REQUESTS ({len(d['prLinks'])})", **HEAD}]]
        for p in d["prLinks"]:
            para(f"  {'!' + str(p['number']) if p.get('number') else 'MR'}  {p.get('url')}")
    if d.get("recentTools"):
        out += [[], [{"t": "RECENT TOOLS", **HEAD}]]
        recent = d["recentTools"][-5:]
        column = min(12, max(len(tool.get("name") or "") for tool in recent))
        for tool in recent:
            name = (tool.get("name") or "").ljust(column)
            failed = [{"t": "  failed", **state_style("failed")}] if tool.get("ok") is False else []
            room = max(1, width - len(name) - 4 - 8 * len(failed))
            detail = {"t": "  " + fit(" ".join((tool.get("detail") or "").split()), room).rstrip(), **DIM}
            out.append(wrap([{"t": "  " + name, **TEXT}, detail, *failed], width)[0])
    if d.get("filesTouched"):
        out += [[], [{"t": "FILES TOUCHED", **HEAD}]]
        for path in d["filesTouched"][-5:]:
            para("  " + path, DIM)
    if d.get("resumeCommand"):
        out += [[], [{"t": "RESUME", **HEAD}]]
        para("  " + d["resumeCommand"], DIM)
    if not d.get("canPrompt") and d.get("promptBlockedReason"):
        out.append([])
        para("prompt: " + d["promptBlockedReason"], DIM)
    if not d.get("canStop") and d.get("stopBlockedReason"):
        para("stop: " + d["stopBlockedReason"], DIM)
    if d.get("sessionId", "") not in (d.get("resumeCommand") or ""):
        out += [[], [{"t": d["sessionId"], **DIM}]]
    return out


def chat_lines(d: dict, width: int) -> list[Line]:
    """What it shows in its terminal, under a heading. Without any of that, its last prompt."""
    width = max(20, width)
    screen = d.get("screen") or {}
    if screen.get("lines"):
        head = "TERMINAL" if screen.get("source") == "tmux" else "TERMINAL (rebuilt from the transcript)"
        return [
            [],
            *wrap([{"t": head, **HEAD}], width),
            *(row for line in screen["lines"] for row in fold(line, width)),
        ]
    if d.get("lastPrompt"):
        text = textwrap.wrap(d["lastPrompt"], width, initial_indent="  ", subsequent_indent="  ")
        return [[], [{"t": "LAST PROMPT", **HEAD}], *([{"t": line, **TEXT}] for line in text)]
    return []


def xterm256(rgb: int) -> int:
    """Nearest colour in the xterm 6x6x6 cube, for terminals that cannot redefine colours."""
    return nearest_256((rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF)


# -- the screen -----------------------------------------------------------------------------


class Top:
    #: Parents whose subagents are unfolded, and whether all of the sleeping group is.
    expanded: frozenset[str] = frozenset()
    sleeping_open = False
    groups: Sequence[dict] = ()
    #: Those of `NEW_ROWS` whose program is installed.
    new_rows: Sequence[str] = (NEW,)
    #: Rows the list had when it was last drawn. What is left of them goes to sleeping sessions.
    list_h = 0
    #: Who needed you at the last poll. None before the first one, which is no news.
    needing: frozenset[str] | None = None
    #: Those of them that have had their bell, or were seen in an open chat.
    heard: frozenset[str] = frozenset()
    last_key = 0.0
    muted = False
    #: The tmux window it runs in, when it does.
    window: WindowName | None = None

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
        #: The selected agent's pane while you are in the list. It is only looked at, never typed into.
        self.preview: Terminal | None = None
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
        self.new_rows = [row for row, program in NEW_ROWS.items() if shutil.which(program)] or [NEW]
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
                self._alert()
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
        if self.selected not in (None, *NEW_ROWS) and not self.terminal and (force or now >= self._next_detail):
            self._next_detail = now + POLL_S
            self.preview = None if self.focus_detail else self._terminal_of(self.current() or {})
            try:
                self.detail = self.daemon.detail(self.selected, screen=self.preview is None)
            except RuntimeError as error:
                self.detail = {"sessionId": self.selected, "name": "(unavailable)", "subtitle": str(error)}

    def _ids(self) -> list[str]:
        """What can be selected: every agent, and in the list the rows for a new session."""
        return [r["sessionId"] for r in self.rows() if "sessionId" in r] + list(
            () if self.focus_detail else self.new_rows
        )

    def rows(self) -> list[dict]:
        """The list's rows, with as many sleeping sessions as fit under the others."""
        folded = (self.agents, self.groups, self.expanded, self.sleeping_open, self.selected)
        spare = self.list_h - len(visible_rows(*folded)) - len(self.new_rows) - 1  # and the gap above those
        return visible_rows(*folded, room=spare)

    def _alert(self) -> None:
        """One bell per agent that starts needing you, and their number in the tmux window's name.

        A parent speaks for its subagents, and a guess is not worth a sound. The open chat is in front of
        you, so it only rings once you have pressed no key for a while and may not be there.
        """
        needing = frozenset(
            a["sessionId"] for a in self.agents if a.get("group") == "needs_you" and not a.get("isSubagent")
        )
        if self.needing is None:
            self.heard = needing
        guesses = {a["sessionId"] for a in self.agents if a.get("waitingInferred")}
        here = self.focus_detail and time.monotonic() - self.last_key < AWAY_S
        news = needing - self.heard - guesses - ({self.selected} if here else set())
        if news and not self.muted:
            curses.beep()
        self.heard = (self.heard & needing) | news
        self.needing = needing
        if self.window:
            self.window.show(len(needing))

    def _read(self) -> None:
        """A key in an open chat: you are looking at it, so it is no longer news. Being on screen is not enough."""
        self.last_key = time.monotonic()
        if self.focus_detail and self.selected in (self.needing or ()):
            self.heard |= {self.selected}
        if self.focus_detail and (self.current() or {}).get("unread"):
            with contextlib.suppress(RuntimeError):  # the next key tries again
                self.daemon.act(self.selected, "read")
                self._next_poll = 0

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
        self.terminal = Terminal.attach(job, claude, (width, height - 3))

    def _detach(self) -> None:
        if self.terminal:
            self.terminal.close()
        self.terminal = None

    def _terminal_of(self, agent: dict) -> Terminal | None:
        # Cursor's pid is the shared editor and a subagent's is its parent's, so neither is its own.
        if agent.get("pid") and agent.get("source") in RESUME_FLAG and not agent.get("isSubagent"):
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
        if self.status != "live" and not self.agents:
            keys = "nothing to show without the daemon. start it with: villaged"
        s.addstr(height - 1, 0, fit(self.note or keys, width - 1), 0 if self.note else self.colour.get("dim", 0))
        if self.focus_detail:
            # An open chat gets the whole window, so there is nothing else to look at.
            self._chat(1, body_h, width)
            return True
        if width >= SIDE_BY_SIDE:
            self._list(1, 0, body_h, LIST_W)
            self._box(1, LIST_W, body_h, width - LIST_W, " details ", False)
            self._detail(2, LIST_W + 2, body_h - 2, width - LIST_W - 4)
            return True
        # Roomy even when it is short, and up to half the window when it is long.
        rows = visible_rows(self.agents, self.groups, self.expanded, self.sleeping_open, self.selected)
        list_h = max(5, body_h * 2 // 5, min(len(rows) + 4, body_h // 2))
        self._list(1, 0, list_h, width)
        self._box(1 + list_h, 0, body_h - list_h, width, " details ", False)
        self._detail(2 + list_h, 2, body_h - list_h - 2, width - 4)
        return True

    def _list(self, y: int, x: int, h: int, w: int) -> None:
        there = sum(not a.get("isSubagent") and a.get("state") != "gone" for a in self.agents)
        self._box(y, x, h, w, f" agents ({there}){' · muted' if self.muted else ''} ")
        self._table(y + 1, x + 1, h - 2, w - 2)

    def _chat(self, y: int, h: int, w: int) -> None:
        """The open chat: the agent's own terminal, or its transcript when there is none to show.

        No side borders: the agent's terminal is often exactly this wide, and would wrap for them.
        """
        if self.terminal and self.follow:
            self.terminal.fit(w, h - 1)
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
                if detail.get("closed"):
                    asleep = detail.get("state") not in ("waiting", "thinking", "working", "compacting")
                    title += "· closed, enter resumes it " if asleep else "· no terminal, enter opens one "
                elif detail.get("canPrompt") is False:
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
        s.addstr(0, 0, " Agent Village ", curses.A_BOLD | self.colour.get("frame", 0))
        x = 16
        for group in self.groups:
            if group["count"] and x < width - 24:
                label = f" ● {group['label']} {group['count']} "
                s.addstr(0, x, label, self.colour.get(group["colourOf"], 0))
                x += len(label)
        status = f" {self.status} "
        live = self.status == "live"
        x = max(x, width - len(status) - 1)
        s.addstr(
            0,
            x,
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
        s.addstr(y, x + 2, title[: w - 4], frame | curses.A_BOLD)

    def _table(self, y: int, x: int, h: int, w: int) -> None:
        s = self.screen
        widths = column_widths(w)
        s.addstr(y, x, format_row([c for c, _ in COLUMNS], widths), curses.A_BOLD | self.colour.get("dim", 0))
        self.list_h = room = h - 1
        lines = self.rows()
        total = len(lines) + len(self.new_rows)
        picked = (i for i, r in enumerate(lines) if r.get("sessionId") == self.selected)
        at = len(lines) + self.new_rows.index(self.selected) if self.selected in self.new_rows else next(picked, 0)
        top = max(0, min(at - room // 2, total - room))
        now = datetime.now(UTC)
        dim = self.colour.get("dim", 0)
        gap = 1 if total < room else 0  # set apart from the agents when there is room
        for i, row in enumerate(self.new_rows, start=len(lines) - top):
            if i < room:
                attr = self._bar(TEXT) if self.selected == row else dim
                s.addstr(y + 1 + i + gap, x, fit(f"+ new {NEW_ROWS[row]} session", w), attr)
        subagents = Counter(a.get("parentSessionId") for a in self.agents if a.get("state") != "gone")
        shown = sum(r.get("group") == "sleeping" for r in lines)
        for i, agent in enumerate(lines[top : top + room], start=y + 1):
            if "label" in agent:
                title = f"{agent['label']} {agent['count']}"
                if agent["id"] == "sleeping" and shown < agent["count"]:
                    title += "  alt+z all  alt+/ find"
                s.addstr(i, x, fit(title, w), curses.A_BOLD | self.colour.get(agent["colourOf"], 0))
                continue
            cells = row_cells(agent, now, subagents[agent["sessionId"]])
            colour = self.colour.get(agent.get("state"), 0)
            text = dim if agent.get("group") == "sleeping" else 0
            if agent["sessionId"] == self.selected:
                text, colour = self._bar(TEXT), self._bar(state_style(agent.get("state")))
            if agent.get("state") == "waiting" or agent.get("unread"):  # the ones that need you stand out
                s.addstr(i, x, format_row(cells, widths), curses.A_BOLD | colour)
                continue
            s.addstr(i, x, format_row(cells, widths), text)
            # The state cell in its colour, the way the web list draws a coloured dot.
            s.addstr(i, x, fit(cells[0], widths[0]), colour)

    def _detail(self, y: int, x: int, h: int, w: int) -> None:
        """The selected agent's drawer."""
        if self.detail:
            detail = self.detail
            if self.preview and not self.focus_detail:
                if frame := self.preview.view():
                    detail = {**detail, "screen": {"source": "tmux", "lines": frame.lines}}
                else:
                    self.preview, self._next_detail = None, 0  # it closed, so the daemon has to tell what is left
            if self.focus_detail:
                lines = detail_lines(detail, w)
            else:
                # The facts stay on top, and the chat gets what is left, or half the room if that is more.
                facts, chat = fact_lines(detail, w), chat_lines(detail, w)
                facts = facts[: h - min(len(chat), h // 2)]
                heading, newest = chat[:2], chat[2:][-max(1, h - len(facts) - 2) :]
                lines = facts + heading + [[faded(span) for span in row] for row in newest]
        else:
            program = NEW_ROWS.get(self.selected)
            text = f"alt + → asks for a folder and starts {program} there." if program else "loading…"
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

    def _bar(self, style: dict) -> int:
        """The selected row's look. White on black turned around where there are not enough colours."""
        bar = self._attr({**style, **BAR})
        return bar | curses.A_BOLD if bar else curses.A_REVERSE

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
        if key == curses.KEY_MOUSE:
            with contextlib.suppress(curses.error):  # an event it did not want
                button = curses.getmouse()[4]
                if button & curses.BUTTON4_PRESSED:
                    return WHEEL_UP
                if button & curses.BUTTON5_PRESSED:
                    return WHEEL_DOWN
            return None
        if isinstance(key, int):
            return ALT_ARROW_NAMES.get(curses.keyname(key), key)
        if key != "\x1b":
            return key
        rest = ""
        self.screen.timeout(0)
        try:
            # Up to the letter and no further: the next key of one held down may be there already.
            while not (len(rest) == 1 and rest in LETTERS or rest.endswith("\x1b[201~")):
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
        self,
        title: str,
        body: str,
        text: str,
        enter: str = "save",
        complete: Callable[[str], str] | None = None,
        recent: Sequence[str] = (),
    ) -> str | None:
        """A dialog with a text field. Enter returns the text, Esc returns None.

        Tab completes it if that is given, and up and down go through the `recent` ones.
        """
        keys = f"enter {enter}   esc cancel   ctrl-u clear" + ("   tab complete" if complete else "")
        keys += "   ↑↓ recent" if recent else ""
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
            if key in (curses.KEY_UP, curses.KEY_DOWN) and recent:
                step = 1 if key == curses.KEY_DOWN else -1
                text = recent[(recent.index(text) + step) % len(recent)] if text in recent else recent[0]
                at = len(text)
            text, at = edit(text, at, key)

    def confirm(self, title: str, body: str) -> bool:
        """A dialog that only `y` says yes to."""
        while True:
            self._popup(title, body, "y yes   any other key cancels")
            key = self._key()
            if key not in (None, curses.KEY_RESIZE, WHEEL_UP, WHEEL_DOWN):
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
        self._read()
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
        elif key == ALT_A:
            self._next_needing_you()
        elif key == ALT_SLASH:
            self._find()
        elif key == ALT_Z:
            self.sleeping_open = not self.sleeping_open
        elif key == ALT_M:
            self.muted = not self.muted
            self.note = "muted. alt+m turns the bell back on." if self.muted else "the bell is on."
        elif key.startswith((ALT_K, ALT_J)):
            lines = key.count(ALT_J) - key.count(ALT_K)
            if lines and self.focus_detail:
                self._wheel(lines, 1)
        elif key not in ALT_LETTERS:
            self._go(key)
        elif not agent:
            pass  # the rest needs somebody to do it to
        elif key == ALT_E:
            self.expanded ^= {agent.get("parentSessionId") or agent["sessionId"]}
        elif key == ALT_R:
            self._rename(agent)
        elif key == ALT_S:
            program = agent.get("source") or "claude"
            what = "Ends its turn and closes its terminal." if program == "opencode" else "Sends Ctrl-C to its process."
            if self.confirm(f"stop {agent['name']}?", f"{what} The session can be resumed."):
                resume = f"{program} {RESUME_FLAG.get(program)} {agent['sessionId']}"
                self.act("stop", done="signal sent. resume with: " + resume)
        elif (
            self.confirm(f"dismiss {agent['name']}?", "Only hides it here. A running agent comes back.")
            and self.act("dismiss", done="dismissed.") is None
        ):
            self._leave()
        return True

    def _rename(self, agent: dict) -> None:
        """Rename an agent here, and where it runs when that can be done without getting in the way."""
        name = self.ask("rename", "Leave it empty for the generated name.", agent.get("customTitle") or agent["name"])
        if name is None or self.act("rename", {"title": name}, "renamed.") or not name.strip():
            return
        if agent.get("source") == "opencode":
            try:
                title = json.dumps({"title": " ".join(name.split())})
                opencode_api("opencode", "session.update", agent["sessionId"], "--data", title)
                self.note = "renamed, in opencode too."
            except Refused as error:
                self.note = f"renamed only here: {error}"
            return
        agent = self.current() or agent  # as it is now: it may have started working while the dialog was open
        terminal = self.terminal or self._terminal_of(agent)
        if not terminal:
            self.note = "renamed only here: this session has no terminal to tell claude in."
        elif agent["state"] in IDLE and terminal.command("/rename " + " ".join(name.split())):
            self.note = "renamed, in claude too."
        else:
            self.note = "renamed only here: claude is busy or has text in its prompt. rename again once it is idle."

    def _open(self, session_id: str) -> None:
        self.selected, self.detail, self.detail_scroll = session_id, None, 0
        self.focus_detail, self.follow, self._next_detail = True, True, 0
        self._open_chat()
        self._read()

    def _next_needing_you(self) -> None:
        """Open the next agent that needs you, starting after the one you are on."""
        ids = [a["sessionId"] for a in self.agents if a.get("group") == "needs_you" and not a.get("isSubagent")]
        after = ids.index(self.selected) + 1 if self.selected in ids else 0
        if others := [i for i in ids[after:] + ids[:after] if i != self.selected or not self.focus_detail]:
            self._open(others[0])
        else:
            self.note = "nobody else needs you."

    def _find(self) -> None:
        """Search every session by name, dismissed ones included, and open the one picked."""
        try:
            sessions = self.daemon.get("/api/sessions")["sessions"]
        except RuntimeError as error:
            self.note = f"find: {error}"
            return
        text, at, picked = "", 0, 0
        while True:
            hits = matching(sessions, text)
            picked = max(0, min(picked, len(hits) - 1))
            self._found(text, at, hits, picked)
            key = self._key()
            if key in ("\x1b", CTRL_C, ALT_LEFT):
                return
            if key in ENTER:
                if hits:
                    self._detach()
                    self._open(hits[picked]["sessionId"])
                    return
            elif key == curses.KEY_UP:
                picked -= 1
            elif key == curses.KEY_DOWN:
                picked += 1
            elif (edited := edit(text, at, key)) != (text, at):
                picked = 0 if edited[0] != text else picked
                text, at = edited

    def _found(self, text: str, at: int, hits: list[dict], picked: int) -> None:
        s = self.screen
        if self._paint():
            height, width = s.getmaxyx()
            w, rows = min(100, width - 4), min(15, height - 8)
            y, x = (height - rows - 6) // 2, (width - w) // 2
            field, _, cursor_x = input_view(text, at, w - 4, 1)
            self._box(y, x, rows + 6, w, f" find a session ({len(hits)}) ")
            top = max(0, picked - rows + 1)
            blank = [""] * (rows - len(hits[top : top + rows]))
            names = [
                fit(f"{h['account'] + ' · ' if h.get('account') else ''}{h['name']}", w - 43)
                + f" {fit(h.get('repo') or '', 16)} {fit(h['state'], 9)} {fit(ago(h.get('lastEventAt')), 10)}"
                for h in hits[top : top + rows]
            ]
            for i, line in enumerate([*field, "", *names, *blank, ""], start=1):
                chosen = names and i == 3 + picked - top
                s.addstr(y + i, x + 1, fit(" " + line, w - 2), self._bar(TEXT) if chosen else 0)
            hint = "esc or alt+← close   enter open   ↑↓ pick"
            s.addstr(y + rows + 4, x + 1, fit(" " + hint, w - 2), curses.A_BOLD | self.colour.get("frame", 0))
            curses.curs_set(1)
            s.move(y + 1, x + 2 + cursor_x)
        s.refresh()

    def _resume(self) -> None:
        """Start the closed session you are reading again, where it was started."""
        session_id, folder = self.detail["sessionId"], self.detail.get("resumeFolder") or ""
        name = self.detail.get("source") or "claude"
        program = shutil.which(name)
        if not program:
            self.note = f"resume: there is no {name} on the PATH."
        elif session_id in running_sessions():
            self.note = "resume: it is already running somewhere else."  # two would write over each other
        elif not os.path.isdir(folder):
            self.note = f"resume: its folder is gone: {folder}"
        elif terminal := Terminal.start(folder, program, resume=session_id):
            self.terminal, self.follow = terminal, True
        else:
            self.note = "resume: tmux could not open a window."

    def _new_session(self) -> None:
        """Ask for a folder, start an agent there and open it. On an agent it is another one of its kind."""
        name = NEW_ROWS.get(self.selected) or (self.current() or {}).get("source")
        name = name if name in RESUME_FLAG else NEW_ROWS[self.new_rows[0]]
        program = shutil.which(name)
        if not program:
            self.note = f"new session: there is no {name} on the PATH."
            return
        # The selected agent's folder, or on the row for a new session the last active one's.
        nearby = self.current() or (self.agents[0] if self.agents else {})
        body, folder = f"This is where {name} starts.", nearby.get("cwd") or os.getcwd()
        while True:
            recent = list(dict.fromkeys(a["cwd"] for a in self.agents if a.get("cwd")))
            folder = self.ask(f"new {name} session", body, folder, "start", complete_folder, recent)
            if folder is None:
                return
            path = os.path.abspath(os.path.expanduser(folder.strip()))
            if os.path.isdir(path):
                break
            body = "There is no such folder."
        terminal = Terminal.start(path, program)
        if not terminal:
            self.note = "new session: tmux could not open a window."
            return
        # The daemon hears of it from its first hook, or in opencode its first prompt, and `poll` picks it up from there.
        self._detach()
        self.selected, self.detail = None, {"name": "new session", "source": name}
        self.focus_detail, self.terminal, self.follow = True, terminal, True

    def _go(self, key: bytes) -> None:
        """Alt with an arrow: up and down pick the agent, right opens its chat, left goes back to the list."""
        if key == ALT_LEFT:
            self._leave()
            return
        if key == ALT_RIGHT:
            if self.selected in NEW_ROWS:
                self._new_session()
                return
            if self.focus_detail or not self.current():
                return
            self.focus_detail = True
        elif not self._move(-1 if key == ALT_UP else 1):
            return
        if self.focus_detail:
            self._open_chat()
            self._read()

    def _chat_key(self, key: int | str) -> None:
        """A keypress in a chat that can only be read."""
        match key:
            case "\n" | "\r" | curses.KEY_ENTER if (self.detail or {}).get("closed"):
                self._resume()
            case curses.KEY_UP:
                self._scroll_by(-1)
            case curses.KEY_DOWN:
                self._scroll_by(1)
            case _ if key in (WHEEL_UP, WHEEL_DOWN):
                self._wheel(-1 if key == WHEEL_UP else 1)
            case curses.KEY_PPAGE:
                self._scroll_by(-self.detail_h)
            case curses.KEY_NPAGE:
                self._scroll_by(self.detail_h)
            case curses.KEY_HOME:
                self.detail_scroll, self.follow = 0, False
            case curses.KEY_END:
                self.follow = True

    def type(self, data: bytes) -> bool:
        """Bytes typed in a live chat. The agent gets them as they are, bar ours. False means quit."""
        self.note = ""
        self._read()
        if events := MOUSE.findall(data):
            data = MOUSE.sub(b"", data)
            # Shift, alt and ctrl are bits of their own in the button's number.
            buttons = [(int(new) if new else old[0] - 32) & ~28 for new, old in events]
            if notches := buttons.count(65) - buttons.count(64):
                self._wheel(notches)
            if not data:
                return True
        ours = OURS.search(data)
        data, rest = (data[: ours.start()], data[ours.end() :]) if ours else (data, b"")
        if SCROLLS.fullmatch(data) and not self.alternate:
            self._scroll_by((data.count(PAGE_DOWN) - data.count(PAGE_UP)) * self.detail_h)
        elif LEFTS.fullmatch(data) and (frame := self.terminal.view()) and frame.at_empty_prompt():
            # Claude takes it as "move this session to the background", easily done by accident here.
            self.note = "alt+← goes back to the list. ← alone would move this session to the background."
        elif data:
            self.follow = True
            # curses has the arrows send their "application" form; the agent's pane expects the plain one.
            if not self.terminal.send(re.sub(rb"\x1bO([A-DFH])", b"\x1b[\\1", data)):
                self._ended()
        if ours:
            if not self._command(ours[0]):
                return False
            if rest and self.terminal:
                return self.type(rest)
        return True

    def _wheel(self, notches: int, lines: int = NOTCH) -> None:
        """Scroll the open chat by some lines a notch, up when negative. A full-screen program does it by its own."""
        if self.terminal and self.alternate:
            # shortcut: always over the middle, pass on where the mouse is once a program has two things to scroll.
            self.terminal.wheel(notches, self.screen.getmaxyx()[1] // 2, self.detail_h // 2)
        else:
            self._scroll_by(notches * lines)

    def _scroll_by(self, lines: int) -> None:
        """Scroll the open chat. A live one's scrollback is read once, when leaving the newest output."""
        if self.terminal and self.follow:
            frame = self.terminal.view(history=True) if lines < 0 else None
            if not frame:
                return
            width = self.screen.getmaxyx()[1]
            self.history = [row for line in frame.lines for row in fold(line, width)]
            self.detail_scroll = max(0, len(self.history) - self.detail_h)
        if lines < 0:
            self.follow = False
        self.detail_scroll = max(0, self.detail_scroll + lines)

    def _ended(self) -> None:
        self._detach()
        self.follow, self._next_detail = True, 0
        program = (self.current() or self.detail or {}).get("source") or "claude"
        self.note = f"{program} has ended here. this is what the session left behind."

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
        # Raw and untranslated, so ctrl-c and enter reach the agent as the bytes they are.
        curses.raw()
        curses.nonl()
        # Clicks come along with the wheel, and are dropped. Without a wait, which would be for double clicks.
        curses.mousemask(curses.BUTTON4_PRESSED | curses.BUTTON5_PRESSED)
        curses.mouseinterval(0)
        restore_sizes()
        if pane := os.environ.get("TMUX_PANE"):
            self.window = WindowName(pane)
        try:
            self._loop()
        finally:
            self._detach()
            if self.window:
                self.window.restore()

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
        data = b""
        while select.select([sys.stdin], [], [], wait)[0] and (more := os.read(sys.stdin.fileno(), 65536)):
            data += more
            if not HALF_MOUSE.search(data):
                break
            wait = ESC_MS / 1000  # half a mouse event would be typed into the chat
        return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Watch and steer the village from the terminal.")
    parser.add_argument("--url", default="http://127.0.0.1:8847", help="where villaged is listening")
    args = parser.parse_args(argv)
    # Esc should close a pane now, not after curses' default one-second wait for an escape sequence.
    curses.set_escdelay(ESC_MS)
    # Closing its pane must still give the open session's window its size back.
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, lambda *_: sys.exit())
    print(BRACKETED_PASTE.format("h"), end="", flush=True)
    try:
        curses.wrapper(lambda screen: Top(screen, Daemon(args.url)).run())
    finally:
        print(BRACKETED_PASTE.format("l"), end="", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
