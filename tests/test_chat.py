"""A session's chat, drawn the way Claude Code draws it.

A live Claude session in tmux is shown straight off its pane (see test_screen.py). Everything
else - Cursor agents, sessions outside tmux, finished ones - is drawn from its transcript in
Claude Code's own layout: `❯` prompts, `●` replies and tool calls, `⎿` results cut to a few
lines. These tests pin that layout down, and what is left out of it.
"""

from __future__ import annotations

import json
import os

import pytest

from agent_village import transcript as tx
from agent_village.daemon import Village, VillageConfig
from agent_village.models import Source
from agent_village.transcript import session_screen, transcript_for
from conftest import at, claude_line

SESSION = "sess-claude"


def ask(text: str, **extra) -> str:
    return json.dumps({"type": "user", "message": {"content": text}, **extra})


def said(text: str, **extra) -> str:
    return json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}, **extra})


def call(name: str, tool_input: dict, tool_id: str = "t1") -> str:
    block = {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}
    return json.dumps({"type": "assistant", "cwd": "/w/repo", "message": {"content": [block]}})


def result(content: str, tool_id: str = "t1", *, error: bool = False) -> str:
    block = {"type": "tool_result", "tool_use_id": tool_id, "content": content, "is_error": error}
    return json.dumps({"type": "user", "message": {"content": [block]}})


def text(lines: list[list[dict]]) -> list[str]:
    return ["".join(span["t"] for span in line) for line in lines]


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """Writes a Claude transcript for SESSION and points the module at it."""
    projects = tmp_path / "projects"
    (projects / "-w-repo").mkdir(parents=True)
    monkeypatch.setattr(tx, "CLAUDE_PROJECTS", projects)

    def write(*lines: str, session: str = SESSION):
        path = projects / "-w-repo" / f"{session}.jsonl"
        path.write_text("\n".join(lines) + "\n")
        return path

    return write


def screen(source: Source = Source.CLAUDE, session: str = SESSION) -> list[str]:
    return text(session_screen(session, source))


class TestTheLayout:
    def test_a_turn_reads_like_claude_code(self, claude):
        claude(
            ask("run the tests"),
            said("Running them."),
            call("Bash", {"command": "pytest -q"}),
            result("..\n2 passed"),
            said("All green."),
        )

        assert screen() == [
            "❯ run the tests",
            "",
            "● Running them.",
            "",
            "● Bash(pytest -q)",
            "  ⎿  ..",
            "     2 passed",
            "",
            "● All green.",
        ]

    def test_long_output_is_cut_to_three_lines_like_the_collapsed_view(self, claude):
        claude(ask("go"), call("Bash", {"command": "seq 10"}), result("\n".join(map(str, range(1, 11)))))

        assert screen()[-4:] == ["  ⎿  1", "     2", "     3", "     … +7 lines (ctrl+o to expand)"]

    def test_a_command_of_many_lines_shows_its_first_two(self, claude):
        claude(ask("go"), call("Bash", {"command": "cd /tmp\nmake a\nmake b"}), result("ok"))
        assert screen()[-3:] == ["● Bash(cd /tmp", "      make a…)", "  ⎿  ok"]

    def test_an_error_of_many_lines_is_as_many_rows(self, claude):
        claude(ask("go"), call("Bash", {"command": "make"}), result("Exit code 2\nno rule", error=True))
        assert screen()[-2:] == ["  ⎿  Error: Exit code 2", "     no rule"]

    def test_tools_get_the_names_and_summaries_claude_code_shows(self, claude):
        claude(
            ask("go"),
            call("Read", {"file_path": "/w/repo/src/a.py"}, "r"),
            result("1\tx\n2\ty", "r"),
            call("Edit", {"file_path": "/w/repo/src/a.py", "old_string": "x\n", "new_string": "x\nz\nw\n"}, "e"),
            result("ok", "e"),
            call("Grep", {"pattern": "TODO", "path": "src"}, "g"),
            result("Found 4 files\na\nb\nc\nd", "g"),
            call("mcp__docs__search", {"query": "x"}, "m"),
            result("hit", "m"),
        )

        assert [line for line in screen() if line] == [
            "❯ go",
            "● Read(src/a.py)",
            "  ⎿  Read 2 lines",
            "● Update(src/a.py)",
            "  ⎿  Updated src/a.py with 2 additions and 0 removals",
            '● Search(pattern: "TODO", path: "src")',
            "  ⎿  Found 4 files",
            '● docs - search (MCP)(query: "x")',
            "  ⎿  hit",
        ]

    def test_a_result_lands_under_its_own_call_when_calls_run_in_parallel(self, claude):
        claude(
            ask("go"),
            call("Bash", {"command": "a"}, "1"),
            call("Bash", {"command": "b"}, "2"),
            result("from b", "2"),
            result("from a", "1"),
        )

        assert [line for line in screen() if line][1:] == ["● Bash(a)", "  ⎿  from a", "● Bash(b)", "  ⎿  from b"]

    def test_the_bullet_says_how_a_call_went(self, claude):
        """Green once it worked, red when it failed, grey while it is still running."""
        claude(
            ask("go"),
            call("Bash", {"command": "ok"}, "1"),
            result("", "1"),
            call("Bash", {"command": "bad"}, "2"),
            result("boom", "2", error=True),
            call("Bash", {"command": "slow"}, "3"),
        )
        bullets = [line[0] for line in session_screen(SESSION, Source.CLAUDE) if line and line[0]["t"] == "●"]

        assert [b["fg"] for b in bullets] == [114, 203, 246]
        assert "  ⎿  (No content)" in screen()
        assert "  ⎿  Error: boom" in screen()

    def test_markdown_is_styled_not_printed(self, claude):
        claude(ask("go"), said("### Result\nIt is **done**, see `a.py`."))
        heading, line = session_screen(SESSION, Source.CLAUDE)[-2:]

        assert heading[-1] == {"t": "Result", "b": 1}
        assert "".join(s["t"] for s in line) == "  It is done, see a.py."
        assert {"t": "done", "b": 1} in line
        assert {"t": "a.py", "fg": 153} in line

    def test_slash_commands_and_interrupts_show_as_claude_code_shows_them(self, claude):
        claude(
            ask(
                "<command-name>/rename</command-name>\n<command-message>rename</command-message>\n<command-args>foo</command-args>"
            ),
            ask("next"),
            json.dumps(
                {"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}
            ),
        )

        assert [line for line in screen() if line] == ["❯ /rename foo", "❯ next", "  ⎿  Interrupted by user"]


class TestWhatIsLeftOut:
    def test_a_subagents_sidechain_is_not_shown(self, claude):
        """Sidechain records are a subagent's own conversation. It has its own avatar."""
        claude(ask("delegate this"), said("Subagent finished.", isSidechain=True), said("Merged its work."))

        assert screen() == ["❯ delegate this", "", "● Merged its work."]

    def test_injected_context_and_meta_records_are_not_prompts(self, claude):
        claude(ask("check CI"), ask("<system-reminder>x</system-reminder>"), ask("skill text", isMeta=True))

        assert screen() == ["❯ check CI"]

    def test_a_half_written_last_line_does_not_lose_the_rest(self, claude):
        """The file is live. The record being appended as we read is simply skipped."""
        path = claude(ask("go"), said("Done."))
        path.write_text(path.read_text() + '{"type": "user", "mess')

        assert screen() == ["❯ go", "", "● Done."]

    def test_only_the_tail_of_a_long_session_is_kept(self, claude, monkeypatch):
        monkeypatch.setattr(tx, "CAPTURE_LINES", 3)
        claude(*[ask(f"ask {n}") for n in range(10)])

        assert screen() == ["❯ ask 8", "", "❯ ask 9"]


class TestTheDrawer:
    """Opening a drawer must not re-parse megabytes of transcript every time."""

    def village(self, tmp_path) -> Village:
        village = Village(VillageConfig(spool_dir=tmp_path / "spool", enable_history=False, backfill_within=None))
        village.config.spool_dir.mkdir(parents=True, exist_ok=True)
        village.config.spool_dir.joinpath("1760000000.000000-0.json").write_text(claude_line("UserPromptSubmit", at(0)))
        village.poll_once(at(1))
        return village

    def test_without_a_pane_the_detail_carries_the_transcript(self, tmp_path, claude):
        claude(ask("run the tests"), said("All green."))
        detail = self.village(tmp_path).detail(SESSION)

        assert detail["screen"]["source"] == "transcript"
        assert text(detail["screen"]["lines"]) == ["❯ run the tests", "", "● All green."]

    def test_a_pane_wins_over_the_transcript(self, tmp_path, claude, monkeypatch):
        claude(ask("go"))
        monkeypatch.setattr("agent_village.daemon.capture_pane", lambda *a, **k: "\x1b[1mlive\x1b[0m")
        detail = self.village(tmp_path).detail(SESSION)

        assert detail["screen"] == {"source": "tmux", "lines": [[{"t": "live", "b": 1}]]}

    def test_an_unchanged_transcript_is_only_parsed_once(self, tmp_path, claude, monkeypatch):
        claude(ask("go"), said("Done."))
        village = self.village(tmp_path)
        reads = {"n": 0}
        real = tx.session_screen

        def counted(*args, **kwargs):
            reads["n"] += 1
            return real(*args, **kwargs)

        monkeypatch.setattr("agent_village.daemon.session_screen", counted)
        village.detail(SESSION)
        village.detail(SESSION)

        assert reads["n"] == 1

    def test_a_session_that_has_moved_on_is_read_again(self, tmp_path, claude):
        path = claude(ask("go"), said("Done."))
        village = self.village(tmp_path)
        assert len(village.detail(SESSION)["screen"]["lines"]) == 3

        path.write_text(path.read_text() + ask("and again") + "\n")
        # mtime granularity would otherwise hide a change made in the same instant.
        os.utime(path, (0, path.stat().st_mtime + 2))

        assert len(village.detail(SESSION)["screen"]["lines"]) == 5


class TestFindingTheTranscript:
    def test_a_session_id_resolves_to_its_file(self, claude):
        path = claude(ask("hi"), said("hello"))
        assert transcript_for(SESSION, Source.CLAUDE) == path

    def test_an_unknown_session_has_no_transcript(self, claude):
        claude(ask("hi"))
        assert transcript_for("nobody-here", Source.CLAUDE) is None

    @pytest.mark.parametrize("nasty", ["../../../etc/passwd", "*", "sess/../other", "a b", ""])
    def test_a_session_id_from_a_url_is_never_pasted_into_a_glob(self, claude, nasty):
        """The id arrives from a URL path. Anything but a plain id is refused outright."""
        claude(ask("hi"))
        assert transcript_for(nasty, Source.CLAUDE) is None

    def test_a_missing_transcript_gives_an_empty_screen(self, claude):
        assert session_screen("sess-gone", Source.CLAUDE) == []


class TestCursorSessions:
    """Cursor's `user` records carry everything the model was handed - a timestamp preamble,
    attached skills, pasted files - alongside the prompt, so picking the prompt out is the job.
    """

    @pytest.fixture
    def cursor(self, tmp_path, monkeypatch):
        projects = tmp_path / "cursor"
        folder = projects / "proj" / "agent-transcripts" / "conv"
        folder.mkdir(parents=True)
        monkeypatch.setattr(tx, "CURSOR_PROJECTS", projects)

        def write(*records: dict):
            folder.joinpath("conv-cursor.jsonl").write_text("\n".join(json.dumps(r) for r in records) + "\n")

        return write

    def user(self, *texts: str) -> dict:
        return {"role": "user", "message": {"content": [{"type": "text", "text": t} for t in texts]}}

    def assistant(self, text: str) -> dict:
        return {"role": "assistant", "message": {"content": [{"type": "text", "text": text}]}}

    def test_a_cursor_transcript_is_drawn_the_same_way(self, cursor):
        cursor(
            self.user("<timestamp>Wed, Oct 14</timestamp>\n<user_query>\ntidy the imports\n</user_query>"),
            self.assistant("Tidied."),
        )

        assert screen(Source.CURSOR, "conv-cursor") == ["❯ tidy the imports", "", "● Tidied."]

    def test_context_cursor_injects_is_not_mistaken_for_a_prompt(self, cursor):
        cursor(
            self.user("<manually_attached_skills>\nSkill Name: mono\n...\n</manually_attached_skills>"),
            self.user("<user_query>now ship it</user_query>"),
            self.assistant("Shipped."),
        )

        assert screen(Source.CURSOR, "conv-cursor") == ["❯ now ship it", "", "● Shipped."]
