import hashlib
import os
import shlex
import shutil
import subprocess
import uuid
from pathlib import Path

from django.db import transaction
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from accounts.models import ProjectMembership
from bluemap_configs.models import (
    BlueMapProfile,
    BlueMapRenderConfig,
    ConfigRevision,
    GeneratedConfigFile,
)
from projects.models import Render
from projects.markers import build_marker_snapshot
from projects.world_discovery import detect_server_minecraft_version, world_folder_exists
from .models import RenderJob, RenderLogChunk
from .ownership import RenderExecutionLock, RenderJobLock
from .processes import requested_job_status, run_bluemap_process


class RenderConfigurationError(RuntimeError):
    pass


ACTIVE_RENDER_STATUSES = [
    RenderJob.Status.QUEUED,
    RenderJob.Status.RUNNING,
    RenderJob.Status.STOPPING,
    RenderJob.Status.PAUSING,
    RenderJob.Status.PAUSED,
]

RUNNING_RENDER_STATUSES = [RenderJob.Status.RUNNING, RenderJob.Status.STOPPING, RenderJob.Status.PAUSING]
STOPPABLE_RENDER_STATUSES = [RenderJob.Status.RUNNING, RenderJob.Status.PAUSING, RenderJob.Status.PAUSED]
EXECUTABLE_JOB_STATUSES = [RenderJob.Status.QUEUED, *RUNNING_RENDER_STATUSES]


def user_can_trigger_render(user, render: Render) -> bool:
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return ProjectMembership.objects.filter(
        user=user,
        project=render.project,
        role=ProjectMembership.Role.PROJECT_ADMINISTRATOR,
    ).exists()


def get_or_create_render_config(render: Render) -> BlueMapRenderConfig:
    if hasattr(render, "config"):
        return render.config

    profile = render.project.default_bluemap_profile or BlueMapProfile.objects.filter(
        is_active=True
    ).first()
    if profile is None:
        raise RenderConfigurationError(
            "No BlueMap profile is configured. Create one in Django Admin first."
        )
    return BlueMapRenderConfig.objects.create(render=render, profile=profile)


def preview_render_config(render: Render) -> tuple[BlueMapRenderConfig, str]:
    render_config = get_or_create_render_config(render)
    return render_config, render_config.generate_content()


def write_render_config(
    render_config: BlueMapRenderConfig,
    user=None,
    marker_snapshot=None,
    frozen_content=None,
) -> Path:
    directory = render_config.config_directory()
    from rendering_extensions.runtime import viewer_directory
    webroot = viewer_directory(render_config.render) if directory != settings.BLUEMAP_CONFIG_DIR else settings.BLUEMAP_WEBROOT_DIR
    ensure_bluemap_runtime_config(directory, webroot=webroot)
    path = render_config.config_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    old_content = path.read_text(encoding="utf-8") if path.exists() else ""
    new_content = frozen_content if frozen_content is not None else render_config.generate_content(marker_snapshot=marker_snapshot)
    path.write_text(new_content, encoding="utf-8")

    ConfigRevision.objects.create(
        render_config=render_config,
        old_content=old_content,
        new_content=new_content,
        created_by=user if getattr(user, "is_authenticated", False) else None,
    )
    render_config.last_generated_at = timezone.now()
    render_config.save(update_fields=["last_generated_at"])

    GeneratedConfigFile.objects.update_or_create(
        render_config=render_config,
        defaults={
            "path": str(path),
            "content_hash": hashlib.sha256(new_content.encode("utf-8")).hexdigest(),
            "last_written_at": timezone.now(),
        },
    )
    return path


def ensure_bluemap_runtime_config(config_dir=None, *, webroot=None) -> None:
    config_dir = config_dir or settings.BLUEMAP_CONFIG_DIR
    webroot = webroot or settings.BLUEMAP_WEBROOT_DIR
    config_dir.mkdir(parents=True, exist_ok=True)
    settings.BLUEMAP_WEBROOT_DIR.mkdir(parents=True, exist_ok=True)
    (config_dir / "maps").mkdir(parents=True, exist_ok=True)
    (config_dir / "storages").mkdir(parents=True, exist_ok=True)

    write_managed_file(
        config_dir / "webapp.conf",
        (
            "## Managed by AtlasCrafter\n"
            "enabled: true\n"
            f'webroot: "{webroot.as_posix()}"\n'
            "update-settings-file: true\n"
            "use-cookies: true\n"
            "default-to-flat-view: false\n"
            "min-zoom-distance: 5\n"
            "max-zoom-distance: 100000\n"
            "resolution-default: 1\n"
            "hires-slider-max: 500\n"
            "hires-slider-default: 100\n"
            "hires-slider-min: 0\n"
            "lowres-slider-max: 7000\n"
            "lowres-slider-default: 2000\n"
            "lowres-slider-min: 500\n"
            "scripts: []\n"
            "styles: []\n"
        ),
    )
    write_managed_file(
        config_dir / "storages" / "file.conf",
        (
            "## Managed by AtlasCrafter\n"
            "storage-type: file\n"
            f'root: "{(settings.BLUEMAP_WEBROOT_DIR / "maps").as_posix()}"\n'
            "compression: gzip\n"
        ),
    )
    write_managed_file(
        config_dir / "webserver.conf",
        (
            "## Managed by AtlasCrafter\n"
            "enabled: true\n"
            f'webroot: "{webroot.as_posix()}"\n'
            "port: 8100\n"
            "log: {\n"
            '  file: "data/logs/webserver.log"\n'
            "  append: false\n"
            '  format: "%1$s \\"%3$s %4$s %5$s\\" %6$s %7$s"\n'
            "}\n"
        ),
    )


def write_managed_file(path: Path, content: str) -> None:
    if path.exists():
        existing = path.read_text(encoding="utf-8")
        is_managed = existing.startswith("## Managed by AtlasCrafter") or existing.startswith(
            "## Managed by BlueMap Web UI Panel"
        )
        is_bluemap_example = existing.startswith("##") and "BlueMap" in existing[:200]
        if not is_managed and not is_bluemap_example:
            return
    path.write_text(content, encoding="utf-8")


def build_command(
    render_config: BlueMapRenderConfig,
    *,
    force_render: bool = False,
) -> list[str]:
    command = parse_command_template(
        render_config.profile.command_template,
        render_config,
    )
    command = add_bluemap_render_options(command, render_config.render)
    if force_render and not has_command_option(command, "-f", "--force-render"):
        command.append("--force-render")
    return wrap_cli_jar(command)


def build_marker_command(render_config: BlueMapRenderConfig) -> list[str]:
    if "{marker_sets}" not in render_config.profile.config_template:
        raise RenderConfigurationError(
            f"BlueMap profile '{render_config.profile.name}' cannot publish markers because "
            "its map config template does not include {marker_sets}."
        )
    command = parse_command_template(
        render_config.profile.marker_command_template,
        render_config,
    )
    if has_command_option(command, "-r", "--render"):
        raise RenderConfigurationError(
            "The BlueMap marker command cannot include -r or --render."
        )
    if has_command_option(command, "-m", "--maps"):
        raise RenderConfigurationError(
            "The BlueMap marker command cannot include -m or --maps. "
            "BlueMap 5.22 can silently skip marker publication when map filtering is enabled."
        )
    if not has_command_option(command, "--markers"):
        command.append("--markers")
    return wrap_cli_jar(command)


def parse_command_template(template: str, render_config: BlueMapRenderConfig) -> list[str]:
    command_string = template.format(**render_config.context())
    command = shlex.split(command_string, posix=os.name != "nt")
    return [argument.strip('"') for argument in command]


def wrap_cli_jar(command: list[str]) -> list[str]:
    if command and command[0].lower().endswith(".jar"):
        return [
            settings.BLUEMAP_JAVA_PATH,
            f"-Djava.io.tmpdir={settings.BLUEMAP_TMP_DIR.as_posix()}",
            "-jar",
            command[0],
            *command[1:],
        ]
    return command


def add_bluemap_render_options(command: list[str], render: Render) -> list[str]:
    command = list(command)
    if not has_command_option(command, "-m", "--maps"):
        command.extend(["--maps", render.bluemap_map_id.replace("-", "_")])

    mods_path, minecraft_version = resolve_render_resources(render)
    if mods_path is not None:
        if not has_command_option(command, "-n", "--mods"):
            command.extend(["--mods", mods_path.as_posix()])

    if minecraft_version and not has_command_option(command, "-v", "--mc-version"):
        command.extend(["--mc-version", minecraft_version])

    return command


def resolve_render_resources(render: Render) -> tuple[Path | None, str | None]:
    world = render.world_folder
    inherited_source = world.default_resource_source
    if inherited_source is None and world.minecraft_server_id:
        inherited_source = world.minecraft_server.resource_source

    source = inherited_source
    load_mods = False
    if render.resource_mode == Render.ResourceMode.SOURCE:
        source = render.resource_source
        load_mods = source is not None
    elif render.resource_mode == Render.ResourceMode.CUSTOM:
        mods_path = Path(render.custom_mods_path) if render.custom_mods_path else None
        return valid_mods_path(mods_path), render.minecraft_version_override or None
    elif render.resource_mode == Render.ResourceMode.DISABLED:
        load_mods = False
    elif source is not None:
        load_mods = source.load_mod_resources_by_default

    minecraft_version = render.minecraft_version_override or (
        source.minecraft_version if source else None
    )
    mods_path = valid_mods_path(Path(source.mods_path)) if source and load_mods else None
    if source is not None or render.resource_mode == Render.ResourceMode.DISABLED:
        return mods_path, minecraft_version

    server_root = discover_server_root(Path(world.source_path))
    if server_root is None:
        return None, minecraft_version
    return valid_mods_path(server_root / "mods"), (
        minecraft_version or detect_server_minecraft_version(server_root)
    )


def valid_mods_path(path: Path | None) -> Path | None:
    if path is None or not path.is_dir() or not any(path.glob("*.jar")):
        return None
    return path


def has_command_option(command: list[str], *options: str) -> bool:
    return any(
        argument in options
        or any(argument.startswith(f"{option}=") for option in options)
        for argument in command
    )


def discover_server_root(world_path: Path) -> Path | None:
    source_root = Path(settings.SOURCE_WORLDS_DIR).resolve()
    current = world_path.resolve()

    for _ in range(5):
        has_mods = (current / "mods").is_dir()
        has_minecraft_libraries = (
            current / "libraries" / "net" / "minecraft" / "server"
        ).is_dir()
        if has_mods or has_minecraft_libraries:
            return current
        if current == source_root or current.parent == current:
            break
        current = current.parent

    return None


def has_active_render_job(render: Render) -> bool:
    return render.jobs.filter(status__in=ACTIVE_RENDER_STATUSES).exists()


def cancel_queued_render_job(job: RenderJob, user=None) -> bool:
    if user is not None and not user_can_trigger_render(user, job.render):
        raise PermissionDenied("You do not have permission to cancel this Render job.")

    with transaction.atomic():
        locked_job = RenderJob.objects.select_for_update().get(id=job.id)
        if locked_job.status != RenderJob.Status.QUEUED:
            return False
        if locked_job.rebuild_state:
            # Canceling a queued rebuild resume still needs asynchronous backup cleanup.
            locked_job.status = RenderJob.Status.STOPPING
            locked_job.save(update_fields=["status", "updated_at"])
            return True
        locked_job.status = RenderJob.Status.CANCELED
        locked_job.finished_at = timezone.now()
        locked_job.save(update_fields=["status", "finished_at", "updated_at"])
        return True


def request_render_job_stop(job: RenderJob, user) -> bool:
    if not user_can_trigger_render(user, job.render):
        raise PermissionDenied("You do not have permission to stop this Render job.")

    with transaction.atomic():
        changed = RenderJob.objects.filter(pk=job.pk, status__in=STOPPABLE_RENDER_STATUSES).update(
            status=RenderJob.Status.STOPPING,
            updated_at=timezone.now(),
        )
        if changed:
            RenderLogChunk.objects.create(
                job=job, stream="stderr", content=f"Stop requested by {user.get_username()}."
            )
    return bool(changed)


def request_render_job_pause(job: RenderJob, user) -> bool:
    if not user_can_trigger_render(user, job.render):
        raise PermissionDenied("You do not have permission to pause this Render job.")
    with transaction.atomic():
        changed = RenderJob.objects.filter(pk=job.pk, status=RenderJob.Status.RUNNING).update(
            status=RenderJob.Status.PAUSING, updated_at=timezone.now(),
        )
        if changed:
            RenderLogChunk.objects.create(job=job, stream="stderr", content=f"Pause requested by {user.get_username()}.")
    return bool(changed)


def resume_render_job(job: RenderJob, user) -> bool:
    if not user_can_trigger_render(user, job.render):
        raise PermissionDenied("You do not have permission to resume this Render job.")
    with transaction.atomic():
        changed = RenderJob.objects.filter(pk=job.pk, status=RenderJob.Status.PAUSED).update(
            status=RenderJob.Status.QUEUED, exit_code=None, finished_at=None, updated_at=timezone.now(),
        )
        if changed:
            from .logs import invalidate_progress
            invalidate_progress(job)
            RenderLogChunk.objects.create(job=job, stream="stdout", content=f"Resume requested by {user.get_username()}.")
    return bool(changed)


def without_force_render(command):
    result = []
    for argument in command:
        if argument in ("-f", "--force-render"):
            continue
        # Apache CLI also permits grouped boolean flags such as -rf.
        if argument.startswith("-") and not argument.startswith("--") and len(argument) > 2:
            flags = argument[1:]
            if set(flags) <= set("abefghrsuwV") and "f" in flags:
                argument = "-" + flags.replace("f", "")
        result.append(argument)
    return result


def enqueue_render(
    render: Render,
    requested_by=None,
    operation: str = RenderJob.Operation.UPDATE,
) -> RenderJob:
    if requested_by is not None and not user_can_trigger_render(requested_by, render):
        raise PermissionDenied("You do not have permission to trigger this Render.")
    if operation not in RenderJob.Operation.values:
        raise RenderConfigurationError(f"Unsupported Render job operation: {operation}")

    if operation == RenderJob.Operation.MARKERS:
        build_marker_command(get_or_create_render_config(render))

    if operation != RenderJob.Operation.MARKERS and not render_world_folder_is_available(render):
        job = RenderJob.objects.create(
            render=render,
            requested_by=requested_by,
            operation=operation,
            status=RenderJob.Status.FAILED,
            finished_at=timezone.now(),
        )
        log_world_folder_unavailable(render, job)
        return job

    from rendering_extensions.catalog import ExtensionError
    from rendering_extensions.compatibility import selection_plan
    from rendering_extensions.runtime import managed_render, validate_execution
    if operation != RenderJob.Operation.MARKERS and managed_render(render):
        render_config = get_or_create_render_config(render)
        command = build_command(render_config, force_render=operation == RenderJob.Operation.REBUILD)
        try:
            validate_execution(render_config, selection_plan(render, command=command), operation)
        except ExtensionError as exc:
            job = RenderJob.objects.create(render=render, requested_by=requested_by, operation=operation,
                                           status=RenderJob.Status.FAILED, finished_at=timezone.now())
            RenderLogChunk.objects.create(job=job, stream="stderr", content=str(exc))
            return job

    with transaction.atomic():
        Render.objects.select_for_update().get(pk=render.pk)
        if RenderJob.objects.select_for_update().filter(
            render=render,
            status__in=ACTIVE_RENDER_STATUSES,
        ).exists():
            raise RenderConfigurationError("This Render already has a queued, running, or stopping job.")
        job = RenderJob.objects.create(
            render=render,
            requested_by=requested_by,
            operation=operation,
        )

    return job


def run_render(render: Render, requested_by=None) -> RenderJob:
    job = RenderJob.objects.create(render=render, requested_by=requested_by)
    return execute_render_job(job)


def claim_next_queued_job(max_running: int | None = None) -> RenderJob | None:
    max_running = max_running or settings.BLUEMAP_RENDER_WORKER_CONCURRENCY
    if RenderJob.objects.filter(status__in=RUNNING_RENDER_STATUSES).count() >= max_running:
        return None

    with transaction.atomic():
        if RenderJob.objects.filter(status__in=RUNNING_RENDER_STATUSES).count() >= max_running:
            return None

        job = (
            RenderJob.objects.select_for_update(of=("self",))
            .select_related(
                "render__atlas__project",
                "render__atlas__world_folder",
                "requested_by",
            )
            .filter(status=RenderJob.Status.QUEUED)
            .exclude(render__jobs__status__in=[*RUNNING_RENDER_STATUSES, RenderJob.Status.PAUSED])
            .order_by("created_at")
            .first()
        )
        if job is None:
            return None

        execution_lock = RenderJobLock(job.pk)
        if not execution_lock.acquire():
            return None
        try:
            job.status = RenderJob.Status.RUNNING
            job.started_at = job.started_at or timezone.now()
            job.execution_token = uuid.uuid4()
            job.save(update_fields=["status", "started_at", "execution_token", "updated_at"])
        except BaseException:
            execution_lock.close()
            raise
        job._execution_lock = execution_lock
        return job


def execute_render_job(job: RenderJob, *, execution_lock=None, shutdown_event=None) -> RenderJob:
    execution_lock = execution_lock or getattr(job, "_execution_lock", None) or RenderJobLock(job.pk)
    if not execution_lock.acquire():
        raise RenderConfigurationError("This Render job is already owned by a running worker.")
    job._execution_lock = execution_lock
    job._shutdown_event = shutdown_event
    render_lock = RenderExecutionLock(job.render_id)
    if not render_lock.acquire():
        execution_lock.close()
        raise RenderConfigurationError("Another worker is using this Render's execution directory.")
    job._render_execution_lock = render_lock
    try:
        job.refresh_from_db()
        if job.status not in EXECUTABLE_JOB_STATUSES:
            return job
        if job.execution_token is None:
            job.execution_token = uuid.uuid4()
            RenderJob.objects.filter(pk=job.pk).update(execution_token=job.execution_token)
        return _execute_render_job(job)
    finally:
        render_lock.close()
        execution_lock.close()


def _execute_render_job(job: RenderJob) -> RenderJob:
    from rendering_extensions.compatibility import selection_plan
    from rendering_extensions.runtime import config_directory, managed_render, prepare_runtime, validate_execution

    job.refresh_from_db()
    job.status = requested_job_status(job)
    if job.status not in EXECUTABLE_JOB_STATUSES:
        return job
    render = job.render
    command = []
    rebuild_paths = []
    marker_snapshot = None
    extension_plan = {"releases": [], "errors": [], "warnings": [], "environment": {}, "fingerprint": ""}
    managed_execution = False
    try:
        if job.rebuild_state:
            rebuild_paths = paused_rebuild_paths(job)
        if job.status == RenderJob.Status.STOPPING:
            job.status = RenderJob.Status.CANCELED
            return job
        if job.status == RenderJob.Status.PAUSING:
            job.status = RenderJob.Status.PAUSED
            return job
        if (
            job.operation != RenderJob.Operation.MARKERS
            and not render_world_folder_is_available(render)
        ):
            log_world_folder_unavailable(render, job)
            job.status = RenderJob.Status.FAILED
            job.exit_code = None
            return job

        render_config = get_or_create_render_config(render)
        resuming = bool(job.command and job.execution_snapshot)
        is_markers = job.operation == RenderJob.Operation.MARKERS
        managed_execution = job.execution_snapshot.get("managed_extensions", False) if resuming else managed_render(render)
        directory = config_directory(render, markers=is_markers) if managed_execution else settings.BLUEMAP_CONFIG_DIR
        render_config._config_directory = directory
        job._runtime_directory = directory
        if resuming:
            extension_plan = job.execution_snapshot.get("extensions", extension_plan)
            if managed_execution:
                # Availability and live Atlas choices do not alter a paused job.
                prepare_runtime(render, extension_plan, directory)
            marker_snapshot = job.execution_snapshot["marker_snapshot"]
            write_render_config(
                render_config, job.requested_by,
                frozen_content=job.execution_snapshot["config_content"],
            )
            command = list(job.command)
            if job.operation == RenderJob.Operation.REBUILD:
                rebuild_paths = paused_rebuild_paths(job, require_backups=True)
                # The first run already cleared old tiles. Reuse its completed tiles now.
                command = without_force_render(command)
            RenderLogChunk.objects.create(job=job, stream="stdout", content="Resuming with this job's saved configuration and completed map tiles.")
        else:
            command = build_marker_command(render_config) if is_markers else build_command(
                render_config, force_render=job.operation == RenderJob.Operation.REBUILD,
            )
            if not is_markers:
                extension_plan = selection_plan(render, command=command)
                validate_execution(render_config, extension_plan, job.operation)
            elif managed_execution and "{config_dir}" not in render_config.profile.marker_command_template:
                raise RenderConfigurationError("This marker Profile must use {config_dir} for an addon-free marker configuration.")
            if managed_execution:
                prepare_runtime(render, extension_plan, directory)
            marker_snapshot = build_marker_snapshot(render)
            config_path = write_render_config(
                render_config, job.requested_by, marker_snapshot=marker_snapshot,
            )
            job.execution_snapshot = {
                "config_content": config_path.read_text(encoding="utf-8"),
                "marker_snapshot": marker_snapshot,
                "extensions": extension_plan,
                "managed_extensions": managed_execution,
            }
            for warning in extension_plan["warnings"]:
                RenderLogChunk.objects.create(job=job, stream="stderr", content=f"Extension compatibility: {warning}")
            if extension_plan["releases"]:
                summary = ", ".join(f"{item['name']} {item['version']}" for item in extension_plan["releases"])
                RenderLogChunk.objects.create(job=job, stream="stdout", content=f"Rendering extensions: {summary}")
        settings.BLUEMAP_TMP_DIR.mkdir(parents=True, exist_ok=True)
        process_env = os.environ.copy()
        process_env["TMP"] = str(settings.BLUEMAP_TMP_DIR)
        process_env["TEMP"] = str(settings.BLUEMAP_TMP_DIR)
        job.command = command
        job.started_at = job.started_at or timezone.now()
        # A stop may arrive after claiming the job, while its config is being prepared.
        if not RenderJob.objects.filter(
            pk=job.pk, status__in=[RenderJob.Status.QUEUED, RenderJob.Status.RUNNING]
        ).update(
            command=command, status=RenderJob.Status.RUNNING,
            execution_snapshot=job.execution_snapshot,
            started_at=job.started_at, updated_at=timezone.now(),
        ):
            job.refresh_from_db()
            job.status = RenderJob.Status.PAUSED if job.status == RenderJob.Status.PAUSING else RenderJob.Status.CANCELED
            return job
        job.status = RenderJob.Status.RUNNING

        if job.operation == RenderJob.Operation.REBUILD and not resuming:
            rebuild_paths = stage_render_output_rebuild(render, job)

        result = run_bluemap_process(job, command, process_env)

        job.exit_code = result.returncode
        if result.paused:
            job.status = RenderJob.Status.PAUSED
            RenderLogChunk.objects.create(job=job, stream="stdout", content="Render job paused. Use Resume to continue.")
        elif result.stopped:
            job.status = RenderJob.Status.CANCELED
            RenderLogChunk.objects.create(job=job, stream="stderr", content="Render job stopped.")
        else:
            job.status = RenderJob.Status.SUCCEEDED if result.returncode == 0 else RenderJob.Status.FAILED
    except FileNotFoundError as exc:
        job.status = RenderJob.Status.FAILED
        job.exit_code = None
        missing_executable = exc.filename or (command[0] if command else settings.BLUEMAP_CLI_PATH)
        java_hint = ""
        if missing_executable == settings.BLUEMAP_JAVA_PATH:
            java_hint = (
                "\nThis Render uses a BlueMap .jar, so Java must be installed and "
                "available on PATH, or BLUEMAP_JAVA_PATH must point to java.exe."
            )
        RenderLogChunk.objects.create(
            job=job,
            stream="stderr",
            content=(
                f"Executable was not found: {missing_executable}\n"
                "Set BLUEMAP_CLI_PATH to the BlueMap executable or standalone CLI jar."
                f"{java_hint}"
            ),
        )
    except subprocess.TimeoutExpired as exc:
        job.status = RenderJob.Status.FAILED
        job.exit_code = None
        RenderLogChunk.objects.create(
            job=job,
            stream="stderr",
            content=f"BlueMap render timed out after {exc.timeout} seconds.",
        )
    except Exception as exc:
        job.status = RenderJob.Status.FAILED
        job.exit_code = None
        RenderLogChunk.objects.create(job=job, stream="stderr", content=str(exc))
    finally:
        with transaction.atomic():
            current_status = RenderJob.objects.select_for_update().values_list("status", flat=True).get(pk=job.pk)
            if job.status == RenderJob.Status.PAUSED and current_status == RenderJob.Status.STOPPING:
                job.status = RenderJob.Status.CANCELED
            if rebuild_paths and job.status != RenderJob.Status.PAUSED:
                try:
                    if job.status == RenderJob.Status.SUCCEEDED:
                        discard_render_output_backups(rebuild_paths)
                    else:
                        restore_render_output_backups(rebuild_paths)
                    job.rebuild_state = {}
                except Exception as exc:
                    job.status = RenderJob.Status.FAILED
                    RenderLogChunk.objects.create(
                        job=job, stream="stderr", content=f"Could not finalize the Render rebuild: {exc}",
                    )
            if job.status == RenderJob.Status.SUCCEEDED and marker_snapshot is not None:
                render.published_marker_snapshot = marker_snapshot
                render.markers_published_at = timezone.now()
                render.save(
                    update_fields=["published_marker_snapshot", "markers_published_at", "updated_at"],
                )
                if job.operation != RenderJob.Operation.MARKERS:
                    render.terrain_extension_fingerprint = extension_plan["fingerprint"]
                    render.extension_runtime_enabled = managed_execution
                    render.save(update_fields=["terrain_extension_fingerprint", "extension_runtime_enabled", "updated_at"])
            job.finished_at = None if job.status == RenderJob.Status.PAUSED else timezone.now()
            job.save(update_fields=["status", "exit_code", "finished_at", "rebuild_state", "updated_at"])

    return job


def paused_rebuild_paths(job, *, require_backups=False):
    maps_root = (settings.BLUEMAP_WEBROOT_DIR / "maps").resolve()
    allowed_ids = bluemap_output_map_ids(job.render)
    state = job.rebuild_state
    if not isinstance(state, dict) or any(key not in allowed_ids or type(value) is not bool for key, value in state.items()):
        raise RenderConfigurationError("Invalid saved rebuild state.")
    if require_backups and not state:
        raise RenderConfigurationError("Cannot resume this rebuild: its saved output state is missing.")
    paths = []
    for map_id, had_output in state.items():
        target = maps_root / map_id
        backup = maps_root / f".rebuild-job-{job.pk}-{map_id}"
        if target.is_symlink() or backup.is_symlink() or target.resolve(strict=False).parent != maps_root:
            raise RenderConfigurationError("Refusing unsafe saved rebuild paths.")
        if backup.exists():
            if not backup.is_dir():
                raise RenderConfigurationError(f"Rebuild backup is not a directory: {backup}")
            paths.append((target, backup))
        elif not had_output:
            paths.append((target, None))
        elif require_backups:
            raise RenderConfigurationError(f"Cannot resume this rebuild: its previous output is missing at {backup}.")
    return paths


def stage_render_output_rebuild(render: Render, job: RenderJob) -> list[tuple[Path, Path | None]]:
    maps_root = (settings.BLUEMAP_WEBROOT_DIR / "maps").resolve()
    maps_root.mkdir(parents=True, exist_ok=True)
    staged_paths = []
    planned_paths = []

    try:
        for map_id in bluemap_output_map_ids(render):
            candidate = maps_root / map_id
            if candidate.is_symlink():
                raise RenderConfigurationError(
                    f"Refusing to rebuild symlinked BlueMap output path: {candidate}"
                )

            target = candidate.resolve(strict=False)
            if target.parent != maps_root:
                raise RenderConfigurationError(
                    f"Refusing to rebuild unsafe BlueMap output path: {target}"
                )

            backup = maps_root / f".rebuild-job-{job.id}-{map_id}"
            if backup.exists() or backup.is_symlink():
                raise RenderConfigurationError(
                    f"A previous rebuild backup already exists: {backup}"
                )

            if target.exists() and not target.is_dir():
                raise RenderConfigurationError(f"BlueMap output path is not a directory: {target}")
            planned_paths.append((target, backup if target.exists() else None))

        # Persist the plan before the first rename so a replacement worker can undo it.
        job.rebuild_state = {target.name: backup is not None for target, backup in planned_paths}
        job.save(update_fields=["rebuild_state"])
        for target, backup in planned_paths:
            if backup is not None:
                target.replace(backup)
            staged_paths.append((target, backup))

        replaced = [target.name for target, backup in staged_paths if backup is not None]
        detail = ", ".join(replaced) if replaced else "no previous map output"
        RenderLogChunk.objects.create(
            job=job,
            stream="stdout",
            content=f"Starting full Render rebuild; staged {detail}.",
        )
    except Exception:
        restore_render_output_backups(staged_paths)
        job.rebuild_state = {}
        job.save(update_fields=["rebuild_state"])
        raise

    return staged_paths


def recover_interrupted_jobs(*, include_legacy=False, job_id=None) -> list[int]:
    """Close abandoned jobs, skipping any job whose execution still holds its lock.

    Legacy jobs have no ownership record. Include them only after all old workers
    have been stopped; an old worker cannot participate in the locking protocol.
    """
    candidates = RenderJob.objects.filter(status__in=RUNNING_RENDER_STATUSES)
    if not include_legacy:
        candidates = candidates.filter(execution_token__isnull=False)
    if job_id is not None:
        candidates = candidates.filter(pk=job_id)
    recovered = []
    for candidate_id in list(candidates.values_list("pk", flat=True)):
        with transaction.atomic():
            job = candidates.select_for_update(of=("self",)).select_related("render").filter(pk=candidate_id).first()
            if job is None:
                continue
            execution_lock = RenderJobLock(job.pk)
            if not execution_lock.acquire():
                continue
            try:
                if job.operation == RenderJob.Operation.REBUILD:
                    recover_interrupted_rebuild(job)
                job.status = (
                    RenderJob.Status.CANCELED if job.status == RenderJob.Status.STOPPING
                    else RenderJob.Status.FAILED
                )
                job.exit_code = None
                job.finished_at = timezone.now()
                job.rebuild_state = {}
                RenderLogChunk.objects.create(
                    job=job, stream="stderr",
                    content=(
                        "Stop request completed; saved map output recovered."
                        if job.status == RenderJob.Status.CANCELED else
                        "Render worker was interrupted. No execution owns this job; recovered its saved state. Trigger the Render again to continue."
                    ),
                )
                job.save(update_fields=["status", "exit_code", "finished_at", "rebuild_state", "updated_at"])
                recovered.append(job.pk)
            finally:
                execution_lock.close()
    return recovered


def recover_interrupted_rebuild(job: RenderJob) -> None:
    maps_root = (settings.BLUEMAP_WEBROOT_DIR / "maps").resolve()
    allowed_ids = bluemap_output_map_ids(job.render)
    state = job.rebuild_state
    if not isinstance(state, dict) or any(key not in allowed_ids or type(value) is not bool for key, value in state.items()):
        raise RenderConfigurationError(f"Invalid rebuild recovery state for job #{job.pk}.")
    for map_id in allowed_ids:
        target = maps_root / map_id
        backup = maps_root / f".rebuild-job-{job.pk}-{map_id}"
        if (
            target.is_symlink() or backup.is_symlink()
            or target.resolve(strict=False).parent != maps_root
            or backup.resolve(strict=False).parent != maps_root
        ):
            raise RenderConfigurationError(f"Refusing unsafe rebuild recovery paths for job #{job.pk}.")
        if backup.exists():
            if not backup.is_dir():
                raise RenderConfigurationError(f"Rebuild backup is not a directory: {backup}")
            # An existing backup is also sufficient to recover pre-ownership jobs.
            restore_render_output_backups([(target, backup)])
        elif state.get(map_id) is False:
            remove_render_output_path(target)
        # With prior output but no backup, staging never happened or restoration already did.


def restore_render_output_backups(staged_paths: list[tuple[Path, Path | None]]) -> None:
    for target, backup in reversed(staged_paths):
        remove_render_output_path(target)
        if backup is not None and backup.exists():
            backup.replace(target)


def discard_render_output_backups(staged_paths: list[tuple[Path, Path | None]]) -> None:
    for _, backup in staged_paths:
        if backup is not None:
            remove_render_output_path(backup)


def remove_render_output_path(path: Path) -> None:
    if not path.exists():
        return
    if path.is_symlink() or not path.is_dir():
        raise RenderConfigurationError(f"Refusing to remove unsafe BlueMap output path: {path}")
    shutil.rmtree(path)


def bluemap_output_map_ids(render: Render) -> list[str]:
    return sorted({render.bluemap_map_id, render.bluemap_map_id.replace("-", "_")})


def render_world_folder_is_available(render: Render) -> bool:
    return render.atlas.world_folder.is_active and world_folder_exists(render.atlas.world_folder)


def log_world_folder_unavailable(render: Render, job: RenderJob) -> None:
    world = render.atlas.world_folder
    if not world.is_active:
        RenderLogChunk.objects.create(
            job=job,
            stream="stderr",
            content=(
                "The Minecraft world folder for this Render is archived. "
                "Restore the World Folder before triggering new render jobs."
            ),
        )
        return

    mark_world_folder_missing(render, job)


def mark_world_folder_missing(render: Render, job: RenderJob) -> None:
    world = render.atlas.world_folder
    if world.is_active:
        world.is_active = False
        world.save(update_fields=["is_active", "updated_at"])
    RenderLogChunk.objects.create(
        job=job,
        stream="stderr",
        content=(
            "The Minecraft world folder for this Render was not found on disk. "
            f"Expected level.dat at: {Path(world.source_path) / 'level.dat'}\n"
            "The World Folder has been archived so it cannot be selected for new Atlases."
        ),
    )
