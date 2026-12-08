from django.core.exceptions import ValidationError
from django.db import models


class ExtensionFamily(models.Model):
    slug = models.SlugField(unique=True)
    name = models.CharField(max_length=160)
    description = models.TextField(blank=True)
    upstream_url = models.URLField(blank=True)
    is_available = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "extension families"

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exclude(slug=self.slug).exists():
            raise ValidationError("A catalog identifier cannot change; create another family instead.")
        super().save(*args, **kwargs)


class ExtensionRelease(models.Model):
    family = models.ForeignKey(ExtensionFamily, on_delete=models.PROTECT, related_name="releases")
    version = models.CharField(max_length=80)
    notes = models.TextField(blank=True)
    tested_combinations = models.TextField(blank=True)
    artifacts = models.JSONField(default=list)
    compatibility = models.JSONField(default=dict, blank=True)
    dependencies = models.JSONField(default=dict, blank=True)
    conflicts = models.JSONField(default=list, blank=True)
    is_available = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    IMMUTABLE_FIELDS = (
        "family_id", "version", "notes", "tested_combinations", "artifacts",
        "compatibility", "dependencies", "conflicts",
    )

    class Meta:
        ordering = ["family__name", "-created_at"]
        constraints = [models.UniqueConstraint(fields=["family", "version"], name="unique_extension_release")]

    def __str__(self):
        return f"{self.family.name} / {self.version}"

    def save(self, *args, **kwargs):
        from .catalog import seal_artifacts, validate_requirements

        if self.pk:
            old = type(self).objects.get(pk=self.pk)
            if any(getattr(old, field) != getattr(self, field) for field in self.IMMUTABLE_FIELDS):
                raise ValidationError("Registered releases are immutable. Register a new version instead.")
        else:
            validate_requirements(self.compatibility, self.dependencies, self.conflicts)
            self.artifacts = seal_artifacts(self.artifacts)
        super().save(*args, **kwargs)

class AtlasExtensionSelection(models.Model):
    atlas = models.ForeignKey("projects.Atlas", on_delete=models.CASCADE, related_name="extension_selections")
    family = models.ForeignKey(ExtensionFamily, on_delete=models.PROTECT)
    release = models.ForeignKey(ExtensionRelease, on_delete=models.PROTECT)

    class Meta:
        ordering = ["family__name"]
        constraints = [models.UniqueConstraint(fields=["atlas", "family"], name="unique_atlas_extension")]

    def clean(self):
        if self.release_id and self.family_id != self.release.family_id:
            raise ValidationError("The release must belong to the selected extension.")

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)

