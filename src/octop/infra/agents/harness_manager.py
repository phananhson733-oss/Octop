"""Octop's harness adapter awaits producer closure before releasing turn locks.

The pinned harness manager forwards async generators without closing the inner
iterator on early exit. Keep its preparation/cancellation behavior but explicitly
propagate closure. Remove this adapter only after upstream preserves this contract.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any, cast

from octop_harness import HarnessAgentManager

# Middleware hooks run as their own graph nodes, named "<Middleware>.<hook>".
_MIDDLEWARE_HOOKS = ("before_agent", "before_model", "after_model", "after_agent")
# Events the harness derives from LangGraph's ``messages`` stream.
_MESSAGE_STREAM_EVENTS = frozenset({"token", "reasoning", "tool_call_chunk", "usage"})


def _replayed_by_middleware(chunk: Any) -> bool:
    """True for message-stream events a middleware hook emitted by rewriting history.

    deepagents' ``PatchToolCallsMiddleware`` answers a tool call left open by an interrupted
    turn by removing every message and writing the whole history back. LangGraph's
    ``messages`` stream then emits each old assistant message again, and the pinned harness
    turns them into tokens and usage: the next reply would start with every earlier reply
    of the thread and the old token usage would be counted again. Model output comes from
    the agent's model node, never from a middleware hook node.
    """
    if not isinstance(chunk, dict) or chunk.get("type") not in _MESSAGE_STREAM_EVENTS:
        return False
    node = str(chunk.get("node") or "")
    return node.rpartition(".")[2] in _MIDDLEWARE_HOOKS and "." in node


class ClosingHarnessAgentManager(HarnessAgentManager):
    async def stream(self, agent_id: str, request: Any, **kwargs: Any) -> AsyncGenerator[Any, None]:
        entry = self.get_agent(agent_id)
        prepared = await self._prepare_request(agent_id, request)
        async with aclosing(
            cast(AsyncGenerator[Any, None], entry.agent.stream(prepared, **kwargs))
        ) as chunks:
            async for chunk in chunks:
                if not _replayed_by_middleware(chunk):
                    yield chunk

    async def resume_hitl(
        self, agent_id: str, thread_id: str, decisions: list[dict[str, Any]], **kwargs: Any
    ) -> AsyncGenerator[Any, None]:
        entry = self.get_agent(agent_id)
        async with (
            self._cancellable_stream(agent_id, thread_id) as event,
            aclosing(
                cast(
                    AsyncGenerator[Any, None],
                    entry.agent.resume_hitl(thread_id, decisions, **kwargs),
                )
            ) as chunks,
        ):
            async for chunk in chunks:
                if event.is_set():
                    break
                if not _replayed_by_middleware(chunk):
                    yield chunk
