"""Driving an agent's own tmux pane from agent-top: what it shows, and the keys that go to it."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from agent_village.control import ControlConfig
from agent_village.terminal import Terminal, WindowName, restore_sizes

PID = 4242


class FakeTmux:
    """Answers `display-message ; capture-pane` with one frame and records every call."""

    def __init__(self, status: str = "2 1 0 0", text: str = "● hi\n❯ \n") -> None:
        self.status, self.text, self.calls, self.code = status, text, [], 0

    def __call__(self, argv, **_):
        self.calls.append(argv[1:])
        return subprocess.CompletedProcess(argv, self.code, f"{self.status}\n{self.text}", "")


@pytest.fixture
def proc(tmp_path) -> Path:
    (tmp_path / str(PID)).mkdir()
    (tmp_path / str(PID) / "comm").write_text("claude\n")
    return tmp_path


def terminal(proc: Path, tmux: FakeTmux) -> Terminal:
    return Terminal(PID, "%3", ControlConfig(proc_root=proc), run=tmux)


class TestWhatItShows:
    def test_a_frame_is_the_screen_and_where_the_cursor_is(self, proc):
        frame = terminal(proc, FakeTmux()).view()
        assert frame.lines == [[{"t": "● hi"}], [{"t": "❯"}]]
        assert (frame.cursor_y, frame.cursor_x) == (1, 2)

    def test_scrollback_is_only_fetched_when_asked_for(self, proc):
        tmux = FakeTmux()
        terminal(proc, tmux).view()
        assert "-S" not in tmux.calls[-1]
        terminal(proc, tmux).view(history=True)
        assert "-S" in tmux.calls[-1]

    def test_a_closed_pane_shows_nothing(self, proc):
        tmux = FakeTmux()
        tmux.code = 1
        assert terminal(proc, tmux).view() is None


class TestKeys:
    def test_bytes_arrive_exactly_as_typed(self, proc):
        tmux = FakeTmux()
        assert terminal(proc, tmux).send("ü\r".encode())
        assert tmux.calls == [["send-keys", "-t", "%3", "-H", "c3", "bc", "0d"]]

    def test_a_long_paste_is_split_to_fit_a_tmux_message(self, proc):
        tmux = FakeTmux()
        terminal(proc, tmux).send(b"x" * 2500)
        assert sum(call.count("78") for call in tmux.calls) == 2500
        assert all(len(call) <= 1004 for call in tmux.calls)

    @pytest.mark.parametrize(("notches", "sent"), [(-2, b"\x1b[<64;40;12M" * 2), (1, b"\x1b[<65;40;12M")])
    def test_the_wheel_reaches_a_program_that_reads_the_mouse(self, proc, notches, sent):
        tmux = FakeTmux(status="1", text="")
        terminal(proc, tmux).wheel(notches, 40, 12)
        assert tmux.calls[-1] == ["send-keys", "-t", "%3", "-H", *(f"{byte:02x}" for byte in sent)]

    def test_the_wheel_is_not_typed_into_one_that_does_not(self, proc):
        tmux = FakeTmux(status="0", text="")
        terminal(proc, tmux).wheel(1, 40, 12)
        assert not any("send-keys" in call for call in tmux.calls)

    def test_nothing_is_typed_once_claude_has_exited(self, proc):
        """The pane goes back to a shell, and a prompt typed into a shell is a command."""
        tmux = FakeTmux()
        (proc / str(PID) / "comm").write_text("bash\n")
        assert not terminal(proc, tmux).send(b"rm it\r")
        assert tmux.calls == []

    def test_ctrl_z_is_held_back_since_it_would_leave_a_shell_in_front(self, proc):
        tmux = FakeTmux()
        assert terminal(proc, tmux).send(b"\x1a")
        assert tmux.calls == []

    def test_a_pane_left_in_copy_mode_is_brought_back_first(self, proc):
        tmux = FakeTmux(status="2 1 0 1")
        t = terminal(proc, tmux)
        t.view()
        t.send(b"a")
        assert tmux.calls[-2:] == [["send-keys", "-t", "%3", "-X", "cancel"], ["send-keys", "-t", "%3", "-H", "61"]]


RULE = "─" * 20


class TestRunningACommand:
    """A slash command is typed for the user, so it must never land in something they are in the middle of."""

    def run(self, proc, *box: str, cursor_y: int = 1) -> tuple[bool, list[list[str]]]:
        tmux = FakeTmux(status=f"2 {cursor_y} 0 0", text="\n".join(box) + "\n")
        ran = terminal(proc, tmux).command("/rename shop")
        return ran, [call for call in tmux.calls if call[0] == "send-keys"]

    def test_it_is_typed_and_submitted_at_an_empty_prompt(self, proc):
        ran, sent = self.run(proc, RULE, "❯\xa0", RULE, "  auto mode on")
        assert ran
        assert [bytes.fromhex("".join(call[4:])) for call in sent] == [b"/rename shop", b"\r"]

    def test_a_suggestion_in_grey_is_still_an_empty_prompt(self, proc):
        assert self.run(proc, RULE, '❯\xa0\x1b[2mTry "fix lint errors"\x1b[0m', RULE)[0]

    @pytest.mark.parametrize(
        "box",
        [
            (RULE, "❯\xa0my draft", RULE),
            (RULE, "❯\xa0", "  second line of a draft", RULE),
            ("Do you want to proceed?", "❯ 1. Yes", "  2. No"),
            (RULE, "● Working", RULE),
        ],
        ids=["draft", "draft over two lines", "permission dialog", "no prompt"],
    )
    def test_anything_else_on_screen_is_left_alone(self, proc, box):
        assert self.run(proc, *box) == (False, [])


class TestOpening:
    def test_a_process_that_is_not_claude_is_not_opened(self, proc):
        (proc / str(PID) / "comm").write_text("vim\n")
        assert Terminal.open(PID, ControlConfig(proc_root=proc), run=FakeTmux()) is None


class TestAttachingToABackgroundSession:
    def test_it_is_shown_in_a_tmux_session_of_its_own_and_closed_again(self, proc):
        tmux = FakeTmux(status="%9 4242", text="")
        attached = Terminal.attach("ad61f0fd", "/bin/claude", (180, 45), ControlConfig(proc_root=proc), run=tmux)
        started = tmux.calls[0]
        assert started[:2] == ["new-session", "-d"], "not a window, which would show up in yours"
        assert started[-3:] == ["/bin/claude", "attach", "ad61f0fd"]
        assert (started[started.index("-x") + 1], started[started.index("-y") + 1]) == ("180", "45")
        attached.close()
        assert tmux.calls[-1] == ["kill-pane", "-t", "%9"]

    def test_closing_never_touches_a_pane_that_is_not_ours(self, proc):
        tmux = FakeTmux()
        terminal(proc, tmux).close()
        assert tmux.calls == []


class TestTheSizeOfAWindow:
    """Claude is given the size it is shown at, and its window gets its own back."""

    def fitted(self, proc, status: str = "1 0 185x49") -> tuple[Terminal, FakeTmux]:
        tmux = FakeTmux(status=status, text="")
        t = terminal(proc, tmux)
        t.fit(123, 45)
        return t, tmux

    def changed(self, tmux: FakeTmux) -> list[list[str]]:
        return [call for call in tmux.calls if call[0] == "resize-window"]

    def test_it_is_resized_while_open_and_put_back_after(self, proc):
        t, tmux = self.fitted(proc)
        t.close()
        assert [call[-3:] for call in self.changed(tmux)] == [["123", "-y", "45"], ["185", "-y", "49"]]
        assert ["set-option", "-wu", "-t", "%3", "window-size"] in tmux.calls, "or it would stay pinned"

    @pytest.mark.parametrize("status", ["2 0 185x49", "1 1 185x49"], ids=["other panes", "you look at it"])
    def test_a_window_with_other_panes_or_in_view_is_left_alone(self, proc, status):
        assert self.changed(self.fitted(proc, status)[1]) == []

    def test_going_to_the_window_yourself_puts_it_back(self, proc):
        t, tmux = self.fitted(proc)
        tmux.status, t._next_fit = "1 1 123x45", 0
        t.fit(123, 45)
        assert self.changed(tmux)[-1][-3:] == ["185", "-y", "49"]

    def test_the_next_start_puts_back_what_a_crash_left(self):
        tmux = FakeTmux(status="@1 ", text="@2 185x49\n")
        restore_sizes(run=tmux)
        assert self.changed(tmux) == [["resize-window", "-t", "@2", "-x", "185", "-y", "49"]]


class TestTheNameOfItsOwnWindow:
    def names(self, before: str) -> tuple[WindowName, FakeTmux]:
        tmux = FakeTmux(status=before, text="")
        return WindowName("%1", run=tmux), tmux

    def test_it_counts_who_needs_you_and_is_only_set_when_that_changes(self):
        name, tmux = self.names("1 zsh")
        for count in (0, 2, 2):
            name.show(count)
        assert [call[-1] for call in tmux.calls[1:]] == ["agent-top", "agent-top (2)"]

    def test_a_name_you_gave_comes_back_and_an_automatic_one_is_automatic_again(self):
        name, tmux = self.names("0 my agents")
        name.restore()
        assert tmux.calls[-1] == ["rename-window", "-t", "%1", "my agents"]
        name, tmux = self.names("1 zsh")
        name.restore()
        assert tmux.calls[-1] == ["set-option", "-wu", "-t", "%1", "automatic-rename"]


class TestStartingASession:
    def start(self, *answers: tuple[int, str]) -> tuple[Terminal | None, list[list[str]]]:
        calls, left = [], list(answers)

        def run(argv, **_):
            calls.append(argv)
            code, out = left.pop(0)
            return subprocess.CompletedProcess(argv, code, out, "")

        return Terminal.start("/work/my repo", "/bin/claude", run=run), calls

    def test_claude_gets_a_window_of_its_own_in_that_folder(self):
        started, calls = self.start((0, "%9 555\n"))
        assert (started.pane, started.pid) == ("%9", 555)
        assert calls[0][:3] == ["tmux", "new-window", "-d"], "in the background: agent-top shows it"
        assert calls[0][calls[0].index("-c") + 1] == "/work/my repo"
        assert calls[0][-1] == "/bin/claude"

    def test_an_old_session_is_resumed_by_its_id(self):
        calls = []

        def run(argv, **_):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "%9 555\n", "")

        Terminal.start("/work", "/bin/claude", resume="abc", run=run)
        assert calls[0][-3:] == ["/bin/claude", "--resume", "abc"]

    def test_an_opencode_session_is_opened_its_own_way(self):
        calls = []

        def run(argv, **_):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "%9 555\n", "")

        Terminal.start("/work", "/opt/bin/opencode", resume="ses_1", run=run)
        assert calls[0][-3:] == ["/opt/bin/opencode", "--session", "ses_1"]

    def test_without_a_tmux_running_it_gets_a_session(self):
        started, calls = self.start((1, ""), (0, "%0 555\n"))
        assert started.pane == "%0"
        assert calls[1][1] == "new-session"

    def test_without_tmux_at_all_there_is_nothing_to_open(self):
        assert self.start((1, ""), (1, ""))[0] is None
