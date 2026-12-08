from django.apps import AppConfig


class RenderingExtensionsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "rendering_extensions"

    def ready(self):
        from . import signals  # noqa: F401

