"""A peer that stops answering keepalive pings must not leave a traceback per ping."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import logging
import socket

import pytest
import uvicorn
from websockets.asyncio.client import connect

from octop.infra.utils.ws_keepalive import KeepaliveWebSocketProtocol


async def _idle_ws_app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            else:
                await send({"type": "lifespan.shutdown.complete"})
                return
    await receive()
    await send({"type": "websocket.accept"})
    while (await receive())["type"] != "websocket.disconnect":
        pass


async def _silent_peer_then_drop(ws_protocol) -> list[logging.LogRecord]:
    """Same keepalive settings as ``octop run``: pings every interval, no pong timeout."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(
        _idle_ws_app,
        ws=ws_protocol,
        ws_ping_interval=0.1,
        ws_ping_timeout=None,
        log_level="error",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve(sockets=[sock]))
    records: list[logging.LogRecord] = []
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    asyncio_logger = logging.getLogger("asyncio")
    asyncio_logger.addHandler(handler)
    client = None
    try:
        async with asyncio.timeout(10):
            while not server.started:
                assert not task.done(), "uvicorn exited during startup"
                await asyncio.sleep(0.02)
        client = await connect(f"ws://127.0.0.1:{port}/", ping_interval=None)
        client.transport.pause_reading()  # stop answering pings, like a sleeping laptop
        await asyncio.sleep(0.5)
        client.transport.abort()
        await asyncio.sleep(0.3)
        gc.collect()
        await asyncio.sleep(0.05)
    finally:
        if client is not None:
            client.transport.abort()
        server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, 10)
        sock.close()
        gc.collect()
        await asyncio.sleep(0)
        asyncio_logger.removeHandler(handler)
    return [r for r in records if "never retrieved" in r.getMessage()]


@pytest.mark.asyncio
async def test_stock_protocol_logs_each_lost_ping():
    """Guards the test itself: the legacy protocol does report the lost pings."""
    assert await _silent_peer_then_drop("websockets")


@pytest.mark.asyncio
async def test_keepalive_protocol_drops_lost_ping_tracebacks():
    assert await _silent_peer_then_drop(KeepaliveWebSocketProtocol) == []
