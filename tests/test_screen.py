"""What an agent's terminal shows, as styled lines both front ends can draw.

A live Claude session in tmux is read straight off its pane, so the village shows exactly what
Claude Code printed. These tests pin down how the pane's escape codes become spans, and when a
pane is read at all.
"""

from __future__ import annotations

import subprocess

from agent_village.control import ControlConfig, capture_pane
from agent_village.models import Agent, AgentState, Source
from agent_village.screen import parse_ansi
from conftest import at


def text(lines: list[list[dict]]) -> list[str]:
    return ["".join(span["t"] for span in line) for line in lines]


class TestParsingThePane:
    def test_plain_text_is_one_unstyled_span_per_line(self):
        assert parse_ansi("hello\nworld") == [[{"t": "hello"}], [{"t": "world"}]]

    def test_claude_codes_tool_line_keeps_its_colours(self):
        """Taken from a real pane: green bullet, bold tool name, plain arguments."""
        (line,) = parse_ansi("\x1b[38;5;114m●\x1b[39m \x1b[1mBash\x1b[0m(ls)")
        assert line == [{"t": "●", "fg": 114}, {"t": " "}, {"t": "Bash", "b": 1}, {"t": "(ls)"}]

    def test_basic_and_bright_colours_map_onto_the_256_palette(self):
        (line,) = parse_ansi("\x1b[31mred\x1b[92mgreen\x1b[44mon blue\x1b[49m")
        assert line == [{"t": "red", "fg": 1}, {"t": "green", "fg": 10}, {"t": "on blue", "fg": 10, "bg": 4}]

    def test_truecolour_lands_on_the_nearest_palette_entry(self):
        (line,) = parse_ansi("\x1b[38;2;255;255;255mwhite")
        assert line == [{"t": "white", "fg": 231}]

    def test_styles_carry_across_lines_until_reset(self):
        """tmux only re-sends a code when the style changes, so a line can start mid-style."""
        assert parse_ansi("\x1b[2mone\ntwo\x1b[0m three") == [
            [{"t": "one", "d": 1}],
            [{"t": "two", "d": 1}, {"t": " three"}],
        ]

    def test_trailing_padding_and_blank_tail_are_dropped(self):
        assert parse_ansi("\x1b[48;5;237m> hi      \x1b[49m   \n\n\n") == [[{"t": "> hi", "bg": 237}]]

    def test_other_escape_sequences_are_stripped_not_printed(self):
        assert text(parse_ansi("\x1b]8;;https://x\x1b\\link\x1b]8;;\x1b\\\x1b[?25l done")) == ["link done"]


def an_agent(**overrides) -> Agent:
    base = {
        "session_id": "sess",
        "source": Source.CLAUDE,
        "state": AgentState.WORKING,
        "state_since": at(0),
        "last_event_at": at(0),
        "spawned_at": at(0),
        "pid": 4242,
    }
    return Agent(**{**base, **overrides})


class TestReadingThePane:
    def tmux(self, tmp_path, comm: str = "claude"):
        """A /proc where pid 4242 sits on /dev/pts/7, and a tmux that owns pane %3 there."""
        root = tmp_path / "proc"
        (root / "4242" / "fd").mkdir(parents=True)
        (root / "4242" / "comm").write_text(f"{comm}\n")
        (root / "4242" / "fd" / "0").symlink_to("/dev/pts/7")
        calls = []

        def run(argv, **_):
            calls.append(argv)
            out = "%3 /dev/pts/7\n" if "list-panes" in argv else "\x1b[1mhi\x1b[0m\n"
            return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")

        return ControlConfig(proc_root=root), run, calls

    def test_a_claude_session_in_tmux_is_read_off_its_pane(self, tmp_path):
        config, run, calls = self.tmux(tmp_path)

        assert capture_pane(an_agent(), config, run=run) == "\x1b[1mhi\x1b[0m\n"
        # -e keeps the colours, -J undoes tmux's own wrapping, -S reaches into the scrollback.
        assert calls[-1][:6] == ["tmux", "capture-pane", "-p", "-e", "-J", "-t"]
        assert calls[-1][6] == "%3"

    def test_nothing_is_read_for_agents_without_a_pane_of_their_own(self, tmp_path):
        config, run, _ = self.tmux(tmp_path)

        assert capture_pane(an_agent(source=Source.CURSOR), config, run=run) is None
        # A subagent shares its parent's terminal; showing that as its own would be a lie.
        assert capture_pane(an_agent(session_id="s:c", parent_session_id="s"), config, run=run) is None

    def test_a_recycled_pid_is_not_read(self, tmp_path):
        config, run, _ = self.tmux(tmp_path, comm="vim")
        assert capture_pane(an_agent(), config, run=run) is None
