"""Read the session transcripts Claude Code and Cursor already write. For opencode see `opencode.py`.

Hooks are the authority on *state*, but they never mention a session's AI-generated title, its
token spend, or the merge requests it opened. Only the transcript has those, so the daemon reads
both and lets the reducer merge them.

Transcript events are deliberately restricted to enrichment kinds plus, at startup, enough to
place an avatar. They must never fight the hook stream for control of the state machine.
"""

from __future__ import annotations

import contextlib
import difflib
import json
import os
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .control import CAPTURE_LINES
from .models import MAX_CUSTOM_TITLE, EventKind, Source, VillageEvent, clip
from .reducer import MOVED
from .screen import Line

CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
CURSOR_PROJECTS = Path.home() / ".cursor" / "projects"


def _ts(value: Any, fallback: datetime) -> datetime:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return fallback
    return fallback


def _assistant_text(message: dict[str, Any]) -> str | None:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return None
    parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
    joined = "\n".join(p for p in parts if p).strip()
    return joined or None


def _user_text(message: dict[str, Any]) -> str | None:
    content = message.get("content")
    if isinstance(content, str):
        return content if not content.lstrip().startswith("<") else None
    if not isinstance(content, list):
        return None
    for c in content:
        if isinstance(c, dict) and c.get("type") == "text":
            text = c.get("text", "")
            if text and not text.lstrip().startswith("<"):
                return text
    return None


def claude_enrichment(path: Path, *, fallback_ts: datetime | None = None) -> Iterator[VillageEvent]:
    """Yield enrichment events from a whole Claude Code transcript."""
    events, _ = read_claude_enrichment(path, 0, fallback_ts=fallback_ts)
    yield from events


def read_claude_enrichment(
    path: Path,
    offset: int,
    *,
    fallback_ts: datetime | None = None,
) -> tuple[list[VillageEvent], int]:
    """Enrichment from the bytes appended to a transcript since `offset`.

    Returns the events and the offset to resume from next time. Two details matter:

    * parsing stops at the last newline, because a live transcript's tail is routinely a
      half-written record that would otherwise be dropped as corrupt
    * the offset only ever moves forward, because `USAGE` events accumulate - replaying a
      stretch of transcript would silently double an agent's token count
    """
    try:
        size = path.stat().st_size
    except OSError:
        return [], offset
    # Truncated or replaced underneath us: start again rather than seek past the end.
    if size < offset:
        offset = 0
    if size == offset:
        return [], offset

    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            chunk = handle.read()
    except OSError:
        return [], offset

    cut = chunk.rfind(b"\n")
    if cut == -1:
        return [], offset  # no complete record yet
    text = chunk[: cut + 1].decode("utf-8", errors="replace")
    fallback = fallback_ts or datetime.now(UTC)
    return list(_enrichment_events(text.splitlines(), path.stem, fallback)), offset + cut + 1


#: A plan file, wherever it is referred to - a tool reading it, the agent quoting it, you asking
#: for it. The leading path is thrown away so that `~/w/dotfiles/plans/0067-x.md` and a bare
#: `plans/0067-x.md` are recognised as the same plan.
_PLAN_REFERENCE = re.compile(r"plans/([\w.-]+)\.md")


def _said_or_done(rec: dict) -> Iterator[str]:
    """The parts of a transcript record the session itself produced: prompts, replies, tool calls.

    Tool *output* is left out. A file the agent read or a search it ran names whatever plans
    happen to be in it, and none of those says what this session is working on.
    """
    message = rec.get("message")
    if rec.get("type") not in ("user", "assistant") or not isinstance(message, dict):
        return
    content = message.get("content")
    if isinstance(content, str):
        yield content
        return
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            yield block["text"]
        elif block.get("type") == "tool_use":
            yield json.dumps(block.get("input"))


def _enrichment_events(lines: Iterable[str], session_id: str, fallback: datetime) -> Iterator[VillageEvent]:
    """The record types hooks cannot supply.

    `ai-title`, `custom-title`, `session-owner`, `pr-link`, `continued-in`, usage and plans.
    """
    cwd: str | None = None
    branch: str | None = None
    model: str | None = None
    moved: VillageEvent | None = None

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue

        cwd = rec.get("cwd") or cwd
        branch = rec.get("gitBranch") or branch
        sid = rec.get("sessionId") or session_id
        ts = _ts(rec.get("timestamp"), fallback)
        base = {
            "source": Source.CLAUDE,
            "session_id": sid,
            "ts": ts,
            "cwd": cwd,
            "git_branch": branch,
            "raw_event_name": f"transcript:{rec.get('type')}",
        }

        for text in _said_or_done(rec):
            for plan in _PLAN_REFERENCE.findall(text):
                yield VillageEvent(kind=EventKind.PLAN, file_path=plan, **base)

        if rec.get("type") in ("user", "assistant"):
            moved = None  # resumed here after all

        match rec.get("type"):
            case "continued-in":
                # Moved to the background, which gives it a new id. This one would be a second copy.
                moved = VillageEvent(kind=EventKind.SESSION_END, reason=MOVED, **base)
            case "ai-title":
                title = rec.get("aiTitle")
                if title:
                    yield VillageEvent(kind=EventKind.TITLE, title=clip(title, 80), **base)
            case "custom-title":
                # Set by `/rename` in Claude Code. The same thing as a rename from the UI.
                name = " ".join(str(rec.get("customTitle") or "").split())
                yield VillageEvent(kind=EventKind.RENAME, text=clip(name, MAX_CUSTOM_TITLE), **base)
            case "session-owner":
                # Written again after a `/login`, so the last one is who pays for the session now.
                if owner := rec.get("organizationUuid"):
                    yield VillageEvent(kind=EventKind.OWNER, text=str(owner), **base)
            case "pr-link":
                url = rec.get("prUrl")
                if url:
                    yield VillageEvent(
                        kind=EventKind.PR_LINK,
                        pr_url=url,
                        pr_number=rec.get("prNumber"),
                        pr_repo=rec.get("prRepository"),
                        **base,
                    )
            case "assistant":
                message = rec.get("message") or {}
                model = message.get("model") or model
                usage = message.get("usage") or {}
                tokens_in = int(usage.get("input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
                tokens_out = int(usage.get("output_tokens") or 0)
                if tokens_in or tokens_out:
                    yield VillageEvent(
                        kind=EventKind.USAGE,
                        model=model,
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                        **base,
                    )
    if moved:
        yield moved


@dataclass(frozen=True, slots=True)
class TranscriptSummary:
    """Just enough to place an avatar that existed before the daemon started."""

    session_id: str
    source: Source
    cwd: str | None
    git_branch: str | None
    model: str | None
    title: str | None
    last_prompt: str | None
    last_assistant: str | None
    last_ts: datetime


def summarise_claude(path: Path) -> TranscriptSummary | None:
    # Claude Code also writes to old transcripts by itself, so the file's date is only the fallback.
    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    said_ts = None
    cwd = branch = model = title = last_prompt = last_assistant = None
    session_id = path.stem
    try:
        handle = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return None
    with handle:
        for line in handle:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            cwd = rec.get("cwd") or cwd
            branch = rec.get("gitBranch") or branch
            if rec.get("type") in ("user", "assistant"):
                said_ts = _ts(rec.get("timestamp"), mtime)
            session_id = rec.get("sessionId") or session_id
            match rec.get("type"):
                case "ai-title":
                    title = rec.get("aiTitle") or title
                case "last-prompt":
                    last_prompt = rec.get("lastPrompt") or last_prompt
                case "assistant":
                    message = rec.get("message") or {}
                    model = message.get("model") or model
                    last_assistant = _assistant_text(message) or last_assistant
                case "user":
                    text = _user_text(rec.get("message") or {})
                    if text:
                        last_prompt = text
    return TranscriptSummary(
        session_id=session_id,
        source=Source.CLAUDE,
        cwd=cwd,
        git_branch=branch,
        model=model,
        title=clip(title, 80),
        last_prompt=clip(last_prompt, 500),
        last_assistant=clip(last_assistant, 500),
        last_ts=said_ts or mtime,
    )


def summarise_cursor(path: Path) -> TranscriptSummary | None:
    """Cursor transcripts are `<uuid>/<uuid>.jsonl` with plain role/message lines."""
    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
    last_prompt = last_assistant = None
    try:
        handle = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return None
    with handle:
        for line in handle:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            message = rec.get("message") or {}
            if rec.get("role") == "user":
                last_prompt = _cursor_prompt(message) or last_prompt
            elif rec.get("role") == "assistant":
                last_assistant = _assistant_text(message) or last_assistant
    return TranscriptSummary(
        session_id=path.stem,
        source=Source.CURSOR,
        cwd=_cursor_cwd(path),
        git_branch=None,
        model=None,
        title=None,
        last_prompt=clip(last_prompt, 500),
        last_assistant=clip(last_assistant, 500),
        last_ts=mtime,
    )


def _cursor_prompt(message: Any) -> str | None:
    """What the human typed, out of a Cursor `user` record.

    Cursor hands the model far more than the prompt - a timestamp, attached skills, file
    contents - all as text blocks in the same record. Only what sits inside `<user_query>`
    came from the person, so a block without those tags is context and is passed over.
    """
    content = message.get("content") if isinstance(message, dict) else message
    blocks = [content] if isinstance(content, str) else content if isinstance(content, list) else []
    for block in blocks:
        text = block if isinstance(block, str) else block.get("text", "") if isinstance(block, dict) else ""
        if "<user_query>" in text:
            return _strip_cursor_wrapper(text) or None
    return None


def _strip_cursor_wrapper(text: str) -> str:
    """Cursor wraps the real prompt in `<user_query>` tags with a timestamp preamble."""
    start = text.find("<user_query>")
    if start == -1:
        return text
    end = text.find("</user_query>", start)
    return text[start + len("<user_query>") : end if end != -1 else None].strip()


def _cursor_cwd(path: Path) -> str | None:
    """Recover the workspace from the slugified project directory name.

    `home-jane-doe-workspace-acme-platform` is ambiguous (hyphens in the slug could be
    either separators or part of a name), so resolve it against directories that actually exist.
    """
    try:
        slug = path.parents[2].name
    except IndexError:
        return None
    parts = slug.split("-")
    candidate = Path("/")
    i = 0
    while i < len(parts):
        for take in range(len(parts) - i, 0, -1):
            nxt = candidate / "-".join(parts[i : i + take])
            if nxt.exists():
                candidate = nxt
                i += take
                break
        else:
            return str(candidate) if candidate != Path("/") else None
    return str(candidate)


# -- a session's chat, drawn the way Claude Code draws it -------------------------------
#
# Used for every agent whose terminal cannot be read straight off a tmux pane. The layout and
# colours copy what Claude Code prints: `❯` prompts on a grey bar, `●` replies, tool calls
# with a bullet that turns green or red, and results under `⎿` cut to three lines.

#: Result lines Claude Code shows before collapsing the rest.
RESULT_LINES = 3

_PROMPT_BG = 237
_WHITE, _GREY, _GREEN, _RED, _CODE = 231, 246, 114, 203, 153

#: What Claude Code calls a tool on screen, where that differs from its API name.
_TOOL_LABELS = {"Edit": "Update", "MultiEdit": "Update", "Grep": "Search", "Glob": "Search", "WebFetch": "Fetch"}
#: Tools whose call shows one bare argument instead of `key: value` pairs.
_MAIN_ARG = {
    "Bash": "command",
    "Read": "file_path",
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
    "WebFetch": "url",
    "Skill": "skill",
}
_PATH_ARGS = {"file_path", "notebook_path"}
_HEADING = re.compile(r"#{1,6} +(.+)")
_INLINE = re.compile(r"\*\*(.+?)\*\*|`([^`]+)`")
_SLASH = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
_SLASH_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)


def session_screen(session_id: str, source: Source) -> list[Line]:
    """A session's chat as styled lines (see `screen.py`), newest at the bottom.

    Empty when there is no transcript, which is the honest answer for a session the village
    only ever saw through hooks.
    """
    path = transcript_for(session_id, source)
    if path is None:
        return []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            return draw_chat(_parsed(handle), source)
    except OSError:
        return []


def _parsed(lines: Iterable[str]) -> Iterator[dict]:
    for raw in lines:
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            yield rec


def draw_chat(records: Iterable[dict], source: Source) -> list[Line]:
    """The records of a transcript as styled lines."""
    chat = _Chat()
    for rec in records:
        chat.claude(rec) if source is Source.CLAUDE else chat.cursor(rec)
    return chat.lines()[-CAPTURE_LINES:]


def original_folder(path: Path) -> str | None:
    """Where the session was started. `claude --resume` only finds it from there."""
    return _first(path, "cwd")


def is_automated(path: Path) -> bool:
    """Whether a program ran it, as with `claude -p`, so there is nobody to go back to it."""
    return (_first(path, "entrypoint") or "").startswith("sdk")


def _first(path: Path, field: str) -> str | None:
    """The first value of a field in a transcript, whichever record has it."""
    with contextlib.suppress(OSError), path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            with contextlib.suppress(json.JSONDecodeError):
                rec = json.loads(line)
                if isinstance(rec, dict) and isinstance(rec.get(field), str):
                    return rec[field]
    return None


def transcript_for(session_id: str, source: Source) -> Path | None:
    """The transcript file for a session, or None.

    The id arrives from a URL path, so anything that is not a plain session id is refused
    rather than pasted into a glob.
    """
    if not session_id or not all(c.isalnum() or c in "-_" for c in session_id):
        return None
    if source is Source.OPENCODE:
        return None  # its sessions are all in one database
    if source is Source.CLAUDE:
        return next(iter(CLAUDE_PROJECTS.glob(f"*/{session_id}.jsonl")), None)
    return next(iter(CURSOR_PROJECTS.glob(f"*/agent-transcripts/*/{session_id}.jsonl")), None)


class _Chat:
    """Folds transcript records into blocks, one per thing Claude Code prints with a gap after."""

    def __init__(self) -> None:
        self.blocks: list[list[Line]] = []
        #: Tool calls still waiting for their result, by id. Parallel calls answer out of order.
        self.calls: dict[str, tuple[list[Line], str, dict]] = {}
        self.cwd: str | None = None

    def lines(self) -> list[Line]:
        out: list[Line] = []
        for block in self.blocks:
            out += [[], *block] if out else block
        return out

    def claude(self, rec: dict) -> None:
        # Subagent traffic runs on its own thread and would interleave nonsensically here.
        if rec.get("isSidechain") or rec.get("isMeta"):
            return
        self.cwd = rec.get("cwd") or self.cwd
        content = (rec.get("message") or {}).get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if not isinstance(content, list):
            return
        if rec.get("type") == "assistant":
            self.assistant(content)
            return
        if rec.get("type") != "user":
            return
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                self.result(block)
            elif block.get("type") == "text":
                self.user_text(str(block.get("text") or ""))

    def cursor(self, rec: dict) -> None:
        message = rec.get("message") or {}
        if rec.get("role") == "user":
            prompt = _cursor_prompt(message)
            if prompt:
                self.prompt(prompt)
        elif rec.get("role") == "assistant" and isinstance(message.get("content"), list):
            self.assistant(message["content"])

    def user_text(self, text: str) -> None:
        slash = _SLASH.search(text)
        if slash:
            args = _SLASH_ARGS.search(text)
            self.prompt(f"{slash.group(1)} {args.group(1) if args else ''}".strip())
        elif text.startswith("[Request interrupted"):
            self.blocks.append([_result_line(0, [{"t": "Interrupted by user", "fg": _RED}])])
        elif text.strip() and not text.lstrip().startswith("<"):
            self.prompt(text)

    def prompt(self, text: str) -> None:
        bar = {"bg": _PROMPT_BG}
        self.blocks.append(
            [
                [{"t": "❯ " if i == 0 else "  ", **bar}, {"t": line, "fg": _WHITE, **bar}]
                for i, line in enumerate(text.strip().split("\n"))
            ]
        )

    def assistant(self, content: list) -> None:
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and str(block.get("text") or "").strip():
                lines = str(block["text"]).strip().split("\n")
                self.blocks.append(
                    [
                        [{"t": "●", "fg": _WHITE}, {"t": " "}, *_markdown(line)]
                        if i == 0
                        else [{"t": "  "}, *_markdown(line)]
                        for i, line in enumerate(lines)
                    ]
                )
            elif block.get("type") == "tool_use":
                name = str(block.get("name") or "")
                tool_input = block.get("input") if isinstance(block.get("input"), dict) else {}
                label, args = _tool_call(name, tool_input, self.cwd)
                first, *more = args.split("\n")
                lines: list[Line] = [[{"t": "●", "fg": _GREY}, {"t": " "}, {"t": label, "b": 1}, {"t": f"({first}"}]]
                if more:  # collapsed, like the output below it
                    lines.append([{"t": f"      {more[0]}{'…' if more[1:] else ''}"}])
                lines[-1][-1]["t"] += ")"
                self.blocks.append(lines)
                self.calls[str(block.get("id"))] = (lines, name, tool_input)

    def result(self, block: dict) -> None:
        call = self.calls.pop(str(block.get("tool_use_id")), None)
        if call is None:
            return
        lines, name, tool_input = call
        failed = bool(block.get("is_error"))
        lines[0][0]["fg"] = _RED if failed else _GREEN
        output = _result_text(block.get("content"))
        if failed:
            shown = f"Error: {output.strip() or 'failed'}".split("\n")
        else:
            shown = _summary(name, tool_input, output, self.cwd) or output.rstrip("\n").split("\n")
            if shown == [""]:
                shown = ["(No content)"]
        for i, line in enumerate(shown[:RESULT_LINES]):
            lines.append(_result_line(i, [{"t": line, "fg": _RED} if failed else {"t": line}]))
        if len(shown) > RESULT_LINES:
            lines.append([{"t": f"     … +{len(shown) - RESULT_LINES} lines (ctrl+o to expand)", "d": 1}])


def _result_line(index: int, spans: Line) -> Line:
    return [{"t": "  ⎿  " if index == 0 else "     ", "fg": _GREY}, *spans]


def _markdown(text: str) -> Line:
    """Headings, `**bold**` and `` `code` `` as Claude Code styles them; the markers vanish."""
    heading = _HEADING.match(text)
    if heading:
        return [{"t": heading.group(1), "b": 1}]
    out: Line = []
    at = 0
    for match in _INLINE.finditer(text):
        if match.start() > at:
            out.append({"t": text[at : match.start()]})
        out.append({"t": match.group(1), "b": 1} if match.group(1) else {"t": match.group(2), "fg": _CODE})
        at = match.end()
    if at < len(text):
        out.append({"t": text[at:]})
    return out


def _relative(path: str, cwd: str | None) -> str:
    if cwd and path.startswith(cwd.rstrip("/") + "/"):
        return path[len(cwd.rstrip("/")) + 1 :]
    return path


def _tool_call(name: str, tool_input: dict, cwd: str | None) -> tuple[str, str]:
    """The `Label(args)` Claude Code prints for a call."""
    if name.startswith("mcp__") and name.count("__") >= 2:
        _, server, tool = name.split("__", 2)
        label = f"{server} - {tool} (MCP)"
    elif name in ("Agent", "Task"):
        label = str(tool_input.get("subagent_type") or name)
        return label, str(tool_input.get("description") or "")
    else:
        label = _TOOL_LABELS.get(name, name)
    main = _MAIN_ARG.get(name)
    if main and main in tool_input:
        value = str(tool_input[main])
        return label, _relative(value, cwd) if main in _PATH_ARGS else value
    return label, ", ".join(f"{k}: {json.dumps(v, ensure_ascii=False)}" for k, v in tool_input.items())


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(c.get("text", "")) for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def _summary(name: str, tool_input: dict, output: str, cwd: str | None) -> list[str] | None:
    """The one-line summary Claude Code shows in place of some tools' raw output."""
    path = _relative(str(tool_input.get("file_path") or ""), cwd)
    if name == "Read":
        return [f"Read {len(output.splitlines())} lines"]
    if name == "Write":
        return [f"Wrote {len(str(tool_input.get('content') or '').splitlines())} lines to {path}"]
    if name in ("Edit", "MultiEdit"):
        edits = tool_input.get("edits") if name == "MultiEdit" else [tool_input]
        added = removed = 0
        for edit in edits if isinstance(edits, list) else []:
            old = str(edit.get("old_string") or "").splitlines()
            new = str(edit.get("new_string") or "").splitlines()
            for line in difflib.ndiff(old, new):
                added += line.startswith("+ ")
                removed += line.startswith("- ")
        return [f"Updated {path} with {added} addition{'s' * (added != 1)} and {removed} removal{'s' * (removed != 1)}"]
    if name in ("Grep", "Glob"):
        first = output.split("\n", 1)[0]
        if first.startswith("Found "):
            return [first]
        found = len([line for line in output.splitlines() if line.strip()])
        return [f"Found {found} {'files' if name == 'Glob' else 'lines'}"]
    return None


def recent_claude_transcripts(within: timedelta, root: Path | None = None) -> list[Path]:
    root = root or CLAUDE_PROJECTS
    return _recent(root.glob("*/*.jsonl"), within)


def recent_cursor_transcripts(within: timedelta, root: Path | None = None) -> list[Path]:
    root = root or CURSOR_PROJECTS
    return _recent(root.glob("*/agent-transcripts/*/*.jsonl"), within)


def _recent(paths: Iterator[Path], within: timedelta) -> list[Path]:
    cutoff = datetime.now(UTC) - within
    out = []
    for path in paths:
        try:
            if datetime.fromtimestamp(path.stat().st_mtime, tz=UTC) >= cutoff:
                out.append(path)
        except OSError:
            continue
    return sorted(out, key=lambda p: os.stat(p).st_mtime)


def summary_to_events(summary: TranscriptSummary) -> list[VillageEvent]:
    """Turn a summary into events the normal reducer can eat.

    Ordered so the state-setting event lands last: the avatar ends up in the cafe, which is the
    honest representation of "this session existed before the daemon did and is not mid-turn".
    """
    base = {
        "source": summary.source,
        "session_id": summary.session_id,
        "ts": summary.last_ts,
        "cwd": summary.cwd,
        "git_branch": summary.git_branch,
        "model": summary.model,
        "raw_event_name": "transcript:backfill",
    }
    events = [
        VillageEvent(
            kind=EventKind.CONTEXT,
            text=summary.last_prompt,
            tool_detail=summary.last_assistant,
            **base,
        )
    ]
    if summary.title:
        events.append(VillageEvent(kind=EventKind.TITLE, title=summary.title, **base))
    events.append(VillageEvent(kind=EventKind.SESSION_RESUME, reason="backfill", **base))
    return events
