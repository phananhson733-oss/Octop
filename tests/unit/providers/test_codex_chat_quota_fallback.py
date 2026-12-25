"""The Codex chat model hands its calls to the fallback models while the allowance is used up.

These are the calls no agent middleware sees: conversation summaries, memory extraction,
titles. Each one is a plain ``invoke``/``ainvoke`` on the model.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import openai
import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGenerationChunk
from langchain_openai import ChatOpenAI

from octop.infra.agents.providers import codex_chat
from octop.infra.agents.providers import codex_quota as quota_mod
from octop.infra.agents.providers.codex_chat import CodexChatOpenAI, build_codex_chat_model
from octop.infra.agents.providers.codex_image import CodexQuota, QuotaWindow
from octop.infra.agents.providers.codex_oauth import CODEX_BASE_URL
from octop.infra.agents.providers.codex_quota import CodexQuotaFallback

_ACCOUNT = "acct-a"
_GATEWAY_REF = "Zhizhen/gpt-6.2-sol"
_DEEPSEEK_REF = "DeepSeek/deepseek-flash"


def _quota(used: float, reset_at: int | None = None) -> CodexQuota:
    return CodexQuota(
        plan_type="pro",
        limit_reached=used >= 100,
        windows=(QuotaWindow(used_percent=used, window_minutes=10080, reset_at=reset_at),),
        has_credits=False,
        unlimited_credits=False,
        credits_balance=None,
    )


def _rate_limited() -> openai.RateLimitError:
    response = httpx.Response(429, request=httpx.Request("POST", f"{CODEX_BASE_URL}/responses"))
    return openai.RateLimitError("usage limit", response=response, body=None)


class _Backend:
    """Stands in for the HTTP layer: Codex answers 429 while *codex_limited*, others answer."""

    def __init__(self, *, codex_limited: bool = True, failing: set[str] | None = None) -> None:
        self.codex_limited = codex_limited
        self.failing = failing or set()
        # Model names whose stream ends without an answer (no content, usage or finish marker)
        self.empty: set[str] = set()
        self.calls: list[tuple[str, list[BaseMessage], dict[str, Any]]] = []

    def _answer(self, model: ChatOpenAI, messages: list[BaseMessage], kwargs: Any) -> str:
        self.calls.append((model.model_name, messages, kwargs))
        if isinstance(model, CodexChatOpenAI):
            if "codex" in self.empty:
                return ""
            if self.codex_limited:
                raise _rate_limited()
            return "from codex"
        if model.model_name in self.failing:
            raise RuntimeError(f"{model.model_name} down")
        if model.model_name in self.empty:
            return ""
        return f"from {model.model_name}"

    def stream(
        self,
        model: ChatOpenAI,
        messages: list[BaseMessage],
        stop: Any = None,
        run_manager: Any = None,
        **kw: Any,
    ) -> Iterator[ChatGenerationChunk]:
        yield ChatGenerationChunk(message=AIMessageChunk(content=self._answer(model, messages, kw)))

    async def astream(
        self,
        model: ChatOpenAI,
        messages: list[BaseMessage],
        stop: Any = None,
        run_manager: Any = None,
        **kw: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        yield ChatGenerationChunk(message=AIMessageChunk(content=self._answer(model, messages, kw)))

    @property
    def models(self) -> list[str]:
        return [name for name, _, _ in self.calls]


@pytest.fixture
def backend(monkeypatch: pytest.MonkeyPatch) -> _Backend:
    fake = _Backend()

    def stream(model: ChatOpenAI, *args: Any, **kwargs: Any) -> Iterator[ChatGenerationChunk]:
        return fake.stream(model, *args, **kwargs)

    def astream(model: ChatOpenAI, *args: Any, **kwargs: Any) -> AsyncIterator[ChatGenerationChunk]:
        return fake.astream(model, *args, **kwargs)

    # Plain functions, so the model instance arrives as the first argument
    monkeypatch.setattr(ChatOpenAI, "_stream", stream)
    monkeypatch.setattr(ChatOpenAI, "_astream", astream)
    return fake


@pytest.fixture(autouse=True)
def _fresh_state() -> Iterator[None]:
    quota_mod._reset_exhausted_state()
    yield
    quota_mod._reset_exhausted_state()


class _Models:
    """``build_model`` for the fallback: a plain OpenAI-protocol model per ref."""

    def __init__(self, **special: Any) -> None:
        self.refs: list[str] = []
        self.special = special

    def __call__(self, ref: str) -> Any:
        self.refs.append(ref)
        if ref in self.special:
            value = self.special[ref]
            if isinstance(value, Exception):
                raise value
            return value
        return ChatOpenAI(model=ref.partition("/")[2], api_key="k", base_url="http://fallback/v1")


def _install(
    monkeypatch: pytest.MonkeyPatch,
    quota: Any,
    models: _Models | None = None,
    refs: tuple[str, ...] = (_GATEWAY_REF, _DEEPSEEK_REF),
) -> _Models:
    models = models or _Models()

    def read() -> tuple[str, CodexQuota]:
        if isinstance(quota, Exception):
            raise quota
        return _ACCOUNT, quota

    fallback = CodexQuotaFallback(
        fallback_refs=refs, build_model=models, read_quota=read, read_account=lambda: _ACCOUNT
    )
    monkeypatch.setattr(codex_chat, "_quota_fallback", fallback)
    return models


def _codex() -> CodexChatOpenAI:
    return build_codex_chat_model(model_id="gpt-6.2-sol", base_url=CODEX_BASE_URL, api_key="t")


async def test_used_up_plan_answers_with_the_first_fallback_and_is_remembered(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = _install(monkeypatch, _quota(100, reset_at=int(time.time()) + 3600))

    reply = await _codex().ainvoke([HumanMessage(content="summarize")])

    assert reply.content == "from gpt-6.2-sol"
    assert backend.models == ["gpt-6.2-sol", "gpt-6.2-sol"]  # Codex, then Zhizhen
    assert models.refs[0] == _GATEWAY_REF

    # Later calls (another model instance, e.g. memory's) skip Codex until the reset.
    backend.calls.clear()
    _install(monkeypatch, AssertionError("allowance must not be re-read"))
    await _codex().ainvoke([HumanMessage(content="extract")])
    assert len(backend.calls) == 1


def test_sync_invoke_falls_back(backend: _Backend, monkeypatch: pytest.MonkeyPatch) -> None:
    _install(monkeypatch, _quota(100))

    reply = _codex().invoke([HumanMessage(content="title")])

    assert reply.content == "from gpt-6.2-sol"


async def test_rate_limit_with_allowance_left_is_raised(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    models = _install(monkeypatch, _quota(40))

    with pytest.raises(openai.RateLimitError):
        await _codex().ainvoke([HumanMessage(content="hi")])

    assert models.refs == []
    assert quota_mod._exhausted_until == {}


async def test_unreadable_allowance_falls_back_once(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(monkeypatch, RuntimeError("no login"))

    reply = await _codex().ainvoke([HumanMessage(content="hi")])

    assert reply.content == "from gpt-6.2-sol"
    assert quota_mod._exhausted_until == {}


async def test_failed_fallback_moves_to_the_next(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.failing = {"gpt-6.2-sol"}
    quota_mod._exhausted_until[_ACCOUNT] = time.time() + 3600
    _install(monkeypatch, _quota(100))

    reply = await _codex().ainvoke([HumanMessage(content="hi")])

    assert reply.content == "from deepseek-flash"


async def test_last_fallback_error_is_raised(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.failing = {"gpt-6.2-sol", "deepseek-flash"}
    quota_mod._exhausted_until[_ACCOUNT] = time.time() + 3600
    _install(monkeypatch, _quota(100))

    with pytest.raises(RuntimeError, match="deepseek-flash down"):
        await _codex().ainvoke([HumanMessage(content="hi")])


async def test_unusable_fallbacks_are_skipped(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    quota_mod._exhausted_until[_ACCOUNT] = time.time() + 3600
    models = _Models(
        **{
            "openai-codex/gpt-6-luna": _codex(),
            "Claude/x": object(),
            "Gone/y": ValueError("unknown"),
        }
    )
    _install(
        monkeypatch,
        _quota(100),
        models,
        refs=("openai-codex/gpt-6-luna", "Claude/x", "Gone/y", _DEEPSEEK_REF),
    )

    reply = await _codex().ainvoke([HumanMessage(content="hi")])

    assert reply.content == "from deepseek-flash"
    assert backend.models == ["deepseek-flash"]


async def test_fallback_gets_portable_history_and_the_same_arguments(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    quota_mod._exhausted_until[_ACCOUNT] = time.time() + 3600
    _install(monkeypatch, _quota(100))
    earlier = AIMessage(
        content=[
            {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "enc"},
            {"type": "text", "text": "looking", "id": "msg_1"},
        ],
        additional_kwargs={"reasoning": {"id": "rs_1"}},
    )
    tool = {"type": "function", "function": {"name": "read_file", "parameters": {}}}

    await _codex().bind(tools=[tool]).ainvoke([HumanMessage(content="cut it"), earlier])

    [(_, messages, kwargs)] = backend.calls
    assert messages[1].content == [{"type": "text", "text": "looking"}]
    assert messages[1].additional_kwargs == {}
    assert kwargs["tools"] == [tool]


async def test_codex_answers_when_nothing_is_configured(backend: _Backend) -> None:
    backend.codex_limited = False

    reply = await _codex().ainvoke([HumanMessage(content="hi")])

    assert reply.content == "from codex"
    assert backend.models == ["gpt-6.2-sol"]


async def test_codex_is_tried_again_after_the_reset(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.codex_limited = False
    quota_mod._exhausted_until[_ACCOUNT] = time.time() - 1
    models = _install(monkeypatch, _quota(0))

    reply = await _codex().ainvoke([HumanMessage(content="hi")])

    assert reply.content == "from codex"
    assert models.refs == []


async def test_empty_codex_stream_with_used_up_plan_falls_back(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The backend can fail the stream instead of answering 429; a summary must not take
    # that empty reply as the answer.
    backend.empty = {"codex"}
    _install(monkeypatch, _quota(100, reset_at=int(time.time()) + 3600))

    reply = await _codex().ainvoke([HumanMessage(content="summarize")])

    assert reply.content == "from gpt-6.2-sol"
    assert quota_mod._exhausted_until


def test_sync_empty_codex_stream_falls_back(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.empty = {"codex"}
    _install(monkeypatch, _quota(100))

    reply = _codex().invoke([HumanMessage(content="summarize")])

    assert reply.content == "from gpt-6.2-sol"


async def test_empty_codex_stream_with_allowance_left_is_returned(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.empty = {"codex"}
    models = _install(monkeypatch, _quota(40))

    reply = await _codex().ainvoke([HumanMessage(content="hi")])

    assert reply.content == ""
    assert models.refs == []


async def test_empty_fallback_moves_to_the_next(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend.empty = {"gpt-6.2-sol"}
    quota_mod._exhausted_until[_ACCOUNT] = time.time() + 3600
    _install(monkeypatch, _quota(100))

    reply = await _codex().ainvoke([HumanMessage(content="hi")])

    assert reply.content == "from deepseek-flash"


async def test_connection_test_model_reaches_codex(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The provider test must report the 429, not pass on a fallback model's answer.
    quota_mod._exhausted_until[_ACCOUNT] = time.time() + 3600
    models = _install(monkeypatch, _quota(100))
    probe = build_codex_chat_model(
        model_id="gpt-6.2-sol", base_url=CODEX_BASE_URL, api_key="t", quota_fallback=False
    )

    with pytest.raises(openai.RateLimitError):
        await probe.ainvoke([HumanMessage(content="ping")])

    assert models.refs == []


def _text_only(name: str) -> ChatOpenAI:
    model = ChatOpenAI(model=name, api_key="k", base_url="http://fallback/v1")
    object.__setattr__(model, "_harness_supported_input", {"text"})
    return model


async def test_a_call_with_images_tries_vision_fallbacks_first(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Knowledge-base OCR: a text-only fallback gets the image stripped and misses the page.
    quota_mod._exhausted_until[_ACCOUNT] = time.time() + 3600
    models = _Models(**{"DeepSeek/deepseek-v4-flash": _text_only("deepseek-v4-flash")})
    _install(monkeypatch, _quota(100), models, refs=("DeepSeek/deepseek-v4-flash", _GATEWAY_REF))
    page = HumanMessage(
        content=[
            {"type": "text", "text": "read this page"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        ]
    )

    reply = await _codex().ainvoke([page])

    assert reply.content == "from gpt-6.2-sol"


async def test_a_text_call_keeps_the_configured_order(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    quota_mod._exhausted_until[_ACCOUNT] = time.time() + 3600
    models = _Models(**{"DeepSeek/deepseek-v4-flash": _text_only("deepseek-v4-flash")})
    _install(monkeypatch, _quota(100), models, refs=("DeepSeek/deepseek-v4-flash", _GATEWAY_REF))

    reply = await _codex().ainvoke([HumanMessage(content="hi")])

    assert reply.content == "from deepseek-v4-flash"


async def test_a_fallback_that_only_sends_a_finish_reason_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Chat Completions fallbacks put finish_reason on the chunk's generation_info.
    quota_mod._exhausted_until[_ACCOUNT] = time.time() + 3600
    calls: list[str] = []

    async def astream(model: ChatOpenAI, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        calls.append(model.model_name)
        yield ChatGenerationChunk(
            message=AIMessageChunk(content=""), generation_info={"finish_reason": "stop"}
        )

    monkeypatch.setattr(ChatOpenAI, "_astream", astream)
    _install(monkeypatch, _quota(100))

    await _codex().ainvoke([HumanMessage(content="hi")])

    assert calls == ["gpt-6.2-sol"]


def test_only_the_connection_test_turns_the_fallback_off() -> None:
    from types import SimpleNamespace

    from octop.infra.agents.providers.probe import build_probe_chat_model

    row = SimpleNamespace(
        name="openai-codex",
        kind="openai",
        base_url=CODEX_BASE_URL,
        api_key="t",
        extra_json=None,
        get_models=lambda: [{"id": "gpt-6.2-sol"}],
    )

    # OCR, graph extraction and memory review build models this way and keep the fallback
    assert build_probe_chat_model(row, model_id="gpt-6.2-sol").quota_fallback is True
    probe = build_probe_chat_model(row, model_id="gpt-6.2-sol", quota_fallback=False)
    assert probe.quota_fallback is False


async def test_no_fallback_answering_raises_instead_of_an_empty_reply(
    backend: _Backend, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A summary that took an empty reply would replace the older messages with nothing.
    from octop.infra.agents.middleware.blocked_image_retry import EmptyModelResponseError

    backend.empty = {"gpt-6.2-sol"}
    quota_mod._exhausted_until[_ACCOUNT] = time.time() + 3600
    models = _Models(**{_DEEPSEEK_REF: ValueError("unknown provider")})
    _install(monkeypatch, _quota(100), models)

    with pytest.raises(EmptyModelResponseError):
        await _codex().ainvoke([HumanMessage(content="summarize")])


async def test_a_filtered_fallback_reply_moves_to_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quota_mod._exhausted_until[_ACCOUNT] = time.time() + 3600
    calls: list[str] = []

    async def astream(model: ChatOpenAI, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        calls.append(model.model_name)
        if model.model_name == "gpt-6.2-sol":
            yield ChatGenerationChunk(
                message=AIMessageChunk(content=""),
                generation_info={"finish_reason": "content_filter"},
            )
            return
        yield ChatGenerationChunk(message=AIMessageChunk(content="page text"))

    monkeypatch.setattr(ChatOpenAI, "_astream", astream)
    _install(monkeypatch, _quota(100))

    reply = await _codex().ainvoke([HumanMessage(content="read")])

    assert reply.content == "page text"
    assert calls == ["gpt-6.2-sol", "deepseek-flash"]
