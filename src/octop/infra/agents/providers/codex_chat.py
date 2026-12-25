"""Chat on a ChatGPT login: the Codex backend only speaks the Responses API.

octop-harness builds every OpenAI-protocol provider as a Chat Completions client. The
Codex backend (``chatgpt.com/backend-api/codex``) has no ``/chat/completions`` and
answers it with a Cloudflare challenge page, so every chat turn routed to a ChatGPT
model failed — including any turn with an image, which picks it as the only vision
model. Requests here take the shape the backend accepts from the image tool
(``codex_image.py``): streamed, nothing stored, the system prompt as ``instructions``.

While the plan's allowance is used up (``codex_quota.py``), the model hands each call to the
configured fallback models, so every caller is covered, not only agent turns.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import openai
from langchain_core.messages import BaseMessage
from langchain_core.outputs import ChatGenerationChunk
from langchain_openai import ChatOpenAI
from octop_harness.llm.factory import _sanitize_input_messages
from pydantic import Field

from octop.infra.agents.middleware.blocked_image_retry import (
    _FINISH_KEYS,
    EmptyModelResponseError,
    is_failed_stream,
)
from octop.infra.agents.providers.codex_apply import CODEX_PROVIDER_NAME
from octop.infra.agents.providers.codex_oauth import CODEX_BASE_URL, get_valid_access_token
from octop.infra.agents.providers.codex_quota import CodexQuotaFallback, portable
from octop.infra.utils.paths import PathLayout

logger = logging.getLogger(__name__)

CODEX_BASE_URL_MARK = "chatgpt.com/backend-api/codex"

# Where the stored ChatGPT login lives; set by ``install_codex_chat_builder``
_login_paths: PathLayout | None = None
# Models that answer while the allowance is used up; set by ``install_codex_chat_builder``
_quota_fallback: CodexQuotaFallback | None = None

# Codex clients always send instructions; this one stands in when a call has no system prompt
_FALLBACK_INSTRUCTIONS = "You are a helpful assistant."
# Sampling and output caps the backend does not take (pydantic-ai's Codex provider drops them too)
_DROPPED_PARAMS = ("max_output_tokens", "temperature", "top_p")


def is_codex_base_url(base_url: str | None) -> bool:
    return bool(base_url and CODEX_BASE_URL_MARK in base_url)


def _item_text(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(block.get("text") or "") for block in content if isinstance(block, dict))
    return ""


class CodexChatOpenAI(ChatOpenAI):
    """``ChatOpenAI`` shaped for the Codex backend."""

    use_responses_api: bool | None = True
    store: bool | None = False
    # Nothing is stored, so reasoning is replayed from its encrypted copy
    include: list[str] | None = Field(default_factory=lambda: ["reasoning.encrypted_content"])
    # Off for the connection test: it must reach Codex, not the fallback models
    quota_fallback: bool = True

    def __init__(self, **kwargs: Any) -> None:
        # Streaming-only backend: invoke() must drain a stream too, and langchain only does
        # that when ``streaming`` was passed in, not when it is a field default
        kwargs.setdefault("streaming", True)
        super().__init__(**kwargs)

    def _get_request_payload(
        self,
        input_: Any,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        # The backend only takes inline base64 images: turn stored ``file://`` screenshots into
        # data, and any other image URL into a text stand-in, as harness-built models do
        input_ = _sanitize_input_messages(input_)
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        items = payload.get("input")
        if isinstance(items, list):
            system = [
                item for item in items if isinstance(item, dict) and item.get("role") == "system"
            ]
            payload["input"] = [item for item in items if item not in system]
            instructions = "\n\n".join(text for text in map(_item_text, system) if text)
            payload["instructions"] = instructions or _FALLBACK_INSTRUCTIONS
        for key in _DROPPED_PARAMS:
            payload.pop(key, None)
        return payload

    # The backend only streams (``streaming`` is always on), so every call, invoke() included,
    # comes through these two. A stream that ends without an answer (the backend can fail it
    # instead of answering 429) counts as failed too, so its chunks are held back until one
    # carries content, a tool call, usage or a finish marker.
    def _stream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> Iterator[ChatGenerationChunk]:
        fallback = _quota_fallback if self.quota_fallback else None
        if fallback is None:
            yield from super()._stream(messages, stop, run_manager, **kwargs)
            return
        if not fallback.known_used_up():
            held = _Held()
            try:
                for chunk in super()._stream(messages, stop, run_manager, **kwargs):
                    yield from held.add(chunk)
            except Exception as exc:
                if held.open or not _rate_limited(exc) or not fallback.confirm_used_up():
                    raise
            else:
                if held.open or not fallback.confirm_used_up():
                    yield from held.flush()
                    return
        for model, is_last in _fallback_models(fallback, messages):
            held = _Held()
            try:
                for chunk in model._stream(_portable(messages), stop, run_manager, **kwargs):
                    yield from held.add(chunk)
            except Exception as exc:
                if held.open or is_last:
                    raise
                logger.warning("CodexQuotaFallback: %r failed (%r); trying the next", model, exc)
                continue
            if held.open:
                yield from held.flush()
                return
            if is_last:
                raise EmptyModelResponseError(_NO_ANSWER)
            logger.warning("CodexQuotaFallback: %r returned no answer; trying the next", model)

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        fallback = _quota_fallback if self.quota_fallback else None
        if fallback is None:
            async for chunk in super()._astream(messages, stop, run_manager, **kwargs):
                yield chunk
            return
        if not await asyncio.to_thread(fallback.known_used_up):
            held = _Held()
            try:
                async for chunk in super()._astream(messages, stop, run_manager, **kwargs):
                    for out in held.add(chunk):
                        yield out
            except Exception as exc:
                if (
                    held.open
                    or not _rate_limited(exc)
                    or not await asyncio.to_thread(fallback.confirm_used_up)
                ):
                    raise
            else:
                if held.open or not await asyncio.to_thread(fallback.confirm_used_up):
                    for out in held.flush():
                        yield out
                    return
        for model, is_last in _fallback_models(fallback, messages):
            held = _Held()
            try:
                async for chunk in model._astream(_portable(messages), stop, run_manager, **kwargs):
                    for out in held.add(chunk):
                        yield out
            except Exception as exc:
                if held.open or is_last:
                    raise
                logger.warning("CodexQuotaFallback: %r failed (%r); trying the next", model, exc)
                continue
            if held.open:
                for out in held.flush():
                    yield out
                return
            if is_last:
                raise EmptyModelResponseError(_NO_ANSWER)
            logger.warning("CodexQuotaFallback: %r returned no answer; trying the next", model)


# No fallback answered: raised rather than returning an empty reply, which a summary would keep
_NO_ANSWER = "the Codex allowance is used up and no fallback model returned an answer"


class _Held:
    """A stream's chunks, held back until they show an answer."""

    def __init__(self) -> None:
        self.open = False
        self._chunks: list[ChatGenerationChunk] = []
        self._message: Any = None

    def add(self, chunk: ChatGenerationChunk) -> list[ChatGenerationChunk]:
        """The chunks to pass on now: none until the stream so far is more than a failed one."""
        if self.open:
            return [chunk]
        self._chunks.append(chunk)
        self._message = chunk.message if self._message is None else self._message + chunk.message
        # Chat Completions puts ``finish_reason`` on the chunk, not on the message. A filtered
        # reply carries one too but delivers nothing, so it does not count as an answer.
        info = chunk.generation_info or {}
        finished = any(info.get(key) not in (None, "", "content_filter") for key in _FINISH_KEYS)
        if is_failed_stream(self._message) and not finished:
            return []
        self.open = True
        return self.flush()

    def flush(self) -> list[ChatGenerationChunk]:
        out, self._chunks = self._chunks, []
        return out


def _rate_limited(exc: BaseException) -> bool:
    return isinstance(exc, openai.APIStatusError) and exc.status_code == 429


def _portable(messages: list[BaseMessage]) -> list[BaseMessage]:
    return [portable(m) for m in messages]


def _has_image(messages: list[BaseMessage]) -> bool:
    return any(
        isinstance(block, dict) and block.get("type") in _IMAGE_BLOCKS
        for message in messages
        if isinstance(message.content, list)
        for block in message.content
    )


_IMAGE_BLOCKS = ("image", "image_url", "input_image")


def _fallback_models(
    fallback: CodexQuotaFallback, messages: list[BaseMessage]
) -> Iterator[tuple[ChatOpenAI, bool]]:
    """``(model, is last)`` per usable fallback, in the configured order.

    The call's arguments (bound tools, reasoning settings) are passed on as they are, so only
    other OpenAI-protocol models qualify; Codex models would come straight back here. When the
    call has images, models that take image input go first: a text-only one gets the images
    stripped and answers without them (knowledge-base OCR would skip the page).
    """
    usable: list[ChatOpenAI] = []
    text_only: list[ChatOpenAI] = []
    error: Exception | None = None
    images = _has_image(messages)
    for ref in fallback.fallback_refs:
        try:
            model = fallback.build_model(ref)
        except Exception as exc:
            error = exc
            logger.warning("CodexQuotaFallback: cannot build %s; skipped", ref, exc_info=True)
            continue
        if isinstance(model, CodexChatOpenAI) or not isinstance(model, ChatOpenAI):
            logger.warning("CodexQuotaFallback: %s is not an OpenAI-protocol model; skipped", ref)
            continue
        supported = getattr(model, "_harness_supported_input", None) or {"text", "image"}
        (usable if not images or "image" in supported else text_only).append(model)
    ordered = usable + text_only
    if not ordered:
        raise error or RuntimeError("no Codex fallback is an OpenAI-protocol model")
    for index, model in enumerate(ordered):
        yield model, index == len(ordered) - 1


def _login_api_key(provider: Any) -> str | Callable[[], str]:
    """The ``openai-codex`` key as a callable that refreshes the stored login when it expires.

    The access token in the provider row lasts about ten days and nothing else refreshes it,
    so a fixed key made every ChatGPT-login agent fail with 401 once it ran out. The openai
    client calls this before each request (off the event loop for async calls).
    """
    paths = _login_paths
    if (
        paths is None
        or CODEX_PROVIDER_NAME not in (provider.id, provider.name)
        # Only ever send the login's token to ChatGPT itself, never to a relay
        or str(provider.base_url).rstrip("/") != CODEX_BASE_URL
    ):
        return str(provider.api_key)
    stored = str(provider.api_key)

    def current() -> str:
        return get_valid_access_token(paths) or stored

    return current


def build_codex_chat_model(
    *,
    model_id: str,
    base_url: str,
    api_key: str | Callable[[], str],
    headers: dict[str, str] | None = None,
    max_retries: int | None = None,
    quota_fallback: bool = True,
) -> CodexChatOpenAI:
    kwargs: dict[str, Any] = {
        "model": model_id,
        "base_url": base_url,
        "api_key": api_key,
        "quota_fallback": quota_fallback,
    }
    if headers:
        kwargs["default_headers"] = dict(headers)
    if max_retries is not None:
        kwargs["max_retries"] = max_retries
    return CodexChatOpenAI(**kwargs)


def install_codex_chat_builder(
    paths: PathLayout | None = None, quota_fallback: CodexQuotaFallback | None = None
) -> None:
    """Have octop-harness build ChatGPT-login providers with :class:`CodexChatOpenAI`.

    With *paths*, the ``openai-codex`` provider reads its token from the stored login there.
    With *quota_fallback*, Codex models answer with its models while the allowance is used up.
    """
    from octop_harness.llm import factory

    global _login_paths, _quota_fallback
    if paths is not None:
        _login_paths = paths
    _quota_fallback = quota_fallback
    original = factory._build_openai
    if getattr(original, "_octop_codex", False):
        return

    def build(provider: Any, model: Any, *, max_retries: int | None = None) -> Any:
        if not is_codex_base_url(provider.base_url):
            return original(provider, model, max_retries=max_retries)
        instance = build_codex_chat_model(
            model_id=model.id,
            base_url=provider.base_url,
            api_key=_login_api_key(provider),
            headers=provider.headers,
            max_retries=max_retries,
        )
        # The bookkeeping octop-harness puts on the models it builds
        object.__setattr__(instance, "_harness_supported_input", set(model.input))
        factory._stamp_native_tool_search_capability(
            instance, provider.protocol, model.native_tool_search
        )
        factory._inject_model_token_limits(instance, model)
        return instance

    build._octop_codex = True  # type: ignore[attr-defined]
    factory._build_openai = build


__all__ = [
    "CODEX_BASE_URL_MARK",
    "CodexChatOpenAI",
    "build_codex_chat_model",
    "install_codex_chat_builder",
    "is_codex_base_url",
]
