"""Install the echo-tool fixture plugin through the HTTP upload route."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any

ECHO_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "plugins" / "echo-tool"


async def upload_echo_plugin(client: Any, admin: dict[str, str]) -> str:
    """Upload the fixture as an admin and return its plugin id.

    The plugin market lists a remote portal catalog, which tests cannot reach.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path in ECHO_FIXTURE.rglob("*"):
            if path.is_file():
                zf.write(path, arcname=f"echo-tool/{path.relative_to(ECHO_FIXTURE).as_posix()}")
    files = {"file": ("echo-tool.zip", buf.getvalue(), "application/zip")}
    uploaded = await client.post("/api/plugins/upload", files=files, headers=admin)
    assert uploaded.status_code == 200, uploaded.text
    return str(uploaded.json()["id"])
