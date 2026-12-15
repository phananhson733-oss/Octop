"""tests/unit/agents/test_execute_env.py"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path

import pytest

from octop.infra.agents.workspace.execute_env import (
    SHELL_ENV_ALLOW_EXPERT_PREFIX,
    SHELL_ENV_ALLOW_VAR,
    allowlisted_shell_env,
    apply_shell_env_allowlist,
    harden_process_environ,
    inject_agent_execute_env,
)
from octop.infra.db.repos.agents import AgentRow
from octop.infra.utils.env_file import save_env_file
from octop.infra.utils.paths import PathLayout


def _row(agent_id: str = "a1") -> AgentRow:
    return AgentRow(
        id=1,
        agent_id=agent_id,
        user_id=1,
        name="test",
        description=None,
        persona_mbti=None,
        default_model=None,
        system_prompt=None,
        enabled=1,
        config_json=None,
        last_state=None,
        last_error=None,
        created_at=0,
        updated_at=0,
    )


def test_inject_local_shell_uses_octop_auth_for_new_layout(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    paths = PathLayout(tmp_path)
    paths.ensure_root()
    save_env_file(paths.root / "env", {"GLOBAL_KEY": "global"})

    ws = paths.ensure_agent_workspace("agent-1")
    (ws / ".env").write_text("AGENT_KEY=agent\n", encoding="utf-8")

    spec = inject_agent_execute_env(
        {"type": "local_shell", "root_dir": "/", "virtual_mode": True},
        paths=paths,
        row=_row("agent-1"),
        workspace_dir=ws,
        cfg={"system_files_path": ".octop"},
    )
    env = spec["env"]
    assert env["OCTOP_AGENT_ID"] == "agent-1"
    assert env["OCTOP_TCCLI_PROFILE"] == "octop-1"
    assert (ws / ".octop" / "auth").is_dir()
    assert env["OCTOP_AUTH_DIR"] == str(ws / ".octop" / "auth")
    assert env["OCTOP_HOME"] == str(paths.root)
    assert env["OCTOP_SKILLS_DIR"] == str(ws / ".octop" / "skills")
    assert "GLOBAL_KEY" not in env
    assert "AGENT_KEY" not in env
    assert spec["inherit_env"] is True


def test_inject_legacy_layout_keeps_root_octop_auth(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    paths = PathLayout(tmp_path)
    paths.ensure_root()
    ws = paths.ensure_agent_workspace("agent-legacy")

    spec = inject_agent_execute_env(
        {"type": "local_shell", "root_dir": "/", "virtual_mode": True},
        paths=paths,
        row=_row("agent-legacy"),
        workspace_dir=ws,
        cfg={},
    )
    assert (ws / ".octop-auth").is_dir()
    assert spec["env"]["OCTOP_AUTH_DIR"] == str(ws / ".octop-auth")


def test_inject_keeps_legacy_auth_when_tokens_already_there(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    paths = PathLayout(tmp_path)
    paths.ensure_root()
    ws = paths.ensure_agent_workspace("agent-mig")
    legacy = ws / ".octop-auth"
    legacy.mkdir()
    (legacy / "token.json").write_text("{}", encoding="utf-8")

    spec = inject_agent_execute_env(
        {"type": "local_shell", "root_dir": "/", "virtual_mode": True},
        paths=paths,
        row=_row("agent-mig"),
        workspace_dir=ws,
        cfg={"system_files_path": ".octop"},
    )
    assert spec["env"]["OCTOP_AUTH_DIR"] == str(legacy)


def test_inject_composite_default_local_shell(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    paths = PathLayout(tmp_path)
    paths.ensure_root()
    ws = paths.ensure_agent_workspace("agent-c")

    spec = inject_agent_execute_env(
        {
            "type": "composite",
            "default": {"type": "local_shell", "root_dir": "/", "virtual_mode": True},
            "routes": {},
        },
        paths=paths,
        row=_row("agent-c"),
        workspace_dir=ws,
        cfg={"system_files_path": ".octop"},
    )
    assert spec["default"]["env"]["OCTOP_AGENT_ID"] == "agent-c"
    assert spec["default"]["env"]["OCTOP_AUTH_DIR"] == str(ws / ".octop" / "auth")
    assert spec["default"]["inherit_env"] is True


def test_inject_scoped_root_uses_agent_facing_auth_paths(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    paths = PathLayout(tmp_path)
    paths.ensure_root()
    root = tmp_path / "scoped"
    root.mkdir()
    ws = root / ".octop" / "workspaces" / "agent-s"
    ws.mkdir(parents=True)
    cfg = {
        "system_files_path": ".octop",
        "workspace_dir": "/.octop/workspaces/agent-s",
        "backend": {
            "type": "local_shell",
            "root_dir": str(root),
            "virtual_mode": True,
        },
    }

    spec = inject_agent_execute_env(
        {"type": "local_shell", "root_dir": str(root), "virtual_mode": True},
        paths=paths,
        row=_row("agent-s"),
        workspace_dir=ws,
        cfg=cfg,
    )
    env = spec["env"]
    assert (ws / ".octop" / "auth").is_dir()
    assert env["OCTOP_AUTH_DIR"] == "/.octop/workspaces/agent-s/.octop/auth"
    assert env["OCTOP_SKILLS_DIR"] == "/.octop/workspaces/agent-s/.octop/skills"


def test_inject_docker_only_sets_platform_defaults(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    paths = PathLayout(tmp_path)
    paths.ensure_root()
    save_env_file(paths.root / "env", {"GLOBAL_KEY": "global"})
    ws = paths.ensure_agent_workspace("agent-2")

    spec = inject_agent_execute_env(
        {"type": "docker"},
        paths=paths,
        row=_row("agent-2"),
        workspace_dir=ws,
        cfg={"system_files_path": ".octop"},
    )
    env = spec["env"]
    assert env["OCTOP_AGENT_ID"] == "agent-2"
    assert env["OCTOP_AUTH_DIR"] == str(ws / ".octop" / "auth")
    assert spec["environment"]["OCTOP_TCCLI_PROFILE"] == "octop-1"
    assert "GLOBAL_KEY" not in env


# --- shell env allowlist -------------------------------------------------------

_EXPERT = "01TESTEXPERT"


def _expert_row(published_expert_id: str | None = None) -> AgentRow:
    return dataclasses.replace(_row("agent-1"), published_expert_id=published_expert_id)


def _shell_spec(tmp_path: Path, row: AgentRow, **spec: object) -> dict:
    paths = PathLayout(tmp_path)
    paths.ensure_root()
    ws = paths.ensure_agent_workspace(row.agent_id)
    return inject_agent_execute_env(
        {"type": "local_shell", "root_dir": "/", "virtual_mode": True, **spec},
        paths=paths,
        row=row,
        workspace_dir=ws,
        cfg={"system_files_path": ".octop"},
    )


def _secret_env(monkeypatch) -> None:
    monkeypatch.setenv("DB_URL_SECRET", "postgres://u:p@h/db")
    monkeypatch.setenv("ASR_API_KEY", "asr-secret")
    monkeypatch.setenv("BLOG_TOKEN", "blog-secret")
    monkeypatch.setenv("TOOL_THREADS", "4")
    monkeypatch.setenv("LC_ALL", "C.UTF-8")


def test_shell_env_allowlist_off_keeps_inherit(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    monkeypatch.delenv(SHELL_ENV_ALLOW_VAR, raising=False)
    _secret_env(monkeypatch)
    spec = _shell_spec(tmp_path, _expert_row(_EXPERT))
    assert spec["inherit_env"] is True
    assert "DB_URL_SECRET" not in spec["env"]
    assert allowlisted_shell_env(_EXPERT) is None


def test_shell_env_allowlist_base_only(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    monkeypatch.setenv(SHELL_ENV_ALLOW_VAR, "-")
    _secret_env(monkeypatch)
    spec = _shell_spec(tmp_path, _expert_row(_EXPERT), inherit_env=True)
    env = spec["env"]
    assert spec["inherit_env"] is False
    assert env["PATH"] == os.environ["PATH"]
    assert env["LC_ALL"] == "C.UTF-8"
    assert env["OCTOP_AGENT_ID"] == "agent-1"
    for name in ("DB_URL_SECRET", "ASR_API_KEY", "BLOG_TOKEN", "TOOL_THREADS", SHELL_ENV_ALLOW_VAR):
        assert name not in env


def test_shell_env_allowlist_global_and_expert_extras(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    monkeypatch.setenv(SHELL_ENV_ALLOW_VAR, "TOOL_*, not-a-name")
    monkeypatch.setenv(f"{SHELL_ENV_ALLOW_EXPERT_PREFIX}{_EXPERT}", "ASR_API_KEY")
    _secret_env(monkeypatch)

    clip = _shell_spec(tmp_path, _expert_row(_EXPERT))["env"]
    assert clip["TOOL_THREADS"] == "4"
    assert clip["ASR_API_KEY"] == "asr-secret"
    assert "BLOG_TOKEN" not in clip
    assert "DB_URL_SECRET" not in clip

    other = _shell_spec(tmp_path, _expert_row("01OTHER"))["env"]
    assert other["TOOL_THREADS"] == "4"
    assert "ASR_API_KEY" not in other

    plain = _shell_spec(tmp_path, _expert_row(None))["env"]
    assert "ASR_API_KEY" not in plain


def test_shell_env_allowlist_spec_env_and_identity_win(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    monkeypatch.setenv(SHELL_ENV_ALLOW_VAR, "OCTOP_AGENT_ID")
    monkeypatch.setenv("OCTOP_AGENT_ID", "spoofed")
    spec = _shell_spec(tmp_path, _expert_row(_EXPERT), env={"PATH": "/custom/bin", "MINE": "1"})
    assert spec["env"]["PATH"] == "/custom/bin"
    assert spec["env"]["MINE"] == "1"
    assert spec["env"]["OCTOP_AGENT_ID"] == "agent-1"


def test_shell_env_allowlist_leaves_docker_alone(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    monkeypatch.setenv(SHELL_ENV_ALLOW_VAR, "-")
    _secret_env(monkeypatch)
    paths = PathLayout(tmp_path)
    paths.ensure_root()
    ws = paths.ensure_agent_workspace("agent-1")
    spec = inject_agent_execute_env(
        {"type": "docker", "image": "x"},
        paths=paths,
        row=_expert_row(_EXPERT),
        workspace_dir=ws,
    )
    assert "inherit_env" not in spec
    assert "PATH" not in spec["env"]


def test_shell_env_allowlist_covers_string_specs(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    monkeypatch.setenv(SHELL_ENV_ALLOW_VAR, "-")
    _secret_env(monkeypatch)
    paths = PathLayout(tmp_path)
    paths.ensure_root()
    ws = paths.ensure_agent_workspace("agent-1")
    row = _expert_row(_EXPERT)

    plain = inject_agent_execute_env("local_shell", paths=paths, row=row, workspace_dir=ws)
    assert plain["type"] == "local_shell"
    assert plain["inherit_env"] is False
    assert "DB_URL_SECRET" not in plain["env"]
    assert plain["env"]["OCTOP_AGENT_ID"] == "agent-1"

    composite = inject_agent_execute_env(
        {"type": "composite", "default": "local_shell", "routes": {}},
        paths=paths,
        row=row,
        workspace_dir=ws,
    )
    assert composite["default"]["inherit_env"] is False
    assert "DB_URL_SECRET" not in composite["default"]["env"]


def test_shell_env_allowlist_string_spec_untouched_when_off(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv(SHELL_ENV_ALLOW_VAR, raising=False)
    assert apply_shell_env_allowlist("local_shell", _EXPERT) == "local_shell"
    spec = {"type": "local_shell", "root_dir": "/"}
    assert apply_shell_env_allowlist(spec, _EXPERT) is spec


def test_apply_shell_env_allowlist_for_fallback_backends(monkeypatch) -> None:
    monkeypatch.setenv(SHELL_ENV_ALLOW_VAR, "-")
    monkeypatch.setenv(f"{SHELL_ENV_ALLOW_EXPERT_PREFIX}{_EXPERT}", "ASR_API_KEY")
    _secret_env(monkeypatch)

    spec = apply_shell_env_allowlist({"type": "local_shell", "env": {"MINE": "1"}}, _EXPERT)
    assert spec["inherit_env"] is False
    assert spec["env"]["MINE"] == "1"
    assert spec["env"]["ASR_API_KEY"] == "asr-secret"
    assert "DB_URL_SECRET" not in spec["env"]

    composite = apply_shell_env_allowlist(
        {"type": "composite", "default": {"type": "local_shell"}, "routes": {}}, None
    )
    assert composite["default"]["inherit_env"] is False
    assert "ASR_API_KEY" not in composite["default"]["env"]

    nested = apply_shell_env_allowlist(
        {
            "type": "composite",
            "default": {"type": "composite", "default": "local_shell", "routes": {}},
            "routes": {},
        },
        None,
    )
    assert nested["default"]["default"]["inherit_env"] is False
    assert "DB_URL_SECRET" not in nested["default"]["default"]["env"]

    storage = {"type": "filesystem", "root_dir": "/x"}
    assert apply_shell_env_allowlist(storage, _EXPERT) is storage


def test_harden_process_environ_off_without_allowlist(monkeypatch) -> None:
    monkeypatch.delenv(SHELL_ENV_ALLOW_VAR, raising=False)
    assert harden_process_environ() is False


posix_only = pytest.mark.skipif(os.name != "posix", reason="runs /bin/sh env")


@posix_only
def test_shell_env_allowlist_reaches_harness_execute(tmp_path: Path, monkeypatch) -> None:
    from octop_harness.backends.local_shell import HarnessLocalShellBackend

    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    monkeypatch.setenv(SHELL_ENV_ALLOW_VAR, "-")
    _secret_env(monkeypatch)
    spec = _shell_spec(tmp_path, _expert_row(_EXPERT))
    ws = tmp_path / "agents" / "agent-1"
    backend = HarnessLocalShellBackend(
        root_dir=str(ws),
        workspace_dir=str(ws),
        virtual_mode=False,
        env=spec["env"],
        inherit_env=spec["inherit_env"],
    )
    result = backend.execute("env")
    names = {line.split("=", 1)[0] for line in str(result.output).splitlines() if "=" in line}
    assert "OCTOP_AGENT_ID" in names
    assert "PATH" in names
    assert not names & {"DB_URL_SECRET", "ASR_API_KEY", "BLOG_TOKEN"}


def test_shell_user_marker_per_expert(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    monkeypatch.delenv("OCTOP_SHELL_RUN_AS", raising=False)
    assert "OCTOP_SHELL_UID" not in _shell_spec(tmp_path, _expert_row(_EXPERT))["env"]
    monkeypatch.setenv("OCTOP_SHELL_RUN_AS", "10001:10001")
    monkeypatch.setenv(f"OCTOP_SHELL_RUN_AS_EXPERT_{_EXPERT}", "10002")
    monkeypatch.setenv(SHELL_ENV_ALLOW_VAR, "-")
    assert _shell_spec(tmp_path, _expert_row(_EXPERT))["env"]["OCTOP_SHELL_UID"] == "10002"
    assert _shell_spec(tmp_path, _expert_row(None))["env"]["OCTOP_SHELL_UID"] == "10001"
    # The spec cannot pick its own uid: Octop's value wins over the spec env.
    spec = _shell_spec(tmp_path, _expert_row(None), env={"OCTOP_SHELL_UID": "0"})
    assert spec["env"]["OCTOP_SHELL_UID"] == "10001"


@pytest.mark.parametrize(
    "spec",
    ["local_shell", {"type": "composite", "default": "local_shell", "routes": {}}],
)
def test_shell_user_marker_for_string_specs_without_allowlist(
    tmp_path: Path, monkeypatch, spec: object
) -> None:
    monkeypatch.setenv("OCTOP_HOME", str(tmp_path))
    monkeypatch.delenv(SHELL_ENV_ALLOW_VAR, raising=False)
    monkeypatch.setenv("OCTOP_SHELL_RUN_AS", "10001:10001")
    monkeypatch.setenv(f"OCTOP_SHELL_RUN_AS_EXPERT_{_EXPERT}", "10002")
    row = _expert_row(_EXPERT)
    paths = PathLayout(tmp_path)
    paths.ensure_root()
    ws = paths.ensure_agent_workspace(row.agent_id)
    out = inject_agent_execute_env(
        spec, paths=paths, row=row, workspace_dir=ws, cfg={"system_files_path": ".octop"}
    )
    shell = out["default"] if out.get("type") == "composite" else out
    assert shell["env"]["OCTOP_SHELL_UID"] == "10002"
