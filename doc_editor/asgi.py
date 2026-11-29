"""
ASGI configuration for CollabEdit.

Wraps WebSocket connections with:
  1. AllowedHostsOriginValidator — rejects cross-origin WebSocket connections.
  2. AuthMiddlewareStack — resolves Django session to scope["user"].

Lifespan events:
  - startup:  launches persistence_supervisor (startup recovery + periodic sweep).
  - shutdown: cancels supervisor, flushes all in-memory dirty docs to PostgreSQL.
"""

import asyncio
import logging
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "doc_editor.settings.development")

from django.core.asgi import get_asgi_application

django_asgi_app = get_asgi_application()

from channels.auth import AuthMiddlewareStack
from channels.routing import ProtocolTypeRouter, URLRouter
from channels.security.websocket import AllowedHostsOriginValidator

from apps.collaboration.routing import websocket_urlpatterns

logger = logging.getLogger(__name__)

_router = ProtocolTypeRouter(
    {
        "http": django_asgi_app,
        "websocket": AllowedHostsOriginValidator(
            AuthMiddlewareStack(URLRouter(websocket_urlpatterns))
        ),
    }
)


async def application(scope, receive, send):
    """ASGI application with lifespan support for startup/shutdown hooks."""
    if scope["type"] != "lifespan":
        return await _router(scope, receive, send)

    from apps.collaboration.consumers import flush_all_dirty, persistence_supervisor

    supervisor = None
    while True:
        message = await receive()
        if message["type"] == "lifespan.startup":
            supervisor = asyncio.create_task(persistence_supervisor())
            await send({"type": "lifespan.startup.complete"})
        elif message["type"] == "lifespan.shutdown":
            if supervisor:
                supervisor.cancel()
            try:
                await flush_all_dirty()
            except Exception:
                logger.exception("shutdown flush failed")
            await send({"type": "lifespan.shutdown.complete"})
            return
