"""
Collaboration app configuration.
"""

from django.apps import AppConfig


class CollaborationConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.collaboration"
    label = "collaboration"
    verbose_name = "Collaboration"
