"""`agent-top`, the terminal view. The screen is curses' problem; the layout and the API calls are ours."""

from __future__ import annotations

import curses
import io
import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from agent_village import top
from agent_village.terminal import Frame
from agent_village.top import (
    Daemon,
    chart,
    column_widths,
    detail_lines,
    fit,
    format_row,
    order,
    row_cells,
    stats_line,
    usage_caption,
    wrap,
    xterm256,
)


def agent(sid: str, state: str, age: float = 1, **extra) -> dict:
    return {"sessionId": sid, "state": state, "stateAgeS": age, "name": sid, **extra}


class TestOrder:
    def ids(self, *agents: dict) -> list[str]:
        return [a["sessionId"] for a in order([{"pid": 1, **a} for a in agents])]

    def test_the_last_active_session_comes_first(self):
        assert self.ids(
            agent("morning", "sleeping", lastEventAt="2026-10-19T08:00:00+00:00"),
            agent("just now", "done", lastEventAt="2026-10-19T12:00:00+00:00"),
            agent("noon", "done", lastEventAt="2026-10-19T11:00:00+00:00"),
        ) == ["just now", "noon", "morning"]

    def test_one_in_the_middle_of_a_turn_is_active_now(self):
        """Even when it has been quiet for a while: it may be waiting for you, or for a long command."""
        assert self.ids(
            agent("finished", "done", lastEventAt="2026-10-19T12:00:00+00:00"),
            agent("asking", "waiting", lastEventAt="2026-10-19T11:00:00+00:00"),
        ) == ["asking", "finished"]

    def test_two_that_work_at_once_do_not_keep_swapping_places(self):
        one, two = agent("one", "working", spawnedAt="1"), agent("two", "thinking", spawnedAt="2")
        one["lastEventAt"], two["lastEventAt"] = "2026-10-19T12:00:01+00:00", "2026-10-19T12:00:02+00:00"
        before = self.ids(one, two)
        one["lastEventAt"] = "2026-10-19T12:00:03+00:00"
        assert self.ids(one, two) == before == ["two", "one"]

    def test_a_leftover_with_no_prompt_and_no_process_is_hidden(self):
        leftover = agent("x", "done", spawnedAt="1")
        fresh = agent("y", "done", spawnedAt="2", pid=7)
        old = agent("z", "done", spawnedAt="1", lastPrompt="fix it")
        assert order([leftover, fresh, old]) == [fresh, old]

    def test_dismissed_and_ended_sessions_are_left_out_at_once(self):
        """The daemon keeps them a little longer, so the village can show them walk out."""
        assert self.ids(agent("a", "gone", sessionId="a"), agent("b", "done", sessionId="b")) == ["b"]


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
        self.acted: list = []
        self.refusal: str | None = None

    def get(self, path):
        return {"agents": self.agents} if path == "/api/world" else {}

    def detail(self, sid):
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
        self.closed = False
        self.busy = False
        self.frame = Frame([[{"t": "● all done"}], [], [{"t": "❯ "}]], cursor_y=2, cursor_x=2)
        self.past = [[{"t": f"line {i}"}] for i in range(200)]

    def view(self, history=False):
        return (replace(self.frame, lines=self.past) if history else self.frame) if self.alive else None

    def send(self, data):
        self.sent += data
        return self.alive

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
    t = top.Top(FakeCurses(), FakeDaemon())
    t.poll()
    return t


def press(app, *keys) -> None:
    for key in keys:
        app.handle(key)


PAGE_UP, PAGE_DOWN = b"\x1b[5~", b"\x1b[6~"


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

    @pytest.mark.parametrize(("key", "action"), [(b"\x1bs", "stop"), (b"\x1bd", "dismiss")])
    def test_one_y_confirms_and_anything_else_cancels(self, app, key, action):
        for no in ("\x1b", "\n", "n"):
            app.screen.keys = [no]
            press(app, key)
        assert app.daemon.acted == []
        app.screen.keys = ["y"]
        press(app, key)
        assert app.daemon.acted == [("a", action, None)]
