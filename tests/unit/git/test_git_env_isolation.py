"""Git run from a hook must not touch the repository the hook belongs to.

``git commit`` exports ``GIT_DIR`` / ``GIT_INDEX_FILE`` / ``GIT_CONFIG_PARAMETERS``
to its hooks. Each test here points those at a decoy repository and checks
that the decoy is byte-for-byte unchanged afterwards.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from tests.support.git_env import isolate_git_env

from octop.infra.git import HostGitTarget, resolve_git_binary
from octop.infra.git.repo import commit_paths, get_status

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True
    ).stdout


def _make_repo(path: Path, email: str = "test@example.com") -> Path:
    path.mkdir()
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", email)
    _git(path, "config", "user.name", "Test")
    (path / "tracked.txt").write_text("line1\n")
    _git(path, "add", "tracked.txt")
    _git(path, "commit", "-m", "init")
    return path


def _make_decoy(tmp_path: Path) -> tuple[Path, Path]:
    """A repository with a linked worktree, like a checkout with worktrees."""
    decoy = _make_repo(tmp_path / "decoy", email="owner@example.com")
    _git(decoy, "worktree", "add", "-b", "wt", str(tmp_path / "decoy-wt"))
    return decoy, tmp_path / "decoy-wt"


def _snapshot(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _point_git_at(monkeypatch: pytest.MonkeyPatch, decoy: Path) -> None:
    """Export what ``git commit`` hands a hook run in the decoy's worktree."""
    gitdir = decoy / ".git" / "worktrees" / "decoy-wt"
    monkeypatch.setenv("GIT_DIR", str(gitdir))
    monkeypatch.setenv("GIT_INDEX_FILE", str(gitdir / "index"))
    monkeypatch.setenv("GIT_PREFIX", "")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.hookspath'='/nonexistent'")


@needs_git
def test_isolate_git_env_keeps_hook_repo_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decoy, _ = _make_decoy(tmp_path)
    before = _snapshot(decoy)
    _point_git_at(monkeypatch, decoy)

    isolate_git_env(monkeypatch, tmp_path / "gitconfig")
    # test_git_repo's setup; on 2026-12-14 it set core.bare and [user] in the
    # real .git/config when run from a worktree's commit hook.
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(remote))
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.email", "test@example.com")

    assert _snapshot(decoy) == before
    assert _git(remote, "config", "core.bare").strip() == "true"
    assert _git(work, "config", "--local", "user.email").strip() == "test@example.com"


@needs_git
async def test_host_target_ignores_inherited_git_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decoy, decoy_wt = _make_decoy(tmp_path)
    repo = _make_repo(tmp_path / "repo")
    before = _snapshot(decoy)
    _point_git_at(monkeypatch, decoy)
    monkeypatch.setenv("GIT_WORK_TREE", str(decoy_wt))

    target = HostGitTarget(repo, resolve_git_binary())
    (repo / "new.txt").write_text("new\n")
    snapshot = await get_status(target)
    assert [f.path for f in snapshot.files] == ["new.txt"]
    result = await commit_paths(target, "feat: add new", include_unstaged=True)
    assert result["commit"]

    assert _snapshot(decoy) == before
    for key in (
        "GIT_DIR",
        "GIT_INDEX_FILE",
        "GIT_PREFIX",
        "GIT_CONFIG_PARAMETERS",
        "GIT_WORK_TREE",
    ):
        monkeypatch.delenv(key)
    assert _git(repo, "rev-list", "--count", "HEAD").strip() == "2"
