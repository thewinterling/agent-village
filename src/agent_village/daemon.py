"""The daemon loop: pull events in, fold them into the world, push the world out.

`poll_once` is deliberately synchronous and side-effect-visible so the whole daemon can be
driven from a test without an event loop or a socket.
"""

from __future__ import annotations

import json
import logging
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import opencode
from .control import (
    RESUME_FLAG,
    ControlConfig,
    Refused,
    capture_pane,
    opencode_terminals,
    reported_status,
    running_sessions,
    send_prompt,
    stop,
    why_not_promptable,
    why_not_stoppable,
)
from .identity import appearance
from .models import (
    GROUP_STYLE,
    MAX_CUSTOM_TITLE,
    MID_TURN,
    Agent,
    AgentState,
    EventKind,
    Group,
    Source,
    VillageEvent,
    World,
    utcnow,
)
from .reaper import ReaperConfig, dead_sessions, process_gone
from .reducer import REMOVED, ReducerConfig, apply, close, tick
from .screen import Line, parse_ansi
from .spool import DEFAULT_SPOOL, SpoolReader
from .store import DEFAULT_DB, HistoryStore
from .titling import Titler, TitlerConfig
from .transcript import (
    is_automated,
    original_folder,
    read_claude_enrichment,
    recent_claude_transcripts,
    recent_cursor_transcripts,
    session_screen,
    summarise_claude,
    summarise_cursor,
    summary_to_events,
    transcript_for,
)

log = logging.getLogger(__name__)

DEFAULT_ACCOUNTS = DEFAULT_DB.with_name("accounts.json")

#: Typing `1` at a permission prompt approves it, so nothing gets typed while one is open.
ANSWER_IT_THERE = "It is waiting for an answer in its own terminal, and a prompt sent now could answer it by accident."


#: How long a status Claude Code reports has to stand before it counts. See `_heed_reported_status`.
STATUS_SETTLES = timedelta(seconds=2)

#: What Claude Code does with nobody there: remind you of a finished turn, compact an idle session,
#: and write to its transcript about it.
_BY_ITSELF = frozenset(
    {
        EventKind.COMPLETED,
        EventKind.COMPACT_START,
        EventKind.COMPACT_END,
        EventKind.SESSION_END,
        EventKind.TITLE,
        EventKind.LIVE_TITLE,
        EventKind.RENAME,
        EventKind.PR_LINK,
        EventKind.PLAN,
        EventKind.USAGE,
    }
)


@dataclass(frozen=True, slots=True)
class VillageConfig:
    spool_dir: Path = DEFAULT_SPOOL
    db_path: Path = DEFAULT_DB
    poll_interval_s: float = 0.25
    #: How far back to look for sessions: all of them. Claude Code and opencode decide when one is too old.
    backfill_within: timedelta = timedelta(days=36500)
    #: The same for Cursor agents, which cannot be resumed from here, so only recent ones are of use.
    cursor_backfill_within: timedelta = timedelta(hours=12)
    #: How long a departed avatar lingers so the client can animate the exit.
    departure_grace: timedelta = timedelta(seconds=15)
    #: How often to re-read transcripts for titles, token counts and merge request links.
    enrich_interval: timedelta = timedelta(seconds=3)
    #: How much of the recent past the usage strip covers, and how finely it is sliced.
    usage_window: timedelta = timedelta(hours=3)
    usage_bucket: timedelta = timedelta(minutes=1)
    reducer: ReducerConfig = field(default_factory=ReducerConfig)
    reaper: ReaperConfig = field(default_factory=ReaperConfig)
    control: ControlConfig = field(default_factory=ControlConfig)
    titler: TitlerConfig = field(default_factory=TitlerConfig)
    enable_history: bool = True
    #: What to call each Claude account: `{"<organization uuid>": "work"}`.
    accounts_path: Path = DEFAULT_ACCOUNTS


def _read_account_names(path: Path) -> dict[str, str]:
    try:
        names = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as error:
        log.warning("ignoring %s: %s", path, error)
        return {}
    if not isinstance(names, dict):
        log.warning("ignoring %s: expected an object of account names", path)
        return {}
    return {str(owner): str(name) for owner, name in names.items()}


class Village:
    def __init__(self, config: VillageConfig | None = None, titler: Titler | None = None) -> None:
        self.config = config or VillageConfig()
        self.titler = titler or Titler(self.config.titler)
        self.world = World()
        self.spool = SpoolReader(self.config.spool_dir)
        self.store = HistoryStore(self.config.db_path) if self.config.enable_history else None
        self._known_states: dict[str, AgentState] = {}
        #: Sessions that were dismissed or ended, as they were if that is known. Only something new
        #: brings them back, but search still finds them.
        self._departed: dict[str, Agent | None] = {}
        #: Byte offset already consumed from each Claude transcript. Only ever moves forward.
        self._enrich_offsets: dict[Path, int] = {}
        #: Transcripts drawn as chat, keyed by session and stamped with the transcript's
        #: size and mtime so a growing file is re-read and a finished one is not.
        self._screens: dict[str, tuple[tuple, list[Line]]] = {}
        self._last_enrich: datetime | None = None
        #: The opencode terminals seen at the last poll, as session id to pid. See `_sync_terminals`.
        self._terminals: dict[str, int] = {}
        #: Sessions their terminal does not show any more, and the pid of that terminal. They close with it.
        self._behind: dict[str, int] = {}
        #: Up to when opencode's saved tokens are counted: for all sessions, and for those read in later.
        self._tokens_read: datetime | None = None
        self._tokens_read_for: dict[str, datetime] = {}
        #: The last name each session was given by `/rename` in Claude Code. See `_changed_names`.
        self._claude_names: dict[str, str] = {}
        #: Every session's custom title, kept after the agent itself is retired. See `_keep_custom_titles`.
        self._custom_titles: dict[str, str] = {}
        #: The account each session last ran under, and what you call your accounts.
        self._owners: dict[str, str] = {}
        self._account_names = _read_account_names(self.config.accounts_path)
        #: What the store has as unread, so only changes are written. See `_sync_unread`.
        self._unread: dict[str, tuple[AgentState, str | None]] = self.store.unread() if self.store else {}

    # -- lifecycle ---------------------------------------------------------------------

    def backfill(self) -> int:
        """Reconstruct sessions that predate the daemon.

        Hooks only fire going forward, so without this a daemon restart would empty the village
        even though a dozen agents are still running.
        """
        began = utcnow()
        events: list[VillageEvent] = []
        automated: list[VillageEvent] = []
        within = self.config.backfill_within

        # shortcut: reads every transcript in full before the daemon answers, about 7 s for 150 of
        # them. Move it to a thread that fills in the old ones if a restart takes too long.
        for path in recent_claude_transcripts(within):
            if is_automated(path):
                # Not kept, but what it spent counts. Read here so that enrichment does not start over.
                spent, self._enrich_offsets[path] = read_claude_enrichment(path, 0)
                automated.extend(spent)
                continue
            summary = summarise_claude(path)
            if summary and summary.session_id:
                enriched, offset = read_claude_enrichment(path, 0)
                if not any(event.kind is EventKind.SESSION_END for event in enriched):
                    events.extend(summary_to_events(summary))  # these say it is still around
                events.extend(self._changed_names(self._take_owners(enriched)))
                self._enrich_offsets[path] = offset

        for path in recent_cursor_transcripts(min(within, self.config.cursor_backfill_within)):
            summary = summarise_cursor(path)
            if summary and summary.session_id:
                events.extend(summary_to_events(summary))

        if saved := opencode.saved_sessions(began - within):
            self._tokens_read = began
            for summary in saved:
                events.extend(summary_to_events(summary))
            known = {summary.session_id for summary in saved}
            for event in opencode.spent(until=began):
                # Subagents are long gone, but what they spent counts.
                (events if event.session_id in known else automated).append(event)

        events.sort(key=lambda e: e.ts)
        for event in events:
            self.world = apply(self.world, event, self.config.reducer)
        # Hooks report the pid, but only with a session's next event. Until then it could not be typed at.
        for session_id, pid in running_sessions(self.config.control).items():
            if (agent := self.world.agents.get(session_id)) and not agent.pid:
                self.world = self.world.with_agent(replace(agent, pid=pid))
        for agent in list(self.world.agents.values()):
            if agent.closed and agent.state is not AgentState.GONE:
                self.world = self.world.with_agent(close(agent, agent.last_event_at, None))
        self._restore_custom_titles()
        self._restore_unread()
        self._take_reported_status()
        self._record_backfilled_usage([*events, *automated])
        # Every recent transcript became an agent above, those of dismissed sessions included.
        self._departed = dict.fromkeys(self.store.departed() if self.store else ())
        for session_id in self._departed:
            self._departed[session_id] = self.world.agents.get(session_id)
            self.world = self.world.without_agent(session_id)
        # That a terminal shows one of these is no news. It must not bring back what you dismissed there.
        known = self._departed.keys() | self.world.agents.keys()
        terminals = opencode_terminals(self.config.control)
        self._terminals = {session_id: pid for session_id, pid in terminals.items() if session_id in known}
        self._sync_states(record=False)
        log.info("backfilled %d agents from %d events", len(self.world.agents), len(events))
        return len(self.world.agents)

    def _restore_custom_titles(self) -> None:
        """Put back the names the user gave sessions before the restart.

        All of them, not only the sessions backfill found: one that was idle for longer than
        the backfill window gets its name back when it wakes up, via `_keep_custom_titles`.
        """
        if self.store is None:
            return
        self._custom_titles = self.store.custom_titles()
        for session_id, title in self._custom_titles.items():
            if agent := self.world.agents.get(session_id):
                self.world = self.world.with_agent(replace(agent, custom_title=title or None))

    def _restore_unread(self) -> None:
        """Mark what you had not read before the restart. Backfill only knows a session exists."""
        for session_id, (state, reason) in self._unread.items():
            if agent := self.world.agents.get(session_id):
                self.world = self.world.with_agent(replace(agent, state=state, waiting_reason=reason, unread=True))

    def _take_reported_status(self) -> None:
        """Pick up running sessions as they are. The hook that said so may have fired before the restart.

        One that waits stays silent until you answer it, and must not be typed at before that.
        """
        reported = reported_status(self.config.control)
        for session_id in running_sessions(self.config.control):
            status, since = reported.get(session_id, (None, None))
            state = {"waiting": AgentState.WAITING, "busy": AgentState.WORKING}.get(status)
            if state and (agent := self.world.agents.get(session_id)):
                self.world = self.world.with_agent(replace(agent, state=state, state_since=since, unread=False))

    def _sync_unread(self) -> None:
        """Write unread changes through to the store. Sessions not in the village keep their row."""
        for session_id, agent in self.world.agents.items():
            known = self._unread.get(session_id)
            if agent.unread and agent.state is not AgentState.GONE:
                # An unread agent that has gone to sleep is still remembered by how it finished.
                result = (agent.state, agent.waiting_reason if agent.state is AgentState.FAILED else None)
                if known == result or (known and agent.state is AgentState.SLEEPING):
                    continue
                self._unread[session_id] = result
            elif known:
                result = None
                del self._unread[session_id]
            else:
                continue
            if self.store:
                self.store.set_unread(session_id, result)

    def _keep_custom_titles(self, before: World) -> None:
        """Remember each session's custom title, and give it back to a session that returns.

        The reaper retires a session that has gone quiet, and its next hook event creates it
        afresh with no custom title. Claude Code's `custom-title` record cannot put it back
        either: `_changed_names` drops it as a repeat.
        """
        for session_id, agent in list(self.world.agents.items()):
            old = before.agents.get(session_id)
            if old is None and agent.custom_title is None:
                if title := self._custom_titles.get(session_id):
                    self.world = self.world.with_agent(replace(agent, custom_title=title))
            elif old is None or old.custom_title != agent.custom_title:
                self._custom_titles[session_id] = agent.custom_title or ""
                if agent.source is Source.OPENCODE and not agent.custom_title:
                    self._record_name(agent, "")  # it was renamed there, and the old name must not come back

    def _record_backfilled_usage(self, events: list[VillageEvent]) -> None:
        """Keep the usage strip's history across a restart, without doubling it.

        Backfill re-reads every transcript from byte zero, because that is the only way to
        rebuild an agent's running token total. Writing all of that to the log again would add
        a second copy of every bar on the strip, so only spend newer than what is already on
        disk is kept.

        A session that was quiet for longer than the gap and then resumed can lose a stretch
        this way. Worth it: a wrong total is harder to notice than a missing one.
        """
        if self.store is None:
            return
        watermark = self.store.latest_usage_ts()
        self.store.record_events(
            e for e in events if (e.tokens_in or e.tokens_out) and (watermark is None or e.ts > watermark)
        )

    # -- the loop ----------------------------------------------------------------------

    def poll_once(self, now: datetime | None = None) -> bool:
        """One iteration. Returns True when the world changed and subscribers need a frame."""
        now = now or utcnow()
        before = self.world

        events = [event for event in self.spool.drain() if not self._counted_already(event)]
        events.extend(self._fresh_enrichment(now))
        events.extend(self._live_titles(now))
        for event in events:
            if event.reason == REMOVED:
                self._remove(event.session_id)
                continue
            if self._still_away(event):
                continue
            if known := self._departed.pop(event.session_id, None):
                self.world = self.world.with_agent(known)
            self.world = apply(self.world, event, self.config.reducer)
            if event.kind is EventKind.SESSION_END and self._was_automated(event.session_id, event.source):
                self.world = self.world.without_agent(event.session_id)
        if events and self.store:
            self.store.record_events(events)
        self._keep_custom_titles(before)

        self._sync_terminals(now)
        self._heed_reported_status(now)
        self.world = tick(self.world, now, self.config.reducer)

        for session_id in dead_sessions(self.world, self.config.reaper):
            agent = self.world.agents[session_id]
            if self._was_automated(session_id, agent.source):
                self.world = self.world.without_agent(session_id)
            else:
                self.world = self.world.with_agent(close(agent, now, "process_exited"))
        for agent in list(self.world.agents.values()):
            asleep = agent.state is AgentState.SLEEPING and agent.source is Source.CLAUDE and not agent.is_subagent
            if asleep and process_gone(agent, self.config.reaper):
                self.world = self.world.with_agent(replace(agent, pid=None))

        self._sync_states()
        self._sync_unread()
        self._retire_departed(now)
        self.titler.start_due(self.world.agents.values(), now)
        return self.world is not before or bool(events)

    def _counted_already(self, event: VillageEvent) -> bool:
        """Whether a step's tokens came out of opencode's database too, as for one from before the restart."""
        if event.source is not Source.OPENCODE or event.kind is not EventKind.USAGE:
            return False
        read = self._tokens_read_for.get(event.session_id, self._tokens_read)
        return read is not None and event.ts <= read

    def _remove(self, session_id: str) -> None:
        """Forget a session that is not saved any more, and its subagents."""
        for gone in (session_id, *(child.session_id for child in self.world.children(session_id))):
            self.world = self.world.without_agent(gone)
            self._departed.pop(gone, None)
            self._known_states.pop(gone, None)
            self._screens.pop(gone, None)
            self._behind.pop(gone, None)
            self.titler.forget(gone)

    def _sync_terminals(self, now: datetime) -> None:
        """Give each opencode session the terminal that shows it, and take it from those no longer shown.

        A terminal shows one session at a time, and you can switch it to another. Its pid therefore says
        where a session can be typed at, not whether it runs: that happens in opencode's server.
        """
        terminals = opencode_terminals(self.config.control)
        for session_id in terminals.keys() - self._terminals.keys():
            agent = self._departed.get(session_id) or self.world.agents.get(session_id)
            if agent and agent.is_subagent:
                continue
            self._departed.pop(session_id, None)
            if agent is None:
                self._read_in(session_id, now)
            elif agent.state is AgentState.GONE or session_id not in self.world.agents:
                # You dismissed it, and now you opened it again.
                self.world = self.world.with_agent(replace(agent, state=AgentState.SLEEPING, waiting_reason=None))
        self._terminals = terminals

        for agent in list(self.world.agents.values()):
            if agent.source is not Source.OPENCODE or agent.is_subagent or agent.state is AgentState.GONE:
                continue
            pid = terminals.get(agent.session_id)
            if agent.pid and agent.pid != pid:
                self._behind[agent.session_id] = agent.pid
            if pid:
                self._behind.pop(agent.session_id, None)
                if agent.pid == pid:
                    continue
                awake = {"state": AgentState.DONE, "state_since": now} if agent.state is AgentState.SLEEPING else {}
                agent = replace(agent, pid=pid, **awake)
            elif last := self._behind.get(agent.session_id):
                exited = process_gone(replace(agent, pid=last), self.config.reaper)
                if exited:
                    del self._behind[agent.session_id]
                if exited and agent.state not in (*MID_TURN, AgentState.SLEEPING):
                    agent = close(agent, now, "terminal_closed")
                else:
                    agent = replace(agent, pid=None)  # it works on without one, or another tab is in front
            else:
                continue
            self.world = self.world.with_agent(agent)

    def _read_in(self, session_id: str, now: datetime) -> None:
        """Bring in a saved session the village has no events of, such as a fork or one that was archived."""
        for summary in opencode.saved_sessions(datetime.fromtimestamp(0, UTC), session_id):
            self._tokens_read_for[session_id] = now
            for event in (*summary_to_events(summary), *opencode.spent(now, session_id)):
                self.world = apply(self.world, event, self.config.reducer)

    def _was_automated(self, session_id: str, source: Source) -> bool:
        path = transcript_for(session_id, source)
        return path is not None and is_automated(path)

    def _heed_reported_status(self, now: datetime) -> None:
        """Notice what Claude's hooks do not tell: that you answered a question, or interrupted a turn.

        Without this an approved command shows as waiting until it is done, and an interrupted turn
        never ends. Claude Code writes both to its session file. opencode reports both, and writes the
        same file in case a report is lost, as when its server crashes. Only news from after the agent's own
        last change counts, and only once it has settled, since the hook for it may still be on its way.
        """
        busy = [a for a in self.world.agents.values() if a.source is not Source.CURSOR and a.state in MID_TURN]
        if not busy:
            return
        reported = reported_status(self.config.control)
        for agent in busy:
            status, since = reported.get(agent.parent_session_id or agent.session_id, (None, now))
            if since <= max(agent.state_since, agent.last_event_at) or (now - since) < STATUS_SETTLES:
                continue
            if status == "busy" and agent.state is AgentState.WAITING:
                agent = replace(agent, state=AgentState.WORKING, state_since=since, waiting_reason=None, questions=())
            elif status == "idle" and not agent.is_subagent:
                over = {"open_tools": (), "current_tool": None, "questions": ()}
                agent = replace(agent, state=AgentState.DONE, state_since=since, **over)
            else:
                continue
            self.world = self.world.with_agent(agent)

    def _live_titles(self, now: datetime) -> list[VillageEvent]:
        """Titles the model has finished writing since the last poll, as events."""
        out = []
        for session_id, title in self.titler.collect(now):
            agent = self.world.agents.get(session_id)
            if agent is not None:
                out.append(
                    VillageEvent(
                        source=agent.source, session_id=session_id, kind=EventKind.LIVE_TITLE, ts=now, title=title
                    )
                )
        return out

    def _fresh_enrichment(self, now: datetime) -> list[VillageEvent]:
        """Keep reading transcripts after the daemon has started.

        Hooks carry state, but titles, token counts and merge request links only exist in the
        transcript. Reading those once at backfill meant an MR opened while the village was
        running never appeared - you had to restart the daemon to see it.

        Only the appended bytes are parsed, and only every `enrich_interval`: a directory full
        of transcripts is not worth re-reading at the poll rate.
        """
        interval = self.config.enrich_interval
        # The same window decides which transcripts are worth looking at. Without one there is
        # nothing to look at, which is what `backfill_within=None` asks for.
        if self.config.backfill_within is None:
            return []
        if self._last_enrich is not None and (now - self._last_enrich) < interval:
            return []
        self._last_enrich = now

        out: list[VillageEvent] = []
        paths = recent_claude_transcripts(self.config.backfill_within)
        for path in self._enrich_offsets.keys() - set(paths):
            if not path.exists():  # Claude Code cleaned it up, so there is nothing left to resume
                del self._enrich_offsets[path]
                self._departed.pop(path.stem, None)
                if (agent := self.world.agents.get(path.stem)) and agent.closed:
                    self.world = self.world.without_agent(path.stem)
        for path in paths:
            offset = self._enrich_offsets.get(path, 0)
            events, new_offset = read_claude_enrichment(path, offset, fallback_ts=now)
            self._enrich_offsets[path] = new_offset
            out.extend(self._changed_names(self._take_owners(events)))
        return out

    def _take_owners(self, events: list[VillageEvent]) -> list[VillageEvent]:
        """Note who owns each session and drop those events: transcripts repeat them constantly."""
        self._owners.update({e.session_id: e.text or "" for e in events if e.kind is EventKind.OWNER})
        return [e for e in events if e.kind is not EventKind.OWNER]

    def _account(self, agent: Agent) -> str | None:
        """The account it runs under, by your name for it. An unnamed one shows the start of its id."""
        owner = self._owners.get(agent.parent_session_id or agent.session_id)
        return self._account_names.get(owner, owner[:6]) if owner else None

    def _changed_names(self, events: list[VillageEvent]) -> list[VillageEvent]:
        """Drop renames that only repeat the name Claude Code already gave.

        Claude Code writes its `custom-title` record again every so often, not only on `/rename`.
        Each copy would undo a rename made from the UI since, so only a new name gets through.
        """
        out = []
        for event in events:
            if event.kind is EventKind.RENAME:
                if self._claude_names.get(event.session_id) == event.text:
                    continue
                self._claude_names[event.session_id] = event.text or ""
            out.append(event)
        return out

    def _still_away(self, event: VillageEvent) -> bool:
        """Whether a session that was dismissed, or ended, stays away despite this event."""
        agent = self.world.agents.get(event.session_id)
        away = agent.state is AgentState.GONE if agent else event.session_id in self._departed
        by_itself = event.kind in _BY_ITSELF or (event.kind is EventKind.SESSION_RESUME and event.reason == "compact")
        return away and by_itself

    def _retire_departed(self, now: datetime) -> None:
        """Drop GONE agents, but only after a grace period.

        The frontend needs to see the GONE state at least once to animate the avatar walking out
        of the front door, rather than having it blink out of existence.
        """
        for session_id, agent in list(self.world.agents.items()):
            if agent.state is AgentState.GONE and (now - agent.state_since) > self.config.departure_grace:
                self.world = self.world.without_agent(session_id)
                self._departed[session_id] = agent
                self._known_states.pop(session_id, None)
                self._screens.pop(session_id, None)
                self.titler.forget(session_id)

    def _sync_states(self, record: bool = True) -> None:
        for session_id, agent in self.world.agents.items():
            previous = self._known_states.get(session_id)
            if previous is not agent.state:
                if record and self.store:
                    self.store.record_transition(agent, previous)
                self._known_states[session_id] = agent.state

    # -- views -------------------------------------------------------------------------

    def snapshot(self, now: datetime | None = None) -> dict:
        now = now or utcnow()
        payload = self.world.to_dict(now)
        for entry in payload["agents"]:
            entry["appearance"] = appearance(entry["sessionId"], entry["model"])
            entry["account"] = self._account(self.world.agents[entry["sessionId"]])
        payload["groups"] = self.groups()
        payload["counts"] = self.counts()
        if self.store:
            payload["stats"] = self.store.daily_stats()
        return payload

    def groups(self) -> list[dict]:
        """The groups in order, each with its title, colour and head count. Subagents are not counted."""
        sizes = Counter(
            g
            for a, g in self.world.listed()
            if a.parent_session_id not in self.world.agents and a.state is not AgentState.GONE
        )
        return [
            {"id": str(g), "label": label, "colourOf": str(state), "count": sizes[g]}
            for g, (label, state) in ((g, GROUP_STYLE[g]) for g in Group)
        ]

    def sessions(self) -> list[dict]:
        """Every session there is, for searching: the ones on show, then the dismissed, last active first."""
        away = sorted((a for a in self._departed.values() if a and a.is_conversation), key=lambda a: a.last_event_at)
        found = [a for a, _ in self.world.listed() if not a.is_subagent and a.state is not AgentState.GONE]
        return [
            {
                "sessionId": a.session_id,
                "name": a.display_name(),
                "account": self._account(a),
                "repo": a.repo,
                "state": "dismissed" if a.state is AgentState.GONE or a.session_id in self._departed else str(a.state),
                "lastEventAt": a.last_event_at.isoformat(),
            }
            for a in (*found, *reversed(away))
        ]

    def counts(self) -> dict[str, int]:
        counts = {str(state): 0 for state in AgentState}
        for agent in self.world.agents.values():
            counts[str(agent.state)] += 1
        counts["total"] = len(self.world.agents)
        counts.update({str(s): sum(a.source is s for a in self.world.agents.values()) for s in Source})
        return counts

    def usage(self, now: datetime | None = None) -> dict:
        """Token spend over time for the bottom strip, with names on the busiest session."""
        if self.store is None:
            return {"bucketS": 0, "buckets": []}
        series = self.store.usage_series(
            window=self.config.usage_window,
            bucket=self.config.usage_bucket,
            now=now,
        )
        for bucket in series["buckets"]:
            top = bucket["top"]
            if top is None:
                continue
            # Named from the live world where possible: the agent may have been renamed since
            # the tokens were spent, and a stale name on a clickable bar is a trap.
            agent = self.world.agents.get(top["sessionId"])
            top["name"] = agent.display_name() if agent else top["sessionId"][:8]
        return series

    def detail(self, session_id: str, screen: bool = True) -> dict | None:
        """Everything about one agent. Leave out `screen`, by far the slowest part, when you read its pane yourself."""
        agent = self.world.agents.get(session_id) or self._departed.get(session_id)
        if agent and session_id not in self.world.agents and process_gone(agent, self.config.reaper):
            agent = replace(agent, pid=None)  # closed since it was dismissed
        if agent is None:
            return None
        data = agent.to_dict()
        data["appearance"] = appearance(agent.session_id, agent.model)
        data["account"] = self._account(agent)
        path = transcript_for(session_id, agent.source) if agent.closed else None
        data["resumeFolder"] = (original_folder(path) if path else None) or agent.cwd
        flag = RESUME_FLAG.get(agent.source)
        data["resumeCommand"] = f"{agent.source} {flag} {agent.session_id}" if flag else None
        # Shipped with the detail so the drawer can grey the Stop button out and say why,
        # instead of offering an action that is going to be refused.
        blocked = why_not_stoppable(agent, self.config.control, running=self._turns(agent))
        data["canStop"] = blocked is None
        data["stopBlockedReason"] = blocked
        no_prompt = self._why_not_promptable(agent)
        data["canPrompt"] = no_prompt is None
        data["promptBlockedReason"] = no_prompt
        if screen:
            data["screen"] = self._screen(agent)
        if self.store:
            data["timeline"] = self.store.session_timeline(session_id)
        return data

    def _screen(self, agent: Agent) -> dict:
        """What the agent's terminal shows: its tmux pane when it has one, else its transcript.

        The pane is exactly what the agent printed. The transcript is drawn in the same
        layout, and cached: it runs to megabytes, too much to redo every time a drawer is
        reopened. Keyed on what changes with every message, so a live session re-reads as it grows.
        """
        pane = capture_pane(agent, self.config.control)
        if pane is not None:
            return {"source": "tmux", "lines": parse_ansi(pane)}
        return {"source": "transcript", "lines": self._transcript_screen(agent)}

    def _transcript_screen(self, agent: Agent) -> list[Line]:
        if agent.source is Source.OPENCODE:
            stamp = opencode.last_change(agent.session_id)
        else:
            path = transcript_for(agent.session_id, agent.source)
            try:
                stamp = (path.stat().st_size, path.stat().st_mtime) if path else None
            except OSError:
                return []
        if stamp is None:
            return []
        cached = self._screens.get(agent.session_id)
        if cached and cached[0] == stamp:
            return cached[1]

        if agent.source is Source.OPENCODE:
            lines = opencode.session_screen(agent.session_id)
        else:
            lines = session_screen(agent.session_id, agent.source)
        self._screens[agent.session_id] = (stamp, lines)
        return lines

    # -- control -----------------------------------------------------------------------

    def _turns(self, agent: Agent) -> list[str]:
        """The opencode sessions to interrupt when this agent is stopped, in that order.

        A subagent that ends wakes the session that started it, so that one comes last, busy or not.
        """
        if agent.source is not Source.OPENCODE:
            return []
        busy = [a.session_id for a in self.world.children(agent.session_id) if a.state in MID_TURN]
        return [*busy, agent.session_id] if busy or agent.state in MID_TURN else []

    def stop_agent(self, session_id: str, now: datetime | None = None) -> int | None:
        """Signal an agent's process. Raises `Refused` with a human-readable reason."""
        agent = self.world.agents.get(session_id)
        if agent is None:
            raise Refused("No such agent.", status=404)
        pid = stop(agent, self.config.control, running=self._turns(agent))
        # Do not pre-empt the state here. The agent's own SessionEnd hook, or failing that the
        # reaper, decides when it is actually gone - and if the signal did not take, the avatar
        # should stay put rather than lie about it.
        log.info("sent stop signal to %s (pid %s)", session_id, pid)
        return pid

    def _why_not_promptable(self, agent: Agent) -> str | None:
        reason = why_not_promptable(agent, self.config.control)
        return reason or (ANSWER_IT_THERE if self._is_waiting(agent) else None)

    def _is_waiting(self, agent: Agent) -> bool:
        """Also as its own terminal says: after a restart only that knows how many questions are open."""
        status, _ = reported_status(self.config.control).get(agent.session_id, (None, None))
        return status == "waiting" or self.world.is_waiting(agent)

    def prompt_agent(self, session_id: str, text: str) -> str:
        """Type a prompt into an agent's terminal. Returns the tmux pane it went to."""
        agent = self.world.agents.get(session_id)
        if agent is None:
            raise Refused("No such agent.", status=404)
        if self._is_waiting(agent):
            raise Refused(ANSWER_IT_THERE)
        pane = send_prompt(agent, text, self.config.control)
        # Deliberately no state change here. The agent's own hooks report that it started
        # working, the same as if you had typed it - and if it was busy, it has queued
        # the prompt and nothing should happen until it gets to it.
        log.info("sent a prompt to %s (pane %s)", session_id, pane)
        return pane

    def mark_read(self, session_id: str) -> None:
        """You have opened this agent, so its result is no longer news in any view."""
        agent = self.world.agents.get(session_id)
        if agent is None:
            raise Refused("No such agent.", status=404)
        self.world = self.world.with_agent(replace(agent, unread=False))
        self._sync_unread()

    def dismiss_agent(self, session_id: str, now: datetime | None = None) -> None:
        """Retire an avatar without touching the agent behind it."""
        agent = self.world.agents.get(session_id)
        if agent is None:
            raise Refused("No such agent.", status=404)
        self.world = self.world.with_agent(
            replace(agent, state=AgentState.GONE, state_since=now or utcnow(), waiting_reason="dismissed")
        )
        self._sync_states()

    def rename_agent(self, session_id: str, title: str, now: datetime | None = None) -> None:
        """Give an agent a name of your own. An empty title goes back to the generated one."""
        agent = self.world.agents.get(session_id)
        if agent is None:
            raise Refused("No such agent.", status=404)
        title = " ".join(title.split())
        if len(title) > MAX_CUSTOM_TITLE:
            raise Refused(f"Keep the name under {MAX_CUSTOM_TITLE} characters.", status=400)
        self.world = self.world.with_agent(replace(agent, custom_title=title or None))
        self._custom_titles[session_id] = title
        self._record_name(agent, title, now)

    def _record_name(self, agent: Agent, title: str, now: datetime | None = None) -> None:
        if self.store:
            self.store.record_events(
                [
                    VillageEvent(
                        source=agent.source,
                        session_id=agent.session_id,
                        kind=EventKind.RENAME,
                        ts=now or utcnow(),
                        text=title,
                    )
                ]
            )
