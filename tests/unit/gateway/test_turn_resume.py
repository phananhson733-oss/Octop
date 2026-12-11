"""Resume of dashboard chat turns that a restart of ``octop run`` cut off."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from octop_gateway.models import ChannelSubject, InboundMessage, TextContent

from octop.config import load_config
from octop.i18n import tr
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.sessions import SessionRepo
from octop.infra.db.repos.threads import ThreadRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.db.repos.web_turn_markers import WebTurnMarker, WebTurnMarkerRepo
from octop.infra.gateway.process.message_keys import INBOUND_ATTACHMENTS_KEY
from octop.infra.gateway.threads import ThreadRegistry
from octop.infra.gateway.turn_resume import (
    AUTO_RESUME_META_KEY,
    AUTO_RESUME_USER_TURNS_KEY,
    RESUME_REQUEST_KEY,
    RESUME_REQUEST_MAX_CHARS,
    WebTurnResume,
    WebTurnTracker,
    plan_resumes,
    saved_turn_metadata,
)
from octop.infra.gateway.ws import WS_CHANNEL_ID
from octop.infra.gateway.ws.ws_channel import WebSocketChannel
from octop.infra.gateway.ws.ws_hub import WebSocketHub

NOW = 1_800_000_000
WINDOW = 10 * 60


def _marker(thread_id: str = "t1", **kw: Any) -> WebTurnMarker:
    base: dict[str, Any] = {
        "thread_id": thread_id,
        "turn_id": f"turn-{thread_id}",
        "agent_id": "a1",
        "user_id": 1,
        "boot_id": "old-boot",
        "started_at": NOW - 3600,
        "seen_at": NOW - 60,
        "auto_resumed": False,
        "metadata": {},
    }
    base.update(kw)
    return WebTurnMarker(**base)


# --- which left-over turns to resume -------------------------------------------------------


def test_plan_resumes_turn_seen_within_window() -> None:
    # Started an hour ago (a long clip turn), last seen a minute before the restart.
    [d] = plan_resumes([_marker()], now=NOW, window_seconds=WINDOW)
    assert (d.resume, d.reason) == (True, "interrupted")


def test_plan_resumes_skips_turn_last_seen_before_window() -> None:
    [d] = plan_resumes([_marker(seen_at=NOW - WINDOW - 1)], now=NOW, window_seconds=WINDOW)
    assert (d.resume, d.reason) == (False, "stale")


def test_plan_resumes_window_edge_is_inclusive() -> None:
    [d] = plan_resumes([_marker(seen_at=NOW - WINDOW)], now=NOW, window_seconds=WINDOW)
    assert d.resume is True


def test_plan_resumes_never_resumes_an_automatic_resume_twice() -> None:
    [d] = plan_resumes([_marker(auto_resumed=True)], now=NOW, window_seconds=WINDOW)
    assert (d.resume, d.reason) == (False, "already_auto_resumed")


def test_plan_resumes_off_when_window_is_zero() -> None:
    [d] = plan_resumes([_marker()], now=NOW, window_seconds=0)
    assert (d.resume, d.reason) == (False, "disabled")


def test_saved_turn_metadata_drops_connection_attachments_and_flag() -> None:
    meta = {
        "ws_connection_id": "c1",
        INBOUND_ATTACHMENTS_KEY: [{"path": "inbound/a.png"}],
        AUTO_RESUME_META_KEY: True,
        AUTO_RESUME_USER_TURNS_KEY: 0,
        "user_is_admin": True,
        "mcp_servers": ["feishu"],
        "skills": ["clip"],
        "thread_id": "t1",
    }
    assert saved_turn_metadata(meta) == {
        "mcp_servers": ["feishu"],
        "skills": ["clip"],
        "thread_id": "t1",
    }


# --- marker table ---------------------------------------------------------------------------


@pytest.fixture
def db(tmp_path: Path) -> SqlitePool:
    pool = SqlitePool(tmp_path / "octop.db")
    run_migrations(pool)
    return pool


@pytest.fixture
def repo(db: SqlitePool) -> WebTurnMarkerRepo:
    return WebTurnMarkerRepo(db)


def test_repo_claim_once(repo: WebTurnMarkerRepo) -> None:
    m = _marker(metadata={"mcp_servers": ["feishu"]})
    repo.upsert(m)
    [loaded] = repo.list_other_boots("new-boot")
    assert loaded == m
    assert repo.claim(m) is True
    assert repo.claim(m) is False
    assert repo.list_other_boots("new-boot") == []


def test_repo_claim_refuses_automatic_resume(repo: WebTurnMarkerRepo) -> None:
    m = _marker(auto_resumed=True)
    repo.upsert(m)
    assert repo.claim(m) is False


def test_repo_claim_refuses_row_replaced_by_a_new_turn(repo: WebTurnMarkerRepo) -> None:
    old = _marker()
    repo.upsert(old)
    # The user wrote to the thread after the restart: one row per thread, now the new boot's.
    repo.upsert(_marker(turn_id="user-turn", boot_id="new-boot"))
    assert repo.list_other_boots("new-boot") == []
    assert repo.claim(old) is False


def test_repo_delete_turn_only_removes_that_turn(repo: WebTurnMarkerRepo) -> None:
    repo.upsert(_marker(turn_id="second"))
    repo.delete_turn("t1", "first")
    assert len(repo.list_other_boots("x")) == 1
    repo.delete_turn("t1", "second")
    assert repo.list_other_boots("x") == []


def test_repo_heartbeat_touches_live_threads_of_this_boot(repo: WebTurnMarkerRepo) -> None:
    repo.upsert(_marker("t1", boot_id="me", seen_at=1))
    repo.upsert(_marker("t2", boot_id="me", seen_at=1))
    repo.upsert(_marker("t3", boot_id="other", seen_at=1))
    repo.heartbeat("me", ["t1", "t3"], NOW)
    seen = {m.thread_id: m.seen_at for m in repo.list_other_boots("nobody")}
    assert seen == {"t1": NOW, "t2": 1, "t3": 1}


def test_repo_delete_other_boots_keeps_own(repo: WebTurnMarkerRepo) -> None:
    repo.upsert(_marker("t1", boot_id="me"))
    repo.upsert(_marker("t2", boot_id="old"))
    assert repo.delete_other_boots("me") == 1
    assert [m.thread_id for m in repo.list_other_boots("nobody")] == ["t1"]


# --- recording turns on the dashboard channel ------------------------------------------------


class _GatedProcessor:
    """Streams one token, then waits; ``chunks`` decides how the turn ends."""

    def __init__(self, end: list[dict[str, Any]] | None = None) -> None:
        self.gate = asyncio.Event()
        self.started = asyncio.Event()
        self.end = end if end is not None else [{"type": "done"}]
        self.messages: list[InboundMessage] = []

    async def iter_turn_chunks(self, msg: InboundMessage) -> AsyncIterator[dict[str, Any]]:
        self.messages.append(msg)
        yield {"type": "token", "content": "working"}
        self.started.set()
        await self.gate.wait()
        for chunk in self.end:
            yield chunk


def _inbound(thread_id: str = "t1", **meta: Any) -> InboundMessage:
    return InboundMessage(
        channel_id=WS_CHANNEL_ID,
        channel_type="dashboard",
        tenant_id="a1",
        channel_subject=ChannelSubject(subject_id="1"),
        content=[TextContent(text="clip it")],
        metadata={"ws_connection_id": "c1", "session_key": "sk", "thread_id": thread_id, **meta},
    )


def _channel(
    repo: WebTurnMarkerRepo, processor: Any, *, boot_id: str = "boot-1"
) -> tuple[WebSocketChannel, WebTurnTracker]:
    channel = WebSocketChannel(processor, hub=WebSocketHub())
    tracker = WebTurnTracker(repo, boot_id=boot_id, clock=lambda: NOW)
    channel.set_turn_tracker(tracker)
    return channel, tracker


@pytest.mark.asyncio
async def test_running_turn_has_a_row_and_normal_end_clears_it(repo: WebTurnMarkerRepo) -> None:
    processor = _GatedProcessor()
    channel, tracker = _channel(repo, processor)
    task = asyncio.create_task(
        channel.handle_inbound(_inbound(mcp_servers=["feishu"], **{INBOUND_ATTACHMENTS_KEY: [1]}))
    )
    await processor.started.wait()
    [row] = repo.list_other_boots("next-boot")
    assert (row.thread_id, row.agent_id, row.user_id, row.boot_id) == ("t1", "a1", 1, "boot-1")
    assert row.auto_resumed is False
    assert row.metadata == {
        "session_key": "sk",
        "thread_id": "t1",
        "mcp_servers": ["feishu"],
        RESUME_REQUEST_KEY: "clip it",
    }
    assert tracker.live_thread_ids() == ["t1"]
    processor.gate.set()
    await task
    assert repo.list_other_boots("next-boot") == []
    assert tracker.live_thread_ids() == []


@pytest.mark.asyncio
async def test_turn_ending_in_error_clears_its_row(repo: WebTurnMarkerRepo) -> None:
    processor = _GatedProcessor(end=[{"type": "error", "message": "model failed"}])
    channel, _ = _channel(repo, processor)
    task = asyncio.create_task(channel.handle_inbound(_inbound()))
    await processor.started.wait()
    processor.gate.set()
    await task
    assert repo.list_other_boots("next-boot") == []


@pytest.mark.asyncio
async def test_shutdown_detaches_first_so_cancelled_turn_keeps_its_row(
    repo: WebTurnMarkerRepo,
) -> None:
    processor = _GatedProcessor()
    channel, _ = _channel(repo, processor)
    task = asyncio.create_task(channel.handle_inbound(_inbound()))
    await processor.started.wait()
    # What launch.py does on shutdown: detach, then the gateway cancels the channel workers.
    channel.set_turn_tracker(None)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [m.thread_id for m in repo.list_other_boots("next-boot")] == ["t1"]


@pytest.mark.asyncio
async def test_cancel_while_attached_clears_row(repo: WebTurnMarkerRepo) -> None:
    # A cancel that is not a shutdown (tracker still attached) is not a restart to resume.
    processor = _GatedProcessor()
    channel, _ = _channel(repo, processor)
    task = asyncio.create_task(channel.handle_inbound(_inbound()))
    await processor.started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert repo.list_other_boots("next-boot") == []


@pytest.mark.asyncio
async def test_resumed_turn_is_recorded_as_automatic(repo: WebTurnMarkerRepo) -> None:
    processor = _GatedProcessor()
    channel, _ = _channel(repo, processor)
    task = asyncio.create_task(channel.handle_inbound(_inbound(**{AUTO_RESUME_META_KEY: True})))
    await processor.started.wait()
    [row] = repo.list_other_boots("next-boot")
    assert row.auto_resumed is True
    assert AUTO_RESUME_META_KEY not in row.metadata
    assert RESUME_REQUEST_KEY not in row.metadata
    processor.gate.set()
    await task


@pytest.mark.asyncio
async def test_row_keeps_long_request_cut_and_skips_attachment_only_turn(
    repo: WebTurnMarkerRepo,
) -> None:
    processor = _GatedProcessor()
    channel, _ = _channel(repo, processor)
    long = _inbound("t1")
    long.content = [TextContent(text="  " + "x" * (RESUME_REQUEST_MAX_CHARS + 10) + "  ")]
    empty = _inbound("t2")
    empty.content = []
    tasks = [asyncio.create_task(channel.handle_inbound(m)) for m in (long, empty)]
    while len(repo.list_other_boots("next-boot")) < 2:
        await asyncio.sleep(0)
    rows = {r.thread_id: r for r in repo.list_other_boots("next-boot")}
    assert rows["t1"].metadata[RESUME_REQUEST_KEY] == "x" * RESUME_REQUEST_MAX_CHARS + "…"
    assert RESUME_REQUEST_KEY not in rows["t2"].metadata
    processor.gate.set()
    await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_heartbeat_refreshes_running_turns(repo: WebTurnMarkerRepo) -> None:
    processor = _GatedProcessor()
    channel = WebSocketChannel(processor, hub=WebSocketHub())  # type: ignore[arg-type]
    clock = [NOW - 500]
    tracker = WebTurnTracker(repo, boot_id="boot-1", clock=lambda: clock[0])
    channel.set_turn_tracker(tracker)
    task = asyncio.create_task(channel.handle_inbound(_inbound()))
    await processor.started.wait()
    clock[0] = NOW
    await tracker.heartbeat()
    [row] = repo.list_other_boots("next-boot")
    assert (row.started_at, row.seen_at) == (NOW - 500, NOW)
    processor.gate.set()
    await task


# --- resuming after a restart ----------------------------------------------------------------


class _FakeChannelManager:
    def __init__(self) -> None:
        self.enqueued: list[tuple[str, InboundMessage]] = []

    def enqueue(self, channel_id: str, message: InboundMessage) -> None:
        self.enqueued.append((channel_id, message))


class _FakeAgents:
    def __init__(self) -> None:
        self.running = {"a1"}
        self.mcp_calls: list[tuple[str, list[str], int | None]] = []

    def get_agent(self, agent_id: str) -> object:
        if agent_id not in self.running:
            raise RuntimeError("agent not running")
        return object()

    async def assert_user_can_invoke(self, agent_id: str, user_id: int) -> None:
        return None

    async def prepare_chat_mcp(
        self, agent_id: str, names: list[str], *, connector_user_id: int | None = None
    ) -> list[str]:
        self.mcp_calls.append((agent_id, names, connector_user_id))
        return []


class _World:
    resumer: WebTurnResume | None = None

    def __init__(self, db: SqlitePool) -> None:
        self.users = UserRepo(db)
        self.users.create(username="owner", password_hash="x", role="user")
        self.users.create(username="other", password_hash="x", role="user")
        AgentRepo(db).create(agent_id="a1", user_id=1, name="剪辑专家")
        self.registry = ThreadRegistry(session_repo=SessionRepo(db), thread_repo=ThreadRepo(db))
        self.repo = WebTurnMarkerRepo(db)
        self.hub = WebSocketHub()
        self.channels = _FakeChannelManager()
        self.agents = _FakeAgents()
        self.ws_channel = WebSocketChannel(object(), hub=self.hub)  # type: ignore[arg-type]
        self.gateway = SimpleNamespace(
            thread_registry=self.registry,
            ws_hub=self.hub,
            channel_manager=self.channels,
            ws_channel=self.ws_channel,
        )

    async def thread(self, user_id: int = 1, key: str = "sk") -> str:
        return await self.registry.get_or_create_by_key(
            session_key=f"{key}-{user_id}",
            agent_id="a1",
            user_id=user_id,
            channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
        )

    def resume(self, *, window_minutes: int = 10, boot_id: str = "new-boot") -> WebTurnResume:
        self.resumer = WebTurnResume(
            gateway=self.gateway,  # type: ignore[arg-type]
            agent_manager=self.agents,
            repo=self.repo,
            user_repo=self.users,
            window_minutes=window_minutes,
            boot_id=boot_id,
            clock=lambda: NOW,
        )
        return self.resumer


@pytest.mark.asyncio
async def test_resume_sends_one_system_labelled_turn_as_owner(db: SqlitePool) -> None:
    w = _World(db)
    tid = await w.thread()
    saved = {
        "session_key": "sk-1",
        "thread_id": tid,
        "mcp_servers": ["feishu"],
        "skills": ["clip"],
        "model": "codex/gpt",
        "user_is_admin": False,
    }
    w.repo.upsert(_marker(tid, metadata=saved))

    resumed = await w.resume().resume_interrupted()

    assert resumed == [tid]
    [(channel_id, msg)] = w.channels.enqueued
    assert channel_id == WS_CHANNEL_ID
    assert msg.tenant_id == "a1"
    assert msg.channel_subject is not None and msg.channel_subject.subject_id == "1"
    [part] = msg.content
    assert isinstance(part, TextContent)
    assert part.text == tr("threads.auto_resume_prompt", "zh")
    assert part.text.startswith("【系统自动续跑】")
    meta = msg.metadata
    assert meta[AUTO_RESUME_META_KEY] is True
    assert meta["thread_id"] == tid
    assert meta["ws_connection_id"].startswith("auto-resume-")
    assert {k: meta[k] for k in ("mcp_servers", "skills", "model")} == {
        "mcp_servers": ["feishu"],
        "skills": ["clip"],
        "model": "codex/gpt",
    }
    assert w.agents.mcp_calls == [("a1", ["feishu"], 1)]
    # Claimed: a second pass (or a second process) finds nothing.
    assert await w.resume().resume_interrupted() == []
    assert len(w.channels.enqueued) == 1


@pytest.mark.asyncio
async def test_resume_quotes_the_request_of_the_cut_off_turn(db: SqlitePool) -> None:
    # A thread's first turn cut off before it ended: the checkpointer saved nothing, so the
    # resumed turn must carry what the user asked for.
    w = _World(db)
    tid = await w.thread()
    request = "剪这部剧的原声高光。剧名：Sorry Ex {端原生 68660}"
    w.repo.upsert(_marker(tid, metadata={"thread_id": tid, RESUME_REQUEST_KEY: request}))
    await w.resume().resume_interrupted()
    [(_, msg)] = w.channels.enqueued
    assert msg.text == (
        tr("threads.auto_resume_prompt", "zh")
        + "\n\n"
        + tr("threads.auto_resume_request", "zh", request=request)
    )
    assert msg.text.endswith(request)
    assert RESUME_REQUEST_KEY not in msg.metadata


@pytest.mark.asyncio
async def test_resume_prompt_follows_user_locale(db: SqlitePool) -> None:
    w = _World(db)
    w.users.set_locale(1, "en")
    tid = await w.thread()
    w.repo.upsert(_marker(tid))
    await w.resume().resume_interrupted()
    [(_, msg)] = w.channels.enqueued
    assert msg.text.startswith("[Automatic resume]")


@pytest.mark.asyncio
async def test_resume_skips_and_drops_stale_and_already_resumed(db: SqlitePool) -> None:
    w = _World(db)
    stale = await w.thread(key="a")
    again = await w.thread(key="b")
    w.repo.upsert(_marker(stale, seen_at=NOW - WINDOW - 30))
    w.repo.upsert(_marker(again, auto_resumed=True))
    assert await w.resume().resume_interrupted() == []
    assert w.channels.enqueued == []
    assert w.repo.list_other_boots("new-boot") == []


@pytest.mark.asyncio
async def test_resume_skips_thread_with_a_turn_running(db: SqlitePool) -> None:
    w = _World(db)
    tid = await w.thread()
    w.repo.upsert(_marker(tid))
    w.hub.mark_turn_active(tid)
    assert await w.resume().resume_interrupted() == []
    assert w.channels.enqueued == []


@pytest.mark.asyncio
async def test_resume_skips_thread_now_owned_elsewhere_or_deleted(db: SqlitePool) -> None:
    w = _World(db)
    other_users = await w.thread(user_id=2)
    w.repo.upsert(_marker(other_users, user_id=1))
    w.repo.upsert(_marker("deleted-thread"))
    assert await w.resume().resume_interrupted() == []
    assert w.channels.enqueued == []


@pytest.mark.asyncio
async def test_resume_skips_when_agent_not_running(db: SqlitePool) -> None:
    w = _World(db)
    tid = await w.thread()
    w.repo.upsert(_marker(tid))
    w.agents.running.clear()
    assert await w.resume().resume_interrupted() == []
    assert w.channels.enqueued == []


@pytest.mark.asyncio
async def test_resume_ignores_rows_of_its_own_boot(db: SqlitePool) -> None:
    w = _World(db)
    tid = await w.thread()
    w.repo.upsert(_marker(tid, boot_id="new-boot"))
    assert await w.resume().resume_interrupted() == []
    assert len(w.repo.list_other_boots("someone-else")) == 1


@pytest.mark.asyncio
async def test_resumed_turn_cut_off_again_is_not_resumed_a_second_time(db: SqlitePool) -> None:
    w = _World(db)
    tid = await w.thread()
    w.repo.upsert(_marker(tid))
    await w.resume(boot_id="boot-2").resume_interrupted()
    [(_, resumed_msg)] = w.channels.enqueued

    # boot-2 runs the resumed turn and is restarted in the middle of it.
    processor = _GatedProcessor()
    channel, _ = _channel(w.repo, processor, boot_id="boot-2")
    task = asyncio.create_task(channel.handle_inbound(resumed_msg))
    await processor.started.wait()
    channel.set_turn_tracker(None)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await w.resume(boot_id="boot-3").resume_interrupted() == []
    assert len(w.channels.enqueued) == 1

    # The user's next own turn is resumable again.
    processor = _GatedProcessor()
    channel, _ = _channel(w.repo, processor, boot_id="boot-3")
    task = asyncio.create_task(channel.handle_inbound(_inbound(tid)))
    await processor.started.wait()
    channel.set_turn_tracker(None)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await w.resume(boot_id="boot-4").resume_interrupted() == [tid]


@pytest.mark.asyncio
async def test_start_and_stop_attach_and_detach_tracker(db: SqlitePool) -> None:
    w = _World(db)
    resume = w.resume()
    resume.start()
    assert w.ws_channel._turn_tracker is resume.tracker
    await resume.stop()
    assert w.ws_channel._turn_tracker is None


@pytest.mark.asyncio
async def test_switched_off_records_nothing(db: SqlitePool) -> None:
    w = _World(db)
    tid = await w.thread()
    w.repo.upsert(_marker(tid))
    resume = w.resume(window_minutes=0)
    resume.start()
    assert w.ws_channel._turn_tracker is None
    await resume.stop()
    assert w.channels.enqueued == []


@pytest.mark.asyncio
async def test_resume_uses_current_role_not_saved_admin_flag(db: SqlitePool) -> None:
    w = _World(db)
    tid = await w.thread()
    # Saved while the owner was an admin; the owner is a plain user now.
    w.repo.upsert(_marker(tid, metadata={"user_is_admin": True, "thread_id": tid}))
    await w.resume().resume_interrupted()
    [(_, msg)] = w.channels.enqueued
    assert msg.metadata["user_is_admin"] is False


@pytest.mark.asyncio
async def test_resume_for_admin_owner_keeps_admin(db: SqlitePool) -> None:
    w = _World(db)
    admin_id = w.users.create(username="boss", password_hash="x", role="admin")
    tid = await w.thread(user_id=admin_id)
    w.repo.upsert(_marker(tid, user_id=admin_id))
    await w.resume().resume_interrupted()
    [(_, msg)] = w.channels.enqueued
    assert msg.metadata["user_is_admin"] is True


async def _run_through_channel(w: _World, resume: WebTurnResume, msg: InboundMessage) -> Any:
    processor = _GatedProcessor()
    processor.gate.set()
    channel = WebSocketChannel(processor, hub=w.hub)  # type: ignore[arg-type]
    channel.set_turn_tracker(resume.tracker)
    await channel.handle_inbound(msg)
    return processor


@pytest.mark.asyncio
async def test_resume_dropped_when_user_turn_starts_while_mcp_loads(db: SqlitePool) -> None:
    w = _World(db)
    tid = await w.thread()
    w.repo.upsert(_marker(tid, metadata={"mcp_servers": ["feishu"]}))
    resume = w.resume()

    async def user_writes_meanwhile(
        agent_id: str, names: list[str], *, connector_user_id: int | None = None
    ) -> list[str]:
        await resume.tracker.turn_started(_inbound(tid), tid)
        return []

    w.agents.prepare_chat_mcp = user_writes_meanwhile  # type: ignore[method-assign]
    assert await resume.resume_interrupted() == [tid]
    [(_, msg)] = w.channels.enqueued
    processor = await _run_through_channel(w, resume, msg)
    assert processor.messages == []
    # The user's own turn keeps its row; the dropped resume wrote none.
    [row] = w.repo.list_other_boots("someone-else")
    assert row.auto_resumed is False


@pytest.mark.asyncio
async def test_resume_dropped_when_user_message_was_queued_first(db: SqlitePool) -> None:
    w = _World(db)
    tid = await w.thread()
    w.repo.upsert(_marker(tid))
    resume = w.resume()
    assert await resume.resume_interrupted() == [tid]
    [(_, msg)] = w.channels.enqueued
    # The user's message was ahead in the queue and ran first.
    await _run_through_channel(w, resume, _inbound(tid))
    processor = await _run_through_channel(w, resume, msg)
    assert processor.messages == []


@pytest.mark.asyncio
async def test_resume_runs_when_nobody_wrote_meanwhile(db: SqlitePool) -> None:
    w = _World(db)
    tid = await w.thread()
    w.repo.upsert(_marker(tid))
    resume = w.resume()
    await resume.resume_interrupted()
    [(_, msg)] = w.channels.enqueued
    processor = await _run_through_channel(w, resume, msg)
    assert [m.text for m in processor.messages] == [msg.text]


# --- config -----------------------------------------------------------------------------------


def test_config_window_default_override_and_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OCTOP_WEB_TURN_RESUME_MINUTES", raising=False)
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("{}")
    assert load_config(cfg_path).web_turn_resume_minutes == 10
    cfg_path.write_text(json.dumps({"web_turn_resume_minutes": 0}))
    assert load_config(cfg_path).web_turn_resume_minutes == 0
    monkeypatch.setenv("OCTOP_WEB_TURN_RESUME_MINUTES", "3")
    assert load_config(cfg_path).web_turn_resume_minutes == 3
