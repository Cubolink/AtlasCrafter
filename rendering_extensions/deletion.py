"""Protect catalog references while allowing unused packages and releases to be removed."""

from django.core.exceptions import ValidationError
from django.db import transaction

from projects.models import Project, Render
from renders.models import RenderJob
from .models import AtlasExtensionSelection, ExtensionFamily, ExtensionRelease


def active_job_reasons(*, release=None, family=None):
    statuses = [RenderJob.Status.QUEUED, RenderJob.Status.RUNNING, RenderJob.Status.PAUSING,
                RenderJob.Status.PAUSED, RenderJob.Status.STOPPING]
    release_ids = {release.pk} if release else set(family.releases.values_list("pk", flat=True))
    reasons = []
    for job in RenderJob.objects.filter(status__in=statuses).only("pk", "status", "execution_snapshot"):
        frozen = (job.execution_snapshot or {}).get("extensions", {}).get("releases", [])
        if any(item.get("id") in release_ids or (family is not None and
               (item.get("family_id") == family.pk or item.get("family") == family.slug)) for item in frozen):
            reasons.append(f"Needed by render job #{job.pk} ({job.get_status_display()}).")
    return reasons


def selection_reasons(selections):
    return [f'Selected by Atlas "{item.atlas.display_name}" in Project "{item.atlas.project.name}".'
            for item in selections.select_related("atlas__project")]


def release_deletion_reasons(release):
    return selection_reasons(AtlasExtensionSelection.objects.filter(release=release)) + active_job_reasons(release=release)


def family_deletion_reasons(family):
    reasons = selection_reasons(AtlasExtensionSelection.objects.filter(family=family))
    reasons.extend(f'Listed in the extension policy of Project "{name}".'
                   for name in Project.objects.filter(allowed_extensions=family).values_list("name", flat=True))
    reasons.extend(f'Listed in the exclusions of Render "{name}".'
                   for name in Render.objects.filter(disabled_extensions=family).values_list("display_name", flat=True))
    for other in ExtensionRelease.objects.exclude(family=family).select_related("family"):
        if family.slug in other.dependencies:
            reasons.append(f'Required by package "{other.family.name}", release {other.version}.')
        elif family.slug in other.conflicts:
            reasons.append(f'Referenced as a conflict by package "{other.family.name}", release {other.version}.')
    return reasons + active_job_reasons(family=family)


def require_unused(reasons):
    if reasons:
        raise ValidationError(reasons)


@transaction.atomic
def delete_extension_release(release):
    release = ExtensionRelease.objects.select_for_update().get(pk=release.pk)
    require_unused(release_deletion_reasons(release))
    return release.delete()


@transaction.atomic
def delete_extension_family(family):
    family = ExtensionFamily.objects.select_for_update().get(pk=family.pk)
    releases = list(family.releases.select_for_update().order_by("pk"))
    require_unused(family_deletion_reasons(family))
    for release in releases:
        require_unused(release_deletion_reasons(release))
    # All checks run before deleting any rows; failures roll back the entire operation.
    family.releases.all().delete()
    return family.delete()
