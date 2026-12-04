"""Push access changes to live WebSocket sessions. Never raises."""

import logging

from django.db import transaction

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer

logger = logging.getLogger(__name__)


def user_group(doc_id: int, user_id: int) -> str:
    return f"docuser.{doc_id}.{user_id}"  # channels: [a-zA-Z0-9-_.], < 100 chars


def _send(group: str, message: dict) -> None:
    layer = get_channel_layer()
    if layer is None:
        return
    try:
        async_to_sync(layer.group_send)(group, message)
    except Exception:
        # DB is the source of truth; the consumer's periodic re-check still enforces.
        logger.exception("realtime: group_send failed", extra={"group": group})


def notify_access_changed(document, user_id: int) -> None:
    group = user_group(document.id, user_id)
    transaction.on_commit(lambda: _send(group, {"type": "access.changed"}))


def notify_document_closed(document) -> None:
    room = str(document.uuid)  # resolve now, not inside the callback
    transaction.on_commit(lambda: _send(room, {"type": "doc.closed"}))
