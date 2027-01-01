"""`agent-top`, the terminal view. The screen is curses' problem; the layout and the API calls are ours."""

from __future__ import annotations

import curses
import io
import json
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from agent_village import top
from agent_village.control import Refused
from agent_village.terminal import Frame
from agent_village.top import (
    Daemon,
    chart,
    column_widths,
    detail_lines,
    dur,
    faded,
    fit,
    format_row,
    matching,
    row_cells,
    stats_line,
    usage_caption,
    visible_rows,
    wrap,
    xterm256,
)


def agent(sid: str, state: str, age: float = 1, **extra) -> dict:
    return {"sessionId": sid, "state": state, "stateAgeS": age, "name": sid, **extra}


def group(gid: str, count: int) -> dict:
    return {"id": gid, "label": gid.title(), "colourOf": "done", "count": count}


class TestVisibleRows:
    """The daemon's groups and order, with the quiet parts folded away. Same as the web list."""

    AGENTS = (
        agent("asks", "waiting", group="needs_you"),
        agent("busy", "working", group="working"),
        agent("helper", "working", group="working", parentSessionId="busy"),
        agent("old", "sleeping", group="sleeping"),
    )
    GROUPS = (group("needs_you", 1), group("working", 1), group("idle", 0), group("sleeping", 1))

    def shown(self, **folding) -> list[str]:
        return [r.get("label") or r["sessionId"] for r in visible_rows(self.AGENTS, self.GROUPS, **folding)]

    def test_subagents_and_sleeping_agents_are_folded_and_empty_groups_left_out(self):
        assert self.shown() == ["Needs_You", "asks", "Working", "busy", "Sleeping"]

    def test_unfolded_a_subagent_follows_its_parent(self):
        rows = self.shown(expanded={"busy"}, sleeping_open=True)
        assert rows == ["Needs_You", "asks", "Working", "busy", "helper", "Sleeping", "old"]

    def test_the_selected_agent_stays_on_screen_in_a_folded_group(self):
        assert self.shown(selected="old")[-1] == "old"

    def test_the_newest_sleeping_agents_fill_the_room_that_is_left(self):
        agents = [agent(f"s{i}", "sleeping", group="sleeping") for i in range(5)]
        rows = visible_rows(agents, [group("sleeping", 5)], room=2)
        assert [r["sessionId"] for r in rows[1:]] == ["s0", "s1"]

    def test_dismissed_sessions_are_left_out_at_once(self):
        """The daemon keeps them a little longer, so the village can show them walk out."""
        rows = visible_rows([agent("a", "gone", group="sleeping"), agent("b", "done")], [], sleeping_open=True)
        assert [r["sessionId"] for r in rows] == ["b"]


class TestRows:
    def test_every_row_is_exactly_as_wide_as_the_table(self):
        widths = column_widths(120)
        cells = row_cells(agent("a", "working", name="x" * 300, repo="r", gitBranch="b", tokensIn=1500, tokensOut=0))
        assert len(format_row(cells, widths)) == 120

    @pytest.mark.parametrize("width", [38, 78, 98])
    def test_a_narrow_table_drops_columns_so_the_name_stays_readable(self, width):
        row = format_row(row_cells(agent("fix the login page", "working", 65, model="opus")), column_widths(width))
        assert len(row) == width
        assert all(kept in row for kept in ("working", "1m05s", "fix the login page"))

    def test_a_long_name_is_cut_with_an_ellipsis(self):
        assert fit("abcdef", 4) == "abc…"
        assert fit("ab", 4) == "ab  "

    def test_cells_carry_the_same_facts_as_the_web_list(self):
        now = datetime(2026, 10, 19, 12, 0, 10, tzinfo=UTC)
        cells = row_cells(
            agent(
                "a",
                "waiting",
                75,
                source="cursor",
                waitingInferred=True,
                repo="village",
                gitBranch="main",
                model="claude-opus-5-5",
                tokensIn=1_200_000,
                tokensOut=300_000,
                lastEventAt="2026-10-19T12:00:00+00:00",
            ),
            now,
        )
        assert cells == [
            "waiting?",
            "cursor",
            "1m15s",
            "a",
            "village:main",
            "claude-opus-5-5",
            "1.5M",
            "10s ago",
        ]

    def test_the_account_goes_in_front_of_the_name(self):
        assert row_cells(agent("a", "done", account="work", name="Fix CI", unread=True))[3] == "● work · Fix CI"


def test_a_session_from_long_ago_is_counted_in_days():
    assert [dur(s) for s in (59, 3 * 3600, 12.5 * 86400)] == ["59s", "3h00m", "12d12h"]


def test_search_needs_every_word_in_the_name_the_repo_or_the_account():
    sessions = [
        {"name": "Fix the login page", "repo": "shop", "account": "work"},
        {"name": "Fix CI", "repo": "village", "account": None},
    ]
    assert [s["name"] for s in matching(sessions, "FIX shop")] == ["Fix the login page"]
    assert len(matching(sessions, "")) == 2


class TestUsage:
    def test_the_chart_keeps_the_newest_buckets_on_the_right(self):
        buckets = [{"in": 100, "out": 0}, {"in": 0, "out": 0}, {"in": 25, "out": 0}]
        # A quarter of the peak is half the height on the square root scale: one full row of two.
        assert chart(buckets, 5) == ["  █  ", "  █ █"]

    def test_the_chart_drops_the_oldest_buckets_when_narrow(self):
        assert chart([{"in": 1, "out": 0}, {"in": 0, "out": 0}], 1, 1) == [" "]

    def test_a_quiet_stretch_says_so(self):
        assert chart([{"in": 0, "out": 0}], 3) == ["   ", "   "]
        assert usage_caption({"bucketS": 60, "buckets": [{"in": 0, "out": 0}]}, 10).startswith("no token usage")

    def test_the_caption_sums_only_what_is_on_screen(self):
        usage = {"bucketS": 60, "buckets": [{"in": 9_000_000, "out": 0}, {"in": 1000, "out": 500}]}
        assert usage_caption(usage, 1) == "1.5k tokens / 1m00s"

    def test_the_stats_match_the_web_strip(self):
        stats = {"turns": 3, "toolCalls": 12, "benchVisits": 1, "failures": 0}
        assert stats_line(stats) == "3 turns  12 tool calls  1 bench visits  0 failures  today"


def plain(lines: list[list[dict]]) -> list[str]:
    return ["".join(span["t"] for span in line) for line in lines]


class TestDetail:
    def test_the_terminal_comes_last_so_the_newest_output_is_at_the_bottom(self):
        lines = detail_lines(
            {
                "sessionId": "s",
                "name": "village",
                "state": "working",
                "stateAgeS": 3,
                "resumeCommand": "claude --resume s",
                "screen": {"source": "tmux", "lines": [[{"t": "●", "fg": 114}, {"t": " Bash(ls)"}], [{"t": "❯ "}]]},
            },
            60,
        )
        text = plain(lines)
        assert text[0] == "village"
        assert "  claude --resume s" in text
        assert text[-3:] == ["TERMINAL", "● Bash(ls)", "❯ "]
        assert lines[-2][0] == {"t": "●", "fg": 114}, "the pane's own colours are kept"

    def test_a_rebuilt_terminal_says_so(self):
        lines = detail_lines({"sessionId": "s", "screen": {"source": "transcript", "lines": [[{"t": "❯ hi"}]]}}, 60)
        assert plain(lines)[-2:] == ["TERMINAL (rebuilt from the transcript)", "❯ hi"]

    def test_without_any_chat_the_last_prompt_is_shown(self):
        lines = detail_lines({"sessionId": "s", "screen": {"lines": []}, "lastPrompt": "fix it"}, 60)
        assert plain(lines)[-2:] == ["LAST PROMPT", "  fix it"]

    def test_it_says_why_an_agent_waits_and_where_it_works(self):
        detail = {"sessionId": "s", "state": "waiting", "why": "Permission to run Bash: make", "cwd": "/work/shop"}
        text = plain(detail_lines({**detail, "recentTools": [{"name": "Bash", "detail": "make", "ok": False}]}, 60))
        assert "Permission to run Bash: make" in text
        assert "/work/shop" in text
        assert "  Bash  make  failed" in text

    def test_a_failed_tool_and_the_state_stand_out(self):
        tools = [{"name": "Bash", "detail": "make", "ok": False}, {"name": "Read", "detail": "a.py", "ok": True}]
        lines = detail_lines({"sessionId": "s", "state": "failed", "stateAgeS": 3, "recentTools": tools}, 60)
        red = xterm256(top.STATE_COLOUR["failed"])
        assert [s["t"].strip() for line in lines for s in line if s.get("fg") == red] == ["● failed", "3s", "failed"]

    def test_tools_line_up_and_a_very_long_name_does_not_push_the_others_away(self):
        names = ["Bash", "WebFetch", "mcp__some-server__a_very_long_tool_name"]
        tools = [{"name": name, "detail": "detail", "ok": False} for name in names]
        text = plain(detail_lines({"sessionId": "s", "recentTools": tools}, 40))
        assert "  Bash          detail  failed" in text
        assert "  WebFetch      detail  failed" in text
        assert max(map(len, text)) <= 40

    def test_a_command_of_several_lines_stays_on_one(self):
        tools = [{"name": "Bash", "detail": "cd shop\n\tmake <<'E'\r\nx\nE", "ok": True}]
        assert "  Bash  cd shop make <<'E' x E" in plain(detail_lines({"sessionId": "s", "recentTools": tools}, 60))

    def test_the_session_id_is_not_repeated_when_the_resume_command_has_it(self):
        text = "\n".join(
            plain(detail_lines({"sessionId": "s-1", "name": "shop", "resumeCommand": "claude --resume s-1"}, 60))
        )
        assert text.count("s-1") == 1
        assert "s-1" in plain(detail_lines({"sessionId": "s-1", "name": "gallery"}, 60))

    def test_nothing_is_wider_than_the_pane(self):
        wide = [[{"t": "x" * 50, "b": 1}, {"t": "y" * 50, "fg": 3}]]
        lines = detail_lines({"sessionId": "s", "name": "n " * 80, "screen": {"lines": wide}}, 30)
        assert all(len(t) <= 30 for t in plain(lines))

    def test_wrapping_keeps_each_spans_style(self):
        assert wrap([{"t": "abc", "b": 1}, {"t": "def", "fg": 2}], 4) == [
            [{"t": "abc", "b": 1}, {"t": "d", "fg": 2}],
            [{"t": "ef", "fg": 2}],
        ]


def test_state_colours_land_on_the_xterm_cube():
    assert xterm256(0x000000) == 16
    assert xterm256(0xFFFFFF) == 231


class TestDaemon:
    @pytest.fixture
    def sent(self, monkeypatch):
        """Every request the client makes, answered with a token or an ok."""
        requests = []

        def urlopen(request, timeout):
            requests.append(request)
            body = {"token": "t0k"} if request.full_url.endswith("/api/session") else {"ok": True}
            return io.BytesIO(json.dumps(body).encode())

        monkeypatch.setattr(top.urllib.request, "urlopen", urlopen)
        return requests

    def test_actions_carry_the_token_and_json_and_no_origin(self, sent):
        Daemon("http://127.0.0.1:8847").act("a/b", "rename", {"title": "x"})
        post = sent[-1]
        assert post.full_url == "http://127.0.0.1:8847/api/agents/a%2Fb/rename"
        assert post.get_method() == "POST"
        assert post.get_header("X-village-token") == "t0k"
        assert post.get_header("Content-type") == "application/json"
        assert post.get_header("Origin") is None
        assert json.loads(post.data) == {"title": "x"}

    def test_the_token_is_fetched_once(self, sent):
        daemon = Daemon("http://127.0.0.1:8847")
        daemon.act("a", "dismiss")
        daemon.act("a", "dismiss")
        assert sum(r.full_url.endswith("/api/session") for r in sent) == 1

    def test_an_unreachable_daemon_is_a_readable_error(self, monkeypatch):
        def refuse(request, timeout):
            raise top.urllib.error.URLError("refused")

        monkeypatch.setattr(top.urllib.request, "urlopen", refuse)
        with pytest.raises(RuntimeError, match="unreachable"):
            Daemon("http://127.0.0.1:1").get("/api/world")


UP, DOWN, RIGHT, LEFT = (b"\x1b[1;3" + arrow for arrow in (b"A", b"B", b"C", b"D"))
PLAIN_KEYS = ("UP", "DOWN", "LEFT", "RIGHT", "HOME", "END", "ENTER", "PPAGE", "NPAGE")


class TestNavigation:
    @pytest.fixture
    def screen(self):
        # Top without curses: handle() only touches state for the navigation keys.
        t = object.__new__(top.Top)
        t.agents = [agent("a", "working"), agent("b", "done")]
        t.selected, t.detail, t.note = "a", None, ""
        t.focus_detail, t.detail_scroll, t.detail_h, t._next_detail, t.follow = False, 0, 10, 0, True
        t.show_usage, t.terminal = False, None
        return t

    def test_alt_arrows_pick_and_open_an_agent_and_plain_ones_scroll_it(self, screen):
        screen.handle(DOWN)
        assert (screen.selected, screen.focus_detail) == ("b", False)
        screen.handle(RIGHT)
        screen.handle(top.curses.KEY_DOWN)
        screen.handle(top.curses.KEY_NPAGE)
        assert (screen.selected, screen.focus_detail, screen.detail_scroll) == ("b", True, 11)
        screen.handle(top.curses.KEY_UP)
        assert (screen.selected, screen.detail_scroll) == ("b", 10)

    def test_without_alt_no_key_does_anything_in_the_list(self, screen):
        for key in (*"jklhpgGnrsduq\n\r\x1b\x11", *(getattr(top.curses, "KEY_" + k) for k in PLAIN_KEYS)):
            assert screen.handle(key)
            assert (screen.selected, screen.focus_detail) == ("a", False), repr(key)

    def test_no_other_key_leaves_a_chat(self, screen):
        screen.handle(RIGHT)
        for key in ("\x1b", "\x11", "q", "\n", top.curses.KEY_LEFT):
            assert screen.handle(key)
            assert screen.focus_detail, repr(key)
        screen.handle(LEFT)
        assert not screen.focus_detail

    def test_scrolling_up_stops_following_the_newest_output_until_end(self, screen):
        screen.handle(RIGHT)
        screen.handle(top.curses.KEY_UP)
        assert not screen.follow
        screen.handle(top.curses.KEY_END)
        assert screen.follow
        screen.handle(top.curses.KEY_HOME)
        screen.handle(LEFT)
        screen.handle(DOWN)
        assert screen.follow, "a newly picked agent opens on its newest output"

    def test_leaving_a_scrolled_chat_returns_the_preview_to_the_newest_output(self, screen):
        press(screen, RIGHT, top.curses.KEY_PPAGE, LEFT)
        assert screen.follow, "the list has no keys to scroll it back"

    def test_u_shows_and_hides_the_usage_chart_from_the_list(self, screen):
        screen.handle(b"\x1bu")
        assert screen.show_usage
        screen.handle(b"\x1bu")
        assert not screen.show_usage

    def test_paging_only_scrolls_inside_the_chat(self, screen):
        screen.handle(top.curses.KEY_NPAGE)
        assert screen.detail_scroll == 0


class FakeCurses:
    """A screen that remembers what was drawn where, and types the keys it is given."""

    def __init__(self, height: int = 24, width: int = 80) -> None:
        self.size, self.keys, self.cursor = (height, width), [], None
        self.erase()

    def getmaxyx(self):
        return self.size

    def erase(self):
        self.rows = [" " * self.size[1]] * self.size[0]

    def addstr(self, y, x, text, attr=0):
        assert x + len(text) <= self.size[1], f"curses would refuse this: {text!r}"
        self.rows[y] = self.rows[y][:x] + text + self.rows[y][x + len(text) :]
        self.cursor = (y, x + len(text))  # drawing drags the cursor along, as in curses

    def move(self, y, x):
        self.cursor = (y, x)

    def get_wch(self):
        if not self.keys:
            raise top.curses.error("no input")
        return self.keys.pop(0)

    def refresh(self): ...

    def timeout(self, ms): ...

    def find(self, text: str) -> int:
        return next(i for i, row in enumerate(self.rows) if text in row)


class FakeDaemon:
    """Answers like villaged, and remembers what it was asked to do."""

    def __init__(self) -> None:
        self.agents = [
            agent("a", "working", spawnedAt="1", lastPrompt="go", source="claude", pid=1),
            agent("b", "done", spawnedAt="2", lastPrompt="go", source="claude"),
        ]
        self.lines = [[{"t": "● all done"}]]
        self.extra: dict = {}
        self.sessions: list[dict] = []
        self.acted: list = []
        self.refusal: str | None = None

    def get(self, path):
        if path == "/api/world":
            sizes = Counter(a["group"] for a in self.agents if a.get("group"))
            return {"agents": self.agents, "groups": [group(g, n) for g, n in sizes.items()]}
        return {"sessions": self.sessions} if path == "/api/sessions" else {}

    def detail(self, sid, screen=True):
        self.asked_for_screen = screen
        return {
            "sessionId": sid,
            "name": sid,
            "canPrompt": True,
            "canStop": True,
            "screen": {"source": "tmux", "lines": self.lines},
            **self.extra,
        }

    def act(self, sid, action, payload=None):
        if self.refusal:
            raise RuntimeError(self.refusal)
        self.acted.append((sid, action, payload))


class FakeTerminal:
    """Stands in for the agent's tmux pane."""

    def __init__(self) -> None:
        self.sent = b""
        self.pid = 1
        self.alive = True
        self.commands: list[str] = []
        self.wheeled: list[int] = []
        self.closed = False
        self.busy = False
        self.size: tuple[int, int] | None = None
        self.frame = Frame([[{"t": "● all done"}], [], [{"t": "❯ "}]], cursor_y=2, cursor_x=2)
        self.past = [[{"t": f"line {i}"}] for i in range(200)]

    def view(self, history=False):
        return (replace(self.frame, lines=self.past) if history else self.frame) if self.alive else None

    def fit(self, width, height):
        self.size = (width, height)

    def send(self, data):
        self.sent += data
        return self.alive

    def wheel(self, notches, column, row):
        self.wheeled.append(notches)

    def close(self):
        self.closed = True

    def command(self, text):
        if not self.busy:
            self.commands.append(text)
        return not self.busy


@pytest.fixture
def pane(monkeypatch):
    """The terminal of agent `a`. Agent `b` has no process, so no terminal."""
    fake = FakeTerminal()
    monkeypatch.setattr(top.Terminal, "open", lambda pid: fake)
    return fake


@pytest.fixture
def app(monkeypatch, pane):
    monkeypatch.setattr(top.curses, "has_colors", lambda: False)
    monkeypatch.setattr(top.curses, "curs_set", lambda visible: None)
    monkeypatch.setattr(top.curses, "keyname", lambda key: b"")  # needs a real screen
    monkeypatch.setattr(top, "background_job", lambda session_id: None)
    monkeypatch.setattr(top.shutil, "which", lambda name: None)  # what is installed here is no business of a test
    t = top.Top(FakeCurses(), FakeDaemon())
    t.poll()
    return t


def press(app, *keys) -> None:
    for key in keys:
        app.handle(key)


PAGE_UP, PAGE_DOWN = b"\x1b[5~", b"\x1b[6~"
LINE_UP, LINE_DOWN = b"\x1bk", b"\x1bj"
SHIFT_UP = b"\x1b[1;2A"
#: A mouse as terminals report it, in the newer form and in the one tmux uses for some: the button, then where it is.
WHEEL_UP, WHEEL_DOWN = b"\x1b[<64;10;5M", b"\x1b[<65;10;5M"
OLD_WHEEL_UP, OLD_WHEEL_DOWN = b"\x1b[M`*%", b"\x1b[Ma*%"
CLICK, OLD_CLICK = b"\x1b[<0;10;5M\x1b[<0;10;5m", b"\x1b[M *%\x1b[M#*%"


class TestInsideAnAgentsTerminal:
    def test_every_key_goes_to_claude_itself(self, app, pane):
        press(app, RIGHT)
        for data in (b"/", b"\x1b[Z", b"\x1b", b"\x03", b"\x11", b"q", "ü".encode(), b"\r"):
            app.type(data)
        assert pane.sent == b"/\x1b[Z\x1b\x03\x11q" + "ü".encode() + b"\r"
        assert app.focus_detail

    def test_arrow_keys_arrive_in_the_form_claude_reads(self, app, pane):
        press(app, RIGHT)
        app.type(b"\x1bOA")
        assert pane.sent == b"\x1b[A"

    def test_the_cursor_is_where_claude_has_it(self, app):
        press(app, RIGHT)
        app.draw()
        at = app.screen.find("❯")
        assert app.screen.cursor == (at, 2)
        assert app.screen.find("● all done") == at - 2

    def test_the_cursor_does_not_flicker_while_the_chat_redraws(self, app, monkeypatch):
        press(app, RIGHT)
        app.draw()
        shown = []
        monkeypatch.setattr(top.curses, "curs_set", shown.append)
        app.draw()
        assert 0 not in shown

    def test_a_pane_taller_than_the_window_shows_its_end(self, app, pane):
        pane.frame = Frame(pane.past, cursor_y=199, cursor_x=3)
        press(app, RIGHT)
        app.draw()
        assert app.screen.cursor == (app.screen.find("line 199"), 3)

    def test_a_pane_wider_than_the_window_wraps_and_the_cursor_follows(self, app, pane):
        pane.frame = Frame([[{"t": "─" * 200}], [{"t": "❯ " + "x" * 100}]], cursor_y=1, cursor_x=102)
        press(app, RIGHT)
        app.draw()
        at = app.screen.find("❯ x")
        assert app.screen.rows[at - 1] == "─" * 80, "a rule is cut, not doubled"
        assert app.screen.cursor == (at + 1, 22)

    def test_page_up_reads_back_and_typing_returns_to_now(self, app, pane):
        press(app, RIGHT)
        app.draw()
        app.type(PAGE_UP)
        app.draw()
        assert not any("line 199" in row for row in app.screen.rows)
        assert any("more lines" in row for row in app.screen.rows)
        app.type(PAGE_DOWN)
        app.draw()
        app.type(PAGE_UP + PAGE_UP)
        assert pane.sent == b""
        app.type(b"x")
        app.draw()
        assert pane.sent == b"x"
        app.screen.find("● all done")

    def test_a_full_screen_claude_does_its_own_paging(self, app, pane):
        pane.frame = replace(pane.frame, alternate=True)
        press(app, RIGHT)
        app.draw()
        app.type(PAGE_UP)
        assert pane.sent == PAGE_UP

    @pytest.mark.parametrize(
        ("up", "down", "lines"),
        [(LINE_UP, LINE_DOWN, 1), (WHEEL_UP, WHEEL_DOWN, 3), (OLD_WHEEL_UP, OLD_WHEEL_DOWN, 3)],
    )
    def test_alt_k_and_j_and_the_wheel_scroll_by_lines(self, app, pane, up, down, lines):
        pane.frame = Frame(pane.past, cursor_y=199, cursor_x=3)
        press(app, RIGHT)
        app.draw()
        at = app.screen.find("line 199")
        app.type(up + up)
        app.draw()
        assert app.screen.find(f"line {199 - 2 * lines}") == at
        assert any(f"{2 * lines} more lines" in row for row in app.screen.rows)
        app.type(down)
        app.draw()
        assert app.screen.find(f"line {199 - lines}") == at
        app.type(down)
        app.draw()
        assert app.follow, "back at the bottom it is live again"
        assert pane.sent == b""

    def test_a_click_is_not_typed_into_the_chat(self, app, pane):
        press(app, RIGHT)
        app.type(CLICK + b"a" + OLD_CLICK + b"b")
        assert pane.sent == b"ab"
        assert app.follow

    def test_scrolling_right_after_typing_sends_only_what_was_typed(self, app, pane):
        press(app, RIGHT)
        app.draw()
        app.type(b"a" + LINE_UP + LINE_DOWN + b"b")
        assert pane.sent == b"ab"

    def test_a_key_held_down_while_it_was_busy_scrolls_all_the_way(self, app, pane):
        pane.frame = replace(pane.frame, alternate=True)
        press(app, RIGHT)
        app.draw()
        app.type(LINE_UP * 2000)
        assert (pane.wheeled, pane.sent) == ([-2000], b"")

    def test_shift_arrows_are_the_agents(self, app, pane):
        press(app, RIGHT)
        app.draw()
        app.type(SHIFT_UP)
        assert (pane.sent, app.follow) == (SHIFT_UP, True)

    def test_a_full_screen_program_is_scrolled_with_its_own_wheel(self, app, pane):
        pane.frame = replace(pane.frame, alternate=True)
        press(app, RIGHT)
        app.draw()
        app.type(WHEEL_UP + WHEEL_UP)
        app.type(OLD_WHEEL_DOWN)
        app.type(LINE_UP)
        app.type(LINE_DOWN)
        assert (pane.wheeled, pane.sent, app.follow) == ([-2, 1, -1, 1], b"", True)

    @pytest.mark.parametrize("cut", range(1, len(WHEEL_UP)))
    def test_a_mouse_report_that_arrives_in_two_parts_is_read_as_one(self, app, monkeypatch, cut):
        parts = [b"x" + WHEEL_UP[:cut], WHEEL_UP[cut:]]
        monkeypatch.setattr(top.os, "get_terminal_size", lambda: top.os.terminal_size((80, 24)))
        monkeypatch.setattr(top.sys, "stdin", SimpleNamespace(fileno=lambda: 0))
        monkeypatch.setattr(top.select, "select", lambda r, w, x, wait: (r if parts else [], [], []))
        monkeypatch.setattr(top.os, "read", lambda fd, size: parts.pop(0))
        assert app._typed(0.1) == b"x" + WHEEL_UP

    def test_when_claude_exits_the_chat_becomes_read_only(self, app, pane):
        press(app, RIGHT)
        pane.alive = False
        app.draw()
        app.draw()
        assert app.terminal is None
        assert app.focus_detail
        assert "ended" in app.note

    def test_it_stays_on_its_agent_when_that_one_leaves_the_list(self, app):
        press(app, RIGHT)
        app.daemon.agents = app.daemon.agents[1:]
        app.poll(force=True)
        assert app.selected == "a"
        app.type(LEFT)
        app.poll(force=True)
        assert (app.selected, app.detail["sessionId"]) == ("b", "b")


class TestAltArrows:
    """The same four keys everywhere: up and down pick the agent, right opens it, left goes back."""

    def test_scrolling_a_chat_does_nothing_in_the_list(self, app):
        before = (app.selected, app.detail_scroll, app.follow)
        press(app, LINE_DOWN, LINE_UP, LINE_UP)
        assert (app.selected, app.detail_scroll, app.follow) == before

    def test_they_pick_and_open_an_agent_in_the_list(self, app):
        press(app, DOWN)
        assert app.selected == "b"
        press(app, UP, RIGHT)
        assert (app.selected, app.focus_detail) == ("a", True)

    def test_left_leaves_a_live_chat_and_is_not_sent_to_claude(self, app, pane):
        press(app, RIGHT)
        app.type(b"ok" + LEFT)
        assert pane.sent == b"ok"
        assert (app.focus_detail, app.terminal) == (False, None)

    def test_the_other_arrows_still_belong_to_claude(self, app, pane):
        press(app, RIGHT)
        app.type(b"\x1b[D\x1b[1;5D")
        assert pane.sent == b"\x1b[D\x1b[1;5D", "and so does ctrl with one, which jumps a word"
        assert app.focus_detail

    def test_up_and_down_go_from_chat_to_chat(self, app, pane):
        press(app, RIGHT)
        app.type(DOWN)
        assert (app.selected, app.focus_detail, app.terminal) == ("b", True, None), "b has no terminal"
        press(app, UP)
        assert (app.selected, app.focus_detail, app.terminal) == ("a", True, pane)
        app.type(UP)
        assert (app.selected, app.terminal) == ("a", pane), "already at the top"
        assert pane.sent == b""

    def test_after_clear_the_chat_follows_the_process_to_its_new_session(self, app, pane):
        press(app, RIGHT)
        fresh = agent("a2", "done", spawnedAt="3", source="claude", pid=1, lastEventAt="2026-10-19T12")
        app.daemon.agents[0]["lastEventAt"] = "2026-10-19T11"
        app.daemon.agents.append(fresh)
        app.poll(force=True)
        assert (app.selected, app.terminal) == ("a2", pane)

    def test_what_is_typed_after_switching_goes_to_the_new_agent_only(self, app, pane, monkeypatch):
        app.daemon.agents[1]["pid"] = 2
        app.poll(force=True)
        other = FakeTerminal()
        monkeypatch.setattr(top.Terminal, "open", lambda pid: {1: pane, 2: other}[pid])
        press(app, RIGHT)
        app.type(b"one" + DOWN + b"two")
        assert (pane.sent, other.sent) == (b"one", b"two")

    def test_left_leaves_a_read_only_chat(self, app):
        press(app, DOWN, RIGHT, LEFT)
        assert (app.selected, app.focus_detail) == ("b", False)

    def test_curses_reports_them_by_name_or_as_a_raw_sequence(self, app, monkeypatch):
        monkeypatch.setattr(top.curses, "keyname", lambda key: {560: b"kLFT3"}.get(key, b"KEY_UP"))
        app.screen.keys = [560]
        assert app._key() == LEFT
        app.screen.keys = [top.curses.KEY_UP]
        assert app._key() == top.curses.KEY_UP
        app.screen.keys = ["\x1b", *"[1;3B"]
        assert app._key() == DOWN


def test_a_row_curses_refuses_does_not_end_the_program(app, monkeypatch):
    """Wide characters take two cells each, so a row can still run off the end of the window."""
    draw = app.screen.addstr

    def refuse(y, x, text, attr=0):
        if "宽" in text:
            raise curses.error("addwstr() returned ERR")
        draw(y, x, text, attr)

    monkeypatch.setattr(app.screen, "addstr", refuse)
    app._rows([[{"t": "宽" * 80}], [{"t": "after"}]], 1, 0, 80)
    assert app.screen.find("after") == 2


class TestBackgroundSessions:
    @pytest.fixture
    def attached(self, app, pane, monkeypatch):
        """Agent `b` runs in the background. The terminals that were attached to it, in order."""
        terminals = []
        app.daemon.agents[1]["pid"] = 5
        monkeypatch.setattr(top.Terminal, "open", lambda pid: pane if pid == 1 else None)
        monkeypatch.setattr(top.shutil, "which", lambda name: "/bin/" + name)
        monkeypatch.setattr(top, "background_job", lambda session_id: "job1" if session_id == "b" else None)

        def attach(job, claude, size):
            terminals.append(FakeTerminal())
            terminals[-1].pid = 99
            return terminals[-1]

        monkeypatch.setattr(top.Terminal, "attach", attach)
        app.poll(force=True)
        return terminals

    def test_its_chat_can_be_typed_in_like_any_other(self, app, attached):
        press(app, DOWN, RIGHT)
        app.type(b"hi")
        assert [t.sent for t in attached] == [b"hi"]
        app.poll(force=True)
        assert app.selected == "b"

    @pytest.mark.parametrize("key", [LEFT, UP])
    def test_leaving_it_closes_the_extra_terminal(self, app, attached, key):
        press(app, DOWN, RIGHT)
        app.type(key)
        assert attached[0].closed

    def test_one_that_cannot_be_attached_is_not_tried_over_and_over(self, app, attached):
        press(app, DOWN, RIGHT)
        attached[0].alive = False
        app.draw()
        app.poll(force=True)
        app.poll(force=True)
        assert (len(attached), app.terminal) == (1, None)

    def test_plain_left_at_an_empty_prompt_is_held_back(self, app, pane):
        """There it means "move this session to the background", which nobody wants from a stray arrow."""
        rule = [{"t": "─" * 20}]
        pane.frame = Frame([rule, [{"t": "❯"}], rule], cursor_y=1, cursor_x=2)
        press(app, RIGHT)
        app.type(b"\x1bOD")
        assert pane.sent == b""
        assert "alt+←" in app.note
        pane.frame = Frame([rule, [{"t": "❯ draft"}], rule], cursor_y=1, cursor_x=7)
        app.type(b"\x1bOD")
        assert pane.sent == b"\x1b[D"


class TestReadOnlyChat:
    def test_it_says_why_you_cannot_type(self, app):
        app.daemon.extra = {"canPrompt": False, "promptBlockedReason": "Not in tmux."}
        press(app, DOWN, RIGHT)
        app.poll(force=True)
        app.draw()
        assert "read only: Not in tmux." in app.screen.rows[1]

    def test_alt_k_and_j_and_the_wheel_scroll_it_and_a_click_does_nothing(self, app, monkeypatch):
        app.daemon.lines = [[{"t": f"line {i}"}] for i in range(200)]
        press(app, DOWN, RIGHT)
        app.poll(force=True)
        app.draw()
        bottom = app.detail_scroll
        buttons = [curses.BUTTON4_PRESSED, curses.BUTTON4_PRESSED, curses.BUTTON5_PRESSED, curses.BUTTON1_PRESSED]
        monkeypatch.setattr(top.curses, "getmouse", lambda: (0, 10, 5, 0, buttons.pop(0)))
        app.screen.keys = [*"\x1bk\x1bk\x1bj", *[curses.KEY_MOUSE] * 4]  # held down, so they queue up
        where = []
        while app.screen.keys:
            if (key := app._key()) is not None:
                app.handle(key)
            where.append(bottom - app.detail_scroll)
        assert where == [1, 2, 1, 4, 7, 4, 4]

    def test_it_scrolls_after_a_full_screen_program(self, app, pane):
        pane.frame = replace(pane.frame, alternate=True)
        press(app, RIGHT)
        app.draw()
        app.daemon.lines = [[{"t": f"line {i}"}] for i in range(200)]
        press(app, DOWN)
        app.poll(force=True)
        app.draw()
        bottom = app.detail_scroll
        press(app, LINE_UP)
        assert app.detail_scroll == bottom - 1

    def test_it_opens_up_once_the_agent_has_a_terminal(self, app, pane):
        press(app, DOWN, RIGHT)
        assert app.terminal is None
        app.daemon.agents[1]["pid"] = 2
        app.poll(force=True)
        assert app.terminal is pane


class TestRenaming:
    def rename(self, app, *keys) -> None:
        app.screen.keys = ["\x15", *keys, "\r"]
        press(app, b"\x1br")

    def test_claude_gets_the_new_name_too(self, app, pane):
        app.daemon.agents[0]["state"] = "done"
        app.poll(force=True)
        self.rename(app, *"shop fix")
        assert app.daemon.acted == [("a", "rename", {"title": "shop fix"})]
        assert pane.commands == ["/rename shop fix"]
        assert "in claude too" in app.note

    def test_a_working_claude_is_not_interrupted_and_the_note_says_so(self, app, pane):
        self.rename(app, *"shop fix")
        assert app.daemon.acted == [("a", "rename", {"title": "shop fix"})]
        assert pane.commands == []
        assert "only here" in app.note

    def test_a_draft_in_the_prompt_is_left_alone(self, app, pane):
        app.daemon.agents[0]["state"], pane.busy = "done", True
        app.poll(force=True)
        self.rename(app, *"shop fix")
        assert "only here" in app.note

    def test_an_agent_without_a_terminal_is_renamed_here(self, app, pane):
        press(app, DOWN)
        self.rename(app, *"shop fix")
        assert app.daemon.acted == [("b", "rename", {"title": "shop fix"})]
        assert pane.commands == []
        assert "only here" in app.note

    def test_a_refused_name_or_an_empty_one_does_not_reach_claude(self, app, pane):
        app.daemon.agents[0]["state"] = "done"
        app.poll(force=True)
        self.rename(app)
        app.daemon.refusal = "Keep the name under 120 characters."
        self.rename(app, *"long")
        assert pane.commands == []
        assert "120 characters" in app.note


class TestAltCommands:
    """Alt marks a key as agent-top's own, so the commands work the same inside a chat."""

    def test_they_work_in_a_live_chat_and_never_reach_claude(self, app, pane):
        press(app, RIGHT)
        app.screen.keys = ["\x15", *"shop", "\r"]
        app.type(b"\x1br")
        assert app.daemon.acted == [("a", "rename", {"title": "shop"})]
        app.type(b"\x1bu")
        assert app.show_usage
        assert pane.sent == b""
        assert app.terminal is pane, "still in the chat"

    def test_dismissing_an_open_chat_goes_back_to_the_list(self, app):
        press(app, RIGHT)
        app.screen.keys = ["y"]
        app.type(b"\x1bd")
        assert not app.focus_detail

    def test_alt_q_quits_from_anywhere(self, app):
        assert app.handle(b"\x1bq") is False
        press(app, RIGHT)
        assert app.type(b"x") is True
        assert app.type(b"\x1bq") is False

    def test_an_alt_key_that_is_not_ours_goes_to_claude(self, app, pane):
        press(app, RIGHT)
        app.type(b"\x1bb")
        assert pane.sent == b"\x1bb"

    def test_alt_with_a_letter_is_read_as_one_key(self, app):
        app.screen.keys = ["\x1b", "n"]
        assert app._key() == b"\x1bn"


class TestNewSession:
    @pytest.fixture
    def started(self, app, pane, monkeypatch, tmp_path):
        """Folders new sessions were started in. The selected agent works in `tmp_path / "shop"`."""
        folders = []
        (tmp_path / "shop").mkdir()
        (tmp_path / "shipping").mkdir()
        app.agents[0]["cwd"] = str(tmp_path / "shop")
        pane.pid = 9
        monkeypatch.setattr(top.shutil, "which", lambda name: "/bin/" + name)
        monkeypatch.setattr(top.Terminal, "start", lambda folder, claude: folders.append(folder) or pane)
        return folders

    def test_n_starts_one_where_the_selected_agent_works_and_opens_it(self, app, pane, started, tmp_path):
        app.screen.keys = ["\r"]
        press(app, b"\x1bn")
        assert started == [str(tmp_path / "shop")]
        app.draw()
        assert "new session" in app.screen.rows[1]
        app.type(b"hi")
        assert pane.sent == b"hi", "ready to type before the daemon has heard of it"

    def test_the_list_ends_with_a_row_that_starts_one(self, app, pane, started, tmp_path):
        press(app, DOWN, DOWN, DOWN)
        app.draw()
        assert app.screen.find("+ new claude session") == app.screen.find("done        claude") + 2
        app.screen.keys = ["\r"]
        press(app, RIGHT)
        assert started == [str(tmp_path / "shop")], "where the last active session works, unless you change it"
        assert app.terminal is pane

    def test_cancelling_there_stays_on_the_row(self, app, started):
        press(app, DOWN, DOWN)
        app.screen.keys = ["\x1b"]
        press(app, RIGHT)
        app.poll(force=True)
        app.draw()
        assert (started, app.focus_detail, app.current()) == ([], False, None)
        press(app, UP)
        assert app.selected == "b"

    def test_going_from_chat_to_chat_skips_the_row(self, app, started):
        press(app, DOWN, RIGHT, DOWN)
        assert (app.selected, app.focus_detail) == ("b", True)

    def test_the_chat_takes_its_name_once_the_daemon_knows_the_session(self, app, started):
        app.screen.keys = ["\r"]
        press(app, b"\x1bn")
        app.daemon.agents.append(agent("c", "spawning", spawnedAt="3", source="claude", pid=9, name="shop / main"))
        app.poll(force=True)
        app.draw()
        assert app.selected == "c"
        assert "shop / main" in app.screen.rows[1]

    def test_tab_completes_the_folder(self, app, started, tmp_path):
        app.screen.keys = ["\x15", *str(tmp_path), "/", "s", "\t", "o", "\t", "\r"]
        press(app, b"\x1bn")
        assert started == [str(tmp_path / "shop")], "both start with sh, only one with sho"

    def test_a_folder_that_does_not_exist_asks_again(self, app, started, tmp_path):
        app.screen.keys = ["x", "\r", "\x7f", "\r"]
        press(app, b"\x1bn")
        assert started == [str(tmp_path / "shop")]

    def test_up_and_down_go_through_the_folders_agents_work_in(self, app, started, tmp_path):
        app.agents[1]["cwd"] = str(tmp_path / "shipping")
        app.screen.keys = [top.curses.KEY_DOWN, "\r"]
        press(app, b"\x1bn")
        assert started == [str(tmp_path / "shipping")]

    def test_esc_starts_nothing(self, app, started):
        app.screen.keys = ["\x1b"]
        press(app, b"\x1bn")
        assert (started, app.focus_detail) == ([], False)

    def test_it_works_in_an_empty_village(self, app, started):
        app.daemon.agents = []
        app.poll(force=True)
        app.screen.keys = ["\r"]
        press(app, b"\x1bn")
        assert started == [top.os.getcwd()]

    def test_a_missing_claude_or_tmux_is_a_note_not_a_crash(self, app, started, monkeypatch):
        monkeypatch.setattr(top.Terminal, "start", lambda folder, claude: None)
        app.screen.keys = ["\r"]
        press(app, b"\x1bn")
        assert "tmux" in app.note
        monkeypatch.setattr(top.shutil, "which", lambda name: None)
        press(app, b"\x1bn")
        assert "claude" in app.note
        assert not app.focus_detail


class TestOpencode:
    """An opencode session is used like a Claude one. Only the program behind it is another."""

    ROWS = ("+ new claude session", "+ new opencode session")

    @pytest.fixture
    def app(self, app, pane, monkeypatch, tmp_path):
        """Agent `a` is an opencode session in a terminal, and both programs are installed."""
        self.started, self.told = [], []
        monkeypatch.setattr(top.shutil, "which", lambda name: "/bin/" + name)
        monkeypatch.setattr(top, "running_sessions", dict)
        monkeypatch.setattr(
            top.Terminal,
            "start",
            lambda folder, program, resume=None: self.started.append((folder, program, resume)) or pane,
        )
        monkeypatch.setattr(top, "opencode_api", lambda *command: self.told.append(command))
        app.new_rows = list(top.NEW_ROWS)
        for a in app.daemon.agents:
            a.update(source="opencode", cwd=str(tmp_path))
        app.poll(force=True)
        return app

    def test_its_chat_opens_live(self, app, pane):
        press(app, RIGHT)
        app.type(b"hello")
        assert pane.sent == b"hello"

    def test_the_list_offers_a_new_session_of_each(self, app):
        app.draw()
        rows = [app.screen.find(row) for row in self.ROWS]
        assert rows[1] == rows[0] + 1

    @pytest.mark.parametrize("nth", [0, 1])
    def test_each_row_starts_its_own_program(self, app, tmp_path, nth):
        press(app, *[DOWN] * (2 + nth))
        app.draw()
        assert app.selected == app.new_rows[nth]
        app.screen.keys = ["\r"]
        press(app, RIGHT)
        assert self.started == [(str(tmp_path), ("/bin/claude", "/bin/opencode")[nth], None)]

    def test_alt_n_starts_another_one_like_the_selected_and_says_which(self, app, monkeypatch):
        asked = []
        monkeypatch.setattr(app, "ask", lambda title, *_: asked.append(title))
        press(app, b"\x1bn")
        assert asked == ["new opencode session"]

    def test_only_installed_programs_are_offered(self, app, monkeypatch):
        monkeypatch.setattr(top.shutil, "which", lambda name: "/bin/opencode" if name == "opencode" else None)
        assert top.Top(app.screen, app.daemon).new_rows == ["new opencode"]
        monkeypatch.setattr(top.shutil, "which", lambda name: None)
        assert top.Top(app.screen, app.daemon).new_rows == ["new"], "a note says what is missing"

    @pytest.mark.parametrize(
        ("state", "title"), [("sleeping", "closed, enter resumes it"), ("waiting", "no terminal, enter opens one")]
    )
    def test_enter_opens_one_without_a_terminal(self, app, pane, monkeypatch, tmp_path, state, title):
        monkeypatch.setattr(top.Terminal, "open", lambda pid: None)
        detail = {"sessionId": "a", "state": state, "source": "opencode", "closed": True, "resumeFolder": str(tmp_path)}
        monkeypatch.setattr(app.daemon, "detail", lambda sid, screen=True: detail)
        press(app, RIGHT)
        app.poll(force=True)
        app.draw()
        assert title in app.screen.rows[1]
        press(app, "\r")
        assert self.started == [(str(tmp_path), "/bin/opencode", "a")]
        assert app.terminal is pane

    def test_a_new_name_reaches_opencode_even_while_it_works(self, app):
        app.agents[0]["state"] = "working"
        app.screen.keys = ["\x15", *"cart", "\r"]
        press(app, b"\x1br")
        assert self.told == [("opencode", "session.update", "a", "--data", '{"title": "cart"}')]
        assert app.note == "renamed, in opencode too."

    def test_a_name_that_did_not_reach_it_is_said(self, app, monkeypatch):
        def refuse(*_):
            raise Refused("Could not reach opencode")

        monkeypatch.setattr(top, "opencode_api", refuse)
        app.screen.keys = ["\x15", *"cart", "\r"]
        press(app, b"\x1br")
        assert app.note == "renamed only here: Could not reach opencode"

    def test_stopping_says_what_it_does_and_how_to_go_on(self, app, monkeypatch):
        said = []
        monkeypatch.setattr(app, "confirm", lambda title, body: said.append(body) or True)
        press(app, b"\x1bs")
        assert said == ["Ends its turn and closes its terminal. The session can be resumed."]
        assert app.note.endswith("opencode --session a")

    def test_the_note_after_it_ended_names_it(self, app, pane):
        press(app, RIGHT)
        pane.alive = False
        app.type(b"x")
        assert app.note.startswith("opencode has ended here")


def test_a_faded_text_is_grey_and_a_coloured_one_is_dimmer():
    assert faded({"t": "plain", "b": 1}) == {"t": "plain", "fg": 244, "b": 0, "d": 0}
    assert faded({"t": "+ added", "fg": 114}) == {"t": "+ added", "fg": 114, "b": 0, "d": 1}


def test_the_preview_is_faded_until_you_open_the_chat(app, monkeypatch):
    drawn = []
    monkeypatch.setattr(app, "_attr", lambda span: drawn.append(span.get("fg")) or 0)
    app.draw()
    assert drawn, "the details are on screen"
    assert None not in drawn
    press(app, RIGHT)
    drawn.clear()
    app.draw()
    assert set(drawn) == {None}


class TestTheLook:
    """What is drawn how. The screen has no colours in a test, so they are handed in."""

    BAR = 1 << 24

    @pytest.fixture
    def drawn(self, app, monkeypatch):
        drawn = {}
        draw = app.screen.addstr

        def addstr(y, x, text, attr=0):
            drawn[text.strip()] = attr
            draw(y, x, text, attr)

        monkeypatch.setattr(app.screen, "addstr", addstr)
        return drawn

    def test_the_title_is_no_white_block(self, app, drawn):
        app.draw()
        assert not drawn["Agent Village"] & curses.A_REVERSE

    def test_the_selected_row_is_a_quiet_bar_and_a_white_one_only_without_colours(self, app, drawn, monkeypatch):
        app.draw()
        row = next(text for text in drawn if text.startswith("working"))
        assert drawn[row] & curses.A_REVERSE
        monkeypatch.setattr(app, "_attr", lambda span: self.BAR if span.get("bg") else 0)
        app.draw()
        assert drawn[row] & self.BAR and not drawn[row] & curses.A_REVERSE
        assert not drawn[next(text for text in drawn if text.startswith("done"))] & self.BAR

    def test_a_long_chat_does_not_push_the_details_out_of_view(self, app, pane):
        pane.frame = Frame(pane.past, cursor_y=199)
        app.daemon.extra = {"cwd": "/work/shop", "gitBranch": "fix/rounding"}
        app.poll(force=True)
        app.draw()
        assert (
            app.screen.find("/work/shop  on fix/rounding") < app.screen.find("TERMINAL") < app.screen.find("line 199")
        )

    def test_long_details_leave_half_the_room_to_the_chat(self, app, pane):
        pane.frame = Frame(pane.past, cursor_y=199)
        app.daemon.extra = {"filesTouched": [f"/work/{i}" for i in range(5)], "why": "because " * 200}
        app.poll(force=True)
        app.draw()
        assert app.screen.find("line 199") - app.screen.find("TERMINAL") >= 4

    def test_the_details_keep_their_colours_while_the_chat_is_faded(self, app, pane, monkeypatch):
        spans = []
        monkeypatch.setattr(app, "_attr", lambda span: spans.append(span) or 0)
        pane.frame = Frame([[{"t": "said", "fg": 114, "b": 1}]])
        app.draw()
        assert next(s for s in spans if s.get("t") == "a")["b"] == 1
        assert next(s for s in spans if s.get("t") == "said")["d"] == 1


class TestPreview:
    """In the list, the selected agent's pane is read directly, as in an open chat."""

    def test_it_shows_what_the_pane_shows_now(self, app, pane):
        app.draw()
        pane.frame = Frame([[{"t": "● just printed"}]])
        app.draw()
        app.screen.find("● just printed")
        assert app.daemon.asked_for_screen is False, "nor does the daemon read it a second time"
        assert (app.terminal, pane.sent, pane.size) == (None, b"", None), "it is only looked at"

    def test_an_agent_without_a_pane_is_shown_by_the_daemon(self, app):
        app.daemon.lines = [[{"t": "● from the transcript"}]]
        press(app, DOWN)
        app.poll()
        app.draw()
        app.screen.find("● from the transcript")

    def test_when_the_pane_closes_the_daemon_takes_over(self, app, pane, monkeypatch):
        app.daemon.lines = [[{"t": "● what is left"}]]
        pane.alive = False
        monkeypatch.setattr(top.Terminal, "open", lambda pid: None)
        app.draw()
        app.poll()
        app.draw()
        app.screen.find("● what is left")


class TestAWideWindow:
    @pytest.fixture
    def wide(self, app):
        app.screen.size = (30, 185)
        return app

    def test_the_details_are_next_to_the_list(self, wide):
        wide.draw()
        assert " agents (" in wide.screen.rows[1]
        assert wide.screen.rows[1].index(" details ") > top.LIST_W

    def test_an_open_chat_has_the_window_to_itself(self, wide, pane):
        press(wide, RIGHT)
        wide.draw()
        assert not any("agents (" in row or "│" in row for row in wide.screen.rows)
        assert wide.screen.rows[wide.screen.find("● all done")].startswith("● all done")
        assert pane.size == (185, 27), "and Claude draws for that size"
        press(wide, LEFT)
        wide.draw()
        assert " agents (" in wide.screen.rows[1]


ASK, FIND, MUTE, SUBAGENTS, SLEEPING = b"\x1ba", b"\x1b/", b"\x1bm", b"\x1be", b"\x1bz"


class TestWhatNeedsYou:
    @pytest.fixture
    def bells(self, app, monkeypatch):
        rung = []
        monkeypatch.setattr(top.curses, "beep", lambda: rung.append(1))
        for a in app.daemon.agents:
            a["group"] = "working"
        app.poll(force=True)
        return rung

    def needs(self, app, index: int, **more) -> None:
        app.daemon.agents[index].update(group="needs_you", unread=True, **more)
        app.poll(force=True)
        app.poll(force=True)

    def test_the_bell_rings_once(self, app, bells):
        self.needs(app, 1)
        assert len(bells) == 1

    def test_not_for_the_open_chat_nor_for_a_guess_nor_when_muted(self, app, bells):
        press(app, RIGHT)
        self.needs(app, 0)
        app.type(LEFT)
        self.needs(app, 1, waitingInferred=True)
        app.daemon.agents[1].update(group="working", waitingInferred=False)
        app.poll(force=True)
        press(app, MUTE)
        self.needs(app, 1)
        assert bells == []

    def test_the_open_chat_rings_once_when_you_have_walked_away(self, app, bells, monkeypatch):
        press(app, RIGHT)
        self.needs(app, 0)
        assert bells == [], "you were just typing"
        monkeypatch.setattr(app, "last_key", app.last_key - top.AWAY_S - 1)
        app.poll(force=True)
        app.poll(force=True)
        assert len(bells) == 1

    def test_leaving_a_chat_whose_question_you_have_seen_does_not_ring(self, app, bells):
        press(app, RIGHT)
        self.needs(app, 0)
        app.type(LEFT)
        app.poll(force=True)
        assert bells == []

    def test_alt_a_opens_the_next_one_and_reads_it(self, app, bells):
        self.needs(app, 1)
        press(app, ASK)
        assert (app.selected, app.focus_detail) == ("b", True)
        assert app.daemon.acted == [("b", "read", None)]

    def test_alt_a_says_so_when_nobody_does(self, app, bells):
        press(app, ASK)
        assert not app.focus_detail
        assert "nobody" in app.note

    def test_selecting_an_unread_agent_does_not_read_it(self, app, bells):
        self.needs(app, 1)
        press(app, UP, DOWN)
        assert app.daemon.acted == []


class TestFolding:
    def test_alt_e_unfolds_the_subagents_of_the_selected_agent(self, app):
        app.daemon.agents.insert(1, agent("helper", "working", parentSessionId="a", isSubagent=True, group="working"))
        app.daemon.agents[0]["group"] = "working"
        app.poll(force=True)
        app.draw()
        assert any("+1 a" in row for row in app.screen.rows)
        press(app, SUBAGENTS)
        app.draw()
        assert any("↳ helper" in row for row in app.screen.rows)

    def test_alt_z_shows_every_sleeping_agent(self, app):
        app.daemon.agents = [agent(f"s{i:02}", "sleeping", group="sleeping", lastPrompt="x") for i in range(40)]
        app.poll(force=True)
        app.draw()
        assert "s39" not in app._ids()
        press(app, SLEEPING)
        assert "s39" in app._ids()


class TestClosedSessions:
    @pytest.fixture
    def resumed(self, app, pane, monkeypatch, tmp_path):
        """Sessions that were resumed, with the folder. Agent `b` is closed."""
        started = []
        app.daemon.extra = {"closed": True, "resumeFolder": str(tmp_path)}
        app.daemon.sessions = [
            {"sessionId": "x", "name": "Old plan", "repo": "shop", "account": "work", "state": "dismissed"},
            {"sessionId": "b", "name": "b", "repo": "village", "account": None, "state": "sleeping"},
        ]
        monkeypatch.setattr(top.shutil, "which", lambda name: "/bin/" + name)
        monkeypatch.setattr(top, "running_sessions", dict)
        monkeypatch.setattr(
            top.Terminal, "start", lambda folder, claude, resume=None: started.append((folder, resume)) or pane
        )
        return started

    def test_opening_one_only_reads_it_and_enter_resumes_it(self, app, pane, resumed, tmp_path):
        press(app, DOWN, RIGHT)
        app.poll(force=True)
        app.draw()
        assert "closed, enter resumes it" in app.screen.rows[1]
        assert resumed == []
        press(app, "\r")
        assert resumed == [(str(tmp_path), "b")]
        app.type(b"hi")
        assert pane.sent == b"hi"

    def test_one_that_runs_elsewhere_is_not_started_twice(self, app, resumed, monkeypatch):
        monkeypatch.setattr(top, "running_sessions", lambda: {"b": 7})
        press(app, DOWN, RIGHT)
        app.poll(force=True)
        press(app, "\r")
        assert resumed == []
        assert "already running" in app.note

    def test_a_folder_that_is_gone_is_a_note(self, app, resumed):
        app.daemon.extra["resumeFolder"] = "/no/such/folder"
        press(app, DOWN, RIGHT)
        app.poll(force=True)
        press(app, "\r")
        assert resumed == []
        assert "/no/such/folder" in app.note

    def test_one_that_is_not_in_the_list_is_found_by_name_and_resumed(self, app, resumed, tmp_path):
        app.screen.keys = [*"old", "\r"]
        press(app, FIND)
        app.poll(force=True)
        assert (app.selected, app.focus_detail) == ("x", True)
        press(app, "\r")
        assert resumed == [(str(tmp_path), "x")]

    @pytest.mark.parametrize("size", [(12, 40), (50, 185)])
    def test_the_popup_says_how_to_close_it(self, app, resumed, size):
        app.screen.size = size
        app.screen.keys = ["\x1b"]
        press(app, FIND)
        row = app.screen.find("esc or alt+← close")
        assert "╰" in app.screen.rows[row + 1], "on the last line of the popup"
        assert "│ esc or alt+← close   enter" in app.screen.rows[row]
        left = app.screen.rows[row].index("│ esc")
        assert not app.screen.rows[row - 1][left + 1 :].split("│")[0].strip(), "with nothing showing through above it"

    def test_alt_left_closes_the_popup_and_keeps_the_open_chat(self, app, pane, resumed):
        press(app, RIGHT)
        app.screen.keys = ["o", "\x1b", *"[1;3D"]
        app.type(FIND)
        assert app.screen.keys == []
        assert (app.selected, app.focus_detail, app.terminal) == ("a", True, pane)

    def test_the_results_are_picked_with_the_arrows_and_esc_leaves(self, app, resumed):
        app.screen.keys = [top.curses.KEY_DOWN, "\r"]
        press(app, FIND)
        assert app.selected == "b"
        app.type(LEFT)
        app.screen.keys = ["\x1b"]
        press(app, FIND)
        assert not app.focus_detail


class TestLayout:
    @pytest.mark.parametrize("size", [(12, 40), (12, 200), (60, 41)])
    def test_everything_fits_any_window(self, app, pane, size):
        app.screen.size = size
        app.daemon.agents[0]["name"] = "n" * 300
        app.poll(force=True)
        app.draw()
        pane.frame = Frame(pane.past + [[{"t": "long " * 300}]], cursor_y=200, cursor_x=900)
        press(app, RIGHT)
        app.draw()

    @pytest.mark.parametrize(("agents", "height"), [(2, 19), (18, 22), (40, 24)])
    def test_the_list_has_room_to_breathe_and_grows_up_to_half_the_window(self, app, agents, height):
        app.screen.size = (50, 100)
        app.daemon.agents = [agent(f"s{i:02}", "done", spawnedAt="1", pid=i + 1) for i in range(agents)]
        app.poll(force=True)
        app.draw()
        assert app.screen.find("details") - app.screen.find("agents (") == height

    def test_a_rule_wider_than_the_window_is_cut_not_wrapped(self):
        lines = detail_lines({"screen": {"source": "tmux", "lines": [[{"t": "─" * 200}], [{"t": "x"}]]}}, 40)
        assert plain(lines)[-3:] == ["TERMINAL", "─" * 40, "x"]

    def test_tabs_take_the_room_they_need(self):
        assert plain(wrap([{"t": "a\tb"}], 5)) == ["a   b"]


class TestEditingAName:
    @pytest.mark.parametrize(
        ("keys", "name"),
        [
            (["\x17"], "one three"),
            (["\x7f"], "one twothree"),
            ([top.curses.KEY_DC], "one two hree"),
            (["\x15"], ""),
            ([top.curses.KEY_HOME, "x", top.curses.KEY_END, "y"], "xone two threey"),
        ],
    )
    def test_shell_editing_keys(self, app, keys, name):
        app.agents[0]["name"] = "one two three"
        app.screen.keys = [*[top.curses.KEY_LEFT] * 5, *keys, "\r"]
        press(app, b"\x1br")
        assert app.daemon.acted == [("a", "rename", {"title": name})]


class TestReadingKeys:
    def test_a_pasted_newline_does_not_save_a_name_early(self, app):
        app.screen.keys = ["\x15", "\x1b", *"[200~fix this\nand that\x1b[201~", "\r"]
        press(app, b"\x1br")
        assert app.daemon.acted == [("a", "rename", {"title": "fix this and that"})]

    def test_esc_alone_is_esc_and_an_alt_chord_is_nothing(self, app):
        app.screen.keys = ["\x1b"]
        assert app._key() == "\x1b"
        app.screen.keys = ["\x1b", "x"]
        assert app._key() is None


class TestDialogs:
    def test_rename_is_a_box_in_the_window_with_the_name_ready_to_edit(self, app):
        app.screen.keys = [top.curses.KEY_BACKSPACE, *"new", "\n"]
        press(app, b"\x1br")
        assert app.daemon.acted == [("a", "rename", {"title": "new"})]
        assert 2 < app.screen.find("❯ new") < app.screen.size[0] - 3

    def test_esc_leaves_the_name_alone(self, app):
        app.screen.keys = ["x", "\x1b"]
        press(app, b"\x1br")
        assert app.daemon.acted == []

    def test_the_wheel_does_not_answer_a_question(self, app, monkeypatch):
        monkeypatch.setattr(top.curses, "getmouse", lambda: (0, 10, 5, 0, curses.BUTTON4_PRESSED))
        app.screen.keys = [curses.KEY_MOUSE, "y"]
        press(app, b"\x1bd")
        assert app.daemon.acted == [("a", "dismiss", None)]

    @pytest.mark.parametrize(("key", "action"), [(b"\x1bs", "stop"), (b"\x1bd", "dismiss")])
    def test_one_y_confirms_and_anything_else_cancels(self, app, key, action):
        for no in ("\x1b", "\n", "n"):
            app.screen.keys = [no]
            press(app, key)
        assert app.daemon.acted == []
        app.screen.keys = ["y"]
        press(app, key)
        assert app.daemon.acted == [("a", action, None)]
