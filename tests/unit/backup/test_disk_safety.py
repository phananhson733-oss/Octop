"""Backups must not fill the disk, leave half-written archives, or pile up."""

from __future__ import annotations

import gzip
import json
import os
import tarfile
import time
from collections import namedtuple
from pathlib import Path
from types import SimpleNamespace

import pytest

from octop.config import DatabaseConfig
from octop.infra.backup import pg_dump, store, system_archive
from octop.infra.backup.auto import create_and_store_auto_backup
from octop.infra.backup.store import (
    list_backup_files,
    place_backup_file,
    sweep_stale_staging,
    verify_backup_archive,
)
from octop.infra.backup.system_archive import create_system_backup, restore_system_backup
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.errors import ErrorCode, OctopError
from octop.infra.utils.paths import PathLayout

_TOC = """\
;
; Archive created at 2026-12-07 08:00:00 UTC
;
215; 1259 16400 TABLE public agents pickwb
216; 1259 16385 TABLE public checkpoint_blobs pickwb
217; 1259 16390 TABLE public checkpoint_migrations pickwb
218; 1259 16395 TABLE public checkpoint_writes pickwb
219; 1259 16380 TABLE public checkpoints pickwb
220; 1259 16410 TABLE public threads pickwb
4100; 0 16385 TABLE DATA public checkpoint_blobs pickwb
4101; 0 16380 TABLE DATA public checkpoints pickwb
4102; 0 16400 TABLE DATA public agents pickwb
4200; 2606 17000 CONSTRAINT public checkpoint_blobs checkpoint_blobs_pkey pickwb
4201; 2606 17001 CONSTRAINT public agents agents_pkey pickwb
4300; 1259 17100 INDEX public checkpoint_blobs_thread_id_idx pickwb
4301; 1259 17101 INDEX public checkpoints_thread_id_idx pickwb
4302; 1259 17102 INDEX public threads_agent_idx pickwb
4400; 0 0 ACL public TABLE checkpoints pickwb
4401; 2606 17200 FK CONSTRAINT public thread_messages thread_messages_thread_id_fkey pickwb
"""


def test_filter_restore_toc_keeps_live_checkpoint_objects() -> None:
    out = pg_dump.filter_restore_toc(_TOC, pg_dump.CHECKPOINT_RESTORE_KEEP)
    skipped = {line for line in out.splitlines() if line.startswith(";2") or line.startswith(";4")}
    kept = [line for line in out.splitlines() if line and not line.startswith(";")]
    assert all("checkpoint" not in line for line in kept)
    assert any("TABLE public agents" in line for line in kept)
    assert any("TABLE DATA public agents" in line for line in kept)
    assert any("threads_agent_idx" in line for line in kept)
    assert any("agents_pkey" in line for line in kept)
    assert any("thread_messages_thread_id_fkey" in line for line in kept)
    assert len(skipped) == 10  # 4 tables, 2 data, 1 constraint, 2 indexes, 1 ACL


def test_restore_postgres_passes_filtered_list(monkeypatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(pg_dump, "_require_tool", lambda name: name)

    def run(command, **_kwargs):
        calls.append(list(command))
        if "-l" in command:
            return SimpleNamespace(returncode=0, stdout=_TOC, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(pg_dump.subprocess, "run", run)
    dump = tmp_path / "octop.dump"
    dump.write_bytes(b"x")
    pg_dump.restore_postgres(
        "postgresql://example/db", dump, keep_live_tables=pg_dump.CHECKPOINT_RESTORE_KEEP
    )
    restore_cmd = calls[-1]
    toc_path = Path(restore_cmd[restore_cmd.index("-L") + 1])
    assert "checkpoint_blobs pickwb" in toc_path.read_text(encoding="utf-8")
    assert ";216;" in toc_path.read_text(encoding="utf-8")

    calls.clear()
    pg_dump.restore_postgres("postgresql://example/db", dump)
    assert len(calls) == 1 and "-L" not in calls[0]


def test_failed_cross_device_copy_leaves_no_archive(monkeypatch, tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / ".octop")
    src = tmp_path / "staged.tar.gz"
    src.write_bytes(b"x" * 1024)

    def no_rename(self, target):
        raise OSError(18, "Invalid cross-device link")

    def copy_then_fail(source, target, *a, **k):
        Path(target).write_bytes(b"half")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(Path, "replace", no_rename)
    monkeypatch.setattr(store.shutil, "copy2", copy_then_fail)
    with pytest.raises(OSError):
        place_backup_file(layout, "octop-auto-backup-20261204T200000Z.tar.gz", src)
    monkeypatch.undo()
    assert list(layout.backups_dir.iterdir()) == []
    assert src.exists()


def test_sweep_stale_staging_only_removes_old_leftovers(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / ".octop")
    root = layout.ensure_backups_dir()
    old_dir = root / ".staging-old"
    old_dir.mkdir()
    (old_dir / "backup.tar.gz").write_bytes(b"x")
    old_partial = root / ".octop-auto-backup-1.tar.gz.partial"
    old_partial.write_bytes(b"x")
    fresh = root / ".staging-running"
    fresh.mkdir()
    real = root / "octop-auto-backup-20261203T200000Z.tar.gz"
    real.write_bytes(b"x")
    past = time.time() - 7 * 3600
    for p in (old_dir, old_dir / "backup.tar.gz", old_partial, real):
        os.utime(p, (past, past))

    assert sweep_stale_staging(layout) == 2
    assert sorted(p.name for p in root.iterdir()) == [".staging-running", real.name]


def test_sweep_keeps_staging_dir_that_is_still_being_written(tmp_path: Path) -> None:
    layout = PathLayout(tmp_path / ".octop")
    root = layout.ensure_backups_dir()
    running = root / ".staging-long-run"
    (running / "inner").mkdir(parents=True)
    (running / "inner" / "backup.tar.gz.partial").write_bytes(b"growing")
    past = time.time() - 7 * 3600
    os.utime(running, (past, past))
    os.utime(running / "inner", (past, past))

    assert sweep_stale_staging(layout) == 0
    assert running.is_dir()


def test_verify_backup_archive_rejects_truncated(tmp_path: Path) -> None:
    good = tmp_path / "good.tar.gz"
    payload = tmp_path / "manifest.json"
    payload.write_text("{}", encoding="utf-8")
    big = tmp_path / "blob.bin"
    big.write_bytes(os.urandom(512 * 1024))
    with tarfile.open(good, mode="w:gz") as tf:
        tf.add(payload, arcname="manifest.json")
        tf.add(big, arcname="blob.bin")
    verify_backup_archive(good)

    cut = tmp_path / "cut.tar.gz"
    cut.write_bytes(good.read_bytes()[: good.stat().st_size // 2])
    with pytest.raises(OctopError):
        verify_backup_archive(cut)

    no_manifest = tmp_path / "nomanifest.tar.gz"
    with gzip.open(no_manifest, "wb") as fh, tarfile.open(fileobj=fh, mode="w") as tf:
        tf.add(big, arcname="blob.bin")
    with pytest.raises(OctopError):
        verify_backup_archive(no_manifest)


@pytest.fixture
def seeded(tmp_path: Path):
    layout = PathLayout(tmp_path / "src")
    layout.root.mkdir()
    pool = SqlitePool(layout.db)
    run_migrations(pool)
    ws = layout.ensure_agent_workspace("agent01")
    (ws / "成片" / "剧A").mkdir(parents=True)
    (ws / "成片" / "剧A" / "ep1.mp4").write_bytes(b"v" * 4096)
    (ws / "成片" / "剧A" / "bundle.ZIP").write_bytes(b"z" * 4096)
    (ws / "成片" / "剧A" / "small.mp4").write_bytes(b"s" * 100)
    (ws / "成片" / "剧A" / "notes.srt").write_bytes(b"t" * 4096)
    (ws / "成片" / "剧A" / "fresh.mp4").write_bytes(b"f" * 4096)
    past = time.time() - 4 * 86400
    for name in ("ep1.mp4", "bundle.ZIP", "small.mp4", "notes.srt"):
        os.utime(ws / "成片" / "剧A" / name, (past, past))

    class Row:
        agent_id = "agent01"
        name = "剪辑专家"

    yield layout, pool, [Row()]
    pool.close()


def test_skip_large_media_lists_files_and_restore_keeps_live_media(
    seeded, tmp_path: Path, monkeypatch
) -> None:
    layout, pool, rows = seeded
    monkeypatch.setattr(system_archive, "LARGE_MEDIA_MIN_BYTES", 1000)
    archive = tmp_path / "media.tar.gz"
    create_system_backup(
        paths=layout,
        agent_rows=rows,
        pool=pool,
        db_config=DatabaseConfig(),
        dest=archive,
        skip_large_media=True,
    )
    with tarfile.open(archive, mode="r:gz") as tf:
        names = set(tf.getnames())
        skipped = json.loads(tf.extractfile("skipped-media.json").read())
    assert "workspaces/agent01/成片/剧A/small.mp4" in names
    assert "workspaces/agent01/成片/剧A/notes.srt" in names
    assert "workspaces/agent01/成片/剧A/fresh.mp4" in names  # rendered in the last 3 days
    assert "workspaces/agent01/成片/剧A/ep1.mp4" not in names
    assert "workspaces/agent01/成片/剧A/bundle.ZIP" not in names
    assert {f["path"] for f in skipped["files"]} == {"成片/剧A/ep1.mp4", "成片/剧A/bundle.ZIP"}
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".staging-")]

    # Same machine: live media is left alone and nothing is reported missing.
    result = restore_system_backup(
        archive, paths=layout, pool=pool, db_config=DatabaseConfig(), restore_config=False
    )
    assert (layout.agent_workspace("agent01") / "成片" / "剧A" / "ep1.mp4").stat().st_size == 4096
    assert result["missing_workspace_media"] == []

    # New machine: the skipped files are reported.
    target = PathLayout(tmp_path / "tgt")
    target.root.mkdir()
    target_pool = SqlitePool(target.db)
    run_migrations(target_pool)
    result = restore_system_backup(
        archive, paths=target, pool=target_pool, db_config=DatabaseConfig(), restore_config=False
    )
    target_pool.close()
    assert sorted(result["missing_workspace_media"]) == [
        "agent01/成片/剧A/bundle.ZIP",
        "agent01/成片/剧A/ep1.mp4",
    ]


def test_backup_refuses_when_disk_too_small(seeded, tmp_path: Path, monkeypatch) -> None:
    layout, pool, rows = seeded
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(system_archive.shutil, "disk_usage", lambda _p: usage(10, 10, 1024))
    archive = tmp_path / "out" / "full.tar.gz"
    with pytest.raises(OctopError) as err:
        create_system_backup(
            paths=layout, agent_rows=rows, pool=pool, db_config=DatabaseConfig(), dest=archive
        )
    assert err.value.code is ErrorCode.BACKUP_DISK_FULL
    assert not archive.exists()
    assert list(archive.parent.iterdir()) == []


def test_auto_backup_keeps_one_and_never_drops_the_last_good(seeded, monkeypatch) -> None:
    layout, pool, rows = seeded
    monkeypatch.setattr(system_archive, "LARGE_MEDIA_MIN_BYTES", 1000)
    stamps = iter(["20261201T200000Z", "20261202T200000Z", "20261203T200000Z"])
    monkeypatch.setattr(system_archive, "_timestamp", lambda: next(stamps))

    def run() -> None:
        create_and_store_auto_backup(
            paths=layout,
            agent_rows=rows,
            pool=pool,
            db_config=DatabaseConfig(),
            retention_count=1,
        )

    run()
    run()
    names = [f.name for f in list_backup_files(layout)]
    assert names == ["octop-auto-backup-20261202T200000Z.tar.gz"]
    with tarfile.open(layout.backup_file(names[0]), mode="r:gz") as tf:
        manifest = json.loads(tf.extractfile("manifest.json").read())
        assert "workspaces/agent01/成片/剧A/ep1.mp4" not in tf.getnames()
    assert manifest["includes_checkpoints"] is True  # SQLite has no checkpoint tables

    def broken(_path: Path) -> None:
        raise OctopError(ErrorCode.INTERNAL_ERROR, "backup archive is unreadable")

    monkeypatch.setattr("octop.infra.backup.auto.verify_backup_archive", broken)
    with pytest.raises(OctopError):
        run()
    assert [f.name for f in list_backup_files(layout)] == names
    assert [p.name for p in layout.backups_dir.iterdir()] == names


def test_pg_auto_backup_excludes_checkpoint_data(monkeypatch, tmp_path: Path) -> None:
    """With PostgreSQL the dump leaves checkpoint rows out and the manifest says so."""
    layout = PathLayout(tmp_path / ".octop")
    layout.root.mkdir()
    seen: dict[str, tuple[str, ...]] = {}

    def fake_dump(_conninfo, dest, *, exclude_table_data=()):
        seen["exclude"] = tuple(exclude_table_data)
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(b"dump")

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, _sql, _params=None):
            return SimpleNamespace(fetchone=lambda: (0,))

    class FakePgPool:
        dialect = "postgresql"

        def connect(self):
            return FakeConn()

    monkeypatch.setattr(system_archive, "dump_postgres", fake_dump)
    monkeypatch.setattr(system_archive, "_current_version", lambda _pool: 22)
    create_and_store_auto_backup(
        paths=layout,
        agent_rows=[],
        pool=FakePgPool(),  # type: ignore[arg-type]
        db_config=DatabaseConfig(driver="postgresql", url="postgresql://u:p@db.invalid/octop"),
        retention_count=1,
    )
    assert set(pg_dump.CHECKPOINT_TABLES) <= set(seen["exclude"])
    (entry,) = list_backup_files(layout)
    with tarfile.open(layout.backup_file(entry.name), mode="r:gz") as tf:
        manifest = json.loads(tf.extractfile("manifest.json").read())
    assert manifest["includes_checkpoints"] is False
    assert [p.name for p in layout.backups_dir.iterdir()] == [entry.name]
