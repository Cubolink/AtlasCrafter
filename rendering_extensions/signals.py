from django.db.models.signals import pre_delete
from django.dispatch import receiver

from .deletion import family_deletion_reasons, release_deletion_reasons, require_unused
from .models import ExtensionFamily, ExtensionRelease


@receiver(pre_delete, sender=ExtensionFamily)
def protect_used_family(sender, instance, **kwargs):
    require_unused(family_deletion_reasons(instance))


@receiver(pre_delete, sender=ExtensionRelease)
def protect_used_release(sender, instance, **kwargs):
    require_unused(release_deletion_reasons(instance))
