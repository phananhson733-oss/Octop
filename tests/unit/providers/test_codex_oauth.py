"""Unit tests for Sign in with ChatGPT (SIWC) OAuth helpers."""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlparse, urlsplit

import httpx
import pytest

from octop.infra.agents.providers.codex_apply import (
    CHATGPT_PLAN_AUTH_MODE,
    CODEX_FALLBACK_MODELS,
    CODEX_PROVIDER_NAME,
    apply_codex_credentials,
    is_chatgpt_plan_row,
)
from octop.infra.agents.providers.codex_callback import LoopbackCallbackServer
from octop.infra.agents.providers.codex_oauth import (
    AGENT_NAME_HINT,
    CHATGPT_PLAN_BASE_URL,
    DYNAMIC_CLIENT_ID,
    PLAN_USAGE_SCOPE,
    RESOURCE,
    ChatGPTCredentials,
    ChatGPTOAuthError,
    ChatGPTOAuthRefreshError,
    CodexOAuthCredentials,
    CodexOAuthDeviceCodeError,
    build_codex_headers,
    callback_uri,
    complete_authorization,
    credentials_file,
    exchange_device_code,
    fetch_codex_models,
    get_valid_access_token,
    legacy_token_file,
    load_credentials,
    load_or_create_host_id,
    new_authorization_request,
    parse_callback,
    parse_chatgpt_model_catalog,
    pkce_challenge,
    plan_usage_enabled,
    poll_device_token,
    refresh_credentials,
    request_device_code,
    revoke_and_sign_out,
    save_codex_token,
    save_credentials,
)
from octop.infra.utils.paths import PathLayout


def _paths(tmp_path: Path) -> PathLayout:
    return PathLayout(tmp_path)


def _json_response(status: int, payload: dict[str, object]) -> httpx.Response:
    return httpx.Response(status, json=payload)


def test_host_id_is_created_once_and_reused(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    first = load_or_create_host_id(paths)
    second = load_or_create_host_id(paths)
    assert first == second
    assert first.startswith("urn:uuid:")


def test_first_time_authorize_url_uses_dynamic_registration(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    req = new_authorization_request(paths, redirect_uri=callback_uri(1455))
    assert req.is_registration is True

    parsed = urlsplit(req.authorize_url())
    params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    assert parsed.scheme == "https"
    assert parsed.netloc == "auth.openai.com"
    assert parsed.path == "/api/accounts/authorize"
    assert params["client_id"] == DYNAMIC_CLIENT_ID
    assert params["agent_name_hint"] == AGENT_NAME_HINT
    assert "ext_agent_host_id" not in params
    assert params["redirect_uri"] == "http://127.0.0.1:1455/auth/callback"

    req.send_host_id = True
    with_host = {k: v[0] for k, v in parse_qs(urlsplit(req.authorize_url()).query).items()}
    assert with_host["ext_agent_host_id"] == req.host_id
    assert params["resource"] == RESOURCE
    assert params["response_type"] == "code"
    assert params["code_challenge_method"] == "S256"
    assert params["code_challenge"] == pkce_challenge(req.code_verifier)
    scopes = set(params["scope"].split())
    assert {
        "openid",
        "profile",
        "email",
        "offline_access",
        "resource.invoke",
        PLAN_USAGE_SCOPE,
    } <= scopes
    assert "id_token_hint" not in params
    assert "login_hint" not in params


def test_returning_authorize_url_reuses_issued_client_and_hints(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    save_credentials(
        paths,
        ChatGPTCredentials(
            email="alice@example.com",
            subject="sub-123",
            client_id="oaiapp_issued",
            id_token="old-id-token",
        ),
    )
    req = new_authorization_request(paths, redirect_uri=callback_uri(54321), force_consent=True)
    assert req.is_registration is False
    params = {k: v[0] for k, v in parse_qs(urlsplit(req.authorize_url()).query).items()}
    assert params["client_id"] == "oaiapp_issued"
    assert "agent_name_hint" not in params
    assert params["id_token_hint"] == "old-id-token"
    assert params["login_hint"] == "alice@example.com"
    assert params["prompt"] == "consent"


def test_complete_authorization_registration_saves_credentials_and_clears_legacy(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    legacy_token_file(paths).write_text('{"access": "old"}', encoding="utf-8")
    req = new_authorization_request(paths, redirect_uri=callback_uri(1455))

    token_body = {
        "access_token": "at-new",
        "refresh_token": "rt-new",
        "id_token": "id-new",
        "token_type": "Bearer",
        "expires_in": 3600,
        "scope": "chatgpt.tokens.use.direct email offline_access openid profile resource.invoke",
    }

    def fake_post(url: str, data: dict[str, str]) -> httpx.Response:
        assert url == "https://auth.openai.com/api/accounts/oauth/token"
        assert data["grant_type"] == "authorization_code"
        assert data["client_id"] == "oaiapp_42"
        assert data["code"] == "code-xyz"
        assert data["code_verifier"] == req.code_verifier
        assert data["redirect_uri"] == req.redirect_uri
        assert data["resource"] == RESOURCE
        return _json_response(200, token_body)

    with (
        mock.patch("octop.infra.agents.providers.codex_oauth._post_form", side_effect=fake_post),
        mock.patch(
            "octop.infra.agents.providers.codex_oauth.validate_id_token",
            return_value={
                "sub": "user-sub-1",
                "email": "alice@example.com",
                "iss": "https://auth.openai.com",
            },
        ),
    ):
        cred = complete_authorization(
            paths,
            req,
            {"code": "code-xyz", "state": req.state, "client_id": "oaiapp_42"},
        )

    assert cred["client_id"] == "oaiapp_42"
    assert cred["access_token"] == "at-new"
    assert cred["refresh_token"] == "rt-new"
    assert cred["email"] == "alice@example.com"
    assert plan_usage_enabled(cred) is True
    assert credentials_file(paths).exists()
    assert not legacy_token_file(paths).exists()


def test_complete_authorization_rejects_state_and_missing_plan_scope(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    req = new_authorization_request(paths, redirect_uri=callback_uri(1455))

    with pytest.raises(ChatGPTOAuthError) as exc:
        complete_authorization(paths, req, {"code": "c", "state": "wrong", "client_id": "oaiapp_1"})
    assert exc.value.code == "state_mismatch"

    with pytest.raises(ChatGPTOAuthError) as exc:
        complete_authorization(paths, req, {"error": "access_denied", "state": req.state})
    assert exc.value.code == "access_denied"

    with pytest.raises(ChatGPTOAuthError) as exc:
        complete_authorization(
            paths, req, {"code": "c", "state": req.state, "client_id": DYNAMIC_CLIENT_ID}
        )
    assert exc.value.code == "registration_incomplete"

    token_body = {
        "access_token": "at-id-only",
        "refresh_token": "rt-id-only",
        "id_token": "id-only",
        "expires_in": 3600,
        "scope": "openid profile email",
    }
    with (
        mock.patch(
            "octop.infra.agents.providers.codex_oauth._post_form",
            return_value=_json_response(200, token_body),
        ),
        mock.patch(
            "octop.infra.agents.providers.codex_oauth.validate_id_token",
            return_value={"sub": "sub-1", "email": "alice@example.com"},
        ),
        pytest.raises(ChatGPTOAuthError) as exc,
    ):
        complete_authorization(
            paths, req, {"code": "c", "state": req.state, "client_id": "oaiapp_1"}
        )
    assert exc.value.code == "plan_usage_not_granted"
    saved = load_credentials(paths)
    assert saved is not None
    assert saved["client_id"] == "oaiapp_1"
    assert plan_usage_enabled(saved) is False


def test_complete_authorization_retains_issued_client_id_on_invalid_grant(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    req = new_authorization_request(paths, redirect_uri=callback_uri(1455))
    with (
        mock.patch(
            "octop.infra.agents.providers.codex_oauth._post_form",
            return_value=_json_response(400, {"error": "invalid_grant"}),
        ),
        pytest.raises(ChatGPTOAuthError) as exc,
    ):
        complete_authorization(
            paths, req, {"code": "expired", "state": req.state, "client_id": "oaiapp_kept"}
        )
    assert exc.value.code == "invalid_grant"
    saved = load_credentials(paths)
    assert saved is not None
    assert saved["client_id"] == "oaiapp_kept"
    assert "access_token" not in saved
    next_req = new_authorization_request(paths, redirect_uri=callback_uri(1455))
    assert next_req.is_registration is False
    assert next_req.client_id == "oaiapp_kept"


def test_refresh_credentials_rotates_and_handles_invalid_grant(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    initial = ChatGPTCredentials(
        email="alice@example.com",
        subject="sub-1",
        client_id="oaiapp_1",
        ext_agent_host_id=load_or_create_host_id(paths),
        access_token="at-1",
        refresh_token="rt-1",
        expires_at=int(time.time() * 1000) - 1000,
        scopes=[PLAN_USAGE_SCOPE],
    )
    save_credentials(paths, initial)

    def fake_refresh(url: str, data: dict[str, str]) -> httpx.Response:
        assert data == {
            "grant_type": "refresh_token",
            "client_id": "oaiapp_1",
            "refresh_token": "rt-1",
            "resource": RESOURCE,
        }
        return _json_response(
            200,
            {"access_token": "at-2", "refresh_token": "rt-2", "expires_in": 3600},
        )

    with mock.patch(
        "octop.infra.agents.providers.codex_oauth._post_form", side_effect=fake_refresh
    ):
        updated = refresh_credentials(paths, initial)
    assert updated["access_token"] == "at-2"
    assert updated["refresh_token"] == "rt-2"

    with (
        mock.patch(
            "octop.infra.agents.providers.codex_oauth._post_form",
            return_value=_json_response(400, {"error": "invalid_grant"}),
        ),
        pytest.raises(ChatGPTOAuthRefreshError) as exc,
    ):
        refresh_credentials(paths, updated)
    assert exc.value.reason == "reauth_required"
    after = load_credentials(paths)
    assert after is not None
    assert after["client_id"] == "oaiapp_1"
    assert "access_token" not in after
    assert "refresh_token" not in after


def test_revoke_and_sign_out_keeps_client_registration(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    save_credentials(
        paths,
        ChatGPTCredentials(
            email="alice@example.com",
            subject="sub-1",
            client_id="oaiapp_1",
            access_token="at-1",
            refresh_token="rt-1",
            id_token="id-1",
            scopes=[PLAN_USAGE_SCOPE],
        ),
    )
    posted: list[tuple[str, dict[str, str]]] = []

    def fake_post(url: str, data: dict[str, str]) -> httpx.Response:
        posted.append((url, data))
        return httpx.Response(200)

    with (
        mock.patch(
            "octop.infra.agents.providers.codex_oauth.oidc_configuration",
            return_value={"revocation_endpoint": "https://auth.openai.com/oauth/revoke"},
        ),
        mock.patch("octop.infra.agents.providers.codex_oauth._post_form", side_effect=fake_post),
    ):
        confirmed = revoke_and_sign_out(paths)

    assert confirmed is True
    assert posted == [
        (
            "https://auth.openai.com/oauth/revoke",
            {
                "token": "rt-1",
                "token_type_hint": "refresh_token",
                "client_id": "oaiapp_1",
            },
        )
    ]
    after = load_credentials(paths)
    assert after is not None
    assert after["client_id"] == "oaiapp_1"
    assert "access_token" not in after
    assert "id_token" not in after


def test_parse_chatgpt_model_catalog_filters_list_visibility() -> None:
    payload = {
        "models": [
            {"slug": "gpt-6.2-sol", "display_name": "GPT-6.2 Sol", "visibility": "list"},
            {"slug": "internal-hidden", "display_name": "Hidden", "visibility": "hide"},
            {"slug": "gpt-5.4", "display_name": "GPT-5.4", "visibility": "list"},
        ]
    }
    assert parse_chatgpt_model_catalog(payload) == [
        {"id": "gpt-6.2-sol", "name": "GPT-6.2 Sol"},
        {"id": "gpt-5.4", "name": "GPT-5.4"},
    ]


def test_parse_callback_accepts_full_url_or_query() -> None:
    assert parse_callback("http://127.0.0.1:1455/auth/callback?code=abc&state=xyz") == {
        "code": "abc",
        "state": "xyz",
    }
    assert parse_callback("?code=abc&state=xyz") == {"code": "abc", "state": "xyz"}


def test_apply_codex_credentials_writes_official_openai_base_url(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    created: dict[str, object] = {}
    active: list[tuple[str, str]] = []

    class FakeProviderRepo:
        def get_by_name(self, name: str) -> None:
            return None

        def create(self, **kwargs: object) -> int:
            created.update(kwargs)
            return 7

    class FakeSettingsRepo:
        def set_active_model(self, provider: str, model: str) -> None:
            active.append((provider, model))

    services = SimpleNamespace(provider_repo=FakeProviderRepo(), settings_repo=FakeSettingsRepo())
    cred = ChatGPTCredentials(
        email="alice@example.com",
        subject="sub-1",
        client_id="oaiapp_1",
        access_token="at-live",
        refresh_token="rt-live",
        scopes=[PLAN_USAGE_SCOPE],
    )
    pid = apply_codex_credentials(services, paths, cred)
    assert pid == 7
    assert created["name"] == CODEX_PROVIDER_NAME
    assert created["base_url"] == CHATGPT_PLAN_BASE_URL
    assert created["api_key"] == "at-live"
    extra = json.loads(str(created["extra_json"]))
    assert extra["auth_mode"] == CHATGPT_PLAN_AUTH_MODE
    assert "headers" not in extra
    assert is_chatgpt_plan_row(name="custom", base_url=CHATGPT_PLAN_BASE_URL, extra=extra) is True
    assert (
        is_chatgpt_plan_row(
            name="custom", base_url=CHATGPT_PLAN_BASE_URL, extra={"chatgpt_plan": True}
        )
        is True
    )
    assert (
        is_chatgpt_plan_row(
            name="custom", base_url="https://chatgpt.com/backend-api/codex", extra={}
        )
        is True
    )
    assert is_chatgpt_plan_row(name="custom", base_url=CHATGPT_PLAN_BASE_URL, extra={}) is False
    # Binding must not write a (soon stale) model list or pick an active model.
    assert json.loads(str(created["models_json"])) == []
    assert active == []


@pytest.mark.asyncio
async def test_loopback_callback_server_receives_params_and_closes() -> None:
    received: list[dict[str, str]] = []

    async def on_cb(params: dict[str, str]) -> tuple[bool, str, str | None]:
        received.append(params)
        return True, "", None

    server = await LoopbackCallbackServer.start(on_cb)
    try:
        async with httpx.AsyncClient() as client:
            not_found = await client.get(f"http://127.0.0.1:{server.port}/favicon.ico")
            assert not_found.status_code == 404
            resp = await client.get(
                f"{server.redirect_uri}?code=test-code&state=test-state&client_id=oaiapp_9"
            )
            assert resp.status_code == 200
            assert "Signed in with ChatGPT" in resp.text
    finally:
        await server.close()

    assert received == [{"code": "test-code", "state": "test-state", "client_id": "oaiapp_9"}]


# ---------------------------------------------------------------------------
# GGwork: Codex (ChatGPT) device-code login
# ---------------------------------------------------------------------------


class _LegacyResp:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> _LegacyResp:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def test_request_device_code_parses_response() -> None:
    payload = json.dumps(
        {"device_auth_id": "dev-1", "user_code": "ABCD-1234", "interval": 5}
    ).encode()

    def fake_urlopen(req: urllib.request.Request, timeout: float = 30) -> _LegacyResp:
        assert "deviceauth/usercode" in req.full_url
        return _LegacyResp(payload)

    with mock.patch("urllib.request.urlopen", fake_urlopen):
        info = request_device_code()

    assert info["device_auth_id"] == "dev-1"
    assert info["user_code"] == "ABCD-1234"
    assert info["interval_s"] == 5
    assert urlparse(info["verification_url"]).hostname == "auth.openai.com"


def test_request_device_code_normalizes_network_failures() -> None:
    def fake_urlopen(req: urllib.request.Request, timeout: float = 30) -> _LegacyResp:
        raise urllib.error.URLError("DNS lookup failed")

    with (
        mock.patch("urllib.request.urlopen", fake_urlopen),
        pytest.raises(CodexOAuthDeviceCodeError) as raised,
    ):
        request_device_code()

    assert raised.value.reason == "network_error"
    assert raised.value.upstream_status is None
    assert "DNS lookup failed" not in str(raised.value)


def test_request_device_code_preserves_upstream_http_status() -> None:
    def fake_urlopen(req: urllib.request.Request, timeout: float = 30) -> _LegacyResp:
        raise urllib.error.HTTPError(req.full_url, 503, "unavailable", {}, None)  # type: ignore[arg-type]

    with (
        mock.patch("urllib.request.urlopen", fake_urlopen),
        pytest.raises(CodexOAuthDeviceCodeError) as raised,
    ):
        request_device_code()

    assert raised.value.reason == "upstream_http_error"
    assert raised.value.upstream_status == 503


def test_poll_device_token_returns_none_while_pending() -> None:
    def fake_urlopen(req: urllib.request.Request, timeout: float = 30) -> _LegacyResp:
        raise urllib.error.HTTPError(req.full_url, 403, "pending", {}, None)  # type: ignore[arg-type]

    with mock.patch("urllib.request.urlopen", fake_urlopen):
        result = poll_device_token("dev-1", "ABCD-1234")

    assert result is None


def test_poll_device_token_returns_code_on_success() -> None:
    payload = json.dumps({"authorization_code": "auth-code", "code_verifier": "verifier"}).encode()

    def fake_urlopen(req: urllib.request.Request, timeout: float = 30) -> _LegacyResp:
        assert "deviceauth/token" in req.full_url
        return _LegacyResp(payload)

    with mock.patch("urllib.request.urlopen", fake_urlopen):
        result = poll_device_token("dev-1", "ABCD-1234")

    assert result == ("auth-code", "verifier")


def test_exchange_device_code_builds_credentials() -> None:
    payload = json.dumps(
        {"access_token": "access-tok", "refresh_token": "refresh-tok", "expires_in": 3600}
    ).encode()

    def fake_urlopen(req: urllib.request.Request, timeout: float = 30) -> _LegacyResp:
        assert req.full_url.endswith("/oauth/token")
        return _LegacyResp(payload)

    with mock.patch("urllib.request.urlopen", fake_urlopen):
        cred = exchange_device_code("auth-code", "verifier")

    assert cred["access"] == "access-tok"
    assert cred["refresh"] == "refresh-tok"


def test_build_codex_headers_includes_account_id() -> None:
    headers = build_codex_headers("acct-123")
    assert headers["originator"] == "openclaw"
    assert headers["chatgpt-account-id"] == "acct-123"
    assert "User-Agent" in headers


def test_codex_provider_constants() -> None:
    assert CODEX_PROVIDER_NAME == "openai-codex"
    ids = [m["id"] for m in CODEX_FALLBACK_MODELS]
    assert ids[0] == "gpt-6-astra"
    # Rejected by the ChatGPT backend for ChatGPT accounts since 2026-10.
    assert not {"gpt-5.4", "gpt-5.4-mini", "gpt-5.5"} & set(ids)


def _catalog_entry(slug: str, *, priority: int, visibility: str = "list") -> dict[str, object]:
    return {
        "slug": slug,
        "display_name": slug.upper(),
        "visibility": visibility,
        "priority": priority,
        "input_modalities": ["text", "image"],
    }


def test_fetch_codex_models_keeps_listed_models_by_priority() -> None:
    payload = json.dumps(
        {
            "models": [
                _catalog_entry("gpt-6-sol", priority=3),
                _catalog_entry("gpt-reserve", priority=4, visibility="hide"),
                _catalog_entry("gpt-6.1-sol", priority=1),
                _catalog_entry("gpt-6-astra", priority=2),
            ]
        }
    ).encode()
    seen: dict[str, object] = {}

    def fake_urlopen(req: urllib.request.Request, timeout: float = 30) -> _LegacyResp:
        seen["url"] = req.full_url
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        return _LegacyResp(payload)

    with mock.patch("urllib.request.urlopen", fake_urlopen):
        models = fetch_codex_models("access-tok", "acct-123")

    url = urlparse(str(seen["url"]))
    assert url.hostname == "chatgpt.com"
    assert url.path == "/backend-api/codex/models"
    assert "client_version=" in url.query
    headers = seen["headers"]
    assert isinstance(headers, dict)
    assert headers["authorization"] == "Bearer access-tok"
    assert headers["chatgpt-account-id"] == "acct-123"
    assert models == [
        {"id": "gpt-6.1-sol", "name": "GPT-6.1-SOL", "enabled": True, "input": ["text", "image"]},
        {"id": "gpt-6-astra", "name": "GPT-6-ASTRA", "enabled": True, "input": ["text", "image"]},
        {"id": "gpt-6-sol", "name": "GPT-6-SOL", "enabled": True, "input": ["text", "image"]},
    ]


def test_fetch_codex_models_keeps_each_models_efforts_and_default() -> None:
    sol = _catalog_entry("gpt-6.1-sol", priority=1)
    sol["default_reasoning_level"] = "low"
    sol["supported_reasoning_levels"] = [
        {"effort": "low", "description": "Fast"},
        {"effort": "medium", "description": "Balanced"},
        {"effort": "max", "description": "Deepest"},
    ]
    bare = _catalog_entry("gpt-6-astra", priority=2)
    payload = json.dumps({"models": [sol, bare]}).encode()

    with mock.patch("urllib.request.urlopen", lambda req, timeout=30: _LegacyResp(payload)):
        models = fetch_codex_models("access-tok", "acct-123")

    assert models is not None
    assert models[0]["reasoning_config"] == {
        "supported": True,
        "adapter": "openai_reasoning_effort",
        "toggle": False,
        "default_mode": "enabled",
        "efforts": ["low", "medium", "max"],
        "default_effort": "low",
    }
    # Without catalog levels, reasoning_capability's ChatGPT-login fallback applies.
    assert "reasoning_config" not in models[1]


@pytest.mark.parametrize(
    "failure",
    [
        urllib.error.HTTPError("https://chatgpt.com", 401, "unauthorized", {}, None),  # type: ignore[arg-type]
        urllib.error.URLError("DNS lookup failed"),
        http.client.IncompleteRead(b"{"),
        b"not json",
        json.dumps({"detail": "nope"}).encode(),
        json.dumps(
            {"models": [_catalog_entry("gpt-reserve", priority=4, visibility="hide")]}
        ).encode(),
    ],
)
def test_fetch_codex_models_returns_none_when_catalog_unusable(failure: object) -> None:
    def fake_urlopen(req: urllib.request.Request, timeout: float = 30) -> _LegacyResp:
        if isinstance(failure, Exception):
            raise failure
        assert isinstance(failure, bytes)
        return _LegacyResp(failure)

    with mock.patch("urllib.request.urlopen", fake_urlopen):
        assert fetch_codex_models("access-tok", "acct-123") is None


def test_access_token_falls_back_to_the_codex_device_login(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    expires = (int(time.time()) + 3600) * 1000
    save_codex_token(
        paths,
        CodexOAuthCredentials(access="codex-tok", refresh="r", expires=expires, account_id="a"),
    )
    assert get_valid_access_token(paths) == "codex-tok"


def test_access_token_prefers_a_chatgpt_session_over_the_device_login(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    expires = (int(time.time()) + 3600) * 1000
    save_codex_token(
        paths,
        CodexOAuthCredentials(access="codex-tok", refresh="r", expires=expires, account_id="a"),
    )
    save_credentials(
        paths,
        ChatGPTCredentials(client_id="client", access_token="siwc-tok", expires_at=expires),
    )
    assert get_valid_access_token(paths) == "siwc-tok"
