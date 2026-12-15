"""Keep test ``git`` subprocesses away from the caller's repository.

A ``git commit`` hook runs ``make all`` with ``GIT_DIR``, ``GIT_INDEX_FILE``,
``GIT_CONFIG_PARAMETERS`` and similar variables exported. Tests that build
throwaway repositories would otherwise run ``git init --bare`` / ``git config``
against the repository being committed to (on 2026-12-14 this set
``core.bare = true`` and a test ``[user]`` in the real ``.git/config``).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest


def isolate_git_env(monkeypatch: pytest.MonkeyPatch, global_config: Path) -> None:
    """Drop every inherited ``GIT_*`` variable and point git at empty config."""
    for key in [k for k in os.environ if k.upper().startswith("GIT_")]:
        monkeypatch.delenv(key)
    global_config.touch()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
