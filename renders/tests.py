from tempfile import TemporaryDirectory
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings

from bluemap_configs.models import BlueMapProfile
from projects.models import (
    Atlas,
    MinecraftResourceSource,
    Project,
    ProjectVisibleWorld,
    Render,
    WorldFolder,
)
from .models import RenderJob, RenderLogChunk
from .processes import RenderProcessResult, run_bluemap_process, signal_render_process
from .services import (
    RenderConfigurationError,
    build_command,
    build_marker_command,
    claim_next_queued_job,
    enqueue_render,
    execute_render_job,
    get_or_create_render_config,
    run_render,
    request_render_job_stop,
)


class RenderRunnerTests(TestCase):
    def create_render(self):
        suffix = BlueMapProfile.objects.count() + 1
        temp_dir = TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        world_path = Path(temp_dir.name) / f"world-{suffix}"
        world_path.mkdir()
        (world_path / "level.dat").write_bytes(b"")
        profile = BlueMapProfile.objects.create(
            name=f"Default {suffix}",
            slug=f"default-{suffix}",
        )
        project = Project.objects.create(
            name=f"Survival Server {suffix}",
            default_bluemap_profile=profile,
        )
        world = WorldFolder.objects.create(
            display_name=f"Overworld {suffix}",
            source_path=str(world_path.resolve()),
        )
        ProjectVisibleWorld.objects.create(project=project, world_folder=world)
        atlas = Atlas.objects.create(
            project=project,
            world_folder=world,
            display_name="Overworld",
        )
        return Render.objects.create(
            atlas=atlas,
            bluemap_map_id=f"overworld-hd-{suffix}",
            display_name="HD 4K",
            dimension=Render.Dimension.OVERWORLD,
        )

    def test_missing_bluemap_executable_creates_failed_job_with_log(self):
        with TemporaryDirectory() as config_dir, TemporaryDirectory() as webroot_dir:
            with override_settings(
                BLUEMAP_CLI_PATH="definitely-not-installed-bluemap",
                BLUEMAP_CONFIG_DIR=Path(config_dir),
                BLUEMAP_WEBROOT_DIR=Path(webroot_dir),
            ):
                render = self.create_render()

                job = run_render(render)

                self.assertEqual(job.status, RenderJob.Status.FAILED)
                self.assertTrue(job.log_chunks.filter(content__contains="not found").exists())
                self.assertTrue(render.config.generated_file.path.endswith("overworld-hd-1.conf"))

    def test_jar_cli_path_builds_java_command(self):
        with TemporaryDirectory() as config_dir, TemporaryDirectory() as webroot_dir:
            with override_settings(
                BLUEMAP_CLI_PATH="C:/Tools/BlueMap-cli.jar",
                BLUEMAP_JAVA_PATH="java",
                BLUEMAP_CONFIG_DIR=Path(config_dir),
                BLUEMAP_WEBROOT_DIR=Path(webroot_dir),
            ):
                render = self.create_render()
                render_config = get_or_create_render_config(render)

                command = build_command(render_config)

                self.assertEqual(command[0], "java")
                self.assertEqual(command[2:4], ["-jar", "C:/Tools/BlueMap-cli.jar"])
                self.assertTrue(command[1].startswith("-Djava.io.tmpdir="))
                self.assertIn("-c", command)
                self.assertIn(str(Path(config_dir).as_posix()), command)

    def test_jar_cli_path_uses_configured_java_path(self):
        with TemporaryDirectory() as config_dir, TemporaryDirectory() as webroot_dir:
            with override_settings(
                BLUEMAP_CLI_PATH="C:/Tools/BlueMap-cli.jar",
                BLUEMAP_JAVA_PATH="C:/Java/bin/java.exe",
                BLUEMAP_CONFIG_DIR=Path(config_dir),
                BLUEMAP_WEBROOT_DIR=Path(webroot_dir),
            ):
                render = self.create_render()
                render_config = get_or_create_render_config(render)

                command = build_command(render_config)

                self.assertEqual(command[0], "C:/Java/bin/java.exe")
                self.assertEqual(command[2:4], ["-jar", "C:/Tools/BlueMap-cli.jar"])

    def test_build_command_can_force_full_render(self):
        render = self.create_render()
        render_config = get_or_create_render_config(render)

        command = build_command(render_config, force_render=True)

        self.assertIn("--force-render", command)

    def test_build_command_discovers_forge_mods_and_minecraft_version(self):
        with TemporaryDirectory() as config_dir, TemporaryDirectory() as webroot_dir:
            with override_settings(
                BLUEMAP_CLI_PATH="C:/Tools/BlueMap-cli.jar",
                BLUEMAP_JAVA_PATH="java",
                BLUEMAP_CONFIG_DIR=Path(config_dir),
                BLUEMAP_WEBROOT_DIR=Path(webroot_dir),
            ):
                render = self.create_render()
                world_path = Path(render.world_folder.source_path)
                server_root = world_path.parent
                mods_path = server_root / "mods"
                mods_path.mkdir()
                (mods_path / "create.jar").write_bytes(b"")
                (server_root / "libraries" / "net" / "minecraft" / "server" / "1.20.1").mkdir(
                    parents=True
                )
                render_config = get_or_create_render_config(render)

                command = build_command(render_config)

                self.assertEqual(command[command.index("--mods") + 1], mods_path.as_posix())
                self.assertEqual(command[command.index("--mc-version") + 1], "1.20.1")
                self.assertEqual(
                    command[command.index("--maps") + 1],
                    render.bluemap_map_id.replace("-", "_"),
                )

    def test_build_command_uses_registered_world_resource_source(self):
        render = self.create_render()
        world_path = Path(render.world_folder.source_path)
        mods_path = world_path.parent / "registered-mods"
        mods_path.mkdir()
        (mods_path / "create.jar").write_bytes(b"")
        source = MinecraftResourceSource.objects.create(
            display_name="Create Pack",
            root_path=str(world_path.parent),
            mods_path=str(mods_path),
            minecraft_version="1.20.1",
            mod_loader=MinecraftResourceSource.ModLoader.FORGE,
        )
        render.world_folder.default_resource_source = source
        render.world_folder.save(update_fields=["default_resource_source"])
        render_config = get_or_create_render_config(render)

        command = build_command(render_config)

        self.assertEqual(command[command.index("--mods") + 1], mods_path.as_posix())
        self.assertEqual(command[command.index("--mc-version") + 1], "1.20.1")

    def test_build_command_can_disable_inherited_mod_resources(self):
        render = self.create_render()
        world_path = Path(render.world_folder.source_path)
        mods_path = world_path.parent / "disabled-mods"
        mods_path.mkdir()
        (mods_path / "create.jar").write_bytes(b"")
        source = MinecraftResourceSource.objects.create(
            display_name="Create Pack",
            root_path=str(world_path.parent),
            mods_path=str(mods_path),
            minecraft_version="1.20.1",
        )
        render.world_folder.default_resource_source = source
        render.world_folder.save(update_fields=["default_resource_source"])
        render.resource_mode = Render.ResourceMode.DISABLED
        render.save(update_fields=["resource_mode"])
        render_config = get_or_create_render_config(render)

        command = build_command(render_config)

        self.assertNotIn("--mods", command)
        self.assertEqual(command[command.index("--mc-version") + 1], "1.20.1")

    def test_enqueue_render_rejects_existing_active_job(self):
        render = self.create_render()
        RenderJob.objects.create(render=render, status=RenderJob.Status.RUNNING)

        with self.assertRaises(RenderConfigurationError):
            enqueue_render(render)

        self.assertEqual(render.jobs.count(), 1)

    def test_enqueue_render_leaves_job_queued_for_worker(self):
        render = self.create_render()

        job = enqueue_render(render)

        self.assertEqual(job.status, RenderJob.Status.QUEUED)
        self.assertEqual(job.operation, RenderJob.Operation.UPDATE)
        self.assertIsNone(job.started_at)

    def test_enqueue_render_can_queue_rebuild(self):
        render = self.create_render()

        job = enqueue_render(render, operation=RenderJob.Operation.REBUILD)

        self.assertEqual(job.status, RenderJob.Status.QUEUED)
        self.assertEqual(job.operation, RenderJob.Operation.REBUILD)

    def test_marker_command_uses_dedicated_cli_operation(self):
        render = self.create_render()
        render_config = get_or_create_render_config(render)

        command = build_marker_command(render_config)

        self.assertIn("--markers", command)
        self.assertNotIn("-r", command)
        self.assertNotIn("--render", command)
        self.assertNotIn("-m", command)
        self.assertNotIn("--maps", command)
        self.assertNotIn("--mods", command)

    def test_marker_command_rejects_map_filtering(self):
        render = self.create_render()
        render_config = get_or_create_render_config(render)
        render_config.profile.marker_command_template = (
            '"{bluemap_cli}" -c "{config_dir}" --markers --maps "{map_id}"'
        )
        render_config.profile.save(update_fields=["marker_command_template"])

        with self.assertRaisesMessage(
            RenderConfigurationError,
            "cannot include -m or --maps",
        ):
            build_marker_command(render_config)

    def test_marker_job_does_not_require_world_files_or_render_tiles(self):
        with TemporaryDirectory() as config_dir, TemporaryDirectory() as webroot_dir:
            render = self.create_render()
            world = render.world_folder
            (Path(world.source_path) / "level.dat").unlink()
            job = RenderJob.objects.create(
                render=render,
                operation=RenderJob.Operation.MARKERS,
            )

            with override_settings(
                BLUEMAP_CLI_PATH="bluemap",
                BLUEMAP_CONFIG_DIR=Path(config_dir),
                BLUEMAP_WEBROOT_DIR=Path(webroot_dir),
                BLUEMAP_TMP_DIR=Path(config_dir) / "tmp",
            ), patch(
                "renders.services.run_bluemap_process",
                return_value=RenderProcessResult(0),
            ) as run:
                job = execute_render_job(job)

            self.assertEqual(job.status, RenderJob.Status.SUCCEEDED)
            self.assertIn("--markers", job.command)
            self.assertNotIn("-r", job.command)
            run.assert_called_once()
            world.refresh_from_db()
            self.assertTrue(world.is_active)
            render.refresh_from_db()
            self.assertEqual(
                render.published_marker_snapshot,
                {"version": 1, "sets": {}},
            )
            self.assertIsNotNone(render.markers_published_at)

    def test_enqueue_render_fails_and_archives_world_when_world_folder_is_missing(self):
        render = self.create_render()
        world = render.atlas.world_folder
        (Path(world.source_path) / "level.dat").unlink()

        job = enqueue_render(render)

        self.assertEqual(job.status, RenderJob.Status.FAILED)
        self.assertTrue(job.log_chunks.filter(content__contains="not found on disk").exists())
        world.refresh_from_db()
        self.assertFalse(world.is_active)

    def test_enqueue_render_fails_when_world_folder_is_archived(self):
        render = self.create_render()
        world = render.atlas.world_folder
        world.is_active = False
        world.save(update_fields=["is_active"])

        job = enqueue_render(render)

        self.assertEqual(job.status, RenderJob.Status.FAILED)
        self.assertTrue(job.log_chunks.filter(content__contains="world folder for this Render is archived").exists())
        world.refresh_from_db()
        self.assertFalse(world.is_active)

    def test_execute_render_job_fails_and_archives_world_when_world_folder_disappears(self):
        render = self.create_render()
        world = render.atlas.world_folder
        job = RenderJob.objects.create(render=render, status=RenderJob.Status.RUNNING)
        (Path(world.source_path) / "level.dat").unlink()

        job = execute_render_job(job)

        self.assertEqual(job.status, RenderJob.Status.FAILED)
        self.assertTrue(job.log_chunks.filter(content__contains="World Folder has been archived").exists())
        world.refresh_from_db()
        self.assertFalse(world.is_active)

    def test_execute_render_job_fails_when_world_folder_is_archived(self):
        render = self.create_render()
        world = render.atlas.world_folder
        world.is_active = False
        world.save(update_fields=["is_active"])
        job = RenderJob.objects.create(render=render, status=RenderJob.Status.RUNNING)

        job = execute_render_job(job)

        self.assertEqual(job.status, RenderJob.Status.FAILED)
        self.assertTrue(job.log_chunks.filter(content__contains="Restore the World Folder").exists())

    def test_successful_rebuild_replaces_previous_map_output(self):
        with TemporaryDirectory() as config_dir, TemporaryDirectory() as webroot_dir:
            webroot = Path(webroot_dir)
            render = self.create_render()
            map_dir = webroot / "maps" / render.bluemap_map_id.replace("-", "_")
            map_dir.mkdir(parents=True)
            (map_dir / "old-tile").write_text("old", encoding="utf-8")
            job = RenderJob.objects.create(
                render=render,
                operation=RenderJob.Operation.REBUILD,
            )

            def complete_rebuild(*args, **kwargs):
                map_dir.mkdir(parents=True)
                (map_dir / "new-tile").write_text("new", encoding="utf-8")
                return RenderProcessResult(0)

            with override_settings(
                BLUEMAP_CLI_PATH="bluemap",
                BLUEMAP_CONFIG_DIR=Path(config_dir),
                BLUEMAP_WEBROOT_DIR=webroot,
                BLUEMAP_TMP_DIR=Path(config_dir) / "tmp",
            ), patch("renders.services.run_bluemap_process", side_effect=complete_rebuild):
                job = execute_render_job(job)

            self.assertEqual(job.status, RenderJob.Status.SUCCEEDED)
            self.assertIn("--force-render", job.command)
            self.assertFalse((map_dir / "old-tile").exists())
            self.assertTrue((map_dir / "new-tile").exists())
            self.assertFalse(any((webroot / "maps").glob(".rebuild-job-*")))

    def test_failed_rebuild_restores_previous_map_output(self):
        with TemporaryDirectory() as config_dir, TemporaryDirectory() as webroot_dir:
            webroot = Path(webroot_dir)
            render = self.create_render()
            map_dir = webroot / "maps" / render.bluemap_map_id.replace("-", "_")
            map_dir.mkdir(parents=True)
            (map_dir / "old-tile").write_text("old", encoding="utf-8")
            job = RenderJob.objects.create(
                render=render,
                operation=RenderJob.Operation.REBUILD,
            )

            def fail_rebuild(*args, **kwargs):
                map_dir.mkdir(parents=True)
                (map_dir / "partial-tile").write_text("partial", encoding="utf-8")
                return RenderProcessResult(1)

            with override_settings(
                BLUEMAP_CLI_PATH="bluemap",
                BLUEMAP_CONFIG_DIR=Path(config_dir),
                BLUEMAP_WEBROOT_DIR=webroot,
                BLUEMAP_TMP_DIR=Path(config_dir) / "tmp",
            ), patch("renders.services.run_bluemap_process", side_effect=fail_rebuild):
                job = execute_render_job(job)

            self.assertEqual(job.status, RenderJob.Status.FAILED)
            self.assertTrue((map_dir / "old-tile").exists())
            self.assertFalse((map_dir / "partial-tile").exists())
            self.assertFalse(any((webroot / "maps").glob(".rebuild-job-*")))
            render.refresh_from_db()
            self.assertIsNone(render.published_marker_snapshot)

    def test_claim_next_queued_job_respects_global_running_limit(self):
        first_render = self.create_render()
        second_render = self.create_render()
        RenderJob.objects.create(render=first_render, status=RenderJob.Status.RUNNING)
        RenderJob.objects.create(render=second_render, status=RenderJob.Status.QUEUED)

        claimed = claim_next_queued_job(max_running=1)

        self.assertIsNone(claimed)

    def test_claim_next_queued_job_marks_oldest_job_running(self):
        render = self.create_render()
        job = RenderJob.objects.create(render=render, status=RenderJob.Status.QUEUED)

        claimed = claim_next_queued_job(max_running=1)

        self.assertEqual(claimed.id, job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.RUNNING)
        self.assertIsNotNone(job.started_at)

    def run_python_job(self, script, *, timeout=0, on_log=None):
        """Exercise the real process runner; the child cannot run for more than 10 seconds."""
        render = self.create_render()
        job = RenderJob.objects.create(render=render)
        create_log = RenderLogChunk.objects.create

        def save_log(**kwargs):
            chunk = create_log(**kwargs)
            if on_log:
                on_log(chunk)
            return chunk

        with TemporaryDirectory() as root:
            with override_settings(
                BLUEMAP_CONFIG_DIR=Path(root) / "config",
                BLUEMAP_WEBROOT_DIR=Path(root) / "web",
                BLUEMAP_TMP_DIR=Path(root) / "tmp",
                BLUEMAP_RENDER_TIMEOUT_SECONDS=timeout,
            ), patch("renders.services.build_command", return_value=[sys.executable, "-u", "-c", script]), patch(
                "renders.processes.PROCESS_POLL_SECONDS", 0.02
            ), patch("renders.processes.STOP_GRACE_SECONDS", 0.1), patch(
                "renders.processes.RenderLogChunk.objects.create", side_effect=save_log
            ):
                execute_render_job(job)
        job.refresh_from_db()
        return job

    def test_logs_are_persisted_before_process_exits_with_no_runtime_limit(self):
        with TemporaryDirectory() as root:
            release = Path(root) / "release"
            seen = set()

            def on_log(chunk):
                seen.add(chunk.stream)
                if {"stdout", "stderr"} <= seen:
                    release.touch()

            script = (
                "import os,time,sys; from pathlib import Path\n"
                "os.write(1, 'progress: español'.encode('utf-8'))\n"
                "os.write(2, b'warning without newline')\n"
                f"release=Path({str(release)!r})\n"
                "deadline=time.monotonic()+5\n"
                "while not release.exists() and time.monotonic()<deadline: time.sleep(0.01)\n"
                "sys.exit(0 if release.exists() else 7)\n"
            )
            job = self.run_python_job(script, on_log=on_log)

        self.assertEqual(job.status, RenderJob.Status.SUCCEEDED)
        self.assertEqual(job.exit_code, 0)
        self.assertTrue(job.log_chunks.filter(content="progress: español").exists())
        self.assertTrue(job.log_chunks.filter(content="warning without newline").exists())

    def test_timeout_preserves_stdout_and_stderr(self):
        job = self.run_python_job(
            "import os,time; os.write(1,b'rendering region'); os.write(2,b'model warning'); time.sleep(10)",
            timeout=1,
        )

        self.assertEqual(job.status, RenderJob.Status.FAILED)
        self.assertIsNotNone(job.finished_at)
        self.assertTrue(job.log_chunks.filter(content="rendering region").exists())
        self.assertTrue(job.log_chunks.filter(content="model warning").exists())
        self.assertTrue(job.log_chunks.filter(content__contains="timed out after 1 seconds").exists())

    def test_stop_request_terminates_real_running_process_and_keeps_logs(self):
        user = User.objects.create_user(username="operator", is_superuser=True)
        requests = []

        def on_log(chunk):
            if chunk.content == "ready to render" and not requests:
                requests.append(request_render_job_stop(chunk.job, user))

        job = self.run_python_job(
            "import os,time; os.write(1,b'ready to render'); time.sleep(10)", on_log=on_log,
        )

        self.assertEqual(requests, [True])
        self.assertEqual(job.status, RenderJob.Status.CANCELED)
        self.assertIsNotNone(job.finished_at)
        self.assertIsNotNone(job.exit_code)
        self.assertTrue(job.log_chunks.filter(content="ready to render").exists())
        self.assertTrue(job.log_chunks.filter(content="Stop requested by operator.").exists())
        self.assertFalse(request_render_job_stop(job, user))

    def test_stop_during_config_generation_is_not_overwritten_and_does_not_launch(self):
        from .services import write_render_config

        user = User.objects.create_user(username="operator", is_superuser=True)
        render = self.create_render()
        job = RenderJob.objects.create(render=render, status=RenderJob.Status.RUNNING)

        def write_then_stop(*args, **kwargs):
            result = write_render_config(*args, **kwargs)
            self.assertTrue(request_render_job_stop(job, user))
            return result

        with TemporaryDirectory() as root, override_settings(
            BLUEMAP_CONFIG_DIR=Path(root) / "config", BLUEMAP_WEBROOT_DIR=Path(root) / "web",
        ), patch("renders.services.write_render_config", side_effect=write_then_stop), patch(
            "renders.services.run_bluemap_process"
        ) as run:
            execute_render_job(job)

        job.refresh_from_db()
        self.assertEqual(job.status, RenderJob.Status.CANCELED)
        self.assertIsNotNone(job.finished_at)
        run.assert_not_called()

    def test_stopping_job_blocks_new_jobs_and_counts_towards_worker_limit(self):
        render = self.create_render()
        RenderJob.objects.create(render=render, status=RenderJob.Status.STOPPING)
        second_render = self.create_render()
        RenderJob.objects.create(render=second_render)

        self.assertIsNone(claim_next_queued_job(max_running=1))
        with self.assertRaises(RenderConfigurationError):
            enqueue_render(render)

    def test_stopped_rebuild_restores_old_output_and_does_not_publish_markers(self):
        with TemporaryDirectory() as root:
            render = self.create_render()
            webroot = Path(root) / "web"
            map_dir = webroot / "maps" / render.bluemap_map_id.replace("-", "_")
            map_dir.mkdir(parents=True)
            (map_dir / "old-tile").write_text("old")
            job = RenderJob.objects.create(render=render, operation=RenderJob.Operation.REBUILD)

            def stopped_rebuild(*args):
                map_dir.mkdir(parents=True)
                (map_dir / "partial-tile").write_text("partial")
                return RenderProcessResult(-15, stopped=True)

            with override_settings(
                BLUEMAP_CONFIG_DIR=Path(root) / "config", BLUEMAP_WEBROOT_DIR=webroot,
                BLUEMAP_TMP_DIR=Path(root) / "tmp",
            ), patch("renders.services.run_bluemap_process", side_effect=stopped_rebuild):
                execute_render_job(job)

            self.assertEqual(job.status, RenderJob.Status.CANCELED)
            self.assertTrue((map_dir / "old-tile").exists())
            self.assertFalse((map_dir / "partial-tile").exists())
            self.assertFalse(any((webroot / "maps").glob(".rebuild-job-*")))
            render.refresh_from_db()
            self.assertIsNone(render.published_marker_snapshot)

    def test_shutdown_escalates_if_process_ignores_stop_request(self):
        job = RenderJob.objects.create(render=self.create_render(), status=RenderJob.Status.RUNNING)
        process = Mock(returncode=None)
        process.poll.side_effect = lambda: process.returncode

        def wait(timeout=None):
            if process.returncode is None:
                raise subprocess.TimeoutExpired("test", timeout)
            return process.returncode

        process.wait.side_effect = wait

        def launch(*args, **kwargs):
            RenderJob.objects.filter(pk=job.pk).update(status=RenderJob.Status.STOPPING)
            return process

        def signal_process(child, *, force=False):
            if force:
                child.returncode = -9

        with TemporaryDirectory() as root, override_settings(
            BLUEMAP_TMP_DIR=Path(root), BLUEMAP_CONFIG_DIR=Path(root), BLUEMAP_RENDER_TIMEOUT_SECONDS=0,
        ), patch("renders.processes.subprocess.Popen", side_effect=launch), patch(
            "renders.processes.signal_render_process", side_effect=signal_process
        ) as signals, patch("renders.processes.STOP_GRACE_SECONDS", 0):
            result = run_bluemap_process(job, ["test"], {})

        self.assertTrue(result.stopped)
        self.assertEqual(result.returncode, -9)
        self.assertFalse(signals.call_args_list[0].kwargs.get("force", False))
        self.assertTrue(signals.call_args_list[1].kwargs["force"])
        self.assertTrue(job.log_chunks.filter(content__contains="forcing termination").exists())
        process.wait.assert_any_call()

    def test_posix_stop_targets_only_the_jobs_process_group(self):
        posix = SimpleNamespace(name="posix", killpg=Mock())
        process = Mock(pid=12345)
        with patch("renders.processes.os", posix), patch(
            "renders.processes.signal", SimpleNamespace(SIGTERM=15, SIGKILL=9)
        ):
            signal_render_process(process)
            signal_render_process(process, force=True)

        self.assertEqual([call.args for call in posix.killpg.call_args_list], [(12345, 15), (12345, 9)])
        process.terminate.assert_not_called()

# Create your tests here.
