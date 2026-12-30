"""An agent's own tmux pane, seen and typed into from `agent-top`.

This talks to tmux directly rather than through the daemon: a key has to show up at once, and the
pane is on this machine or there is nothing to type into. The pane is looked up from the agent's
process here, never taken from the daemon, so a daemon on another host cannot point it anywhere.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .control import CAPTURE_LINES, DEFAULT_CONTROL, RESUME_FLAG, ControlConfig, pane_for_pid, process_comm
from .screen import Line, parse_ansi

#: Bytes per `send-keys` call. tmux refuses messages over 16 KB, and each byte costs three there.
_CHUNK = 1000


@dataclass(frozen=True, slots=True)
class Frame:
    """The pane at one moment. The cursor counts from the first line of the visible screen."""

    lines: list[Line]
    cursor_y: int = 0
    cursor_x: int = 0
    #: A full-screen program, which has no scrollback and pages by itself: opencode, or Claude Code's own mode.
    alternate: bool = False
    #: Somebody left the pane scrolled back in tmux, where it would swallow keys.
    copy_mode: bool = False

    def at_empty_prompt(self) -> bool:
        """Whether the cursor is in Claude's input box and nothing is typed there.

        The box is a line between two rules. A dialog has none, and a longer draft pushes them apart.
        Grey text in it is only a suggestion.
        """
        y = self.cursor_y
        if not 0 < y < len(self.lines) - 1:
            return False
        above, line, below = (self.lines[i] for i in (y - 1, y, y + 1))
        if not all(rule and rule[0]["t"].startswith("───") for rule in (above, below)):
            return False
        return "".join(span["t"] for span in line if not span.get("d")).strip() == "❯"


class Terminal:
    def __init__(
        self, pid: int, pane: str, config: ControlConfig = DEFAULT_CONTROL, *, run: Callable = subprocess.run
    ) -> None:
        self.pid, self.pane, self.config, self._run = pid, pane, config, run
        self._copy_mode = False
        #: Whether the pane was opened only to look through, as for a background session.
        self._ours = False
        #: The size its window had before `fit` changed it.
        self._was: str | None = None
        self._next_fit = 0.0

    @classmethod
    def open(cls, pid: int, config: ControlConfig = DEFAULT_CONTROL, *, run: Callable = subprocess.run):
        """The terminal of a running agent, or None when it is gone or not in tmux."""
        if process_comm(pid, config) not in config.allowed_comms:
            return None
        pane = pane_for_pid(pid, config, run=run)
        return cls(pid, pane, config, run=run) if pane else None

    @classmethod
    def start(
        cls,
        folder: str,
        program: str,
        config: ControlConfig = DEFAULT_CONTROL,
        *,
        resume: str | None = None,
        run: Callable = subprocess.run,
    ):
        """An agent in a tmux window of its own, or None when tmux will not have it. A new session, or `resume` an old one.

        The window opens in the background and closes when the `program` exits, which is the path of `claude`
        or `opencode`. It is started without a shell in between, so the pane's process is the agent's own.
        """
        what = (program, RESUME_FLAG[Path(program).name], resume) if resume else (program,)
        where = ("-d", "-P", "-F", "#{pane_id} #{pane_pid}", "-c", folder, *what)
        # A window needs a running tmux to go into. Without one, the session brings its own.
        for command in ("new-window", "new-session"):
            if out := _tmux(run, config, command, *where):
                pane, pid = out.split()
                return cls(int(pid), pane, config, run=run)
        return None

    @classmethod
    def attach(
        cls,
        job: str,
        claude: str,
        size: tuple[int, int],
        config: ControlConfig = DEFAULT_CONTROL,
        *,
        run: Callable = subprocess.run,
    ):
        """A terminal on a background session, or None when tmux will not have it. `close` it after use.

        Such a session has no pane, but `claude attach` shows it in any number of them, each at its own
        size. This one lives in a tmux session of its own, so it does not turn up among your windows.
        """
        where = ("-d", "-P", "-F", "#{pane_id} #{pane_pid}", "-x", str(size[0]), "-y", str(size[1]))
        out = _tmux(run, config, "new-session", *where, claude, "attach", job)
        if not out:
            return None
        pane, pid = out.split()
        attached = cls(int(pid), pane, config, run=run)
        attached._ours = True
        return attached

    def close(self) -> None:
        """Let go of the terminal. Only what `attach` opened is closed, and the session behind it runs on."""
        if self._ours:
            self._tmux("kill-pane", "-t", self.pane)
        elif self._was:
            _restore_size(self._run, self.config, self.pane, self._was)
            self._was = None

    def fit(self, width: int, height: int) -> None:
        """Give the agent the size it is shown at, so its lines are not wrapped a second time.

        Only while nobody looks at its window, and only when it has the window to itself. Looked at
        once a second, so going there yourself gives it its own size back.
        """
        if time.monotonic() < self._next_fit:
            return
        self._next_fit = time.monotonic() + 1.0
        out = self._tmux(
            *("display-message", "-p", "-t", self.pane),
            "#{window_panes} #{window_active_clients} #{window_width}x#{window_height}",
        )
        if not out:
            return
        panes, watching, size = out.split()
        if panes != "1" or watching != "0":
            if self._was:
                _restore_size(self._run, self.config, self.pane, self._was)
                self._was = None
        elif size != f"{width}x{height}":
            if not self._was:
                self._was = size
                self._tmux("set-option", "-w", "-t", self.pane, _SIZE_BEFORE, size)
            self._tmux("resize-window", "-t", self.pane, "-x", str(width), "-y", str(height))

    def view(self, history: bool = False) -> Frame | None:
        """What the pane shows now, with its scrollback if asked. None once it has closed."""
        status = "#{cursor_x} #{cursor_y} #{alternate_on} #{pane_in_mode}"
        out = self._tmux(
            *("display-message", "-p", "-t", self.pane, status, ";"),
            *("capture-pane", "-p", "-e", "-t", self.pane),
            *(("-S", f"-{CAPTURE_LINES}") if history else ()),
        )
        if out is None:
            return None
        first, _, text = out.partition("\n")
        x, y, alternate, mode = (int(field or 0) for field in first.split(" "))
        self._copy_mode = bool(mode)
        return Frame(parse_ansi(text), y, x, bool(alternate), self._copy_mode)

    def send(self, data: bytes) -> bool:
        """Type raw bytes into the pane. False when the agent is no longer the one reading them.

        Checked every time: once it exits the pane is a shell, and a prompt typed there is a
        command. Ctrl-Z never goes through, because suspending it leaves the same shell.
        """
        if process_comm(self.pid, self.config) not in self.config.allowed_comms:
            return False
        data = data.replace(b"\x1a", b"")
        if data and self._copy_mode:
            self._tmux("send-keys", "-t", self.pane, "-X", "cancel")
            self._copy_mode = False
        for i in range(0, len(data), _CHUNK):
            keys = [f"{byte:02x}" for byte in data[i : i + _CHUNK]]
            if self._tmux("send-keys", "-t", self.pane, "-H", *keys) is None:
                return False
        return True

    def wheel(self, notches: int, column: int, row: int) -> None:
        """Turn the mouse wheel over a place in the pane, up when negative. Only if the program there reads a mouse."""
        if (self._tmux("display-message", "-p", "-t", self.pane, "#{mouse_sgr_flag}") or "").strip() == "1":
            self.send(f"\x1b[<{64 if notches < 0 else 65};{column};{row}M".encode() * abs(notches))

    def command(self, text: str) -> bool:
        """Run a slash command, if Claude is at an empty prompt. False when it was not, and nothing was typed."""
        frame = self.view()
        if not frame or not frame.at_empty_prompt():
            return False
        # Enter by itself: in one go with the text it would be read as part of a paste.
        return self.send(text.encode()) and self.send(b"\r")

    def _tmux(self, *args: str) -> str | None:
        return _tmux(self._run, self.config, *args)


def _tmux(run: Callable, config: ControlConfig, *args: str) -> str | None:
    """What a tmux command printed, or None when it failed."""
    try:
        done = run([config.tmux, *args], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


#: Set on a window while its size is not its own, so the next start can put it back after a crash.
_SIZE_BEFORE = "@agent-top-size-before"


def _restore_size(run: Callable, config: ControlConfig, target: str, size: str) -> None:
    width, height = size.split("x")
    _tmux(run, config, "resize-window", "-t", target, "-x", width, "-y", height)
    # Resizing pins the size, and unpinning lets it follow your terminal again.
    _tmux(run, config, "set-option", "-wu", "-t", target, "window-size")
    _tmux(run, config, "set-option", "-wu", "-t", target, _SIZE_BEFORE)


def restore_sizes(config: ControlConfig = DEFAULT_CONTROL, *, run: Callable = subprocess.run) -> None:
    """Give every window back the size an agent-top that was killed left it without."""
    windows = _tmux(run, config, "list-windows", "-a", "-F", f"#{{window_id}} #{{{_SIZE_BEFORE}}}")
    for line in (windows or "").splitlines():
        window, _, size = line.partition(" ")
        if size:
            _restore_size(run, config, window, size)


class WindowName:
    """The name of the tmux window agent-top runs in, which says how many agents need you."""

    def __init__(self, pane: str, config: ControlConfig = DEFAULT_CONTROL, *, run: Callable = subprocess.run) -> None:
        self.pane, self.config, self._run = pane, config, run
        before = _tmux(run, config, "display-message", "-p", "-t", pane, "#{automatic-rename} #{window_name}")
        self._automatic, _, self._before = (before or "1 ").rstrip("\n").partition(" ")
        self._shown: str | None = None

    def show(self, needing_you: int) -> None:
        name = f"agent-top ({needing_you})" if needing_you else "agent-top"
        if name != self._shown:
            self._shown = name
            self._rename(name)

    def restore(self) -> None:
        if self._automatic == "1":
            _tmux(self._run, self.config, "set-option", "-wu", "-t", self.pane, "automatic-rename")
        else:
            self._rename(self._before)

    def _rename(self, name: str) -> None:
        _tmux(self._run, self.config, "rename-window", "-t", self.pane, name)
