"""Apply Sign in with ChatGPT credentials to the Octop provider store."""

from __future__ import annotations

import json
from typing import Any, cast

from octop.infra.agents.providers.codex_oauth import (
    CHATGPT_PLAN_BASE_URL,
    CODEX_BASE_URL,
    ChatGPTCredentials,
    CodexOAuthCredentials,
    build_codex_headers,
    save_codex_token,
    save_credentials,
)
from octop.infra.agents.providers.store import ProviderStore
from octop.infra.utils.paths import PathLayout

CODEX_PROVIDER_NAME = "openai-codex"
CHATGPT_PLAN_AUTH_MODE = "chatgpt_plan"
# Responses fields this OAuth route rejects. Harness drops whatever names it
# is given; this list stays with the host that knows the route.
CHATGPT_OAUTH_UNSUPPORTED_PARAMS: tuple[str, ...] = (
    "background",
    "conversation",
    "max_output_tokens",
    "max_tool_calls",
    "metadata",
    "moderation",
    "multi_agent",
    "previous_response_id",
    "prompt",
    "prompt_cache_retention",
    "safety_identifier",
    "temperature",
    "top_logprobs",
    "top_p",
    "truncation",
    "user",
)


def is_chatgpt_plan_row(
    *,
    name: str | None = None,
    base_url: str | None = None,
    extra: dict[str, Any] | None = None,
) -> bool:
    """Return True when a provider row authenticates via Sign in with ChatGPT."""
    if isinstance(extra, dict) and (
        extra.get("auth_mode") == CHATGPT_PLAN_AUTH_MODE or bool(extra.get("chatgpt_plan"))
    ):
        return True
    if name == CODEX_PROVIDER_NAME:
        return True
    return bool(base_url and "chatgpt.com/backend-api/codex" in base_url)


def apply_codex_credentials(
    services: Any,
    paths: PathLayout,
    cred: ChatGPTCredentials | CodexOAuthCredentials,
    *,
    models: list[dict[str, Any]] | None = None,
    set_active: bool = True,
) -> int:
    """Bind credentials before discovery, retaining the last catalog on failure.

    GGwork: a Codex device-code login (``access`` / ``account_id`` keys) goes to
    :func:`apply_codex_device_credentials`; *models* and *set_active* apply only there.
    """
    if "access" in cred and "access_token" not in cred:
        return apply_codex_device_credentials(
            services,
            paths,
            cast(CodexOAuthCredentials, cred),
            models=models,
            set_active=set_active,
        )
    cred = cast(ChatGPTCredentials, cred)
    save_credentials(paths, cred)
    row = services.provider_repo.get_by_name(CODEX_PROVIDER_NAME)
    # Reauthorization replaces account-specific headers, not user settings.
    try:
        previous = json.loads(row.extra_json or "{}") if row else {}
    except json.JSONDecodeError:
        previous = {}
    settings = {
        key: previous[key]
        for key in ("display_name", "default_model", "stream_usage")
        if isinstance(previous, dict) and key in previous
    }
    extra_json = json.dumps(
        {
            **settings,
            "auth_mode": CHATGPT_PLAN_AUTH_MODE,
            "chatgpt_email": cred.get("email", ""),
            "chatgpt_client_id": cred.get("client_id", ""),
        }
    )
    if row is None:
        pid = services.provider_repo.create(
            name=CODEX_PROVIDER_NAME,
            kind="openai",
            base_url=CHATGPT_PLAN_BASE_URL,
            api_key=cred["access_token"],
            extra_json=extra_json,
            models_json="[]",
            note="Sign in with ChatGPT",
        )
    else:
        services.provider_repo.update(
            row.id,
            kind="openai",
            base_url=CHATGPT_PLAN_BASE_URL,
            api_key=cred["access_token"],
            extra_json=extra_json,
            enabled=True,
        )
        pid = row.id
    return int(pid)


def sync_refreshed_codex_api_key(services: Any, paths: PathLayout, access_token: str) -> None:
    row = services.provider_repo.get_by_name(CODEX_PROVIDER_NAME)
    if row is not None:
        services.provider_repo.update(row.id, api_key=access_token)


# ---------------------------------------------------------------------------
# GGwork: Codex (ChatGPT) device-code login, see ``codex_oauth``
# ---------------------------------------------------------------------------

# Verified with a ChatGPT account on 2026-10-16. Listed first whenever the account offers
# it, because the first model becomes the global default when nothing else is usable
# (the catalog's top-priority model can still be rejected for some accounts).
CODEX_PREFERRED_MODEL = "gpt-6-astra"

# Used when the account's model catalog cannot be fetched.
CODEX_FALLBACK_MODELS = [
    {"id": "gpt-6-astra", "name": "GPT-6-Astra", "enabled": True, "input": ["text", "image"]},
    {"id": "gpt-6-sol", "name": "GPT-6-Sol", "enabled": True, "input": ["text", "image"]},
    {"id": "gpt-6-luna", "name": "GPT-6-Luna", "enabled": True, "input": ["text", "image"]},
]


def _preferred_first(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    preferred = [m for m in models if m.get("id") == CODEX_PREFERRED_MODEL]
    return preferred + [m for m in models if m.get("id") != CODEX_PREFERRED_MODEL]


def _has_usable_default(services: Any) -> bool:
    """True when agents already resolve a model without relying on the Codex provider."""
    store = ProviderStore(services.provider_repo)
    name, model = services.settings_repo.get_active_model()
    if name and model and store.is_model_ref_usable(f"{name}/{model}"):
        return True
    return any(row.name != CODEX_PROVIDER_NAME for row in store.iter_usable_rows())


def apply_codex_device_credentials(
    services: Any,
    paths: PathLayout,
    cred: CodexOAuthCredentials,
    *,
    models: list[dict[str, Any]] | None = None,
    set_active: bool = True,
) -> int:
    """Create or update the ``openai-codex`` row for a device-code login. Returns provider id.

    *models* is the account's catalog from ``fetch_codex_models``; ``None`` falls back to
    ``CODEX_FALLBACK_MODELS``. With *set_active*, the global default model is set to the
    first Codex model only when no usable default exists — an existing default, or another
    usable provider that agents already fall back to, is left alone.
    """
    save_codex_token(paths, cred)
    account_id = cred.get("account_id", "")
    extra_json = json.dumps({"headers": build_codex_headers(account_id)})
    model_list = _preferred_first(models or CODEX_FALLBACK_MODELS)
    models_json = json.dumps(model_list)
    row = services.provider_repo.get_by_name(CODEX_PROVIDER_NAME)
    if row is None:
        pid = services.provider_repo.create(
            name=CODEX_PROVIDER_NAME,
            kind="openai",
            base_url=CODEX_BASE_URL,
            api_key=cred["access"],
            extra_json=extra_json,
            models_json=models_json,
            note="ChatGPT OAuth (Codex)",
        )
    else:
        services.provider_repo.update(
            row.id,
            kind="openai",
            base_url=CODEX_BASE_URL,
            api_key=cred["access"],
            extra_json=extra_json,
            models_json=models_json,
            enabled=True,
        )
        pid = row.id
    if set_active and not _has_usable_default(services):
        services.settings_repo.set_active_model(CODEX_PROVIDER_NAME, model_list[0]["id"])
    return int(pid)
