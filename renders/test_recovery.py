import io
import subprocess
import sys
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from projects.models import Atlas, Project, ProjectVisibleWorld, Render, WorldFolder
from .models import RenderJob
from .ownership import RenderJobLock
from .services import (
    RenderConfigurationError,
    claim_next_queued_job,
    recover_interrupted_jobs,
    stage_render_output_rebuild,
)


class InterruptedJobRecoveryTests(TestCase):
    def setUp(self):
        temp_dir = TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.enterContext(override_settings(
            BLUEMAP_CONFIG_DIR=self.root / "config", BLUEMAP_WEBROOT_DIR=self.root / "web",
        ))
        project = Project.objects.create(name="Recovery test")
        world = WorldFolder.objects.create(display_name="World", source_path=str(self.root / "world"))
        ProjectVisibleWorld.objects.create(project=project, world_folder=world)
        atlas = Atlas.objects.create(project=project, world_folder=world, display_name="World")
        self.render = Render.objects.create(atlas=atlas, display_name="Map", bluemap_map_id="recovery-map")

    def create_job(self, *, status=RenderJob.Status.RUNNING, legacy=False, rebuild=False):
        return RenderJob.objects.create(
            render=self.render, status=status,
            execution_token=None if legacy else uuid.uuid4(),
            operation=RenderJob.Operation.REBUILD if rebuild else RenderJob.Operation.UPDATE,
        )

    def test_unowned_running_job_fails_and_stop_requested_job_is_canceled(self):
        running = self.create_job()
        stopping = self.create_job(status=RenderJob.Status.STOPPING)
        queued = self.create_job(status=RenderJob.Status.QUEUED)
        completed = self.create_job(status=RenderJob.Status.SUCCEEDED)

        self.assertCountEqual(recover_interrupted_jobs(), [running.pk, stopping.pk])
        running.refresh_from_db()
        stopping.refresh_from_db()
        self.assertEqual(running.status, RenderJob.Status.FAILED)
        self.assertEqual(stopping.status, RenderJob.Status.CANCELED)
        self.assertIsNotNone(running.finished_at)
        self.assertIsNotNone(stopping.finished_at)
        self.assertTrue(running.log_chunks.filter(content__contains="worker was interrupted").exists())
        for job in (queued, completed):
            job.refresh_from_db()
            self.assertIsNone(job.finished_at)
        self.assertEqual(recover_interrupted_jobs(), [])

    def test_live_owner_is_never_recovered_even_with_legacy_option(self):
        job = self.create_job()
        lock = RenderJobLock(job.pk)
        self.assertTrue(lock.acquire())
        try:
            self.assertEqual(recover_interrupted_jobs(include_legacy=True), [])
            job.refresh_from_db()
            self.assertEqual(job.status, RenderJob.Status.RUNNING)
        finally:
            lock.close()
        self.assertEqual(recover_interrupted_jobs(), [job.pk])

    def test_claim_already_holds_ownership_before_execution_thread_starts(self):
        job = self.create_job(status=RenderJob.Status.QUEUED, legacy=True)
        claimed = claim_next_queued_job()
        try:
            self.assertEqual(claimed.pk, job.pk)
            self.assertIsNotNone(claimed.execution_token)
            self.assertEqual(recover_interrupted_jobs(), [])
        finally:
            claimed._execution_lock.close()
        self.assertEqual(recover_interrupted_jobs(), [job.pk])

    def test_legacy_jobs_require_explicit_recovery_and_job_selection_is_scoped(self):
        selected = self.create_job(legacy=True, status=RenderJob.Status.STOPPING)
        other = self.create_job(legacy=True)
        self.assertEqual(recover_interrupted_jobs(), [])
        self.assertEqual(recover_interrupted_jobs(include_legacy=True, job_id=selected.pk), [selected.pk])
        selected.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(selected.status, RenderJob.Status.CANCELED)
        self.assertEqual(other.status, RenderJob.Status.RUNNING)

    def test_worker_startup_recovers_interrupted_jobs(self):
        job = self.create_job()
        output = io.StringIO()
        call_command("renderworker", once=True, stdout=output)
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.FAILED)
        self.assertIn(f"Recovered interrupted render job #{job.pk}", output.getvalue())

    def test_recovery_command_handles_the_current_legacy_stop_case(self):
        job = self.create_job(legacy=True, status=RenderJob.Status.STOPPING)
        with self.assertRaises(CommandError):
            call_command("recoverrenderjobs", job=job.pk, stdout=io.StringIO())
        output = io.StringIO()
        call_command("recoverrenderjobs", job=job.pk, include_legacy=True, stdout=output)
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.CANCELED)
        self.assertIn(f"Recovered interrupted render job #{job.pk}", output.getvalue())

    def test_interrupted_rebuild_restores_previous_map(self):
        job = self.create_job(rebuild=True)
        target = self.root / "web" / "maps" / "recovery_map"
        target.mkdir(parents=True)
        (target / "old-tile").write_text("old")
        stage_render_output_rebuild(self.render, job)
        target.mkdir()
        (target / "partial-tile").write_text("partial")

        recover_interrupted_jobs()

        self.assertTrue((target / "old-tile").exists())
        self.assertFalse((target / "partial-tile").exists())
        self.assertFalse(any(target.parent.glob(".rebuild-job-*")))
        job.refresh_from_db()
        self.assertEqual(job.rebuild_state, {})
        self.render.refresh_from_db()
        self.assertIsNone(self.render.published_marker_snapshot)

    def test_interrupted_fresh_rebuild_removes_partial_output(self):
        job = self.create_job(rebuild=True)
        stage_render_output_rebuild(self.render, job)
        target = self.root / "web" / "maps" / "recovery_map"
        target.mkdir()
        (target / "partial-tile").write_text("partial")

        recover_interrupted_jobs()

        self.assertFalse(target.exists())

    def test_recovery_is_idempotent_if_database_update_fails_after_restoring_files(self):
        job = self.create_job(rebuild=True)
        target = self.root / "web" / "maps" / "recovery_map"
        target.mkdir(parents=True)
        (target / "old-tile").write_text("old")
        stage_render_output_rebuild(self.render, job)
        target.mkdir()
        (target / "partial-tile").write_text("partial")
        with patch.object(RenderJob, "save", side_effect=RuntimeError("database interrupted")):
            with self.assertRaises(RuntimeError):
                recover_interrupted_jobs()

        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.RUNNING)
        self.assertTrue((target / "old-tile").exists())
        self.assertEqual(recover_interrupted_jobs(), [job.pk])
        self.assertTrue((target / "old-tile").exists())

    def test_recovery_preserves_output_if_staging_had_not_happened_yet(self):
        job = self.create_job(rebuild=True)
        target = self.root / "web" / "maps" / "recovery_map"
        target.mkdir(parents=True)
        (target / "old-tile").write_text("old")
        job.rebuild_state = {"recovery_map": True}
        job.save(update_fields=["rebuild_state"])
        recover_interrupted_jobs()
        self.assertTrue((target / "old-tile").exists())

    def test_legacy_rebuild_backup_is_restored_without_a_saved_plan(self):
        job = self.create_job(rebuild=True, legacy=True)
        target = self.root / "web" / "maps" / "recovery_map"
        backup = target.parent / f".rebuild-job-{job.pk}-recovery_map"
        backup.mkdir(parents=True)
        (backup / "old-tile").write_text("old")
        target.mkdir()
        (target / "partial-tile").write_text("partial")
        recover_interrupted_jobs(include_legacy=True)
        self.assertTrue((target / "old-tile").exists())
        self.assertFalse((target / "partial-tile").exists())

    def test_invalid_rebuild_plan_does_not_delete_any_output(self):
        job = self.create_job(rebuild=True)
        job.rebuild_state = {"../outside": False}
        job.save(update_fields=["rebuild_state"])
        with patch("renders.services.remove_render_output_path") as remove:
            with self.assertRaises(RenderConfigurationError):
                recover_interrupted_jobs()
            remove.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.RUNNING)

    def test_ownership_is_released_when_a_worker_process_dies(self):
        job = self.create_job()
        ready = self.root / "ready"
        script = (
            "import sys,time; from pathlib import Path; from django.conf import settings\n"
            "settings.configure(BLUEMAP_CONFIG_DIR=Path(sys.argv[1]))\n"
            "from renders.ownership import RenderJobLock\n"
            "lock=RenderJobLock(int(sys.argv[2])); assert lock.acquire()\n"
            "Path(sys.argv[3]).touch(); time.sleep(10)\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", script, str(self.root / "config"), str(job.pk), str(ready)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        lock = RenderJobLock(job.pk)
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(ready.exists())
            self.assertFalse(lock.acquire())
            self.assertEqual(recover_interrupted_jobs(), [])
            child.terminate()
            child.wait(timeout=5)
            self.assertEqual(recover_interrupted_jobs(), [job.pk])
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)
            lock.close()
