"""Agent file tools follow the shell user's file permissions.

When agent shells run as a non-root user (:mod:`octop.infra.backend.shell_user`),
the file tools would still run inside the Octop process as root. An agent could
then read what its shell cannot (``read_file /proc/self/environ``, a secret
file, or a symlink to one it planted in its workspace) or write what its shell
cannot (server code, plugins, ``/etc``).

This patch makes every deepagents ``FilesystemBackend`` operation (and so
``LocalShellBackend`` and the harness shell backends, which inherit them)
check the operation against the classic Unix permission bits as the shell
user would see them: the agent's shell uid, the shared shell gid, no
supplementary groups, no capabilities. Paths are checked after symlinks are
resolved. ``grep`` and ``glob`` results are filtered the same way.

Known limit: the check and the operation are separate steps, so a process
that swaps a path component for a symlink in between can still race it. The
final component is already opened with ``O_NOFOLLOW`` by deepagents.

deepagents itself is not modified; the patch is installed only while
``OCTOP_SHELL_RUN_AS`` is set.
"""

from __future__ import annotations

import dataclasses
import functools
import logging
import os
import stat
import time
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from deepagents.backends.filesystem import FilesystemBackend
from deepagents.backends.protocol import (
    DEFAULT_GREP_TIMEOUT,
    DeleteResult,
    EditResult,
    FileDownloadResponse,
    FileUploadResponse,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.utils import InvalidGlobPatternError, compile_grep_include_glob

if TYPE_CHECKING:
    from octop.infra.backend.shell_user import ShellUserConfig

logger = logging.getLogger(__name__)

_R, _W, _X = 4, 2, 1
_PROC = Path("/proc")

_CONFIG: ShellUserConfig | None = None
_stat = os.stat  # one seam for tests
_lchown = getattr(os, "lchown", None) or (lambda *_: None)  # and one for ownership
_clock = time.monotonic  # and one for the grep time budget
_ORIGINALS: dict[str, Callable[..., Any]] = {}
_ENV_TOOL_ORIGINALS: list[tuple[Any, str, Callable[..., Any]]] = []


# ---------------------------------------------------------------- permission model


def _bits(st: os.stat_result, uid: int, gid: int) -> int:
    """Permission bits that apply to ``uid``/``gid`` (owner, else group, else other)."""
    if st.st_uid == uid:
        return (st.st_mode >> 6) & 7
    if st.st_gid == gid:
        return (st.st_mode >> 3) & 7
    return st.st_mode & 7


def _ancestors_searchable(real: Path, uid: int, gid: int) -> bool:
    for parent in reversed(real.parents):
        try:
            st = _stat(parent)
        except FileNotFoundError:
            return True  # nothing below exists either
        except OSError:
            return False
        if not _bits(st, uid, gid) & _X:
            return False
    return True


def _is_proc(real: Path) -> bool:
    """``/proc`` files carry checks beyond their mode bits (``maps``, ``fd/``, ...).

    In-process, ``/proc/self`` is Octop itself, which passes those checks, so
    the file tools stay out of ``/proc`` altogether (the shell can still look).
    """
    return real == _PROC or _PROC in real.parents


def can_read(path: str | os.PathLike[str], uid: int, gid: int) -> bool:
    """Could ``uid``/``gid`` read this file (or list this directory)?

    A missing path is allowed when its parents are searchable, so the caller
    reports "not found" as usual.
    """
    real = Path(os.path.realpath(path))
    if _is_proc(real):
        return False
    if not _ancestors_searchable(real, uid, gid):
        return False
    try:
        st = _stat(real)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    want = _R | _X if stat.S_ISDIR(st.st_mode) else _R
    return _bits(st, uid, gid) & want == want


def can_write(path: str | os.PathLike[str], uid: int, gid: int) -> bool:
    """Could ``uid``/``gid`` create or overwrite this file (making missing parents)?"""
    real = Path(os.path.realpath(path))
    if _is_proc(real):
        return False
    try:
        st = _stat(real)
    except FileNotFoundError:
        existing = real.parent
        while not existing.exists() and existing != existing.parent:
            existing = existing.parent
        if not _ancestors_searchable(existing, uid, gid):
            return False
        try:
            parent_st = _stat(existing)
        except OSError:
            return False
        return _bits(parent_st, uid, gid) & (_W | _X) == _W | _X
    except OSError:
        return False
    if not _ancestors_searchable(real, uid, gid):
        return False
    return bool(_bits(st, uid, gid) & _W)


def _entry(path: str | os.PathLike[str]) -> Path:
    """The directory entry an unlink of ``path`` removes, as the kernel resolves it.

    The parent is resolved with symlinks first and ``..`` after (``link/..`` is
    the link target's parent, not the link's), the last name is kept as is so
    a symlink is judged as the link.
    """
    text = os.fspath(path).rstrip(os.sep) or os.sep
    head, name = os.path.split(text)
    if name in ("", ".", ".."):
        return Path(os.path.realpath(text))
    return Path(os.path.realpath(head or ".")) / name


def can_delete(path: str | os.PathLike[str], uid: int, gid: int) -> bool:
    """Could ``uid``/``gid`` unlink this entry (the entry itself, not a symlink target)?"""
    entry = _entry(path)
    parent = entry.parent
    if not _ancestors_searchable(parent / "x", uid, gid):
        return False
    try:
        parent_st = _stat(parent)
    except OSError:
        return False
    if _bits(parent_st, uid, gid) & (_W | _X) != _W | _X:
        return False
    if parent_st.st_mode & stat.S_ISVTX:
        try:
            owner = os.lstat(parent / entry.name).st_uid
        except OSError:
            return True
        return uid in (owner, parent_st.st_uid)
    return True


def can_delete_tree(path: str | os.PathLike[str], uid: int, gid: int) -> bool:
    """Could ``uid``/``gid`` remove this entry and, for a directory, everything in it?

    ``rm -r`` as that user needs read, write and search on every directory in
    the tree, and in a sticky directory it must own each entry (or the
    directory). Symlinks inside the tree are removed, never followed.
    """
    if not can_delete(path, uid, gid):
        return False
    entry = _entry(path)
    try:
        st = os.lstat(entry)
    except OSError:
        return True
    if not stat.S_ISDIR(st.st_mode):
        return True
    pending = [entry]
    while pending:
        directory = pending.pop()
        try:
            dir_st = _stat(directory)
        except OSError:
            return False
        bits = _bits(dir_st, uid, gid)
        if bits & (_R | _X) != _R | _X:
            return False
        sticky = bool(dir_st.st_mode & stat.S_ISVTX) and dir_st.st_uid != uid
        try:
            children = list(os.scandir(directory))
        except OSError:
            return False
        if children and not bits & _W:  # emptying it needs write; an empty one just goes
            return False
        for child in children:
            try:
                child_st = child.stat(follow_symlinks=False)
            except OSError:
                return False
            if sticky and child_st.st_uid != uid:
                return False
            if stat.S_ISDIR(child_st.st_mode):
                pending.append(Path(child.path))
    return True


# ---------------------------------------------------------------- backend glue


def _identity(backend: Any) -> tuple[int, int]:
    from octop.infra.backend.shell_user import SHELL_UID_ENV  # noqa: PLC0415

    config = _CONFIG
    assert config is not None
    raw = str(getattr(backend, "_extra_env", {}).get(SHELL_UID_ENV, ""))
    if raw.isdigit() and int(raw) in config.uids:
        return int(raw), config.gid
    return config.uid, config.gid


def _host(backend: Any, key: str | None, *, default: str = ".") -> Path | None:
    """The host path an operation on ``key`` would touch, or ``None`` if it is invalid."""
    try:
        return Path(backend._resolve_path(key if key else default))
    except (OSError, RuntimeError, ValueError):
        return None


def _host_of_result(backend: Any, path: str) -> Path:
    if getattr(backend, "virtual_mode", False):
        return Path(backend.cwd) / path.lstrip("/")
    candidate = Path(path)
    return candidate if candidate.is_absolute() else Path(backend.cwd) / candidate


def _missing_entries(host: Path | None) -> list[Path]:
    """The entries a write to ``host`` will create: the file and missing parents."""
    if host is None:
        return []
    real = Path(os.path.realpath(host))
    missing: list[Path] = []
    while not os.path.lexists(real) and real != real.parent:
        missing.append(real)
        real = real.parent
    return missing


def _running_as_root() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _hand_over(created: list[Path], uid: int, gid: int) -> None:
    """Give entries the file tools just created to the shell user, as if it made them.

    Octop writes as root; a file it creates in ``/tmp`` or a fresh directory
    would otherwise be root's, and the shell could not change, rename or
    remove it. Existing files keep their owner.
    """
    if not _running_as_root():
        return
    for entry in reversed(created):
        try:
            _lchown(entry, uid, gid)
        except OSError:
            logger.debug("could not hand %s to uid %s", entry, uid, exc_info=True)


def _share_with_group(host: Path | None) -> None:
    """Keep a file the tools just wrote group-writable when it sits in a shared tree.

    deepagents creates files with mode ``0644``; in a setgid shared directory
    the file gets the shell gid, and ``g+w`` lets the shell overwrite it later.
    """
    config = _CONFIG
    if host is None or config is None:
        return
    try:
        st = os.lstat(host)
        if stat.S_ISREG(st.st_mode) and st.st_gid == config.gid and not st.st_mode & stat.S_IWGRP:
            os.chmod(host, stat.S_IMODE(st.st_mode) | stat.S_IWGRP)
    except OSError:
        pass


def _denied(path: str) -> str:
    return (
        f"Error: permission denied: '{path}'. Agent file tools have the same file "
        "permissions as the agent's shell user."
    )


def _guard_ls(original: Callable[..., LsResult]) -> Callable[..., LsResult]:
    @functools.wraps(original)
    def ls(self: Any, path: str) -> LsResult:
        host = _host(self, path)
        if host is not None and not can_read(host, *_identity(self)):
            return LsResult(error=_denied(path))
        return original(self, path)

    return ls


def _guard_read(original: Callable[..., ReadResult]) -> Callable[..., ReadResult]:
    @functools.wraps(original)
    def read(self: Any, file_path: str, *args: Any, **kwargs: Any) -> ReadResult:
        host = _host(self, file_path)
        if host is not None and not can_read(host, *_identity(self)):
            return ReadResult(error=_denied(file_path))
        return original(self, file_path, *args, **kwargs)

    return read


def _guard_write(original: Callable[..., WriteResult]) -> Callable[..., WriteResult]:
    @functools.wraps(original)
    def write(self: Any, file_path: str, *args: Any, **kwargs: Any) -> WriteResult:
        host = _host(self, file_path)
        ident = _identity(self)
        if host is not None and not can_write(host, *ident):
            return WriteResult(error=_denied(file_path))
        created = _missing_entries(host)
        result = original(self, file_path, *args, **kwargs)
        if result.error is None:
            _hand_over(created, *ident)
            _share_with_group(host)
        return result

    return write


def _guard_edit(original: Callable[..., EditResult]) -> Callable[..., EditResult]:
    @functools.wraps(original)
    def edit(self: Any, file_path: str, *args: Any, **kwargs: Any) -> EditResult:
        host = _host(self, file_path)
        if host is not None:
            ident = _identity(self)
            if not (can_read(host, *ident) and can_write(host, *ident)):
                return EditResult(error=_denied(file_path))
        return original(self, file_path, *args, **kwargs)

    return edit


def _guard_delete(original: Callable[..., DeleteResult]) -> Callable[..., DeleteResult]:
    @functools.wraps(original)
    def delete(self: Any, file_path: str, *args: Any, **kwargs: Any) -> DeleteResult:
        host = _host(self, file_path)
        if host is not None and not can_delete_tree(host, *_identity(self)):
            return DeleteResult(error=_denied(file_path))
        return original(self, file_path, *args, **kwargs)

    return delete


def _listable_down_to(base: Path, entry: Path, uid: int, gid: int) -> bool:
    """Could the shell user have walked from ``base`` to ``entry`` by listing directories?"""
    stop = Path(os.path.realpath(base))
    for parent in Path(os.path.realpath(entry)).parents:
        if not can_read(parent, uid, gid):
            return False
        if parent == stop:
            break
    return True


def _filter_matches(backend: Any, matches: list[Any] | None, base: Path) -> Any:
    """Keep glob matches the shell user could have found itself from ``base``."""
    if not matches:
        return matches
    uid, gid = _identity(backend)
    kept = []
    for match in matches:
        host = _host_of_result(backend, str(match.get("path", "")))
        if can_read(host, uid, gid) and _listable_down_to(base, host, uid, gid):
            kept.append(match)
    return kept


def _readable_files(
    root: Path, uid: int, gid: int, include_glob: str | None, deadline: float
) -> Iterator[Path | None]:
    """Files under ``root`` the shell user can read, in a stable order.

    Directories it cannot list are not entered and symlinked directories are
    not followed. Yields ``None`` once when ``deadline`` passes.
    """
    matcher = compile_grep_include_glob(include_glob) if include_glob else None
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        if _clock() > deadline:
            yield None
            return
        here = Path(dirpath)
        dirnames[:] = sorted(
            name
            for name in dirnames
            if not (here / name).is_symlink() and can_read(here / name, uid, gid)
        )
        for name in sorted(filenames):
            if _clock() > deadline:
                yield None
                return
            candidate = here / name
            if matcher is not None and not matcher(candidate.relative_to(root).as_posix()):
                continue
            if can_read(candidate, uid, gid):
                yield candidate


def _backend_key(backend: Any, host: Path) -> str:
    """The path argument that makes ``backend`` operate on ``host``."""
    if getattr(backend, "virtual_mode", False):
        return "/" + host.relative_to(Path(backend.cwd)).as_posix()
    return str(host)


def _guard_grep(original: Callable[..., GrepResult]) -> Callable[..., GrepResult]:
    @functools.wraps(original)
    def grep(
        self: Any,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *args: Any,
        **kwargs: Any,
    ) -> GrepResult:
        uid, gid = _identity(self)
        host = _host(self, path)
        if host is not None and not can_read(host, uid, gid):
            return GrepResult(error=_denied(path or "."))
        if host is None or args or not host.is_dir():
            return original(self, pattern, path, glob, *args, **kwargs)
        # Search only files the shell user can read, one at a time. Filtering
        # afterwards is not enough: unreadable matches would still use up
        # ``max_count`` and set ``truncated``, telling the agent whether an
        # unreadable file contains the pattern.
        if glob:
            try:
                compile_grep_include_glob(glob)
            except InvalidGlobPatternError:
                # Let the backend report a rejected glob the usual way.
                return original(self, pattern, path, glob, *args, **kwargs)
        max_count = kwargs.pop("max_count", None)
        found: list[Any] = []
        errors: list[str] = []
        truncated = False
        deadline = _clock() + DEFAULT_GREP_TIMEOUT
        for candidate in _readable_files(host, uid, gid, glob, deadline):
            if candidate is None:
                truncated = True
                break
            remaining = None if max_count is None else max(max_count - len(found), 1)
            try:
                key = _backend_key(self, candidate)
            except ValueError:
                continue
            result = original(self, pattern, key, None, max_count=remaining, **kwargs)
            if result.error:
                errors.append(result.error)
            matches = result.matches or []
            if max_count is not None and len(found) >= max_count:
                if matches:
                    truncated = True
                    break
                continue
            found.extend(matches)
            if result.truncated or (max_count is not None and len(found) > max_count):
                found = found if max_count is None else found[:max_count]
                truncated = True
                break
        return GrepResult(
            error="\n".join(errors) if errors else None, matches=found, truncated=truncated
        )

    return grep


def _guard_glob(original: Callable[..., GlobResult]) -> Callable[..., GlobResult]:
    @functools.wraps(original)
    def glob(self: Any, pattern: str, path: str | None = None) -> GlobResult:
        host = _host(self, path) if path not in (None, "/") else Path(self.cwd)
        if host is not None and not can_read(host, *_identity(self)):
            return GlobResult(error=_denied(path or "/"))
        result = original(self, pattern, path)
        if not result.matches:
            return result
        base = host if host is not None else Path("/")
        return dataclasses.replace(result, matches=_filter_matches(self, result.matches, base))

    return glob


def _guard_upload(
    original: Callable[..., list[FileUploadResponse]],
) -> Callable[..., list[FileUploadResponse]]:
    @functools.wraps(original)
    def upload_files(self: Any, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        ident = _identity(self)
        allowed: list[tuple[str, bytes]] = []
        refused: dict[int, FileUploadResponse] = {}
        created: dict[str, list[Path]] = {}
        for index, (path, content) in enumerate(files):
            host = _host(self, path)
            if host is not None and not can_write(host, *ident):
                refused[index] = FileUploadResponse(path=path, error="permission_denied")
            else:
                created.setdefault(path, _missing_entries(host))
                allowed.append((path, content))
        done = iter(original(self, allowed) if allowed else [])
        results = [refused[i] if i in refused else next(done) for i in range(len(files))]
        for response in results:
            if response.error is None:
                _hand_over(created.get(response.path, []), *ident)
                _share_with_group(_host(self, response.path))
        return results

    return upload_files


def _guard_download(
    original: Callable[..., list[FileDownloadResponse]],
) -> Callable[..., list[FileDownloadResponse]]:
    @functools.wraps(original)
    def download_files(self: Any, paths: list[str]) -> list[FileDownloadResponse]:
        ident = _identity(self)
        allowed: list[str] = []
        refused: dict[int, FileDownloadResponse] = {}
        for index, path in enumerate(paths):
            host = _host(self, path)
            if host is not None and not can_read(host, *ident):
                refused[index] = FileDownloadResponse(path=path, error="permission_denied")
            else:
                allowed.append(path)
        done = iter(original(self, allowed) if allowed else [])
        return [refused[i] if i in refused else next(done) for i in range(len(paths))]

    return download_files


_GUARDS: dict[str, Callable[[Callable[..., Any]], Callable[..., Any]]] = {
    "ls": _guard_ls,
    "read": _guard_read,
    "write": _guard_write,
    "edit": _guard_edit,
    "delete": _guard_delete,
    "grep": _guard_grep,
    "glob": _guard_glob,
    "upload_files": _guard_upload,
    "download_files": _guard_download,
}


class _EnvFileWorkspace:
    """The workspace as the harness ``read_env_file`` / ``write_env_file`` tools see it.

    ``BackendWorkspace.read_text`` opens local files directly, as root, and
    the tools accept ``\\``-separated paths that the workspace turns absolute.
    Keep the path inside the workspace and judge it as the shell user.
    """

    def __init__(self, workspace: Any) -> None:
        self._workspace = workspace

    def __getattr__(self, name: str) -> Any:
        return getattr(self._workspace, name)

    def _check(self, file: str, *, write: bool = False) -> None:
        parts = PurePosixPath(str(file).strip().replace("\\", "/")).parts
        if not parts or parts[0] in ("/", "~") or parts[0].startswith("~") or ".." in parts:
            raise ValueError(f"file must be a workspace-relative path, got {file!r}")
        backend = getattr(self._workspace, "_backend", None)
        uid, gid = _identity(getattr(backend, "default", backend))
        local = self._workspace.local_file_path(file)
        if local is None:
            return
        allowed = can_write(local, uid, gid) if write else can_read(local, uid, gid)
        if not allowed:
            raise PermissionError(_denied(str(file)))

    def exists(self, file: str) -> bool:
        self._check(file)
        return bool(self._workspace.exists(file))

    def read_text(self, file: str, **kwargs: Any) -> str | None:
        self._check(file)
        result: str | None = self._workspace.read_text(file, **kwargs)
        return result

    def write_text(self, file: str, content: str, **kwargs: Any) -> None:
        self._check(file, write=True)
        self._workspace.write_text(file, content, **kwargs)


def _guard_env_file_tools(original: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(original)
    def wrapped(workspace: Any) -> Any:
        return original(_EnvFileWorkspace(workspace))

    return wrapped


def _patch_env_file_tools() -> None:
    """Route every harness reader of workspace ``.env`` files through :class:`_EnvFileWorkspace`.

    The tools (``read_env_file`` / ``write_env_file``) and the reader that
    loads the workspace ``.env`` into each shell command's environment.
    """
    import octop_harness.agent as harness_agent  # noqa: PLC0415
    import octop_harness.builtin.tools.env_file as env_file  # noqa: PLC0415
    import octop_harness.runtime_env as runtime_env  # noqa: PLC0415

    for module, name in (
        (harness_agent, "build_env_file_tools"),
        (env_file, "build_env_file_tools"),
        (runtime_env, "backend_workspace_dotenv_reader"),
    ):
        original = getattr(module, name)
        _ENV_TOOL_ORIGINALS.append((module, name, original))
        setattr(module, name, _guard_env_file_tools(original))


def install_file_access_guard(config: ShellUserConfig) -> None:
    """Patch ``FilesystemBackend`` once so file tools follow the shell user's permissions."""
    global _CONFIG
    _CONFIG = config
    if _ORIGINALS:
        return
    for name, guard in _GUARDS.items():
        original = getattr(FilesystemBackend, name)
        _ORIGINALS[name] = original
        setattr(FilesystemBackend, name, guard(original))
    _patch_env_file_tools()
    logger.info("agent file tools follow the shell user's permissions (uid %s)", config.uid)


def _uninstall_for_tests() -> None:
    global _CONFIG
    for name, original in _ORIGINALS.items():
        setattr(FilesystemBackend, name, original)
    _ORIGINALS.clear()
    for module, name, original in _ENV_TOOL_ORIGINALS:
        setattr(module, name, original)
    _ENV_TOOL_ORIGINALS.clear()
    _CONFIG = None


__all__ = ["can_delete", "can_read", "can_write", "install_file_access_guard"]
