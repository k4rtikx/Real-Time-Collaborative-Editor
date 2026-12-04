"""
DocumentConsumer – AsyncWebsocketConsumer for real-time collaborative editing.

Protocol: y-websocket binary protocol.
Message type byte (first byte of every message):
    0  = Sync Step 1  (client sends its state vector; server responds with missing updates)
    1  = Sync Step 2  (server sends updates the client is missing)
    2  = Yjs Update    (a document delta – Editor-only)
    3  = Awareness     (cursor/selection metadata – all roles)
    4  = Persisted Ack (server sends committed state vector to clients)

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
    Yjs state is flushed to PostgreSQL on a *throttle* timer (fires FLUSH_INTERVAL
    seconds after the first unsaved edit, never reset by further edits).
    Also flushed immediately when the last client disconnects.
    Flushes are CRDT-merge writes: a stale flush can never remove a newer edit.

Durability:
    Un-flushed state is tracked in a Redis dirty set (DIRTY_SET_KEY).
    Redis runs with AOF (appendonly) so it survives a container restart.
    On startup, persistence_supervisor() flushes anything left in the dirty set.

CRDT:
    Uses pycrdt (server-side Yjs) to properly merge updates.
    State is kept in _ydocs as encoded bytes (Y.Doc.get_update()).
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
from channels.layers import get_channel_layer

from apps.collaboration import persistence as persistence_module
from apps.collaboration.presence import PresenceManager
from apps.documents.realtime import user_group

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
MSG_SYNC_STEP1 = 0
MSG_SYNC_STEP2 = 1
MSG_UPDATE = 2
MSG_AWARENESS = 3
MSG_PERSISTED = 4

MAX_PAYLOAD_BYTES = 1_048_576  # 1 MB
FLUSH_INTERVAL = 30  # seconds between throttled DB flushes
AUTO_SNAPSHOT_EVERY = 100  # Yjs updates between auto-snapshots
WS_RATE_CAPACITY = 60.0  # token-bucket capacity per connection
WS_RATE_REFILL = 20.0  # tokens/second refill rate
HEARTBEAT_INTERVAL = 20  # seconds between presence heartbeats
PERMISSION_RECHECK = 15  # s: reads / awareness / idle heartbeat
PERMISSION_RECHECK_WRITE = 5  # s: before accepting document updates
RECOVERY_INTERVAL = 15  # seconds between dirty-set sweeps
RETRY_DELAYS = (2, 5, 15, 30, 60)  # in-process retry schedule

YDOC_REDIS_KEY = persistence_module.YDOC_REDIS_KEY
YDOC_TTL = persistence_module.YDOC_TTL
DIRTY_SET_KEY = persistence_module.DIRTY_SET_KEY

# ---------------------------------------------------------------------------
# Module-level shared state (per ASGI worker process)
# ---------------------------------------------------------------------------
_ydocs: dict[int, bytes] = {}
_flush_tasks: dict[int, asyncio.Task] = {}
_doc_locks: dict[int, asyncio.Lock] = {}

_update_seq: dict[int, int] = {}  # bumped on every applied update
_flushed_seq: dict[int, int] = {}  # highest seq committed to PostgreSQL
_persisted_sv: dict[int, bytes] = {}  # last state vector known committed to PostgreSQL
_flush_locks: dict[int, asyncio.Lock] = {}
_doc_rooms: dict[int, str] = {}  # doc_id -> channel group (for acks)
_background_tasks: set[asyncio.Task] = set()


# ---------------------------------------------------------------------------
# Lock / helper factories
# ---------------------------------------------------------------------------


def _get_doc_lock(doc_id: int) -> asyncio.Lock:
    lock = _doc_locks.get(doc_id)
    if lock is None:
        lock = _doc_locks[doc_id] = asyncio.Lock()
    return lock


def _get_flush_lock(doc_id: int) -> asyncio.Lock:
    lock = _flush_locks.get(doc_id)
    if lock is None:
        lock = _flush_locks[doc_id] = asyncio.Lock()
    return lock


def _forget_doc(doc_id: int) -> None:
    """Remove all per-doc state from every module-level dict."""
    for d in (
        _ydocs,
        _update_seq,
        _flushed_seq,
        _persisted_sv,
        _doc_rooms,
        _doc_locks,
        _flush_locks,
    ):
        d.pop(doc_id, None)


def _spawn(coro) -> asyncio.Task:
    """Create a task and keep a reference so it isn't GC'd before it finishes."""
    task = asyncio.create_task(coro)
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    return task


# ---------------------------------------------------------------------------
# Rate limiter stub
# ---------------------------------------------------------------------------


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
        return bytes(doc.get_update(client_sv))
    except Exception:
        return bytes(doc.get_update())


def _state_vector(current_state: bytes) -> bytes:
    """Return the Yjs state vector for current_state (used for bidirectional sync)."""
    import pycrdt

    doc = pycrdt.Doc()
    if current_state:
        doc.apply_update(current_state)
    return bytes(doc.get_state())


# ---------------------------------------------------------------------------
# Flush helpers (module-level, shared by consumer + recovery + shutdown)
# ---------------------------------------------------------------------------


async def _notify(doc_id: int, status: str, sv: bytes | None = None) -> None:
    """Broadcast a persisted-ack to all clients in the document's channel group."""
    room, layer = _doc_rooms.get(doc_id), get_channel_layer()
    if room and layer:
        try:
            await layer.group_send(
                room,
                {
                    "type": "doc.persisted",
                    "status": status,
                    "sv": list(sv or b""),
                },
            )
        except Exception:
            logger.warning("persist ack failed", extra={"doc_id": doc_id})


async def flush_doc(doc_id: int, redis_client, force: bool = False) -> bool:
    """
    One flush attempt. Returns True when the DB is up to date (or nothing to do).

    Serialises with a per-doc flush lock so two concurrent callers never race.
    Redis state management happens inside the doc lock for a consistent snapshot.
    """
    async with _get_flush_lock(doc_id):  # never two flushes at once
        async with _get_doc_lock(doc_id):  # consistent (state, seq) pair
            state = _ydocs.get(doc_id, b"")
            seq = _update_seq.get(doc_id, 0)
        if not force and (not state or seq <= _flushed_seq.get(doc_id, 0)):
            return True  # nothing to flush

        # redis_client=None: Redis is managed here, under the flush lock
        if state and not await persistence_module.flush_to_db(
            doc_id, state, redis_client=None
        ):
            return False
        _flushed_seq[doc_id] = max(_flushed_seq.get(doc_id, 0), seq)

        sv = await asyncio.get_running_loop().run_in_executor(
            None, _state_vector, state
        )
        _persisted_sv[doc_id] = sv

        async with _get_doc_lock(doc_id):
            clean = _update_seq.get(doc_id, 0) == seq  # nothing arrived mid-flush
            if clean:
                try:
                    pipe = redis_client.pipeline()
                    pipe.zrem(DIRTY_SET_KEY, str(doc_id))
                    pipe.expire(YDOC_REDIS_KEY.format(doc_id=doc_id), YDOC_TTL)
                    await pipe.execute()
                except Exception:
                    logger.warning(
                        "clearing dirty marker failed", extra={"doc_id": doc_id}
                    )
        await _notify(doc_id, "saved", sv)
        return True


async def flush_with_retry(doc_id: int, redis_client, force: bool = False) -> bool:
    """Retry flush_doc with exponential backoff. Called as a detached task."""
    for delay in (0, *RETRY_DELAYS):
        if delay:
            await asyncio.sleep(delay)
        if await flush_doc(doc_id, redis_client, force=force):
            return True
    logger.error(
        "flush: giving up in-process; state kept in memory + Redis dirty set",
        extra={"doc_id": doc_id},
    )
    await _notify(doc_id, "failed")
    return False


# ---------------------------------------------------------------------------
# Recovery + shutdown (called from asgi.py lifespan hooks)
# ---------------------------------------------------------------------------


async def recover_dirty_docs(redis_client, min_age: float = 0.0) -> int:
    """
    Flush every doc in the Redis dirty set older than min_age seconds.
    Returns the count of successfully recovered documents.
    """
    raw_ids = await redis_client.zrangebyscore(DIRTY_SET_KEY, 0, time.time() - min_age)
    recovered = 0
    for raw in raw_ids:
        doc_id = int(raw)
        key = YDOC_REDIS_KEY.format(doc_id=doc_id)
        if doc_id in _ydocs:  # live in this process
            ok = await flush_doc(doc_id, redis_client)
        else:  # orphaned by a crash / restart
            state = await redis_client.get(key)
            if not state:
                logger.error(
                    "recover: dirty doc has no cached state (evicted?) — "
                    "possible data loss",
                    extra={"doc_id": doc_id},
                )
                await redis_client.zrem(DIRTY_SET_KEY, raw)
                continue
            ok = await persistence_module.flush_to_db(doc_id, bytes(state))
            if ok:
                await redis_client.zrem(DIRTY_SET_KEY, raw)
                await redis_client.expire(key, YDOC_TTL)
        recovered += bool(ok)
    return recovered


async def persistence_supervisor() -> None:
    """
    Long-running task started by ASGI lifespan.startup.
    - Runs startup recovery immediately.
    - Periodically sweeps the dirty set for docs older than 2×FLUSH_INTERVAL.
    """
    redis_client = _get_redis()
    try:
        await recover_dirty_docs(redis_client, min_age=0)  # startup recovery
    except Exception:
        logger.exception("startup recovery failed")
    while True:
        await asyncio.sleep(RECOVERY_INTERVAL)
        try:
            await recover_dirty_docs(redis_client, min_age=FLUSH_INTERVAL * 2)
        except Exception:
            logger.exception("recovery sweep failed")


async def flush_all_dirty() -> None:
    """
    Called by ASGI lifespan.shutdown.
    Flushes every in-memory doc and waits for all detached background tasks.
    """
    redis_client = _get_redis()
    await asyncio.gather(
        *(flush_doc(d, redis_client) for d in list(_ydocs)),
        return_exceptions=True,
    )
    if _background_tasks:
        await asyncio.wait(list(_background_tasks), timeout=10)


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
        self._closing = False

        # 6. Join channel groups (state above is complete so events never see half-built consumer)
        await self.channel_layer.group_add(self.room_name, self.channel_name)
        await self.channel_layer.group_add(
            user_group(self.doc_id, self.user.id), self.channel_name
        )

        # 6b. Register room for ack broadcasts
        _doc_rooms[self.doc_id] = self.room_name

        # 7. Register presence
        await self._presence.add_connection(self.doc_id, self.conn_id, user)
        await self._broadcast_presence()

        # 8. Load Yjs state (inside lock so two simultaneous first-connects don't race)
        async with _get_doc_lock(self.doc_id):
            if not _ydocs.get(self.doc_id):
                _ydocs[self.doc_id] = await self._load_ydoc_state()
            encoded_state = _ydocs[self.doc_id]

        # 9. Send the full current state to the new client so it can catch up.
        sync_msg = bytes([MSG_SYNC_STEP2]) + (encoded_state or b"")
        await self.send(bytes_data=sync_msg)

        # 10. Rate limiter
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

        # Rate limit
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

        needs_write = msg_type in (MSG_UPDATE, MSG_SYNC_STEP2)
        if not await self._authorize(write=needs_write):
            return

        if msg_type == MSG_SYNC_STEP1:
            await self._handle_sync_step1(payload)
        elif msg_type == MSG_SYNC_STEP2:
            # Client answering our SYNC1 with what we were missing.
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
        1. Reply with the diff the client is missing (SYNC2).
        2. Send our own state vector asking client for what we lack (SYNC1).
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
        if diff and len(diff) > 2:
            await self.send(bytes_data=bytes([MSG_SYNC_STEP2]) + diff)

        # Reverse direction: ask the client for what the server is missing.
        try:
            sv = await loop.run_in_executor(None, _state_vector, current)
        except Exception:
            sv = b""
        await self.send(bytes_data=bytes([MSG_SYNC_STEP1]) + sv)

        # Tell late joiners where persistence stands, or establish a baseline.
        known = _persisted_sv.get(self.doc_id)
        if known is not None:
            await self.send(bytes_data=bytes([MSG_PERSISTED]) + known)
        else:  # first session for this doc in this process: establish a baseline
            _spawn(flush_with_retry(self.doc_id, self._redis, force=True))

    async def _handle_update(self, update: bytes):
        """
        Apply a Yjs update from an Editor, merge into server CRDT state,
        broadcast to peers, mark dirty in Redis, schedule throttled DB flush.
        """
        if self.role not in ("owner", "editor"):
            await self.close(code=4003)
            return

        # ── REAL CRDT MERGE (pycrdt) + dirty tracking ─────────────────────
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
            _update_seq[self.doc_id] = _update_seq.get(self.doc_id, 0) + 1
            try:
                pipe = self._redis.pipeline()
                # No TTL while dirty: volatile-lru can't evict un-flushed state
                pipe.set(YDOC_REDIS_KEY.format(doc_id=self.doc_id), new_state)
                # nx=True preserves the *first* time the doc became dirty
                pipe.zadd(
                    DIRTY_SET_KEY,
                    {str(self.doc_id): time.time()},
                    nx=True,
                )
                await pipe.execute()
            except Exception as e:
                logger.warning(
                    "WS: Redis dirty-mark failed",
                    extra={"doc_id": self.doc_id, "error": str(e)},
                )
        # ──────────────────────────────────────────────────────────────────

        # Broadcast raw update to peers
        await self.channel_layer.group_send(
            self.room_name,
            {"type": "ydoc_update", "update": list(update), "sender": self.conn_id},
        )

        # Throttled flush: only schedule if no timer is already running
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
        if self._closing or event["sender"] == self.conn_id:
            return
        update_bytes = bytes(event["update"])
        msg = bytes([MSG_UPDATE]) + update_bytes
        await self.send(bytes_data=msg)

    async def awareness_update(self, event):
        """Relay awareness to this connection."""
        if self._closing or event["sender"] == self.conn_id:
            return
        payload_bytes = bytes(event["payload"])
        msg = bytes([MSG_AWARENESS]) + payload_bytes
        await self.send(bytes_data=msg)

    async def presence_update(self, event):
        """Push updated presence list as a JSON text frame."""
        if self._closing:
            return
        await self.send(
            text_data=json.dumps(
                {
                    "type": "presence",
                    "users": event["users"],
                }
            )
        )

    async def doc_persisted(self, event):
        """Notify client that the DB write committed (binary SV) or failed."""
        if self._closing:
            return
        if event["status"] == "saved":
            await self.send(bytes_data=bytes([MSG_PERSISTED]) + bytes(event["sv"]))
        else:
            await self.send(text_data=json.dumps({"type": "persist_failed"}))

    async def access_changed(self, event):
        """Force a fresh DB authorization check when permissions or role change."""
        self._last_perm_check = 0  # never trust the event itself
        await self._authorize(write=False)

    async def doc_closed(self, event):
        """Server-initiated disconnect when the document is deleted."""
        await self._kick("document_closed", code=4004)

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

        if remaining == 0:
            # Cancel the throttle timer (only ever cancels the sleep, not a DB write)
            task = _flush_tasks.pop(self.doc_id, None)
            if task and not task.done():
                task.cancel()

            # Flush first, then decide whether to discard state
            if await flush_doc(self.doc_id, self._redis):
                async with _get_doc_lock(self.doc_id):
                    if _update_seq.get(self.doc_id, 0) == _flushed_seq.get(
                        self.doc_id, 0
                    ):
                        _forget_doc(self.doc_id)
            else:
                logger.error(
                    "WS: last-disconnect flush failed; keeping state in memory",
                    extra={"doc_id": self.doc_id},
                )
                _spawn(flush_with_retry(self.doc_id, self._redis))

        await self._broadcast_presence()
        await self.channel_layer.group_discard(
            user_group(self.doc_id, self.user.id), self.channel_name
        )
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
    # Flush scheduling (throttle, not debounce)
    # ------------------------------------------------------------------
    async def _schedule_flush(self):
        """
        Throttle: fires FLUSH_INTERVAL seconds after the *first* unsaved edit.
        Does NOT reset when new edits arrive — that is the difference from debounce.
        """
        existing = _flush_tasks.get(self.doc_id)
        if existing and not existing.done():
            return  # timer already running — let it fire
        _flush_tasks[self.doc_id] = asyncio.create_task(self._flush_after_delay())

    async def _flush_after_delay(self):
        """Wait then launch a detached flush task (cancelling the timer can't abort a DB write)."""
        await asyncio.sleep(FLUSH_INTERVAL)
        _flush_tasks.pop(self.doc_id, None)
        _spawn(flush_with_retry(self.doc_id, self._redis))

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    async def _broadcast_presence(self):
        """Broadcast current presence list to all connections in the room."""
        users = await self._presence.get_active_users(self.doc_id)
        await self.channel_layer.group_send(
            self.room_name,
            {"type": "presence_update", "users": users},
        )

    async def _heartbeat_loop(self):
        """Refresh presence TTL, clean stale entries, and recheck access periodically."""
        try:
            while True:
                await asyncio.sleep(HEARTBEAT_INTERVAL)
                await self._presence.refresh_connection(self.doc_id, self.conn_id)
                await self._presence.cleanup_stale(self.doc_id)
                await self._authorize(write=False)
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

    def _check_access(self):
        """Fresh, authoritative role (or None). Runs in a thread."""
        from importlib import import_module

        from django.conf import settings
        from django.contrib.auth import HASH_SESSION_KEY, SESSION_KEY, get_user_model

        from apps.documents.permissions import get_user_role
        from apps.documents.selectors import get_document_by_uuid

        user = get_user_model().objects.filter(pk=self.user.pk, is_active=True).first()
        if user is None:
            return None
        session_key = getattr(self.scope.get("session"), "session_key", None)
        if session_key:  # logged out / expired / password changed => drop the socket
            store = import_module(settings.SESSION_ENGINE).SessionStore(session_key)
            if store.get(SESSION_KEY) != str(user.pk):
                return None
            if store.get(HASH_SESSION_KEY) != user.get_session_auth_hash():
                return None
        document = get_document_by_uuid(self.doc_uuid)  # also drops soft-deleted docs
        return get_user_role(user, document) if document else None

    async def _authorize(self, *, write: bool = False) -> bool:
        max_age = PERMISSION_RECHECK_WRITE if write else PERMISSION_RECHECK
        if time.monotonic() - self._last_perm_check >= max_age:
            try:
                role = await sync_to_async(self._check_access)()
            except Exception:  # transient DB error: keep current role, retry soon
                logger.exception(
                    "WS: access re-check failed", extra={"conn_id": self.conn_id}
                )
            else:
                self._last_perm_check = time.monotonic()
                if role is None:
                    await self._kick("revoked")
                    return False
                if role != self.role:
                    self.role = role
                    await self.send(
                        text_data=json.dumps({"type": "role_changed", "role": role})
                    )
        if write and self.role not in ("owner", "editor"):
            logger.warning(
                "WS: non-writer attempted a write — closing",
                extra={"conn_id": self.conn_id, "user_id": self.user.id},
            )
            await self.close(code=4003)
            return False
        return not self._closing

    async def _kick(self, reason: str, code: int = 4003):
        if self._closing:
            return
        self._closing = True  # relays stop immediately
        try:
            await self.send(
                text_data=json.dumps({"type": "access_revoked", "reason": reason})
            )
        except Exception:
            pass
        await self.close(code=code)
