"""Whether the ChatGPT login's Codex allowance is used up, and which models answer meanwhile.

One login serves every agent on the instance, so the state is shared, per ChatGPT account:
once the usage endpoint says the plan is used up, every Codex call (agent turns, subagents,
conversation summaries, memory extraction, titles) goes to the configured fallback models, in
order, until the reset time. Both the Codex chat model (``codex_chat.py``) and the agent
middleware (``middleware/codex_quota_fallback.py``) read and write it.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx
from langchain_core.messages import AIMessage, BaseMessage

from octop.infra.agents.providers.codex_image import USAGE_URL, CodexQuota, parse_usage
from octop.infra.agents.providers.codex_oauth import (
    build_codex_headers,
    get_valid_codex_token,
    load_codex_token,
)
from octop.infra.utils.paths import PathLayout

logger = logging.getLogger(__name__)

# Used when the usage endpoint says the plan is used up but gives no reset time.
UNKNOWN_RESET_S = 15 * 60
_USAGE_TIMEOUT = httpx.Timeout(20.0, connect=10.0)

# (account id, allowance) of the stored ChatGPT login
QuotaReader = Callable[[], tuple[str, CodexQuota]]
AccountReader = Callable[[], str | None]

# ChatGPT account id → Unix time until which its Codex calls go straight to the fallback.
_exhausted_until: dict[str, float] = {}


def read_codex_account(paths: PathLayout) -> str | None:
    """Account id of the stored ChatGPT login (blocking)."""
    cred = load_codex_token(paths)
    return cred["account_id"] if cred is not None else None


def read_codex_quota(paths: PathLayout) -> tuple[str, CodexQuota]:
    """Read the stored ChatGPT login's account id and Codex allowance (blocking)."""
    token = get_valid_codex_token(paths)
    cred = load_codex_token(paths)
    if not token or cred is None:
        raise RuntimeError("no usable ChatGPT login is stored")
    headers = build_codex_headers(cred["account_id"])
    headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})
    response = httpx.get(USAGE_URL, headers=headers, timeout=_USAGE_TIMEOUT)
    response.raise_for_status()
    return cred["account_id"], parse_usage(response.json())


def _reset_exhausted_state() -> None:
    """Forget remembered exhausted plans (tests)."""
    _exhausted_until.clear()


def portable[M: BaseMessage](message: M) -> M:
    """An AI message without Codex's encrypted reasoning and Responses item ids.

    Another account or provider cannot verify them and refuses the call.
    """
    if not isinstance(message, AIMessage) or not isinstance(message.content, list):
        return message
    content: list[str | dict[Any, Any]] = []
    for block in message.content:
        if isinstance(block, dict):
            if block.get("type") == "reasoning":
                continue
            block = {key: value for key, value in block.items() if key != "id"}
        content.append(block)
    extra = {k: v for k, v in message.additional_kwargs.items() if k != "reasoning"}
    return message.model_copy(update={"content": content, "additional_kwargs": extra})


class CodexQuotaFallback:
    """The fallback models for a used-up Codex allowance, and the checks that pick them."""

    def __init__(
        self,
        *,
        fallback_refs: Sequence[str],
        build_model: Callable[[str], Any],
        read_quota: QuotaReader,
        read_account: AccountReader,
    ) -> None:
        if not fallback_refs:
            raise ValueError("CodexQuotaFallback needs at least one fallback model")
        self.fallback_refs = tuple(fallback_refs)
        self.build_model = build_model
        self._read_quota = read_quota
        self._read_account = read_account

    def known_used_up(self) -> bool:
        """True while the logged-in account's plan is remembered as used up (blocking)."""
        if not _exhausted_until:
            return False
        account = self._read_account()
        return account is not None and time.time() < _exhausted_until.get(account, 0.0)

    def confirm_used_up(self) -> bool:
        """After a failed Codex call: whether to fall back (blocking).

        Reads the allowance and remembers a used-up plan for every caller. If the allowance
        cannot be read, only this call falls back.
        """
        try:
            account, quota = self._read_quota()
        except Exception:
            logger.warning("CodexQuotaFallback: reading the allowance failed", exc_info=True)
            logger.warning(
                "CodexQuotaFallback: call failed and the allowance could not be read; using %s once",
                ", ".join(self.fallback_refs),
            )
            return True
        if not quota.plan_exhausted:
            return False
        until = float(quota.resets_at or time.time() + UNKNOWN_RESET_S)
        _exhausted_until[account] = until
        logger.warning(
            "CodexQuotaFallback: ChatGPT allowance used up until %s; using %s",
            time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(until)),
            ", ".join(self.fallback_refs),
        )
        return True


__all__ = [
    "UNKNOWN_RESET_S",
    "CodexQuotaFallback",
    "portable",
    "read_codex_account",
    "read_codex_quota",
]
