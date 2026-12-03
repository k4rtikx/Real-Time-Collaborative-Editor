"""
Async document persistence — flush Yjs merged state to PostgreSQL.

Design:
    - Flushes MERGE into the DB (CRDT union) so a stale flush can never remove
      a newer edit — the state is append-only.
    - Called by DocumentConsumer on a *throttle* (not debounce) timer, by
      flush_doc() on disconnect, by recovery, and by ASGI shutdown.
    - Uses select_for_update() inside a *synchronous* transaction wrapped
      with sync_to_async — Django's async ORM does not support atomic()
      context-manager natively in all versions.
    - Retries on OperationalError / InterfaceError with exponential backoff.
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
DIRTY_SET_KEY = "collabedit:dirty_docs"


# ---------------------------------------------------------------------------
# CRDT merge helper
# ---------------------------------------------------------------------------


def merge_states(a: bytes, b: bytes) -> bytes:
    """CRDT union of two encoded Yjs states. Can only add data, never remove."""
    import pycrdt

    doc = pycrdt.Doc()
    if a:
        doc.apply_update(a)
    if b:
        doc.apply_update(b)
    return bytes(doc.get_update())


# ---------------------------------------------------------------------------
# Public async API
# ---------------------------------------------------------------------------


async def flush_to_db(
    doc_id: int,
    encoded_state: bytes,
    redis_client=None,
    merge: bool = True,
) -> bool:
    """
    Write (merge) the Yjs encoded document state to PostgreSQL.

    Args:
        doc_id:        The Document primary key.
        encoded_state: The Yjs merged state as bytes (from pycrdt Doc.get_update()).
        redis_client:  Kept for backwards compat; ignored (Redis managed by caller).
        merge:         If True (default), CRDT-merge with existing DB state so a
                       stale flush can never overwrite a newer edit.

    Returns:
        True if the flush succeeded, False if all retries were exhausted.
    """
    for attempt in range(MAX_RETRIES):
        try:
            await sync_to_async(_sync_flush, thread_sensitive=True)(
                doc_id, encoded_state, merge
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
            from django.db import InterfaceError, OperationalError

            is_retryable = isinstance(e, (OperationalError, InterfaceError))
            backoff = 2**attempt  # 1 s, 2 s, 4 s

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


# ---------------------------------------------------------------------------
# Synchronous DB helper (runs on thread pool via sync_to_async)
# ---------------------------------------------------------------------------


def _sync_flush(doc_id: int, encoded_state: bytes, merge: bool = True) -> None:
    """
    Synchronous DB write inside a proper Django transaction.
    Called via sync_to_async so it runs on the thread pool, not the
    async event loop — this is the safe pattern for atomic() in ASGI.

    When merge=True, CRDT-merges with any existing DB state so that
    a stale flush arriving after a newer one cannot lose data.
    """
    from django.db import close_old_connections, transaction

    from apps.documents.models import Document

    close_old_connections()  # drop dead connection after a DB restart

    with transaction.atomic():
        document = Document.objects.select_for_update().get(id=doc_id)
        new_state = encoded_state
        if merge and document.yjs_state:
            try:
                new_state = merge_states(bytes(document.yjs_state), encoded_state)
            except Exception:
                logger.exception(
                    "flush: merge failed, writing incoming state",
                    extra={"doc_id": doc_id},
                )
        document.yjs_state = new_state
        document.updated_at = timezone.now()
        document.save(update_fields=["yjs_state", "updated_at"])
