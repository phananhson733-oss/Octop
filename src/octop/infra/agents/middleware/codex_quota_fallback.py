"""Answer agent turns with another model while the ChatGPT subscription's Codex allowance is used up.

Agents on the ChatGPT login (``openai-codex/...``) stop working when the plan's Codex
allowance runs out: the backend answers 429 until the window resets (or fails the stream, which
reaches here as an empty reply). The Codex chat model itself sends every call to the fallback
models once the plan is known to be used up, and checks the allowance on a 429
(``providers/codex_quota.py``), so summaries, memory and titles are covered too. This middleware
adds what only an agent turn can do: on an empty reply it checks the allowance as well, and it
swaps the model before the call, so the fallback gets its own tool binding and the middleware
inside this one (BlockedImageRetry) sees the model that answers.

The fallback gets the history without Codex's encrypted reasoning and Responses item ids.
Text-only fallbacks need nothing else: octop-harness strips image blocks for models whose
provider row does not list image input.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import openai
from langchain.agents.middleware import AgentMiddleware, ModelRequest, ModelResponse

from octop.infra.agents.middleware.blocked_image_retry import EmptyModelResponseError
from octop.infra.agents.providers.codex_chat import CodexChatOpenAI
from octop.infra.agents.providers.codex_quota import CodexQuotaFallback, portable

logger = logging.getLogger(__name__)


def _may_be_used_up(exc: BaseException) -> bool:
    if isinstance(exc, EmptyModelResponseError):
        return True
    return isinstance(exc, openai.APIStatusError) and exc.status_code == 429


class CodexQuotaFallbackMiddleware(AgentMiddleware[Any, Any]):
    """Swap a Codex model for ``fallback_refs`` (in order) while the subscription allowance is used up."""

    def __init__(self, fallback: CodexQuotaFallback) -> None:
        super().__init__()
        self._fallback = fallback

    def _fallback_requests(
        self, request: ModelRequest[Any]
    ) -> Iterator[tuple[str, bool, Callable[[], ModelRequest[Any]]]]:
        """``(ref, is last, build request)`` per fallback in order; models are built when tried."""
        messages = [portable(m) for m in request.messages]

        def build(ref: str) -> ModelRequest[Any]:
            return request.override(model=self._fallback.build_model(ref), messages=messages)

        refs = self._fallback.fallback_refs
        last = len(refs) - 1
        for index, ref in enumerate(refs):
            yield ref, index == last, functools.partial(build, ref)

    def _call_fallbacks(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        for ref, is_last, build in self._fallback_requests(request):
            try:
                return handler(build())
            except Exception as exc:
                if is_last:
                    raise
                logger.warning("CodexQuotaFallback: %s failed (%r); trying the next", ref, exc)
        raise AssertionError("unreachable")

    async def _acall_fallbacks(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        for ref, is_last, build in self._fallback_requests(request):
            try:
                return await handler(build())
            except Exception as exc:
                if is_last:
                    raise
                logger.warning("CodexQuotaFallback: %s failed (%r); trying the next", ref, exc)
        raise AssertionError("unreachable")

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any]:
        if not isinstance(request.model, CodexChatOpenAI):
            return handler(request)
        if self._fallback.known_used_up():
            return self._call_fallbacks(request, handler)
        try:
            return handler(request)
        except Exception as exc:
            if not _may_be_used_up(exc) or not self._fallback.confirm_used_up():
                raise
        return self._call_fallbacks(request, handler)

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any]:
        if not isinstance(request.model, CodexChatOpenAI):
            return await handler(request)
        if await asyncio.to_thread(self._fallback.known_used_up):
            return await self._acall_fallbacks(request, handler)
        try:
            return await handler(request)
        except Exception as exc:
            if not _may_be_used_up(exc) or not await asyncio.to_thread(
                self._fallback.confirm_used_up
            ):
                raise
        return await self._acall_fallbacks(request, handler)


__all__ = ["CodexQuotaFallbackMiddleware"]
