"""Inject platform execute defaults into harness backend specs.

Global admin env (``~/.octop/env``) and workspace ``.env`` are merged at
**execute** time inside harness (``inherit_env`` / ``environment_file`` /
``BackendWorkspace`` reader) — not snapshotted here.

``OCTOP_AUTH_DIR`` / ``OCTOP_SKILLS_DIR`` use agent-facing paths when the
backend is scoped (bwrap / virtual rootfs), so skill scripts resolve the same
locations inside the jail. Host paths are still mkdir'd for Octop host ops.

Shell env allowlist: by default a ``local_shell`` command inherits the whole
Octop process environment, database URLs and API tokens included. When
``OCTOP_SHELL_ENV_ALLOW`` is set, the shell starts from an empty environment
instead and gets only the base names below, the names listed in that variable,
and the names listed in ``OCTOP_SHELL_ENV_ALLOW_EXPERT_<published_expert_id>``
for agents installed from that template. Items are comma- or space-separated
names; ``NAME*`` matches a prefix; ``-`` alone means "base names only". The
platform identity keys and the spec's own ``env`` are always added on top.
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from octop.infra.agents.workspace.dir import (
    agent_auth_dir,
    agent_facing_workspace_dir_from_config,
    agent_facing_workspace_root,
    host_system_dir,
    join_agent_facing,
    local_backend_root_dir,
    system_files_path_from_config,
    uses_scoped_workspace_default,
)
from octop.infra.backend.shell_user import SHELL_UID_ENV, shell_uid_for_agent
from octop.infra.db.repos.agents import AgentRow
from octop.infra.utils.paths import PathLayout

logger = logging.getLogger(__name__)

_EXECUTE_BACKEND_KINDS = frozenset({"local_shell", "docker"})

SHELL_ENV_ALLOW_VAR = "OCTOP_SHELL_ENV_ALLOW"
SHELL_ENV_ALLOW_EXPERT_PREFIX = "OCTOP_SHELL_ENV_ALLOW_EXPERT_"

# Non-secret names a shell needs to find programs, decode text, reach the
# network and write temp files, on POSIX and Windows.
BASE_SHELL_ENV_NAMES = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "LANG",
        "LANGUAGE",
        "TZ",
        "TMPDIR",
        "HOSTNAME",
        "DISPLAY",
        "PYTHONUNBUFFERED",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "COMSPEC",
        "WINDIR",
        "PATHEXT",
        "TEMP",
        "TMP",
        "USERNAME",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "COMMONPROGRAMFILES",
    }
)
BASE_SHELL_ENV_PREFIXES = ("LC_",)

_ALLOW_ITEM_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\*?$")


def _parse_allow_items(raw: str, *, source: str) -> tuple[set[str], list[str]]:
    names: set[str] = set()
    prefixes: list[str] = []
    for item in re.split(r"[\s,]+", raw.strip()):
        if not item or item == "-":
            continue
        if not _ALLOW_ITEM_RE.match(item):
            logger.warning("%s: ignoring %r (not an env var name)", source, item)
            continue
        if item.endswith("*"):
            prefixes.append(item[:-1])
        else:
            names.add(item)
    return names, prefixes


def shell_env_allowlist_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """True when ``OCTOP_SHELL_ENV_ALLOW`` turns the shell env allowlist on."""
    env = os.environ if environ is None else environ
    return bool((env.get(SHELL_ENV_ALLOW_VAR) or "").strip())


_PR_SET_DUMPABLE = 4


def harden_process_environ() -> bool:
    """Hide this process's ``/proc/<pid>/environ`` from its shell children.

    A shell child runs as the same uid, so it can read the parent's initial
    environment from ``/proc/$PPID/environ`` and undo the allowlist. Marking
    the process non-dumpable makes those files readable only with
    ``CAP_SYS_PTRACE``, which a container shell does not hold. Children reset
    the flag on ``exec``, so this protects the Octop process only. Linux only,
    and only while the allowlist is on.
    """
    if sys.platform != "linux" or not shell_env_allowlist_enabled():
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
            logger.warning("prctl(PR_SET_DUMPABLE, 0) failed: errno %s", ctypes.get_errno())
            return False
    except (OSError, AttributeError) as exc:
        logger.warning("cannot mark process non-dumpable: %s", exc)
        return False
    logger.info("shell env allowlist on; process environ hidden from shell children")
    return True


def allowlisted_shell_env(
    published_expert_id: str | None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    """Process env filtered to the shell allowlist, or ``None`` when it is off."""
    env = os.environ if environ is None else environ
    if not shell_env_allowlist_enabled(env):
        return None
    names = set(BASE_SHELL_ENV_NAMES)
    prefixes = list(BASE_SHELL_ENV_PREFIXES)
    extra_names, extra_prefixes = _parse_allow_items(
        env.get(SHELL_ENV_ALLOW_VAR, ""), source=SHELL_ENV_ALLOW_VAR
    )
    names |= extra_names
    prefixes += extra_prefixes
    expert = (published_expert_id or "").strip()
    if expert:
        key = f"{SHELL_ENV_ALLOW_EXPERT_PREFIX}{expert}"
        expert_names, expert_prefixes = _parse_allow_items(env.get(key, ""), source=key)
        names |= expert_names
        prefixes += expert_prefixes
    return {
        key: value
        for key, value in env.items()
        if key in names or any(key.startswith(prefix) for prefix in prefixes)
    }


def _agent_facing_auth_and_skills(
    *,
    workspace_dir: Path,
    cfg: dict[str, Any] | None,
    auth_host: Path,
    skills_host: Path,
) -> tuple[str, str]:
    """Return execute-visible auth/skills paths (agent-facing when scoped)."""
    facing = agent_facing_workspace_dir_from_config(cfg)
    if not facing:
        facing = agent_facing_workspace_root(
            workspace_dir,
            root_dir=local_backend_root_dir(cfg),
            virtual_mode=True,
        )
    scoped = uses_scoped_workspace_default(cfg) or facing.startswith("/.octop/")
    if not scoped:
        return str(auth_host), str(skills_host)

    prefix = system_files_path_from_config(cfg)
    # Match agent_auth_dir legacy preference when tokens already live at root.
    if auth_host.name == ".octop-auth":
        auth_env = join_agent_facing(facing, ".octop-auth")
    elif prefix:
        auth_env = join_agent_facing(facing, prefix, "auth")
    else:
        auth_env = join_agent_facing(facing, ".octop-auth")

    if prefix:
        skills_env = join_agent_facing(facing, prefix, "skills")
    else:
        skills_env = join_agent_facing(facing, "skills")
    return auth_env, skills_env


def _local_shell_string_as_dict(backend: Any) -> Any:
    """Spell ``"local_shell"`` (alone or as a composite default) as a dict spec."""
    if isinstance(backend, str) and backend.strip().lower() == "local_shell":
        return {"type": "local_shell"}
    if (
        isinstance(backend, dict)
        and str(backend.get("type") or "").lower() == "composite"
        and isinstance(backend.get("default"), str)
        and backend["default"].strip().lower() == "local_shell"
    ):
        return {**backend, "default": {"type": "local_shell"}}
    return backend


def apply_shell_env_allowlist(backend: Any, published_expert_id: str | None) -> Any:
    """Make a ``local_shell`` spec start from the allowlisted env (no-op when off).

    Handles a top-level ``local_shell`` and composite ``default`` chains, in
    dict or string form. The spec's own ``env`` wins over allowlisted values.
    """
    allowed = allowlisted_shell_env(published_expert_id)
    if allowed is None:
        return backend
    return _restrict_spec(backend, allowed)


def apply_shell_user_marker(backend: Any, published_expert_id: str | None) -> Any:
    """Set the shell uid marker on a ``local_shell`` spec (no-op when the switch is off).

    Handles a top-level ``local_shell`` and composite ``default`` chains, in
    dict or string form. Octop's value wins over the spec's own ``env``.
    """
    shell_uid = shell_uid_for_agent(published_expert_id)
    if shell_uid is None:
        return backend
    return _mark_spec(backend, str(shell_uid))


def _mark_spec(backend: Any, marker: str) -> Any:
    backend = _local_shell_string_as_dict(backend)
    if not isinstance(backend, dict):
        return backend
    kind = str(backend.get("type") or "").lower()
    if kind == "composite":
        default = backend.get("default")
        marked = _mark_spec(default, marker)
        return backend if marked is default else {**backend, "default": marked}
    if kind == "local_shell":
        own = {str(k): str(v) for k, v in dict(backend.get("env") or {}).items()}
        return {**backend, "env": {**own, SHELL_UID_ENV: marker}}
    return backend


def _restrict_spec(backend: Any, allowed: Mapping[str, str]) -> Any:
    backend = _local_shell_string_as_dict(backend)
    if not isinstance(backend, dict):
        return backend
    kind = str(backend.get("type") or "").lower()
    if kind == "composite":
        default = backend.get("default")
        restricted = _restrict_spec(default, allowed)
        return backend if restricted is default else {**backend, "default": restricted}
    if kind == "local_shell":
        return _restrict_local_shell(backend, allowed)
    return backend


def _restrict_local_shell(spec: dict[str, Any], allowed: Mapping[str, str]) -> dict[str, Any]:
    own = {str(k): str(v) for k, v in dict(spec.get("env") or {}).items()}
    return {**spec, "env": {**allowed, **own}, "inherit_env": False}


def agent_execute_env_defaults(
    *,
    paths: PathLayout,
    agent_id: str,
    workspace_dir: Path,
    cfg: dict[str, Any] | None = None,
    user_id: int | None = None,
) -> dict[str, str]:
    auth_dir = agent_auth_dir(workspace_dir, cfg)
    auth_dir.mkdir(parents=True, exist_ok=True)
    skills_dir = host_system_dir(workspace_dir, cfg) / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    auth_env, skills_env = _agent_facing_auth_and_skills(
        workspace_dir=workspace_dir,
        cfg=cfg,
        auth_host=auth_dir,
        skills_host=skills_dir,
    )
    env = {
        "OCTOP_AGENT_ID": agent_id,
        "OCTOP_AUTH_DIR": auth_env,
        "OCTOP_HOME": str(paths.root),
        "OCTOP_SKILLS_DIR": skills_env,
    }
    if user_id is not None:
        env["OCTOP_TCCLI_PROFILE"] = f"octop-{int(user_id)}"
    return env


def inject_agent_execute_env(
    backend: Any,
    *,
    paths: PathLayout,
    row: AgentRow,
    workspace_dir: Path,
    cfg: dict[str, Any] | None = None,
) -> Any:
    """Fold Octop platform identity into shell/sandbox backend specs."""
    if shell_env_allowlist_enabled() or shell_uid_for_agent(row.published_expert_id) is not None:
        backend = _local_shell_string_as_dict(backend)
    if not isinstance(backend, dict):
        return backend

    kind = str(backend.get("type") or "").lower()
    if kind == "composite":
        default = backend.get("default")
        if not isinstance(default, dict):
            return backend
        injected = inject_agent_execute_env(
            default,
            paths=paths,
            row=row,
            workspace_dir=workspace_dir,
            cfg=cfg,
        )
        if injected is default:
            return backend
        return {**backend, "default": injected}

    if kind not in _EXECUTE_BACKEND_KINDS:
        return backend

    extra: dict[str, str] = {str(k): str(v) for k, v in dict(backend.get("env") or {}).items()}
    extra.update(
        agent_execute_env_defaults(
            paths=paths,
            agent_id=row.agent_id,
            workspace_dir=workspace_dir,
            cfg=cfg,
            user_id=row.user_id,
        )
    )

    out = dict(backend)
    out["env"] = extra
    if kind == "local_shell":
        shell_uid = shell_uid_for_agent(getattr(row, "published_expert_id", None))
        if shell_uid is not None:
            out["env"] = {**extra, SHELL_UID_ENV: str(shell_uid)}
        out.setdefault("inherit_env", True)
        return apply_shell_env_allowlist(out, getattr(row, "published_expert_id", None))
    if kind == "docker" and "OCTOP_TCCLI_PROFILE" in extra:
        # DockerSandbox reads ``environment``, not the local-shell ``env`` key.
        # Set the profile after any caller-supplied values so a spec cannot
        # point the skill at another user's tccli file.
        environment = {
            str(key): str(value) for key, value in dict(backend.get("environment") or {}).items()
        }
        environment["OCTOP_TCCLI_PROFILE"] = extra["OCTOP_TCCLI_PROFILE"]
        out["environment"] = environment
    return out
