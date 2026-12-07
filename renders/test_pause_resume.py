import io
import signal
import subprocess
import sys
import threading
from concurrent.futures import Future
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings

from bluemap_configs.models import BlueMapProfile
from projects.models import Atlas, Project, ProjectVisibleWorld, Render, WorldFolder
from .models import RenderJob, RenderLogChunk
from .processes import RenderProcessResult, run_bluemap_process
from .services import (
    RenderConfigurationError, cancel_queued_render_job, claim_next_queued_job, enqueue_render,
    execute_render_job, recover_interrupted_jobs, request_render_job_pause, request_render_job_stop,
    resume_render_job,
)


class PauseResumeTests(TestCase):
    def setUp(self):
        temp_dir = TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.root = Path(temp_dir.name)
        self.enterContext(override_settings(
            BLUEMAP_CONFIG_DIR=self.root / "config", BLUEMAP_WEBROOT_DIR=self.root / "web",
            BLUEMAP_TMP_DIR=self.root / "tmp", BLUEMAP_CLI_PATH="test-bluemap",
            BLUEMAP_RENDER_TIMEOUT_SECONDS=0,
        ))
        self.user = User.objects.create_user(username="operator", is_superuser=True)
        profile = BlueMapProfile.objects.create(name="Test", slug="test")
        project = Project.objects.create(name="Pause test", default_bluemap_profile=profile)
        world_dir = self.root / "world"
        world_dir.mkdir()
        (world_dir / "level.dat").touch()
        world = WorldFolder.objects.create(display_name="World", source_path=str(world_dir))
        ProjectVisibleWorld.objects.create(project=project, world_folder=world)
        atlas = Atlas.objects.create(project=project, world_folder=world, display_name="World")
        self.render = Render.objects.create(atlas=atlas, display_name="Map", bluemap_map_id="pause-map")

    def execute_script(self, job, script, *, on_log=None, shutdown=None):
        create_log = RenderLogChunk.objects.create

        def save_log(**kwargs):
            chunk = create_log(**kwargs)
            if on_log:
                on_log(chunk)
            return chunk

        with patch("renders.services.build_command", return_value=[sys.executable, "-u", "-c", script]), patch(
            "renders.processes.PROCESS_POLL_SECONDS", 0.02
        ), patch("renders.processes.STOP_GRACE_SECONDS", 0.1), patch(
            "renders.processes.RenderLogChunk.objects.create", side_effect=save_log
        ):
            execute_render_job(job, shutdown_event=shutdown)
        job.refresh_from_db()

    def test_pause_and_resume_restarts_process_with_saved_settings_and_same_job(self):
        checkpoint = self.root / "checkpoint"
        script = (
            "import os,time; from pathlib import Path\n"
            f"checkpoint=Path({str(checkpoint)!r})\n"
            "if checkpoint.exists():\n"
            " print('resumed completed work',flush=True)\n"
            "else:\n"
            " checkpoint.touch(); os.write(1,b'ready to pause'); time.sleep(5)\n"
        )
        job = RenderJob.objects.create(render=self.render)

        def pause_on_output(chunk):
            if chunk.content == "ready to pause":
                self.assertTrue(request_render_job_pause(job, self.user))

        self.execute_script(job, script, on_log=pause_on_output)
        self.assertEqual(job.status, RenderJob.Status.PAUSED)
        self.assertIsNone(job.finished_at)
        original_settings = job.execution_snapshot["config_content"]
        original_snapshot = job.execution_snapshot["marker_snapshot"]
        self.render.sky_color = "#112233"
        self.render.save(update_fields=["sky_color"])

        self.assertTrue(resume_render_job(job, self.user))
        with patch("renders.services.build_command") as build:
            execute_render_job(job)
            build.assert_not_called()

        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.SUCCEEDED)
        self.assertEqual(job.exit_code, 0)
        self.assertEqual(RenderJob.objects.count(), 1)
        self.assertTrue(job.log_chunks.filter(content__contains="resumed completed work").exists())
        self.assertEqual((self.root / "config" / "maps" / "pause-map.conf").read_text(encoding="utf8"), original_settings)
        self.render.refresh_from_db()
        self.assertEqual(self.render.published_marker_snapshot, original_snapshot)

    def test_worker_shutdown_pauses_a_real_running_process(self):
        shutdown = threading.Event()
        job = RenderJob.objects.create(render=self.render)

        def shutdown_on_output(chunk):
            if chunk.content == "ready for shutdown":
                shutdown.set()

        self.execute_script(
            job, "import os,time; os.write(1,b'ready for shutdown'); time.sleep(5)",
            on_log=shutdown_on_output, shutdown=shutdown,
        )
        self.assertEqual(job.status, RenderJob.Status.PAUSED)
        self.assertIsNone(job.finished_at)
        self.assertTrue(job.log_chunks.filter(content__contains="Worker is shutting down").exists())
        self.assertEqual(recover_interrupted_jobs(), [])

    def run_unresponsive_process(self, *, requested_status, shutdown_at=None):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.RUNNING)
        shutdown = threading.Event()
        job._shutdown_event = shutdown
        elapsed = 0
        signals = []
        process = Mock(returncode=None)
        process.poll.side_effect = lambda: process.returncode

        def launch(*args, **kwargs):
            RenderJob.objects.filter(pk=job.pk).update(status=requested_status)
            if shutdown_at == 0:
                shutdown.set()
            return process

        def wait(timeout=None):
            nonlocal elapsed
            if process.returncode is not None:
                return process.returncode
            elapsed += timeout
            self.assertLessEqual(elapsed, 35, "Unresponsive process was never terminated")
            if shutdown_at is not None and elapsed >= shutdown_at:
                shutdown.set()
            raise subprocess.TimeoutExpired("test", timeout)

        def signal_process(child, *, force=False):
            signals.append((elapsed, force))
            if force:
                child.returncode = -9

        process.wait.side_effect = wait
        with override_settings(BLUEMAP_CONFIG_DIR=self.root, BLUEMAP_TMP_DIR=self.root), patch(
            "renders.processes.subprocess.Popen", side_effect=launch
        ), patch("renders.processes.time.monotonic", side_effect=lambda: elapsed), patch(
            "renders.processes.signal_render_process", side_effect=signal_process
        ):
            result = run_bluemap_process(job, ["test"], {})
        # POSIX also signals the process group after exit to clear descendants.
        return job, result, signals[:2]

    def test_worker_shutdown_forces_unresponsive_process_after_five_seconds(self):
        job, result, signals = self.run_unresponsive_process(
            requested_status=RenderJob.Status.RUNNING, shutdown_at=0,
        )
        self.assertTrue(result.paused)
        self.assertEqual(signals, [(0, False), (5, True)])
        self.assertTrue(job.log_chunks.filter(content__contains="5 seconds during worker shutdown").exists())

    def test_manual_stop_and_pause_keep_thirty_second_grace(self):
        for status in [RenderJob.Status.STOPPING, RenderJob.Status.PAUSING]:
            with self.subTest(status=status):
                job, result, signals = self.run_unresponsive_process(requested_status=status)
                self.assertEqual(signals, [(0, False), (30, True)])
                self.assertEqual(result.stopped, status == RenderJob.Status.STOPPING)
                self.assertEqual(result.paused, status == RenderJob.Status.PAUSING)

    def test_shutdown_shortens_in_progress_stop_or_pause_from_time_of_shutdown(self):
        for status in [RenderJob.Status.STOPPING, RenderJob.Status.PAUSING]:
            for shutdown_at, forced_at in [(10, 15), (29, 30)]:
                with self.subTest(status=status, shutdown_at=shutdown_at):
                    job, result, signals = self.run_unresponsive_process(
                        requested_status=status, shutdown_at=shutdown_at,
                    )
                    self.assertEqual(signals, [(0, False), (forced_at, True)])
                    self.assertEqual(result.stopped, status == RenderJob.Status.STOPPING)
                    self.assertEqual(result.paused, status == RenderJob.Status.PAUSING)

    def test_shutdown_before_launch_pauses_without_starting_a_process(self):
        shutdown = threading.Event()
        shutdown.set()
        job = RenderJob.objects.create(render=self.render)
        with patch("renders.services.run_bluemap_process") as run:
            execute_render_job(job, shutdown_event=shutdown)
            run.assert_not_called()
        self.assertEqual(job.status, RenderJob.Status.PAUSED)
        self.assertEqual(job.command, [])
        self.assertIsNone(job.finished_at)

    def test_explicit_stop_wins_over_container_shutdown(self):
        shutdown = threading.Event()
        job = RenderJob.objects.create(render=self.render)

        def stop_on_output(chunk):
            if chunk.content == "ready for shutdown":
                request_render_job_stop(job, self.user)
                shutdown.set()

        self.execute_script(
            job, "import os,time; os.write(1,b'ready for shutdown'); time.sleep(5)",
            on_log=stop_on_output, shutdown=shutdown,
        )
        self.assertEqual(job.status, RenderJob.Status.CANCELED)
        self.assertIsNotNone(job.finished_at)

    def test_stop_during_pause_shutdown_wins_over_pause(self):
        job = RenderJob.objects.create(render=self.render)

        def control(chunk):
            if chunk.content == "ready":
                request_render_job_pause(job, self.user)
            elif chunk.content.startswith("Pause requested; waiting"):
                request_render_job_stop(job, self.user)

        self.execute_script(job, "import os,time; os.write(1,b'ready'); time.sleep(5)", on_log=control)
        self.assertEqual(job.status, RenderJob.Status.CANCELED)

    def pause_rebuild(self):
        target = self.root / "web" / "maps" / "pause_map"
        target.mkdir(parents=True)
        (target / "old-tile").write_text("old")
        job = RenderJob.objects.create(render=self.render, operation=RenderJob.Operation.REBUILD)

        def pause_after_some_tiles(*args):
            target.mkdir()
            (target / "partial-tile").write_text("completed new tile")
            return RenderProcessResult(-15, paused=True)

        with patch("renders.services.run_bluemap_process", side_effect=pause_after_some_tiles):
            execute_render_job(job)
        self.assertEqual(job.status, RenderJob.Status.PAUSED)
        self.assertTrue(job.rebuild_state)
        self.assertTrue((target / "partial-tile").exists())
        self.assertTrue(any(target.parent.glob(".rebuild-job-*")))
        return job, target

    def test_rebuild_resume_keeps_partial_tiles_and_does_not_force_or_stage_again(self):
        job, target = self.pause_rebuild()
        self.assertTrue(resume_render_job(job, self.user))

        def finish(*args):
            self.assertTrue((target / "partial-tile").exists())
            self.assertNotIn("--force-render", job.command)
            self.assertNotIn("-f", job.command)
            (target / "final-tile").write_text("done")
            return RenderProcessResult(0)

        with patch("renders.services.run_bluemap_process", side_effect=finish), patch(
            "renders.services.stage_render_output_rebuild"
        ) as stage:
            execute_render_job(job)
            stage.assert_not_called()
        self.assertEqual(job.status, RenderJob.Status.SUCCEEDED)
        self.assertTrue((target / "partial-tile").exists())
        self.assertTrue((target / "final-tile").exists())
        self.assertFalse(any(target.parent.glob(".rebuild-job-*")))
        self.assertEqual(job.rebuild_state, {})

    def test_stopping_paused_rebuild_restores_previous_output(self):
        job, target = self.pause_rebuild()
        self.assertTrue(request_render_job_stop(job, self.user))
        self.assertEqual(recover_interrupted_jobs(), [job.pk])
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.CANCELED)
        self.assertTrue((target / "old-tile").exists())
        self.assertFalse((target / "partial-tile").exists())

    def test_resume_handles_grouped_force_flags_in_custom_command(self):
        profile = self.render.project.default_bluemap_profile
        profile.command_template = '"{bluemap_cli}" -c "{config_dir}" -rf'
        profile.save(update_fields=["command_template"])
        job, target = self.pause_rebuild()
        resume_render_job(job, self.user)
        with patch("renders.services.run_bluemap_process", return_value=RenderProcessResult(0)):
            execute_render_job(job)
        self.assertEqual(job.status, RenderJob.Status.SUCCEEDED)
        self.assertNotIn("-rf", job.command)
        self.assertNotIn("--force-render", job.command)
        self.assertIn("-r", job.command)
        self.assertTrue((target / "partial-tile").exists())

    def test_canceling_queued_rebuild_resume_restores_previous_output(self):
        job, target = self.pause_rebuild()
        resume_render_job(job, self.user)
        self.assertTrue(cancel_queued_render_job(job, self.user))
        self.assertEqual(recover_interrupted_jobs(), [job.pk])
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.CANCELED)
        self.assertTrue((target / "old-tile").exists())
        self.assertFalse((target / "partial-tile").exists())

    def test_paused_job_does_not_occupy_worker_but_blocks_duplicate_render(self):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.PAUSED)
        other = Render.objects.create(atlas=self.render.atlas, display_name="Other", bluemap_map_id="other")
        queued = RenderJob.objects.create(render=other)
        claimed = claim_next_queued_job(max_running=1)
        try:
            self.assertEqual(claimed.pk, queued.pk)
            self.assertEqual(recover_interrupted_jobs(), [])
            with self.assertRaises(RenderConfigurationError):
                enqueue_render(self.render)
        finally:
            claimed._execution_lock.close()
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.PAUSED)

    def test_paused_job_never_executes_without_resume_request(self):
        job = RenderJob.objects.create(render=self.render, status=RenderJob.Status.PAUSED)
        with patch("renders.services.run_bluemap_process") as run:
            execute_render_job(job)
            run.assert_not_called()
        self.assertEqual(job.status, RenderJob.Status.PAUSED)

    def test_idle_worker_shutdown_leaves_queue_intact(self):
        job = RenderJob.objects.create(render=self.render)
        shutdown = threading.Event()
        shutdown.set()
        with patch("renders.management.commands.renderworker.threading.Event", return_value=shutdown):
            call_command("renderworker", once=True, stdout=io.StringIO())
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.QUEUED)

    def test_sigterm_handler_stops_claiming_and_passes_shutdown_event_to_execution(self):
        module = "renders.management.commands.renderworker"
        handlers = {}
        fake_job = Mock(id=123)
        future = Future()
        executor = Mock()
        executor.submit.return_value = future

        def register(signum, handler):
            handlers[signum] = handler
            return signal.SIG_DFL

        def wait_for_job(*args, **kwargs):
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            future.set_result(123)
            return {future}, set()

        with patch(f"{module}.signal.signal", side_effect=register), patch(
            f"{module}.ThreadPoolExecutor", return_value=executor
        ), patch(f"{module}.claim_next_queued_job", return_value=fake_job) as claim, patch(
            f"{module}.wait", side_effect=wait_for_job
        ):
            call_command("renderworker", stdout=io.StringIO())

        self.assertEqual(claim.call_count, 1)
        self.assertTrue(executor.submit.call_args.args[-1].is_set())
        executor.shutdown.assert_called_once_with(wait=True)
        self.assertEqual(handlers[signal.SIGTERM], signal.SIG_DFL)
