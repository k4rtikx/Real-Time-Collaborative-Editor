"""Tests for guest invitation links, expiration, revocation, and restrictions."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone

import pytest

from apps.documents import services
from apps.documents.models import DocumentInvite, DocumentPermission
from apps.documents.permissions import get_user_role

User = get_user_model()


@pytest.fixture
def user(db):
    return User.objects.create_user(username="inv_alice", password="testpass123!")


@pytest.fixture
def document(db, user):
    return services.create_document(owner=user, title="Invite Test Doc")


@pytest.mark.django_db
def test_invite_lifecycle(user, document):
    invite, raw = services.create_invite(user, document, "viewer", ttl_hours=1)
    assert len(invite.token_hash) == 64 and raw not in invite.token_hash

    guest, perm, _ = services.redeem_invite(raw, display_name="Sam")
    assert guest.is_guest and not guest.has_usable_password()
    assert get_user_role(guest, document) == "viewer"
    assert perm.expires_at == invite.expires_at

    DocumentPermission.objects.filter(pk=perm.pk).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    assert get_user_role(guest, document) is None  # expiry ends access


@pytest.mark.django_db
def test_every_failure_mode_gives_the_same_error(user, document):
    _, expired = services.create_invite(user, document, "viewer", ttl_hours=1)
    DocumentInvite.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    inv2, revoked = services.create_invite(user, document, "viewer", ttl_hours=1)
    services.revoke_invite(user, inv2)
    _, single = services.create_invite(
        user, document, "viewer", ttl_hours=1, max_uses=1
    )
    services.redeem_invite(single)

    for token in (expired, revoked, single, "not-a-real-token"):
        with pytest.raises(services.InviteError) as exc:
            services.redeem_invite(token)
        assert str(exc.value) == "This invitation link is invalid or has expired."


@pytest.mark.django_db
def test_revoking_an_invite_removes_guest_access(user, document):
    invite, raw = services.create_invite(user, document, "editor", ttl_hours=1)
    guest, _, _ = services.redeem_invite(raw)
    assert get_user_role(guest, document) == "editor"
    services.revoke_invite(user, invite)
    assert get_user_role(guest, document) is None


@pytest.mark.django_db
def test_guest_cannot_create_document(client, user, document):
    _, raw = services.create_invite(user, document, "editor", ttl_hours=1)
    resp = client.post(reverse("invite", args=[raw]), {"display_name": "Guest"})
    assert resp.status_code == 302

    create_resp = client.post(reverse("documents:create"), {"title": "Blocked"})
    assert create_resp.status_code == 403


@pytest.mark.django_db
def test_invite_landing_get_does_not_consume_and_post_joins_as_guest(
    client, user, document
):
    invite, raw = services.create_invite(
        user, document, "editor", ttl_hours=2, max_uses=1
    )
    url = reverse("invite", args=[raw])

    # GET previews without consuming use_count
    get_resp = client.get(url)
    assert get_resp.status_code == 200
    assert get_resp["Referrer-Policy"] == "no-referrer"
    invite.refresh_from_db()
    assert invite.use_count == 0

    # POST consumes and logs the guest in
    post_resp = client.post(url, {"display_name": "Taylor"})
    assert post_resp.status_code == 302
    assert post_resp["Location"] == reverse("documents:editor", args=[document.uuid])
    invite.refresh_from_db()
    assert invite.use_count == 1

    # Unknown token returns 404 with generic message
    bad_resp = client.get(reverse("invite", args=["does-not-exist"]))
    assert bad_resp.status_code == 404
    assert bad_resp["Referrer-Policy"] == "no-referrer"
    assert b"invalid or has expired" in bad_resp.content


@pytest.mark.django_db
def test_cleanup_guests_command_removes_stale_guests_without_active_perms(
    user, document
):
    invite, raw = services.create_invite(user, document, "viewer", ttl_hours=1)
    guest, _, _ = services.redeem_invite(raw)
    services.revoke_invite(user, invite)

    # Make guest stale
    old = timezone.now() - timedelta(days=40)
    User.objects.filter(pk=guest.pk).update(date_joined=old, last_login=None)

    # Active non-guest user stays untouched
    call_command("cleanup_guests", days=30)
    assert not User.objects.filter(pk=guest.pk).exists()
    assert User.objects.filter(pk=user.pk).exists()
