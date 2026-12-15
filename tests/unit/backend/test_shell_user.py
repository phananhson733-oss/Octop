"""Agent shells as a dedicated non-root user (``OCTOP_SHELL_RUN_AS``)."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
from octop_harness.backends.local_shell import HarnessLocalShellBackend

from octop.infra.backend import shell_user
from octop.infra.backend.shell_user import (
    SHELL_UID_ENV,
    ShellUserConfig,
    ShellUserError,
    prepare_shell_filesystem,
    shell_uid_for_agent,
    shell_user_config,
    wrap_shell_call,
)

posix_only = pytest.mark.skipif(os.name != "posix", reason="POSIX ownership and modes")

_SETPRIV = "/fake/setpriv"


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch):
    """Module state as ``install_shell_user`` leaves it on a working Linux host."""

    def install(config: ShellUserConfig, refusal: str | None = None) -> ShellUserConfig:
        monkeypatch.setattr(shell_user, "_CONFIG", config)
        monkeypatch.setattr(shell_user, "_SETPRIV", _SETPRIV)
        monkeypatch.setattr(shell_user, "_REFUSAL", refusal)
        shell_user._patch_shell_modules()
        return config

    yield install
    shell_user._reset_for_tests()


def test_config_off_when_unset() -> None:
    assert shell_user_config({}) is None
    assert shell_user_config({"OCTOP_SHELL_RUN_AS": "  "}) is None


def test_config_parses_ids_experts_home_and_shared_dirs(tmp_path: Path) -> None:
    config = shell_user_config(
        {
            "OCTOP_SHELL_RUN_AS": "10001:10001",
            "OCTOP_SHELL_RUN_AS_EXPERT_01CLIP": "10002",
            "OCTOP_SHELL_RUN_AS_EXPERT_01PICK": " 10003 ",
            "OCTOP_SHELL_SHARED_DIRS": "/var/tmp/short-drama, /srv/extra",
        },
        octop_home=tmp_path,
    )
    assert config is not None
    assert (config.uid, config.gid) == (10001, 10001)
    assert config.expert_uids == {"01CLIP": 10002, "01PICK": 10003}
    assert config.uids == {10001, 10002, 10003}
    assert config.uid_for_expert("01CLIP") == 10002
    assert config.uid_for_expert("other") == 10001
    assert config.uid_for_expert(None) == 10001
    assert config.home_base == tmp_path / "shell-home"
    assert config.home_for(10002) == tmp_path / "shell-home" / "10002"
    assert config.shared_dirs == (Path("/var/tmp/short-drama"), Path("/srv/extra"))


def test_config_explicit_home(tmp_path: Path) -> None:
    config = shell_user_config(
        {"OCTOP_SHELL_RUN_AS": "10001:10001", "OCTOP_SHELL_HOME": str(tmp_path / "h")}
    )
    assert config is not None
    assert config.home_base == tmp_path / "h"


@pytest.mark.parametrize(
    "env",
    [
        {"OCTOP_SHELL_RUN_AS": "10001"},
        {"OCTOP_SHELL_RUN_AS": "0:10001"},
        {"OCTOP_SHELL_RUN_AS": "10001:0"},
        {"OCTOP_SHELL_RUN_AS": "shell:shell"},
        {"OCTOP_SHELL_RUN_AS": "4294967295:10001"},
        {"OCTOP_SHELL_RUN_AS": "10001:4294967295"},
        {"OCTOP_SHELL_RUN_AS": "65535:10001"},
        {"OCTOP_SHELL_RUN_AS": "10001:10001", "OCTOP_SHELL_RUN_AS_EXPERT_X": "4294967295"},
        {"OCTOP_SHELL_RUN_AS": "10001:10001", "OCTOP_SHELL_RUN_AS_EXPERT_X": "0"},
        {"OCTOP_SHELL_RUN_AS": "10001:10001", "OCTOP_SHELL_RUN_AS_EXPERT_X": "-5"},
    ],
)
def test_config_rejects_root_and_malformed_ids(env: dict[str, str]) -> None:
    with pytest.raises(ShellUserError):
        shell_user_config(env)


def test_shell_uid_for_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OCTOP_SHELL_RUN_AS", raising=False)
    assert shell_uid_for_agent("01CLIP") is None
    monkeypatch.setenv("OCTOP_SHELL_RUN_AS", "10001:10001")
    monkeypatch.setenv("OCTOP_SHELL_RUN_AS_EXPERT_01CLIP", "10002")
    assert shell_uid_for_agent("01CLIP") == 10002
    assert shell_uid_for_agent(None) == 10001
    monkeypatch.setenv("OCTOP_SHELL_RUN_AS", "0:0")
    assert shell_uid_for_agent("01CLIP") is None


_FLAGS = [_SETPRIV, "--no-new-privs", "--inh-caps=-all", "--ambient-caps=-all", "--"]


def _assert_drop(kwargs: dict[str, Any], uid: int, gid: int) -> None:
    """The uid switch happens in the forked child, before exec (no loader runs as root)."""
    assert kwargs["user"] == uid
    assert kwargs["group"] == gid
    assert kwargs["extra_groups"] == []


def test_wrap_shell_command_drops_to_agent_uid(installed, tmp_path: Path) -> None:
    installed(ShellUserConfig(10001, 10001, {"01CLIP": 10002}, home_base=tmp_path / "home"))
    argv, kwargs = wrap_shell_call(
        "echo hi",
        {"shell": True, "env": {"PATH": "/bin", SHELL_UID_ENV: "10002"}, "cwd": "/w"},
    )
    # The directory change happens after the uid switch (env runs as the shell user).
    assert argv == [*_FLAGS, "/usr/bin/env", "--chdir=/w", "/bin/sh", "-c", "echo hi"]
    _assert_drop(kwargs, 10002, 10001)
    assert "shell" not in kwargs
    assert kwargs["cwd"] == "/"
    assert kwargs["env"]["HOME"] == str(tmp_path / "home" / "10002")
    assert kwargs["env"][SHELL_UID_ENV] == "10002"


@pytest.mark.parametrize("marker", [None, "", "0", "10009", "abc"])
def test_wrap_falls_back_to_default_uid(installed, marker: str | None) -> None:
    installed(ShellUserConfig(10001, 10001, {"01CLIP": 10002}))
    env = {"PATH": "/bin"} if marker is None else {"PATH": "/bin", SHELL_UID_ENV: marker}
    _, kwargs = wrap_shell_call("id", {"shell": True, "env": env})
    _assert_drop(kwargs, 10001, 10001)
    assert kwargs["env"][SHELL_UID_ENV] == "10001"


def test_wrap_argument_list(installed) -> None:
    installed(ShellUserConfig(10001, 10001))
    argv, kwargs = wrap_shell_call(["bwrap", "--ro-bind", "/", "/"], {"env": {}})
    assert argv == [*_FLAGS, "bwrap", "--ro-bind", "/", "/"]
    assert kwargs["cwd"] == "/"
    _assert_drop(kwargs, 10001, 10001)


def test_wrap_moves_loader_variables_past_setpriv(installed) -> None:
    """``LD_PRELOAD`` and friends must not act on setpriv before it sets no_new_privs."""
    installed(ShellUserConfig(10001, 10001))
    env = {"PATH": "/bin", "LD_PRELOAD": "/w/x.so", "GCONV_PATH": "/w/g", "LANG": "C.UTF-8"}
    argv, kwargs = wrap_shell_call("id", {"shell": True, "env": env, "cwd": Path("/w")})
    assert argv == [
        *_FLAGS,
        "/usr/bin/env",
        "--chdir=/w",
        "GCONV_PATH=/w/g",
        "LD_PRELOAD=/w/x.so",
        "/bin/sh",
        "-c",
        "id",
    ]
    assert "LD_PRELOAD" not in kwargs["env"]
    assert "GCONV_PATH" not in kwargs["env"]
    assert kwargs["env"]["LANG"] == "C.UTF-8"


def test_wrap_refuses_when_unavailable(installed) -> None:
    installed(ShellUserConfig(10001, 10001), refusal="needs Linux")
    with pytest.raises(ShellUserError, match="needs Linux"):
        wrap_shell_call("id", {"shell": True, "env": {}})


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(subprocess, name)

    def run(self, args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, b"ran\n", b"")


def test_harness_execute_goes_through_setpriv(installed, monkeypatch, tmp_path: Path) -> None:
    import octop_harness.backends.local_shell as local_shell

    recorder = _Recorder()
    monkeypatch.setattr(local_shell, "subprocess", recorder)
    installed(ShellUserConfig(10001, 10001, {"01CLIP": 10002}, home_base=tmp_path / "home"))
    backend = HarnessLocalShellBackend(
        root_dir=str(tmp_path),
        workspace_dir=str(tmp_path),
        virtual_mode=False,
        env={SHELL_UID_ENV: "10002"},
        inherit_env=False,
    )
    response = backend.execute("whoami")
    assert response.exit_code == 0
    assert response.output.strip() == "ran"
    argv, kwargs = recorder.calls[0]
    assert argv == [*_FLAGS, "/usr/bin/env", f"--chdir={tmp_path}", "/bin/sh", "-c", "whoami"]
    _assert_drop(kwargs, 10002, 10001)
    assert "shell" not in kwargs
    assert kwargs["cwd"] == "/"
    assert kwargs["env"]["HOME"] == str(tmp_path / "home" / "10002")


def test_harness_execute_refused_never_runs(installed, monkeypatch, tmp_path: Path) -> None:
    import octop_harness.backends.local_shell as local_shell

    recorder = _Recorder()
    monkeypatch.setattr(local_shell, "subprocess", recorder)
    installed(ShellUserConfig(10001, 10001), refusal="needs setpriv")
    backend = HarnessLocalShellBackend(
        root_dir=str(tmp_path), workspace_dir=str(tmp_path), virtual_mode=False
    )
    response = backend.execute("id")
    assert response.exit_code != 0
    assert "agent shell refused: needs setpriv" in response.output
    assert recorder.calls == []


def test_install_off_leaves_shell_modules_alone(monkeypatch, tmp_path: Path) -> None:
    import octop_harness.backends.local_shell as local_shell

    monkeypatch.delenv("OCTOP_SHELL_RUN_AS", raising=False)
    before = local_shell.subprocess
    try:
        assert shell_user.install_shell_user(tmp_path) is None
        assert local_shell.subprocess is before
    finally:
        shell_user._reset_for_tests()


def test_install_misconfigured_aborts(monkeypatch, tmp_path: Path) -> None:
    """A malformed value stops the server: no shell or file tool runs unconfined."""
    monkeypatch.setenv("OCTOP_SHELL_RUN_AS", "root:root")
    try:
        with pytest.raises(ShellUserError):
            shell_user.install_shell_user(tmp_path)
    finally:
        shell_user._reset_for_tests()


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="non-root POSIX host")
def test_install_as_non_root_refuses(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OCTOP_SHELL_RUN_AS", "10001:10001")
    try:
        assert shell_user.install_shell_user(tmp_path) is not None
        with pytest.raises(ShellUserError, match="refused"):
            wrap_shell_call("id", {"shell": True, "env": {}})
    finally:
        shell_user._reset_for_tests()


@posix_only
def test_prepare_shell_filesystem(tmp_path: Path, monkeypatch) -> None:
    # Own uid/gid so the test needs no root; the logic is the same for other ids.
    uid, gid = os.getuid(), os.getgid()
    home = tmp_path / "octop"
    workspace = home / "agents" / "A1" / "inbound"
    workspace.mkdir(parents=True)
    (workspace / "clip.mp4").write_bytes(b"x")
    os.chmod(workspace / "clip.mp4", 0o644)
    os.chmod(workspace, 0o755)
    shared = tmp_path / "short-drama" / "drama-1"
    shared.mkdir(parents=True)
    os.chmod(shared, 0o755)
    (home / "plugins").mkdir()
    os.chmod(home / "plugins", 0o755)
    (home / "logs").mkdir()
    os.chmod(home / "logs", 0o755)
    (home / "config.json").write_text("{}")
    os.chmod(home / "config.json", 0o644)
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(outside, shared / "link")
    config = ShellUserConfig(
        uid, gid, home_base=home / "shell-home", shared_dirs=(tmp_path / "short-drama",)
    )
    monkeypatch.setattr(os, "umask", lambda mask: 0o022)  # keep the test process umask
    prepare_shell_filesystem(config, home)

    for directory in (home / "agents", workspace, tmp_path / "short-drama", shared):
        mode = os.stat(directory).st_mode
        assert mode & stat.S_ISGID, directory
        assert mode & stat.S_IWGRP, directory
    assert os.stat(workspace / "clip.mp4").st_mode & stat.S_IWGRP
    assert not os.stat(workspace / "clip.mp4").st_mode & stat.S_IXGRP
    assert not os.stat(outside).st_mode & stat.S_ISGID  # symlink not followed
    assert stat.S_IMODE(os.stat(home / "logs").st_mode) == 0o750
    assert stat.S_IMODE(os.stat(home / "config.json").st_mode) == 0o640
    assert stat.S_IMODE(os.stat(home / "plugins").st_mode) == 0o755
    user_home = home / "shell-home" / str(uid)
    assert stat.S_IMODE(os.stat(user_home).st_mode) == 0o2700
    assert stat.S_IMODE(os.stat(home / "shell-home").st_mode) == 0o751
    # Idempotent; what the file tools wrote into the home (as root) becomes the
    # shell group's, the home itself stays closed to the group.
    (user_home / "nested").mkdir()
    (user_home / "nested" / "cfg.toml").write_text("x")
    os.chmod(user_home / "nested" / "cfg.toml", 0o644)
    os.chmod(user_home / "nested", 0o755)
    prepare_shell_filesystem(config, home)
    assert stat.S_IMODE(os.stat(user_home).st_mode) == 0o2700
    assert os.stat(user_home / "nested").st_mode & stat.S_IWGRP
    assert os.stat(user_home / "nested" / "cfg.toml").st_mode & stat.S_IWGRP
    assert stat.S_IMODE(os.stat(home / "shell-home").st_mode) == 0o751


@posix_only
def test_prepare_creates_missing_shared_roots(tmp_path: Path, monkeypatch) -> None:
    uid, gid = os.getuid(), os.getgid()
    home = tmp_path / "octop"
    home.mkdir()
    missing = tmp_path / "short-drama"
    config = ShellUserConfig(uid, gid, home_base=home / "shell-home", shared_dirs=(missing,))
    monkeypatch.setattr(os, "umask", lambda mask: 0o022)
    prepare_shell_filesystem(config, home)
    for directory in (home / "agents", missing):
        mode = os.stat(directory).st_mode
        assert mode & stat.S_ISGID and mode & stat.S_IWGRP, directory


@posix_only
def test_prepare_refuses_symlinked_shared_root(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "octop"
    home.mkdir()
    link = tmp_path / "short-drama"
    os.symlink(tmp_path / "elsewhere", link)
    config = ShellUserConfig(
        os.getuid(), os.getgid(), home_base=home / "shell-home", shared_dirs=(link,)
    )
    monkeypatch.setattr(os, "umask", lambda mask: 0o022)
    with pytest.raises(ShellUserError, match="symlink"):
        prepare_shell_filesystem(config, home)


@posix_only
def test_refresh_closes_entries_created_after_install(
    installed, tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "octop"
    (home / "agents").mkdir(parents=True)
    os.chmod(home / "agents", 0o755)
    installed(ShellUserConfig(10001, 10001, home_base=home / "shell-home"))
    (home / "octop.db").write_text("")
    os.chmod(home / "octop.db", 0o644)
    shell_user.refresh_octop_home_privacy(home)
    assert stat.S_IMODE(os.stat(home / "octop.db").st_mode) == 0o640
    assert stat.S_IMODE(os.stat(home / "agents").st_mode) == 0o755  # workspaces stay reachable
