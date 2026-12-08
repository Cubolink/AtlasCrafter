import json
import re
from decimal import Decimal
from pathlib import Path

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Q

from accounts.models import ProjectMembership
from .models import (
    Atlas,
    Marker,
    MarkerSet,
    MinecraftResourceSource,
    Project,
    Render,
    WorldFolder,
)
from .markers import format_number
from .world_discovery import detect_dimensions, world_folder_exists


RENDER_BASIC_FIELDS = [
    "display_name",
    "dimension",
    "custom_dimension",
    "perspective_preset",
    "sorting",
    "is_enabled",
]
RENDER_ADVANCED_FIELDS = [
    "storage_profile",
    "start_x",
    "start_y",
    "start_z",
    "sky_color",
    "void_color",
    "sky_light",
    "ambient_light",
    "remove_caves_below_y",
    "cave_detection_ocean_floor",
    "cave_detection_uses_block_light",
    "min_inhabited_time",
    "render_edges",
    "edge_light_strength",
    "enable_perspective_view",
    "enable_flat_view",
    "enable_free_flight_view",
    "enable_hires",
    "ignore_missing_light_data",
    "render_mask_type",
    "render_mask_subtract",
    "render_mask_min_x",
    "render_mask_max_x",
    "render_mask_min_y",
    "render_mask_max_y",
    "render_mask_min_z",
    "render_mask_max_z",
    "render_mask_center_x",
    "render_mask_center_z",
    "render_mask_radius",
]
RENDER_RESOURCE_FIELDS = [
    "resource_mode",
    "resource_source",
    "custom_mods_path",
    "minecraft_version_override",
]

RENDER_MASK_TYPES = [
    ("none", "No mask"),
    ("box", "Box"),
    ("circle", "Circle"),
]

RENDER_PRESET_DEFAULTS = {
    Render.PerspectivePreset.DAY: {
        "sky_color": "#7dabff",
        "void_color": "#000000",
        "sky_light": "1.00",
        "ambient_light": "0.00",
        "remove_caves_below_y": 55,
        "cave_detection_ocean_floor": -5,
        "cave_detection_uses_block_light": False,
        "render_edges": True,
        "edge_light_strength": 8,
        "enable_perspective_view": True,
        "enable_flat_view": True,
        "enable_free_flight_view": True,
        "enable_hires": True,
    },
    Render.PerspectivePreset.NIGHT: {
        "sky_color": "#1d2b53",
        "void_color": "#000000",
        "sky_light": "0.25",
        "ambient_light": "0.05",
        "remove_caves_below_y": 55,
        "cave_detection_ocean_floor": -5,
        "cave_detection_uses_block_light": False,
        "render_edges": True,
        "edge_light_strength": 8,
        "enable_perspective_view": True,
        "enable_flat_view": True,
        "enable_free_flight_view": True,
        "enable_hires": True,
    },
    Render.PerspectivePreset.CAVE: {
        "sky_color": "#0f172a",
        "void_color": "#000000",
        "sky_light": "0.00",
        "ambient_light": "0.50",
        "remove_caves_below_y": -10000,
        "cave_detection_ocean_floor": 10000,
        "cave_detection_uses_block_light": True,
        "render_edges": True,
        "edge_light_strength": 4,
        "enable_perspective_view": True,
        "enable_flat_view": False,
        "enable_free_flight_view": True,
        "enable_hires": True,
    },
    Render.PerspectivePreset.FLAT: {
        "sky_color": "#7dabff",
        "void_color": "#000000",
        "sky_light": "1.00",
        "ambient_light": "0.00",
        "remove_caves_below_y": 55,
        "cave_detection_ocean_floor": -5,
        "cave_detection_uses_block_light": False,
        "render_edges": True,
        "edge_light_strength": 8,
        "enable_perspective_view": False,
        "enable_flat_view": True,
        "enable_free_flight_view": False,
        "enable_hires": True,
    },
}

RENDER_PRESET_SUMMARIES = {
    Render.PerspectivePreset.DAY: "Balanced daylight defaults with all viewer modes enabled.",
    Render.PerspectivePreset.NIGHT: "Darker sky and low ambient light for night-style maps.",
    Render.PerspectivePreset.CAVE: "Brighter cave interiors and cave-focused view defaults.",
    Render.PerspectivePreset.FLAT: "Top-down map defaults with perspective and free-flight disabled.",
    Render.PerspectivePreset.CUSTOM: "Leaves the advanced fields exactly as you set them.",
}

RENDER_PRESET_DECIMAL_FIELDS = {"sky_light", "ambient_light"}


def apply_render_preset_defaults(render: Render) -> None:
    defaults = RENDER_PRESET_DEFAULTS.get(render.perspective_preset, {})
    for field_name, value in defaults.items():
        if field_name in RENDER_PRESET_DECIMAL_FIELDS:
            value = Decimal(value)
        setattr(render, field_name, value)


class AtlasCreateForm(forms.ModelForm):
    class Meta:
        model = Atlas
        fields = ["world_folder", "display_name", "notes"]

    def __init__(self, *args, project: Project, **kwargs):
        super().__init__(*args, **kwargs)
        self.project = project
        self.fields["world_folder"].queryset = project.visible_worlds.filter(is_active=True)
        self.fields["world_folder"].empty_label = "Select a visible world folder"

    def save(self, commit=True):
        atlas = super().save(commit=False)
        atlas.project = self.project
        if commit:
            atlas.save()
        return atlas


class ProjectManageForm(forms.ModelForm):
    visible_worlds = forms.ModelMultipleChoiceField(
        queryset=WorldFolder.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    class Meta:
        model = Project
        fields = [
            "name",
            "description",
            "owner_team",
            "is_active",
            "default_bluemap_profile",
            "visible_worlds",
            "restrict_extensions",
            "allowed_extensions",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["is_active"].label = "Active (not archived)"
        self.fields["restrict_extensions"].label = "Restrict available rendering extensions"
        self.fields["allowed_extensions"].widget = forms.CheckboxSelectMultiple()
        self.fields["allowed_extensions"].help_text = "Used only when restricted. Choose extension families; Atlases choose their versions."
        if self.instance.pk:
            self.fields["visible_worlds"].queryset = WorldFolder.objects.filter(
                Q(is_active=True) | Q(visible_in_projects=self.instance),
            ).distinct().order_by("display_name")
            self.fields["visible_worlds"].initial = self.instance.visible_worlds.all()
        else:
            self.fields["visible_worlds"].queryset = WorldFolder.objects.filter(
                is_active=True,
            ).order_by("display_name")

    def save(self, commit=True):
        if commit:
            project = super().save(commit=True)
            project.visible_worlds.set(self.cleaned_data["visible_worlds"])
            return project
        return super().save(commit=False)


class WorldFolderForm(forms.ModelForm):
    class Meta:
        model = WorldFolder
        fields = [
            "display_name",
            "source_path",
            "default_resource_source",
            "is_active",
            "notes",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["default_resource_source"].queryset = MinecraftResourceSource.objects.filter(
            is_active=True
        )
        self.fields["default_resource_source"].required = False
        self.fields["default_resource_source"].help_text = (
            "Optional mod resources used by default for Renders of this world."
        )

    def clean_source_path(self):
        source_path = Path(self.cleaned_data["source_path"]).expanduser().resolve()
        if self.cleaned_data.get("is_active", True) and not (source_path / "level.dat").is_file():
            raise forms.ValidationError("This folder does not contain level.dat.")
        return str(source_path)

    def save(self, commit=True):
        world = super().save(commit=False)
        if world_folder_exists(world):
            world.detected_dimensions = detect_dimensions(Path(world.source_path))
        if commit:
            world.save()
        return world


class MinecraftResourceSourceForm(forms.ModelForm):
    class Meta:
        model = MinecraftResourceSource
        fields = [
            "display_name",
            "root_path",
            "mods_path",
            "minecraft_version",
            "mod_loader",
            "load_mod_resources_by_default",
            "auto_detect",
            "is_active",
            "notes",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["root_path"].help_text = (
            "Folder containing this server, modpack, or Minecraft instance."
        )
        self.fields["mods_path"].help_text = "Folder containing the mod JAR files."
        self.fields["minecraft_version"].help_text = "Version passed to BlueMap, such as 1.20.1."
        self.fields["auto_detect"].help_text = (
            "Refresh detected paths, version, and loader during source scans."
        )
        for field_name in ["load_mod_resources_by_default", "auto_detect", "is_active"]:
            self.fields[field_name].widget.attrs["class"] = "toggle toggle-primary"

    def clean_root_path(self):
        return validate_resource_path(self.cleaned_data["root_path"], "Resource root")

    def clean_mods_path(self):
        value = self.cleaned_data.get("mods_path", "").strip()
        if not value:
            return ""
        path = validate_resource_path(value, "Mods folder")
        if not any(Path(path).glob("*.jar")):
            raise forms.ValidationError("This folder does not contain any mod JAR files.")
        return path

    def clean_minecraft_version(self):
        version = self.cleaned_data.get("minecraft_version", "").strip()
        if version and not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version):
            raise forms.ValidationError("Enter a Minecraft version such as 1.20.1.")
        return version

    def save(self, commit=True):
        source = super().save(commit=False)
        if not source.pk:
            source.source_type = MinecraftResourceSource.SourceType.CUSTOM
            source.is_detected = False
            source.auto_detect = False
        if commit:
            source.save()
        return source


class AtlasEditForm(forms.ModelForm):
    class Meta:
        model = Atlas
        fields = ["display_name", "notes", "is_active"]


class RenderCreateForm(forms.ModelForm):
    class Meta:
        model = Render
        fields = [
            "display_name",
            "dimension",
            "custom_dimension",
            "perspective_preset",
            "sorting",
        ]

    def __init__(self, *args, atlas: Atlas, **kwargs):
        super().__init__(*args, **kwargs)
        self.atlas = atlas
        self.fields["dimension"].initial = Render.Dimension.OVERWORLD
        self.fields["perspective_preset"].initial = Render.PerspectivePreset.DAY
        apply_render_form_attrs(self.fields)

    def save(self, commit=True):
        render = super().save(commit=False)
        render.atlas = self.atlas
        apply_render_preset_defaults(render)
        if commit:
            render.save()
        return render


class RenderEditForm(forms.ModelForm):
    start_x = forms.IntegerField(required=False, label="Start X")
    start_y = forms.IntegerField(required=False, label="Start Y")
    start_z = forms.IntegerField(required=False, label="Start Z")
    render_mask_type = forms.ChoiceField(
        choices=RENDER_MASK_TYPES,
        required=False,
        label="Render mask type",
    )
    render_mask_subtract = forms.BooleanField(
        required=False,
        label="Subtract mask",
    )
    render_mask_min_x = forms.IntegerField(required=False, label="Min X")
    render_mask_max_x = forms.IntegerField(required=False, label="Max X")
    render_mask_min_y = forms.IntegerField(required=False, label="Min Y")
    render_mask_max_y = forms.IntegerField(required=False, label="Max Y")
    render_mask_min_z = forms.IntegerField(required=False, label="Min Z")
    render_mask_max_z = forms.IntegerField(required=False, label="Max Z")
    render_mask_center_x = forms.IntegerField(required=False, label="Center X")
    render_mask_center_z = forms.IntegerField(required=False, label="Center Z")
    render_mask_radius = forms.IntegerField(required=False, min_value=1, label="Radius")

    class Meta:
        model = Render
        fields = [
            *RENDER_BASIC_FIELDS,
            *RENDER_RESOURCE_FIELDS,
            "storage_profile",
            "sky_color",
            "void_color",
            "sky_light",
            "ambient_light",
            "remove_caves_below_y",
            "cave_detection_ocean_floor",
            "cave_detection_uses_block_light",
            "min_inhabited_time",
            "render_edges",
            "edge_light_strength",
            "enable_perspective_view",
            "enable_flat_view",
            "enable_free_flight_view",
            "enable_hires",
            "ignore_missing_light_data",
            "disabled_extensions",
        ]

    def __init__(self, *args, allow_custom_paths=False, **kwargs):
        self.allow_custom_paths = allow_custom_paths
        super().__init__(*args, **kwargs)
        from rendering_extensions.models import ExtensionFamily
        self.fields["disabled_extensions"].queryset = ExtensionFamily.objects.filter(
            pk__in=self.instance.atlas.extension_selections.values("family_id"),
        ) if self.instance.atlas_id else ExtensionFamily.objects.none()
        self.fields["disabled_extensions"].widget = forms.CheckboxSelectMultiple()
        self.fields["disabled_extensions"].label = "Disable inherited extensions for this Render"
        apply_render_form_attrs(self.fields)
        self.fields["resource_source"].queryset = MinecraftResourceSource.objects.filter(
            is_active=True
        )
        self.fields["resource_mode"].required = False
        self.fields["resource_source"].required = False
        self.fields["resource_mode"].widget.attrs["data-resource-mode"] = ""
        self.fields["resource_source"].widget.attrs["data-resource-source"] = ""
        self.fields["custom_mods_path"].widget.attrs["data-custom-mods-path"] = ""
        self.fields["minecraft_version_override"].widget.attrs.update(
            {"placeholder": "For example, 1.20.1"}
        )
        self.fields["resource_mode"].help_text = (
            "Inherit the world default, disable mods, or choose another registered source."
        )
        self.fields["minecraft_version_override"].help_text = (
            "Leave blank to use the selected or inherited source version."
        )
        if not allow_custom_paths and self.instance.resource_mode == Render.ResourceMode.CUSTOM:
            self.fields["resource_mode"].disabled = True
            self.fields["custom_mods_path"].disabled = True
        elif not allow_custom_paths:
            self.fields["resource_mode"].choices = [
                choice
                for choice in self.fields["resource_mode"].choices
                if choice[0] != Render.ResourceMode.CUSTOM
            ]
        self.set_config_initials()
        for field_name in ["sky_color", "void_color"]:
            self.fields[field_name].widget.attrs.update(
                {
                    "pattern": r"^#[0-9a-fA-F]{6}$",
                    "placeholder": "#7dabff",
                    "data-color-value": "",
                }
            )
        for field_name in [
            "is_enabled",
            "cave_detection_uses_block_light",
            "render_edges",
            "enable_perspective_view",
            "enable_flat_view",
            "enable_free_flight_view",
            "enable_hires",
            "ignore_missing_light_data",
            "render_mask_subtract",
        ]:
            self.fields[field_name].widget.attrs["class"] = "toggle toggle-primary"
        self.fields["sky_light"].widget.attrs.update(
            {"min": "0", "max": "1", "step": "0.05", "data-range-value": ""}
        )
        self.fields["ambient_light"].widget.attrs.update(
            {"min": "0", "max": "1", "step": "0.05", "data-range-value": ""}
        )
        self.fields["edge_light_strength"].widget.attrs.update(
            {"min": "0", "max": "15", "step": "1", "data-range-value": ""}
        )
        self.fields["render_mask_type"].widget.attrs["data-render-mask-type"] = ""

    def set_config_initials(self):
        start_position = self.instance.start_position or {}
        self.fields["start_x"].initial = start_position.get("x")
        self.fields["start_y"].initial = start_position.get("y")
        self.fields["start_z"].initial = start_position.get("z")

        render_mask = self.instance.render_mask or []
        mask = render_mask[0] if render_mask else {}
        mask_type = mask.get("type", "box") if mask else "none"
        if mask_type not in {"box", "circle"}:
            mask_type = "none"
        self.fields["render_mask_type"].initial = mask_type
        self.fields["render_mask_subtract"].initial = mask.get("subtract", False)
        for field_name, mask_key in [
            ("render_mask_min_x", "min-x"),
            ("render_mask_max_x", "max-x"),
            ("render_mask_min_y", "min-y"),
            ("render_mask_max_y", "max-y"),
            ("render_mask_min_z", "min-z"),
            ("render_mask_max_z", "max-z"),
            ("render_mask_center_x", "center-x"),
            ("render_mask_center_z", "center-z"),
            ("render_mask_radius", "radius"),
        ]:
            self.fields[field_name].initial = mask.get(mask_key)

    def clean(self):
        cleaned_data = super().clean()
        resource_mode = cleaned_data.get("resource_mode") or Render.ResourceMode.INHERIT
        cleaned_data["resource_mode"] = resource_mode
        if resource_mode == Render.ResourceMode.SOURCE and not cleaned_data.get("resource_source"):
            self.add_error("resource_source", "Choose a registered resource source.")
        if resource_mode == Render.ResourceMode.CUSTOM:
            if not self.allow_custom_paths:
                self.add_error("resource_mode", "Only superadministrators can use custom paths.")
            custom_path = cleaned_data.get("custom_mods_path", "").strip()
            if not custom_path:
                self.add_error("custom_mods_path", "Enter the folder containing the mod JAR files.")
            else:
                try:
                    cleaned_data["custom_mods_path"] = validate_resource_path(
                        custom_path,
                        "Custom mods folder",
                    )
                except forms.ValidationError as exc:
                    self.add_error("custom_mods_path", exc)
                else:
                    if not any(Path(cleaned_data["custom_mods_path"]).glob("*.jar")):
                        self.add_error(
                            "custom_mods_path",
                            "This folder does not contain any mod JAR files.",
                        )
        version = cleaned_data.get("minecraft_version_override", "").strip()
        if version and not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version):
            self.add_error(
                "minecraft_version_override",
                "Enter a Minecraft version such as 1.20.1.",
            )
        mask_type = cleaned_data.get("render_mask_type")
        if mask_type not in {"box", "circle"}:
            cleaned_data["render_mask_type"] = "none"
            return cleaned_data
        if mask_type == "circle":
            for field_name in ["render_mask_center_x", "render_mask_center_z", "render_mask_radius"]:
                if cleaned_data.get(field_name) is None:
                    self.add_error(field_name, "Circle masks require center X, center Z, and radius.")
        return cleaned_data

    def save(self, commit=True):
        render = super().save(commit=False)
        if render.resource_mode != Render.ResourceMode.SOURCE:
            render.resource_source = None
        if render.resource_mode != Render.ResourceMode.CUSTOM:
            render.custom_mods_path = ""
        render.start_position = self.build_start_position()
        render.render_mask = self.build_render_mask()
        if commit:
            render.save()
            self.save_m2m()
        return render

    def build_start_position(self):
        start_position = {}
        for field_name, key in [("start_x", "x"), ("start_y", "y"), ("start_z", "z")]:
            value = self.cleaned_data.get(field_name)
            if value is not None:
                start_position[key] = value
        return start_position

    def build_render_mask(self):
        mask_type = self.cleaned_data.get("render_mask_type")
        if mask_type not in {"box", "circle"}:
            return []

        mask = {"type": mask_type}
        if self.cleaned_data.get("render_mask_subtract"):
            mask["subtract"] = True

        if mask_type == "box":
            for field_name, key in [
                ("render_mask_min_x", "min-x"),
                ("render_mask_max_x", "max-x"),
                ("render_mask_min_y", "min-y"),
                ("render_mask_max_y", "max-y"),
                ("render_mask_min_z", "min-z"),
                ("render_mask_max_z", "max-z"),
            ]:
                value = self.cleaned_data.get(field_name)
                if value is not None:
                    mask[key] = value
        elif mask_type == "circle":
            for field_name, key in [
                ("render_mask_center_x", "center-x"),
                ("render_mask_center_z", "center-z"),
                ("render_mask_radius", "radius"),
                ("render_mask_min_y", "min-y"),
                ("render_mask_max_y", "max-y"),
            ]:
                value = self.cleaned_data.get(field_name)
                if value is not None:
                    mask[key] = value

        return [mask]


def validate_resource_path(value: str, label: str) -> str:
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        raise forms.ValidationError(f"{label} does not exist or is not a folder.")

    allowed_roots = [
        Path(settings.SOURCE_WORLDS_DIR).resolve(),
        Path(settings.BLUEMAP_RESOURCE_SOURCES_DIR).resolve(),
    ]
    if not any(path == root or path.is_relative_to(root) for root in allowed_roots):
        raise forms.ValidationError(
            f"{label} must be inside SOURCE_WORLDS_DIR or BLUEMAP_RESOURCE_SOURCES_DIR."
        )
    return str(path)


def apply_render_form_attrs(fields):
    help_texts = {
        "display_name": "Name shown for this map in the BlueMap web viewer.",
        "dimension": "Choose a vanilla dimension, or Custom for a mod/datapack dimension key.",
        "custom_dimension": "Only used when Dimension is Custom. Example: minecraft:overworld or a mod/datapack key.",
        "perspective_preset": "Preset defaults for the advanced render fields. Custom keeps your manual values.",
        "sorting": "Lower numbers appear earlier in BlueMap map lists.",
        "is_enabled": "Disabled renders are hidden from normal project views and cannot be opened.",
        "storage_profile": "BlueMap storage config id. Leave blank to use the default file storage.",
        "start_x": "Optional map center X coordinate when the render is opened.",
        "start_y": "Optional map center Y coordinate when the render is opened.",
        "start_z": "Optional map center Z coordinate when the render is opened.",
        "sky_color": "Sky color used by the map, as a hex color.",
        "void_color": "Void/background color used by the map, as a hex color.",
        "sky_light": "Initial sky light strength in the viewer. 0 is dark, 1 is fully lit.",
        "ambient_light": "Base light applied everywhere. 0 is none, 1 is fully lit.",
        "remove_caves_below_y": "Below this Y level, BlueMap may remove cave faces that are not visible from above.",
        "cave_detection_ocean_floor": "Ocean-floor-relative Y offset where cave detection starts.",
        "cave_detection_uses_block_light": "Also use block light when deciding whether an area is a cave.",
        "min_inhabited_time": "Only render chunks players have spent at least this many ticks near.",
        "render_edges": "Render solid-looking edges where a render mask cuts the world.",
        "edge_light_strength": "Light level applied to rendered map edges. BlueMap expects 0 to 15.",
        "enable_perspective_view": "Enable BlueMap's 3D perspective view for this render.",
        "enable_flat_view": "Enable BlueMap's flat/top-down view for this render.",
        "enable_free_flight_view": "Enable free-flight camera mode for this render.",
        "enable_hires": "Enable high-resolution tiles. Disabling can reduce render time and storage size.",
        "ignore_missing_light_data": "Render chunks even when Minecraft light data is missing.",
        "render_mask_type": "Limit or subtract a coordinate area from this render.",
        "render_mask_subtract": "When enabled, BlueMap excludes the mask area instead of rendering only that area.",
        "render_mask_min_x": "Optional box minimum X coordinate.",
        "render_mask_max_x": "Optional box maximum X coordinate.",
        "render_mask_min_y": "Optional minimum Y coordinate.",
        "render_mask_max_y": "Optional maximum Y coordinate.",
        "render_mask_min_z": "Optional box minimum Z coordinate.",
        "render_mask_max_z": "Optional box maximum Z coordinate.",
        "render_mask_center_x": "Circle mask center X coordinate.",
        "render_mask_center_z": "Circle mask center Z coordinate.",
        "render_mask_radius": "Circle mask radius in blocks.",
    }
    for field_name, help_text in help_texts.items():
        if field_name in fields:
            fields[field_name].help_text = help_text

    fields["dimension"].widget.attrs["data-dimension-select"] = ""
    fields["perspective_preset"].widget.attrs["data-perspective-preset"] = ""
    fields["custom_dimension"].label = "Custom dimension key"
    fields["custom_dimension"].widget.attrs.update(
        {
            "placeholder": "modid:dimension_name",
            "data-custom-dimension": "",
        }
    )
    if "storage_profile" in fields:
        fields["storage_profile"].label = "Storage config id"
        fields["storage_profile"].widget.attrs["placeholder"] = "file"


class MarkerSetForm(forms.ModelForm):
    class Meta:
        model = MarkerSet
        fields = ["label", "sorting", "toggleable", "default_hidden"]
        help_texts = {
            "label": "Name shown for this group in BlueMap's marker menu.",
            "sorting": "Lower numbers appear earlier in the marker menu.",
            "toggleable": "Allow viewers to show or hide this entire marker set.",
            "default_hidden": "Start with this marker set hidden when a viewer opens the map.",
        }
        widgets = {
            "toggleable": forms.CheckboxInput(attrs={"class": "toggle toggle-primary"}),
            "default_hidden": forms.CheckboxInput(attrs={"class": "toggle toggle-primary"}),
        }


class BaseMarkerForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound and self.instance.pk:
            for field_name in ["position_x", "position_y", "position_z"]:
                self.initial[field_name] = format_number(getattr(self.instance, field_name))


class POIMarkerForm(BaseMarkerForm):
    class Meta:
        model = Marker
        fields = [
            "label",
            "detail",
            "position_x",
            "position_y",
            "position_z",
            "sorting",
            "listed",
            "min_distance",
            "max_distance",
        ]
        labels = {
            "detail": "Description",
            "position_x": "X",
            "position_y": "Y",
            "position_z": "Z",
            "listed": "Show in marker list",
            "min_distance": "Minimum visible distance",
            "max_distance": "Maximum visible distance",
        }
        help_texts = {
            "label": "Name shown on the map and in BlueMap's marker list.",
            "detail": "Plain text shown when the marker is selected. HTML is not accepted.",
            "sorting": "Lower numbers appear earlier within this marker set.",
            "listed": "Display this marker in BlueMap's searchable marker list.",
            "min_distance": "Optional closest camera distance at which the marker remains visible.",
            "max_distance": "Optional furthest camera distance at which the marker remains visible.",
        }
        widgets = {
            "detail": forms.Textarea(attrs={"rows": 4, "maxlength": 4000}),
            "position_x": forms.NumberInput(attrs={"step": "any"}),
            "position_y": forms.NumberInput(attrs={"step": "any"}),
            "position_z": forms.NumberInput(attrs={"step": "any"}),
            "listed": forms.CheckboxInput(attrs={"class": "toggle toggle-primary"}),
        }

    def clean_detail(self):
        return self.cleaned_data["detail"].strip()


class HTMLMarkerForm(BaseMarkerForm):
    class Meta:
        model = Marker
        fields = [
            "label",
            "position_x",
            "position_y",
            "position_z",
            "html_variant",
            "html_size",
            "html_symbol",
            "html_text_color",
            "html_background_color",
            "sorting",
            "listed",
            "min_distance",
            "max_distance",
        ]
        labels = {
            "position_x": "X",
            "position_y": "Y",
            "position_z": "Z",
            "html_variant": "Style",
            "html_size": "Size",
            "html_symbol": "Symbol",
            "html_text_color": "Text color",
            "html_background_color": "Background color (badge and sign)",
            "listed": "Show in marker list",
            "min_distance": "Minimum visible distance",
            "max_distance": "Maximum visible distance",
        }
        help_texts = {
            "label": "Text shown directly on the map and in BlueMap's marker list.",
            "html_variant": "Choose a server-designed appearance. HTML and CSS are never entered by users.",
            "sorting": "Lower numbers appear earlier within this marker set.",
            "listed": "Display this marker in BlueMap's searchable marker list.",
            "min_distance": "Optional closest camera distance at which the marker remains visible.",
            "max_distance": "Optional furthest camera distance at which the marker remains visible.",
        }
        widgets = {
            "position_x": forms.NumberInput(attrs={"step": "any"}),
            "position_y": forms.NumberInput(attrs={"step": "any"}),
            "position_z": forms.NumberInput(attrs={"step": "any"}),
            "html_variant": forms.Select(attrs={"data-html-marker-variant": ""}),
            "html_size": forms.Select(attrs={"data-html-marker-size": ""}),
            "html_symbol": forms.Select(attrs={"data-html-marker-symbol": ""}),
            "html_text_color": forms.TextInput(
                attrs={"type": "color", "data-html-marker-text-color": ""}
            ),
            "html_background_color": forms.TextInput(
                attrs={"type": "color", "data-html-marker-background-color": ""}
            ),
            "label": forms.TextInput(attrs={"data-html-marker-label": ""}),
            "listed": forms.CheckboxInput(attrs={"class": "toggle toggle-primary"}),
        }


class GeometryMarkerForm(BaseMarkerForm):
    vertices = forms.CharField(
        label="Vertices",
        widget=forms.HiddenInput(attrs={"data-geometry-value": ""}),
    )
    geometry_dimensions = ()
    minimum_vertices = 0
    maximum_vertices = 200

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.is_bound:
            geometry = self.instance.geometry if self.instance.pk else []
            self.initial["vertices"] = json.dumps(geometry)
        for field_name in ["line_opacity", "fill_opacity"]:
            if field_name in self.fields:
                self.fields[field_name].widget.attrs.update(
                    {"min": "0", "max": "1", "step": "0.05"}
                )

    def clean_vertices(self):
        raw_value = self.cleaned_data["vertices"]
        try:
            vertices = json.loads(raw_value)
        except (TypeError, ValueError) as exc:
            raise forms.ValidationError(
                "The vertex list could not be read. Try reloading the editor."
            ) from exc
        if not isinstance(vertices, list):
            raise forms.ValidationError("The vertex list must be a list of coordinates.")
        if len(vertices) < self.minimum_vertices:
            noun = "vertices" if self.minimum_vertices != 1 else "vertex"
            raise forms.ValidationError(
                f"Add at least {self.minimum_vertices} {noun} to define this marker."
            )
        if len(vertices) > self.maximum_vertices:
            raise forms.ValidationError(
                f"A marker can contain at most {self.maximum_vertices} vertices."
            )

        coordinate_field = forms.DecimalField(max_digits=14, decimal_places=3)
        normalized = []
        for index, vertex in enumerate(vertices, start=1):
            if not isinstance(vertex, dict):
                raise forms.ValidationError(f"Vertex {index} is not a coordinate.")
            point = {}
            for dimension in self.geometry_dimensions:
                try:
                    coordinate = coordinate_field.clean(vertex.get(dimension))
                except forms.ValidationError as exc:
                    raise forms.ValidationError(
                        f"Vertex {index} needs a valid {dimension.upper()} coordinate with up to 3 decimal places."
                    ) from exc
                point[dimension] = format_number(coordinate)
            normalized.append(point)
        return normalized

    def clean_detail(self):
        return self.cleaned_data["detail"].strip()

    def clean_link(self):
        return self.cleaned_data["link"].strip()

    def clean(self):
        cleaned_data = super().clean()
        if not cleaned_data.get("link"):
            cleaned_data["new_tab"] = False
        if (
            self.geometry_dimensions == ("x", "z")
            and "shape_min_y" in self.fields
            and cleaned_data.get("shape_min_y") is not None
            and cleaned_data.get("shape_max_y") is not None
            and cleaned_data["shape_max_y"] < cleaned_data["shape_min_y"]
        ):
            self.add_error("shape_max_y", "Top Y must be greater than or equal to bottom Y.")
        return cleaned_data

    def save(self, commit=True):
        marker = super().save(commit=False)
        geometry = self.cleaned_data["vertices"]
        marker.geometry = geometry
        marker.position_x = self.average_coordinate(geometry, "x")
        marker.position_z = self.average_coordinate(geometry, "z")
        if self.geometry_dimensions == ("x", "y", "z"):
            marker.position_y = self.average_coordinate(geometry, "y")
        elif "shape_min_y" in self.fields:
            marker.position_y = (
                self.cleaned_data["shape_min_y"] + self.cleaned_data["shape_max_y"]
            ) / Decimal("2")
            marker.position_y = marker.position_y.quantize(Decimal("0.001"))
        else:
            marker.position_y = self.cleaned_data["position_y"]
        if commit:
            marker.save()
        return marker

    @staticmethod
    def average_coordinate(geometry, dimension):
        average = sum(Decimal(point[dimension]) for point in geometry) / Decimal(len(geometry))
        return average.quantize(Decimal("0.001"))


GEOMETRY_COMMON_FIELDS = [
    "label",
    "detail",
    "vertices",
    "line_width",
    "line_color",
    "line_opacity",
    "depth_test",
    "link",
    "new_tab",
    "sorting",
    "listed",
    "min_distance",
    "max_distance",
]

GEOMETRY_LABELS = {
    "detail": "Description",
    "line_width": "Line width",
    "line_color": "Line color",
    "line_opacity": "Line opacity",
    "depth_test": "Hide behind terrain",
    "link": "Link",
    "new_tab": "Open link in a new tab",
    "listed": "Show in marker list",
    "min_distance": "Minimum visible distance",
    "max_distance": "Maximum visible distance",
}

GEOMETRY_HELP_TEXTS = {
    "label": "Name shown on the map and in BlueMap's marker list.",
    "detail": "Optional plain-text description. HTML is not accepted.",
    "line_width": "Width of the outline in screen pixels.",
    "depth_test": "Let terrain and buildings obscure the marker when they are in front of it.",
    "link": "Optional http or https link opened when the marker is selected.",
    "sorting": "Lower numbers appear earlier within this marker set.",
    "listed": "Display this marker in BlueMap's searchable marker list.",
}

GEOMETRY_WIDGETS = {
    "detail": forms.Textarea(attrs={"rows": 3, "maxlength": 4000}),
    "line_color": forms.TextInput(attrs={"type": "color"}),
    "fill_color": forms.TextInput(attrs={"type": "color"}),
    "depth_test": forms.CheckboxInput(attrs={"class": "toggle toggle-primary"}),
    "new_tab": forms.CheckboxInput(attrs={"class": "toggle toggle-primary"}),
    "listed": forms.CheckboxInput(attrs={"class": "toggle toggle-primary"}),
    "link": forms.URLInput(attrs={"placeholder": "https://example.com"}),
}


class LineMarkerForm(GeometryMarkerForm):
    geometry_dimensions = ("x", "y", "z")
    minimum_vertices = 2

    class Meta:
        model = Marker
        fields = GEOMETRY_COMMON_FIELDS
        labels = GEOMETRY_LABELS
        help_texts = GEOMETRY_HELP_TEXTS
        widgets = GEOMETRY_WIDGETS


class ShapeMarkerForm(GeometryMarkerForm):
    geometry_dimensions = ("x", "z")
    minimum_vertices = 3

    class Meta:
        model = Marker
        fields = [
            "label",
            "detail",
            "position_y",
            "vertices",
            "line_width",
            "line_color",
            "line_opacity",
            "fill_color",
            "fill_opacity",
            "depth_test",
            "link",
            "new_tab",
            "sorting",
            "listed",
            "min_distance",
            "max_distance",
        ]
        labels = {
            **GEOMETRY_LABELS,
            "position_y": "Y level",
            "fill_color": "Fill color",
            "fill_opacity": "Fill opacity",
        }
        help_texts = GEOMETRY_HELP_TEXTS
        widgets = {
            **GEOMETRY_WIDGETS,
            "position_y": forms.NumberInput(attrs={"step": "any"}),
        }


class ExtrudeMarkerForm(GeometryMarkerForm):
    geometry_dimensions = ("x", "z")
    minimum_vertices = 3

    class Meta:
        model = Marker
        fields = [
            "label",
            "detail",
            "shape_min_y",
            "shape_max_y",
            "vertices",
            "line_width",
            "line_color",
            "line_opacity",
            "fill_color",
            "fill_opacity",
            "depth_test",
            "link",
            "new_tab",
            "sorting",
            "listed",
            "min_distance",
            "max_distance",
        ]
        labels = {
            **GEOMETRY_LABELS,
            "shape_min_y": "Bottom Y",
            "shape_max_y": "Top Y",
            "fill_color": "Fill color",
            "fill_opacity": "Fill opacity",
        }
        help_texts = GEOMETRY_HELP_TEXTS
        widgets = {
            **GEOMETRY_WIDGETS,
            "shape_min_y": forms.NumberInput(attrs={"step": "any"}),
            "shape_max_y": forms.NumberInput(attrs={"step": "any"}),
        }


class ProjectUserAddForm(forms.Form):
    user_lookup = forms.CharField(
        label="Username or email",
        max_length=254,
        help_text="Enter an exact username or email for an existing user.",
    )

    def __init__(self, *args, project: Project, **kwargs):
        super().__init__(*args, **kwargs)
        self.project = project
        self.user = None

    def clean_user_lookup(self):
        lookup = self.cleaned_data["user_lookup"].strip()
        User = get_user_model()

        username_matches = list(User.objects.filter(username=lookup))
        if username_matches:
            user = username_matches[0]
        else:
            email_matches = list(User.objects.filter(email__iexact=lookup))
            if not email_matches:
                raise forms.ValidationError("No user exists with that username or email.")
            if len(email_matches) > 1:
                raise forms.ValidationError(
                    "Multiple users have that email. Use the exact username instead."
                )
            user = email_matches[0]

        if ProjectMembership.objects.filter(project=self.project, user=user).exists():
            raise forms.ValidationError("That user already has access to this Project.")

        self.user = user
        return lookup

    def save(self):
        return ProjectMembership.objects.create(
            project=self.project,
            user=self.user,
            role=ProjectMembership.Role.PROJECT_USER,
        )
