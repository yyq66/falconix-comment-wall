import asyncio
import json
import math
import time
from urllib.parse import urlparse

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .auth import COOKIE, authenticated_user, public_user, token_digest
from .comments import board_snapshot
from .database import Comment

router = APIRouter()


class Hub:
    """Single-process connection registry. Durable state always comes from SQL."""

    def __init__(self):
        self.connections = {}
        self.previews = {}
        self.preview_times = {}

    def active_previews(self):
        now = time.monotonic()
        self.previews = {id: item for id, item in self.previews.items() if now - item['seen'] < 3}
        return [item['message'] for item in self.previews.values()]

    def prune_previews(self, board):
        versions = {note['id']: note['position_version'] for note in board['comments']}
        self.previews = {id: item for id, item in self.previews.items() if versions.get(id) == item['message']['position_version']}

    async def preview(self, socket, user, data):
        if not isinstance(data, dict):
            return
        id, drag_id = data.get('id'), data.get('drag_id')
        if not isinstance(id, str) or len(id) > 40 or not isinstance(drag_id, str) or not 1 <= len(drag_id) <= 40:
            return
        current = self.previews.get(id)
        if data.get('type') == 'move_cancel':
            if current and current['socket'] is socket and current['message']['drag_id'] == drag_id:
                self.previews.pop(id, None)
                await self.broadcast({'type': 'move_cancel', 'id': id, 'drag_id': drag_id})
            return
        if data.get('type') != 'move_preview':
            return
        now = time.monotonic()
        if now - self.preview_times.get(socket, 0) < .04:
            return
        self.preview_times[socket] = now
        x, y, version = data.get('x'), data.get('y'), data.get('position_version')
        if any(type(value) not in (int, float) or not math.isfinite(value) for value in (x, y)) or not (0 <= x <= 5000 and 80 <= y <= 5000) or type(version) is not int:
            return
        if current and now - current['seen'] < 3 and current['socket'] is not socket:
            return
        with socket.app.state.db() as db:
            note = db.get(Comment, id)
            if not note or note.user_id != user.id or note.position_version != version:
                return
        message = {'type': 'move_preview', 'id': id, 'drag_id': drag_id, 'x': x, 'y': y, 'position_version': version}
        self.previews[id] = {'socket': socket, 'seen': now, 'message': message}
        await self.broadcast(message)

    async def clear_socket_previews(self, socket):
        self.preview_times.pop(socket, None)
        for id, item in list(self.previews.items()):
            if item['socket'] is socket:
                self.previews.pop(id, None)
                await self.broadcast({'type': 'move_cancel', 'id': id, 'drag_id': item['message']['drag_id']})

    def members(self):
        by_user = {item[0].id: public_user(item[0]) for item in self.connections.values()}
        return sorted(by_user.values(), key=lambda u: u["id"])

    async def broadcast(self, message):
        sockets = list(self.connections)
        if not sockets:
            return
        results = await asyncio.gather(*[
            asyncio.wait_for(socket.send_json(message), timeout=3) for socket in sockets
        ], return_exceptions=True)
        removed = False
        for socket, result in zip(sockets, results):
            if isinstance(result, BaseException):
                self.connections.pop(socket, None)
                removed = True
        if removed:
            await self.presence()

    async def presence(self):
        await self.broadcast({"type": "presence", "members": self.members()})

    async def revoke(self, digest):
        sockets = [socket for socket, (_, session) in list(self.connections.items()) if session == digest]
        for socket in sockets:
            self.connections.pop(socket, None)
            await self.clear_socket_previews(socket)
            try:
                await socket.close(code=1008)
            except (RuntimeError, WebSocketDisconnect):
                pass
        await self.presence()


@router.websocket("/api/ws")
async def wall_socket(socket: WebSocket):
    token = socket.cookies.get(COOKIE)
    user = authenticated_user(socket.app, token)
    origin = socket.headers.get("origin")
    if not user or (origin and urlparse(origin).netloc != socket.headers.get("host")):
        await socket.close(code=1008)
        return
    hub = socket.app.state.hub
    await socket.accept()
    try:
        # Registration and snapshot use the same lock as mutations, preventing join-time event gaps.
        async with socket.app.state.mutation_lock:
            hub.connections[socket] = (user, token_digest(token))
            await socket.send_json({"type": "board", "board": board_snapshot(socket.app)})
            for preview in hub.active_previews():
                await socket.send_json(preview)
            await hub.presence()
        while True:
            text = await asyncio.wait_for(socket.receive_text(), timeout=50)
            if len(text) > 256:
                await socket.close(code=1009)
                break
            if not authenticated_user(socket.app, token):
                await socket.close(code=1008)
                break
            if text == "ping":
                await socket.send_json({"type": "pong"})
            else:
                try:
                    data = json.loads(text)
                except ValueError:
                    continue
                async with socket.app.state.mutation_lock:
                    await hub.preview(socket, user, data)
    except (WebSocketDisconnect, asyncio.TimeoutError, RuntimeError):
        pass
    finally:
        hub.connections.pop(socket, None)
        async with socket.app.state.mutation_lock:
            await hub.clear_socket_previews(socket)
        await hub.presence()
