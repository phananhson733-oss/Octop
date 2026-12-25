"""Enforce a role's ``api_scope`` policy (``octop.infra.users.api_scope``).

An account whose role has a scope may call only the routes listed for it here;
everything else under ``/api`` answers 403, and every ``/api`` WebSocket is
closed before it is accepted. JWT-exempt routes (login, health, i18n) are not
affected. Route-level checks such as ``allowed_plugin_ui`` still apply on top.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

from octop.api.deps import (
    extract_raw_token,
    is_jwt_exempt_path,
    resolve_user_from_token_async,
)
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.users.api_scope import (
    API_SCOPE_CONSULTANT,
    API_SCOPE_WORKBENCH,
    role_api_scope,
)

_Route = tuple[str, re.Pattern[str]]


def _route(method: str, pattern: str) -> _Route:
    return method, re.compile(pattern)


# Own account, session and preferences (language, sidebar layout), the host
# capability flags the shell reads on load, the plugin list (filtered by
# ``allowed_plugin_ui``), the plugin pages' files, and the server timezone the
# pages format dates with.
_SIGN_OUT = _route("POST", r"/api/auth/logout")
_ACCOUNT: tuple[_Route, ...] = (
    _route("GET", r"/api/auth/me"),
    _route("PATCH", r"/api/auth/me"),
    _route("POST", r"/api/auth/change-password"),
    _route("POST", r"/api/auth/me/avatar"),
    _route("DELETE", r"/api/auth/me/avatar"),
    _route("GET", r"/api/preferences"),
    _route("PATCH", r"/api/preferences"),
    _route("GET", r"/api/settings/capabilities"),
    _SIGN_OUT,
)
# A route with an ``agent`` group is allowed only on the account's own agents.
_AGENT = r"/api/agents/(?P<agent>[^/]+)"
_THREAD = _AGENT + r"/threads/[^/]+"
_UPLOAD = _AGENT + r"/upload/chunked/[^/]+"
# Chat with its own experts (threads, uploads into its own workspace) and the SEO
# workbench, where the ``seo`` permission and ``seo_access`` decide the rest. Nothing
# else: workspace files, scheduled jobs, repository, browser, connector, team and plugin
# action routes run code on the host or reach other accounts' data whatever the
# permissions say.
_CONSULTANT: tuple[_Route, ...] = (
    *_ACCOUNT,
    _route("GET", r"/api/plugins"),
    _route("GET", r"/api/settings/(timezone|upload|hitl)"),
    # What the chat page reads on load: the models the account may pick (names only),
    # the default model, the slash-command list and two feature flags.
    _route("GET", r"/api/providers/(resolved|active-model)"),
    _route("GET", r"/api/slash/commands"),
    _route("GET", r"/api/knowledge-bases/capability"),
    _route("GET", r"/api/voice/active"),
    _route("GET", r"/api/agents"),
    _route("GET", _AGENT),
    _route("GET", _AGENT + r"/(avatar|status)"),
    _route("POST", _AGENT + r"/(read|start)"),
    _route("GET", _AGENT + r"/chat/welcome"),
    _route("POST", _AGENT + r"/chat/hitl/resume"),
    _route("GET", _AGENT + r"/threads"),
    _route("POST", _AGENT + r"/threads"),
    _route("PATCH", _AGENT + r"/session"),
    _route("GET", _THREAD + r"/(history|context-usage|execution)"),
    _route("POST", _THREAD + r"/(read|cancel|fork)"),
    _route("PATCH", _THREAD),
    _route("DELETE", _THREAD),
    _route("POST", _AGENT + r"/upload"),
    _route("POST", _AGENT + r"/upload/chunked"),
    _route("GET", _UPLOAD),
    _route("DELETE", _UPLOAD),
    _route("PUT", _UPLOAD + r"/chunks/\d+"),
    _route("POST", _UPLOAD + r"/complete"),
    *(_route(method, r"/api/seo/.+") for method in ("GET", "POST", "PUT", "PATCH", "DELETE")),
)
_ROUTES: dict[str, tuple[_Route, ...]] = {
    API_SCOPE_WORKBENCH: (
        *_ACCOUNT,
        _route("GET", r"/api/plugins"),
        _route("GET", r"/api/plugins/[^/]+/ui/.+"),
        _route("GET", r"/api/settings/timezone"),
    ),
    API_SCOPE_CONSULTANT: _CONSULTANT,
}
# ``/api`` WebSockets a scope may open; every other one is closed for its accounts.
_SOCKETS: dict[str, tuple[re.Pattern[str], ...]] = {
    API_SCOPE_CONSULTANT: (
        re.compile(r"/api/notifications/ws"),
        re.compile(_AGENT + r"/chat/ws"),
    ),
}


# Any signed-in account may read any portrait (shared conversations show each sender);
# a scoped account has no conversations, so it reads only its own.
_OWN_AVATAR = re.compile(r"/api/users/(\d+)/avatar")


def scope_allows(
    scope: str,
    method: str,
    path: str,
    user_id: int | None = None,
    owns_agent: Callable[[str], bool] | None = None,
) -> bool:
    """Whether ``scope`` reaches the route. An unknown scope may only sign out.

    A route naming an agent also needs ``owns_agent`` to say the account owns it;
    without the callback such routes are refused.
    """
    method = "GET" if method == "HEAD" else method
    avatar = _OWN_AVATAR.fullmatch(path)
    if scope in _ROUTES and method == "GET" and avatar is not None:
        return user_id is not None and avatar.group(1) == str(user_id)
    for allowed, pattern in _ROUTES.get(scope, (_SIGN_OUT,)):
        found = pattern.fullmatch(path) if method == allowed else None
        if found is not None:
            return _owned(found, owns_agent)
    return False


def socket_allows(scope: str, path: str, owns_agent: Callable[[str], bool] | None = None) -> bool:
    """Whether ``scope`` may open the ``/api`` WebSocket at ``path``."""
    for pattern in _SOCKETS.get(scope, ()):
        found = pattern.fullmatch(path)
        if found is not None:
            return _owned(found, owns_agent)
    return False


def _owned(found: re.Match[str], owns_agent: Callable[[str], bool] | None) -> bool:
    agent = found.groupdict().get("agent")
    if agent is None:
        return True
    return owns_agent is not None and owns_agent(agent)


def agent_owner_check(server: Any, user: Any) -> Callable[[str], bool]:
    """``owns_agent`` for the account ``user``. Blocking: call it in an executor."""

    def owns(agent_id: str) -> bool:
        assert server.services is not None
        row = server.services.agent_repo.get(agent_id)
        return row is not None and row.user_id == user.id

    return owns


# Chat attachments a scope may open: the route and the query parameter naming the file.
# Only a relative path under the agent's ``inbound/`` (uploads) or ``outbound/`` (replies).
_ATTACHMENTS: dict[str, tuple[tuple[re.Pattern[str], str], ...]] = {
    API_SCOPE_CONSULTANT: (
        (re.compile(_AGENT + r"/media/preview"), "source"),
        (re.compile(_AGENT + r"/workspace/download"), "path"),
    ),
}
_ATTACHMENT_DIRS = frozenset({"inbound", "outbound"})


def attachment_allows(
    scope: str,
    method: str,
    path: str,
    query: list[tuple[str, str]],
    owns_agent: Callable[[str], bool] | None = None,
) -> bool:
    """Whether ``scope`` may open the chat attachment this GET names.

    ``query`` is the request's own parse (``request.query_params.multi_items()``), the
    one the route reads its parameters from, so both see the same file name.
    """
    if ("GET" if method == "HEAD" else method) != "GET":
        return False
    for pattern, param in _ATTACHMENTS.get(scope, ()):
        found = pattern.fullmatch(path)
        if found is None:
            continue
        names = [name for name, _value in query]
        values = [value for name, value in query if name == param]
        if len(values) != 1 or "as_user" in names:
            return False
        return _attachment_path(values[0]) and _owned(found, owns_agent)
    return False


def _attachment_path(raw: str) -> bool:
    if (
        ":" in raw
        or raw.startswith(("/", "\\"))
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)
    ):
        return False
    parts = raw.replace("\\", "/").split("/")
    return (
        len(parts) >= 2
        and parts[0] in _ATTACHMENT_DIRS
        and all(part not in ("", ".", "..") for part in parts)
    )


def assert_attachment_param(scope: str | None, value: str) -> None:
    """In the route, refuse a scoped account a file name outside its attachments.

    The middleware already checked the query; this checks the value the route was given,
    so the two parses cannot disagree.
    """
    if scope is not None and not _attachment_path(value):
        raise forbidden()


def request_scope(
    server: Any,
    user: Any,
    method: str,
    path: str,
    query: list[tuple[str, str]] | None = None,
) -> str | None:
    """The account's scope, after refusing a request outside it. Blocking (database)."""
    scope = scope_of(server, user)
    if scope is None:
        return None
    owns = agent_owner_check(server, user)
    if not scope_allows(scope, method, path, user.id, owns) and not attachment_allows(
        scope, method, path, query or [], owns
    ):
        raise forbidden()
    return scope


def scope_of(server: Any, user: Any) -> str | None:
    assert server.services is not None
    return role_api_scope(server.services.db, user)


def forbidden() -> OctopError:
    return OctopError(ErrorCode.FORBIDDEN, "not available to this account", status=403)


# Real clients send one token, sometimes twice (query and header). Each one costs
# a database lookup before the route runs, so a handshake with more is refused.
_MAX_CREDENTIALS = 3
# An open socket re-checks its account at most this often, on the next message it
# receives, so moving an account into a scoped role also cuts its open sockets.
_RECHECK_SECONDS = 30.0


class WebSocketScopeGuard:
    """Close ``/api`` WebSockets of scoped accounts; HTTP is checked in ``jwt_auth``.

    WebSocket routes authenticate inside their handlers, so this resolves the
    token itself (``token`` / ``access_token`` query parameter or a Bearer
    header). A missing or bad token is left to the route, which rejects it.
    Refusing before ``accept`` reaches the client as an HTTP 403 handshake reply.
    Once open, the socket is re-checked on traffic either way (see
    ``_RECHECK_SECONDS``) and closed with 4003 if the account became scoped.
    A scope may keep the sockets listed for it in ``_SOCKETS``.
    The desktop and mobile streams take their token from the first message
    instead; they also need the desktop / mobile permission keys.
    """

    def __init__(self, app: Any, server: Any) -> None:
        self.app = app
        self.server = server

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        path = scope.get("path", "")
        if (
            scope["type"] == "websocket"
            and path.startswith("/api/")
            and not is_jwt_exempt_path(path)
        ):
            tokens = _credentials(scope)
            if len(tokens) > _MAX_CREDENTIALS:
                await send({"type": "websocket.close", "code": 4003, "reason": "forbidden"})
                return
            users = await self._users(tokens)
            if await self._any_refused(users, path):
                await send({"type": "websocket.close", "code": 4003, "reason": "forbidden"})
                return
            if users:
                receive, send = self._rechecking([user.id for user in users], path, receive, send)
        await self.app(scope, receive, send)

    async def _users(self, tokens: list[str]) -> list[Any]:
        """The accounts behind the tokens that verify; a bad one is left to the route."""
        users = []
        for token in tokens:
            try:
                users.append(await resolve_user_from_token_async(self.server, token))
            except OctopError:
                continue
        return users

    async def _any_refused(self, users: list[Any], path: str) -> bool:
        loop = asyncio.get_running_loop()
        for user in users:
            if await loop.run_in_executor(None, self._refused, user, path):
                return True
        return False

    def _refused(self, user: Any, path: str) -> bool:
        scope = scope_of(self.server, user)
        if scope is None:
            return False
        return not socket_allows(scope, path, agent_owner_check(self.server, user))

    def _rechecking(
        self, user_ids: list[int], path: str, receive: Any, send: Any
    ) -> tuple[Any, Any]:
        """Re-check the account on traffic in either direction, at most every ``_RECHECK_SECONDS``.

        The accounts verified at the handshake are reloaded by id, so a token
        that has since expired does not stop the check. Both directions count:
        some sockets only push (the dashboard sends nothing on the
        notification socket). Once the guard closes the socket
        the route only sees a disconnect, and its own later sends (a farewell
        frame, its own close) are dropped, since the server would refuse them.
        """
        checked = time.monotonic()
        closed = False
        # Traffic in the other direction waits for a check in progress instead of
        # passing while it runs (the terminal reads and writes from two tasks).
        lock = asyncio.Lock()

        async def close_if_scoped() -> bool:
            nonlocal checked, closed
            async with lock:
                if closed or time.monotonic() - checked < _RECHECK_SECONDS:
                    return closed
                users = [self.server.user_manager.get_by_id(user_id) for user_id in user_ids]
                if await self._any_refused([u for u in users if u is not None], path):
                    closed = True
                    await send({"type": "websocket.close", "code": 4003, "reason": "forbidden"})
                checked = time.monotonic()
                return closed

        async def send_checked(message: dict[str, Any]) -> None:
            if message.get("type") == "websocket.send" and await close_if_scoped():
                return
            if not closed:
                await send(message)

        async def receive_checked() -> dict[str, Any]:
            if closed:
                return {"type": "websocket.disconnect", "code": 4003}
            message: dict[str, Any] = await receive()
            if message.get("type") == "websocket.receive" and await close_if_scoped():
                return {"type": "websocket.disconnect", "code": 4003}
            return message

        return receive_checked, send_checked


def _credentials(scope: dict[str, Any]) -> list[str]:
    """Every token the request carries, in any place a WebSocket route reads one.

    Routes differ (query only, Bearer first, last repeated parameter wins), so
    the guard checks them all: a bad first token must not wave a good second
    one through.
    """
    query = parse_qs(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
    tokens = [*query.get("token", []), *query.get("access_token", [])]
    for name, value in scope.get("headers") or []:
        if name.lower() == b"authorization":
            bearer = extract_raw_token(authorization=value.decode("latin-1"))
            if bearer:
                tokens.append(bearer)
    return list(dict.fromkeys(t.strip() for t in tokens if t.strip()))
