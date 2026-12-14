from fastapi import WebSocket
from typing import Dict
import asyncio, json

# Per-client outbox: one slow/half-dead client (e.g. a phone on flaky Wi-Fi)
# only backs up its own queue and never delays the others.
SEND_TIMEOUT_S = 5.0
MAX_QUEUED = 256

class ConnectionManager:
    def __init__(self):
        self.active: Dict[WebSocket, asyncio.Queue] = {}
        self._senders: Dict[WebSocket, asyncio.Task] = {}
        # Per-connection facts used to filter broadcasts (role, customer machine).
        self.meta: Dict[WebSocket, dict] = {}
        self._lock = asyncio.Lock()

    async def connect(self, ws: WebSocket, meta: dict | None = None):
        """Accept and start buffering broadcasts; nothing is sent until activate()."""
        await ws.accept()
        queue = asyncio.Queue(maxsize=MAX_QUEUED)
        async with self._lock:
            self.active[ws] = queue
            self.meta[ws] = dict(meta) if meta else {"internal": True}

    async def activate(self, ws: WebSocket):
        """Start delivery once the client has its init snapshot.

        Updates that arrived while init was being built stay queued and are
        delivered after it, in order.
        """
        async with self._lock:
            queue = self.active.get(ws)
            if queue is not None and ws not in self._senders:
                self._senders[ws] = asyncio.create_task(self._sender(ws, queue))

    async def disconnect(self, ws: WebSocket):
        async with self._lock:
            self.active.pop(ws, None)
            self.meta.pop(ws, None)
            task = self._senders.pop(ws, None)
        if task and task is not asyncio.current_task():
            task.cancel()

    async def _sender(self, ws: WebSocket, queue: asyncio.Queue):
        # Sends in FIFO order, so per-client message ordering is preserved.
        try:
            while True:
                message = await queue.get()
                await asyncio.wait_for(ws.send_text(message), SEND_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._drop(ws)

    async def _drop(self, ws: WebSocket):
        await self.disconnect(ws)
        try:
            await asyncio.wait_for(ws.close(), SEND_TIMEOUT_S)
        except Exception:
            pass

    def customer_devices(self) -> set:
        """Machines that at least one customer connection is watching."""
        return {m["customer_device"] for m in list(self.meta.values()) if m.get("customer_device")}

    def company_connections(self) -> list[tuple[WebSocket, dict]]:
        """Customer connections on the live machine dashboard."""
        return [(ws, m) for ws, m in list(self.meta.items()) if "machine_devices" in m]

    async def broadcast(self, data: dict, predicate=None):
        """Queue *data* for every connection (or those whose meta matches *predicate*)."""
        message = json.dumps(data)
        async with self._lock:
            targets = [
                (ws, queue) for ws, queue in self.active.items()
                if predicate is None or predicate(self.meta.get(ws, {}))
            ]

        for ws, queue in targets:
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                # Client has fallen too far behind; drop it rather than
                # buffer without bound. It will reconnect and get a fresh init.
                asyncio.create_task(self._drop(ws))

manager = ConnectionManager()
