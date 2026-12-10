"""Message-stream events that a middleware hook replays are dropped before Octop sees them."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from types import SimpleNamespace
from typing import Any

import pytest
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from octop_harness.protocols.langgraph import LangGraphProtocol

from octop.infra.agents.harness_manager import ClosingHarnessAgentManager, _replayed_by_middleware

_OLD_USAGE = {"input_tokens": 900, "output_tokens": 100, "total_tokens": 1000}


async def _interrupted_thread_events() -> list[dict[str, Any]]:
    """Run one turn on a thread whose previous turn stopped inside a tool call."""
    model = GenericFakeChatModel(messages=iter([AIMessage(content="fresh reply")]))
    graph = create_agent(
        model, tools=[], middleware=[PatchToolCallsMiddleware()], checkpointer=InMemorySaver()
    )
    config: dict[str, Any] = {"configurable": {"thread_id": "t"}}
    graph.update_state(
        config,
        {
            "messages": [
                HumanMessage("first", id="h1"),
                AIMessage("OLD REPLY ONE", id="a1", usage_metadata=_OLD_USAGE),
                HumanMessage("second", id="h2"),
                AIMessage(
                    "OLD REPLY TWO",
                    id="a2",
                    tool_calls=[{"name": "task", "args": {}, "id": "call1"}],
                ),
            ]
        },
    )
    protocol = LangGraphProtocol(graph=graph)
    return [event async for event in protocol.stream([HumanMessage("third", id="h3")], config)]


# What the PatchToolCallsMiddleware rewrite used to stream on deepagents 0.7.16 /
# langgraph 1.2.11 / octop-harness 1.0.4: every earlier reply and its usage, tagged
# with the middleware hook node.
_HOOK = "PatchToolCallsMiddleware.before_agent"
_REPLAYED: list[dict[str, Any]] = [
    {"type": "token", "content": "OLD REPLY ONE", "node": _HOOK},
    {"type": "usage", "usage": _OLD_USAGE, "node": _HOOK},
    {"type": "token", "content": "OLD REPLY TWO", "node": _HOOK},
]


def _text(events: list[dict[str, Any]]) -> str:
    return "".join(str(e.get("content") or "") for e in events if e.get("type") == "token")


@pytest.mark.asyncio
async def test_patched_history_is_not_streamed_again() -> None:
    live = await _interrupted_thread_events()
    # The current stack (deepagents 0.7.35, langgraph 1.2.20, octop-harness 1.0.15) no
    # longer streams the patched history; the filter stays as a guard if it comes back.
    assert "OLD REPLY" not in _text(live)
    events = [live[0], *_REPLAYED, *live[1:]]

    kept = [e for e in events if not _replayed_by_middleware(e)]
    assert _text(kept) == "fresh reply"
    assert not any(e.get("type") == "usage" and "." in str(e.get("node")) for e in kept)
    # Graph state events still reach the history tracker.
    assert any(e.get("type") in ("state_update", "state_snapshot", "tool_result") for e in kept)


def test_only_message_events_from_middleware_hooks_are_dropped() -> None:
    hook = "PatchToolCallsMiddleware.before_agent"
    assert _replayed_by_middleware({"type": "token", "content": "x", "node": hook})
    assert _replayed_by_middleware({"type": "usage", "node": "Summary.before_model"})
    assert not _replayed_by_middleware({"type": "token", "content": "x", "node": "model"})
    assert not _replayed_by_middleware({"type": "token", "content": "x", "node": ""})
    assert not _replayed_by_middleware({"type": "token", "content": "x", "node": "a.b"})
    assert not _replayed_by_middleware({"type": "tool_result", "node": hook})


@pytest.mark.asyncio
async def test_closing_manager_stream_drops_replayed_events() -> None:
    live = await _interrupted_thread_events()
    events = [live[0], *_REPLAYED, *live[1:]]

    async def agent_stream(_: Any, **__: Any) -> AsyncGenerator[Any, None]:
        for event in events:
            yield event

    async def prepare(_: str, request: Any) -> Any:
        return request

    manager = object.__new__(ClosingHarnessAgentManager)
    manager.get_agent = lambda _: SimpleNamespace(agent=SimpleNamespace(stream=agent_stream))  # type: ignore[method-assign]
    manager._prepare_request = prepare  # type: ignore[method-assign]

    got = [chunk async for chunk in manager.stream("agent", {})]
    assert _text(got) == "fresh reply"
