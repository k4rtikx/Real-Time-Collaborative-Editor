"""
DocumentConsumer – AsyncWebsocketConsumer for real-time collaborative editing.

Protocol: y-websocket binary protocol.
Message type byte (first byte of every message):
    0  = Sync Step 1  (client sends its state vector; server responds with missing updates)
    1  = Sync Step 2  (server sends updates the client is missing)
    2  = Yjs Update   (a document delta – Editor-only)
    3  = Awareness    (cursor/selection metadata – all roles)

Authentication:
    Handled by AuthMiddlewareStack before connect().
    scope["user"] is a resolved Django User or AnonymousUser.

Authorization:
    Checked in connect() before accept().
    WebSocket close codes:
        4001 – Unauthenticated
        4003 – Unauthorized (no permission, or Viewer sending edit)
        4004 – Document not found
        4008 – Payload too large
        4029 – Rate limit exceeded

Persistence:
    Yjs state is flushed to PostgreSQL every FLUSH_INTERVAL seconds
    or immediately when the last client disconnects from a document.

CRDT:
    Uses pycrdt (server-side Yjs) to properly merge updates.
    State is kept in _ydocs as encoded bytes (Y.Doc.get_state()).
    Incoming updates are applied with Y.Doc.apply_update() so the
    server always holds a valid merged CRDT state.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Optional

from asgiref.sync import sync_to_async
from channels.generic.websocket import AsyncWebsocketConsumer

from apps.collaboration import persistence as persistence_module
from apps.collaboration.presence import PresenceManager

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
MSG_SYNC_STEP1 = 0
MSG_SYNC_STEP2 = 1
MSG_UPDATE = 2
MSG_AWARENESS = 3

MAX_PAYLOAD_BYTES = 1_048_576  # 1 MB
FLUSH_INTERVAL = 30  # seconds between debounced DB flushes
AUTO_SNAPSHOT_EVERY = 100  # Yjs updates between auto-snapshots
WS_RATE_CAPACITY = 60.0  # token-bucket capacity per connection
WS_RATE_REFILL = 20.0  # tokens/second refill rate
HEARTBEAT_INTERVAL = 20  # seconds between presence heartbeats
PERMISSION_RECHECK = 60  # seconds between permission re-validation

YDOC_REDIS_KEY = "collabedit:ydoc:{doc_id}"
YDOC_TTL = 86400  # 24 hours

# ---------------------------------------------------------------------------
# Module-level shared state (per ASGI worker process)
# ---------------------------------------------------------------------------
# In a multi-worker deployment the encoded state is loaded from Redis/DB on
# each worker's first connection so workers stay consistent via Redis.
_ydocs: dict[int, bytes] = {}
_flush_tasks: dict[int, asyncio.Task] = {}
_doc_locks: dict[int, asyncio.Lock] = {}


def _get_doc_lock(doc_id: int) -> asyncio.Lock:
    # No await between get and set, so this is safe on one event loop.
    lock = _doc_locks.get(doc_id)
    if lock is None:
        lock = _doc_locks[doc_id] = asyncio.Lock()
    return lock


class _NoopRateLimiter:
    """Drop-in rate-limiter replacement that always permits (used when RATE_LIMIT_ENABLED=False)."""

    def is_allowed(self, key: str):  # noqa: ARG002
        return True, 0.0


def _get_redis():
    """Return an async Redis client (lazy, so settings load first)."""
    import redis.asyncio as aioredis

    redis_url = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379")
    return aioredis.Redis.from_url(redis_url, decode_responses=False)


# ---------------------------------------------------------------------------
# pycrdt helpers
# ---------------------------------------------------------------------------
def _apply_update_to_state(current_state: bytes, update: bytes) -> bytes:
    """
    Apply a Yjs binary update to an existing encoded state and return the
    new full encoded state.  Uses pycrdt (server-side Yjs CRDT library).
    get_update() with no args returns the full state of the Doc.
    """
    import pycrdt

    doc = pycrdt.Doc()
    if current_state:
        doc.apply_update(current_state)
    doc.apply_update(update)
    return bytes(doc.get_update())  # full merged state


def _diff_state(current_state: bytes, client_sv: bytes) -> bytes:
    """
    Given the client's state vector (get_state() result), return only the
    updates the client is missing (differential sync – Sync Step 2 payload).
    get_update(state_vector) returns the diff the client is missing.
    """
    import pycrdt

    doc = pycrdt.Doc()
    if current_state:
        doc.apply_update(current_state)
    try:
        # client_sv is a state vector (bytes from Y.encodeStateVector on the client)
        return bytes(doc.get_update(client_sv))
    except Exception:
        # Unreadable state vector — send full state
        return bytes(doc.get_update())


def _state_vector(current_state: bytes) -> bytes:
    """Return the Yjs state vector for current_state (used for bidirectional sync)."""
    import pycrdt

    doc = pycrdt.Doc()
    if current_state:
        doc.apply_update(current_state)
    return bytes(doc.get_state())


# ---------------------------------------------------------------------------
# Consumer
# ---------------------------------------------------------------------------
class DocumentConsumer(AsyncWebsocketConsumer):
    """
    Real-time collaborative document WebSocket consumer.
    One instance per WebSocket connection; multiple per document.
    """

    # ------------------------------------------------------------------
    # Connect
    # ------------------------------------------------------------------
    async def connect(self):
        # 1. Authentication
        user = self.scope.get("user")
        if not user or not user.is_authenticated:
            logger.warning("WS connect rejected: unauthenticated")
            await self.accept()
            await self.close(code=4001)
            return

        # 2. Extract document UUID
        self.doc_uuid: str = self.scope["url_route"]["kwargs"]["doc_uuid"]

        # 3. Load document
        self.document = await self._load_document(self.doc_uuid)
        if self.document is None:
            logger.warning(
                "WS connect rejected: document not found",
                extra={"doc_uuid": self.doc_uuid},
            )
            await self.accept()
            await self.close(code=4004)
            return

        # 4. Permission check
        self.role = await sync_to_async(self._get_role)(user, self.document)
        if self.role is None:
            logger.warning(
                "WS connect rejected: no permission",
                extra={"doc_uuid": self.doc_uuid, "user_id": user.id},
            )
            await self.accept()
            await self.close(code=4003)
            return

        # 5. Accept
        await self.accept()

        self.user = user
        self.doc_id: int = self.document.id
        self.conn_id: str = str(uuid.uuid4())
        self.room_name: str = str(self.doc_uuid)
        self._update_count = 0
        self._redis = _get_redis()
        self._presence = PresenceManager(self._redis)
        self._last_perm_check = time.monotonic()

        # 6. Join channel group
        await self.channel_layer.group_add(self.room_name, self.channel_name)

        # 7. Register presence
        await self._presence.add_connection(self.doc_id, self.conn_id, user)
        await self._broadcast_presence()

        # 8. Load Yjs state.
        # IMPORTANT: Do NOT overwrite an already-populated in-memory state.
        # If another connection on this process already has the latest merged
        # state in _ydocs, using it is correct and avoids resetting everyone's
        # CRDT to a stale Redis/DB snapshot taken before the last flush.
        async with _get_doc_lock(self.doc_id):
            if not _ydocs.get(self.doc_id):
                _ydocs[self.doc_id] = await self._load_ydoc_state()
            encoded_state = _ydocs[self.doc_id]

        # 9. Send the full current state to the new client so it can catch up.
        # Always send MSG_SYNC_STEP2 on connect so the client knows the server
        # is ready; the client guards against zero-length data before applying.
        # The client will ALSO send MSG_SYNC1 (its state vector) in onopen and
        # we respond with the incremental diff — sending the full state here is
        # a belt-and-braces initial sync for clients that join late.
        sync_msg = bytes([MSG_SYNC_STEP2]) + (encoded_state or b"")
        await self.send(bytes_data=sync_msg)

        # 10. Rate limiter (per-user key, not per-connection, to prevent bypass)
        # Respects RATE_LIMIT_ENABLED so tests that set it False skip Redis calls.
        from django.conf import settings

        if getattr(settings, "RATE_LIMIT_ENABLED", True):
            from core.rate_limiting import TokenBucket, get_redis_client

            self._ws_limiter = TokenBucket(
                get_redis_client(),
                capacity=WS_RATE_CAPACITY,
                refill_rate=WS_RATE_REFILL,
                key_prefix="ws_user",
            )
        else:
            # No-op limiter: always permit, no Redis connection needed
            self._ws_limiter = _NoopRateLimiter()
        self._rate_key = f"uid:{user.id}:doc:{self.doc_id}"

        # 11. Start heartbeat task
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())

        logger.info(
            "WS connected",
            extra={
                "doc_uuid": self.doc_uuid,
                "user_id": user.id,
                "role": self.role,
                "conn_id": self.conn_id,
            },
        )

    # ------------------------------------------------------------------
    # Receive
    # ------------------------------------------------------------------
    async def receive(self, text_data=None, bytes_data=None):
        if bytes_data is not None:
            await self.receive_bytes(bytes_data)
        elif text_data is not None:
            logger.debug(
                "WS: unexpected text frame ignored", extra={"conn_id": self.conn_id}
            )

    async def receive_bytes(self, data: bytes):
        # Payload size guard
        if len(data) > MAX_PAYLOAD_BYTES:
            logger.warning(
                "WS: payload too large — closing",
                extra={"conn_id": self.conn_id, "size": len(data)},
            )
            await self.close(code=4008)
            return

        # Rate limit — keyed per user+document to prevent multi-tab bypass
        allowed, retry_after = self._ws_limiter.is_allowed(self._rate_key)
        if not allowed:
            logger.warning(
                "WS: rate limit exceeded — closing",
                extra={"conn_id": self.conn_id, "retry_after": retry_after},
            )
            await self.close(code=4029)
            return

        if not data:
            return

        msg_type = data[0]
        payload = data[1:]

        if msg_type == MSG_SYNC_STEP1:
            await self._handle_sync_step1(payload)
        elif msg_type == MSG_SYNC_STEP2:
            # Client answering our SYNC1 with what we were missing.
            if self.role != "viewer":  # viewers are read-only: ignore, don't kick
                await self._handle_update(payload)
        elif msg_type == MSG_UPDATE:
            await self._handle_update(payload)
        elif msg_type == MSG_AWARENESS:
            await self._handle_awareness(payload)
        else:
            logger.debug(
                "WS: unknown message type ignored",
                extra={"conn_id": self.conn_id, "msg_type": msg_type},
            )

    # ------------------------------------------------------------------
    # Protocol handlers
    # ------------------------------------------------------------------
    async def _handle_sync_step1(self, client_sv: bytes):
        """
        Client sent its state vector.
        1. Respond with only the updates the client is missing (SYNC2 diff).
        2. Ask the client for what the server is missing (send our SYNC1).
        Only send MSG_SYNC2 if the diff is non-trivial (> 2 bytes) to avoid
        sending the client an empty/no-op update that some Yjs versions reject.
        """
        async with _get_doc_lock(self.doc_id):
            current = _ydocs.get(self.doc_id, b"")
        loop = asyncio.get_running_loop()
        try:
            diff = await loop.run_in_executor(None, _diff_state, current, client_sv)
        except Exception as exc:
            logger.warning(
                "WS: state diff failed, sending full state",
                extra={"doc_id": self.doc_id, "error": str(exc)},
            )
            diff = current
        # Only send if there is meaningful content (pycrdt empty state = 2 bytes)
        if diff and len(diff) > 2:
            await self.send(bytes_data=bytes([MSG_SYNC_STEP2]) + diff)

        # Reverse direction: ask the client for what the server is missing.
        try:
            sv = await loop.run_in_executor(None, _state_vector, current)
        except Exception:
            sv = b""
        await self.send(bytes_data=bytes([MSG_SYNC_STEP1]) + sv)

    async def _handle_update(self, update: bytes):
        """
        Apply a Yjs update from an Editor, merge into server CRDT state,
        broadcast to peers, cache in Redis, schedule DB flush.
        """
        if self.role == "viewer":
            logger.warning(
                "WS: viewer attempted update — closing",
                extra={"conn_id": self.conn_id, "user_id": self.user.id},
            )
            await self.close(code=4003)
            return

        # Periodically re-validate permissions (revocation detection)
        now = time.monotonic()
        if now - self._last_perm_check > PERMISSION_RECHECK:
            self._last_perm_check = now
            new_role = await sync_to_async(self._get_role)(self.user, self.document)
            if new_role is None:
                logger.info(
                    "WS: permission revoked — closing",
                    extra={"conn_id": self.conn_id, "user_id": self.user.id},
                )
                await self.close(code=4003)
                return
            self.role = new_role

        # ── REAL CRDT MERGE (pycrdt) ───────────────────────────────────────
        async with _get_doc_lock(self.doc_id):
            current = _ydocs.get(self.doc_id, b"")
            try:
                new_state = await asyncio.get_running_loop().run_in_executor(
                    None, _apply_update_to_state, current, update
                )
            except Exception as exc:
                logger.error(
                    "WS: CRDT merge failed — dropping update",
                    extra={"doc_id": self.doc_id, "error": str(exc)},
                    exc_info=True,
                )
                return
            _ydocs[self.doc_id] = new_state
            try:
                await self._redis.set(
                    YDOC_REDIS_KEY.format(doc_id=self.doc_id), new_state, ex=YDOC_TTL
                )
            except Exception as e:
                logger.warning(
                    "WS: Redis cache update failed",
                    extra={"doc_id": self.doc_id, "error": str(e)},
                )
        # ──────────────────────────────────────────────────────────────────

        # Broadcast raw update to peers (they apply it on their own Y.Doc).
        # Encode bytes as a list of ints so the payload is JSON-safe regardless
        # of which channel-layer serialiser (msgpack or JSON) is active.
        await self.channel_layer.group_send(
            self.room_name,
            {"type": "ydoc_update", "update": list(update), "sender": self.conn_id},
        )

        # Debounced flush
        await self._schedule_flush()

        # Auto-snapshot
        self._update_count += 1
        if self._update_count % AUTO_SNAPSHOT_EVERY == 0:
            asyncio.create_task(self._create_auto_snapshot())

    async def _handle_awareness(self, payload: bytes):
        """Forward awareness message (cursors/selections) to peers."""
        await self.channel_layer.group_send(
            self.room_name,
            {
                "type": "awareness_update",
                "payload": list(payload),
                "sender": self.conn_id,
            },
        )

    # ------------------------------------------------------------------
    # Channel-layer event receivers
    # ------------------------------------------------------------------
    async def ydoc_update(self, event):
        """Relay a Yjs update to this connection (from another peer)."""
        if event["sender"] == self.conn_id:
            return  # don't echo back to sender
        # update is stored as a list of ints (JSON-safe); convert back to bytes
        update_bytes = bytes(event["update"])
        msg = bytes([MSG_UPDATE]) + update_bytes
        await self.send(bytes_data=msg)

    async def awareness_update(self, event):
        """Relay awareness to this connection."""
        if event["sender"] == self.conn_id:
            return
        payload_bytes = bytes(event["payload"])
        msg = bytes([MSG_AWARENESS]) + payload_bytes
        await self.send(bytes_data=msg)

    async def presence_update(self, event):
        """Push updated presence list as a JSON text frame."""
        await self.send(
            text_data=json.dumps(
                {
                    "type": "presence",
                    "users": event["users"],
                }
            )
        )

    async def permission_revoked(self, event):
        """Server-initiated permission revocation for this connection."""
        await self.close(code=4003)

    # ------------------------------------------------------------------
    # Disconnect
    # ------------------------------------------------------------------
    async def disconnect(self, close_code: int):
        if not hasattr(self, "doc_id"):
            return

        # Stop heartbeat
        if hasattr(self, "_heartbeat_task") and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()

        # Remove from presence; get remaining count
        remaining = await self._presence.remove_connection(self.doc_id, self.conn_id)

        # Only cancel the flush task if no connections remain
        if remaining == 0:
            task = _flush_tasks.pop(self.doc_id, None)
            if task and not task.done():
                task.cancel()
            async with _get_doc_lock(self.doc_id):
                encoded_state = _ydocs.pop(self.doc_id, b"")
            _doc_locks.pop(self.doc_id, None)
            if encoded_state:
                await persistence_module.flush_to_db(
                    self.doc_id, encoded_state, redis_client=self._redis
                )
        else:
            # Other connections remain — keep flush task running
            pass

        await self._broadcast_presence()
        await self.channel_layer.group_discard(self.room_name, self.channel_name)

        logger.info(
            "WS disconnected",
            extra={
                "doc_uuid": self.doc_uuid,
                "user_id": getattr(self.user, "id", None),
                "conn_id": self.conn_id,
                "close_code": close_code,
                "remaining_connections": remaining,
            },
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    async def _schedule_flush(self):
        """Reset (or start) the debounced flush timer."""
        existing = _flush_tasks.get(self.doc_id)
        if existing and not existing.done():
            existing.cancel()
        _flush_tasks[self.doc_id] = asyncio.create_task(self._flush_after_delay())

    async def _flush_after_delay(self):
        """Wait FLUSH_INTERVAL seconds then flush merged state to PostgreSQL."""
        await asyncio.sleep(FLUSH_INTERVAL)
        encoded_state = _ydocs.get(self.doc_id, b"")
        if encoded_state:
            await persistence_module.flush_to_db(
                self.doc_id, encoded_state, redis_client=self._redis
            )

    async def _broadcast_presence(self):
        """Broadcast current presence list to all connections in the room."""
        users = await self._presence.get_active_users(self.doc_id)
        await self.channel_layer.group_send(
            self.room_name,
            {"type": "presence_update", "users": users},
        )

    async def _heartbeat_loop(self):
        """Refresh presence TTL and clean stale entries periodically."""
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
                await self._presence.refresh_connection(self.doc_id, self.conn_id)
                await self._presence.cleanup_stale(self.doc_id)
        except asyncio.CancelledError:
            pass

    async def _load_ydoc_state(self) -> bytes:
        """
        Load Yjs document state.
        Fast path: Redis cache.
        Slow path: PostgreSQL.
        """
        redis_key = YDOC_REDIS_KEY.format(doc_id=self.doc_id)
        try:
            cached = await self._redis.get(redis_key)
            if cached:
                logger.debug("ydoc: Redis cache hit", extra={"doc_id": self.doc_id})
                return cached
        except Exception as e:
            logger.warning("ydoc: Redis get failed", extra={"error": str(e)})

        state = await persistence_module.load_from_db(self.doc_id)
        if state:
            try:
                await self._redis.set(redis_key, state, ex=YDOC_TTL)
            except Exception:
                pass
        return state or b""

    async def _create_auto_snapshot(self):
        """Create an automatic revision snapshot (non-blocking)."""
        try:
            from apps.documents.models import Document
            from apps.documents.services import create_revision

            document = await sync_to_async(Document.objects.get)(id=self.doc_id)
            await sync_to_async(create_revision)(
                document, created_by=self.user, trigger="auto"
            )
        except Exception as e:
            logger.warning(
                "WS: auto-snapshot failed (non-critical)",
                extra={"doc_id": self.doc_id, "error": str(e)},
            )

    @staticmethod
    async def _load_document(doc_uuid: str):
        from apps.documents.selectors import get_document_by_uuid

        return await sync_to_async(get_document_by_uuid)(doc_uuid)

    @staticmethod
    def _get_role(user, document) -> Optional[str]:
        from apps.documents.permissions import get_user_role

        return get_user_role(user, document)
