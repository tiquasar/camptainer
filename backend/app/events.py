"""WebSocket live-event hub.

A background task broadcasts a full snapshot of containers + networks every
few seconds. Mutations also trigger an immediate broadcast when possible.

The event loop and connection manager are reset whenever ``set_loop`` is
called with a loop that isn't the current one — this makes the hub safe
under uvicorn's ``--reload`` worker, where the previous loop object
becomes invalid.
"""
import asyncio
import json
import logging
from datetime import datetime
from typing import Set

from fastapi import APIRouter
from . import docker_client

log = logging.getLogger("camptainer.events")

router = APIRouter(prefix="/events", tags=["events"])

_manager = None
_loop = None


class ConnectionManager:
    def __init__(self):
        self.active: Set = set()

    async def connect(self, ws):
        await ws.accept()
        self.active.add(ws)

    def disconnect(self, ws):
        self.active.discard(ws)

    async def broadcast(self, message: str):
        clients = list(self.active)
        if not clients:
            return
        # Send to every client concurrently: one slow/dead socket must not
        # hold up the snapshot for everyone else.
        results = await asyncio.gather(
            *(ws.send_text(message) for ws in clients),
            return_exceptions=True,
        )
        for ws, result in zip(clients, results):
            if isinstance(result, BaseException):
                self.active.discard(ws)


def get_manager() -> ConnectionManager:
    global _manager
    if _manager is None:
        _manager = ConnectionManager()
    return _manager


@router.get("/health")
def health_events():
    """Liveness probe for the events WebSocket hub; reports active connections."""
    try:
        mgr = get_manager()
        status = docker_client.docker_status()
        return {
            "status": "ok",
            "docker_ok": status.get("ok", False),
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "clients": len(mgr.active),
        }
    except Exception as exc:
        return {"status": "ok", "docker_ok": False, "error": str(exc)}


async def snapshot_loop(interval: float = 3.0):
    """Periodically push the latest Docker state to all connected clients.

    Skip the snapshot entirely when nobody is listening: polling the daemon
    every few seconds with an empty subscriber set is pure overhead. New
    clients still get an immediate snapshot from the WebSocket handler.
    """
    while True:
        # Re-read the manager each tick: set_loop() replaces it when the
        # event loop changes, and a captured one would hold dead sockets.
        mgr = get_manager()
        log.info("snapshot_loop: %d active websocket(s)", len(mgr.active))
        if mgr.active:
            try:
                data = docker_client.snapshot()
                await mgr.broadcast(json.dumps({"type": "snapshot", "data": data}))
            except Exception:
                # Docker may be down; keep the loop alive regardless.
                pass
        await asyncio.sleep(interval)


def broadcast_change():
    """Best-effort immediate push after a mutation (call from sync routes).

    With no subscribers there is nothing to push, so avoid the synchronous
    Docker snapshot that would otherwise run on every mutation request.
    """
    loop = _loop
    if loop is None or loop.is_closed():
        return
    mgr = get_manager()
    log.info("broadcast_change: %d active websocket(s)", len(mgr.active))
    if not mgr.active:
        return
    try:
        data = docker_client.snapshot()
        msg = json.dumps({"type": "snapshot", "data": data})
        asyncio.run_coroutine_threadsafe(mgr.broadcast(msg), loop)
    except Exception:
        pass


def set_loop(loop):
    """Bind the hub to ``loop``. If the loop changed, drop the old manager
    (its WebSockets are dead anyway)."""
    global _loop, _manager
    if _loop is loop:
        return
    _loop = loop
    _manager = None  # force a fresh manager on next get_manager()
