"""A turn cut off by a killed process is saved by the next turn on the thread."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.thread_messages import ThreadMessageInput, ThreadMessageRepo
from octop.infra.db.repos.threads import ThreadRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.gateway.process.processor import GlobalProcessor
from octop.infra.gateway.slash.dispatcher import SlashDispatcher


def _repo(tmp_path: Path) -> ThreadMessageRepo:
    db = SqlitePool(tmp_path / "octop.db")
    run_migrations(db)
    user_id = UserRepo(db).create(username="u", password_hash="hash", role="user")
    AgentRepo(db).create(agent_id="agt", user_id=user_id, name="Agent")
    ThreadRepo(db).insert(
        thread_id="thr",
        agent_id="agt",
        user_id=user_id,
        channel_type="dashboard",
        session_key="sk",
        last_active=0,
    )
    return ThreadMessageRepo(db)


def _row(mid: str, role: str, text: str) -> ThreadMessageInput:
    wire = {"type": role, "data": {"type": role, "content": text, "id": mid}}
    return ThreadMessageInput(
        message_id=mid, role=role, message_json=json.dumps(wire), created_at=1
    )


def _processor(repo: object) -> GlobalProcessor:
    return GlobalProcessor(
        agent_manager=MagicMock(),
        thread_registry=MagicMock(),
        audit_repo=MagicMock(),
        agent_repo=MagicMock(),
        user_repo=MagicMock(),
        connector_repo=MagicMock(),
        dispatcher=SlashDispatcher(),
        thread_message_repo=repo,
    )


@pytest.mark.asyncio
async def test_resume_turn_saves_the_turn_a_killed_process_lost(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    repo.append_if_ready("thr", [_row("u1", "human", "old"), _row("a1", "ai", "old answer")])
    processor = _processor(repo)

    tracker = await processor._plain_history_tracker(
        "thr", {"messages": [{"role": "user", "content": "resume", "id": "u3"}]}
    )
    state = [
        {"role": "user", "content": "old", "id": "u1"},
        {"role": "assistant", "content": "old answer", "id": "a1"},
        {"role": "user", "content": "cut off", "id": "u2"},
        {"role": "assistant", "content": "half done", "id": "a2"},
        {"role": "user", "content": "resume", "id": "u3"},
        {"role": "assistant", "content": "finished", "id": "a3"},
    ]
    tracker.observe({"type": "state_snapshot", "data": {"messages": state}})
    await processor._record_turn_history("thr", tracker)

    rows, _more = repo.page("thr", limit=20)
    assert [row.message_id for row in rows] == ["u1", "a1", "u2", "a2", "u3", "a3"]


@pytest.mark.asyncio
async def test_anchor_lookup_failure_falls_back_to_latest_user_turn() -> None:
    repo = MagicMock()
    repo.last_message_id.side_effect = RuntimeError("db down")
    processor = _processor(repo)

    tracker = await processor._plain_history_tracker("thr", {"messages": []})

    assert tracker.anchor_message_id is None
