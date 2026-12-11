"""Continue dashboard chat turns that a restart of ``octop run`` cut off.

Restarting the web process kills the agent turns it is running; before this, the user had to type
"continue" in each conversation. Now:

* While ``octop run`` serves, every dashboard WebSocket turn keeps one row in ``web_turn_markers``
  (one per thread). The row is deleted when the turn ends for any reason other than the process
  stopping: a normal end, an error, the user's Stop, an approval pause.
* About once a minute the rows of the turns still running get ``seen_at`` refreshed, so a row
  tells when the process was last seen running that turn.
* On shutdown the tracker is detached before the turns are cancelled, so their rows stay. A
  killed process (SIGKILL, OOM) leaves them as well.
* The next ``octop run`` looks at rows left by other processes (other ``boot_id``). A row is
  resumed when it was seen at most ``web_turn_resume_minutes`` ago and was not itself an automatic
  resume. Rows are claimed with a conditional DELETE, so each one is resumed at most once.
* Resuming sends the thread one more turn as the thread's owner, with the same turn settings
  (MCP servers, skills, model, ...), and a text that says it was sent by the system after a
  restart. The text also quotes what the user wrote to start the cut-off turn: when that was the
  thread's first turn, the checkpointer may have saved none of it (``durability="exit"`` writes
  only when a turn ends), and the agent would not know what it was asked to do. The new turn is marked as an automatic resume, so if that one is cut off too it is not
  resumed again; the next turn the user starts clears the mark.

A thread the user has already written to after the restart is left alone: the user's own turn
replaced the row (one row per thread), and a thread with a turn running is skipped. The resume
message also carries how many user turns the thread had started in this process when the resume
was decided; if a user turn started on the thread after that (for example while MCP servers were
loading, or because the user's message was queued first), the resume turn is dropped when the
channel picks it up.

Only ``launch.py`` starts this. CLI commands that boot an in-process server must not resume turns
of the web process.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from octop_gateway.models import ChannelSubject, InboundMessage, TextContent

from octop.i18n import tr
from octop.infra.db.repos.web_turn_markers import WebTurnMarker, WebTurnMarkerRepo
from octop.infra.gateway.process.message_keys import INBOUND_ATTACHMENTS_KEY
from octop.infra.gateway.threads import ThreadRegistry
from octop.infra.gateway.ws import WS_CHANNEL_ID
from octop.infra.utils.locale import Locale, resolve_user_locale

if TYPE_CHECKING:
    from octop.infra.gateway.gateway import Gateway

logger = logging.getLogger(__name__)

# Inbound metadata flag on a turn this module started.
AUTO_RESUME_META_KEY = "octop_auto_resume"
# On that turn: user turns the thread had started in this process when the resume was decided.
AUTO_RESUME_USER_TURNS_KEY = "octop_auto_resume_user_turns"
# Marker metadata only: the text the user sent to start the turn, quoted when resuming it.
RESUME_REQUEST_KEY = "octop_resume_request"
RESUME_REQUEST_MAX_CHARS = 4000
# Per-connection, per-message or per-user keys that must not be replayed into the resumed turn
# (``user_is_admin`` is recomputed from the user's current role).
_DROP_META_KEYS = frozenset(
    {
        "ws_connection_id",
        INBOUND_ATTACHMENTS_KEY,
        AUTO_RESUME_META_KEY,
        AUTO_RESUME_USER_TURNS_KEY,
        RESUME_REQUEST_KEY,
        "user_is_admin",
    }
)
HEARTBEAT_SECONDS = 60.0
# Wait after boot before resuming, so dashboards can reconnect and the HTTP side is up.
RESUME_DELAY_SECONDS = 15.0


@dataclass(frozen=True)
class ResumeDecision:
    marker: WebTurnMarker
    resume: bool
    reason: str


def plan_resumes(
    markers: list[WebTurnMarker], *, now: int, window_seconds: int
) -> list[ResumeDecision]:
    """Which left-over turns to resume. ``markers`` come from earlier processes only."""
    decisions: list[ResumeDecision] = []
    for marker in markers:
        if window_seconds <= 0:
            decisions.append(ResumeDecision(marker, False, "disabled"))
        elif marker.auto_resumed:
            decisions.append(ResumeDecision(marker, False, "already_auto_resumed"))
        elif now - marker.seen_at > window_seconds:
            decisions.append(ResumeDecision(marker, False, "stale"))
        else:
            decisions.append(ResumeDecision(marker, True, "interrupted"))
    return decisions


def saved_turn_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Turn settings worth replaying: everything but connection ids, attachments and our flag."""
    return {k: v for k, v in (metadata or {}).items() if k not in _DROP_META_KEYS}


def turn_request_text(message: InboundMessage) -> str:
    """What the user typed to start this turn, cut to ``RESUME_REQUEST_MAX_CHARS``."""
    text = message.text.strip()
    if len(text) > RESUME_REQUEST_MAX_CHARS:
        text = text[:RESUME_REQUEST_MAX_CHARS] + "…"
    return text


class WebTurnTracker:
    """Keeps ``web_turn_markers`` in step with the dashboard turns this process runs."""

    def __init__(
        self,
        repo: WebTurnMarkerRepo,
        *,
        boot_id: str,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._repo = repo
        self._boot_id = boot_id
        self._clock = clock
        self._live: dict[str, str] = {}
        self._user_turns: dict[str, int] = {}

    @property
    def boot_id(self) -> str:
        return self._boot_id

    def user_turns(self, thread_id: str) -> int:
        """User (not automatic) turns started on *thread_id* in this process."""
        return self._user_turns.get(thread_id, 0)

    def superseded(self, message: InboundMessage, thread_id: str) -> bool:
        """True for a resume turn whose thread got a user turn after the resume was decided."""
        meta = message.metadata if isinstance(message.metadata, dict) else {}
        if not meta.get(AUTO_RESUME_META_KEY):
            return False
        seen = meta.get(AUTO_RESUME_USER_TURNS_KEY)
        return isinstance(seen, int) and self.user_turns(thread_id) != seen

    def live_thread_ids(self) -> list[str]:
        return list(self._live)

    async def turn_started(self, message: InboundMessage, thread_id: str) -> str | None:
        """Record a starting turn; returns the key :meth:`turn_ended` needs, or ``None``."""
        meta = message.metadata if isinstance(message.metadata, dict) else {}
        auto = bool(meta.get(AUTO_RESUME_META_KEY))
        if not auto:
            self._user_turns[thread_id] = self.user_turns(thread_id) + 1
        subject = message.channel_subject.subject_id if message.channel_subject else ""
        try:
            user_id = int(subject)
        except (TypeError, ValueError):
            return None
        now = int(self._clock())
        saved = saved_turn_metadata(meta)
        request = "" if auto else turn_request_text(message)
        if request:
            saved[RESUME_REQUEST_KEY] = request
        marker = WebTurnMarker(
            thread_id=thread_id,
            turn_id=uuid.uuid4().hex,
            agent_id=str(message.tenant_id or ""),
            user_id=user_id,
            boot_id=self._boot_id,
            started_at=now,
            seen_at=now,
            auto_resumed=auto,
            metadata=saved,
        )
        try:
            await asyncio.to_thread(self._repo.upsert, marker)
        except Exception:
            logger.exception("web turn marker: record failed thread=%s", thread_id)
            return None
        self._live[thread_id] = marker.turn_id
        return marker.turn_id

    async def turn_ended(self, thread_id: str, turn_key: str) -> None:
        if self._live.get(thread_id) == turn_key:
            del self._live[thread_id]
        try:
            await asyncio.to_thread(self._repo.delete_turn, thread_id, turn_key)
        except Exception:
            logger.exception("web turn marker: clear failed thread=%s", thread_id)

    async def heartbeat(self) -> None:
        live = self.live_thread_ids()
        if live:
            await asyncio.to_thread(self._repo.heartbeat, self._boot_id, live, int(self._clock()))


class WebTurnResume:
    """Tracks this process's dashboard turns and resumes the ones the last process left."""

    def __init__(
        self,
        *,
        gateway: Gateway,
        agent_manager: Any,
        repo: WebTurnMarkerRepo,
        user_repo: Any,
        window_minutes: int,
        boot_id: str | None = None,
        resume_delay: float = RESUME_DELAY_SECONDS,
        heartbeat_seconds: float = HEARTBEAT_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._gateway = gateway
        self._agent_manager = agent_manager
        self._repo = repo
        self._user_repo = user_repo
        self._window_seconds = max(0, int(window_minutes)) * 60
        self._resume_delay = resume_delay
        self._heartbeat_seconds = heartbeat_seconds
        self._clock = clock
        self.tracker = WebTurnTracker(repo, boot_id=boot_id or uuid.uuid4().hex, clock=clock)
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def enabled(self) -> bool:
        return self._window_seconds > 0

    def start(self) -> None:
        if not self.enabled:
            logger.info("web turn resume is off (web_turn_resume_minutes=0)")
            return
        ws_channel = self._gateway.ws_channel
        if ws_channel is None:
            logger.warning("web turn resume: dashboard channel not ready; not started")
            return
        ws_channel.set_turn_tracker(self.tracker)
        self._tasks = [
            asyncio.create_task(self._resume_later(), name="web-turn-resume"),
            asyncio.create_task(self._heartbeat_forever(), name="web-turn-heartbeat"),
        ]

    async def stop(self) -> None:
        """Detach before the gateway cancels the running turns, so their rows stay."""
        ws_channel = self._gateway.ws_channel
        if ws_channel is not None:
            ws_channel.set_turn_tracker(None)
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _resume_later(self) -> None:
        await asyncio.sleep(self._resume_delay)
        try:
            await self.resume_interrupted()
        except Exception:
            logger.exception("web turn resume pass failed")

    async def _heartbeat_forever(self) -> None:
        while True:
            await asyncio.sleep(self._heartbeat_seconds)
            try:
                await self.tracker.heartbeat()
            except Exception:
                logger.exception("web turn heartbeat failed")

    async def resume_interrupted(self) -> list[str]:
        """Resume what the previous process left; returns the thread ids resumed."""
        boot_id = self.tracker.boot_id
        markers = await asyncio.to_thread(self._repo.list_other_boots, boot_id)
        decisions = plan_resumes(
            markers, now=int(self._clock()), window_seconds=self._window_seconds
        )
        resumed: list[str] = []
        for decision in decisions:
            marker = decision.marker
            reason = decision.reason
            if decision.resume:
                try:
                    reason = await self._resume_one(marker)
                except Exception:
                    logger.exception("web turn resume failed thread=%s", marker.thread_id)
                    reason = "error"
                if reason == "resumed":
                    resumed.append(marker.thread_id)
            logger.info(
                "web turn resume: thread=%s agent=%s user=%s seen %ss ago -> %s",
                marker.thread_id,
                marker.agent_id,
                marker.user_id,
                int(self._clock()) - marker.seen_at,
                reason,
            )
        # Whatever is left belongs to no running process: skipped, stale or already resumed.
        await asyncio.to_thread(self._repo.delete_other_boots, boot_id)
        return resumed

    async def _resume_one(self, marker: WebTurnMarker) -> str:
        gateway = self._gateway
        tid = marker.thread_id
        # Before any await: a user turn on the thread from here on cancels this resume.
        user_turns = self.tracker.user_turns(tid)
        row = gateway.thread_registry.get_thread(tid)
        if row is None or row.agent_id != marker.agent_id or row.user_id != marker.user_id:
            return "thread_gone"
        if gateway.ws_hub.is_turn_active(tid):
            return "thread_busy"
        user = self._user_repo.get(marker.user_id)
        if user is None or bool(getattr(user, "disabled", False)):
            return "user_gone"
        try:
            self._agent_manager.get_agent(marker.agent_id)
            await self._agent_manager.assert_user_can_invoke(marker.agent_id, marker.user_id)
        except Exception as exc:
            return f"agent_unavailable ({exc})"
        channel_manager = gateway.channel_manager
        if channel_manager is None:
            return "gateway_not_ready"
        if not await asyncio.to_thread(self._repo.claim, marker):
            return "already_claimed"

        meta = dict(marker.metadata)
        request = meta.pop(RESUME_REQUEST_KEY, None)
        mcp_servers = meta.get("mcp_servers")
        if isinstance(mcp_servers, list) and mcp_servers:
            failed = await self._agent_manager.prepare_chat_mcp(
                marker.agent_id, [str(n) for n in mcp_servers], connector_user_id=marker.user_id
            )
            if failed:
                logger.warning(
                    "web turn resume: MCP servers not loaded thread=%s servers=%s", tid, failed
                )
        locale = resolve_user_locale(
            user_repo=self._user_repo,
            user_id=marker.user_id,
            channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
            metadata=meta,
        )
        session_key = str(meta.get("session_key") or "") or ThreadRegistry.dashboard_key(
            agent_id=marker.agent_id, user_id=marker.user_id
        )
        meta.update(
            {
                # No socket sent this turn; whoever has the thread open still gets the stream.
                "ws_connection_id": f"auto-resume-{uuid.uuid4().hex}",
                "thread_id": tid,
                "session_key": session_key,
                # The user's current role, not the one saved with the interrupted turn.
                "user_is_admin": str(getattr(user, "role", "")) == "admin",
                AUTO_RESUME_META_KEY: True,
                AUTO_RESUME_USER_TURNS_KEY: user_turns,
            }
        )
        inbound = InboundMessage(
            channel_id=WS_CHANNEL_ID,
            channel_type=ThreadRegistry.CHANNEL_DASHBOARD,
            tenant_id=marker.agent_id,
            channel_subject=ChannelSubject(subject_id=str(marker.user_id)),
            channel_session_id=session_key,
            content=[TextContent(text=_resume_prompt(locale, request))],
            metadata=meta,
        )
        channel_manager.enqueue(WS_CHANNEL_ID, inbound)
        return "resumed"


def _resume_prompt(locale: Locale, request: object) -> str:
    prompt = tr("threads.auto_resume_prompt", locale)
    if isinstance(request, str) and request.strip():
        prompt += "\n\n" + tr("threads.auto_resume_request", locale, request=request.strip())
    return prompt


__all__ = [
    "AUTO_RESUME_META_KEY",
    "AUTO_RESUME_USER_TURNS_KEY",
    "RESUME_REQUEST_KEY",
    "ResumeDecision",
    "WebTurnResume",
    "WebTurnTracker",
    "plan_resumes",
    "saved_turn_metadata",
    "turn_request_text",
]
