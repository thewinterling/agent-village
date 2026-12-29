"""The daemon loop, driven synchronously - no event loop, no sockets."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_village import daemon
from agent_village.control import ControlConfig, Refused
from agent_village.daemon import Village, VillageConfig
from agent_village.models import AgentState, EventKind, Source, VillageEvent
from agent_village.reaper import ReaperConfig, dead_sessions
from agent_village.reducer import ReducerConfig
from agent_village.spool import SpoolReader
from agent_village.transcript import read_claude_enrichment
from conftest import at, claude_line, cursor_line

EMIT = Path(__file__).resolve().parents[1] / "hooks" / "village-emit.sh"


@pytest.fixture
def fake_proc(tmp_path) -> Path:
    """A /proc containing exactly the pids the fixtures emit, and nothing else.

    Pointing the reaper at the real /proc would make these tests depend on whether the host
    happens to have a process at pid 4242 right now. It usually does not, but pids get recycled,
    so the suite would pass or fail according to the machine's mood.
    """
    proc = tmp_path / "proc"
    for pid in (4242, 11201):
        (proc / str(pid)).mkdir(parents=True)
    return proc


@pytest.fixture
def village(tmp_path, fake_proc) -> Village:
    return Village(
        VillageConfig(
            spool_dir=tmp_path / "spool",
            db_path=tmp_path / "history.sqlite3",
            backfill_within=timedelta(0),
            reaper=ReaperConfig(proc_root=fake_proc),
        )
    )


def drop(spool: Path, line: str) -> None:
    """Write a spool file the way the hook script does, with a sortable name."""
    spool.mkdir(parents=True, exist_ok=True)
    seq = len(list(spool.glob("*.json")))
    (spool / f"{1760000000 + seq:010d}.000000-{seq}.json").write_text(line)


class TestSpoolReader:
    def test_events_arrive_in_timestamp_order(self, tmp_path):
        spool = tmp_path / "spool"
        reader = SpoolReader(spool)
        drop(spool, claude_line("UserPromptSubmit", at(0), prompt="first"))
        drop(spool, claude_line("Stop", at(1)))
        kinds = [e.kind.value for e in reader.drain()]
        assert kinds == ["prompt_submit", "turn_end"]

    def test_files_are_consumed_exactly_once(self, tmp_path):
        spool = tmp_path / "spool"
        reader = SpoolReader(spool)
        drop(spool, claude_line("Stop", at(0)))
        assert len(reader.drain()) == 1
        assert reader.drain() == []
        assert list(spool.glob("*.json")) == []

    def test_a_corrupt_file_does_not_block_the_rest(self, tmp_path):
        spool = tmp_path / "spool"
        reader = SpoolReader(spool)
        drop(spool, "{ truncated")
        drop(spool, claude_line("Stop", at(1)))
        assert len(reader.drain()) == 1

    def test_a_huge_backlog_is_trimmed_rather_than_replayed(self, tmp_path):
        """A daemon that was down for days should not resurrect a week of dead sessions."""
        spool = tmp_path / "spool"
        reader = SpoolReader(spool, max_batch=10)
        for _ in range(25):
            drop(spool, claude_line("Stop", at(0)))
        assert len(reader.drain()) == 10
        assert reader.dropped == 15


class TestPollLoop:
    def test_spooled_events_become_agents(self, village):
        drop(village.config.spool_dir, claude_line("UserPromptSubmit", at(0), prompt="go"))
        assert village.poll_once(at(1)) is True
        assert village.world.agents["sess-claude"].state is AgentState.THINKING

    def test_poll_is_quiet_when_nothing_happens(self, village):
        village.poll_once(at(0))
        assert village.poll_once(at(1)) is False

    def test_time_passing_alone_moves_an_agent_to_the_bench(self, village):
        drop(village.config.spool_dir, cursor_line("beforeSubmitPrompt", at(0), prompt="go"))
        village.poll_once(at(1))
        village.poll_once(at(500))
        agent = village.world.agents["conv-cursor"]
        assert agent.state is AgentState.WAITING
        assert agent.waiting_inferred is True

    def test_history_records_every_transition(self, village):
        drop(village.config.spool_dir, claude_line("UserPromptSubmit", at(0), prompt="go"))
        drop(village.config.spool_dir, claude_line("Stop", at(1)))
        village.poll_once(at(2))
        states = [t["to_state"] for t in village.store.recent_transitions()]
        assert "done" in states

    def test_departed_agents_linger_then_leave(self, village):
        """The client needs one frame showing GONE so it can animate the exit."""
        drop(village.config.spool_dir, claude_line("SessionStart", at(0)))
        drop(village.config.spool_dir, claude_line("SessionEnd", at(1), reason="logout"))
        village.poll_once(at(2))
        assert village.world.agents["sess-claude"].state is AgentState.GONE
        village.poll_once(at(120))
        assert "sess-claude" not in village.world.agents


class TestReaper:
    def test_a_claude_agent_whose_process_vanished_goes_to_sleep(self, village, tmp_path):
        empty = tmp_path / "empty-proc"
        empty.mkdir()
        # VillageConfig is frozen, so swap in a /proc with nothing in it.
        village.config = replace(village.config, reaper=ReaperConfig(proc_root=empty))
        drop(village.config.spool_dir, claude_line("UserPromptSubmit", at(0), pid=999999, prompt="go"))
        village.poll_once(at(1))
        agent = village.world.agents["sess-claude"]
        assert (agent.state, agent.closed) == (AgentState.SLEEPING, True)

    def test_a_live_process_is_left_alone(self, village):
        # The village fixture's fake /proc contains 4242, the pid claude_line reports.
        drop(village.config.spool_dir, claude_line("UserPromptSubmit", at(0), pid=4242, prompt="go"))
        village.poll_once(at(1))
        assert village.world.agents["sess-claude"].state is AgentState.THINKING

    def test_a_sleeping_agent_is_left_in_its_bed(self):
        """An agent only reaches the hotel after an hour of silence, by which point its
        terminal has usually been closed. Reaping on that would empty the hotel as fast as it
        filled, and the point of the hotel is to still have the day's work on the map."""
        from agent_village.adapters import parse_spool_line
        from agent_village.models import World
        from agent_village.reducer import apply, tick

        world = World()
        for e in parse_spool_line(claude_line("Stop", at(0), pid=999999)):
            world = apply(world, e)
        world = tick(world, at(7200))

        assert world.agents["sess-claude"].state is AgentState.SLEEPING
        assert dead_sessions(world, ReaperConfig(proc_root=Path("/nonexistent"))) == []

    def test_cursor_agents_are_never_reaped_on_pid(self):
        """The Cursor pid is the shared editor process, so it says nothing about one chat."""
        from agent_village.adapters import parse_spool_line
        from agent_village.models import World
        from agent_village.reducer import apply

        world = World()
        for e in parse_spool_line(cursor_line("afterAgentResponse", at(0), pid=999999, text="hi")):
            world = apply(world, e)
        assert world.agents["conv-cursor"].source is Source.CURSOR
        assert dead_sessions(world, ReaperConfig(proc_root=Path("/nonexistent"))) == []


class TestSnapshot:
    def test_snapshot_carries_a_stable_appearance(self, village):
        drop(village.config.spool_dir, claude_line("UserPromptSubmit", at(0), prompt="go"))
        village.poll_once(at(1))
        first = village.snapshot()["agents"][0]["appearance"]
        second = village.snapshot()["agents"][0]["appearance"]
        assert first == second
        assert first["body"].startswith("#")

    def test_snapshot_is_json_serialisable(self, village):
        drop(village.config.spool_dir, claude_line("PreToolUse", at(0), tool_name="Bash", tool_use_id="t"))
        village.poll_once(at(1))
        assert json.loads(json.dumps(village.snapshot()))["counts"]["working"] == 1

    def test_detail_offers_a_resume_command_for_claude(self, village):
        drop(village.config.spool_dir, claude_line("Stop", at(0)))
        village.poll_once(at(1))
        detail = village.detail("sess-claude")
        assert detail["resumeCommand"] == "claude --resume sess-claude"
        assert isinstance(detail["timeline"], list)

    def test_detail_is_none_for_an_unknown_agent(self, village):
        assert village.detail("nope") is None


class TestEndToEnd:
    def test_the_real_hook_script_feeds_the_real_daemon(self, village):
        """No fixtures: run the shell hook, then poll the daemon that consumes what it wrote.

        The real script records a real pid, so this is the one case that wants the real /proc.
        """
        village.config = replace(village.config, reaper=ReaperConfig())
        for event, payload in [
            ("SessionStart", {"session_id": "e2e", "cwd": "/w/repo", "source": "startup"}),
            ("UserPromptSubmit", {"session_id": "e2e", "cwd": "/w/repo", "prompt": "ship it"}),
            (
                "PreToolUse",
                {
                    "session_id": "e2e",
                    "cwd": "/w/repo",
                    "tool_name": "Bash",
                    "tool_use_id": "t1",
                    "tool_input": {"command": "pytest"},
                },
            ),
        ]:
            subprocess.run(
                ["bash", str(EMIT), "claude", event],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env={"HOME": "/tmp", "AGENT_VILLAGE_SPOOL": str(village.config.spool_dir)},
                check=True,
            )

        village.poll_once()
        agent = village.world.agents["e2e"]
        assert agent.state is AgentState.WORKING
        assert agent.repo == "repo"
        assert agent.last_prompt == "ship it"
        assert agent.current_tool == "Bash"
        assert agent.open_tools[0].detail == "pytest"


class TestUnread:
    """A result stays unread until you open it, wherever you open it."""

    def finished(self, village: Village, line: str) -> None:
        drop(village.config.spool_dir, line)
        village.poll_once(at(1))

    def restarted(self, village: Village) -> Village:
        """A new daemon on the same database, knowing only that the session exists."""
        again = Village(village.config)
        again.world = again.world.with_agent(
            replace(village.world.agents["sess-claude"], state=AgentState.DONE, waiting_reason=None, unread=False)
        )
        again._restore_unread()
        return again

    def test_opening_an_agent_marks_it_read(self, village):
        self.finished(village, claude_line("Stop", at(0)))
        assert village.snapshot()["agents"][0]["unread"] is True
        village.mark_read("sess-claude")
        assert village.snapshot()["agents"][0]["unread"] is False

    def test_the_late_idle_notification_does_not_make_it_unread_again(self, village):
        self.finished(village, claude_line("Stop", at(0)))
        village.mark_read("sess-claude")
        self.finished(village, claude_line("Notification", at(60), notification_type="idle_prompt"))
        assert village.world.agents["sess-claude"].unread is False

    def test_unread_survives_a_restart_and_a_failure_keeps_its_reason(self, village):
        self.finished(village, claude_line("StopFailure", at(0), error="rate limit"))
        agent = self.restarted(village).world.agents["sess-claude"]
        assert (agent.state, agent.unread, agent.why()) == (AgentState.FAILED, True, "rate limit")

    def test_read_survives_a_restart(self, village):
        self.finished(village, claude_line("Stop", at(0)))
        village.mark_read("sess-claude")
        assert self.restarted(village).world.agents["sess-claude"].unread is False


def conversation(folder: Path, sid: str, **first) -> Path:
    """A saved transcript, where Claude Code would keep it."""
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sid}.jsonl"
    record = {"type": "user", "sessionId": sid, "timestamp": at(0).isoformat(), "message": {"content": f"do {sid}"}}
    path.write_text(json.dumps({**record, "cwd": "/work/shop", "entrypoint": "cli", **first}) + "\n")
    return path


class TestKeptSessions:
    """A Claude session is there for as long as Claude Code keeps its transcript."""

    @pytest.fixture
    def projects(self, tmp_path, monkeypatch) -> Path:
        monkeypatch.setattr("agent_village.transcript.CLAUDE_PROJECTS", tmp_path / "projects")
        return tmp_path / "projects" / "-work-shop"

    @pytest.fixture
    def config(self, tmp_path, fake_proc) -> VillageConfig:
        return VillageConfig(
            spool_dir=tmp_path / "spool",
            db_path=tmp_path / "history.sqlite3",
            reaper=ReaperConfig(proc_root=fake_proc),
            control=ControlConfig(sessions_dir=tmp_path / "sessions"),
        )

    def started(self, config: VillageConfig) -> Village:
        village = Village(config)
        village.backfill()
        return village

    def test_old_ones_are_asleep_and_automated_runs_are_not_there(self, projects, config):
        os.utime(conversation(projects, "ancient"), (0, 0))
        conversation(projects, "script", entrypoint="sdk-cli")
        village = self.started(config)
        assert {sid: a.state for sid, a in village.world.agents.items()} == {"ancient": AgentState.SLEEPING}

    def test_the_tokens_of_an_automated_run_are_counted_once(self, projects, config):
        usage = {"input_tokens": 1000, "output_tokens": 100}
        reply = {"type": "assistant", "sessionId": "script", "timestamp": at(5).isoformat()}
        reply["message"] = {"id": "m1", "model": "claude-opus-5-6", "content": [], "usage": usage}
        with conversation(projects, "script", entrypoint="sdk-cli").open("a") as transcript:
            transcript.write(json.dumps(reply) + "\n")

        for start in (1, 2, 3):
            village = self.started(config)
            village.poll_once(at(start * 60))
            assert sum(b["in"] for b in village.usage(at(start * 60))["buckets"]) == 1000, f"after start {start}"
            village.store.close()

    def test_it_was_last_active_when_somebody_last_said_something(self, projects, config):
        conversation(projects, "s1")  # written just now, about something said long ago
        assert self.started(config).world.agents["s1"].last_event_at == at(0)

    def test_it_is_resumed_where_it_was_started_not_where_it_went(self, projects, config):
        path = conversation(projects, "s1")
        with path.open("a") as handle:
            handle.write(json.dumps({"type": "user", "cwd": "/work/shop/api", "message": {"content": "more"}}) + "\n")
        detail = self.started(config).detail("s1")
        assert (detail["closed"], detail["cwd"], detail["resumeFolder"]) == (True, "/work/shop/api", "/work/shop")

    def test_its_details_come_without_the_screen_when_asked(self, projects, config):
        conversation(projects, "s1")
        village = self.started(config)
        assert village.detail("s1")["screen"]["lines"]
        assert "screen" not in village.detail("s1", screen=False)

    def test_one_that_claude_code_cleaned_up_is_gone(self, projects, config):
        path = conversation(projects, "s1")
        village = self.started(config)
        path.unlink()
        village.poll_once(at(10))
        assert village.sessions() == []

    def test_nor_when_it_is_killed(self, projects, config):
        village = self.started(config)
        conversation(projects, "script", entrypoint="sdk-cli")
        drop(config.spool_dir, claude_line("UserPromptSubmit", at(0), session_id="script", prompt="go", pid=999999))
        village.poll_once(at(1))
        assert "script" not in village.world.agents

    def test_an_automated_run_does_not_go_to_sleep_when_it_ends(self, projects, config):
        village = self.started(config)
        conversation(projects, "script", entrypoint="sdk-cli")
        drop(config.spool_dir, claude_line("UserPromptSubmit", at(0), session_id="script", prompt="go"))
        drop(config.spool_dir, claude_line("SessionEnd", at(1), session_id="script", reason="other"))
        village.poll_once(at(2))
        assert "script" not in village.world.agents

    def test_a_dismissed_one_is_still_found_after_a_restart_and_comes_back_whole(self, projects, config):
        conversation(projects, "s1")
        village = self.started(config)
        village.dismiss_agent("s1", now=at(0))
        village.poll_once(at(60))

        village = self.started(config)
        assert village.snapshot()["agents"] == []
        assert [(s["sessionId"], s["state"]) for s in village.sessions()] == [("s1", "dismissed")]
        assert village.detail("s1")["closed"] is True

        drop(config.spool_dir, claude_line("SessionStart", at(70), session_id="s1", source="resume"))
        village.poll_once(at(71))
        assert village.world.agents["s1"].last_prompt == "do s1"

    def test_one_closed_before_closed_sessions_were_kept_comes_back(self, projects, config):
        conversation(projects, "s1")
        village = self.started(config)
        village.store._conn.execute("INSERT INTO transitions (ts, session_id, to_state) VALUES ('t', 's1', 'gone')")
        assert "s1" in self.started(config).world.agents


class TestReportedStatus:
    """What Claude Code writes about itself covers what its hooks leave out."""

    @pytest.fixture
    def report(self, village, tmp_path, fake_proc):
        sessions = tmp_path / "sessions"
        sessions.mkdir()
        village.config = replace(village.config, control=ControlConfig(sessions_dir=sessions))

        def write(status: str, seconds: float) -> None:
            record = {"pid": 4242, "sessionId": "sess-claude", "status": status}
            record["statusUpdatedAt"] = int(at(seconds).timestamp() * 1000)
            (sessions / "4242.json").write_text(json.dumps(record))

        return write

    def state(self, village, line: str, seconds: float) -> AgentState:
        drop(village.config.spool_dir, line)
        village.poll_once(at(seconds))
        return village.world.agents["sess-claude"].state

    def test_an_approved_command_no_longer_waits_while_it_runs(self, village, report):
        ask = claude_line("PermissionRequest", at(10), tool_name="Bash")
        report("busy", 5)
        assert self.state(village, ask, 13) is AgentState.WAITING, "that was before it asked"
        report("busy", 20)
        village.poll_once(at(23))
        assert village.world.agents["sess-claude"].state is AgentState.WORKING

    def test_an_interrupted_turn_is_over_and_nothing_new_to_read(self, village, report):
        report("idle", 20)
        go = claude_line("UserPromptSubmit", at(10), prompt="go")
        assert self.state(village, go, 21) is AgentState.THINKING, "its own hook may still be on its way"
        village.poll_once(at(23))
        agent = village.world.agents["sess-claude"]
        assert (agent.state, agent.unread) == (AgentState.DONE, False)


class TestAccounts:
    """Which Claude login a session runs under, by the name you gave that login."""

    def owned(self, village: Village, tmp_path: Path, *owners: str) -> Village:
        transcript = tmp_path / "sess-claude.jsonl"
        lines = [
            json.dumps({"type": "session-owner", "organizationUuid": o, "sessionId": "sess-claude"}) for o in owners
        ]
        transcript.write_text("\n".join(lines) + "\n")
        events, _ = read_claude_enrichment(transcript, 0, fallback_ts=at(0))
        assert village._take_owners(events) == [], "ownership is not something that happened to the agent"
        drop(village.config.spool_dir, claude_line("UserPromptSubmit", at(0), prompt="go"))
        village.poll_once(at(1))
        return village

    def named(self, village: Village, tmp_path: Path, text: str) -> Village:
        path = tmp_path / "accounts.json"
        path.write_text(text)
        return Village(replace(village.config, accounts_path=path))

    def test_a_session_carries_the_name_of_the_account_it_last_ran_under(self, village, tmp_path):
        village = self.named(village, tmp_path, '{"org-1": "work", "org-2": "private"}')
        self.owned(village, tmp_path, "org-1", "org-2")
        assert village.snapshot()["agents"][0]["account"] == "private"
        assert village.detail("sess-claude")["account"] == "private"

    def test_an_account_without_a_name_is_still_told_apart(self, village, tmp_path):
        village = self.named(village, tmp_path, "{}")
        assert self.owned(village, tmp_path, "abcdef-123").snapshot()["agents"][0]["account"] == "abcdef"

    @pytest.mark.parametrize("text", ["not json", "[]"])
    def test_a_broken_names_file_does_not_stop_the_daemon(self, village, tmp_path, text):
        assert self.named(village, tmp_path, text)._account_names == {}


class TestPromptSafety:
    """Typing `1` at a permission prompt approves it."""

    def test_a_waiting_agent_is_not_typed_at(self, village):
        drop(village.config.spool_dir, claude_line("PermissionRequest", at(0), tool_name="Bash"))
        village.poll_once(at(1))
        with pytest.raises(Refused, match="waiting for an answer"):
            village.prompt_agent("sess-claude", "1")
        assert village.detail("sess-claude")["canPrompt"] is False

    def test_nor_is_a_parent_whose_subagent_is_asking(self, village):
        drop(village.config.spool_dir, claude_line("UserPromptSubmit", at(0), prompt="go"))
        ask = claude_line("PermissionRequest", at(1), tool_name="Bash", agent_id="ag1", agent_type="explore")
        drop(village.config.spool_dir, ask)
        village.poll_once(at(2))
        with pytest.raises(Refused, match="waiting for an answer"):
            village.prompt_agent("sess-claude", "1")


def test_history_from_before_the_rename_reads_as_failed(village):
    village.store._conn.execute(
        "INSERT INTO transitions (ts, session_id, from_state, to_state) VALUES ('t', 's', 'working', 'blocked')"
    )
    assert village.store.recent_transitions()[0]["to_state"] == "failed"


class TestConfigurability:
    def test_thresholds_are_tunable_without_touching_the_reducer(self, tmp_path, fake_proc):
        village = Village(
            VillageConfig(
                spool_dir=tmp_path / "spool",
                enable_history=False,
                reducer=ReducerConfig(cursor_silence_waiting_s=5),
                reaper=ReaperConfig(proc_root=fake_proc),
            )
        )
        drop(village.config.spool_dir, cursor_line("afterShellExecution", at(0), command="pytest"))
        village.poll_once(at(1))
        assert village.world.agents["conv-cursor"].state is AgentState.WORKING
        village.poll_once(at(10))
        assert village.world.agents["conv-cursor"].state is AgentState.WAITING

    def test_history_can_be_disabled(self, tmp_path):
        village = Village(VillageConfig(spool_dir=tmp_path / "spool", enable_history=False))
        drop(village.config.spool_dir, claude_line("Stop", at(0)))
        village.poll_once(at(1))
        assert village.store is None
        assert "stats" not in village.snapshot()


class TestRestart:
    @pytest.mark.parametrize(
        ("status", "state", "group"),
        [
            ("waiting", AgentState.WAITING, "needs_you"),
            ("busy", AgentState.WORKING, "working"),
            ("idle", AgentState.DONE, "needs_you"),
        ],
    )
    def test_a_running_session_is_picked_up_as_it_is(self, tmp_path, monkeypatch, status, state, group):
        """Its hooks may have said so before the restart, and stay silent until you answer."""
        monkeypatch.setattr("agent_village.transcript.CLAUDE_PROJECTS", tmp_path / "projects")
        conversation(tmp_path / "projects" / "-work-shop", "s1")
        sessions, proc = tmp_path / "sessions", tmp_path / "proc"
        sessions.mkdir()
        (proc / "71").mkdir(parents=True)
        (proc / "71" / "comm").write_text("claude\n")
        record = {"pid": 71, "sessionId": "s1", "status": status, "statusUpdatedAt": at(30).timestamp() * 1000}
        (sessions / "71.json").write_text(json.dumps(record))
        config = VillageConfig(
            spool_dir=tmp_path / "spool",
            db_path=tmp_path / "history.sqlite3",
            reaper=ReaperConfig(proc_root=proc),
            control=ControlConfig(proc_root=proc, sessions_dir=sessions),
        )
        village = Village(config)
        village.store.set_unread("s1", (AgentState.DONE, None))  # from the turn before this one
        village = Village(config)
        village.backfill()
        village.poll_once(at(60))
        [agent] = village.snapshot(at(60))["agents"]
        assert (agent["state"], agent["group"]) == (state, group)
        assert agent["unread"] is (status == "idle"), "you have prompted it since, unless it is idle"
        if status == "waiting":
            with pytest.raises(Refused, match="waiting for an answer"):
                village.prompt_agent("s1", "carry on")

    def test_a_session_still_running_gets_its_process_back(self, tmp_path, monkeypatch):
        """Hooks report the pid, but only on the next event. Until then it could not be typed at."""
        sessions, proc = tmp_path / "sessions", tmp_path / "proc"
        sessions.mkdir()
        for pid, comm, sid in ((71, "claude", "alive"), (72, "bash", "recycled")):
            (proc / str(pid)).mkdir(parents=True)
            (proc / str(pid) / "comm").write_text(comm + "\n")
            (sessions / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": sid}))
        (sessions / "73.json").write_text("half a fi")

        transcript = [VillageEvent(Source.CLAUDE, sid, EventKind.PROMPT_SUBMIT, at(0)) for sid in ("alive", "recycled")]
        monkeypatch.setattr(daemon, "recent_claude_transcripts", lambda within: [tmp_path / "t.jsonl"])
        monkeypatch.setattr(daemon, "recent_cursor_transcripts", lambda within: [])
        monkeypatch.setattr(daemon, "summarise_claude", lambda path: SimpleNamespace(session_id="alive"))
        monkeypatch.setattr(daemon, "summary_to_events", lambda summary: transcript)
        monkeypatch.setattr(daemon, "read_claude_enrichment", lambda path, offset: ([], 0))

        control = ControlConfig(proc_root=proc, sessions_dir=sessions)
        village = Village(VillageConfig(spool_dir=tmp_path / "spool", enable_history=False, control=control))
        village.backfill()
        assert {sid: a.pid for sid, a in village.world.agents.items()} == {"alive": 71, "recycled": None}
