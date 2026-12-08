"""Run BlueMap with incremental logs and worker-owned process cancellation."""

import codecs
import os
import signal
import subprocess
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from django.conf import settings
from django.utils import timezone

from .models import RenderJob, RenderLogChunk
from .logs import begin_attempt, finish_attempt


PROCESS_POLL_SECONDS = 0.5
STOP_GRACE_SECONDS = 30
# Leave time for logs and job finalization within Compose's 10-second stop window.
SHUTDOWN_GRACE_SECONDS = 5
LOG_CHUNK_BYTES = 65536


@dataclass(frozen=True)
class RenderProcessResult:
    returncode: int | None
    stopped: bool = False
    paused: bool = False


def requested_job_status(job):
    shutdown = getattr(job, "_shutdown_event", None)
    if shutdown is not None and shutdown.is_set():
        changed = RenderJob.objects.filter(
            pk=job.pk, status__in=[RenderJob.Status.QUEUED, RenderJob.Status.RUNNING],
        ).update(status=RenderJob.Status.PAUSING, updated_at=timezone.now())
        if changed:
            RenderLogChunk.objects.create(
                job=job, stream="stderr", content="Worker is shutting down; pausing this job until Resume is requested.",
            )
    return RenderJob.objects.values_list("status", flat=True).get(pk=job.pk)


def signal_render_process(process, *, force=False):
    try:
        if os.name == "posix":
            # Each job owns a session, so wrappers and child processes receive the signal too.
            os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        elif force:
            process.kill()
        else:
            process.terminate()
    except ProcessLookupError:
        pass  # The process finished between polling and signaling it.


def run_bluemap_process(job, command, process_env) -> RenderProcessResult:
    status = requested_job_status(job)
    if status == RenderJob.Status.STOPPING:
        return RenderProcessResult(None, stopped=True)
    if status == RenderJob.Status.PAUSING:
        return RenderProcessResult(None, paused=True)

    begin_attempt(job)

    timeout = settings.BLUEMAP_RENDER_TIMEOUT_SECONDS
    stop_reason = None
    stop_started = None
    shutdown_started = None
    forced = False

    # Separate file handles let us tail output without blocking on newlines or full pipes.
    # Output is copied to the database in bounded chunks, including during shutdown.
    with TemporaryDirectory(prefix=f"render-job-{job.pk}-", dir=settings.BLUEMAP_TMP_DIR) as log_dir:
        with ExitStack() as stack:
            writers = {}
            readers = {}
            decoders = {}
            for stream in ("stdout", "stderr"):
                path = Path(log_dir) / f"{stream}.log"
                writers[stream] = stack.enter_context(path.open("wb"))
                readers[stream] = stack.enter_context(path.open("rb"))
                decoders[stream] = codecs.getincrementaldecoder("utf-8")(errors="replace")

            def capture_logs(*, final=False):
                for stream, reader in readers.items():
                    while True:
                        data = reader.read(LOG_CHUNK_BYTES)
                        content = decoders[stream].decode(data, final=final and not data)
                        if content:
                            RenderLogChunk.objects.create(job=job, stream=stream, content=content, origin="process")
                        if not final or not data:
                            break

            process = subprocess.Popen(
                command,
                cwd=getattr(job, "_runtime_directory", settings.BLUEMAP_CONFIG_DIR),
                stdin=subprocess.DEVNULL,
                stdout=writers["stdout"],
                stderr=writers["stderr"],
                env=process_env,
                start_new_session=os.name == "posix",
                pass_fds=(job._execution_lock.inherited_fds() if hasattr(job, "_execution_lock") else ())
                + (job._render_execution_lock.inherited_fds() if hasattr(job, "_render_execution_lock") else ()),
            )
            started = time.monotonic()
            try:
                while process.poll() is None:
                    capture_logs()
                    status = requested_job_status(job)
                    now = time.monotonic()
                    shutdown = getattr(job, "_shutdown_event", None)
                    if shutdown_started is None and shutdown is not None and shutdown.is_set():
                        shutdown_started = now
                    if stop_reason == "pause" and status == RenderJob.Status.STOPPING:
                        stop_reason = "requested"
                    if stop_reason is None:
                        if status == RenderJob.Status.STOPPING:
                            stop_reason = "requested"
                            message = "Stop requested; waiting for BlueMap to shut down."
                        elif status == RenderJob.Status.PAUSING:
                            stop_reason = "pause"
                            message = "Pause requested; waiting for BlueMap to save progress and shut down."
                        elif timeout > 0 and now - started >= timeout:
                            stop_reason = "timeout"
                            message = "Render time limit reached; waiting for BlueMap to shut down."
                        if stop_reason:
                            RenderLogChunk.objects.create(job=job, stream="stderr", content=message)
                            stop_started = now
                            signal_render_process(process)
                    elif not forced:
                        stop_deadline = stop_started + STOP_GRACE_SECONDS
                        message = f"BlueMap did not stop within {STOP_GRACE_SECONDS} seconds; forcing termination."
                        if shutdown_started is not None:
                            shutdown_deadline = shutdown_started + SHUTDOWN_GRACE_SECONDS
                            if shutdown_deadline < stop_deadline:
                                stop_deadline = shutdown_deadline
                                message = (
                                    f"BlueMap did not stop within {SHUTDOWN_GRACE_SECONDS} seconds during "
                                    "worker shutdown; forcing termination."
                                )
                        if now >= stop_deadline:
                            RenderLogChunk.objects.create(job=job, stream="stderr", content=message)
                            signal_render_process(process, force=True)
                            forced = True
                    try:
                        process.wait(timeout=PROCESS_POLL_SECONDS)
                    except subprocess.TimeoutExpired:
                        pass
            finally:
                # Never release a job (or restore a rebuild backup) while its process can write.
                if process.poll() is None:
                    signal_render_process(process, force=True)
                process.wait()
                if stop_reason and os.name == "posix":
                    signal_render_process(process, force=True)
                capture_logs(final=True)
                finish_attempt(job)

    if stop_reason == "timeout":
        raise subprocess.TimeoutExpired(command, timeout)
    if stop_reason == "pause" and requested_job_status(job) == RenderJob.Status.STOPPING:
        stop_reason = "requested"
    return RenderProcessResult(
        process.returncode, stopped=stop_reason == "requested", paused=stop_reason == "pause",
    )
