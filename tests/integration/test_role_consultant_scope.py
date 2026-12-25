"""``api_scope=consultant``: chat with one's own experts and the SEO workbench, nothing else."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from octop.api.middleware import api_scope
from tests.support.auth import bearer, login

_PASSWORD = "TestPass12"


async def _consultant(c: Any, srv: Any, auth: dict[str, str]) -> tuple[dict[str, str], str, str]:
    """A consultant account, its own agent id and an admin agent id."""
    role = await c.post(
        "/api/users/roles",
        headers=auth,
        json={
            "user_role_name": "外部·网站运营顾问",
            "permissions": ["experts", "seo"],
            "policies": [
                {"name": "api_scope", "value": "consultant"},
                {"name": "seo_access", "value": "read_only"},
            ],
        },
    )
    assert role.status_code == 201, role.text
    user = await c.post(
        "/api/users",
        headers=auth,
        json={
            "username": "consultant",
            "password": _PASSWORD,
            "role": role.json()["user_role_id"],
            "permissions": ["experts", "seo"],
        },
    )
    assert user.status_code == 201, user.text
    repos = srv.services.repos
    member = next(u.id for u in repos.user_repo.list() if u.username == "consultant")
    admin = next(u.id for u in repos.user_repo.list() if u.username != "consultant")
    repos.agent_repo.create(agent_id="mine", user_id=member, name="Site")
    repos.agent_repo.create(agent_id="theirs", user_id=admin, name="Internal")
    headers = bearer(await login(c, username="consultant", password=_PASSWORD))
    return headers, "mine", "theirs"


async def test_consultant_reaches_its_own_chat_and_the_seo_workbench_only(env):
    c, srv, auth = env
    me, mine, theirs = await _consultant(c, srv, auth)

    for path in (
        "/api/auth/me",
        "/api/preferences",
        "/api/settings/capabilities",
        "/api/settings/upload",
        "/api/agents",
        f"/api/agents/{mine}",
        f"/api/agents/{mine}/threads",
        "/api/seo/projects",
    ):
        ok = await c.get(path, headers=me)
        assert ok.status_code == 200, (path, ok.text)
    created = await c.post(f"/api/agents/{mine}/threads", headers=me, json={})
    assert created.status_code != 403, created.text

    # Another account's agent, and every route that runs code on the host or reads secrets.
    for method, path, body in (
        ("GET", f"/api/agents/{theirs}", None),
        ("GET", f"/api/agents/{theirs}/threads", None),
        ("POST", f"/api/agents/{theirs}/upload", None),
        ("GET", "/api/agents/missing/threads", None),
        ("POST", f"/api/agents/{mine}/cron", {"name": "x", "task_type": "script"}),
        ("POST", f"/api/agents/{mine}/cron/x/run-now", None),
        ("PUT", f"/api/agents/{mine}/workspace/file", {"path": ".git/config", "content": ""}),
        ("GET", f"/api/agents/{mine}/workspace/file", None),
        ("GET", f"/api/agents/{mine}/workspace/download", None),
        ("POST", f"/api/agents/{mine}/workspace/archive", None),
        ("POST", f"/api/agents/{mine}/git/stage", {"paths": ["."]}),
        ("GET", f"/api/agents/{mine}/git/diff", None),
        ("PATCH", f"/api/agents/{mine}", {"config": {}}),
        ("POST", "/api/agents", {"name": "x"}),
        ("GET", "/api/providers", None),
        ("GET", "/api/connector-instances", None),
        ("POST", "/api/teams", {"name": "x"}),
        ("GET", "/api/experts/published", None),
        ("GET", "/api/knowledge-bases", None),
        ("POST", "/api/plugins/x/actions/y", {}),
        ("GET", "/api/browser/harness-sessions", None),
        ("GET", "/api/users", None),
    ):
        denied = await c.request(method, path, headers=me, json=body)
        assert denied.status_code == 403, (method, path, denied.text)


def test_consultant_sockets_are_chat_with_its_own_agents_and_notifications():
    owns = {"mine"}.__contains__
    assert api_scope.socket_allows("consultant", "/api/notifications/ws", owns)
    assert api_scope.socket_allows("consultant", "/api/agents/mine/chat/ws", owns)
    assert not api_scope.socket_allows("consultant", "/api/agents/theirs/chat/ws", owns)
    assert not api_scope.socket_allows("consultant", "/api/agents/mine/chat/ws")
    for path in ("/api/browser-stream/ws", "/api/agents/mine/terminal/ws", "/api/stt-stream"):
        assert not api_scope.socket_allows("consultant", path, owns), path
    # The workbench scope keeps every socket closed.
    assert not api_scope.socket_allows("workbench", "/api/notifications/ws", owns)


async def test_the_guard_opens_only_the_consultants_allowed_sockets(monkeypatch):
    async def resolve(_server: Any, _token: str) -> Any:
        return SimpleNamespace(id=7, is_admin=False, role="r")

    monkeypatch.setattr(api_scope, "resolve_user_from_token_async", resolve)
    monkeypatch.setattr(api_scope, "scope_of", lambda _server, _user: "consultant")
    rows = {"mine": SimpleNamespace(user_id=7), "theirs": SimpleNamespace(user_id=1)}
    server = SimpleNamespace(services=SimpleNamespace(agent_repo=SimpleNamespace(get=rows.get)))
    reached: list[str] = []
    sent: list[dict[str, Any]] = []

    async def app(asgi_scope: dict[str, Any], _receive: Any, _send: Any) -> None:
        reached.append(asgi_scope["path"])

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    guard = api_scope.WebSocketScopeGuard(app, server=server)
    for path in (
        "/api/agents/mine/chat/ws",
        "/api/agents/theirs/chat/ws",
        "/api/browser-stream/ws",
        "/api/notifications/ws",
    ):
        ws = {"type": "websocket", "path": path, "query_string": b"token=t"}
        await guard(ws, None, send)
    assert reached == ["/api/agents/mine/chat/ws", "/api/notifications/ws"]
    assert [m["code"] for m in sent] == [4003, 4003]


async def test_a_consultants_agents_get_no_shell_plugins_or_host_paths(env):
    c, srv, auth = env
    _me, mine, theirs = await _consultant(c, srv, auth)
    registry = srv.app_runtime.agent_registry
    repos = srv.services.repos
    host_root = {"type": "local_shell", "root_dir": "/", "virtual_mode": True}
    for agent_id in (mine, theirs):
        repos.agent_repo.update_config(agent_id, config_json=json.dumps({"backend": host_root}))

    own = repos.agent_repo.get(mine)
    workspace = registry.resolve_workspace_dir(mine)
    assert registry._backend_spec_for_row(own)["root_dir"] == str(workspace)
    admins = repos.agent_repo.get(theirs)
    assert registry._backend_spec_for_row(admins)["root_dir"] == "/"

    plugin_tools = [("pick-tools", "pick_search")]
    confined = registry._scoped_tools_disabled(own, plugin_tools)
    assert {"execute", "task", "octop_api", "cronjob_create", "pick_search"} <= confined
    assert registry._scoped_tools_disabled(admins, plugin_tools) == set()


async def test_a_consultant_cannot_attach_connectors_to_a_turn(env):
    import pytest

    from octop.api.common.validators import validate_chat_mcp_servers
    from octop.infra.errors import OctopError

    c, srv, auth = env
    await _consultant(c, srv, auth)
    member = next(u.id for u in srv.services.repos.user_repo.list() if u.username == "consultant")
    assert await validate_chat_mcp_servers(srv, user_id=member, names=[]) == []
    with pytest.raises(OctopError) as refused:
        await validate_chat_mcp_servers(srv, user_id=member, names=["github"])
    assert refused.value.code == "FORBIDDEN"


def test_consultant_attachments_are_its_agents_inbound_and_outbound_files():
    owns = {"mine"}.__contains__
    preview = "/api/agents/mine/media/preview"
    download = "/api/agents/mine/workspace/download"
    from urllib.parse import parse_qsl

    def allowed(scope: str, method: str, path: str, query: str, owns: Any) -> bool:
        pairs = parse_qsl(query, keep_blank_values=True)
        return api_scope.attachment_allows(scope, method, path, pairs, owns)

    assert allowed(
        "consultant", "GET", preview, "source=inbound%2Fshot.png&mime_type=image%2Fpng", owns
    )
    assert allowed("consultant", "GET", download, "path=outbound/report.pdf", owns)
    # Upload names keep no-break spaces and emoji joiners.
    assert allowed("consultant", "GET", download, "path=inbound/a%C2%A0b%E2%80%8Dc.png", owns)
    for query in (
        "path=SOUL.md",
        "path=inbound",
        "path=inbound/../SOUL.md",
        "path=inbound/./a",
        "path=/etc/passwd",
        "path=file:///etc/passwd",
        "path=..%5Cinbound%5Ca",
        "path=inbound/a&path=SOUL.md",
        "path=inbound/a&as_user=1",
        "path=inbound/a%00",
        "path=inbound/a%0A",
        "",
    ):
        assert not allowed("consultant", "GET", download, query, owns), query
    assert not allowed(
        "consultant", "GET", "/api/agents/theirs/workspace/download", "path=inbound/a", owns
    )
    assert not allowed("consultant", "POST", download, "path=inbound/a", owns)
    assert not allowed("workbench", "GET", download, "path=inbound/a", owns)


async def test_the_server_opens_only_a_consultants_own_attachments(env):
    c, srv, auth = env
    me, mine, theirs = await _consultant(c, srv, auth)
    base = f"/api/agents/{mine}/workspace/download"
    reached = await c.get(base, headers=me, params={"path": "inbound/missing.txt"})
    assert reached.status_code != 403, reached.text
    for path, params in (
        (base, {"path": "SOUL.md"}),
        (base, {"path": "inbound/../SOUL.md"}),
        (f"/api/agents/{theirs}/workspace/download", {"path": "inbound/a.txt"}),
        (f"/api/agents/{mine}/workspace/file", {"path": "inbound/a.txt"}),
    ):
        refused = await c.get(path, headers=me, params=params)
        assert refused.status_code == 403, (path, params, refused.text)
