"""PostgreSQL dump/restore via client tools on PATH."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path

from psycopg.conninfo import conninfo_to_dict, make_conninfo

from octop.infra.errors import ErrorCode, OctopError

# LangGraph PostgresSaver state. ``checkpoint_blobs`` keeps every version of every
# channel, so it grows with each agent step and dominates the control-plane DB.
CHECKPOINT_TABLES = ("checkpoint_writes", "checkpoint_blobs", "checkpoints")
# A restore that skipped checkpoint data must leave all of these live objects alone.
CHECKPOINT_RESTORE_KEEP = (*CHECKPOINT_TABLES, "checkpoint_migrations")


def _require_tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise OctopError(
            ErrorCode.BACKUP_CLIENT_MISSING,
            f"{name} not found on PATH; required for PostgreSQL backup/restore",
            details={"tool": name},
        )
    return path


def _client_connection(conninfo: str) -> tuple[str, dict[str, str]]:
    """Keep the database password out of process arguments and error commands."""
    params = {
        key: str(value) for key, value in conninfo_to_dict(conninfo).items() if value is not None
    }
    env = dict(os.environ)
    password = params.pop("password", None)
    if password is not None:
        env["PGPASSWORD"] = password
    return make_conninfo(**params), env


def postgres_dump_data_exclusions(
    *,
    include_chats: bool,
    chat_tables: Sequence[str],
) -> tuple[str, ...]:
    """Tables whose rows stay out of a backup dump.

    ``secrets`` holds the session signing key and other instance credentials.
    Those rows are restored from the running instance, not from the archive.
    """
    names = ["secrets"]
    if not include_chats:
        names.extend(chat_tables)
    return tuple(names)


def dump_contains_table_data(dump_file: Path, table: str) -> bool:
    """Return whether a custom-format dump still carries ``table`` row data.

    Missing ``pg_restore`` fails closed: the dump is treated as if the rows
    are present, so a caller can refuse to hand the file out.
    """
    pg_restore = shutil.which("pg_restore")
    if pg_restore is None:
        return True
    proc = subprocess.run(
        [pg_restore, "-l", str(dump_file)],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return True
    return any(toc_line_has_table_data(line, table) for line in proc.stdout.splitlines())


def toc_line_has_table_data(line: str, table: str) -> bool:
    """Return whether one ``pg_restore -l`` line is ``TABLE DATA`` for *table*.

    Example: ``3220; 0 16587 TABLE DATA public secrets postgres``.
    """
    parts = line.split()
    return len(parts) >= 7 and parts[3] == "TABLE" and parts[4] == "DATA" and parts[6] == table


def dump_postgres(
    conninfo: str,
    dest: Path,
    *,
    exclude_table_data: Sequence[str] = (),
) -> None:
    pg_dump = _require_tool("pg_dump")
    dest.parent.mkdir(parents=True, exist_ok=True)
    safe_conninfo, env = _client_connection(conninfo)
    cmd = [pg_dump, "-Fc", "-f", str(dest), "--dbname", safe_conninfo]
    for table in exclude_table_data:
        cmd.extend(["--exclude-table-data", table])
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        raise OctopError(
            ErrorCode.INTERNAL_ERROR,
            f"pg_dump failed: {proc.stderr.strip() or proc.stdout.strip()}",
        )


def filter_restore_toc(toc: str, keep_live_tables: Sequence[str]) -> str:
    """Comment out ``pg_restore -l`` entries that touch *keep_live_tables*.

    Covers the tables, their data, constraints, ACLs and comments (the table name
    appears as a token) and their indexes (``INDEX <schema> <table>_…``).
    ``pg_restore --clean -L`` then neither drops nor recreates those live objects.
    """
    names = set(keep_live_tables)
    prefixes = tuple(f"{name}_" for name in keep_live_tables)
    out: list[str] = []
    for line in toc.splitlines():
        head, sep, rest = line.partition(";")
        tokens = rest.split()
        skip = False
        if sep and head.strip().isdigit() and len(tokens) > 3:
            desc_and_tail = tokens[2:-1]  # drop tableoid/oid and the trailing owner
            if any(tok in names for tok in desc_and_tail):
                skip = True
            elif desc_and_tail[:1] == ["INDEX"] and len(desc_and_tail) >= 3:
                skip = desc_and_tail[2].startswith(prefixes)
        out.append(f";{line}" if skip else line)
    return "\n".join(out) + "\n"


def restore_postgres(
    conninfo: str,
    dump_file: Path,
    *,
    keep_live_tables: Sequence[str] = (),
) -> None:
    pg_restore = _require_tool("pg_restore")
    safe_conninfo, env = _client_connection(conninfo)
    list_args: list[str] = []
    if keep_live_tables:
        listed = subprocess.run(
            [pg_restore, "-l", str(dump_file)],
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        if listed.returncode != 0:
            raise OctopError(
                ErrorCode.INTERNAL_ERROR,
                f"pg_restore -l failed: {listed.stderr.strip() or listed.stdout.strip()}",
            )
        toc_path = dump_file.with_name(dump_file.name + ".toc")
        toc_path.write_text(filter_restore_toc(listed.stdout, keep_live_tables), encoding="utf-8")
        list_args = ["-L", str(toc_path)]
    proc = subprocess.run(
        [
            pg_restore,
            "--clean",
            "--if-exists",
            "--no-owner",
            "--exit-on-error",
            "--single-transaction",
            *list_args,
            "--dbname",
            safe_conninfo,
            str(dump_file),
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        raise OctopError(
            ErrorCode.INTERNAL_ERROR,
            f"pg_restore failed: {proc.stderr.strip() or proc.stdout.strip()}",
        )
