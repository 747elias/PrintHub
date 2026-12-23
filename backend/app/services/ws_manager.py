"""Authenticated WebSocket manager for real-time PrintHub updates."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger("printhub.ws")


@dataclass
class WSClient:
    websocket: WebSocket
    user_id: int
    is_admin: bool


class WebSocketManager:
    def __init__(self) -> None:
        self._clients: list[WSClient] = []
        self._lock = asyncio.Lock()

    async def connect(self, websocket: WebSocket, user_id: int, is_admin: bool) -> WSClient:
        await websocket.accept()
        client = WSClient(websocket=websocket, user_id=user_id, is_admin=is_admin)
        async with self._lock:
            self._clients.append(client)
        return client

    async def disconnect(self, client: WSClient) -> None:
        async with self._lock:
            if client in self._clients:
                self._clients.remove(client)

    async def broadcast(self, event: str, payload: dict[str, Any], *, admin_only: bool = False) -> None:
        message = json.dumps({"event": event, "data": payload}, default=str)
        async with self._lock:
            targets = [c for c in self._clients if (not admin_only or c.is_admin)]

        stale: list[WSClient] = []
        for client in targets:
            try:
                await client.websocket.send_text(message)
            except Exception:
                stale.append(client)

        if stale:
            async with self._lock:
                for client in stale:
                    if client in self._clients:
                        self._clients.remove(client)

    @property
    def connection_count(self) -> int:
        return len(self._clients)


ws_manager = WebSocketManager()
