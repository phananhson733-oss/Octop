"""Run agent shell commands as a dedicated non-root user (opt-in, Linux only).

By default a ``local_shell`` command runs as the Octop process user. In a
container that is root, so a shell can read every secret file, the environment
of every other process (``/proc/<pid>/environ``) and rewrite code that the
server loads. When ``OCTOP_SHELL_RUN_AS=<uid>:<gid>`` is set:

* every ``local_shell`` command is started as that uid and gid with no
  supplementary groups (the switch happens in the forked child, before
  ``exec``), so it holds no capabilities, then through ``setpriv
  --no-new-privs`` so setuid programs cannot regain root;
* agents installed from published expert ``<id>`` run as
  ``OCTOP_SHELL_RUN_AS_EXPERT_<id>=<uid>`` instead (same gid), so one expert's
  shell cannot read another expert's shell environment while it runs;
* the shell gets its own writable ``HOME`` (``OCTOP_SHELL_HOME``, default
  ``<OCTOP_HOME>/shell-home``, one ``2700`` directory per uid);
* the Octop process umask becomes ``002`` and the agent workspaces plus
  ``OCTOP_SHELL_SHARED_DIRS`` are made group-owned by the shell gid with the
  setgid bit, so files that Octop or its plugins create there (as root) stay
  writable by the shell, and files the shell creates stay usable by Octop;
* top-level ``OCTOP_HOME`` entries other than ``agents``, ``plugins``,
  ``skills`` and the shell home lose their "other" permissions (``config.json``,
  ``env``, logs, connector logins, browser profiles, ...). Entries created
  later keep default permissions until the next start (``env`` is always
  written owner-only);
* the agent file tools (``read_file``, ``write_file``, ``edit_file``, ``ls``,
  ``glob``, ``grep``, uploads and downloads) only touch what the shell user
  could touch: see :mod:`octop.infra.backend.file_access_guard`.

If the gate is set but the user switch is impossible (not Linux, not root, no
``setpriv``), shell commands are refused rather than run as root. A malformed
value stops the server from starting.
"""

from __future__ import annotations

import importlib
import logging
import os
import re
import shutil
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SHELL_RUN_AS_VAR = "OCTOP_SHELL_RUN_AS"
SHELL_RUN_AS_EXPERT_PREFIX = "OCTOP_SHELL_RUN_AS_EXPERT_"
SHELL_HOME_VAR = "OCTOP_SHELL_HOME"
SHELL_SHARED_DIRS_VAR = "OCTOP_SHELL_SHARED_DIRS"
# Set on each local_shell spec by ``inject_agent_execute_env``: which uid this
# agent's shell runs as. Workspace ``.env`` cannot override ``OCTOP_*`` keys.
SHELL_UID_ENV = "OCTOP_SHELL_UID"

# ``OCTOP_HOME`` entries a shell may still read (other bits kept).
_PUBLIC_HOME_ENTRIES = frozenset({"agents", "plugins", "skills"})

_SHELL_MODULES = (
    "octop_harness.backends.local_shell",
    "octop_harness.backends.bwrap_shell",
)
_ID_RE = re.compile(r"^[0-9]+$")


class ShellUserError(RuntimeError):
    """The shell user switch is configured but cannot be applied."""


@dataclass(frozen=True)
class ShellUserConfig:
    uid: int
    gid: int
    expert_uids: dict[str, int] = field(default_factory=dict)
    home_base: Path | None = None
    shared_dirs: tuple[Path, ...] = ()

    @property
    def uids(self) -> frozenset[int]:
        return frozenset({self.uid, *self.expert_uids.values()})

    def uid_for_expert(self, published_expert_id: str | None) -> int:
        return self.expert_uids.get((published_expert_id or "").strip(), self.uid)

    def home_for(self, uid: int) -> Path | None:
        return None if self.home_base is None else self.home_base / str(uid)


_MAX_ID = 2**31 - 1


def _parse_id(raw: str, what: str) -> int:
    text = raw.strip()
    if not _ID_RE.match(text):
        raise ShellUserError(f"{what}: {raw!r} is not a numeric id")
    value = int(text)
    if value == 0:
        raise ShellUserError(f"{what}: 0 (root) is not allowed")
    # (uid_t)-1 means "leave unchanged" to setresuid/chown and subprocess, and
    # 65535 is the old 16-bit -1: either would keep the shell running as root.
    if value > _MAX_ID or value == 65535:
        raise ShellUserError(f"{what}: {value} is not a usable id (1..{_MAX_ID}, not 65535)")
    return value


def shell_user_config(
    environ: Mapping[str, str] | None = None,
    *,
    octop_home: Path | None = None,
) -> ShellUserConfig | None:
    """Parse the shell user settings; ``None`` when ``OCTOP_SHELL_RUN_AS`` is unset.

    Raises :class:`ShellUserError` for a malformed value, so a typo cannot
    silently leave shells running as root.
    """
    env = os.environ if environ is None else environ
    raw = (env.get(SHELL_RUN_AS_VAR) or "").strip()
    if not raw:
        return None
    uid_text, sep, gid_text = raw.partition(":")
    if not sep:
        raise ShellUserError(f"{SHELL_RUN_AS_VAR}: expected <uid>:<gid>, got {raw!r}")
    uid = _parse_id(uid_text, SHELL_RUN_AS_VAR)
    gid = _parse_id(gid_text, SHELL_RUN_AS_VAR)
    experts: dict[str, int] = {}
    for key, value in env.items():
        if key.startswith(SHELL_RUN_AS_EXPERT_PREFIX) and value.strip():
            expert = key[len(SHELL_RUN_AS_EXPERT_PREFIX) :]
            if expert:
                experts[expert] = _parse_id(value, key)
    home_raw = (env.get(SHELL_HOME_VAR) or "").strip()
    if home_raw:
        home_base: Path | None = Path(home_raw)
    elif octop_home is not None:
        home_base = octop_home / "shell-home"
    else:
        octop_home_env = (env.get("OCTOP_HOME") or "").strip()
        home_base = Path(octop_home_env) / "shell-home" if octop_home_env else None
    shared = tuple(
        Path(item) for item in re.split(r"[\s,:]+", env.get(SHELL_SHARED_DIRS_VAR, "")) if item
    )
    return ShellUserConfig(
        uid=uid, gid=gid, expert_uids=experts, home_base=home_base, shared_dirs=shared
    )


def shell_uid_for_agent(published_expert_id: str | None) -> int | None:
    """The uid an agent's shell runs as, or ``None`` when the switch is off."""
    try:
        config = shell_user_config()
    except ShellUserError:
        return None  # install_shell_user stops the server in this case
    return None if config is None else config.uid_for_expert(published_expert_id)


# ---------------------------------------------------------------- process state

_CONFIG: ShellUserConfig | None = None
_SETPRIV: str | None = None
_ENV_BIN = "/usr/bin/env"
_REFUSAL: str | None = None
_INSTALLED = False


def _setpriv_argv() -> list[str]:
    """Runs after the uid switch: only flags an unprivileged process may set.

    The uid/gid switch happens in the forked child before ``exec``
    (``subprocess`` ``user=``/``group=``/``extra_groups=``), so the dynamic
    loader never runs as root with the agent's environment (``LD_PRELOAD``
    from a workspace ``.env``). Leaving uid 0 clears the permitted, effective
    and ambient capabilities; ``no_new_privs`` stops setuid programs from
    regaining any, which makes the bounding set moot.
    """
    assert _SETPRIV is not None
    return [_SETPRIV, "--no-new-privs", "--inh-caps=-all", "--ambient-caps=-all", "--"]


# Variables the C runtime reads while a program starts (glibc ignores the same
# set for setuid programs). They would act on ``setpriv`` itself, before it sets
# ``no_new_privs``; the command still gets them, through ``env`` after setpriv.
_LOADER_VARS = frozenset(
    {
        "GCONV_PATH",
        "GETCONF_DIR",
        "HOSTALIASES",
        "LOCALDOMAIN",
        "LOCPATH",
        "NIS_PATH",
        "NLSPATH",
        "RESOLV_HOST_CONF",
        "RES_OPTIONS",
        "TZDIR",
    }
)
_LOADER_PREFIXES = ("LD_", "GLIBC_", "MALLOC_")


def _split_loader_env(env: dict[str, str]) -> list[str]:
    """Remove start-up variables from ``env``; return them as ``NAME=VALUE`` words."""
    moved = [key for key in env if key in _LOADER_VARS or key.startswith(_LOADER_PREFIXES)]
    return [f"{key}={env.pop(key)}" for key in sorted(moved)]


def _effective_uid(env: Mapping[str, str] | None, config: ShellUserConfig) -> int:
    raw = (env or {}).get(SHELL_UID_ENV, "")
    if raw and _ID_RE.match(raw) and int(raw) in config.uids:
        return int(raw)
    return config.uid


def wrap_shell_call(args: Any, kwargs: dict[str, Any]) -> tuple[Any, dict[str, Any]]:
    """Rewrite one ``subprocess.run`` call so the command runs as the shell user."""
    if _REFUSAL is not None:
        raise ShellUserError(f"agent shell refused: {_REFUSAL}")
    config = _CONFIG
    assert config is not None
    forwarded = dict(kwargs)
    env = forwarded.get("env")
    uid = _effective_uid(env, config)
    run_env = dict(os.environ if env is None else env)
    home = config.home_for(uid)
    if home is not None:
        run_env["HOME"] = str(home)
    run_env[SHELL_UID_ENV] = str(uid)
    loader = _split_loader_env(run_env)
    forwarded["env"] = run_env
    forwarded["user"] = uid
    forwarded["group"] = config.gid
    forwarded["extra_groups"] = []
    # The child would chdir as root, before the uid switch: a workspace path
    # through a private directory would then be entered on root's rights.
    # Start in "/" and change directory as the shell user instead.
    cwd = forwarded.pop("cwd", None)
    forwarded["cwd"] = "/"
    prefix = _setpriv_argv()
    if cwd is not None or loader:
        chdir = [] if cwd is None else [f"--chdir={os.fspath(cwd)}"]
        prefix += [_ENV_BIN, *chdir, *loader]
    if forwarded.pop("shell", False):
        if not isinstance(args, str):
            raise ShellUserError("shell=True with an argument list is not supported")
        argv = [*prefix, "/bin/sh", "-c", args]
    elif isinstance(args, str):
        argv = [*prefix, args]
    else:
        argv = [*prefix, *[str(a) for a in args]]
    return argv, forwarded


class _ShellUserSubprocess:
    """``subprocess`` stand-in for the harness shell backends."""

    __slots__ = ("_real",)

    def __init__(self, real: Any) -> None:
        self._real = real

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def run(self, *args: Any, **kwargs: Any) -> Any:
        if args:
            command, rest = args[0], args[1:]
        else:
            command, rest = kwargs.pop("args"), ()
        argv, forwarded = wrap_shell_call(command, kwargs)
        return self._real.run(argv, *rest, **forwarded)


# ---------------------------------------------------------------- ownership


def _ensure_shared_tree(root: Path, gid: int) -> int:
    """Group-own ``root`` by ``gid``, group-writable, setgid on directories.

    A missing root is created. Symlinks are never followed. Returns how many
    entries changed.
    """
    changed = 0

    def fix(path: Path, *, is_dir: bool) -> None:
        nonlocal changed
        try:
            st = os.lstat(path)
        except OSError:
            return
        if stat.S_ISLNK(st.st_mode):
            return
        if st.st_gid != gid:
            os.chown(path, -1, gid, follow_symlinks=False)
            changed += 1
        want = stat.S_IRGRP | stat.S_IWGRP
        if is_dir:
            want |= stat.S_IXGRP | stat.S_ISGID
        elif st.st_mode & stat.S_IXUSR:
            want |= stat.S_IXGRP
        mode = stat.S_IMODE(os.lstat(path).st_mode)
        if mode & want != want:
            os.chmod(path, mode | want)
            changed += 1

    if root.is_symlink():
        raise ShellUserError(f"shared directory {root} is a symlink")
    root.mkdir(parents=True, exist_ok=True)
    fix(root, is_dir=True)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in dirnames:
            fix(base / name, is_dir=True)
        for name in filenames:
            fix(base / name, is_dir=False)
    return changed


def _privatize_octop_home(octop_home: Path, keep: set[str]) -> list[str]:
    """Drop "other" permissions on ``OCTOP_HOME`` entries a shell has no use for."""
    changed: list[str] = []
    try:
        entries = list(os.scandir(octop_home))
    except OSError:
        return changed
    for entry in entries:
        if entry.name in keep or entry.is_symlink():
            continue
        try:
            mode = stat.S_IMODE(entry.stat(follow_symlinks=False).st_mode)
        except OSError:
            continue
        if mode & stat.S_IRWXO:
            os.chmod(entry.path, mode & ~stat.S_IRWXO)
            changed.append(entry.name)
    return changed


def _prepare_homes(config: ShellUserConfig) -> None:
    base = config.home_base
    if base is None:
        return
    base.mkdir(parents=True, exist_ok=True)
    if base.is_symlink():
        raise ShellUserError(f"shell home base {base} is a symlink")
    os.chown(base, -1, config.gid)
    os.chmod(base, 0o751)
    for uid in sorted(config.uids):
        home = base / str(uid)
        home.mkdir(exist_ok=True)
        if home.is_symlink():
            raise ShellUserError(f"shell home {home} is a symlink")
        os.chown(home, uid, config.gid, follow_symlinks=False)
        # Entries the file tools create here (as root) take the shell gid and
        # stay group-writable, so the shell can still change them. The home
        # itself stays closed to the group: other experts share that gid.
        _ensure_shared_tree(home, config.gid)
        os.chmod(home, 0o2700)


def prepare_shell_filesystem(config: ShellUserConfig, octop_home: Path) -> None:
    """Ownership and permission changes the shell user needs (idempotent)."""
    os.umask(0o002)
    _prepare_homes(config)
    trees = [octop_home / "agents", *config.shared_dirs]
    for tree in trees:
        changed = _ensure_shared_tree(tree, config.gid)
        logger.info("shell user: %s shared with gid %s (%d changes)", tree, config.gid, changed)
    _privatize(config, octop_home)


def _privatize(config: ShellUserConfig, octop_home: Path) -> None:
    keep = set(_PUBLIC_HOME_ENTRIES)
    if config.home_base is not None and config.home_base.parent == octop_home:
        keep.add(config.home_base.name)
    private = _privatize_octop_home(octop_home, keep)
    if private:
        logger.info("shell user: removed other-permissions on OCTOP_HOME/%s", ", ".join(private))


def refresh_octop_home_privacy(octop_home: Path) -> None:
    """Close ``OCTOP_HOME`` entries created since install (no-op when the switch is off).

    Server start writes ``config.json``, the SQLite database and the wizard
    password file after :func:`install_shell_user`; call this once the
    control plane is open.
    """
    if _CONFIG is not None:
        _privatize(_CONFIG, octop_home)


# ---------------------------------------------------------------- install


def _patch_shell_modules() -> None:
    for module_name in _SHELL_MODULES:
        module = importlib.import_module(module_name)
        current = module.subprocess
        if not isinstance(current, _ShellUserSubprocess):
            module.subprocess = _ShellUserSubprocess(current)  # type: ignore[attr-defined]


def install_shell_user(octop_home: Path) -> ShellUserConfig | None:
    """Apply ``OCTOP_SHELL_RUN_AS`` for this process (no-op when unset).

    Call once at server start, after the shell output patch (this stand-in
    wraps whatever ``subprocess`` the shell modules hold). A malformed value
    raises :class:`ShellUserError`, so the server does not start with neither
    the shell nor the file tools confined. On a valid configuration the
    process cannot honour (not Linux, not root, no ``setpriv``), shell
    commands are refused, never run as root; the file tools are still guarded.
    """
    global _CONFIG, _SETPRIV, _REFUSAL, _INSTALLED
    if _INSTALLED:
        return _CONFIG
    config = shell_user_config(octop_home=octop_home)
    if config is None:
        _INSTALLED = True
        return None
    _CONFIG = config
    if sys.platform != "linux":
        _REFUSAL = f"{SHELL_RUN_AS_VAR} needs Linux"
    elif os.geteuid() != 0:
        _REFUSAL = f"{SHELL_RUN_AS_VAR} needs the server to run as root"
    else:
        _SETPRIV = shutil.which("setpriv")
        if _SETPRIV is None:
            _REFUSAL = f"{SHELL_RUN_AS_VAR} needs setpriv (util-linux) on PATH"
    if _REFUSAL is None:
        try:
            prepare_shell_filesystem(config, octop_home)
        except (OSError, ShellUserError) as exc:
            _REFUSAL = f"cannot prepare shell user directories: {exc}"
    _patch_shell_modules()
    from octop.infra.backend.file_access_guard import install_file_access_guard  # noqa: PLC0415

    install_file_access_guard(config)
    _INSTALLED = True
    if _REFUSAL is not None:
        logger.error("shell user unavailable, agent shell commands are refused: %s", _REFUSAL)
    else:
        logger.info(
            "agent shells run as uid %s gid %s (%d expert uids), no capabilities",
            config.uid,
            config.gid,
            len(config.expert_uids),
        )
    return config


def _reset_for_tests() -> None:
    """Undo :func:`install_shell_user` (tests only)."""
    global _CONFIG, _SETPRIV, _REFUSAL, _INSTALLED
    for module_name in _SHELL_MODULES:
        module = importlib.import_module(module_name)
        current = module.subprocess
        if isinstance(current, _ShellUserSubprocess):
            module.subprocess = current._real  # type: ignore[attr-defined]
    _CONFIG = _SETPRIV = _REFUSAL = None
    _INSTALLED = False
    from octop.infra.backend.file_access_guard import _uninstall_for_tests  # noqa: PLC0415

    _uninstall_for_tests()


__all__ = [
    "SHELL_UID_ENV",
    "ShellUserConfig",
    "ShellUserError",
    "install_shell_user",
    "prepare_shell_filesystem",
    "shell_uid_for_agent",
    "shell_user_config",
    "wrap_shell_call",
]
