"""`agent-top`, the terminal view. The screen is curses' problem; the layout and the API calls are ours."""

from __future__ import annotations

import io
import json
import time
from datetime import UTC, datetime

import pytest

from agent_village import top
from agent_village.top import (
    Daemon,
    chart,
    column_widths,
    detail_lines,
    fit,
    format_row,
    row_cells,
    stats_line,
    usage_caption,
    visible_rows,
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


class TestRows:
    def test_every_row_is_exactly_as_wide_as_the_table(self):
        widths = column_widths(120)
        cells = row_cells(agent("a", "working", name="x" * 300, repo="r", gitBranch="b", tokensIn=1500, tokensOut=0))
        assert len(format_row(cells, widths)) == 120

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


class TestDetail:
    def test_the_chat_summary_is_there_turn_by_turn(self):
        lines = detail_lines(
            {
                "sessionId": "s",
                "name": "village",
                "state": "working",
                "stateAgeS": 3,
                "narrative": [
                    {"ask": "fix the seats", "outcome": "done, tests pass", "at": "2026-10-19T09:41:00", "toolCalls": 4}
                ],
                "resumeCommand": "claude --resume s",
            },
            60,
        )
        text = [t for _, t in lines]
        assert text[0] == "village"
        assert "WHAT HAPPENED (1 turn)" in text
        assert "▸ fix the seats" in text
        assert "  done, tests pass" in text
        assert "  09:41 · 4 tool calls" in text
        assert "  claude --resume s" in text

    def test_turn_times_are_local(self, monkeypatch):
        monkeypatch.setenv("TZ", "Europe/Berlin")
        time.tzset()
        try:
            lines = detail_lines({"sessionId": "s", "narrative": [{"ask": "x", "at": "2026-12-29T21:23:16+00:00"}]}, 60)
        finally:
            monkeypatch.undo()
            time.tzset()
        assert ("dim", "  22:23") in lines

    def test_it_says_why_an_agent_waits(self):
        lines = detail_lines({"sessionId": "s", "state": "waiting", "why": "Permission to run Bash: make"}, 60)
        assert ("state", "Permission to run Bash: make") in lines

    def test_nothing_is_wider_than_the_pane(self):
        lines = detail_lines({"sessionId": "s", "name": "n " * 80, "narrative": [{"ask": "word " * 100}]}, 30)
        assert all(len(t) <= 30 for _, t in lines)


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


class TestNavigation:
    @pytest.fixture
    def screen(self):
        # Top without curses: handle() only touches state for the navigation keys.
        t = object.__new__(top.Top)
        t.agents = [agent("a", "working"), agent("b", "done")]
        t.selected, t.detail, t.note = "a", None, ""
        t.focus_detail, t.detail_scroll, t.detail_h, t._next_detail = False, 0, 10, 0
        return t

    def test_the_arrows_pick_the_agent_until_enter_moves_into_the_chat(self, screen):
        screen.handle(top.curses.KEY_DOWN)
        assert (screen.selected, screen.focus_detail) == ("b", False)
        screen.handle("\n")
        screen.handle(top.curses.KEY_DOWN)
        screen.handle(top.curses.KEY_NPAGE)
        assert (screen.selected, screen.focus_detail, screen.detail_scroll) == ("b", True, 11)
        screen.handle(top.curses.KEY_UP)
        assert (screen.selected, screen.detail_scroll) == ("b", 10)

    def test_esc_and_left_go_back_to_the_list(self, screen):
        for key in ("\x1b", top.curses.KEY_LEFT):
            screen.handle("\n")
            screen.handle(key)
            assert not screen.focus_detail
        screen.handle(top.curses.KEY_UP)
        assert screen.selected == "a"

    def test_paging_only_scrolls_inside_the_chat(self, screen):
        screen.handle(top.curses.KEY_NPAGE)
        assert screen.detail_scroll == 0

    def test_moving_into_an_unread_agent_marks_it_read_but_selecting_it_does_not(self, screen):
        sent = []
        screen.act = lambda action, payload=None, done="": sent.append((screen.selected, action))
        screen.agents[1]["unread"] = True
        screen.handle(top.curses.KEY_DOWN)
        assert sent == []
        screen.handle("\n")
        assert sent == [("b", "read")]
