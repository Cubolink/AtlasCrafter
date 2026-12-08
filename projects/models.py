import uuid
from decimal import Decimal
from pathlib import Path

from django.core.exceptions import ValidationError
from django.core.validators import (
    MaxLengthValidator,
    MaxValueValidator,
    MinValueValidator,
    RegexValidator,
    URLValidator,
)
from django.db import models
from django.urls import reverse
from django.utils.text import slugify


def generate_bluemap_map_id() -> str:
    return f"render-{uuid.uuid4()}"


def generate_marker_set_id() -> str:
    return f"marker-set-{uuid.uuid4()}"


def generate_marker_id() -> str:
    return f"marker-{uuid.uuid4()}"


hex_color_validator = RegexValidator(
    regex=r"^#[0-9a-fA-F]{6}$",
    message="Enter a hex color like #7dabff.",
)


class TimeStampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class MinecraftResourceSource(TimeStampedModel):
    class SourceType(models.TextChoices):
        SERVER = "server", "Server"
        MODPACK = "modpack", "Modpack or client instance"
        CUSTOM = "custom", "Custom path"

    class ModLoader(models.TextChoices):
        FORGE = "forge", "Forge"
        NEOFORGE = "neoforge", "NeoForge"
        FABRIC = "fabric", "Fabric"
        QUILT = "quilt", "Quilt"
        UNKNOWN = "unknown", "Unknown"

    display_name = models.CharField(max_length=160)
    root_path = models.CharField(max_length=1024, unique=True)
    mods_path = models.CharField(max_length=1024, blank=True)
    minecraft_version = models.CharField(max_length=40, blank=True)
    mod_loader = models.CharField(
        max_length=20,
        choices=ModLoader.choices,
        default=ModLoader.UNKNOWN,
    )
    source_type = models.CharField(
        max_length=20,
        choices=SourceType.choices,
        default=SourceType.CUSTOM,
    )
    load_mod_resources_by_default = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)
    is_detected = models.BooleanField(default=False)
    auto_detect = models.BooleanField(default=True)
    last_scanned_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["display_name"]

    def __str__(self) -> str:
        details = [self.get_mod_loader_display()]
        if self.minecraft_version:
            details.append(self.minecraft_version)
        return f"{self.display_name} ({' '.join(details)})"

    @property
    def mod_file_count(self) -> int:
        mods_path = Path(self.mods_path) if self.mods_path else None
        if mods_path is None or not mods_path.is_dir():
            return 0
        return len(list(mods_path.glob("*.jar")))


class MinecraftServer(TimeStampedModel):
    display_name = models.CharField(max_length=160)
    root_path = models.CharField(max_length=1024, unique=True)
    resource_source = models.OneToOneField(
        MinecraftResourceSource,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="minecraft_server",
    )
    is_active = models.BooleanField(default=True)
    last_scanned_at = models.DateTimeField(null=True, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["display_name"]

    def __str__(self) -> str:
        return self.display_name


class WorldFolder(TimeStampedModel):
    display_name = models.CharField(max_length=160)
    source_path = models.CharField(max_length=1024, unique=True)
    detected_dimensions = models.JSONField(default=list, blank=True)
    minecraft_server = models.ForeignKey(
        MinecraftServer,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="worlds",
    )
    default_resource_source = models.ForeignKey(
        MinecraftResourceSource,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="worlds",
    )
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["display_name"]

    def __str__(self) -> str:
        return self.display_name


class Project(TimeStampedModel):
    name = models.CharField(max_length=160)
    slug = models.SlugField(max_length=180, unique=True, blank=True)
    description = models.TextField(blank=True)
    owner_team = models.CharField(max_length=160, blank=True)
    is_active = models.BooleanField(default=True)
    default_bluemap_profile = models.ForeignKey(
        "bluemap_configs.BlueMapProfile",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="default_for_projects",
    )
    output_path = models.CharField(max_length=1024, blank=True)
    visible_worlds = models.ManyToManyField(
        WorldFolder,
        through="ProjectVisibleWorld",
        related_name="visible_in_projects",
        blank=True,
    )
    restrict_extensions = models.BooleanField(default=False)
    allowed_extensions = models.ManyToManyField("rendering_extensions.ExtensionFamily", blank=True)

    class Meta:
        ordering = ["name"]
        permissions = [
            ("assign_project_users", "Can assign users to project roles"),
            ("manage_project_visible_worlds", "Can manage visible world folders"),
        ]

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return self.name

    def get_absolute_url(self):
        return reverse("project_detail", kwargs={"slug": self.slug})


class ProjectVisibleWorld(TimeStampedModel):
    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    world_folder = models.ForeignKey(WorldFolder, on_delete=models.CASCADE)
    made_visible_by = models.ForeignKey(
        "auth.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="visible_world_assignments",
    )

    class Meta:
        unique_together = [("project", "world_folder")]
        ordering = ["project__name", "world_folder__display_name"]

    def __str__(self) -> str:
        return f"{self.world_folder} visible in {self.project}"


class Atlas(TimeStampedModel):
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name="atlases")
    world_folder = models.ForeignKey(WorldFolder, on_delete=models.PROTECT, related_name="atlases")
    display_name = models.CharField(max_length=160)
    slug = models.SlugField(max_length=180, blank=True)
    notes = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = [("project", "slug")]
        ordering = ["project__name", "display_name"]
        permissions = [
            ("manage_atlas", "Can manage atlas"),
        ]

    def clean(self):
        if self.project_id and self.world_folder_id:
            is_visible = ProjectVisibleWorld.objects.filter(
                project=self.project,
                world_folder=self.world_folder,
            ).exists()
            if not is_visible:
                raise ValidationError(
                    "This world folder is not visible to the selected project."
                )

    def save(self, *args, **kwargs):
        if not self.slug:
            self.slug = slugify(self.display_name)
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.project} / {self.display_name}"


class Region(TimeStampedModel):
    name = models.CharField(max_length=160)
    min_x = models.IntegerField()
    min_z = models.IntegerField()
    max_x = models.IntegerField()
    max_z = models.IntegerField()
    min_y = models.IntegerField(null=True, blank=True)
    max_y = models.IntegerField(null=True, blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name


class Render(TimeStampedModel):
    class Dimension(models.TextChoices):
        OVERWORLD = "minecraft:overworld", "Overworld"
        NETHER = "minecraft:the_nether", "The Nether"
        END = "minecraft:the_end", "The End"
        CUSTOM = "custom", "Custom"

    class PerspectivePreset(models.TextChoices):
        DAY = "day", "Day"
        NIGHT = "night", "Night"
        CAVE = "cave", "Cave"
        FLAT = "flat", "Flat"
        CUSTOM = "custom", "Custom"

    class ResourceMode(models.TextChoices):
        INHERIT = "inherit", "Use world or server default"
        DISABLED = "disabled", "Vanilla resources only"
        SOURCE = "source", "Choose a resource source"
        CUSTOM = "custom", "Use a custom mods path"

    atlas = models.ForeignKey(Atlas, on_delete=models.CASCADE, related_name="renders")
    bluemap_map_id = models.SlugField(
        max_length=180,
        unique=True,
        editable=False,
        default=generate_bluemap_map_id,
    )
    display_name = models.CharField(max_length=160)
    dimension = models.CharField(max_length=80, choices=Dimension.choices)
    custom_dimension = models.CharField(max_length=160, blank=True)
    sorting = models.IntegerField(default=0)
    perspective_preset = models.CharField(
        max_length=20,
        choices=PerspectivePreset.choices,
        default=PerspectivePreset.DAY,
    )
    start_position = models.JSONField(default=dict, blank=True)
    render_mask = models.JSONField(default=list, blank=True)
    legacy_marker_sets_hocon = models.TextField(default="{}", blank=True, editable=False)
    published_marker_snapshot = models.JSONField(null=True, blank=True, editable=False)
    markers_published_at = models.DateTimeField(null=True, blank=True, editable=False)
    lighting_options = models.JSONField(default=dict, blank=True)
    cave_options = models.JSONField(default=dict, blank=True)
    region = models.ForeignKey(Region, on_delete=models.SET_NULL, null=True, blank=True)
    storage_profile = models.CharField(max_length=160, blank=True)
    resource_mode = models.CharField(
        max_length=20,
        choices=ResourceMode.choices,
        default=ResourceMode.INHERIT,
    )
    resource_source = models.ForeignKey(
        MinecraftResourceSource,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="renders",
    )
    custom_mods_path = models.CharField(max_length=1024, blank=True)
    minecraft_version_override = models.CharField(max_length=40, blank=True)
    disabled_extensions = models.ManyToManyField("rendering_extensions.ExtensionFamily", blank=True)
    terrain_extension_fingerprint = models.CharField(max_length=64, blank=True, editable=False)
    extension_runtime_enabled = models.BooleanField(default=False, editable=False)
    sky_color = models.CharField(
        max_length=7,
        default="#7dabff",
        validators=[hex_color_validator],
    )
    void_color = models.CharField(
        max_length=7,
        default="#000000",
        validators=[hex_color_validator],
    )
    sky_light = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=Decimal("1.00"),
        validators=[MinValueValidator(0), MaxValueValidator(1)],
    )
    ambient_light = models.DecimalField(
        max_digits=3,
        decimal_places=2,
        default=Decimal("0.00"),
        validators=[MinValueValidator(0), MaxValueValidator(1)],
    )
    remove_caves_below_y = models.IntegerField(default=55)
    cave_detection_ocean_floor = models.IntegerField(default=-5)
    cave_detection_uses_block_light = models.BooleanField(default=False)
    min_inhabited_time = models.PositiveBigIntegerField(default=0)
    render_edges = models.BooleanField(default=True)
    edge_light_strength = models.PositiveSmallIntegerField(
        default=8,
        validators=[MinValueValidator(0), MaxValueValidator(15)],
    )
    enable_perspective_view = models.BooleanField(default=True)
    enable_flat_view = models.BooleanField(default=True)
    enable_free_flight_view = models.BooleanField(default=True)
    enable_hires = models.BooleanField(default=True)
    ignore_missing_light_data = models.BooleanField(default=False)
    output_path = models.CharField(max_length=1024, blank=True)
    is_enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ["atlas__project__name", "atlas__display_name", "sorting", "display_name"]
        permissions = [
            ("manage_render", "Can manage render"),
            ("trigger_render", "Can trigger render"),
        ]

    def clean(self):
        if self.dimension != self.Dimension.CUSTOM and self.custom_dimension:
            raise ValidationError("Custom dimension should only be set for custom renders.")
        if self.dimension == self.Dimension.CUSTOM and not self.custom_dimension:
            raise ValidationError("Custom renders require a custom dimension key.")

    def save(self, *args, **kwargs):
        if not self.bluemap_map_id:
            self.bluemap_map_id = generate_bluemap_map_id()
        super().save(*args, **kwargs)

    @property
    def project(self):
        return self.atlas.project

    @property
    def world_folder(self):
        return self.atlas.world_folder

    @property
    def effective_dimension(self) -> str:
        if self.dimension == self.Dimension.CUSTOM:
            return self.custom_dimension
        return self.dimension

    def __str__(self) -> str:
        return f"{self.atlas} / {self.display_name}"


class MarkerSet(TimeStampedModel):
    render = models.ForeignKey(Render, on_delete=models.CASCADE, related_name="marker_sets")
    bluemap_id = models.SlugField(
        max_length=180,
        editable=False,
        default=generate_marker_set_id,
    )
    label = models.CharField(max_length=160)
    toggleable = models.BooleanField(default=True)
    default_hidden = models.BooleanField(default=False)
    sorting = models.IntegerField(default=0)

    class Meta:
        ordering = ["sorting", "label", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["render", "bluemap_id"],
                name="unique_marker_set_bluemap_id_per_render",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.render} / {self.label}"


class Marker(TimeStampedModel):
    class Type(models.TextChoices):
        POI = "poi", "Point of interest"
        HTML = "html", "Styled label"
        LINE = "line", "Line"
        SHAPE = "shape", "Area"
        EXTRUDE = "extrude", "Volume"

    class HTMLVariant(models.TextChoices):
        LABEL = "label", "Floating label"
        BADGE = "badge", "Rounded badge"
        SIGN = "sign", "Sign"

    class HTMLSize(models.TextChoices):
        SMALL = "small", "Small"
        MEDIUM = "medium", "Medium"
        LARGE = "large", "Large"

    class HTMLSymbol(models.TextChoices):
        NONE = "none", "No symbol"
        PIN = "pin", "Map pin"
        STAR = "star", "Star"
        HOME = "home", "Home"
        SHOP = "shop", "Shop"
        PORTAL = "portal", "Portal"
        WARNING = "warning", "Warning"

    marker_set = models.ForeignKey(MarkerSet, on_delete=models.CASCADE, related_name="markers")
    bluemap_id = models.SlugField(
        max_length=180,
        editable=False,
        default=generate_marker_id,
    )
    marker_type = models.CharField(max_length=20, choices=Type.choices, default=Type.POI)
    label = models.CharField(max_length=160)
    detail = models.TextField(blank=True, validators=[MaxLengthValidator(4000)])
    position_x = models.DecimalField(max_digits=14, decimal_places=3)
    position_y = models.DecimalField(max_digits=14, decimal_places=3)
    position_z = models.DecimalField(max_digits=14, decimal_places=3)
    sorting = models.IntegerField(default=0)
    listed = models.BooleanField(default=True)
    min_distance = models.PositiveIntegerField(null=True, blank=True)
    max_distance = models.PositiveIntegerField(null=True, blank=True)
    icon = models.CharField(max_length=255, default="assets/poi.svg", editable=False)
    anchor_x = models.IntegerField(default=25, editable=False)
    anchor_y = models.IntegerField(default=45, editable=False)
    html_variant = models.CharField(
        max_length=20,
        choices=HTMLVariant.choices,
        default=HTMLVariant.BADGE,
    )
    html_size = models.CharField(
        max_length=10,
        choices=HTMLSize.choices,
        default=HTMLSize.MEDIUM,
    )
    html_symbol = models.CharField(
        max_length=20,
        choices=HTMLSymbol.choices,
        default=HTMLSymbol.PIN,
    )
    html_text_color = models.CharField(
        max_length=7,
        default="#ffffff",
        validators=[hex_color_validator],
    )
    html_background_color = models.CharField(
        max_length=7,
        default="#2563eb",
        validators=[hex_color_validator],
    )
    geometry = models.JSONField(default=list, blank=True)
    shape_min_y = models.DecimalField(
        max_digits=14,
        decimal_places=3,
        null=True,
        blank=True,
    )
    shape_max_y = models.DecimalField(
        max_digits=14,
        decimal_places=3,
        null=True,
        blank=True,
    )
    depth_test = models.BooleanField(default=False)
    line_width = models.PositiveSmallIntegerField(
        default=3,
        validators=[MinValueValidator(1), MaxValueValidator(20)],
    )
    line_color = models.CharField(
        max_length=7,
        default="#ef4444",
        validators=[hex_color_validator],
    )
    line_opacity = models.DecimalField(
        max_digits=4,
        decimal_places=3,
        default=1,
        validators=[MinValueValidator(0), MaxValueValidator(1)],
    )
    fill_color = models.CharField(
        max_length=7,
        default="#ef4444",
        validators=[hex_color_validator],
    )
    fill_opacity = models.DecimalField(
        max_digits=4,
        decimal_places=3,
        default=Decimal("0.250"),
        validators=[MinValueValidator(0), MaxValueValidator(1)],
    )
    link = models.CharField(
        max_length=500,
        blank=True,
        validators=[URLValidator(schemes=["http", "https"])],
    )
    new_tab = models.BooleanField(default=False)

    class Meta:
        ordering = ["sorting", "label", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["marker_set", "bluemap_id"],
                name="unique_marker_bluemap_id_per_set",
            ),
        ]

    def clean(self):
        super().clean()
        if (
            self.min_distance is not None
            and self.max_distance is not None
            and self.max_distance < self.min_distance
        ):
            raise ValidationError(
                {"max_distance": "Maximum distance must be greater than or equal to minimum distance."}
            )
        if (
            self.marker_type == self.Type.EXTRUDE
            and self.shape_min_y is not None
            and self.shape_max_y is not None
            and self.shape_max_y < self.shape_min_y
        ):
            raise ValidationError(
                {"shape_max_y": "Maximum height must be greater than or equal to minimum height."}
            )

    @property
    def render(self):
        return self.marker_set.render

    def __str__(self) -> str:
        return f"{self.marker_set} / {self.label}"
