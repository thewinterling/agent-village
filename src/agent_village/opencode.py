"""Read the sessions opencode has saved.

opencode keeps all of them in one SQLite database. Its layout is opencode's own business and may change
with any release, so it is only ever opened read-only, and a query that no longer fits yields nothing
instead of an error. What a session does right now comes from the plugin in `hooks/opencode`, not from here.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import Any

from .adapters import opencode_tokens
from .models import EventKind, Source, VillageEvent, clip
from .screen import Line
from .transcript import TranscriptSummary, draw_chat

log = logging.getLogger(__name__)

DATABASE = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "opencode" / "opencode.db"

#: The sessions you could go back to: no subagents, and none that were archived.
_SESSIONS = """
    SELECT s.id, s.directory, s.title, s.model,
        max(s.time_created, coalesce(s.time_busy, 0), coalesce(s.time_idle, 0)) AS active,
        (SELECT json_extract(data, '$.text') FROM session_message
            WHERE session_id = s.id AND type = 'user' ORDER BY seq DESC LIMIT 1) AS prompt,
        (SELECT json_extract(data, '$.text') FROM session_part
            WHERE session_id = s.id AND type = 'text' ORDER BY message_id DESC, ordinal DESC LIMIT 1) AS answer
    FROM session_v2 s
    WHERE s.parent_id IS NULL AND s.time_archived IS NULL
        AND active >= :since AND s.id = coalesce(:session, s.id)
"""

#: Every finished step, those of subagents included. A fork begins with copies of steps from before its time.
_SPENT = """
    SELECT m.session_id, json_extract(m.data, '$.model.id') AS model,
        json_extract(m.data, '$.tokens') AS tokens,
        coalesce(json_extract(m.data, '$.time.completed'), m.time_updated) AS finished
    FROM session_message m JOIN session_v2 s ON s.id = m.session_id
    WHERE m.type IN ('assistant', 'compaction') AND s.time_archived IS NULL
        AND tokens IS NOT NULL AND finished BETWEEN s.time_created AND :until AND m.session_id = coalesce(:session, m.session_id)
"""

_MESSAGES = "SELECT id, type, data FROM session_message WHERE session_id = ? ORDER BY seq"
_PARTS = "SELECT message_id, data FROM session_part WHERE session_id = ? ORDER BY message_id, ordinal"
_CHANGED = """
    SELECT max(time_updated), count(*) FROM (
        SELECT time_updated FROM session_message WHERE session_id = :session
        UNION ALL SELECT time_updated FROM session_part WHERE session_id = :session)
"""


def _query(sql: str, values: Any) -> list[sqlite3.Row]:
    if not DATABASE.exists():
        return []
    try:
        with closing(sqlite3.connect(f"{DATABASE.as_uri()}?mode=ro", uri=True, timeout=1)) as db:
            db.row_factory = sqlite3.Row
            return db.execute(sql, values).fetchall()
    except sqlite3.Error as error:
        _complain(f"cannot read {DATABASE}, is this opencode version supported? {error}")
        return []


@cache
def _complain(problem: str) -> None:
    """Once for each problem: an open drawer reads every second."""
    log.warning(problem)


def _time(ms: float) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def _json(text: str | None) -> dict:
    try:
        value = json.loads(text) if text else None
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def saved_sessions(since: datetime, session_id: str | None = None) -> list[TranscriptSummary]:
    """The saved sessions that were active after `since`, or only the one asked for."""
    rows = _query(_SESSIONS, {"since": since.timestamp() * 1000, "session": session_id})
    return [
        TranscriptSummary(
            session_id=row["id"],
            source=Source.OPENCODE,
            cwd=row["directory"],
            git_branch=None,
            model=_json(row["model"]).get("id"),
            title=clip(row["title"], 80),
            last_prompt=clip(row["prompt"], 500),
            last_assistant=clip(row["answer"], 500),
            last_ts=_time(row["active"]),
        )
        for row in rows
    ]


def spent(until: datetime, session_id: str | None = None) -> list[VillageEvent]:
    """What every step cost that was finished by `until`."""
    return [
        VillageEvent(
            source=Source.OPENCODE,
            session_id=row["session_id"],
            kind=EventKind.USAGE,
            ts=_time(row["finished"]),
            model=row["model"],
            raw_event_name="opencode:backfill",
            **opencode_tokens(_json(row["tokens"])),
        )
        for row in _query(_SPENT, {"until": until.timestamp() * 1000, "session": session_id})
    ]


def last_change(session_id: str) -> tuple | None:
    """Differs whenever the session's chat does."""
    rows = _query(_CHANGED, {"session": session_id})
    return tuple(rows[0]) if rows else None


# -- the chat ---------------------------------------------------------------------------

#: opencode's tools by the names Claude Code has for them, so that both chats are drawn alike.
_TOOLS = {
    "shell": "Bash",
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "glob": "Glob",
    "grep": "Grep",
    "subagent": "Agent",
    "skill": "Skill",
}
_INPUTS = {
    "Read": {"path": "file_path"},
    "Write": {"path": "file_path"},
    "Edit": {"path": "file_path", "oldString": "old_string", "newString": "new_string"},
    "Agent": {"agent": "subagent_type"},
    "Skill": {"id": "skill"},
}


def session_screen(session_id: str) -> list[Line]:
    """A session's chat as styled lines, newest at the bottom, in the layout of Claude Code's."""
    return draw_chat(_records(session_id), Source.CLAUDE)


def _records(session_id: str) -> Iterator[dict]:
    """A session in the shape of Claude Code's transcript."""
    parts: dict[str, list[dict]] = {}
    for row in _query(_PARTS, (session_id,)):
        parts.setdefault(row["message_id"], []).append(_json(row["data"]))
    for row in _query(_MESSAGES, (session_id,)):
        data = _json(row["data"])
        if row["type"] == "user":
            yield _record("user", [{"type": "text", "text": data.get("text")}])
        elif row["type"] == "assistant":
            for part in parts.get(row["id"], ()):
                yield from _part(part)
            if error := data.get("error"):
                stopped = error.get("type") == "aborted"
                text = "[Request interrupted by user]" if stopped else f"Error: {error.get('message')}"
                yield _record("user" if stopped else "assistant", [{"type": "text", "text": text}])


def _record(kind: str, content: list[dict]) -> dict:
    return {"type": kind, "message": {"content": content}}


def _part(part: dict) -> Iterator[dict]:
    if part.get("type") == "text":
        yield _record("assistant", [{"type": "text", "text": part.get("text")}])
    elif part.get("type") == "tool":
        state = part.get("state") or {}
        name = _TOOLS.get(part.get("name"), part.get("name"))
        given = state.get("input") if isinstance(state.get("input"), dict) else {}
        renamed = {_INPUTS.get(name, {}).get(key, key): value for key, value in given.items()}
        yield _record("assistant", [{"type": "tool_use", "id": part.get("id"), "name": name, "input": renamed}])
        if state.get("status") in ("completed", "error"):
            failed = state["status"] == "error"
            content = (state.get("error") or {}).get("message") if failed else state.get("content")
            result = {"type": "tool_result", "tool_use_id": part.get("id"), "is_error": failed, "content": content}
            yield _record("user", [result])
