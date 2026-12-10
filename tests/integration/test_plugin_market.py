from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path
from typing import Any

import pytest

from octop.infra.market import clear_market_cache

_ECHO_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "plugins" / "echo-tool"


@pytest.fixture(autouse=True)
def _no_network_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("octop.infra.agents.plugins.manager.install_dependencies", lambda _: None)


@pytest.fixture(autouse=True)
def _empty_portal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OCTOP_PORTAL_ORIGIN", "")
    clear_market_cache()


async def test_list_market_unavailable_without_portal(env: Any) -> None:
    client, _srv, auth = env
    response = await client.get("/api/plugins/market", headers=auth)
    assert response.status_code == 502, response.text
    assert response.json()["error"]["code"] == "PLUGIN_MARKET_FAILED"


async def test_market_requires_plugin_market_permission(env_admin_alice: Any) -> None:
    client, _srv, _admin_auth, alice_auth = env_admin_alice
    listed = await client.get("/api/plugins/market", headers=alice_auth)
    assert listed.status_code == 403, listed.text
    installed = await client.post(
        "/api/plugins/market/any-plugin/install",
        headers=alice_auth,
    )
    assert installed.status_code == 403, installed.text


def _echo_zip_files() -> dict[str, tuple[str, bytes, str]]:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path in _ECHO_FIXTURE.rglob("*"):
            if path.is_file():
                zf.write(path, arcname=f"echo-tool/{path.relative_to(_ECHO_FIXTURE).as_posix()}")
    return {"file": ("echo-tool.zip", buf.getvalue(), "application/zip")}


async def test_installed_plugin_ui_files_revalidate(env: Any) -> None:
    client, srv, auth = env
    r = await client.post("/api/plugins/upload", files=_echo_zip_files(), headers=auth)
    assert r.status_code == 200, r.text
    plugin_id = r.json()["id"]

    # Installed plugin files keep their URL across reinstalls: browsers must revalidate
    installed = await client.get(f"/api/plugins/{plugin_id}/ui/plugin.yaml", headers=auth)
    assert installed.status_code == 200, installed.text
    assert installed.headers["cache-control"] == "no-cache"
    revalidated = await client.get(
        f"/api/plugins/{plugin_id}/ui/plugin.yaml",
        headers={**auth, "If-None-Match": installed.headers["etag"]},
    )
    assert revalidated.status_code == 304
    assert srv.plugin_manager is not None
    manifest_file = srv.plugin_manager.plugin_dir(plugin_id) / "plugin.yaml"
    stat = manifest_file.stat()
    os.utime(manifest_file, (stat.st_atime, stat.st_mtime + 60))  # what a reinstall does
    changed = await client.get(
        f"/api/plugins/{plugin_id}/ui/plugin.yaml",
        headers={**auth, "If-None-Match": installed.headers["etag"]},
    )
    assert changed.status_code == 200
    assert changed.headers["etag"] != installed.headers["etag"]
