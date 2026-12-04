"""
Document service layer — business logic for document operations.

Services orchestrate database writes, enforce business rules,
and emit audit events. They must not contain presentation logic.
"""

from __future__ import annotations

import logging
import secrets
from datetime import timedelta
from typing import TYPE_CHECKING

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from apps.audit.services import log_event

from .models import Document, DocumentInvite, DocumentPermission, DocumentRevision
from .realtime import notify_access_changed, notify_document_closed

if TYPE_CHECKING:
    User = get_user_model()

logger = logging.getLogger(__name__)


def create_document(owner, title: str = "Untitled document") -> Document:
    """
    Create a new document owned by `owner`.

    Also creates the legacy Group entry (required by existing FK).
    Returns the created Document.
    """
    import uuid as _uuid

    from .models import Group

    with transaction.atomic():
        room_uuid = str(_uuid.uuid4())
        group = Group.objects.create(name=room_uuid)
        document = Document.objects.create(
            group=group,
            title=title,
            owner=owner,
        )

    log_event(
        event_type="document.created",
        actor=owner,
        document=document,
        metadata={"title": title},
    )
    logger.info("Document created", extra={"doc_id": document.id, "owner_id": owner.id})
    return document


def share_document(
    owner, document: Document, target_user, role: str, request=None
) -> DocumentPermission:
    """
    Grant `target_user` the specified `role` on `document`.

    Args:
        owner: The document owner performing the action.
        document: The document to share.
        target_user: The user to grant access to.
        role: 'editor' or 'viewer'.
        request: Optional HTTP request (for IP logging in audit).

    Returns:
        The created or updated DocumentPermission.

    Raises:
        PermissionError: If `owner` is not the document owner.
        ValueError: If attempting to share with the owner themselves.
    """
    from .permissions import has_owner_permission

    if not has_owner_permission(owner, document):
        raise PermissionError("Only the document owner can share it.")
    if target_user.id == owner.id:
        raise ValueError("Cannot share a document with its own owner.")
    if role not in (DocumentPermission.ROLE_EDITOR, DocumentPermission.ROLE_VIEWER):
        raise ValueError(f"Invalid role: '{role}'. Must be 'editor' or 'viewer'.")

    perm, created = DocumentPermission.objects.update_or_create(
        document=document,
        user=target_user,
        defaults={
            "role": role,
            "granted_by": owner,
            "invite": None,
            "expires_at": None,
        },
    )
    if not created:
        notify_access_changed(document, target_user.id)

    action = "permission.granted" if created else "permission.updated"
    log_event(
        event_type=action,
        actor=owner,
        document=document,
        target_user=target_user,
        metadata={"role": role},
        ip_address=_get_ip(request),
    )
    logger.info(
        action,
        extra={"doc_id": document.id, "target_user_id": target_user.id, "role": role},
    )
    return perm


def revoke_permission(owner, document: Document, target_user, request=None) -> None:
    """
    Revoke `target_user`'s access to `document`.

    Raises:
        PermissionError: If `owner` is not the document owner.
        ValueError: If attempting to revoke the owner's own access.
    """
    from .permissions import has_owner_permission

    if not has_owner_permission(owner, document):
        raise PermissionError("Only the document owner can revoke permissions.")
    if target_user.id == owner.id:
        raise ValueError("Cannot revoke the owner's own access.")

    deleted_count, _ = DocumentPermission.objects.filter(
        document=document, user=target_user
    ).delete()

    if deleted_count > 0:
        notify_access_changed(document, target_user.id)
        log_event(
            event_type="permission.revoked",
            actor=owner,
            document=document,
            target_user=target_user,
            ip_address=_get_ip(request),
        )
        logger.info(
            "permission.revoked",
            extra={"doc_id": document.id, "target_user_id": target_user.id},
        )


def soft_delete_document(owner, document: Document, request=None) -> None:
    """
    Soft-delete a document (sets is_deleted=True, deleted_at=now).

    Raises:
        PermissionError: If `owner` is not the document owner.
    """
    from .permissions import has_owner_permission

    if not has_owner_permission(owner, document):
        raise PermissionError("Only the document owner can delete it.")

    document.is_deleted = True
    document.deleted_at = timezone.now()
    document.save(update_fields=["is_deleted", "deleted_at"])
    notify_document_closed(document)

    log_event(
        event_type="document.deleted",
        actor=owner,
        document=document,
        ip_address=_get_ip(request),
    )
    logger.info("Document soft-deleted", extra={"doc_id": document.id})


def create_revision(
    document: Document, created_by, trigger: str = "manual"
) -> DocumentRevision:
    """
    Create a point-in-time snapshot of the document.

    Uses select_for_update to prevent concurrent revision number conflicts.
    """
    with transaction.atomic():
        last_rev = (
            DocumentRevision.objects.filter(document=document)
            .select_for_update()
            .order_by("-revision_number")
            .first()
        )
        next_number = (last_rev.revision_number + 1) if last_rev else 1

        revision = DocumentRevision.objects.create(
            document=document,
            revision_number=next_number,
            yjs_state=document.yjs_state or b"",
            content_html=document.content or "",
            trigger=trigger,
            created_by=created_by,
        )

    logger.info(
        "Revision created",
        extra={"doc_id": document.id, "revision": next_number, "trigger": trigger},
    )
    return revision


def restore_revision(
    owner, document: Document, revision: DocumentRevision, request=None
) -> Document:
    """
    Restore a document to a previous revision.

    1. Creates a pre-restore snapshot of the current state.
    2. Updates Document.yjs_state to the revision's state.
    3. Logs the event.

    Raises:
        PermissionError: If owner is not the document owner.
    """
    from .permissions import has_owner_permission

    if not has_owner_permission(owner, document):
        raise PermissionError("Only the document owner can restore revisions.")

    with transaction.atomic():
        # Snapshot current state before overwriting
        create_revision(document, created_by=owner, trigger="restore")

        # Apply restored state
        document.yjs_state = revision.yjs_state
        document.content = revision.content_html
        document.updated_at = timezone.now()
        document.save(update_fields=["yjs_state", "content", "updated_at"])

    log_event(
        event_type="document.restored",
        actor=owner,
        document=document,
        metadata={"restored_revision": revision.revision_number},
        ip_address=_get_ip(request),
    )
    logger.info(
        "Document restored",
        extra={"doc_id": document.id, "revision": revision.revision_number},
    )
    return document


def _get_ip(request) -> str | None:
    """Extract client IP from request, returning None if request is absent."""
    if request is None:
        return None
    x_forwarded = request.META.get("HTTP_X_FORWARDED_FOR")
    if x_forwarded:
        return x_forwarded.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR")


# ---------------------------------------------------------------------------
# Invitation links (guest & authenticated join links)
# ---------------------------------------------------------------------------

INVITE_MAX_HOURS = 30 * 24


class InviteError(Exception):
    """Deliberately generic: never reveal whether a token existed, expired, or was revoked."""


def create_invite(
    owner,
    document: Document,
    role: str,
    ttl_hours: int,
    max_uses: int | None = None,
    label: str = "",
    request=None,
) -> tuple[DocumentInvite, str]:
    """Create a shareable invite link. Returns (DocumentInvite, raw_token)."""
    from .permissions import has_owner_permission

    if not has_owner_permission(owner, document):
        raise PermissionError("Only the document owner can create invitations.")
    if role not in (DocumentPermission.ROLE_EDITOR, DocumentPermission.ROLE_VIEWER):
        raise ValueError("Invalid role.")
    if not 1 <= ttl_hours <= INVITE_MAX_HOURS:
        raise ValueError("Expiry must be between 1 hour and 30 days.")
    if max_uses is not None and max_uses < 1:
        raise ValueError("Max uses must be at least 1.")

    raw = secrets.token_urlsafe(32)
    invite = DocumentInvite.objects.create(
        document=document,
        token_hash=DocumentInvite.hash_token(raw),
        role=role,
        created_by=owner,
        expires_at=timezone.now() + timedelta(hours=ttl_hours),
        max_uses=max_uses,
        label=label[:100],
    )
    log_event(
        "invite.created",
        actor=owner,
        document=document,
        ip_address=_get_ip(request),
        metadata={
            "invite_id": invite.id,
            "role": role,
            "expires_at": invite.expires_at.isoformat(),
            "max_uses": max_uses,
        },
    )
    return invite, raw  # raw token is shown to the owner once and never stored


def redeem_invite(
    raw_token: str,
    user=None,
    display_name: str = "",
    request=None,
) -> tuple[object, DocumentPermission | None, DocumentInvite]:
    """
    Redeem an invite token. Returns (user, permission_or_None, invite).
    If unauthenticated, creates a guest User with an unusable password.
    """
    UserModel = get_user_model()
    with transaction.atomic():
        invite = (
            DocumentInvite.objects.select_for_update()
            .select_related("document__group")
            .filter(token_hash=DocumentInvite.hash_token(raw_token))
            .first()
        )
        if invite is None or not invite.is_usable():
            raise InviteError("This invitation link is invalid or has expired.")

        if user is None or not user.is_authenticated:
            user = UserModel(
                username=f"guest-{secrets.token_hex(6)}",
                is_guest=True,
                first_name=display_name.strip()[:30],
            )
            user.set_unusable_password()
            user.save()

        document = invite.document
        if document.owner_id == user.id:
            return user, None, invite

        existing = DocumentPermission.objects.filter(
            document=document, user=user
        ).first()
        if existing and existing.invite_id is None:
            return user, existing, invite  # direct grant always wins; never downgrade

        perm, created = DocumentPermission.objects.update_or_create(
            document=document,
            user=user,
            defaults={
                "role": invite.role,
                "granted_by": invite.created_by,
                "invite": invite,
                "expires_at": invite.expires_at,
            },
        )
        if created:
            invite.use_count += 1
            invite.save(update_fields=["use_count"])
        else:
            notify_access_changed(document, user.id)

    log_event(
        "invite.redeemed",
        actor=user,
        document=document,
        ip_address=_get_ip(request),
        metadata={"invite_id": invite.id, "role": invite.role, "guest": user.is_guest},
    )
    return user, perm, invite


def revoke_invite(owner, invite: DocumentInvite, request=None) -> None:
    """Revoke an invite, delete its granted permissions, and drop live guest sockets."""
    from .permissions import has_owner_permission

    if not has_owner_permission(owner, invite.document):
        raise PermissionError("Only the document owner can revoke invitations.")
    with transaction.atomic():
        invite.revoked_at = timezone.now()
        invite.save(update_fields=["revoked_at"])
        user_ids = list(invite.permissions.values_list("user_id", flat=True))
        invite.permissions.all().delete()
        for uid in user_ids:
            notify_access_changed(invite.document, uid)
    log_event(
        "invite.revoked",
        actor=owner,
        document=invite.document,
        ip_address=_get_ip(request),
        metadata={"invite_id": invite.id},
    )
