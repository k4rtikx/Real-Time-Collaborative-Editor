"""
WebSocket consumer tests.

Uses Django Channels' WebsocketCommunicator for in-process WebSocket testing.
No actual network connection is made.

The consumer creates a Redis client on connect(). We patch _get_redis() to
return a fakeredis async client so no live Redis is required.
"""

from __future__ import annotations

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
    communicator = WebsocketCommunicator(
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
        # Clean up seeded state so it doesn't bleed into other tests
        _ydocs.pop(document.id, None)
