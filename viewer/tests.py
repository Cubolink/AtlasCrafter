from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth.models import User
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from accounts.models import ProjectMembership
from bluemap_configs.models import BlueMapProfile, BlueMapRenderConfig, ConfigRevision, GeneratedConfigFile
from projects.models import Atlas, Project, ProjectVisibleWorld, Render, WorldFolder
from renders.models import RenderJob, RenderLogChunk


class RenderViewerStateTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            username="admin",
            email="admin@example.com",
            password="password",
        )
        self.project = Project.objects.create(name="Survival Server")
        self.world = WorldFolder.objects.create(
            display_name="Overworld",
            source_path="/srv/minecraft/world",
        )
        ProjectVisibleWorld.objects.create(project=self.project, world_folder=self.world)
        self.atlas = Atlas.objects.create(
            project=self.project,
            world_folder=self.world,
            display_name="Overworld",
        )
        self.render = Render.objects.create(
            atlas=self.atlas,
            bluemap_map_id="overworld",
            display_name="Overworld",
            dimension=Render.Dimension.OVERWORLD,
        )
        self.client = Client(HTTP_HOST="localhost")
        self.client.force_login(self.user)

    def test_render_page_disables_trigger_button_for_active_job(self):
        RenderJob.objects.create(render=self.render, status=RenderJob.Status.RUNNING)

        response = self.client.get(reverse("render_viewer", kwargs={"render_id": self.render.id}))

        self.assertContains(response, "Render in progress")
        self.assertContains(response, "disabled")

    def test_render_page_hides_viewer_when_render_output_is_missing(self):
        with TemporaryDirectory() as webroot_dir:
            webroot = Path(webroot_dir)
            (webroot / "index.html").write_text("<html>BlueMap</html>", encoding="utf-8")

            with override_settings(BLUEMAP_WEBROOT_DIR=webroot):
                response = self.client.get(reverse("render_viewer", kwargs={"render_id": self.render.id}))

        self.assertContains(response, "No render output has been generated for this Render yet.")
        self.assertNotContains(response, "<iframe", html=False)

    def test_archived_project_render_page_returns_not_found(self):
        self.project.is_active = False
        self.project.save(update_fields=["is_active"])

        response = self.client.get(reverse("render_viewer", kwargs={"render_id": self.render.id}))

        self.assertEqual(response.status_code, 404)

    def test_archived_atlas_render_page_returns_not_found(self):
        self.atlas.is_active = False
        self.atlas.save(update_fields=["is_active"])

        response = self.client.get(reverse("render_viewer", kwargs={"render_id": self.render.id}))

        self.assertEqual(response.status_code, 404)

    def test_render_page_shows_viewer_when_render_output_exists(self):
        self.render.bluemap_map_id = "overworld-render"
        self.render.save(update_fields=["bluemap_map_id"])
        with TemporaryDirectory() as webroot_dir:
            webroot = Path(webroot_dir)
            map_dir = webroot / "maps" / "overworld_render"
            map_dir.mkdir(parents=True)
            (webroot / "index.html").write_text("<html>BlueMap</html>", encoding="utf-8")
            (map_dir / "settings.json").write_text("{}", encoding="utf-8")

            with override_settings(BLUEMAP_WEBROOT_DIR=webroot):
                response = self.client.get(reverse("render_viewer", kwargs={"render_id": self.render.id}))

        self.assertContains(response, "<iframe", html=False)
        self.assertNotContains(response, "No render output has been generated")

    def test_trigger_redirects_without_duplicate_when_active_job_exists(self):
        RenderJob.objects.create(render=self.render, status=RenderJob.Status.QUEUED)

        response = self.client.post(reverse("trigger_render", kwargs={"render_id": self.render.id}))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.render.jobs.count(), 1)

    def test_render_page_disables_trigger_button_for_archived_world_folder(self):
        self.world.is_active = False
        self.world.save(update_fields=["is_active"])

        response = self.client.get(reverse("render_viewer", kwargs={"render_id": self.render.id}))

        self.assertContains(response, "World folder unavailable")
        self.assertContains(response, "Restore it before triggering new render jobs")
        self.assertContains(response, "disabled")

    def test_trigger_fails_for_archived_world_folder(self):
        self.world.is_active = False
        self.world.save(update_fields=["is_active"])

        response = self.client.post(reverse("trigger_render", kwargs={"render_id": self.render.id}))

        self.assertEqual(response.status_code, 302)
        job = self.render.jobs.get()
        self.assertEqual(job.status, RenderJob.Status.FAILED)

    def test_render_status_reports_active_job(self):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.RUNNING)

        response = self.client.get(reverse("render_status", kwargs={"render_id": self.render.id}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["has_active_job"], True)
        self.assertEqual(response.json()["job"]["id"], job.id)
        self.assertEqual(response.json()["job"]["status"], RenderJob.Status.RUNNING)

    def test_render_status_reports_latest_finished_job_without_active_job(self):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.SUCCEEDED)

        response = self.client.get(reverse("render_status", kwargs={"render_id": self.render.id}))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["has_active_job"], False)
        self.assertEqual(response.json()["job"]["id"], job.id)
        self.assertEqual(response.json()["job"]["status"], RenderJob.Status.SUCCEEDED)

    def test_render_page_links_to_job_detail(self):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.SUCCEEDED)

        response = self.client.get(reverse("render_viewer", kwargs={"render_id": self.render.id}))

        self.assertContains(response, reverse("render_job_detail", kwargs={"job_id": job.id}))
        self.assertContains(response, "View details and logs")

    def test_job_detail_shows_logs_and_cancel_for_queued_job(self):
        job = RenderJob.objects.create(
            render=self.render,
            status=RenderJob.Status.QUEUED,
            requested_by=self.user,
        )
        RenderLogChunk.objects.create(job=job, stream="stderr", content="Something happened")

        response = self.client.get(reverse("render_job_detail", kwargs={"job_id": job.id}))

        self.assertContains(response, "Render Job")
        self.assertContains(response, "Something happened")
        self.assertContains(response, reverse("cancel_render_job", kwargs={"job_id": job.id}))

    def test_superuser_can_cancel_queued_job(self):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.QUEUED)

        response = self.client.post(reverse("cancel_render_job", kwargs={"job_id": job.id}))

        self.assertEqual(response.status_code, 302)
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.CANCELED)
        self.assertIsNotNone(job.finished_at)

    def test_running_job_cannot_be_canceled(self):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.RUNNING)

        response = self.client.post(reverse("cancel_render_job", kwargs={"job_id": job.id}))

        self.assertEqual(response.status_code, 302)
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.RUNNING)
        self.assertIsNone(job.finished_at)

    def test_project_user_can_view_but_not_cancel_job(self):
        project_user = User.objects.create_user(username="viewer", password="password")

        ProjectMembership.objects.create(
            user=project_user,
            project=self.project,
            role=ProjectMembership.Role.PROJECT_USER,
        )
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.QUEUED)
        self.client.force_login(project_user)

        detail_response = self.client.get(reverse("render_job_detail", kwargs={"job_id": job.id}))
        cancel_response = self.client.post(reverse("cancel_render_job", kwargs={"job_id": job.id}))

        self.assertEqual(detail_response.status_code, 200)
        self.assertNotContains(detail_response, "Cancel queued job")
        self.assertEqual(cancel_response.status_code, 403)
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.QUEUED)

    def test_project_administrator_can_request_stop_and_only_worker_finishes_job(self):
        user = User.objects.create_user(username="project-admin")
        ProjectMembership.objects.create(
            user=user, project=self.project, role=ProjectMembership.Role.PROJECT_ADMINISTRATOR,
        )
        self.client.force_login(user)
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.RUNNING)
        detail_url = reverse("render_job_detail", args=[job.pk])
        stop_url = reverse("stop_render_job", args=[job.pk])

        self.assertContains(self.client.get(detail_url), stop_url)
        response = self.client.post(stop_url)
        self.assertRedirects(response, detail_url)
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.STOPPING)
        self.assertIsNone(job.finished_at)
        self.assertTrue(job.log_chunks.filter(content="Stop requested by project-admin.").exists())

    def test_stop_endpoint_requires_post_and_csrf(self):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.RUNNING)
        url = reverse("stop_render_job", args=[job.pk])
        self.assertEqual(self.client.get(url).status_code, 405)
        csrf_client = Client(HTTP_HOST="localhost", enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(url).status_code, 403)
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.RUNNING)

    def test_viewer_and_staff_without_trigger_permission_cannot_stop(self):
        for staff in (False, True):
            with self.subTest(staff=staff):
                user = User.objects.create_user(username=f"viewer-{staff}", is_staff=staff)
                ProjectMembership.objects.create(
                    user=user, project=self.project, role=ProjectMembership.Role.PROJECT_USER,
                )
                self.client.force_login(user)
                job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.RUNNING)
                detail = self.client.get(reverse("render_job_detail", args=[job.pk]))
                self.assertNotContains(detail, "Stop render")
                response = self.client.post(reverse("stop_render_job", args=[job.pk]))
                self.assertEqual(response.status_code, 403)
                job.refresh_from_db()
                self.assertEqual(job.status, RenderJob.Status.RUNNING)

    def test_other_project_member_cannot_read_logs_or_stop_job(self):
        user = User.objects.create_user(username="outsider")
        other_project = Project.objects.create(name="Other project")
        ProjectMembership.objects.create(
            user=user, project=other_project, role=ProjectMembership.Role.PROJECT_ADMINISTRATOR,
        )
        self.client.force_login(user)
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.RUNNING)
        self.assertEqual(self.client.post(reverse("stop_render_job", args=[job.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("render_job_status", args=[job.pk])).status_code, 404)

    def test_stop_is_idempotent_and_does_not_change_finished_or_queued_jobs(self):
        for status in (RenderJob.Status.QUEUED, RenderJob.Status.STOPPING,
                       RenderJob.Status.SUCCEEDED, RenderJob.Status.FAILED, RenderJob.Status.CANCELED):
            with self.subTest(status=status):
                job = RenderJob.objects.create(render=self.render, status=status)
                self.client.post(reverse("stop_render_job", args=[job.pk]))
                job.refresh_from_db()
                self.assertEqual(job.status, status)
                self.assertFalse(job.log_chunks.exists())

    def test_stopping_job_is_active_and_stop_button_is_only_on_requested_pages(self):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.STOPPING)
        status = self.client.get(reverse("render_status", args=[self.render.pk])).json()
        self.assertTrue(status["has_active_job"])
        self.assertEqual(status["job"]["status"], "stopping")
        page = self.client.get(reverse("render_viewer", args=[self.render.pk]))
        self.assertContains(page, "Render in progress")
        self.assertNotContains(page, reverse("stop_render_job", args=[job.pk]))

    def test_job_status_pages_new_logs_and_exposes_stop_permissions(self):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.RUNNING)
        old = RenderLogChunk.objects.create(job=job, stream="stdout", content="old")
        RenderLogChunk.objects.bulk_create([
            RenderLogChunk(job=job, stream="stdout", content=f"line {i}") for i in range(102)
        ])
        url = reverse("render_job_status", args=[job.pk])
        response = self.client.get(url, {"after": old.pk})
        data = response.json()
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertTrue(data["active"])
        self.assertTrue(data["can_stop"])
        self.assertTrue(data["has_more_logs"])
        self.assertEqual(len(data["logs"]), 100)
        self.assertEqual(data["logs"][0]["content"], "line 0")
        data = self.client.get(url, {"after": data["logs"][-1]["id"]}).json()
        self.assertFalse(data["has_more_logs"])
        self.assertEqual(len(data["logs"]), 2)
        self.assertEqual(self.client.get(url, {"after": "invalid"}).status_code, 400)

    def test_pause_and_resume_routes_keep_the_same_job(self):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.RUNNING)
        pause_url = reverse("pause_render_job", args=[job.pk])
        resume_url = reverse("resume_render_job", args=[job.pk])
        self.assertEqual(self.client.post(pause_url).status_code, 302)
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.PAUSING)
        data = self.client.get(reverse("render_job_status", args=[job.pk])).json()
        self.assertTrue(data["can_stop"])
        self.assertFalse(data["can_pause"])
        self.assertFalse(data["can_resume"])

        job.status = RenderJob.Status.PAUSED
        job.save(update_fields=["status"])
        data = self.client.get(reverse("render_job_status", args=[job.pk])).json()
        self.assertTrue(data["active"])
        self.assertTrue(data["can_resume"])
        self.assertEqual(self.client.post(resume_url).status_code, 302)
        self.assertEqual(self.client.post(resume_url).status_code, 302)
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.QUEUED)
        self.assertEqual(self.render.jobs.count(), 1)
        self.assertIsNone(job.finished_at)

    def test_pause_and_resume_require_post_and_csrf(self):
        csrf_client = Client(HTTP_HOST="localhost", enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        for action, status in (("pause_render_job", RenderJob.Status.RUNNING),
                               ("resume_render_job", RenderJob.Status.PAUSED)):
            with self.subTest(action=action):
                job = RenderJob.objects.create(render=self.render, status=status)
                url = reverse(action, args=[job.pk])
                self.assertEqual(self.client.get(url).status_code, 405)
                self.assertEqual(csrf_client.post(url).status_code, 403)
                job.refresh_from_db()
                self.assertEqual(job.status, status)

    def test_pause_and_resume_require_trigger_permission_even_for_staff(self):
        for staff in (False, True):
            user = User.objects.create_user(username=f"pause-viewer-{staff}", is_staff=staff)
            ProjectMembership.objects.create(
                user=user, project=self.project, role=ProjectMembership.Role.PROJECT_USER,
            )
            self.client.force_login(user)
            for action, status in (("pause_render_job", RenderJob.Status.RUNNING),
                                   ("resume_render_job", RenderJob.Status.PAUSED)):
                with self.subTest(staff=staff, action=action):
                    job = RenderJob.objects.create(render=self.render, status=status)
                    self.assertEqual(self.client.post(reverse(action, args=[job.pk])).status_code, 403)
                    data = self.client.get(reverse("render_job_status", args=[job.pk])).json()
                    self.assertFalse(data["can_pause"])
                    self.assertFalse(data["can_resume"])
                    detail = self.client.get(reverse("render_job_detail", args=[job.pk]))
                    self.assertNotContains(detail, "Pause render")
                    self.assertNotContains(detail, "Resume render")
                    job.refresh_from_db()
                    self.assertEqual(job.status, status)

    def test_pause_controls_are_not_added_to_render_viewer(self):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.PAUSED)
        page = self.client.get(reverse("render_viewer", args=[self.render.pk]))
        self.assertContains(page, "Render paused")
        for action in ("stop_render_job", "pause_render_job", "resume_render_job"):
            self.assertNotContains(page, reverse(action, args=[job.pk]))

    def test_render_page_links_to_config_preview_for_admin(self):
        BlueMapProfile.objects.create(name="Default", slug="default")

        response = self.client.get(reverse("render_viewer", kwargs={"render_id": self.render.id}))

        self.assertContains(
            response,
            reverse("render_config_preview", kwargs={"render_id": self.render.id}),
        )

    def test_render_page_links_to_manage_actions_for_admin(self):
        response = self.client.get(reverse("render_viewer", kwargs={"render_id": self.render.id}))

        self.assertContains(response, reverse("edit_render", kwargs={"render_id": self.render.id}))
        self.assertContains(response, reverse("archive_render", kwargs={"render_id": self.render.id}))
        self.assertContains(response, reverse("rebuild_render", kwargs={"render_id": self.render.id}))
        self.assertContains(response, "Rebuild all tiles")

    def test_admin_can_queue_full_rebuild(self):
        with TemporaryDirectory() as world_dir:
            world_path = Path(world_dir)
            (world_path / "level.dat").write_bytes(b"")
            self.world.source_path = str(world_path)
            self.world.save(update_fields=["source_path"])

            response = self.client.post(
                reverse("rebuild_render", kwargs={"render_id": self.render.id})
            )

        self.assertEqual(response.status_code, 302)
        job = self.render.jobs.get()
        self.assertEqual(job.operation, RenderJob.Operation.REBUILD)
        self.assertEqual(job.status, RenderJob.Status.QUEUED)

    def test_project_user_cannot_rebuild_render(self):
        project_user = User.objects.create_user(username="rebuild-viewer", password="password")
        ProjectMembership.objects.create(
            user=project_user,
            project=self.project,
            role=ProjectMembership.Role.PROJECT_USER,
        )
        self.client.force_login(project_user)

        response = self.client.post(
            reverse("rebuild_render", kwargs={"render_id": self.render.id})
        )

        self.assertEqual(response.status_code, 403)
        self.assertFalse(self.render.jobs.exists())

    def test_admin_can_preview_generated_render_config(self):
        BlueMapProfile.objects.create(name="Default", slug="default")
        self.render.sky_color = "#112233"
        self.render.save()

        response = self.client.get(
            reverse("render_config_preview", kwargs={"render_id": self.render.id})
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn('sky-color: "#112233"', response.context["config_content"])
        self.assertIn('world: "/srv/minecraft/world"', response.context["config_content"])

    def test_config_preview_does_not_write_generated_file_or_revision(self):
        BlueMapProfile.objects.create(name="Default", slug="default")

        response = self.client.get(
            reverse("render_config_preview", kwargs={"render_id": self.render.id})
        )

        self.assertEqual(response.status_code, 200)
        render_config = BlueMapRenderConfig.objects.get(render=self.render)
        self.assertFalse(ConfigRevision.objects.filter(render_config=render_config).exists())
        self.assertFalse(GeneratedConfigFile.objects.filter(render_config=render_config).exists())

    def test_project_user_cannot_preview_render_config(self):
        project_user = User.objects.create_user(username="viewer2", password="password")
        ProjectMembership.objects.create(
            user=project_user,
            project=self.project,
            role=ProjectMembership.Role.PROJECT_USER,
        )
        self.client.force_login(project_user)

        response = self.client.get(
            reverse("render_config_preview", kwargs={"render_id": self.render.id})
        )

        self.assertEqual(response.status_code, 403)
