"""
WebSocket consumer tests.

Uses Django Channels' WebsocketCommunicator for in-process WebSocket testing.
No actual network connection is made.

The consumer creates a Redis client on connect(). We patch _get_redis() to
return a fakeredis async client so no live Redis is required.
"""

from __future__ import annotations

import asyncio

from django.contrib.auth import get_user_model

import pytest
from channels.testing import WebsocketCommunicator

User = get_user_model()


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def user(db):
    return User.objects.create_user(username="ws_alice", password="testpass123!")


@pytest.fixture
def other_user(db):
    return User.objects.create_user(username="ws_bob", password="testpass123!")


@pytest.fixture
def document(db, user):
    """Create a document owned by `user`."""
    from apps.documents.services import create_document

    return create_document(owner=user, title="WS Test Document")


@pytest.fixture
def viewer_user(db, user, document):
    """Return a user with viewer access to `document`."""
    viewer = User.objects.create_user(username="ws_viewer", password="testpass123!")
    from apps.documents.services import share_document

    share_document(user, document, viewer, "viewer")
    return viewer


@pytest.fixture
def editor_user(db, user, document):
    """Return a user with editor access to `document`."""
    editor = User.objects.create_user(username="ws_editor", password="testpass123!")
    from apps.documents.services import share_document

    share_document(user, document, editor, "editor")
    return editor


# ---------------------------------------------------------------------------
# Helper: build a WebsocketCommunicator with optional authenticated user
# ---------------------------------------------------------------------------


class _TimeoutWebsocketCommunicator(WebsocketCommunicator):
    """Default to a 5 s connect timeout so remote DB latency doesn't flake tests."""

    async def connect(self, timeout=5):
        return await super().connect(timeout=timeout)


def _make_communicator(user=None, doc_uuid="test-uuid-1234"):
    """
    Build a WebsocketCommunicator with optional authenticated user scope.
    Uses InMemoryChannelLayer (set by conftest.py / testing settings).

    Uses URLRouter directly (no AllowedHostsOriginValidator, no AuthMiddleware)
    so we can inject any user into the scope without needing a real session.
    """
    from channels.routing import URLRouter

    from apps.collaboration.routing import websocket_urlpatterns

    scope_user = user or type("AnonymousUser", (), {"is_authenticated": False})()

    # Build a URLRouter-only ASGI app. No origin validator, no session auth —
    # we inject the user directly into scope below.
    app = URLRouter(websocket_urlpatterns)
    communicator = _TimeoutWebsocketCommunicator(
        app,
        f"/ws/documents/{doc_uuid}/",
    )
    # Inject user directly into scope (bypasses session auth for unit tests)
    communicator.scope["user"] = scope_user
    return communicator


def _fake_redis():
    """Return a fakeredis async client, or None if fakeredis is not installed."""
    try:
        import fakeredis
        import fakeredis.aioredis as fake_aioredis

        server = fakeredis.FakeServer()
        return fake_aioredis.FakeRedis(server=server)
    except ImportError:
        return None


def _mock_rate_limiter():
    """Return a MagicMock that always permits requests (for test isolation)."""
    from unittest.mock import MagicMock

    m = MagicMock()
    m.is_allowed.return_value = (True, 0.0)
    return m


async def _next_binary_or_close(communicator, max_skip=10):
    """
    Read outputs from *communicator*, skipping JSON-text presence frames,
    until we receive either a websocket.close event or a binary websocket.send.

    The consumer always broadcasts a presence JSON text frame on connect
    *alongside* the binary protocol messages.  Tests that care only about
    close codes use this helper instead of a bare ``receive_output()`` call.
    """
    for _ in range(max_skip):
        output = await communicator.receive_output()
        if output["type"] == "websocket.close":
            return output
        if output["type"] == "websocket.send":
            # Binary frame: has "bytes" key with non-None value
            if output.get("bytes") is not None:
                return output
            # Text frame (e.g. presence JSON): skip it
            continue
    raise AssertionError("Gave up after skipping too many non-binary frames")


# ---------------------------------------------------------------------------
# Authentication tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_anonymous_connect_rejected_4001():
    """Unauthenticated WebSocket connection must be rejected with code 4001."""
    communicator = _make_communicator(user=None, doc_uuid="any-uuid")
    connected, _ = await communicator.connect()
    assert connected  # accepted then immediately closed
    output = await communicator.receive_output()
    assert output["type"] == "websocket.close"
    assert output.get("code") == 4001
    await communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_no_permission_connect_rejected_4003(other_user, document):
    """User with no permission must be rejected with code 4003."""
    communicator = _make_communicator(user=other_user, doc_uuid=document.uuid)
    connected, _ = await communicator.connect()
    assert connected  # accepted then immediately closed
    output = await communicator.receive_output()
    assert output["type"] == "websocket.close"
    assert output.get("code") == 4003
    await communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_nonexistent_document_rejected_4004(user):
    """Non-existent document UUID must be rejected with code 4004."""
    communicator = _make_communicator(
        user=user, doc_uuid="00000000-0000-0000-0000-000000000000"
    )
    connected, _ = await communicator.connect()
    assert connected  # accepted then immediately closed
    output = await communicator.receive_output()
    assert output["type"] == "websocket.close"
    assert output.get("code") == 4004
    await communicator.disconnect()


# ---------------------------------------------------------------------------
# Permission enforcement on connect
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_owner_can_connect(user, document):
    """Document owner must be accepted."""
    from unittest.mock import patch

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")

    with patch(
        "apps.collaboration.consumers._get_redis", return_value=fake_redis
    ), patch(
        "core.rate_limiting.TokenBucket", return_value=_mock_rate_limiter()
    ), patch(
        "core.rate_limiting.get_redis_client"
    ):
        communicator = _make_communicator(user=user, doc_uuid=document.uuid)
        connected, _ = await communicator.connect()
        assert connected
        await communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_editor_can_connect(editor_user, document):
    """Editor must be accepted."""
    from unittest.mock import patch

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")

    with patch(
        "apps.collaboration.consumers._get_redis", return_value=fake_redis
    ), patch(
        "core.rate_limiting.TokenBucket", return_value=_mock_rate_limiter()
    ), patch(
        "core.rate_limiting.get_redis_client"
    ):
        communicator = _make_communicator(user=editor_user, doc_uuid=document.uuid)
        connected, _ = await communicator.connect()
        assert connected
        await communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_viewer_can_connect(viewer_user, document):
    """Viewer must be accepted (read-only)."""
    from unittest.mock import patch

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")

    with patch(
        "apps.collaboration.consumers._get_redis", return_value=fake_redis
    ), patch(
        "core.rate_limiting.TokenBucket", return_value=_mock_rate_limiter()
    ), patch(
        "core.rate_limiting.get_redis_client"
    ):
        communicator = _make_communicator(user=viewer_user, doc_uuid=document.uuid)
        connected, _ = await communicator.connect()
        assert connected
        await communicator.disconnect()


# ---------------------------------------------------------------------------
# Message handling
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_payload_too_large_closes_4008(user, document):
    """Payload exceeding 1 MB must trigger close code 4008."""
    from unittest.mock import patch

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")

    with patch(
        "apps.collaboration.consumers._get_redis", return_value=fake_redis
    ), patch(
        "core.rate_limiting.TokenBucket", return_value=_mock_rate_limiter()
    ), patch(
        "core.rate_limiting.get_redis_client"
    ):
        communicator = _make_communicator(user=user, doc_uuid=document.uuid)
        connected, _ = await communicator.connect()
        assert connected

        # Server always sends an initial MSG_SYNC_STEP2 on connect (even for empty docs).
        # Consume it before sending the oversized payload.
        initial = await communicator.receive_from()
        assert isinstance(initial, bytes) and initial[0] == 0x01  # MSG_SYNC_STEP2

        # Send oversized payload (1 MB + 1 byte).
        oversized = bytes(1_048_577)
        await communicator.send_to(bytes_data=oversized)

        # Skip any interleaved presence text frames; expect websocket.close 4008.
        response = await _next_binary_or_close(communicator)
        assert response["type"] == "websocket.close"
        assert response.get("code") == 4008
        await communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_viewer_cannot_send_update_closes_4003(viewer_user, document):
    """Viewer sending MSG_UPDATE (0x02) must result in close 4003."""
    from unittest.mock import patch

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")

    with patch(
        "apps.collaboration.consumers._get_redis", return_value=fake_redis
    ), patch(
        "core.rate_limiting.TokenBucket", return_value=_mock_rate_limiter()
    ), patch(
        "core.rate_limiting.get_redis_client"
    ):
        communicator = _make_communicator(user=viewer_user, doc_uuid=document.uuid)
        connected, _ = await communicator.connect()
        assert connected

        # Server always sends an initial MSG_SYNC_STEP2 on connect (even for empty docs).
        # Consume it before sending the update message.
        initial = await communicator.receive_from()
        assert isinstance(initial, bytes) and initial[0] == 0x01  # MSG_SYNC_STEP2

        # Viewer sends MSG_UPDATE → should be rejected with 4003.
        update_msg = bytes([0x02, 0x01, 0x02, 0x03])
        await communicator.send_to(bytes_data=update_msg)

        # Skip any interleaved presence text frames; expect websocket.close 4003.
        response = await _next_binary_or_close(communicator)
        assert response["type"] == "websocket.close"
        assert response.get("code") == 4003
        await communicator.disconnect()


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_sync_step1_receives_response(user, document):
    """MSG_SYNC_STEP1 (0x00) must trigger a MSG_SYNC_STEP2 (0x01) response.

    Pre-seed the in-memory _ydocs with a valid Yjs state so the server sends
    an initial MSG_SYNC_STEP2 on connect. Then send MSG_SYNC1 and verify the
    server responds with another MSG_SYNC_STEP2 containing the diff.
    """
    from unittest.mock import patch

    import pycrdt

    from apps.collaboration.consumers import _ydocs

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")

    # Seed in-memory state with a real Yjs doc that has content
    seed_doc = pycrdt.Doc()
    txt = seed_doc.get("quill", type=pycrdt.Text)
    with seed_doc.transaction():
        txt += "hello"
    seed_state = bytes(seed_doc.get_update())
    _ydocs[document.id] = seed_state

    try:
        with patch(
            "apps.collaboration.consumers._get_redis", return_value=fake_redis
        ), patch(
            "core.rate_limiting.TokenBucket", return_value=_mock_rate_limiter()
        ), patch(
            "core.rate_limiting.get_redis_client"
        ):
            communicator = _make_communicator(user=user, doc_uuid=document.uuid)
            connected, _ = await communicator.connect()
            assert connected

            # Drain outputs until we get the binary initial MSG_SYNC_STEP2.
            # (The consumer also sends a JSON presence text frame on connect.)
            initial = None
            for _ in range(5):
                out = await communicator.receive_output()
                if out.get("bytes") is not None:
                    initial = out["bytes"]
                    break
            assert initial is not None and initial[0] == 0x01  # MSG_SYNC_STEP2

            # Client sends SYNC1 with empty state vector (knows nothing)
            await communicator.send_to(bytes_data=bytes([0x00]))

            # Server responds with SYNC2 diff (client is missing "hello").
            # Skip any interleaved text frames (presence broadcasts).
            response_bytes = None
            for _ in range(5):
                out = await communicator.receive_output()
                if out.get("bytes") is not None:
                    response_bytes = out["bytes"]
                    break
            assert response_bytes is not None
            assert response_bytes[0] == 0x01  # MSG_SYNC_STEP2

            await communicator.disconnect()
    finally:
        # Clean up seeded state & any baseline flush task spawned on SYNC1
        from apps.collaboration import consumers

        tasks = list(consumers._background_tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        consumers._forget_doc(document.id)


# ---------------------------------------------------------------------------
# Concurrency / lost-update tests
# ---------------------------------------------------------------------------


async def _wait_for(pred, timeout=5.0):
    import time

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return False


def _text_of(state: bytes) -> str:
    import pycrdt

    if not state:
        return ""
    d = pycrdt.Doc()
    try:
        d.apply_update(state)
    except ValueError:
        return ""
    return str(d.get("quill", type=pycrdt.Text))


def _make_update(label: str) -> bytes:
    import pycrdt

    d = pycrdt.Doc()  # independent client => truly concurrent with the others
    t = d.get("quill", type=pycrdt.Text)
    with d.transaction():
        t += label
    return bytes(d.get_update())


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_simultaneous_updates_are_all_merged(user, editor_user, document):
    """
    Two editors sending 15 updates each simultaneously must all be present
    in the merged CRDT state — no lost updates due to read-modify-write races.
    This test FAILS on the current code (no lock) and PASSES after the fix.
    """
    from unittest.mock import patch

    from apps.collaboration.consumers import _ydocs

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")

    a_labels = [f"[A{i}]" for i in range(15)]
    b_labels = [f"[B{i}]" for i in range(15)]

    try:
        with patch(
            "apps.collaboration.consumers._get_redis", return_value=fake_redis
        ), patch(
            "core.rate_limiting.TokenBucket", return_value=_mock_rate_limiter()
        ), patch(
            "core.rate_limiting.get_redis_client"
        ):
            a = _make_communicator(user=user, doc_uuid=document.uuid)
            b = _make_communicator(user=editor_user, doc_uuid=document.uuid)
            assert (await a.connect())[0] and (await b.connect())[0]

            await asyncio.gather(
                *(
                    a.send_to(bytes_data=bytes([0x02]) + _make_update(lbl))
                    for lbl in a_labels
                ),
                *(
                    b.send_to(bytes_data=bytes([0x02]) + _make_update(lbl))
                    for lbl in b_labels
                ),
            )

            expected = a_labels + b_labels
            ok = await _wait_for(
                lambda: document.id in _ydocs
                and all(lbl in _text_of(_ydocs[document.id]) for lbl in expected)
            )
            merged = _text_of(_ydocs[document.id]) if document.id in _ydocs else ""
            assert ok, f"lost updates; merged text was: {merged!r}"

            await a.disconnect()
            await b.disconnect()
    finally:
        from apps.collaboration import consumers

        tasks = list(consumers._background_tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        consumers._forget_doc(document.id)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_sync_is_bidirectional(user, document):
    """
    After the fix, _handle_sync_step1 sends a SYNC2 diff to the client AND
    then sends a SYNC1 (server's state vector) asking the client for what the
    server lacks. This test FAILS on the current code (server never asks back).
    """
    from unittest.mock import patch

    import pycrdt

    from apps.collaboration.consumers import _ydocs

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")

    _ydocs[document.id] = _make_update("server-")  # server already has this
    client_doc = pycrdt.Doc()  # client has an offline edit
    with client_doc.transaction():
        client_doc.get("quill", type=pycrdt.Text).__iadd__("client-")

    try:
        with patch(
            "apps.collaboration.consumers._get_redis", return_value=fake_redis
        ), patch(
            "core.rate_limiting.TokenBucket", return_value=_mock_rate_limiter()
        ), patch(
            "core.rate_limiting.get_redis_client"
        ):
            c = _make_communicator(user=user, doc_uuid=document.uuid)
            assert (await c.connect())[0]

            async def next_binary():
                for _ in range(8):
                    out = await c.receive_output()
                    if out.get("bytes") is not None:
                        return out["bytes"]
                raise AssertionError("no binary frame received")

            # Step 9 on connect: server sends full state as SYNC2
            assert (await next_binary())[0] == 0x01  # initial SYNC2 on connect

            # Client sends SYNC1 with its own state vector
            await c.send_to(bytes_data=bytes([0x00]) + bytes(client_doc.get_state()))

            # Server should reply with SYNC2 (what client is missing)
            assert (await next_binary())[0] == 0x01  # server -> client diff

            # Server should ALSO send SYNC1 asking what it is missing
            sv_frame = await next_binary()
            assert sv_frame[0] == 0x00, (
                f"Expected SYNC1 (0x00) from server, got 0x{sv_frame[0]:02x}. "
                "Bidirectional sync not implemented yet."
            )

            # Client replies with what server lacked
            await c.send_to(
                bytes_data=bytes([0x01]) + bytes(client_doc.get_update(sv_frame[1:]))
            )
            assert await _wait_for(lambda: "client-" in _text_of(_ydocs[document.id]))
            assert "server-" in _text_of(_ydocs[document.id])
            await c.disconnect()
    finally:
        from apps.collaboration import consumers

        tasks = list(consumers._background_tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        consumers._forget_doc(document.id)


# ---------------------------------------------------------------------------
# Persistence / durability tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_stale_flush_cannot_overwrite_newer_state(document):
    """A stale flush arriving after a newer one must not lose data."""
    from asgiref.sync import sync_to_async

    from apps.collaboration import persistence
    from apps.documents.models import Document

    a = _make_update("[A]")
    ab = persistence.merge_states(a, _make_update("[B]"))
    assert await persistence.flush_to_db(document.id, ab)
    assert await persistence.flush_to_db(document.id, a)  # stale flush arrives late

    stored = await sync_to_async(
        lambda: bytes(Document.objects.get(id=document.id).yjs_state)
    )()
    assert "[A]" in _text_of(stored) and "[B]" in _text_of(stored)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_recovery_flushes_orphaned_dirty_doc(document):
    """Simulates a crash: state + dirty marker in Redis, nothing in process memory."""
    from asgiref.sync import sync_to_async

    from apps.collaboration import consumers
    from apps.documents.models import Document

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")

    consumers._ydocs.pop(document.id, None)
    await fake_redis.set(
        consumers.YDOC_REDIS_KEY.format(doc_id=document.id), _make_update("[crash]")
    )
    await fake_redis.zadd(consumers.DIRTY_SET_KEY, {str(document.id): 1.0})

    assert await consumers.recover_dirty_docs(fake_redis, min_age=0) == 1

    stored = await sync_to_async(
        lambda: bytes(Document.objects.get(id=document.id).yjs_state)
    )()
    assert "[crash]" in _text_of(stored)
    assert await fake_redis.zscore(consumers.DIRTY_SET_KEY, str(document.id)) is None


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_failed_flush_on_disconnect_keeps_state_and_dirty_marker(user, document):
    """If the final flush fails, in-memory state is kept and dirty marker stays."""
    from unittest.mock import AsyncMock, patch

    from apps.collaboration import consumers

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")

    try:
        with patch(
            "apps.collaboration.consumers._get_redis", return_value=fake_redis
        ), patch(
            "core.rate_limiting.TokenBucket", return_value=_mock_rate_limiter()
        ), patch(
            "core.rate_limiting.get_redis_client"
        ), patch(
            "apps.collaboration.persistence.flush_to_db",
            new=AsyncMock(return_value=False),
        ):
            c = _make_communicator(user=user, doc_uuid=document.uuid)
            assert (await c.connect())[0]
            await c.send_to(bytes_data=bytes([0x02]) + _make_update("[keep]"))
            assert await _wait_for(
                lambda: document.id in consumers._ydocs
                and "[keep]" in _text_of(consumers._ydocs[document.id])
            )
            await c.disconnect()

            assert document.id in consumers._ydocs  # NOT discarded on failed flush
            assert (
                await fake_redis.zscore(consumers.DIRTY_SET_KEY, str(document.id))
                is not None
            )
    finally:
        tasks = list(consumers._background_tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        consumers._forget_doc(document.id)


async def _receive_frame(comm, wanted, tries=20):
    for _ in range(tries):
        out = await comm.receive_output(timeout=2)
        b = out.get("bytes")
        if b and b[0] == wanted:
            return b
    raise AssertionError(f"no frame of type {wanted}")


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_persisted_ack_covers_the_update_that_was_sent(user, document):
    """Server broadcasts binary MSG_PERSISTED containing a state vector covering the edit."""
    from unittest.mock import patch

    import pycrdt

    from apps.collaboration import consumers

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")

    client = pycrdt.Doc()
    with client.transaction():
        client.get("quill", type=pycrdt.Text).__iadd__("[ack-me]")

    try:
        with patch(
            "apps.collaboration.consumers._get_redis", return_value=fake_redis
        ), patch(
            "core.rate_limiting.TokenBucket", return_value=_mock_rate_limiter()
        ), patch(
            "core.rate_limiting.get_redis_client"
        ):
            c = _make_communicator(user=user, doc_uuid=document.uuid)
            assert (await c.connect())[0]
            await c.send_to(bytes_data=bytes([0x02]) + bytes(client.get_update()))
            assert await _wait_for(
                lambda: document.id in consumers._ydocs
                and "[ack-me]" in _text_of(consumers._ydocs[document.id])
            )

            assert await consumers.flush_doc(document.id, fake_redis)
            frame = await _receive_frame(c, consumers.MSG_PERSISTED)

            # Server's persisted state vector covers everything the client authored:
            assert len(client.get_update(frame[1:])) <= 2  # nothing left to send
            await c.disconnect()
    finally:
        tasks = list(consumers._background_tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        consumers._forget_doc(document.id)


# ---------------------------------------------------------------------------
# Revocation, session re-check & viewer write enforcement tests
# ---------------------------------------------------------------------------


async def _wait_for_close(comm, tries=20):
    for _ in range(tries):
        out = await comm.receive_output(timeout=3)
        if out["type"] == "websocket.close":
            return out["code"]
    raise AssertionError("socket was not closed")


def _ws_patches(fake_redis):
    from unittest.mock import patch

    return (
        patch("apps.collaboration.consumers._get_redis", return_value=fake_redis),
        patch("core.rate_limiting.TokenBucket", return_value=_mock_rate_limiter()),
        patch("core.rate_limiting.get_redis_client"),
    )


async def _cleanup_consumer_tasks(doc_id: int) -> None:
    from apps.collaboration import consumers

    flush_task = consumers._flush_tasks.pop(doc_id, None)
    if flush_task and not flush_task.done():
        flush_task.cancel()
        await asyncio.gather(flush_task, return_exceptions=True)
    tasks = list(consumers._background_tasks)
    for t in tasks:
        t.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    consumers._forget_doc(doc_id)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_revoking_access_closes_the_open_socket(user, editor_user, document):
    from asgiref.sync import sync_to_async

    from apps.documents.services import revoke_permission, share_document

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")
    await sync_to_async(share_document)(user, document, editor_user, "viewer")
    p1, p2, p3 = _ws_patches(fake_redis)
    try:
        with p1, p2, p3:
            c = _make_communicator(user=editor_user, doc_uuid=document.uuid)
            assert (await c.connect())[0]
            await sync_to_async(revoke_permission)(user, document, editor_user)
            assert await _wait_for_close(c) == 4003
            await c.disconnect()
    finally:
        await _cleanup_consumer_tasks(document.id)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_idle_viewer_is_dropped_by_periodic_recheck_even_without_a_push(
    user, editor_user, document
):
    """Simulates a lost push: permission deleted straight in the DB, no event sent."""
    from unittest.mock import patch

    from asgiref.sync import sync_to_async

    from apps.documents.models import DocumentPermission
    from apps.documents.services import share_document

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")
    await sync_to_async(share_document)(user, document, editor_user, "viewer")
    p1, p2, p3 = _ws_patches(fake_redis)
    try:
        with (
            p1,
            p2,
            p3,
            patch("apps.collaboration.consumers.HEARTBEAT_INTERVAL", 0.2),
            patch("apps.collaboration.consumers.PERMISSION_RECHECK", 0.1),
        ):
            c = _make_communicator(user=editor_user, doc_uuid=document.uuid)
            assert (await c.connect())[0]
            await sync_to_async(
                DocumentPermission.objects.filter(
                    document=document, user=editor_user
                ).delete
            )()
            assert await _wait_for_close(c) == 4003
            await c.disconnect()
    finally:
        await _cleanup_consumer_tasks(document.id)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_viewer_sync_step2_is_rejected(user, editor_user, document):
    from asgiref.sync import sync_to_async

    from apps.documents.services import share_document

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")
    await sync_to_async(share_document)(user, document, editor_user, "viewer")
    p1, p2, p3 = _ws_patches(fake_redis)
    try:
        with p1, p2, p3:
            c = _make_communicator(user=editor_user, doc_uuid=document.uuid)
            assert (await c.connect())[0]
            await c.send_to(bytes_data=bytes([0x01]) + _make_update("[sneaky]"))
            assert await _wait_for_close(c) == 4003
            await c.disconnect()
    finally:
        await _cleanup_consumer_tasks(document.id)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_soft_deleting_document_closes_open_socket(user, editor_user, document):
    from asgiref.sync import sync_to_async

    from apps.documents.services import share_document, soft_delete_document

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")
    await sync_to_async(share_document)(user, document, editor_user, "viewer")
    p1, p2, p3 = _ws_patches(fake_redis)
    try:
        with p1, p2, p3:
            c = _make_communicator(user=editor_user, doc_uuid=document.uuid)
            assert (await c.connect())[0]
            await sync_to_async(soft_delete_document)(user, document)
            assert await _wait_for_close(c) == 4004
            await c.disconnect()
    finally:
        await _cleanup_consumer_tasks(document.id)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_demoting_editor_to_viewer_updates_role_and_blocks_writes(
    user, editor_user, document
):
    import json

    from asgiref.sync import sync_to_async

    from apps.documents.services import share_document

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")
    p1, p2, p3 = _ws_patches(fake_redis)
    try:
        with p1, p2, p3:
            c = _make_communicator(user=editor_user, doc_uuid=document.uuid)
            assert (await c.connect())[0]
            await sync_to_async(share_document)(user, document, editor_user, "viewer")

            saw_role_changed = False
            for _ in range(15):
                out = await c.receive_output(timeout=3)
                txt = out.get("text")
                if txt and json.loads(txt) == {
                    "type": "role_changed",
                    "role": "viewer",
                }:
                    saw_role_changed = True
                    break
            assert saw_role_changed

            await c.send_to(bytes_data=bytes([0x02]) + _make_update("[blocked]"))
            assert await _wait_for_close(c) == 4003
            await c.disconnect()
    finally:
        await _cleanup_consumer_tasks(document.id)


@pytest.mark.asyncio
@pytest.mark.django_db(transaction=True)
async def test_late_joiner_receives_persisted_sv_on_sync(user, editor_user, document):
    """A client joining after a flush receives the known persisted SV on SYNC1."""
    from unittest.mock import patch

    import pycrdt

    from apps.collaboration import consumers

    fake_redis = _fake_redis()
    if fake_redis is None:
        pytest.skip("fakeredis not installed")

    author = pycrdt.Doc()
    with author.transaction():
        author.get("quill", type=pycrdt.Text).__iadd__("[saved-prior]")

    try:
        with patch(
            "apps.collaboration.consumers._get_redis", return_value=fake_redis
        ), patch(
            "core.rate_limiting.TokenBucket", return_value=_mock_rate_limiter()
        ), patch(
            "core.rate_limiting.get_redis_client"
        ):
            a = _make_communicator(user=user, doc_uuid=document.uuid)
            b = _make_communicator(user=editor_user, doc_uuid=document.uuid)
            assert (await a.connect())[0] and (await b.connect())[0]

            await a.send_to(bytes_data=bytes([0x02]) + bytes(author.get_update()))
            assert await _wait_for(
                lambda: document.id in consumers._ydocs
                and "[saved-prior]" in _text_of(consumers._ydocs[document.id])
            )
            assert await consumers.flush_doc(document.id, fake_redis)

            # Second client initiates sync step 1 and should receive MSG_PERSISTED
            late_doc = pycrdt.Doc()
            await b.send_to(bytes_data=bytes([0x00]) + bytes(late_doc.get_state()))
            frame = await _receive_frame(b, consumers.MSG_PERSISTED)
            assert len(author.get_update(frame[1:])) <= 2

            await a.disconnect()
            await b.disconnect()
    finally:
        tasks = list(consumers._background_tasks)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        consumers._forget_doc(document.id)
