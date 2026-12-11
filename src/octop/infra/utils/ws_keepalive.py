"""uvicorn websocket protocol whose unawaited keepalive pings fail quietly."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable

from uvicorn.protocols.websockets.websockets_impl import WebSocketProtocol
from websockets.typing import Data


def _mark_retrieved(future: asyncio.Future[float]) -> None:
    if not future.cancelled():
        future.exception()


class KeepaliveWebSocketProtocol(WebSocketProtocol):
    """uvicorn's legacy websockets protocol, minus one traceback per lost ping.

    ``ping()`` returns ``asyncio.shield(pong_waiter)``. With
    ``ws_ping_timeout=None`` nobody awaits that outer future, so when a peer
    stops answering (a laptop sleeps behind the tunnel) and the link later
    drops, each ping sent meanwhile ends with ``ConnectionClosed`` and asyncio
    logs "Future exception was never retrieved" for it. Reading the exception
    in a done callback marks it retrieved; anyone who awaits the ping still
    gets the exception.
    """

    async def ping(self, data: Data | None = None) -> Awaitable[float]:
        pong: Awaitable[float] = await super().ping(data)
        if isinstance(pong, asyncio.Future):
            pong.add_done_callback(_mark_retrieved)
        return pong
