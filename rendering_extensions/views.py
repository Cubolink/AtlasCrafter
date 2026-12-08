from pathlib import PurePosixPath
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST, require_http_methods

from projects.permissions import can_manage_project
from projects.views import get_visible_atlas_or_404
from .compatibility import selection_plan, suggested_families
from .forms import AtlasExtensionsForm, FamilyForm, ReleaseForm
from .discovery import scan_extension_files
from .deletion import delete_extension_family, delete_extension_release, family_deletion_reasons, release_deletion_reasons
from .models import ExtensionFamily, ExtensionRelease


def superuser(user):
    return user.is_authenticated and user.is_superuser


@login_required
@user_passes_test(superuser)
def catalog(request):
    inventory = scan_extension_files() if request.GET.get("scan") else None
    families = list(ExtensionFamily.objects.prefetch_related("releases"))
    groups = {}
    registered = {artifact["path"] for family in families for release in family.releases.all() for artifact in release.artifacts}
    for item in inventory["files"] if inventory else []:
        item["registered"] = item["path"] in registered
        group = groups.setdefault(item["folder"], {"folder": item["folder"], "files": []})
        group["files"].append(item)
    return render(request, "rendering_extensions/catalog.html", {
        "families": families,
        "inventory": inventory, "file_groups": list(groups.values()),
    })


@login_required
@user_passes_test(superuser)
def family_form(request, family_id=None):
    family = get_object_or_404(ExtensionFamily, pk=family_id) if family_id else None
    folder = request.GET.get("folder")
    initial = {}
    if folder is not None and not family:
        inventory = scan_extension_files()
        if any(item["folder"] == folder for item in inventory["files"]):
            parts = PurePosixPath(folder).parts
            name = parts[-2] if len(parts) >= 2 and parts[-1][:1].isdigit() else parts[-1] if parts else ""
            initial["name"] = name.replace("-", " ").replace("_", " ").title()
        else:
            folder = None
    form = FamilyForm(request.POST if request.method == "POST" else None, instance=family, initial=initial)
    if request.method == "POST" and form.is_valid():
        package = form.save()
        if family:
            messages.success(request, "Extension package updated.")
            return redirect("extension_catalog")
        messages.success(request, "Package created. Choose the files and requirements for its first release.")
        url = reverse("extension_release_create", args=[package.pk])
        return redirect(url + ("?" + urlencode({"folder": folder}) if folder is not None else ""))
    return render(request, "rendering_extensions/catalog_form.html", {
        "form": form, "title": "Edit Extension Package" if family else "Create Extension Package", "editing": bool(family),
    })


@login_required
@user_passes_test(superuser)
def release_form(request, family_id):
    family = get_object_or_404(ExtensionFamily, pk=family_id)
    folder = request.GET.get("folder")
    inventory = scan_extension_files()
    initial = {}
    if folder and any(item["folder"] == folder for item in inventory["files"]):
        label = PurePosixPath(folder).name
        if label[:1].isdigit():
            initial["version"] = label[:80]
    form = ReleaseForm(request.POST if request.method == "POST" else None, family=family, inventory=inventory, folder=folder, initial=initial)
    if request.method == "POST" and form.is_valid():
        try:
            with transaction.atomic():
                form.save()
        except (ValidationError, OSError) as exc:
            form.add_error(None, exc if isinstance(exc, ValidationError) else "The artifact files became unavailable. Check the catalog directory and try again.")
        except IntegrityError:
            form.add_error("version", "This release was already registered. Choose another version/revision.")
        else:
            messages.success(request, "Release registered. Its artifacts and requirements are now immutable.")
            return redirect("extension_catalog")
    return render(request, "rendering_extensions/release_form.html", {
        "form": form, "family": family, "title": f"Register {family.name} Release", "inventory": inventory,
    })


@login_required
@user_passes_test(superuser)
@require_POST
def toggle_release(request, release_id):
    release = get_object_or_404(ExtensionRelease, pk=release_id)
    release.is_available = not release.is_available
    release.save(update_fields=["is_available"])
    messages.success(request, "Release availability updated. Existing running or paused jobs keep their saved selection.")
    return redirect("extension_catalog")


@login_required
@user_passes_test(superuser)
@require_http_methods(["GET", "POST"])
def delete_family(request, family_id):
    family = get_object_or_404(ExtensionFamily, pk=family_id)
    return delete_catalog_entry(request, family, is_package=True)


@login_required
@user_passes_test(superuser)
@require_http_methods(["GET", "POST"])
def delete_release(request, release_id):
    release = get_object_or_404(ExtensionRelease.objects.select_related("family"), pk=release_id)
    return delete_catalog_entry(request, release, is_package=False)


def delete_catalog_entry(request, entry, *, is_package):
    reasons_for = family_deletion_reasons if is_package else release_deletion_reasons
    status = 200
    if request.method == "POST":
        try:
            if is_package:
                delete_extension_family(entry)
            else:
                delete_extension_release(entry)
        except ValidationError as exc:
            reasons = exc.messages
            status = 409
        except IntegrityError:
            reasons = reasons_for(entry) or ["This entry acquired another reference. Reload to review its usage before deleting."]
            status = 409
        else:
            messages.success(request, f'{"Package" if is_package else "Release"} "{entry}" deleted.')
            return redirect("extension_catalog")
    else:
        reasons = reasons_for(entry)
    return render(request, "rendering_extensions/confirm_delete.html", {
        "entry": entry, "is_package": is_package, "reasons": reasons,
        "release_count": entry.releases.count() if is_package else 0,
    }, status=status)


@login_required
def atlas_extensions(request, atlas_id):
    atlas = get_visible_atlas_or_404(request, atlas_id)
    manageable = can_manage_project(request.user, atlas.project)
    if request.method == "POST" and not manageable:
        raise PermissionDenied("You cannot configure this Atlas's extensions.")
    form = AtlasExtensionsForm(request.POST or None, atlas=atlas)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, "Atlas extensions saved. Rebuild existing affected maps to apply the changes.")
        return redirect("atlas_extensions", atlas_id=atlas.pk)
    return render(request, "rendering_extensions/atlas.html", {
        "atlas": atlas, "project": atlas.project, "form": form, "can_manage_project": manageable,
        "selections": atlas.extension_selections.select_related("family", "release"),
        "suggestions": suggested_families(atlas) if manageable else [],
        "render_plans": [{"render": item, "plan": selection_plan(item)} for item in atlas.renders.filter(is_enabled=True)],
    })

