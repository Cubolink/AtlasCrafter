import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.forms.models import model_to_dict
from django.db import transaction
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts.models import ProjectMembership
from bluemap_configs.models import BlueMapProfile
from projects.forms import ProjectManageForm, RenderEditForm
from projects.models import Atlas, MinecraftResourceSource, Project, ProjectVisibleWorld, Render, WorldFolder
from renders.models import RenderJob
from renders.ownership import RenderExecutionLock
from renders.processes import RenderProcessResult
from renders.services import execute_render_job, get_or_create_render_config, preview_render_config, resume_render_job
from .catalog import ExtensionError, seal_artifacts, version_matches
from .compatibility import mod_metadata, selection_plan
from .discovery import scan_extension_files
from .forms import AtlasExtensionsForm, FamilyForm, ReleaseForm
from .models import AtlasExtensionSelection, ExtensionFamily, ExtensionRelease
from .runtime import config_directory, prepare_runtime, rebuild_required, validate_execution, viewer_directory


class ExtensionTests(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(override_settings(
            BLUEMAP_CONFIG_DIR=self.root / "config", BLUEMAP_WEBROOT_DIR=self.root / "web",
            BLUEMAP_TMP_DIR=self.root / "tmp", BLUEMAP_EXTENSIONS_DIR=self.root / "extensions",
            BLUEMAP_CLI_PATH="test-cli", SOURCE_WORLDS_DIR=self.root / "worlds",
        ))
        (self.root / "worlds" / "world").mkdir(parents=True)
        (self.root / "worlds" / "world" / "level.dat").touch()
        self.superuser = User.objects.create_user("root", is_superuser=True)
        self.operator = User.objects.create_user("operator")
        self.reader = User.objects.create_user("reader")
        self.stranger = User.objects.create_user("stranger")
        self.profile = BlueMapProfile.objects.create(name="Default", slug="default")
        self.project = Project.objects.create(name="Project", default_bluemap_profile=self.profile)
        ProjectMembership.objects.create(user=self.operator, project=self.project, role=ProjectMembership.Role.PROJECT_ADMINISTRATOR)
        ProjectMembership.objects.create(user=self.reader, project=self.project, role=ProjectMembership.Role.PROJECT_USER)
        self.world = WorldFolder.objects.create(display_name="World", source_path=str(self.root / "worlds" / "world"))
        ProjectVisibleWorld.objects.create(project=self.project, world_folder=self.world)
        self.atlas = Atlas.objects.create(project=self.project, world_folder=self.world, display_name="Atlas")
        self.render = Render.objects.create(atlas=self.atlas, display_name="Map", bluemap_map_id="test-map")
        self.family = ExtensionFamily.objects.create(slug="create", name="Create support")
        self.release = self.make_release()

    def make_release(self, version="1.0", *, family=None, compatibility=None, dependencies=None, conflicts=None, addon=False):
        family = family or self.family
        relative = f"{family.slug}/{version}/pack.{ 'jar' if addon else 'zip' }"
        path = self.root / "extensions" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        with ZipFile(path, "w") as archive:
            if addon:
                archive.writestr("bluemap.addon.json", json.dumps({"id": family.slug, "entrypoint": "example.Addon"}))
            archive.writestr("assets/example/models/test.json", json.dumps({"version": version}))
        return ExtensionRelease.objects.create(family=family, version=version,
            artifacts=[{"path": relative, "kind": "addon" if addon else "resource"}],
            compatibility=compatibility or {}, dependencies=dependencies or {}, conflicts=conflicts or [])

    def select(self, release=None):
        return AtlasExtensionSelection.objects.update_or_create(
            atlas=self.atlas, family=self.family, defaults={"release": release or self.release},
        )[0]

    def release_data(self, *, paths=None, version="revision"):
        files = scan_extension_files()["files"]
        chosen = set(paths if paths is not None else [self.release.artifacts[0]["path"]])
        data = {"version": version, "is_available": "on", "files-TOTAL_FORMS": str(len(files)),
                "files-INITIAL_FORMS": str(len(files)), "mods-TOTAL_FORMS": "0", "mods-INITIAL_FORMS": "0",
                "packages-TOTAL_FORMS": "0", "packages-INITIAL_FORMS": "0"}
        for index, item in enumerate(files):
            data[f"files-{index}-path"] = item["path"]
            data[f"files-{index}-order"] = str(index * 10)
            if item["path"] in chosen:
                data[f"files-{index}-selected"] = "on"
        return data

    def run_job(self, *, operation="update", result=None):
        job = RenderJob.objects.create(render=self.render, operation=operation)
        with patch("renders.services.run_bluemap_process", return_value=result or RenderProcessResult(0)):
            execute_render_job(job)
        job.refresh_from_db()
        return job

    def test_catalog_is_superadministrator_only(self):
        for user in (self.operator, self.reader, self.stranger):
            self.client.force_login(user)
            response = self.client.get(reverse("extension_catalog"))
            self.assertEqual(response.status_code, 302)
            self.client.post(reverse("extension_release_toggle", args=[self.release.pk]))
            self.release.refresh_from_db()
            self.assertTrue(self.release.is_available)
        self.client.force_login(self.superuser)
        self.assertContains(self.client.get(reverse("extension_catalog")), "Create support")

    def test_catalog_forms_render_and_register_a_release(self):
        self.client.force_login(self.superuser)
        url = reverse("extension_release_create", args=[self.family.pk])
        self.assertContains(self.client.get(url), "Register Create support Release")
        response = self.client.post(url, self.release_data())
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.family.releases.filter(version="revision").exists())

    def test_unused_package_can_be_deleted_without_removing_installed_files(self):
        self.client.force_login(self.superuser)
        second = self.make_release("2.0")
        paths = [self.root / "extensions" / item.artifacts[0]["path"] for item in (self.release, second)]
        url = reverse("extension_delete", args=[self.family.pk])
        response = self.client.get(url)
        self.assertContains(response, "2 unused releases")
        self.assertTrue(ExtensionFamily.objects.filter(pk=self.family.pk).exists())
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertFalse(ExtensionFamily.objects.filter(pk=self.family.pk).exists())
        self.assertFalse(ExtensionRelease.objects.filter(pk__in=[self.release.pk, second.pk]).exists())
        self.assertTrue(all(path.is_file() for path in paths))

    def test_empty_duplicate_package_can_be_deleted(self):
        duplicate = ExtensionFamily.objects.create(slug="duplicate", name="Create Support")
        self.client.force_login(self.superuser)
        response = self.client.post(reverse("extension_delete", args=[duplicate.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(ExtensionFamily.objects.filter(pk=duplicate.pk).exists())
        self.assertTrue(ExtensionFamily.objects.filter(pk=self.family.pk).exists())

    def test_unused_release_can_be_deleted_without_deleting_package(self):
        self.client.force_login(self.superuser)
        url = reverse("extension_release_delete", args=[self.release.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertTrue(ExtensionRelease.objects.filter(pk=self.release.pk).exists())
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertFalse(ExtensionRelease.objects.filter(pk=self.release.pk).exists())
        self.assertTrue(ExtensionFamily.objects.filter(pk=self.family.pk).exists())
        self.assertTrue((self.root / "extensions" / self.release.artifacts[0]["path"]).is_file())

    def test_atlas_selections_block_package_and_release_deletion_even_when_archived(self):
        self.select()
        self.atlas.is_active = False
        self.atlas.save()
        self.client.force_login(self.superuser)
        for name, pk in (("extension_delete", self.family.pk), ("extension_release_delete", self.release.pk)):
            url = reverse(name, args=[pk])
            response = self.client.get(url)
            self.assertContains(response, "is in use")
            self.assertContains(response, self.atlas.display_name)
            self.assertEqual(self.client.post(url).status_code, 409)
        self.assertTrue(ExtensionRelease.objects.filter(pk=self.release.pk).exists())
        self.assertTrue(self.atlas.extension_selections.exists())

    def test_deletion_rechecks_usage_after_confirmation_page_was_opened(self):
        self.client.force_login(self.superuser)
        second = self.make_release("2.0")
        url = reverse("extension_delete", args=[self.family.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.select(second)
        self.assertEqual(self.client.post(url).status_code, 409)
        self.assertEqual(self.family.releases.count(), 2)

    def test_all_active_job_snapshots_block_deletion_without_current_atlas_selection(self):
        self.client.force_login(self.superuser)
        snapshot = {"extensions": {"releases": [{"id": self.release.pk, "family_id": self.family.pk, "family": self.family.slug}]}}
        for status in ("queued", "running", "pausing", "paused", "stopping"):
            with self.subTest(status=status):
                job = RenderJob.objects.create(render=self.render, status=status, execution_snapshot=snapshot)
                for name, pk in (("extension_delete", self.family.pk), ("extension_release_delete", self.release.pk)):
                    response = self.client.post(reverse(name, args=[pk]))
                    self.assertEqual(response.status_code, 409)
                    self.assertContains(response, f"job #{job.pk}", status_code=409)
                job.delete()
        self.assertTrue(ExtensionRelease.objects.filter(pk=self.release.pk).exists())

    def test_paused_job_pins_previous_release_after_atlas_switch(self):
        self.select()
        job = self.run_job(result=RenderProcessResult(None, paused=True))
        self.select(self.make_release("2.0"))
        self.client.force_login(self.superuser)
        response = self.client.post(reverse("extension_release_delete", args=[self.release.pk]))
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, f"job #{job.pk}", status_code=409)
        self.assertTrue(ExtensionRelease.objects.filter(pk=self.release.pk).exists())

    def test_finished_job_snapshots_are_preserved_after_release_deletion(self):
        self.client.force_login(self.superuser)
        for status in ("succeeded", "failed", "canceled"):
            release = self.make_release(f"finished-{status}")
            snapshot = {"extensions": {"releases": [{"id": release.pk, "version": release.version, "artifacts": release.artifacts}]}}
            job = RenderJob.objects.create(render=self.render, status=status, execution_snapshot=snapshot)
            self.assertEqual(self.client.post(reverse("extension_release_delete", args=[release.pk])).status_code, 302)
            job.refresh_from_db()
            self.assertEqual(job.execution_snapshot, snapshot)

    def test_project_policy_and_render_exclusions_block_package_deletion(self):
        self.client.force_login(self.superuser)
        url = reverse("extension_delete", args=[self.family.pk])
        self.project.allowed_extensions.add(self.family)
        response = self.client.post(url)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "extension policy", status_code=409)
        self.project.allowed_extensions.clear()
        self.render.disabled_extensions.add(self.family)
        response = self.client.post(url)
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "exclusions", status_code=409)
        self.assertTrue(ExtensionRelease.objects.filter(pk=self.release.pk).exists())

    def test_external_dependency_and_conflict_references_block_package_deletion(self):
        other = ExtensionFamily.objects.create(slug="other", name="Other package")
        self.client.force_login(self.superuser)
        for field, value in (("dependencies", {self.family.slug: "*"}), ("conflicts", [self.family.slug])):
            release = self.make_release(field, family=other, **{field: value})
            response = self.client.post(reverse("extension_delete", args=[self.family.pk]))
            self.assertEqual(response.status_code, 409)
            self.assertContains(response, other.name, status_code=409)
            self.assertTrue(ExtensionRelease.objects.filter(pk=self.release.pk).exists())
            release.delete()

    def test_deletion_is_superadministrator_only(self):
        staff = User.objects.create_user("staff-delete", is_staff=True)
        for user in (self.operator, self.reader, self.stranger, staff):
            self.client.force_login(user)
            for name, pk in (("extension_delete", self.family.pk), ("extension_release_delete", self.release.pk)):
                url = reverse(name, args=[pk])
                self.assertEqual(self.client.get(url).status_code, 302)
                self.assertEqual(self.client.post(url).status_code, 302)
        self.assertTrue(ExtensionRelease.objects.filter(pk=self.release.pk).exists())

    def test_deletion_requires_post_with_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.superuser)
        url = reverse("extension_release_delete", args=[self.release.pk])
        self.assertEqual(client.post(url).status_code, 403)
        self.assertTrue(ExtensionRelease.objects.filter(pk=self.release.pk).exists())
        self.assertEqual(client.get(url).status_code, 200)
        self.assertEqual(client.post(url, HTTP_X_CSRFTOKEN=client.cookies["csrftoken"].value).status_code, 302)

    def test_bulk_deletion_also_protects_paused_snapshots_and_project_policy(self):
        snapshot = {"extensions": {"releases": [{"id": self.release.pk}]}}
        RenderJob.objects.create(render=self.render, status="paused", execution_snapshot=snapshot)
        with self.assertRaisesMessage(ValidationError, "render job"):
            with transaction.atomic():
                ExtensionRelease.objects.filter(pk=self.release.pk).delete()
        empty = ExtensionFamily.objects.create(slug="policy-only", name="Policy only")
        self.project.allowed_extensions.add(empty)
        with self.assertRaisesMessage(ValidationError, "extension policy"):
            with transaction.atomic():
                ExtensionFamily.objects.filter(pk=empty.pk).delete()
        self.assertTrue(ExtensionFamily.objects.filter(pk=empty.pk).exists())
        self.assertTrue(ExtensionRelease.objects.filter(pk=self.release.pk).exists())

    def test_missing_artifact_does_not_prevent_deleting_unused_catalog_entry(self):
        (self.root / "extensions" / self.release.artifacts[0]["path"]).unlink()
        self.client.force_login(self.superuser)
        response = self.client.post(reverse("extension_delete", args=[self.family.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertFalse(ExtensionFamily.objects.filter(pk=self.family.pk).exists())

    def test_scan_identifies_installed_files_without_registering_or_enabling_them(self):
        addon = self.make_release("2.0", addon=True)
        folder = self.root / "extensions" / "loose-pack"
        (folder / "assets").mkdir(parents=True)
        (folder / "pack.mcmeta").write_text("{}")
        (self.root / "extensions" / "broken.jar").write_bytes(b"not a jar")
        (self.root / "extensions" / "README.txt").write_text("not an extension")
        before = ExtensionRelease.objects.count()
        inventory = scan_extension_files()
        files = {item["path"]: item for item in inventory["files"]}
        self.assertEqual(files[addon.artifacts[0]["path"]]["kind"], "addon")
        self.assertEqual(files[self.release.artifacts[0]["path"]]["kind"], "resource")
        self.assertEqual(files["loose-pack"]["kind"], "resource")
        self.assertNotIn("broken.jar", files)
        self.assertNotIn("README.txt", files)
        self.assertTrue(any("broken.jar" in issue for issue in inventory["issues"]))
        self.assertEqual(ExtensionRelease.objects.count(), before)
        self.assertFalse(self.atlas.extension_selections.exists())

    def test_scan_missing_root_is_actionable_without_creating_it(self):
        missing = self.root / "missing"
        with override_settings(BLUEMAP_EXTENSIONS_DIR=missing):
            inventory = scan_extension_files()
        self.assertEqual(inventory["files"], [])
        self.assertIn("does not exist", inventory["issues"][0])
        self.assertFalse(missing.exists())

    def test_scan_catalog_shows_files_only_to_superadministrator_without_absolute_paths(self):
        url = reverse("extension_catalog") + "?scan=1"
        staff = User.objects.create_user("staff", is_staff=True)
        for user in (self.operator, self.reader, self.stranger, staff):
            self.client.force_login(user)
            self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.superuser)
        response = self.client.get(url)
        self.assertContains(response, "Scan Extension Files")
        self.assertNotContains(response, str(self.root))
        self.assertNotContains(response, self.root.as_posix())
        self.assertContains(response, "pack.zip")
        self.assertContains(response, "Create Package with These Files")

    def test_package_creation_generates_identifier_and_continues_with_scanned_folder(self):
        self.client.force_login(self.superuser)
        folder = str(Path(self.release.artifacts[0]["path"]).parent).replace("\\", "/")
        url = reverse("extension_create") + f"?folder={folder}"
        self.assertContains(self.client.get(url), "Step 1 of 2")
        response = self.client.post(url, {"name": "Create support", "is_available": "on"})
        package = ExtensionFamily.objects.get(slug="create-support")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("extension_release_create", args=[package.pk]) + "?folder=create%2F1.0")
        release_page = self.client.get(response["Location"])
        form = release_page.context["form"]
        self.assertEqual(form.initial["version"], "1.0")
        self.assertTrue(form.file_forms.forms[0]["selected"].value())

    def test_generated_package_identifiers_are_unique_and_custom_identifiers_stay_explicit(self):
        form = FamilyForm({"name": "Create"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().slug, "create-2")
        form = FamilyForm({"name": "Another", "slug": "custom-id"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().slug, "custom-id")

    def test_release_page_uses_file_picker_and_structured_requirements(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("extension_release_create", args=[self.family.pk]))
        self.assertNotContains(response, str(self.root))
        self.assertNotContains(response, self.root.as_posix())
        self.assertContains(response, 'name="files-0-selected"')
        self.assertContains(response, 'name="bluemap_requirement"')
        self.assertContains(response, 'name="mods-0-identifier"')
        self.assertContains(response, "Add Required Package")
        for field in ("artifacts", "compatibility", "dependencies", "conflicts"):
            self.assertNotContains(response, f'name="{field}"')

    def test_file_picker_builds_manifest_and_structured_compatibility(self):
        addon = self.make_release("2.0", addon=True)
        other = ExtensionFamily.objects.create(slug="loader", name="Loader")
        data = self.release_data(paths=[item.artifacts[0]["path"] for item in (self.release, addon)])
        data.update(bluemap_requirement="5.22", minecraft_requirement="==1.20.*", loaders=["forge"],
                    **{"mods-TOTAL_FORMS": "1", "mods-0-identifier": "create", "mods-0-requirement": "6.0.8",
                       "packages-TOTAL_FORMS": "1", "packages-0-package": str(other.pk), "packages-0-requirement": ">=1.0"})
        form = ReleaseForm(data, family=self.family)
        self.assertTrue(form.is_valid(), form.errors)
        release = form.save()
        self.assertEqual(release.compatibility, {"bluemap": "==5.22", "minecraft": "==1.20.*", "loaders": ["forge"], "mods": {"create": "==6.0.8"}})
        self.assertEqual(release.dependencies, {"loader": ">=1.0"})
        self.assertEqual({item["kind"] for item in release.artifacts}, {"addon", "resource"})
        self.assertTrue(all(len(item["sha256"]) == 64 for item in release.artifacts))

    def test_json_submission_cannot_bypass_file_selection(self):
        data = self.release_data(paths=[])
        data["artifacts"] = json.dumps(self.release.artifacts)
        form = ReleaseForm(data, family=self.family)
        self.assertFalse(form.is_valid())
        self.assertIn("at least one artifact", str(form.errors))

    def test_picker_rejects_paths_not_in_current_discovery(self):
        for path in ("../outside.jar", "C:/outside.jar", "/outside.jar", "missing.zip"):
            data = self.release_data()
            data["files-0-path"] = path
            form = ReleaseForm(data, family=self.family)
            self.assertFalse(form.is_valid(), path)
            self.assertIn("path", form.file_forms.errors[0])

    def test_file_removed_after_display_cannot_be_registered(self):
        data = self.release_data()
        (self.root / "extensions" / self.release.artifacts[0]["path"]).unlink()
        form = ReleaseForm(data, family=self.family)
        self.assertFalse(form.is_valid())
        self.assertFalse(self.family.releases.filter(version="revision").exists())

    def test_file_changed_after_form_validation_fails_save(self):
        form = ReleaseForm(self.release_data(), family=self.family)
        self.assertTrue(form.is_valid(), form.errors)
        with ZipFile(self.root / "extensions" / self.release.artifacts[0]["path"], "a") as archive:
            archive.writestr("changed.txt", "changed")
        with self.assertRaisesMessage(ExtensionError, "checksum"):
            form.save()

    def test_structured_rules_reject_invalid_versions_and_duplicate_mods(self):
        data = self.release_data()
        data.update({"mods-TOTAL_FORMS": "2", "mods-0-identifier": "create", "mods-1-identifier": "create"})
        form = ReleaseForm(data, family=self.family)
        self.assertFalse(form.is_valid())
        self.assertIn("only once", str(form.mod_forms.non_form_errors()))
        data = self.release_data()
        data["bluemap_requirement"] = "not a version range"
        form = ReleaseForm(data, family=self.family)
        self.assertFalse(form.is_valid())
        self.assertIn("bluemap_requirement", form.errors)

    def test_failed_submission_keeps_file_and_mod_choices(self):
        self.client.force_login(self.superuser)
        data = self.release_data()
        data.update({"bluemap_requirement": "invalid", "mods-TOTAL_FORMS": "1", "mods-0-identifier": "create"})
        response = self.client.post(reverse("extension_release_create", args=[self.family.pk]), data)
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertTrue(form.file_forms.forms[0]["selected"].value())
        self.assertEqual(form.mod_forms.forms[0]["identifier"].value(), "create")

    def test_atlas_page_permissions(self):
        self.select()
        url = reverse("atlas_extensions", args=[self.atlas.pk])
        self.client.force_login(self.reader)
        self.assertContains(self.client.get(url), "Selected releases")
        self.assertEqual(self.client.post(url, {}).status_code, 403)
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.operator)
        self.assertEqual(self.client.post(url, {f"extension_{self.family.pk}": str(self.release.pk)}).status_code, 302)

    def test_project_policy_is_not_editable_by_project_admin(self):
        self.client.force_login(self.operator)
        self.assertEqual(self.client.post(reverse("edit_project", args=[self.project.pk]), {"restrict_extensions": "on"}).status_code, 302)
        self.project.refresh_from_db()
        self.assertFalse(self.project.restrict_extensions)

    def test_project_allowlist_rejects_hidden_extension(self):
        self.project.restrict_extensions = True
        self.project.save()
        form = AtlasExtensionsForm({f"extension_{self.family.pk}": str(self.release.pk)}, atlas=self.atlas)
        self.assertFalse(form.is_valid())
        self.assertIn("outside this Project", str(form.errors))
        self.project.allowed_extensions.add(self.family)
        form = AtlasExtensionsForm({f"extension_{self.family.pk}": str(self.release.pk)}, atlas=self.atlas)
        self.assertTrue(form.is_valid(), form.errors)

    def test_atlas_cannot_select_another_familys_release(self):
        other = self.make_release(family=ExtensionFamily.objects.create(slug="other", name="Other"))
        form = AtlasExtensionsForm({f"extension_{self.family.pk}": str(other.pk)}, atlas=self.atlas)
        self.assertFalse(form.is_valid())

    def test_withdrawn_release_stays_visible_and_blocks_only_effective_use(self):
        self.select()
        self.release.is_available = False
        self.release.save()
        form = AtlasExtensionsForm(atlas=self.atlas)
        self.assertIn("unavailable", str(form))
        self.assertTrue(selection_plan(self.render)["errors"])
        self.render.disabled_extensions.add(self.family)
        self.assertFalse(selection_plan(self.render)["errors"])

    def test_release_switch_keeps_exclusions_and_removal_clears_them(self):
        self.select()
        self.render.disabled_extensions.add(self.family)
        second = self.make_release("2.0")
        form = AtlasExtensionsForm({f"extension_{self.family.pk}": str(second.pk)}, atlas=self.atlas)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(self.atlas.extension_selections.get().release_id, second.pk)
        self.assertTrue(self.render.disabled_extensions.filter(pk=self.family.pk).exists())
        form = AtlasExtensionsForm({f"extension_{self.family.pk}": ""}, atlas=self.atlas)
        self.assertTrue(form.is_valid())
        form.save()
        self.assertFalse(self.render.disabled_extensions.exists())

    def test_render_form_rejects_exclusion_outside_atlas(self):
        data = model_to_dict(self.render)
        data["disabled_extensions"] = [self.family.pk]
        form = RenderEditForm(data, instance=self.render)
        self.assertFalse(form.is_valid())
        self.assertIn("disabled_extensions", form.errors)

    def test_release_contents_and_constraints_are_immutable(self):
        self.release.compatibility = {"minecraft": "==1.20.1"}
        with self.assertRaisesMessage(ValidationError, "immutable"):
            self.release.save()

    def test_artifacts_must_be_inside_catalog(self):
        with self.assertRaises(ExtensionError):
            seal_artifacts([{"path": "../outside.jar", "kind": "addon"}])

    def test_executable_archive_cannot_be_disguised_as_resource_pack(self):
        addon = self.make_release("2.0", addon=True)
        with self.assertRaisesMessage(ExtensionError, "cannot be registered as a resource"):
            seal_artifacts([{"path": addon.artifacts[0]["path"], "kind": "resource"}])

    def test_catalog_links_are_rejected(self):
        original = self.root / "extensions" / self.release.artifacts[0]["path"]
        link = self.root / "extensions" / "link.zip"
        try:
            link.symlink_to(original)
        except OSError:
            self.skipTest("Filesystem symlinks are unavailable for this account.")
        with self.assertRaisesMessage(ExtensionError, "filesystem links"):
            seal_artifacts([{"path": "link.zip", "kind": "resource"}])
        inventory = scan_extension_files()
        self.assertNotIn("link.zip", [item["path"] for item in inventory["files"]])

    def test_changed_artifact_fails_before_writing_configuration(self):
        self.select()
        (self.root / "extensions" / self.release.artifacts[0]["path"]).write_bytes(b"changed")
        job = self.run_job()
        self.assertEqual(job.status, "failed")
        self.assertTrue(job.log_chunks.filter(content__contains="artifact changed").exists())
        self.assertFalse(config_directory(self.render).exists())

    def test_numeric_version_ranges_and_unconventional_versions(self):
        self.assertTrue(version_matches("5.22", ">=5.21,<5.24"))
        self.assertFalse(version_matches("5.9", ">=5.21"))
        self.assertTrue(version_matches("1.20.1", "==1.20.*"))
        self.assertIsNone(version_matches("0.5.1j", ">=0.5"))

    def test_actual_mod_metadata_and_render_override_are_used(self):
        mods = self.root / "worlds" / "mods"
        mods.mkdir()
        with ZipFile(mods / "unrelated-filename.jar", "w") as archive:
            archive.writestr("META-INF/mods.toml", '[[mods]]\nmodId="create"\nversion="6.0.8"\n')
        source = MinecraftResourceSource.objects.create(display_name="Source", root_path=str(mods.parent), mods_path=str(mods), minecraft_version="1.20.1", mod_loader="forge")
        self.world.default_resource_source = source
        self.world.save()
        self.render.atlas.world_folder = self.world
        release = self.make_release("2.0", compatibility={"minecraft": "==1.20.1", "loaders": ["forge"], "mods": {"create": ">=6.0,<6.1"}})
        self.select(release)
        self.assertFalse(selection_plan(self.render)["errors"])
        self.render.minecraft_version_override = "1.21.1"
        self.assertIn("1.21.1", " ".join(selection_plan(self.render)["errors"]))
        self.render.resource_mode = "disabled"
        self.assertIn("not found", " ".join(selection_plan(self.render)["errors"]))

    def test_unknown_compatibility_warns_without_substituting(self):
        release = self.make_release("2.0", compatibility={"bluemap": ">=5.22"})
        self.select(release)
        plan = selection_plan(self.render)
        self.assertFalse(plan["errors"])
        self.assertTrue(plan["warnings"])
        self.assertEqual(plan["releases"][0]["id"], release.pk)

    def test_missing_dependencies_and_conflicts_are_reported(self):
        release = self.make_release("2.0", dependencies={"loader": ">=1"})
        self.select(release)
        self.assertIn("requires extension loader", " ".join(selection_plan(self.render)["errors"]))
        other = ExtensionFamily.objects.create(slug="loader", name="Loader")
        other_release = self.make_release(family=other, conflicts=["create"])
        AtlasExtensionSelection.objects.create(atlas=self.atlas, family=other, release=other_release)
        self.assertIn("conflicts", " ".join(selection_plan(self.render)["errors"]))
        self.render.disabled_extensions.add(other)
        self.assertIn("requires extension loader", " ".join(selection_plan(self.render)["errors"]))

    def test_different_atlases_can_pin_different_releases(self):
        self.select()
        other = Atlas.objects.create(project=self.project, world_folder=self.world, display_name="Other")
        second = self.make_release("2.0")
        AtlasExtensionSelection.objects.create(atlas=other, family=self.family, release=second)
        self.assertEqual(self.atlas.extension_selections.get().release_id, self.release.pk)
        self.assertEqual(other.extension_selections.get().release_id, second.pk)

    def test_preview_does_not_materialize_packs(self):
        self.select()
        self.assertIn("world:", preview_render_config(self.render)[1])
        self.assertFalse(config_directory(self.render).exists())

    def test_prepared_directories_are_render_scoped(self):
        self.select()
        second = Render.objects.create(atlas=self.atlas, display_name="Other")
        second.disabled_extensions.add(self.family)
        prepare_runtime(self.render, selection_plan(self.render), config_directory(self.render))
        prepare_runtime(second, selection_plan(second), config_directory(second))
        self.assertEqual(len(list((config_directory(self.render) / "packs").iterdir())), 1)
        self.assertEqual(len(list((config_directory(second) / "packs").iterdir())), 0)

    def test_success_records_selection_and_preserves_global_viewer_configuration(self):
        self.select()
        (self.root / "config").mkdir()
        (self.root / "config" / "webapp.conf").write_text("original")
        job = self.run_job()
        self.assertEqual(job.status, "succeeded")
        self.assertIn(config_directory(self.render).as_posix(), job.command)
        self.assertEqual(job.execution_snapshot["extensions"]["releases"][0]["id"], self.release.pk)
        self.render.refresh_from_db()
        self.assertTrue(self.render.extension_runtime_enabled)
        self.assertEqual(self.render.terrain_extension_fingerprint, job.execution_snapshot["extensions"]["fingerprint"])
        self.assertEqual((self.root / "config" / "webapp.conf").read_text(), "original")
        self.assertIn(viewer_directory(self.render).as_posix(), (config_directory(self.render) / "webapp.conf").read_text())

    def test_existing_output_requires_rebuild_and_failure_keeps_old_baseline(self):
        output = self.root / "web" / "maps" / "test_map"
        output.mkdir(parents=True)
        (output / "old").write_text("published")
        self.select()
        self.assertTrue(rebuild_required(self.render, selection_plan(self.render)))
        failed = self.run_job()
        self.assertEqual(failed.status, "failed")
        self.assertTrue((output / "old").exists())
        rebuild = self.run_job(operation="rebuild", result=RenderProcessResult(1))
        self.assertEqual(rebuild.status, "failed")
        self.assertTrue((output / "old").exists())
        self.render.refresh_from_db()
        self.assertEqual(self.render.terrain_extension_fingerprint, "")

    def test_paused_job_uses_original_release_after_atlas_edit_and_withdrawal(self):
        self.select()
        job = self.run_job(result=RenderProcessResult(None, paused=True))
        self.assertEqual(job.status, "paused")
        original = job.execution_snapshot["extensions"]
        self.select(self.make_release("2.0"))
        self.release.is_available = False
        self.release.save()
        self.assertTrue(resume_render_job(job, self.superuser))
        with patch("renders.services.run_bluemap_process", return_value=RenderProcessResult(0)):
            execute_render_job(job)
        job.refresh_from_db()
        self.assertEqual(job.status, "succeeded")
        self.assertEqual(job.execution_snapshot["extensions"], original)
        self.render.refresh_from_db()
        self.assertEqual(self.render.terrain_extension_fingerprint, original["fingerprint"])

    def test_marker_job_is_pack_free_despite_incompatible_terrain_extension(self):
        self.select(self.make_release("2.0", compatibility={"mods": {"absent": "*"}}))
        job = self.run_job(operation="markers")
        self.assertEqual(job.status, "succeeded")
        self.assertEqual(job.execution_snapshot["extensions"]["releases"], [])
        self.assertEqual(list((config_directory(self.render, markers=True) / "packs").iterdir()), [])
        self.assertNotIn("--maps", job.command)
        self.render.refresh_from_db()
        self.assertEqual(self.render.terrain_extension_fingerprint, "")

    def test_profile_bypassing_managed_config_is_rejected(self):
        self.select()
        self.profile.command_template = '"{bluemap_cli}" -c "shared" -r'
        self.profile.save()
        job = self.run_job()
        self.assertEqual(job.status, "failed")
        self.assertTrue(job.log_chunks.filter(content__contains="{config_dir}").exists())

    def test_per_render_execution_lock_excludes_another_job(self):
        first, second = RenderExecutionLock(self.render.pk), RenderExecutionLock(self.render.pk)
        try:
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
        finally:
            first.close()
            second.close()

    def test_private_viewer_and_map_assets_keep_render_permissions(self):
        self.render.extension_runtime_enabled = True
        self.render.save()
        private = viewer_directory(self.render)
        private.mkdir(parents=True)
        (private / "settings.json").write_text(json.dumps({"maps": ["other", "test_map"]}))
        (private / "index.html").write_text("private viewer")
        self.client.force_login(self.reader)
        settings_url = reverse("protected_render_asset", args=[self.render.pk, "settings.json"])
        self.assertEqual(self.client.get(settings_url).json()["maps"], ["test_map"])
        self.assertEqual(self.client.get(reverse("protected_render_asset", args=[self.render.pk, "index.html"])).status_code, 200)
        self.assertEqual(self.client.get(reverse("protected_render_asset", args=[self.render.pk, "viewers/99/settings.json"])).status_code, 404)
        with override_settings(DEBUG=False):
            response = self.client.get(reverse("protected_render_asset", args=[self.render.pk, "index.html"]))
            self.assertEqual(response["X-Accel-Redirect"], f"/_protected_bluemap/viewers/{self.render.pk}/index.html")
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(settings_url).status_code, 404)

