"""opencode sessions: from what its plugin writes to what the village shows.

The input is real. `fixtures/opencode` was recorded from opencode 2.7.0: `spool.jsonl` is what the plugin
made of a session with a permission prompt, a question, a subagent, an interrupt and a failure, and
`saved.sql` is opencode's own database afterwards. `web/test/opencode-plugin.test.js` checks that the
plugin still writes exactly that.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_village import control, opencode
from agent_village.adapters import parse_record
from agent_village.control import ControlConfig, Refused
from agent_village.daemon import Village, VillageConfig
from agent_village.models import Agent, AgentState, EventKind, Group, Source, VillageEvent, World, utcnow
from agent_village.reaper import ReaperConfig
from agent_village.reducer import apply, tick
from agent_village.titling import Titler, TitlerConfig
from conftest import at, opencode_line

FIXTURES = Path(__file__).parent / "fixtures" / "opencode"
SPOOL = [json.loads(line) for line in (FIXTURES / "spool.jsonl").read_text().splitlines()]

SHOP = SPOOL[0]["p"]["session_id"]
CHILD = next(r["p"]["session_id"] for r in SPOOL if r["p"].get("parent_id"))
SECOND = next(r["p"]["session_id"] for r in SPOOL if r["p"].get("prompt") == "second tab")


def told(*lines: str, world: World | None = None) -> World:
    """The world after some spool lines."""
    world = world or World()
    for line in lines:
        for event in parse_record(json.loads(line)):
            world = apply(world, event)
    return world


def after(ev: str, nth: int = 1, sid: str = SHOP) -> World:
    """The world right after the nth event of that name in the recording."""
    world = World()
    for record in SPOOL:
        for event in parse_record(record):
            world = apply(world, event)
        if record["ev"] == ev and record["p"]["session_id"] == sid:
            nth -= 1
            if not nth:
                return world
    raise AssertionError(f"not recorded: {ev}")


class TestTheRecordedSession:
    """One real session, looked at after each of the things that happened in it."""

    def test_a_prompt_starts_it(self):
        agent = after("session.inbox.enqueued").agents[SHOP]
        assert agent.source is Source.OPENCODE
        assert agent.state is AgentState.THINKING
        assert (agent.repo, agent.model, agent.turns) == ("shop", "fake", 1)
        assert "npm test" in agent.last_prompt

    def test_it_goes_by_the_name_opencode_gave_it(self):
        assert after("session.renamed").agents[SHOP].display_name() == "Fake title"

    def test_a_tool_shows_with_what_it_does(self):
        agent = after("session.tool.called").agents[SHOP]
        assert agent.state is AgentState.WORKING
        assert (agent.current_tool, agent.open_tools[0].detail) == ("shell", "npm test")

    def test_a_permission_prompt_waits_for_you_and_says_what_it_is_about(self):
        agent = after("permission.asked").agents[SHOP]
        assert (agent.state, agent.group) == (AgentState.WAITING, Group.NEEDS_YOU)
        assert not agent.waiting_inferred
        assert agent.why() == "Permission to run shell: npm test"

    def test_answering_it_ends_the_wait_before_the_tool_is_done(self):
        agent = after("permission.replied").agents[SHOP]
        assert (agent.state, agent.why()) == (AgentState.WORKING, None)

    def test_a_question_waits_with_its_text(self):
        assert after("form.created").agents[SHOP].why() == "Which colour?"
        assert after("form.replied").agents[SHOP].state is AgentState.WORKING

    def test_a_finished_turn_is_unread_and_keeps_the_answer(self):
        agent = after("session.execution.succeeded").agents[SHOP]
        assert (agent.state, agent.unread) == (AgentState.DONE, True)
        assert agent.last_assistant.startswith("All done")

    def test_a_written_file_is_listed(self):
        assert after("session.tool.success", 2).agents[SHOP].files_touched == ("src/cart.ts",)

    def test_a_subagent_folds_into_its_parent_and_asks_through_it(self):
        world = after("permission.asked", sid=CHILD)
        child = world.agents[CHILD]
        assert (child.parent_session_id, child.agent_type, child.display_name()) == (SHOP, "explore", "look around")
        assert world.is_waiting(world.agents[SHOP])

    def test_a_subagent_leaves_when_it_is_done_and_the_parent_carries_on(self):
        assert after("session.execution.succeeded", sid=CHILD).agents[CHILD].state is AgentState.GONE
        woken = after("session.execution.started", 5).agents[SHOP]
        assert (woken.state, woken.turns) == (AgentState.THINKING, 4)  # its report is not a prompt of yours

    def test_a_turn_you_interrupted_is_idle_and_not_news(self):
        agent = after("session.execution.interrupted").agents[SHOP]
        assert (agent.state, agent.group) == (AgentState.DONE, Group.IDLE)

    def test_a_failed_turn_says_why(self):
        agent = after("session.execution.failed").agents[SHOP]
        assert (agent.state, agent.why()) == (AgentState.FAILED, "the model is overloaded")

    def test_compacting_shows(self):
        assert after("session.compaction.started").agents[SHOP].state is AgentState.COMPACTING

    def test_every_step_is_counted_once(self):
        agent = after("session.renamed", 2).agents[SHOP]
        steps = [r["p"]["tokens"] for r in SPOOL if r["p"].get("tokens") and r["p"]["session_id"] == SHOP]
        assert (agent.tokens_in, agent.tokens_out) == (sum(t["input"] for t in steps), sum(t["output"] for t in steps))


class TestTheTurnOfAParent:
    """A subagent runs in the background. The turn that started it ends at once and goes on when it reports back."""

    CHILD = {"session_id": "ses_child", "parent_id": "ses_oc"}  # noqa: RUF012

    def started(self, *more: str) -> World:
        return told(
            opencode_line("session.inbox.enqueued", prompt="go"),
            opencode_line("session.created", **self.CHILD),
            opencode_line("session.execution.started", **self.CHILD),
            opencode_line("session.execution.succeeded"),
            *more,
        )

    def test_it_works_for_as_long_as_its_subagent_does(self):
        parent = self.started().agents["ses_oc"]
        assert (parent.group, parent.unread) == (Group.WORKING, False)

    def test_it_is_finished_once_it_has_heard_back(self):
        parent = self.started(
            opencode_line("session.execution.succeeded", **self.CHILD),
            opencode_line("session.execution.started"),
            opencode_line("session.execution.succeeded"),
        ).agents["ses_oc"]
        assert (parent.state, parent.group) == (AgentState.DONE, Group.NEEDS_YOU)

    def test_interrupting_it_yourself_makes_it_idle_all_the_same(self):
        parent = self.started(opencode_line("session.execution.interrupted", reason="user")).agents["ses_oc"]
        assert parent.group is Group.IDLE


class TestTokens:
    def test_cached_input_is_left_out_and_reasoning_is_output_as_for_claude(self):
        tokens = {"input": 100, "output": 20, "reasoning": 5, "cache": {"read": 9000, "write": 40}}
        agent = told(opencode_line("session.step.ended", tokens=tokens)).agents["ses_oc"]
        assert (agent.tokens_in, agent.tokens_out) == (140, 25)

    def test_a_step_that_was_cut_short_counts_too(self):
        tokens = {"input": 1000, "output": 50}
        agent = told(opencode_line("session.step.failed", tokens=tokens)).agents["ses_oc"]
        assert (agent.tokens_in, agent.tokens_out) == (1000, 50)


class TestSeveralQuestions:
    """opencode asks several at once. The next typed prompt would answer one that is still open."""

    def asked(self) -> World:
        return told(
            opencode_line("session.inbox.enqueued", at(0), prompt="go"),
            opencode_line("session.tool.called", at(1), tool_id="t1", tool="shell", tool_input={"command": "a"}),
            opencode_line("session.tool.called", at(1), tool_id="t2", tool="shell", tool_input={"command": "b"}),
            opencode_line("permission.asked", at(2), question_id="q1", action="shell", resources=["a"]),
            opencode_line("permission.asked", at(3), question_id="q2", action="shell", resources=["b"]),
        )

    def test_it_waits_until_the_last_one_is_answered(self):
        world = told(opencode_line("permission.replied", at(4), question_id="q1"), world=self.asked())
        assert world.agents["ses_oc"].state is AgentState.WAITING
        assert world.agents["ses_oc"].why() == "Permission to run shell: b"
        world = told(opencode_line("permission.replied", at(5), question_id="q2"), world=world)
        assert world.agents["ses_oc"].state is AgentState.WORKING

    @pytest.mark.parametrize(
        "event",
        [
            {"ev": "session.tool.success", "tool_id": "t1", "tool": "shell"},
            {"ev": "session.tool.failed", "tool_id": "t1", "tool": "shell"},
            {"ev": "session.text.ended", "text": "meanwhile"},
            {"ev": "session.inbox.enqueued", "prompt": "and another thing"},
        ],
        ids=lambda e: e["ev"],
    )
    def test_whatever_else_happens_meanwhile_does_not_end_the_wait(self, event):
        fields = {k: v for k, v in event.items() if k != "ev"}
        before = self.asked().agents["ses_oc"]
        agent = told(opencode_line(event["ev"], at(9), **fields), world=self.asked()).agents["ses_oc"]
        assert (agent.state, agent.state_since) == (AgentState.WAITING, before.state_since)

    @pytest.mark.parametrize("ev", ["session.execution.interrupted", "session.execution.failed"])
    def test_a_turn_that_ends_takes_its_questions_along(self, ev):
        world = told(opencode_line(ev, at(5), reason="user"), world=self.asked())
        world = told(opencode_line("session.execution.started", at(6)), world=world)
        assert world.agents["ses_oc"].state is AgentState.THINKING

    def test_a_subagent_that_is_stopped_while_it_asks_leaves(self):
        child = {"session_id": "ses_child", "parent_id": "ses_oc"}
        world = told(
            opencode_line("session.created", at(0), **child),
            opencode_line("permission.asked", at(1), question_id="q", action="shell", **child),
            opencode_line("session.execution.interrupted", at(2), reason="user", **child),
        )
        assert world.agents["ses_child"].state is AgentState.GONE
        world = told(opencode_line("session.execution.started", at(3), **child), world=world)
        assert world.agents["ses_child"].state is AgentState.THINKING  # its parent can call it again


class TestHowTurnsEnd:
    @pytest.mark.parametrize(
        ("reason", "state"),
        [
            ("user", AgentState.DONE),
            ("superseded", AgentState.DONE),
            ("shutdown", AgentState.FAILED),
            ("inactivity", AgentState.FAILED),
        ],
    )
    def test_only_what_you_did_not_do_yourself_needs_you(self, reason, state):
        world = told(
            opencode_line("session.inbox.enqueued", at(0), prompt="go"),
            opencode_line("session.execution.interrupted", at(1), reason=reason),
        )
        agent = world.agents["ses_oc"]
        assert (agent.state, agent.unread) == (state, state is AgentState.FAILED)

    def test_a_turn_whose_server_died_does_not_work_forever(self):
        world = told(opencode_line("session.inbox.enqueued", at(0), prompt="go"))
        assert tick(world, at(80_000)).agents["ses_oc"].state is AgentState.THINKING
        assert tick(world, at(90_000)).agents["ses_oc"].state is AgentState.SLEEPING

    def test_an_unanswered_question_does_not_time_out(self):
        world = told(
            opencode_line("session.inbox.enqueued", at(0), prompt="go"),
            opencode_line("permission.asked", at(1), question_id="q", action="shell", resources=["a"]),
        )
        assert tick(world, at(500_000)).agents["ses_oc"].state is AgentState.WAITING

    def test_a_saved_session_stays_however_old_it_is(self):
        world = told(
            opencode_line("session.inbox.enqueued", at(0), prompt="go"),
            opencode_line("session.execution.succeeded", at(1)),
        )
        later = tick(tick(world, at(4_000)), at(9_000_000))
        assert later.agents["ses_oc"].state is AgentState.SLEEPING


class TestNames:
    def named(self, custom: str) -> World:
        world = told(opencode_line("session.renamed", at(0), title="Fix the cart"))
        return apply(world, VillageEvent(Source.OPENCODE, "ses_oc", EventKind.RENAME, at(1), text=custom))

    def test_a_name_from_the_village_comes_first(self):
        world = told(opencode_line("session.execution.started", at(2), title="Fix the cart"), world=self.named("mine"))
        assert world.agents["ses_oc"].display_name() == "mine"

    def test_until_it_is_renamed_in_opencode(self):
        world = told(opencode_line("session.renamed", at(2), title="Cart rewrite"), world=self.named("mine"))
        assert world.agents["ses_oc"].display_name() == "Cart rewrite"

    def test_moving_a_session_changes_its_folder(self):
        world = told(opencode_line("session.moved", at(2), cwd="/w/other"), world=self.named("mine"))
        assert world.agents["ses_oc"].repo == "other"


def test_an_event_nobody_knows_changes_nothing():
    assert told(opencode_line("session.teleported")).agents == {}


def test_a_line_without_a_session_is_skipped():
    assert parse_record({"v": 1, "src": "opencode", "ev": "session.created", "ts": 1, "p": {}}) == []


def test_only_cursor_agents_cannot_be_resumed():
    def agent(source: Source) -> Agent:
        return Agent("s", source, AgentState.DONE, at(0), at(0), at(0), last_prompt="go")

    assert [s for s in Source if agent(s).is_conversation] == [Source.CLAUDE, Source.OPENCODE]


# -- in the daemon ----------------------------------------------------------------------

#: A moment after everything in the recording, and long before a session goes to sleep.
THEN = datetime.fromtimestamp(SPOOL[-1]["ts"] + 5, UTC)
TERMINAL, OTHER_TERMINAL = 501, 502


class Machine:
    """A home directory and a /proc with opencode in it."""

    def __init__(self, tmp_path: Path) -> None:
        self.path = tmp_path
        self.config = VillageConfig(
            spool_dir=tmp_path / "spool",
            db_path=tmp_path / "history.sqlite3",
            reaper=ReaperConfig(proc_root=tmp_path / "proc"),
            control=ControlConfig(
                proc_root=tmp_path / "proc",
                sessions_dir=tmp_path / "claude-sessions",
                terminals_dir=tmp_path / "terminals",
                opencode="/no/opencode/here",
            ),
        )
        for pid in (TERMINAL, OTHER_TERMINAL):
            self.process(pid)

    def process(self, pid: int, comm: str = "opencode") -> None:
        (self.path / "proc" / str(pid)).mkdir(parents=True, exist_ok=True)
        (self.path / "proc" / str(pid) / "comm").write_text(comm + "\n")

    def shows(self, sid: str | None, pid: int = TERMINAL, status: str = "idle", since: datetime = THEN) -> None:
        """What the terminal part of the plugin keeps up to date."""
        file = self.config.control.terminals_dir / f"{pid}.json"
        file.parent.mkdir(exist_ok=True)
        if sid is None:
            return file.unlink()
        record = {"pid": pid, "sessionId": sid, "status": status, "statusUpdatedAt": since.timestamp() * 1000}
        file.write_text(json.dumps(record))

    def closes(self, pid: int = TERMINAL) -> None:
        self.shows(None, pid)
        self.exits(pid)

    def exits(self, pid: int = TERMINAL) -> None:
        shutil.rmtree(self.path / "proc" / str(pid))

    def spool(self, *lines: str) -> None:
        self.config.spool_dir.mkdir(exist_ok=True)
        for line in lines:
            name = f"{time.time_ns() / 1e9:.6f}-{len(list(self.config.spool_dir.iterdir())):04d}.json"
            (self.config.spool_dir / name).write_text(line)

    def village(self, backfill: bool = True) -> Village:
        village = Village(self.config)
        if backfill:
            village.backfill()
        return village


@pytest.fixture
def machine(tmp_path) -> Machine:
    return Machine(tmp_path)


@pytest.fixture(scope="session")
def recorded_database(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("opencode") / "opencode.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(f"BEGIN; {(FIXTURES / 'saved.sql').read_text()} COMMIT;")
    return path


@pytest.fixture
def saved(tmp_path, monkeypatch, recorded_database) -> Path:
    """opencode's database as it was after the recording."""
    path = Path(shutil.copy(recorded_database, tmp_path))
    monkeypatch.setattr(opencode, "DATABASE", path)
    return path


def change(path: Path, sql: str) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(sql)


class TestSavedSessions:
    def test_a_start_brings_them_all_back_closed(self, machine, saved):
        agents = machine.village().world.agents
        assert set(agents) == {SHOP, SECOND}  # the subagent is not one you could go back to
        shop = agents[SHOP]
        assert (shop.state, shop.closed, shop.display_name()) == (AgentState.SLEEPING, True, "two")
        assert (shop.cwd, shop.model, shop.last_prompt) == ("/home/u/shop", "fake", "FAIL now")

    def test_an_archived_one_stays_away(self, machine, saved):
        change(saved, f"UPDATE session_v2 SET time_archived = 1 WHERE id = '{SECOND}'")
        assert set(machine.village().world.agents) == {SHOP}

    def test_how_far_back_can_be_limited(self, machine, saved):
        machine.config = replace(machine.config, backfill_within=timedelta(0))
        assert machine.village().world.agents == {}

    def test_the_drawer_says_how_to_resume_it(self, machine, saved):
        detail = machine.village().detail(SHOP)
        assert detail["resumeCommand"] == f"opencode --session {SHOP}"
        assert detail["resumeFolder"] == "/home/u/shop"

    def test_a_layout_it_does_not_know_is_no_reason_to_fail(self, machine, saved, caplog):
        change(saved, "ALTER TABLE session_v2 RENAME TO session_v3")
        village = machine.village()
        assert village.world.agents == {}
        assert "cannot read" in caplog.text

    @pytest.mark.parametrize("column", ["model", "directory", "title"])
    def test_nor_is_a_value_it_does_not_understand(self, machine, saved, column):
        change(saved, f"UPDATE session_v2 SET {column} = 'not json'")
        assert set(machine.village().world.agents) == {SHOP, SECOND}

    def test_the_log_says_so_once(self, machine, saved, caplog):
        village = machine.village()
        change(saved, "ALTER TABLE session_message RENAME TO messages")
        for _ in range(3):
            assert village.detail(SHOP)["screen"]["lines"] == []
        assert caplog.text.count("cannot read") == 1

    def test_a_fork_has_not_spent_what_it_was_copied_from(self, machine, saved):
        """opencode copies the steps with their tokens and times. The fork itself began later."""
        change(saved, f"UPDATE session_v2 SET time_created = {THEN.timestamp() * 1000} WHERE id = '{SECOND}'")
        assert machine.village().world.agents[SECOND].tokens_in == 0

    def test_a_name_from_opencode_still_wins_after_a_restart(self, machine, saved):
        village = machine.village()
        village.rename_agent(SHOP, "mine")
        change(saved, f"UPDATE session_v2 SET title = 'theirs' WHERE id = '{SHOP}'")
        machine.spool(opencode_line("session.renamed", THEN, session_id=SHOP, title="theirs"))
        village.poll_once(THEN)
        assert village.world.agents[SHOP].display_name() == "theirs"
        assert machine.village().world.agents[SHOP].display_name() == "theirs"

    def test_reading_leaves_the_database_alone(self, machine, saved):
        before = saved.read_bytes()
        machine.village().detail(SHOP)
        assert saved.read_bytes() == before


class TestTheChatOfAClosedSession:
    def lines(self, machine) -> list[str]:
        screen = machine.village().detail(SHOP)["screen"]
        assert screen["source"] == "transcript"
        return ["".join(span["t"] for span in line) for line in screen["lines"]]

    def test_it_is_drawn_like_any_other(self, machine, saved):
        lines = self.lines(machine)
        assert lines[lines.index("● Write(src/cart.ts)") + 1] == "  ⎿  Wrote 1 lines to src/cart.ts"
        assert "● explore(look around)" in lines
        assert lines[-3:] == ["❯ FAIL now", "", "● Error: the model is overloaded"]

    def test_an_interrupt_shows(self, machine, saved):
        assert "  ⎿  Interrupted by user" in self.lines(machine)

    @pytest.mark.parametrize(
        ("tool", "state", "drawn"),
        [
            (
                "edit",
                {"status": "completed", "input": {"path": "a.py", "oldString": "x = 1", "newString": "x = 2\ny = 3"}},
                "  ⎿  Updated a.py with 2 additions and 1 removal",
            ),
            ("shell", {"status": "error", "error": {"message": "denied"}}, "  ⎿  Error: denied"),
        ],
    )
    def test_a_tool_is_summed_up_or_says_why_it_failed(self, machine, saved, tool, state, drawn):
        part = json.dumps({"type": "tool", "id": "t", "name": tool, "state": state})
        change(saved, f"UPDATE session_part SET data = '{part}' WHERE type = 'tool'")
        assert drawn in self.lines(machine)

    def test_it_is_only_drawn_again_when_something_was_said(self, machine, saved, monkeypatch):
        village, drawn = machine.village(), []
        draw = opencode.session_screen
        monkeypatch.setattr(opencode, "session_screen", lambda sid: drawn.append(sid) or draw(sid))
        village.detail(SHOP)
        village.detail(SHOP)
        assert drawn == [SHOP]
        change(saved, f"UPDATE session_part SET time_updated = time_updated + 9999999 WHERE session_id = '{SHOP}'")
        village.detail(SHOP)
        assert drawn == [SHOP, SHOP]


class TestTokensAcrossARestart:
    """The same step is in opencode's database and, while the daemon was down, in the spool."""

    def spent(self, village: Village) -> tuple[int, int]:
        series = village.usage(THEN)["buckets"]
        return village.world.agents[SHOP].tokens_in, sum(b["in"] for b in series)

    def test_steps_from_before_the_restart_count_once(self, machine, saved):
        machine.spool(*(json.dumps(record) for record in SPOOL))
        village = machine.village()
        before = self.spent(village)
        village.poll_once(THEN)
        assert self.spent(village) == before == (11000, 14000)  # the rest went to the subagent and the second tab

    def test_what_the_plugin_reported_is_what_opencode_saved(self, machine, saved, tmp_path):
        machine.spool(*(json.dumps(record) for record in SPOOL))
        live = machine.village(backfill=False)
        live.poll_once(THEN)
        assert self.spent(live) == self.spent(Machine(tmp_path / "again").village()) == (11000, 14000)

    def test_a_step_after_it_counts(self, machine, saved):
        village = machine.village()
        tokens = {"input": 7, "output": 1}
        machine.spool(opencode_line("session.step.ended", utcnow(), session_id=SHOP, tokens=tokens))
        village.poll_once()
        assert village.world.agents[SHOP].tokens_in == 11007


class TestTerminals:
    """A terminal shows one session. That is the one you can type to, and the only one that is open."""

    @pytest.fixture
    def village(self, machine, saved) -> Village:
        machine.shows(SHOP)
        return machine.village()

    def pids(self, village: Village) -> dict[str, int | None]:
        return {sid: agent.pid for sid, agent in village.world.agents.items()}

    def test_one_that_shows_at_the_start_is_open(self, village):
        assert self.pids(village) == {SHOP: TERMINAL, SECOND: None}
        assert village.world.agents[SHOP].state is AgentState.DONE

    def test_an_open_one_never_sleeps(self, village):
        village.poll_once(THEN + timedelta(days=9))
        assert village.world.agents[SHOP].state is AgentState.DONE

    def test_switching_tabs_moves_the_terminal(self, machine, village):
        machine.shows(SECOND)
        village.poll_once(THEN)
        assert self.pids(village) == {SHOP: None, SECOND: TERMINAL}
        states = [village.world.agents[sid].state for sid in (SHOP, SECOND)]
        assert states == [AgentState.DONE, AgentState.DONE]  # the one in the back is idle, not closed yet
        village.poll_once(THEN + timedelta(hours=2))
        assert village.world.agents[SHOP].state is AgentState.SLEEPING

    def test_closing_the_terminal_puts_it_to_sleep(self, machine, village):
        machine.closes()
        village.poll_once(THEN)
        agent = village.world.agents[SHOP]
        assert (agent.state, agent.closed) == (AgentState.SLEEPING, True)

    def test_also_when_the_process_takes_a_moment_to_exit(self, machine, village):
        machine.shows(None)  # the plugin takes its file away first
        village.poll_once(THEN)
        machine.exits()
        village.poll_once(THEN)
        assert village.world.agents[SHOP].closed
        assert village.world.agents[SHOP].state is AgentState.SLEEPING

    def test_the_tabs_behind_it_close_with_it(self, machine, village):
        machine.shows(SECOND)
        village.poll_once(THEN)
        machine.closes()
        village.poll_once(THEN)
        assert {agent.state for agent in village.world.agents.values()} == {AgentState.SLEEPING}

    def test_a_terminal_that_crashed_counts_as_closed(self, machine, village):
        machine.exits()  # its file is still there
        village.poll_once(THEN)
        assert village.world.agents[SHOP].closed

    def test_a_pid_that_went_to_another_program_is_not_a_terminal(self, machine, village):
        machine.process(TERMINAL, "bash")
        village.poll_once(THEN)
        assert self.pids(village)[SHOP] is None

    def test_a_turn_goes_on_without_its_terminal(self, machine, village):
        machine.spool(opencode_line("session.inbox.enqueued", THEN, session_id=SHOP, prompt="go"))
        village.poll_once(THEN)
        machine.closes()
        village.poll_once(THEN)
        assert village.world.agents[SHOP].state is AgentState.THINKING
        machine.spool(opencode_line("session.execution.succeeded", THEN, session_id=SHOP))
        village.poll_once(THEN)
        agent = village.world.agents[SHOP]
        assert (agent.group, agent.pid) == (Group.NEEDS_YOU, None)

    def test_two_terminals_on_one_session_and_one_of_them_closes(self, machine, village):
        machine.shows(SHOP, OTHER_TERMINAL)
        village.poll_once(THEN)
        machine.closes()
        village.poll_once(THEN)
        assert self.pids(village)[SHOP] == OTHER_TERMINAL

    def test_one_that_was_dismissed_stays_away_while_it_shows(self, village):
        village.dismiss_agent(SHOP, THEN)
        for later in (1, 60, 120):
            village.poll_once(THEN + timedelta(seconds=later))
        assert SHOP not in village.world.agents

    def test_also_after_a_restart(self, machine, village):
        village.dismiss_agent(SHOP, THEN)
        village.poll_once(THEN)
        restarted = machine.village()
        restarted.poll_once(THEN)
        assert SHOP not in restarted.world.agents

    @pytest.mark.parametrize("later", [timedelta(seconds=1), timedelta(minutes=2)])
    def test_opening_a_dismissed_one_brings_it_back(self, machine, saved, later):
        village = machine.village()
        village.dismiss_agent(SHOP, THEN)
        village.poll_once(THEN + later)
        machine.shows(SHOP)
        village.poll_once(THEN + later)
        agent = village.world.agents[SHOP]
        assert (agent.state, agent.pid, agent.display_name()) == (AgentState.DONE, TERMINAL, "two")
        machine.closes()
        village.poll_once(THEN + later)
        assert SHOP in machine.village().world.agents

    def test_a_session_nobody_told_about_is_read_in_once_it_shows(self, machine, saved):
        """As for a fork, or one that was brought back from the archive."""
        village = machine.village(backfill=False)
        village.poll_once(THEN)
        assert village.world.agents == {}
        machine.shows(SHOP)
        village.poll_once(THEN)
        agent = village.world.agents[SHOP]
        assert (agent.display_name(), agent.pid, agent.tokens_in) == ("two", TERMINAL, 11000)

    def test_a_subagent_that_shows_has_no_terminal_and_neither_has_its_parent(self, machine, village):
        machine.spool(opencode_line("session.created", THEN, session_id=CHILD, parent_id=SHOP))
        machine.shows(CHILD)
        village.poll_once(THEN)
        assert self.pids(village) == {SHOP: None, SECOND: None, CHILD: None}

    @pytest.mark.parametrize("later", [timedelta(0), timedelta(minutes=2)])
    def test_a_finished_subagent_you_look_at_does_not_come_back(self, machine, village, later):
        child = {"session_id": CHILD, "parent_id": SHOP}
        machine.spool(opencode_line("session.created", THEN, **child))
        machine.spool(opencode_line("session.execution.succeeded", THEN, **child))
        village.poll_once(THEN)
        village.poll_once(THEN + later)
        machine.shows(CHILD)
        village.poll_once(THEN + later)
        agent = village.world.agents.get(CHILD)
        assert agent is None or agent.state is AgentState.GONE

    @pytest.mark.parametrize(("status", "state"), [("waiting", "waiting"), ("busy", "working")])
    def test_a_restart_finds_it_in_the_middle_of_its_turn(self, machine, saved, status, state):
        machine.shows(SHOP, status=status)
        assert machine.village().world.agents[SHOP].state == state


class TestRemovedSessions:
    @pytest.mark.parametrize("ev", ["session.archived", "session.deleted"])
    def test_one_that_is_put_away_in_opencode_leaves_with_its_subagents(self, machine, saved, ev):
        village = machine.village()
        machine.spool(
            opencode_line("session.created", THEN, session_id=CHILD, parent_id=SHOP),
            opencode_line(ev, THEN, session_id=SHOP),
        )
        village.poll_once(THEN)
        assert set(village.world.agents) == {SECOND}
        assert [s["sessionId"] for s in village.sessions()] == [SECOND]

    def test_also_when_it_had_been_dismissed(self, machine, saved):
        village = machine.village()
        village.dismiss_agent(SHOP, THEN)
        village.poll_once(THEN + timedelta(minutes=1))
        assert SHOP in [s["sessionId"] for s in village.sessions()]
        machine.spool(opencode_line("session.deleted", THEN, session_id=SHOP))
        village.poll_once(THEN + timedelta(minutes=2))
        assert SHOP not in [s["sessionId"] for s in village.sessions()]


class TestControl:
    @pytest.fixture
    def village(self, machine, saved, monkeypatch) -> Village:
        machine.shows(SHOP)
        self.ran: list[list[str]] = []
        self.killed: list[int] = []
        self.answer = subprocess.CompletedProcess([], 0, '{"interrupted":true}', "")
        monkeypatch.setattr(control.shutil, "which", lambda name: "/bin/opencode")
        monkeypatch.setattr(
            control.stop,
            "__kwdefaults__",
            {
                "running": (),
                "kill": lambda pid, _: self.killed.append(pid),
                "run": lambda argv, **_: self.ran.append(argv) or self.answer,
            },
        )
        return machine.village()

    def busy(self, machine, village, sid=SHOP, **fields) -> None:
        machine.spool(opencode_line("session.execution.started", THEN, session_id=sid, **fields))
        village.poll_once(THEN)

    def interrupted(self) -> list[str]:
        return [argv[-1].removeprefix("sessionID=") for argv in self.ran]

    def test_stopping_an_idle_one_closes_its_terminal(self, village):
        village.stop_agent(SHOP)
        assert (self.ran, self.killed) == ([], [TERMINAL])

    def test_stopping_a_busy_one_ends_the_turn_first(self, machine, village):
        self.busy(machine, village)
        village.stop_agent(SHOP)
        assert self.ran == [["/bin/opencode", "api", "session.interrupt", "--param", f"sessionID={SHOP}"]]
        assert self.killed == [TERMINAL]

    @pytest.mark.parametrize("parent_busy", [True, False])
    def test_its_subagents_are_ended_first_since_their_end_wakes_it(self, machine, village, parent_busy):
        self.busy(machine, village, CHILD, parent_id=SHOP)
        if parent_busy:
            self.busy(machine, village)
        village.stop_agent(SHOP)
        assert self.interrupted() == [CHILD, SHOP]

    def test_a_turn_without_a_terminal_can_be_stopped_too(self, machine, village):
        self.busy(machine, village, SECOND)
        village.stop_agent(SECOND)
        assert (self.interrupted(), self.killed) == ([SECOND], [])

    def test_the_terminal_stays_when_the_turn_could_not_be_ended(self, machine, village):
        self.busy(machine, village)
        self.answer = subprocess.CompletedProcess([], 1, "no server", "")
        with pytest.raises(Refused, match="no server"):
            village.stop_agent(SHOP)
        assert self.killed == []

    def test_a_closed_one_says_there_is_nothing_to_stop(self, village):
        detail = village.detail(SECOND)
        assert not detail["canStop"]
        assert "nothing to stop" in detail["stopBlockedReason"]

    def test_a_missing_command_is_said_before_you_press_the_button(self, machine, village, monkeypatch):
        monkeypatch.setattr(control.shutil, "which", lambda name: None)
        self.busy(machine, village, SECOND)
        assert "cannot find the opencode command" in village.detail(SECOND)["stopBlockedReason"]

    def test_the_command_is_found_through_the_terminal_when_it_is_not_on_the_path(self, machine, village, monkeypatch):
        monkeypatch.setattr(control.shutil, "which", lambda name: None)
        (machine.path / "proc" / str(TERMINAL) / "exe").symlink_to("/opt/opencode")
        self.busy(machine, village)
        village.stop_agent(SHOP)
        assert self.ran[0][0] == "/opt/opencode"

    def test_nothing_is_typed_while_it_asks(self, machine, village):
        machine.spool(opencode_line("permission.asked", THEN, session_id=SHOP, question_id="q", action="shell"))
        village.poll_once(THEN)
        with pytest.raises(Refused, match="waiting for an answer"):
            village.prompt_agent(SHOP, "1")

    def test_nor_when_a_restart_left_it_with_more_questions_than_the_daemon_knows_of(self, machine, village):
        machine.shows(SHOP, status="waiting", since=THEN)
        village.poll_once(THEN)
        machine.spool(opencode_line("permission.replied", THEN, session_id=SHOP, question_id="the first"))
        village.poll_once(THEN)
        with pytest.raises(Refused, match="waiting for an answer"):
            village.prompt_agent(SHOP, "1")
        assert village.detail(SHOP)["canPrompt"] is False

    def test_nor_while_one_of_its_subagents_does(self, machine, village):
        child = {"session_id": CHILD, "parent_id": SHOP}
        machine.spool(opencode_line("permission.asked", THEN, question_id="q", action="shell", **child))
        village.poll_once(THEN)
        with pytest.raises(Refused, match="waiting for an answer"):
            village.prompt_agent(SHOP, "1")

    def test_one_in_a_tab_behind_another_cannot_be_typed_to(self, village):
        assert village.detail(SECOND)["promptBlockedReason"] == "No opencode terminal shows this session right now."


def test_no_title_is_made_up_since_the_prompts_may_not_be_meant_for_claude(machine):
    asked = []
    titler = Titler(TitlerConfig(enabled=True), generate=asked.append)
    world = told(opencode_line("session.inbox.enqueued", prompt="fix the cart"))
    titler.start_due(world.agents.values(), at(1))
    assert asked == []
    assert not titler._in_flight
