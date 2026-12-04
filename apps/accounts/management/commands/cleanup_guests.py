"""Management command to purge stale guest users with no active document permissions."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from apps.documents.models import DocumentPermission


class Command(BaseCommand):
    help = "Delete inactive guest users with no active document permissions."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=30,
            help="Delete guest users with no login/join within N days (default: 30).",
        )

    def handle(self, *args, **options):
        User = get_user_model()
        now = timezone.now()
        cutoff = now - timedelta(days=options["days"])

        stale_activity = Q(last_login__lt=cutoff) | (
            Q(last_login__isnull=True) & Q(date_joined__lt=cutoff)
        )

        # Query DocumentPermission directly so guests with zero rows are not kept
        active_guest_ids = (
            DocumentPermission.objects.filter(
                user__is_guest=True, document__is_deleted=False
            )
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .values_list("user_id", flat=True)
        )
        qs = (
            User.objects.filter(is_guest=True)
            .filter(stale_activity)
            .exclude(id__in=active_guest_ids)
        )
        deleted_count, _ = qs.delete()
        self.stdout.write(f"Deleted {deleted_count} stale guest user record(s).")
