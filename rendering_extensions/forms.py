from django import forms
from django.db import transaction
from django.db.models import Q
from django.utils.text import slugify

from .catalog import seal_artifacts, validate_requirements, validate_version_rule
from .compatibility import project_families
from .discovery import scan_extension_files
from .models import AtlasExtensionSelection, ExtensionFamily, ExtensionRelease


def style_fields(form):
    for field in form.fields.values():
        if isinstance(field.widget, forms.CheckboxInput):
            field.widget.attrs["class"] = "checkbox checkbox-primary checkbox-sm"
        elif isinstance(field.widget, forms.CheckboxSelectMultiple):
            continue
        else:
            field.widget.attrs["class"] = "textarea textarea-bordered w-full" if isinstance(field.widget, forms.Textarea) else "select select-bordered w-full" if isinstance(field.widget, forms.Select) else "input input-bordered w-full"


class StyledForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        style_fields(self)


class FamilyForm(StyledForm):
    class Meta:
        model = ExtensionFamily
        fields = ["name", "slug", "description", "upstream_url", "is_available"]
        labels = {"name": "Package name", "slug": "Internal identifier (optional)", "upstream_url": "Project website (optional)", "is_available": "Available to Atlases"}
        help_texts = {
            "name": 'The capability users will enable, for example "Create support". Addons and resource packs are attached in the next step.',
            "description": "Explain what this package adds to a rendered map.",
            "slug": "Generated from the package name when blank. This permanent identifier is used internally; it is not a folder path.",
            "upstream_url": "Optional link to the original project or documentation. This does not download or install files.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["slug"].required = False
        if self.instance.pk:
            self.fields["slug"].disabled = True

    def clean_slug(self):
        value = self.cleaned_data.get("slug")
        if value or self.instance.pk:
            return value
        base = slugify(self.cleaned_data.get("name", ""))[:50] or "extension"
        value, index = base, 2
        while ExtensionFamily.objects.filter(slug=value).exists():
            suffix = f"-{index}"
            value = base[:50 - len(suffix)] + suffix
            index += 1
        return value


class VersionRequirementField(forms.CharField):
    def clean(self, value):
        value = super().clean(value)
        if value and value[0].isdigit():
            value = "==" + value
        validate_version_rule(value)
        return value


class InstalledFileForm(forms.Form):
    selected = forms.BooleanField(required=False, label="Include")
    path = forms.ChoiceField(widget=forms.HiddenInput)
    order = forms.IntegerField(min_value=0, max_value=9999, label="Load order")

    def __init__(self, *args, files, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["path"].choices = [(path, path) for path in files]
        path = self.data.get(self.add_prefix("path")) if self.is_bound else self.initial.get("path")
        self.file_info = files.get(path, {"name": path, "path": path})
        style_fields(self)


class ModRequirementForm(forms.Form):
    identifier = forms.RegexField(r"^[a-z0-9_-]+$", label="Mod identifier", max_length=100)
    requirement = VersionRequirementField(required=False, label="Version requirement")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["identifier"].widget.attrs["placeholder"] = "create"
        self.fields["requirement"].widget.attrs["placeholder"] = "6.0.8 or >=6.0,<6.1"
        style_fields(self)


class PackageRequirementForm(forms.Form):
    package = forms.ModelChoiceField(queryset=ExtensionFamily.objects.none(), label="Required package")
    requirement = VersionRequirementField(required=False, label="Release requirement")

    def __init__(self, *args, family, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["package"].queryset = ExtensionFamily.objects.exclude(pk=family.pk)
        style_fields(self)


class UniqueRequirementFormSet(forms.BaseFormSet):
    def clean(self):
        if any(self.errors):
            return
        seen = set()
        for form in self.forms:
            values = form.cleaned_data
            if not values or values.get("DELETE"):
                continue
            key = values.get("identifier") or values.get("package")
            if key in seen:
                raise forms.ValidationError("Each mod or package can appear only once.")
            seen.add(key)


InstalledFileFormSet = forms.formset_factory(InstalledFileForm, extra=0)
ModRequirementFormSet = forms.formset_factory(ModRequirementForm, formset=UniqueRequirementFormSet, extra=1, can_delete=True)
PackageRequirementFormSet = forms.formset_factory(PackageRequirementForm, formset=UniqueRequirementFormSet, extra=1, can_delete=True)


class ReleaseForm(StyledForm):
    bluemap_requirement = VersionRequirementField(required=False, label="BlueMap version", help_text="An exact version such as 5.22, a range such as >=5.22,<5.24, or blank if unknown.")
    minecraft_requirement = VersionRequirementField(required=False, label="Minecraft version", help_text="For example 1.20.1 or ==1.20.*. Leave blank if unknown.")
    loaders = forms.MultipleChoiceField(required=False, choices=[("forge", "Forge"), ("neoforge", "NeoForge"), ("fabric", "Fabric"), ("quilt", "Quilt")], widget=forms.CheckboxSelectMultiple, label="Supported mod loaders", help_text="Leave all unchecked if no loader requirement is known.")
    conflicting_packages = forms.ModelMultipleChoiceField(queryset=ExtensionFamily.objects.none(), required=False, widget=forms.CheckboxSelectMultiple, label="Conflicting packages")

    class Meta:
        model = ExtensionRelease
        fields = ["version", "notes", "tested_combinations", "is_available"]
        labels = {"version": "Release label", "notes": "Coverage and limitations", "tested_combinations": "Tested combinations (optional)", "is_available": "Available for selection"}
        help_texts = {
            "version": "A version for this package's collection of files, for example 1.0.0. It does not need to match any individual addon version. A saved release cannot be edited; create a new revision for changes.",
            "tested_combinations": "Only list environments you have actually checked. Detected addon versions do not establish Minecraft or mod compatibility.",
        }

    def __init__(self, *args, family, inventory=None, folder=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.instance.family = family
        self.inventory = inventory if inventory is not None else scan_extension_files()
        self.files = {item["path"]: item for item in self.inventory["files"]}
        data = self.data if self.is_bound else None
        self.file_forms = InstalledFileFormSet(data, prefix="files", initial=[
            {"path": path, "order": index * 10, "selected": folder is not None and item["folder"] == folder}
            for index, (path, item) in enumerate(self.files.items())
        ], form_kwargs={"files": self.files})
        self.mod_forms = ModRequirementFormSet(data, prefix="mods")
        self.package_forms = PackageRequirementFormSet(data, prefix="packages", form_kwargs={"family": family})
        self.fields["conflicting_packages"].queryset = ExtensionFamily.objects.exclude(pk=family.pk)

    def clean(self):
        values = super().clean()
        valid = all([self.file_forms.is_valid(), self.mod_forms.is_valid(), self.package_forms.is_valid()])
        if not valid:
            self.add_error(None, "Review the file selections and requirement rows below.")
        if ExtensionRelease.objects.filter(family=self.instance.family, version=values.get("version")).exists():
            self.add_error("version", "This release label is already registered. Choose a new version/revision.")
        if valid and not self.errors:
            artifacts = [{"path": row["path"], "kind": self.files[row["path"]]["kind"], "order": row["order"]}
                         for row in self.file_forms.cleaned_data if row.get("selected")]
            if len({item["path"] for item in artifacts}) != len(artifacts):
                self.add_error(None, "Select each installed file only once.")
                return values
            compatibility = {key: values[field] for key, field in (("bluemap", "bluemap_requirement"), ("minecraft", "minecraft_requirement")) if values.get(field)}
            if values.get("loaders"):
                compatibility["loaders"] = values["loaders"]
            mods = {row["identifier"]: row.get("requirement") or "*" for row in self.mod_forms.cleaned_data if row and not row.get("DELETE")}
            if mods:
                compatibility["mods"] = mods
            dependencies = {row["package"].slug: row.get("requirement") or "*" for row in self.package_forms.cleaned_data if row and not row.get("DELETE")}
            conflicts = list(values["conflicting_packages"].values_list("slug", flat=True))
            try:
                validate_requirements(compatibility, dependencies, conflicts)
                self.instance.artifacts = seal_artifacts(artifacts)
                self.instance.compatibility = compatibility
                self.instance.dependencies = dependencies
                self.instance.conflicts = conflicts
            except (forms.ValidationError, OSError) as exc:
                if isinstance(exc, OSError):
                    exc = forms.ValidationError("A selected file became unavailable. Scan again and review the selected files.")
                self.add_error(None, exc)
        return values


class AtlasExtensionsForm(forms.Form):
    def __init__(self, *args, atlas, **kwargs):
        super().__init__(*args, **kwargs)
        self.atlas = atlas
        self.current = {item.family_id: item.release_id for item in atlas.extension_selections.all()}
        self.allowed = set(project_families(atlas.project).values_list("pk", flat=True))
        families = ExtensionFamily.objects.filter(Q(pk__in=self.allowed) | Q(pk__in=self.current)).order_by("name")
        self.families = list(families)
        for family in self.families:
            releases = family.releases.filter(Q(is_available=True, family_id__in=self.allowed) | Q(pk=self.current.get(family.pk)))
            field = forms.ChoiceField(
                label=family.name, required=False,
                choices=[("", "Disabled on this Atlas")] + [(str(release.pk), f"{release.version}" + (" (unavailable)" if not release.is_available or family.pk not in self.allowed else "")) for release in releases],
                initial=str(self.current.get(family.pk, "")), help_text=family.description,
                widget=forms.Select(attrs={"class": "select select-bordered w-full"}),
            )
            self.fields[f"extension_{family.pk}"] = field

    def clean(self):
        values = super().clean()
        if any(key.startswith("extension_") and key not in self.fields for key in self.data):
            raise forms.ValidationError("An extension outside this Project's catalog was submitted.")
        for family in self.families:
            key = f"extension_{family.pk}"
            if values.get(key):
                release_id = int(values[key])
                if release_id != self.current.get(family.pk) and not ExtensionRelease.objects.filter(
                    pk=release_id, family_id=family.pk, family_id__in=self.allowed, is_available=True,
                ).exists():
                    self.add_error(key, "This release is unavailable for new selections.")
        return values

    @transaction.atomic
    def save(self):
        from projects.models import Atlas, Render

        Atlas.objects.select_for_update().get(pk=self.atlas.pk)
        selected = set()
        for family in self.families:
            value = self.cleaned_data.get(f"extension_{family.pk}")
            if value:
                selected.add(family.pk)
                AtlasExtensionSelection.objects.update_or_create(
                    atlas=self.atlas, family=family, defaults={"release_id": int(value)},
                )
        self.atlas.extension_selections.exclude(family_id__in=selected).delete()
        through = Render.disabled_extensions.through
        through.objects.filter(render__atlas=self.atlas).exclude(extensionfamily_id__in=selected).delete()

