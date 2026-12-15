"""Agent file tools follow the shell user's permissions."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from deepagents.backends.filesystem import FilesystemBackend
from octop_harness.backends.local_shell import HarnessLocalShellBackend

from octop.infra.backend import file_access_guard
from octop.infra.backend.file_access_guard import (
    _uninstall_for_tests,
    can_delete,
    can_read,
    can_write,
    install_file_access_guard,
)
from octop.infra.backend.shell_user import SHELL_UID_ENV, ShellUserConfig

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")

ME = os.getuid() if os.name == "posix" else 0
MY_GID = os.getgid() if os.name == "posix" else 0
# Ids that own nothing here: what a dedicated shell user looks like to these files.
OTHER = ME + 10_001
OTHER_GID = MY_GID + 10_001


@pytest.fixture(autouse=True)
def _searchable_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Treat ``tmp_path`` and the private temp dirs above it as traversable by anyone.

    pytest's base temp dir is ``0700``; the permission model judges every
    ancestor, so without this no path below it is reachable for another uid.
    """
    real_tmp = Path(os.path.realpath(tmp_path))
    above = {str(real_tmp), *(str(parent) for parent in real_tmp.parents)}
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        st = real_stat(path, *args, **kwargs)
        if str(path) in above:
            return os.stat_result((st.st_mode | 0o011, *tuple(st)[1:]))
        return st

    monkeypatch.setattr(file_access_guard, "_stat", stat)


def _file(path: Path, mode: int, text: str = "data\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.chmod(path, mode)
    return path


def test_owner_group_other_bits(tmp_path: Path) -> None:
    secret = _file(tmp_path / "secret.json", 0o600)
    shared = _file(tmp_path / "shared.txt", 0o664)
    os.chmod(tmp_path, 0o755)
    assert can_read(secret, ME, MY_GID)
    assert not can_read(secret, OTHER, OTHER_GID)
    assert can_read(shared, OTHER, OTHER_GID)
    assert not can_write(shared, OTHER, OTHER_GID)
    # Group bits apply to the file's group; owner bits win for the owner.
    assert can_write(shared, OTHER, MY_GID)
    os.chmod(shared, 0o064)
    assert not can_read(shared, ME, MY_GID)


def test_ancestor_without_search_bit(tmp_path: Path) -> None:
    private = tmp_path / "private"
    readable = _file(private / "inner" / "open.txt", 0o644)
    os.chmod(private, 0o700)
    try:
        assert can_read(readable, ME, MY_GID)
        assert not can_read(readable, OTHER, OTHER_GID)
        assert not can_read(private / "missing.txt", OTHER, OTHER_GID)
    finally:
        os.chmod(private, 0o755)


def test_symlink_is_judged_by_its_target(tmp_path: Path) -> None:
    secret = _file(tmp_path / "vault" / "token.json", 0o600)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    os.chmod(workspace, 0o777)
    os.symlink(secret, workspace / "innocent.txt")
    assert not can_read(workspace / "innocent.txt", OTHER, OTHER_GID)


def test_proc_environ_is_unreadable_to_another_uid() -> None:
    if not Path("/proc/self/environ").exists():
        pytest.skip("no /proc")
    assert not can_read("/proc/self/environ", OTHER, OTHER_GID)


def test_create_needs_write_on_nearest_existing_parent(tmp_path: Path) -> None:
    locked = tmp_path / "app"
    locked.mkdir()
    os.chmod(locked, 0o755)
    open_dir = tmp_path / "work"
    open_dir.mkdir()
    os.chmod(open_dir, 0o777)
    assert not can_write(locked / "pkg" / "evil.py", OTHER, OTHER_GID)
    assert can_write(open_dir / "new" / "deep" / "out.txt", OTHER, OTHER_GID)
    assert can_write(locked / "pkg" / "evil.py", ME, MY_GID)


def test_delete_needs_parent_write_and_respects_sticky(tmp_path: Path) -> None:
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    victim = _file(tmp / "owned-by-me.txt", 0o666)
    os.chmod(tmp, 0o1777)
    assert can_delete(victim, ME, MY_GID)
    assert not can_delete(victim, OTHER, OTHER_GID)
    os.chmod(tmp, 0o777)
    assert can_delete(victim, OTHER, OTHER_GID)
    os.chmod(tmp, 0o755)
    assert not can_delete(victim, OTHER, OTHER_GID)


@pytest.fixture
def guarded():
    def install(uid: int = OTHER, gid: int = OTHER_GID, experts: dict[str, int] | None = None):
        install_file_access_guard(ShellUserConfig(uid, gid, experts or {}))

    yield install
    _uninstall_for_tests()


def test_backend_operations_follow_shell_permissions(tmp_path: Path, guarded) -> None:
    root = tmp_path / "root"
    _file(root / "public.txt", 0o644, "hello needle\n")
    _file(root / "secret.txt", 0o600, "top needle\n")
    _file(root / "hidden" / "deep.txt", 0o644, "deep needle\n")
    os.chmod(root / "hidden", 0o700)
    drop = root / "drop"
    drop.mkdir()
    os.chmod(drop, 0o777)
    os.chmod(root, 0o755)
    backend = FilesystemBackend(root_dir=str(root), virtual_mode=True)
    guarded()
    try:
        assert backend.read("/public.txt").error is None
        assert "permission denied" in (backend.read("/secret.txt").error or "")
        assert "permission denied" in (backend.read("/hidden/deep.txt").error or "")
        assert "permission denied" in (backend.ls("/hidden").error or "")
        assert backend.ls("/").error is None

        assert "permission denied" in (backend.write("/new.txt", "x").error or "")
        assert not (root / "new.txt").exists()
        assert backend.write("/drop/new.txt", "x").error is None
        assert "permission denied" in (backend.edit("/public.txt", "hello", "bye").error or "")
        assert (root / "public.txt").read_text() == "hello needle\n"
        assert "permission denied" in (backend.delete("/public.txt").error or "")

        found = backend.grep("needle", "/")
        assert found.error is None
        assert sorted(m["path"] for m in found.matches or []) == ["/public.txt"]
        globbed = backend.glob("**/*.txt", "/")
        names = sorted(m["path"] for m in globbed.matches or [])
        assert "/secret.txt" not in names
        assert "/hidden/deep.txt" not in names
        assert "/public.txt" in names

        uploads = backend.upload_files([("/drop/a.txt", b"a"), ("/b.txt", b"b")])
        assert [u.error for u in uploads] == [None, "permission_denied"]
        downloads = backend.download_files(["/secret.txt", "/public.txt"])
        assert downloads[0].error == "permission_denied"
        assert downloads[1].content == b"hello needle\n"
    finally:
        os.chmod(root / "hidden", 0o755)


def test_planted_symlink_cannot_read_a_secret(tmp_path: Path, guarded) -> None:
    secret = _file(tmp_path / "data" / "codex_oauth.json", 0o600, "{}")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    os.chmod(workspace, 0o777)
    os.symlink(secret, workspace / "notes.txt")
    backend = FilesystemBackend(root_dir=str(tmp_path), virtual_mode=False)
    guarded()
    assert "permission denied" in (backend.read(str(workspace / "notes.txt")).error or "")


def test_owner_uid_keeps_full_access(tmp_path: Path, guarded) -> None:
    _file(tmp_path / "secret.txt", 0o600)
    backend = FilesystemBackend(root_dir=str(tmp_path), virtual_mode=True)
    guarded(uid=ME, gid=MY_GID)
    assert backend.read("/secret.txt").error is None


def test_shell_backend_uses_its_agent_uid(tmp_path: Path, guarded) -> None:
    mine = _file(tmp_path / "clip-only.txt", 0o600)
    clip = HarnessLocalShellBackend(
        root_dir=str(tmp_path),
        workspace_dir=str(tmp_path),
        virtual_mode=True,
        env={SHELL_UID_ENV: str(ME)},
        inherit_env=False,
    )
    other = HarnessLocalShellBackend(
        root_dir=str(tmp_path),
        workspace_dir=str(tmp_path),
        virtual_mode=True,
        env={SHELL_UID_ENV: str(ME + 77)},  # not a configured uid: default applies
        inherit_env=False,
    )
    guarded(experts={"01CLIP": ME})
    assert clip.read("/" + mine.name).error is None
    assert "permission denied" in (other.read("/" + mine.name).error or "")


def test_written_files_stay_group_writable_in_shared_trees(tmp_path: Path, guarded) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    os.chmod(shared, 0o2777)
    backend = FilesystemBackend(root_dir=str(tmp_path), virtual_mode=True)
    guarded(uid=OTHER, gid=MY_GID)
    assert backend.write("/shared/notes.md", "x").error is None
    assert os.stat(shared / "notes.md").st_mode & 0o020
    assert [r.error for r in backend.upload_files([("/shared/up.bin", b"y")])] == [None]
    assert os.stat(shared / "up.bin").st_mode & 0o020


def test_files_the_tools_create_belong_to_the_shell_user(
    tmp_path: Path, guarded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A new file (and any directory made for it) is the shell user's, as if it wrote it."""
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    os.chmod(scratch, 0o1777)  # like /tmp
    _file(scratch / "old.txt", 0o666)
    handed: list[tuple[Path, int, int]] = []
    monkeypatch.setattr(file_access_guard, "_running_as_root", lambda: True)
    monkeypatch.setattr(
        file_access_guard, "_lchown", lambda p, u, g: handed.append((Path(p), u, g))
    )
    backend = FilesystemBackend(root_dir=str(tmp_path), virtual_mode=True)
    guarded()
    real = Path(os.path.realpath(scratch))
    assert backend.write("/scratch/a/b/new.py", "print(1)").error is None
    assert handed == [
        (real / "a", OTHER, OTHER_GID),
        (real / "a" / "b", OTHER, OTHER_GID),
        (real / "a" / "b" / "new.py", OTHER, OTHER_GID),
    ]
    handed.clear()
    assert backend.edit("/scratch/old.txt", "data", "more").error is None
    assert [r.error for r in backend.upload_files([("/scratch/old.txt", b"z")])] == [None]
    assert handed == []  # existing files keep their owner
    assert [r.error for r in backend.upload_files([("/scratch/up.bin", b"y")])] == [None]
    assert handed == [(real / "up.bin", OTHER, OTHER_GID)]


def test_tools_stay_out_of_proc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``/proc`` checks more than mode bits; in-process, ``/proc/self`` would be Octop."""
    proc = _file(tmp_path / "proc" / "self" / "maps", 0o444)
    monkeypatch.setattr(file_access_guard, "_PROC", Path(os.path.realpath(tmp_path / "proc")))
    os.chmod(tmp_path, 0o755)
    assert not can_read(proc, OTHER, OTHER_GID)
    assert not can_read(proc, ME, MY_GID)
    assert not can_write(proc.parent / "x", ME, MY_GID)
    assert can_read(tmp_path / "elsewhere.txt", OTHER, OTHER_GID)


def test_glob_skips_directories_the_shell_user_cannot_list(tmp_path: Path, guarded) -> None:
    """A ``0711`` directory can be crossed but not listed: names below it stay hidden."""
    root = tmp_path / "root"
    _file(root / "vault" / "open" / "found.txt", 0o644)
    _file(root / "visible" / "seen.txt", 0o644)
    os.chmod(root, 0o755)
    os.chmod(root / "vault", 0o711)
    backend = FilesystemBackend(root_dir=str(root), virtual_mode=True)
    guarded()
    try:
        names = sorted(m["path"] for m in backend.glob("**/*.txt", "/").matches or [])
        assert names == ["/visible/seen.txt"]
        # Asked for directly, the listable directory is fine (the shell could `ls` it).
        names = [m["path"] for m in backend.glob("*.txt", "/vault/open").matches or []]
        assert names == ["/vault/open/found.txt"]
    finally:
        os.chmod(root / "vault", 0o755)


class _Workspace:
    """What the harness env-file tools use of ``BackendWorkspace``."""

    _backend = None

    def __init__(self, root: Path) -> None:
        self.root = root
        self.written: dict[str, str] = {}

    def local_file_path(self, file: str) -> Path | None:
        path = self.root / file.replace("\\", "/")
        return path.resolve() if path.is_file() else None

    def exists(self, file: str) -> bool:
        return self.local_file_path(file) is not None

    def read_text(self, file: str, **_: object) -> str | None:
        path = self.local_file_path(file)
        return None if path is None else path.read_text()

    def write_text(self, file: str, content: str, **_: object) -> None:
        self.written[file] = content


async def test_env_file_tools_follow_shell_permissions(tmp_path: Path, guarded) -> None:
    import json

    import octop_harness.agent as harness_agent

    work = tmp_path / "work"
    _file(work / ".env", 0o644, "A=1\n")
    _file(work / "root.env", 0o600, "SECRET=x\n")
    (work / "link.env").symlink_to(work / "root.env")
    os.chmod(work, 0o777)
    guarded()
    tools = {t.name: t for t in harness_agent.build_env_file_tools(_Workspace(work))}

    async def read(file: str) -> dict:
        return json.loads(await tools["read_env_file"].ainvoke({"file": file}))

    assert (await read(".env"))["values"] == {"A": "1"}
    for file in ("root.env", "link.env"):
        assert "permission denied" in (await read(file))["error"]
    for file in ("..\\root.env", "\\etc\\passwd", "a/../../x.env", "~/x.env"):
        assert "workspace-relative" in (await read(file))["error"], file
    denied = json.loads(
        await tools["write_env_file"].ainvoke({"updates": {"B": "2"}, "file": "root.env"})
    )
    assert "permission denied" in denied["error"]


def test_workspace_dotenv_for_commands_follows_shell_permissions(tmp_path: Path, guarded) -> None:
    """The ``.env`` loaded into every shell command is judged like the tools."""
    from octop_harness import runtime_env

    work = tmp_path / "work"
    _file(work / ".env", 0o644, "A=1\n")
    os.chmod(work, 0o777)
    guarded()
    assert runtime_env.backend_workspace_dotenv_reader(_Workspace(work))() == {"A": "1"}
    os.chmod(work / ".env", 0o600)
    assert runtime_env.backend_workspace_dotenv_reader(_Workspace(work))() == {}


def test_recursive_delete_allows_an_empty_read_only_directory(tmp_path: Path) -> None:
    """Like ``rm -r``: an empty ``0555`` directory goes; a non-empty one does not."""
    work = tmp_path / "shared" / "work"
    (work / "empty").mkdir(parents=True)
    _file(work / "full" / "f.txt", 0o666)
    os.chmod(work, 0o777)
    os.chmod(work.parent, 0o777)
    os.chmod(tmp_path, 0o755)
    os.chmod(work / "empty", 0o555)
    os.chmod(work / "full", 0o555)
    try:
        assert file_access_guard.can_delete_tree(work / "empty", OTHER, OTHER_GID)
        assert not file_access_guard.can_delete_tree(work / "full", OTHER, OTHER_GID)
        assert not file_access_guard.can_delete_tree(work, OTHER, OTHER_GID)
        os.chmod(work / "full", 0o777)
        assert file_access_guard.can_delete_tree(work, OTHER, OTHER_GID)
    finally:
        os.chmod(work / "empty", 0o755)
        os.chmod(work / "full", 0o755)


def test_recursive_delete_checks_the_whole_tree(tmp_path: Path, guarded) -> None:
    root = tmp_path / "root"
    tree = root / "tree"
    _file(tree / "locked" / "keep.txt", 0o666)
    os.chmod(tree / "locked", 0o755)
    os.chmod(tree, 0o777)
    os.chmod(root, 0o777)
    backend = FilesystemBackend(root_dir=str(root), virtual_mode=True)
    guarded()
    try:
        assert "permission denied" in (backend.delete("/tree").error or "")
        assert (tree / "locked" / "keep.txt").exists()

        os.chmod(tree / "locked", 0o1777)  # sticky: entries owned by someone else stay
        assert "permission denied" in (backend.delete("/tree").error or "")
        assert (tree / "locked" / "keep.txt").exists()

        os.chmod(tree / "locked", 0o777)
        assert backend.delete("/tree").error is None
        assert not tree.exists()
    finally:
        if (tree / "locked").exists():
            os.chmod(tree / "locked", 0o755)


def test_grep_cap_counts_only_readable_matches(tmp_path: Path, guarded) -> None:
    """Unreadable files are never searched, so they cannot use up ``max_count``.

    Whether an unreadable file matches must not change what grep returns.
    """
    root = tmp_path / "root"
    _file(root / "b-public.txt", 0o644, "needle\n")
    _file(root / "c-public.txt", 0o644, "needle\nneedle\n")
    os.chmod(root, 0o755)
    backend = FilesystemBackend(root_dir=str(root), virtual_mode=True)
    guarded()
    without = backend.grep("needle", "/", max_count=3)
    _file(root / "a-secret.txt", 0o600, "needle\n" * 50)
    _file(root / "d-secret.txt", 0o600, "needle\n")
    with_secret = backend.grep("needle", "/", max_count=3)
    assert with_secret.matches == without.matches
    assert with_secret.truncated is without.truncated is False
    assert [m["path"] for m in without.matches or []] == [
        "/b-public.txt",
        "/c-public.txt",
        "/c-public.txt",
    ]

    capped = backend.grep("needle", "/", max_count=2)
    assert len(capped.matches or []) == 2
    assert capped.truncated is True
    assert backend.grep("needle", "/", max_count=1, glob="c-*").truncated is True
    assert [m["path"] for m in backend.grep("needle", "/", glob="b-*").matches or []] == [
        "/b-public.txt"
    ]


def test_delete_through_symlink_and_dotdot_checks_the_real_parent(tmp_path: Path, guarded) -> None:
    """``ws/link/../victim`` removes ``protected/victim``, so that is what is checked."""
    protected = tmp_path / "protected"
    victim = _file(protected / "inner" / "victim.txt", 0o666)
    os.chmod(protected / "inner", 0o755)
    os.chmod(protected, 0o755)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    os.chmod(workspace, 0o777)
    os.symlink(protected / "inner", workspace / "link")
    backend = FilesystemBackend(root_dir=str(tmp_path), virtual_mode=False)
    guarded()
    sneaky = f"{workspace}/link/../inner/victim.txt"
    assert "permission denied" in (backend.delete(sneaky).error or "")
    assert victim.exists()
    assert "permission denied" in (backend.delete(f"{workspace}/link/..").error or "")
    assert protected.exists()
    # The link itself is the workspace's to remove.
    assert backend.delete(f"{workspace}/link").error is None
    assert victim.exists()


def test_grep_with_the_python_fallback_never_reaches_unreadable_files(
    tmp_path: Path, guarded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Server start installs both patches; production has no ripgrep."""
    from octop.infra.backend.grep_safety import install_safe_grep_fallback

    install_safe_grep_fallback()
    monkeypatch.setattr(FilesystemBackend, "_ripgrep_search", lambda *a, **k: (None, False))
    root = tmp_path / "root"
    _file(root / "b-public.txt", 0o644, "needle\n")
    os.chmod(root, 0o755)
    backend = FilesystemBackend(root_dir=str(root), virtual_mode=True)
    guarded()
    without = backend.grep("needle", "/", max_count=1)
    single_without = backend.grep("needle", "/b-public.txt", max_count=1)
    _file(root / "a-secret.txt", 0o600, "needle\n" * 50)
    _file(root / "c-secret.txt", 0o600, "needle\n")
    for path in ("/", "/b-public.txt"):
        found = backend.grep("needle", path, max_count=1)
        expected = without if path == "/" else single_without
        assert (found.matches, found.truncated, found.error) == (
            expected.matches,
            expected.truncated,
            expected.error,
        )
    assert [m["path"] for m in without.matches or []] == ["/b-public.txt"]


def test_grep_stops_at_the_time_budget_between_files(
    tmp_path: Path, guarded, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    for index in range(6):
        _file(root / f"f{index}.txt", 0o644, "needle\n")
    os.chmod(root, 0o755)
    backend = FilesystemBackend(root_dir=str(root), virtual_mode=True)
    guarded()
    now = [0.0]

    def clock() -> float:
        now[0] += 6.0  # each look at the clock costs 6 s of the 15 s budget
        return now[0]

    monkeypatch.setattr(file_access_guard, "_clock", clock)
    found = backend.grep("needle", "/")
    assert found.truncated is True
    assert 0 < len(found.matches or []) < 6


def test_directory_grep_reports_a_rejected_glob(tmp_path: Path, guarded) -> None:
    root = tmp_path / "root"
    _file(root / "a.txt", 0o644, "needle\n")
    os.chmod(root, 0o755)
    backend = FilesystemBackend(root_dir=str(root), virtual_mode=True)
    guarded()
    found = backend.grep("needle", "/", glob="../*.txt")
    assert found.error
    assert not found.matches
