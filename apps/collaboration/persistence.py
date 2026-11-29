"""
Async document persistence — flush Yjs merged state to PostgreSQL.

Design:
    - Called by DocumentConsumer on a debounced 30-second timer.
    - Called immediately when the last WebSocket connection disconnects.
    - Uses select_for_update() inside a *synchronous* transaction wrapped
      with sync_to_async — Django's async ORM does not support atomic()
      context-manager natively in all versions.
    - Retries up to 3 times on OperationalError with exponential backoff.
    - Updates Redis cache TTL after a successful flush.
    - Never crashes the caller — logs errors and returns False on failure.
"""

from __future__ import annotations

import asyncio
import logging

from django.utils import timezone

from asgiref.sync import sync_to_async

logger = logging.getLogger(__name__)

YDOC_REDIS_KEY = "collabedit:ydoc:{doc_id}"
YDOC_TTL = 86400  # 24 hours
MAX_RETRIES = 3


async def flush_to_db(doc_id: int, encoded_state: bytes, redis_client=None) -> bool:
    """
    Write the Yjs encoded document state to PostgreSQL.

    Args:
        doc_id:        The Document primary key.
        encoded_state: The Yjs merged state as bytes (from pycrdt Doc.get_update()).
        redis_client:  Optional async Redis client for cache refresh.

    Returns:
        True if the flush succeeded, False if all retries were exhausted.
    """
    for attempt in range(MAX_RETRIES):
        try:
            # Run the synchronous DB transaction on the thread pool —
            # this is the correct way to use Django ORM transactions
            # from async code without hitting the "async with atomic()" bug.
            await sync_to_async(_sync_flush, thread_sensitive=True)(
                doc_id, encoded_state
            )

            # Refresh Redis cache (best-effort)
            if redis_client is not None:
                try:
                    await redis_client.set(
                        YDOC_REDIS_KEY.format(doc_id=doc_id),
                        encoded_state,
                        ex=YDOC_TTL,
                    )
                except Exception as redis_err:
                    logger.warning(
                        "flush_to_db: Redis cache update failed (non-critical)",
                        extra={"doc_id": doc_id, "error": str(redis_err)},
                    )

            logger.info(
                "flush_to_db: succeeded",
                extra={
                    "doc_id": doc_id,
                    "attempt": attempt + 1,
                    "bytes": len(encoded_state),
                },
            )
            return True

        except Exception as e:
            from django.db import OperationalError

            is_retryable = isinstance(e, OperationalError)
            backoff = 2**attempt  # 1s, 2s, 4s

            logger.warning(
                "flush_to_db: %s, %s",
                type(e).__name__,
                (
                    "will retry"
                    if is_retryable and attempt < MAX_RETRIES - 1
                    else "giving up"
                ),
                extra={
                    "doc_id": doc_id,
                    "attempt": attempt + 1,
                    "max_retries": MAX_RETRIES,
                    "error": str(e),
                },
            )
            if is_retryable and attempt < MAX_RETRIES - 1:
                await asyncio.sleep(backoff)
            else:
                break

    logger.error(
        "flush_to_db: failed after all retries",
        extra={"doc_id": doc_id, "max_retries": MAX_RETRIES},
    )
    return False


def _sync_flush(doc_id: int, encoded_state: bytes) -> None:
    """
    Synchronous DB write inside a proper Django transaction.
    Called via sync_to_async so it runs on the thread pool, not the
    async event loop — this is the safe pattern for atomic() in ASGI.
    """
    from django.db import transaction

    from apps.documents.models import Document

    with transaction.atomic():
        document = Document.objects.select_for_update().get(id=doc_id)
        document.yjs_state = encoded_state
        document.updated_at = timezone.now()
        document.save(update_fields=["yjs_state", "updated_at"])


async def load_from_db(doc_id: int) -> bytes | None:
    """
    Load the Yjs encoded state from PostgreSQL.
    Returns None if the document doesn't exist or has no saved state.
    """
    from apps.documents.models import Document

    try:
        document = await Document.objects.aget(id=doc_id, is_deleted=False)
        if document.yjs_state:
            return bytes(document.yjs_state)
        return None
    except Document.DoesNotExist:
        logger.warning("load_from_db: Document not found", extra={"doc_id": doc_id})
        return None
