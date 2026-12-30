"""Acting on agents, rather than only watching them.

This is the only part of the village that writes to anything outside its own process, so the
rules are deliberately narrow: one signal, one kind of agent, and a positive identity check on
the target process before anything is sent.

Two distinct actions, often confused:

* **stop** terminates the agent's process. Recoverable - the drawer hands you the command that
  resumes the session you just stopped. Not for Cursor. opencode's turns run in a server that all its
  sessions share, so there it ends the turn and closes the terminal.
* **dismiss** is purely cosmetic. It retires the avatar and touches nothing outside the
  village. A still-running agent reappears on its next hook event, which is the honest
  outcome: dismissing something does not make it stop.
* **prompt** types into the agent's terminal, which has to be a tmux pane - see `send_prompt` for
  why that is the only channel there is.
"""

from __future__ import annotations

import hmac
import json
import os
import shutil
import signal
import subprocess
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from .models import Agent, Source, clip

#: Process names we are willing to signal. Checked against /proc/<pid>/comm immediately before
#: sending, because pids are recycled and a stale one could by then be anything at all. The
#: Claude CLI reports exactly "claude", and opencode's terminal "opencode" or the name of the file npm
#: installs; nothing else is on the list, deliberately.
AGENT_COMMS = frozenset({"claude", "opencode", "opencode.exe"})

#: How each program is told to open a session again.
RESUME_FLAG = {Source.CLAUDE: "--resume", Source.OPENCODE: "--session"}

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


@dataclass(frozen=True, slots=True)
class ControlConfig:
    proc_root: Path = Path("/proc")
    allowed_comms: frozenset[str] = field(default_factory=lambda: AGENT_COMMS)
    #: SIGINT, not SIGTERM: it is the Ctrl-C an agent already knows how to handle, so the
    #: transcript is flushed and the session stays resumable.
    stop_signal: int = signal.SIGINT
    tmux: str = "tmux"
    #: Where Claude Code notes each running process, as `<pid>.json` with its session id inside.
    sessions_dir: Path = Path.home() / ".claude" / "sessions"
    #: The same for opencode's terminals, written by `hooks/opencode/tui.js` with the session each one shows.
    terminals_dir: Path = Path.home() / ".agent-village" / "opencode"
    opencode: str = "opencode"
    #: Long enough for a real instruction, short enough that a runaway paste cannot be typed
    #: into somebody's terminal one keystroke at a time.
    max_prompt_chars: int = 2000


DEFAULT_CONTROL = ControlConfig()


class Refused(Exception):
    """The village declined to act, with a reason fit to show a human."""

    def __init__(self, reason: str, status: int = 409) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


def process_comm(pid: int, config: ControlConfig = DEFAULT_CONTROL) -> str | None:
    """The command name behind a pid, or None if there is no such process."""
    try:
        return (config.proc_root / str(pid) / "comm").read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _session_records(*folders: Path) -> Iterator[dict]:
    """What Claude Code notes about each of its processes, or opencode's plugin about each terminal."""
    for path in (path for folder in folders for path in folder.glob("*.json")):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            yield {**record, "pid": int(record["pid"]), "sessionId": record["sessionId"]}
        except (OSError, ValueError, KeyError, TypeError):
            continue  # not ours to rely on: another version may write something else


def running_sessions(config: ControlConfig = DEFAULT_CONTROL) -> dict[str, int]:
    """Session id to pid for every Claude process, and every opencode terminal, that is running now."""
    return _running(config, config.sessions_dir, config.terminals_dir)


def opencode_terminals(config: ControlConfig = DEFAULT_CONTROL) -> dict[str, int]:
    """Session id to pid for every opencode session that a terminal shows now."""
    return _running(config, config.terminals_dir)


def _running(config: ControlConfig, *folders: Path) -> dict[str, int]:
    return {
        record["sessionId"]: record["pid"]
        for record in _session_records(*folders)
        if process_comm(record["pid"], config) in config.allowed_comms
    }


def reported_status(config: ControlConfig = DEFAULT_CONTROL) -> dict[str, tuple[str, datetime]]:
    """What each running session says it is doing (`busy`, `waiting` or `idle`), and since when."""
    out = {}
    for record in _session_records(config.sessions_dir, config.terminals_dir):
        status, since = record.get("status"), record.get("statusUpdatedAt")
        if isinstance(status, str) and isinstance(since, int | float):
            out[record["sessionId"]] = (status, datetime.fromtimestamp(since / 1000, tz=UTC))
    return out


def background_job(session_id: str, config: ControlConfig = DEFAULT_CONTROL) -> str | None:
    """What `claude attach` calls a session that runs in the background, or None when it does not."""
    for record in _session_records(config.sessions_dir):
        if record["sessionId"] == session_id and record.get("kind") == "bg":
            return record.get("jobId") if (config.proc_root / str(record["pid"])).exists() else None
    return None


def _is_background_service(pid: int, config: ControlConfig) -> bool:
    try:
        return (config.proc_root / str(pid) / "cmdline").read_bytes().split(b"\0")[1:2] == [b"daemon"]
    except OSError:
        return False


def _opencode_program(agent: Agent, config: ControlConfig) -> str | None:
    """The `opencode` command. A daemon started by systemd often has a short PATH, but a terminal knows its own."""
    if found := shutil.which(config.opencode):
        return found
    try:
        return os.readlink(config.proc_root / str(agent.pid) / "exe") if agent.pid else None
    except OSError:
        return None


def why_not_stoppable(
    agent: Agent, config: ControlConfig = DEFAULT_CONTROL, *, running: Sequence[str] = ()
) -> str | None:
    """None when the agent can be stopped, otherwise a sentence saying why not.

    `running` are the opencode sessions in the middle of a turn that go with it: its own and its subagents'.
    """
    if agent.source is Source.CURSOR:
        return (
            "Cursor agents cannot be stopped from here. The recorded pid is the shared editor "
            "process, so signalling it would take the whole IDE down."
        )
    if agent.is_subagent:
        return "This is a subagent and shares its parent's process. Stop the parent instead."
    if running and not _opencode_program(agent, config):
        return "The daemon cannot find the opencode command, which it needs to end the turn."
    if running and not agent.pid:
        return None
    if not agent.pid:
        if agent.source is Source.OPENCODE:
            return "Its turn is over and no terminal shows it, so there is nothing to stop."
        return "No process was ever recorded for this agent."

    comm = process_comm(agent.pid, config)
    if comm is None:
        return "That process has already exited."
    if comm not in config.allowed_comms:
        return f"pid {agent.pid} is now {comm!r}, not an agent. Refusing to signal it."
    if _is_background_service(agent.pid, config):
        return (
            "This session runs in the background, and its process is the service shared by all of those. "
            f"Stop it with: claude stop {agent.session_id[:8]}"
        )
    return None


def opencode_api(program: str, operation: str, session_id: str, *more: str, run=subprocess.run) -> None:
    """Have opencode's server do something to a session, through its own command line."""
    try:
        command = [program, "api", operation, "--param", f"sessionID={session_id}", *more]
        done = run(command, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused(f"Could not reach opencode: {exc}") from exc
    if done.returncode != 0:
        raise Refused(f"opencode refused: {clip(done.stdout or done.stderr, 200) or done.returncode}")


def stop(
    agent: Agent,
    config: ControlConfig = DEFAULT_CONTROL,
    *,
    running: Sequence[str] = (),
    kill=os.kill,
    run=subprocess.run,
) -> int | None:
    """End the turns that are `running`, and send the stop signal to the agent's process. Returns the pid signalled."""
    reason = why_not_stoppable(agent, config, running=running)
    if reason:
        raise Refused(reason)

    # Closing the terminal alone would not end them: turns run in the server.
    program = _opencode_program(agent, config) if running else None
    for session_id in running if program else ():
        opencode_api(program, "session.interrupt", session_id, run=run)
    if agent.pid is None:
        return None
    try:
        kill(agent.pid, config.stop_signal)
    except ProcessLookupError as exc:
        raise Refused("That process has already exited.") from exc
    except PermissionError as exc:
        raise Refused(f"Not allowed to signal pid {agent.pid}.", status=403) from exc
    return agent.pid


# -- talking back -----------------------------------------------------------------------
#
# There is no API to hand a running CLI a new instruction. The one channel that exists is its
# terminal, and the agents worth prompting are all sitting in a tmux pane, so the village types
# into that pane exactly as you would. Both programs queue what they receive mid-turn, which means a
# prompt sent to a busy agent lands after the current turn instead of being lost.


def pane_for_pid(pid: int, config: ControlConfig = DEFAULT_CONTROL, *, run=subprocess.run) -> str | None:
    """The tmux pane a process is attached to, found through its controlling terminal.

    `/proc/<pid>/fd/0` is the pane's pty, and tmux will list the pty of every pane it owns, so
    the two can simply be matched up. Nothing is assumed about how the pane is named or which
    session it belongs to.
    """
    try:
        tty = os.readlink(str(config.proc_root / str(pid) / "fd" / "0"))
    except OSError:
        return None
    if not tty.startswith("/dev/pts/"):
        return None

    try:
        listed = run(
            [config.tmux, "list-panes", "-a", "-F", "#{pane_id} #{pane_tty}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if listed.returncode != 0:
        return None

    for line in listed.stdout.splitlines():
        pane, _, pane_tty = line.partition(" ")
        if pane_tty.strip() == tty:
            return pane
    return None


def why_not_promptable(agent: Agent, config: ControlConfig = DEFAULT_CONTROL, *, run=subprocess.run) -> str | None:
    """None when the agent can be typed at, otherwise a sentence saying why not."""
    if agent.source is Source.CURSOR:
        return "Cursor agents live inside the editor and have no terminal to type into."
    if agent.is_subagent:
        return "A subagent takes its instructions from its parent. Prompt the parent instead."
    if not agent.pid:
        if agent.source is Source.OPENCODE:
            return "No opencode terminal shows this session right now."
        return "No process was ever recorded for this agent."
    if process_comm(agent.pid, config) not in config.allowed_comms:
        return "That process is gone, or is no longer an agent."
    if pane_for_pid(agent.pid, config, run=run) is None:
        return "This agent is not running in a tmux pane, so there is nowhere to type."
    return None


def send_prompt(agent: Agent, text: str, config: ControlConfig = DEFAULT_CONTROL, *, run=subprocess.run) -> str:
    """Type a prompt into the agent's terminal and press enter. Returns the pane used."""
    prompt = flatten_prompt(text)
    if not prompt:
        raise Refused("Nothing to send.", status=400)
    if len(prompt) > config.max_prompt_chars:
        raise Refused(f"Prompts are limited to {config.max_prompt_chars} characters.", status=400)

    reason = why_not_promptable(agent, config, run=run)
    if reason:
        raise Refused(reason)
    assert agent.pid is not None  # why_not_promptable rejects a missing pid
    pane = pane_for_pid(agent.pid, config, run=run)
    if pane is None:
        raise Refused("That agent's pane has gone.")

    # `-l` is load-bearing: without it tmux reads the text as key names, so a prompt
    # containing the word "Enter" - or worse, "C-c" - would be executed rather than typed.
    # The text is passed as an argv element, so no shell ever sees it either.
    for keys in ([config.tmux, "send-keys", "-t", pane, "-l", prompt], [config.tmux, "send-keys", "-t", pane, "Enter"]):
        try:
            done = run(keys, capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Refused(f"Could not reach tmux: {exc}") from exc
        if done.returncode != 0:
            raise Refused(f"tmux refused the keystrokes: {done.stderr.strip() or done.returncode}")
    return pane


#: How far back into the pane's scrollback a capture reaches.
CAPTURE_LINES = 3000


def capture_pane(agent: Agent, config: ControlConfig = DEFAULT_CONTROL, *, run=subprocess.run) -> str | None:
    """What the agent's terminal shows, escape codes included, or None without a pane.

    The same checks as prompting: only a live agent's process gets its pane read, so a recycled
    pid never shows a stranger's terminal and a subagent never passes off its parent's as its own.
    """
    if why_not_promptable(agent, config, run=run) is not None:
        return None
    assert agent.pid is not None  # why_not_promptable rejects a missing pid
    pane = pane_for_pid(agent.pid, config, run=run)
    if pane is None:
        return None
    argv = [config.tmux, "capture-pane", "-p", "-e", "-J", "-t", pane, "-S", f"-{CAPTURE_LINES}"]
    try:
        done = run(argv, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def flatten_prompt(text: str) -> str:
    """Collapse a prompt to the single line a terminal can accept.

    A newline typed into the TUI submits, so a multi-line prompt would arrive as several
    half-finished ones. Control characters go too: this text is being typed into somebody's
    terminal, and an escape sequence there is not a prompt.
    """
    cleaned = "".join(" " if c in "\r\n\t" else "" if ord(c) < 0x20 or ord(c) == 0x7F else c for c in text)
    return " ".join(cleaned.split())


# -- request guard ----------------------------------------------------------------------
#
# The daemon binds to loopback, which keeps it off the network but does nothing about the
# browser already running on this machine. Any page you visit can POST to 127.0.0.1 without
# you noticing, so a loopback server that signals processes needs its own front door.


def _hostname(value: str) -> str:
    """Strip the port from a Host header value, IPv6 brackets included."""
    if value.startswith("["):
        return value[: value.index("]") + 1] if "]" in value else value
    return value.rsplit(":", 1)[0] if ":" in value else value


def host_is_loopback(host: str | None) -> bool:
    return bool(host) and _hostname(host) in LOOPBACK_HOSTS


def origin_is_loopback(origin: str | None) -> bool:
    """A missing Origin is allowed: that is curl, not a browser. A wrong one never is."""
    if origin is None or origin == "null":
        return origin is None
    return (urlsplit(origin).hostname or "") in LOOPBACK_HOSTS


def check_request(
    *,
    token: str,
    supplied_token: str | None,
    host: str | None,
    origin: str | None,
    content_type: str | None,
) -> None:
    """Raise `Refused` unless this request may change something.

    Three independent gates, because each covers a hole the others leave:

    * the **token** is the real lock, and a cross-origin page cannot read it off `/api/session`
    * the **Host** check stops DNS rebinding, where an attacker's name resolves to 127.0.0.1
      but the browser still sends their hostname
    * requiring **JSON** forces a CORS preflight, which this app answers for nobody, so the
      browser refuses the request before it is ever dispatched
    """
    if not host_is_loopback(host):
        raise Refused("Requests must be addressed to the loopback interface.", status=403)
    if not origin_is_loopback(origin):
        raise Refused("Cross-origin requests are not accepted.", status=403)
    if (content_type or "").split(";")[0].strip() != "application/json":
        raise Refused("Content-Type must be application/json.", status=415)
    if not supplied_token or not hmac.compare_digest(supplied_token, token):
        raise Refused("Missing or invalid control token.", status=403)
