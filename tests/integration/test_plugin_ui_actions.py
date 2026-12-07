"""Plugin pages run plugin ``UI_ACTIONS`` as the signed-in user (POST /api/plugins/{id}/actions/{action})."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Any

from tests.support.auth import TEST_PASSWORD, bearer, create_user, login

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "plugins" / "ui-actions"
_PATH = "/api/plugins/ui-actions/actions"


def _zip() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path in _FIXTURE.rglob("*"):
            if path.is_file() and "__pycache__" not in path.parts:
                zf.write(path, arcname=f"ui-actions/{path.relative_to(_FIXTURE).as_posix()}")
    return buf.getvalue()


async def _install(client: Any, auth: dict[str, str]) -> None:
    r = await client.post(
        "/api/plugins/upload",
        files={"file": ("ui-actions.zip", _zip(), "application/zip")},
        data={"force": "true"},
        headers=auth,
    )
    assert r.status_code == 200, r.text


async def test_action_gets_the_session_user_not_the_body(env: Any) -> None:
    client, _srv, admin = env
    await _install(client, admin)
    await create_user(client, admin, username="gaoxuan")
    auth = bearer(await login(client, username="gaoxuan"))
    r = await client.post(
        f"{_PATH}/whoami", headers=auth, json={"args": {"username": "admin", "n": 3}}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["caller"]["username"] == "gaoxuan"
    assert body["caller"]["is_admin"] is False
    assert body["args"] == {"username": "admin", "n": 3}

    r = await client.post(f"{_PATH}/later", headers=auth, json={})
    assert r.json() == {"async": True, "username": "gaoxuan"}


async def test_unknown_plugin_or_action_and_anonymous_calls_are_refused(env: Any) -> None:
    client, _srv, admin = env
    await _install(client, admin)
    assert (await client.post(f"{_PATH}/nope", headers=admin, json={})).status_code == 404
    assert (
        await client.post("/api/plugins/no-such-plugin/actions/whoami", headers=admin, json={})
    ).status_code == 404
    assert (await client.post(f"{_PATH}/whoami", json={})).status_code == 401


async def test_failures_inside_the_plugin_do_not_leak_details(env: Any) -> None:
    client, _srv, admin = env
    await _install(client, admin)
    r = await client.post(f"{_PATH}/boom", headers=admin, json={})
    assert r.status_code == 500
    assert "secret detail" not in r.text
    assert (await client.post(f"{_PATH}/not_a_dict", headers=admin, json={})).status_code == 500


async def test_roles_without_the_plugin_ui_grant_cannot_run_actions(env: Any) -> None:
    client, _srv, admin = env
    await _install(client, admin)
    role = await client.post(
        "/api/users/roles",
        headers=admin,
        json={
            "user_role_name": "No plugin UI",
            "permissions": [],
            "policies": [{"name": "allowed_plugin_ui", "value": json.dumps([])}],
        },
    )
    assert role.status_code == 201, role.text
    user = await client.post(
        "/api/users",
        headers=admin,
        json={
            "username": "blocked",
            "password": TEST_PASSWORD,
            "role": role.json()["user_role_id"],
        },
    )
    assert user.status_code == 201, user.text
    auth = bearer(await login(client, username="blocked"))
    assert (await client.post(f"{_PATH}/whoami", headers=auth, json={})).status_code == 403
