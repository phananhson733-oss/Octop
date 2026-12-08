"""SQL for ``web_turn_markers``: dashboard chat turns that are still running (fork-only)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import sql_in_placeholders

_COLUMNS = "thread_id,turn_id,agent_id,user_id,boot_id,started_at,seen_at,auto_resumed,metadata"


@dataclass(frozen=True)
class WebTurnMarker:
    thread_id: str
    turn_id: str
    agent_id: str
    user_id: int
    boot_id: str
    started_at: int
    seen_at: int
    auto_resumed: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Any) -> WebTurnMarker:
        try:
            meta = json.loads(row["metadata"] or "{}")
        except ValueError:
            meta = {}
        return cls(
            thread_id=str(row["thread_id"]),
            turn_id=str(row["turn_id"]),
            agent_id=str(row["agent_id"]),
            user_id=int(row["user_id"]),
            boot_id=str(row["boot_id"]),
            started_at=int(row["started_at"]),
            seen_at=int(row["seen_at"]),
            auto_resumed=bool(row["auto_resumed"]),
            metadata=meta if isinstance(meta, dict) else {},
        )


class WebTurnMarkerRepo:
    def __init__(self, db: DatabasePool) -> None:
        self._db = db

    def upsert(self, marker: WebTurnMarker) -> None:
        """Record a turn that just started; replaces whatever the thread had before."""
        with self._db.transaction() as conn:
            conn.execute(
                f"INSERT INTO web_turn_markers({_COLUMNS}) VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(thread_id) DO UPDATE SET turn_id=excluded.turn_id,"
                "agent_id=excluded.agent_id,user_id=excluded.user_id,boot_id=excluded.boot_id,"
                "started_at=excluded.started_at,seen_at=excluded.seen_at,"
                "auto_resumed=excluded.auto_resumed,metadata=excluded.metadata",
                (
                    marker.thread_id,
                    marker.turn_id,
                    marker.agent_id,
                    marker.user_id,
                    marker.boot_id,
                    marker.started_at,
                    marker.seen_at,
                    1 if marker.auto_resumed else 0,
                    json.dumps(marker.metadata, ensure_ascii=False, default=str),
                ),
            )

    def delete_turn(self, thread_id: str, turn_id: str) -> None:
        """Drop the row of one finished turn (a later turn on the thread keeps its own)."""
        with self._db.transaction() as conn:
            conn.execute(
                "DELETE FROM web_turn_markers WHERE thread_id=? AND turn_id=?",
                (thread_id, turn_id),
            )

    def heartbeat(self, boot_id: str, thread_ids: list[str], now: int) -> None:
        if not thread_ids:
            return
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE web_turn_markers SET seen_at=? WHERE boot_id=? "
                f"AND thread_id IN ({sql_in_placeholders(len(thread_ids))})",
                (now, boot_id, *thread_ids),
            )

    def list_other_boots(self, boot_id: str) -> list[WebTurnMarker]:
        """Rows left by earlier processes: turns that were running when they stopped."""
        with self._db.connect() as conn:
            rows = conn.execute(
                f"SELECT {_COLUMNS} FROM web_turn_markers WHERE boot_id<>? ORDER BY seen_at",
                (boot_id,),
            ).fetchall()
        return [WebTurnMarker.from_row(r) for r in rows]

    def claim(self, marker: WebTurnMarker) -> bool:
        """Take one left-over row for resuming; ``False`` when it changed or is gone."""
        with self._db.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM web_turn_markers WHERE thread_id=? AND turn_id=? AND boot_id=? "
                "AND auto_resumed=0",
                (marker.thread_id, marker.turn_id, marker.boot_id),
            )
            return int(cur.rowcount or 0) == 1

    def delete_other_boots(self, boot_id: str) -> int:
        with self._db.transaction() as conn:
            cur = conn.execute("DELETE FROM web_turn_markers WHERE boot_id<>?", (boot_id,))
            return int(cur.rowcount or 0)


__all__ = ["WebTurnMarker", "WebTurnMarkerRepo"]
