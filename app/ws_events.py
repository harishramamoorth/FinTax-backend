from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger("fintax.ws")

_clients: set[WebSocket] = set()
_loop: asyncio.AbstractEventLoop | None = None


def set_event_loop(loop: asyncio.AbstractEventLoop) -> None:
    global _loop
    _loop = loop


def register_client(ws: WebSocket) -> None:
    _clients.add(ws)


def unregister_client(ws: WebSocket) -> None:
    _clients.discard(ws)


async def _broadcast_text(message: str) -> None:
    stale: list[WebSocket] = []
    for ws in list(_clients):
        try:
            await ws.send_text(message)
        except Exception:
            stale.append(ws)
    for ws in stale:
        _clients.discard(ws)


def publish_event(
    event_type: str,
    *,
    client_folder: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    """Thread-safe broadcast of a live update event to all connected WebSocket clients."""
    if not _clients or _loop is None or _loop.is_closed():
        return
    payload: dict[str, Any] = {"type": event_type}
    if client_folder:
        payload["client_folder"] = client_folder
    if extra:
        payload.update(extra)
    msg = json.dumps(payload)
    try:
        asyncio.run_coroutine_threadsafe(_broadcast_text(msg), _loop)
    except Exception as exc:
        logger.debug("WebSocket broadcast skipped: %s", exc)
