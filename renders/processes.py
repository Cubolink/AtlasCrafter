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

from .models import RenderJob, RenderLogChunk


PROCESS_POLL_SECONDS = 0.5
STOP_GRACE_SECONDS = 30
LOG_CHUNK_BYTES = 65536


@dataclass(frozen=True)
class RenderProcessResult:
    returncode: int | None
    stopped: bool = False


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
    if RenderJob.objects.filter(pk=job.pk, status=RenderJob.Status.STOPPING).exists():
        return RenderProcessResult(None, stopped=True)

    timeout = settings.BLUEMAP_RENDER_TIMEOUT_SECONDS
    stop_reason = None
    stop_started = None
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
                            RenderLogChunk.objects.create(job=job, stream=stream, content=content)
                        if not final or not data:
                            break

            process = subprocess.Popen(
                command,
                cwd=settings.BLUEMAP_CONFIG_DIR,
                stdin=subprocess.DEVNULL,
                stdout=writers["stdout"],
                stderr=writers["stderr"],
                env=process_env,
                start_new_session=os.name == "posix",
            )
            started = time.monotonic()
            try:
                while process.poll() is None:
                    capture_logs()
                    now = time.monotonic()
                    if stop_reason is None:
                        if RenderJob.objects.filter(pk=job.pk, status=RenderJob.Status.STOPPING).exists():
                            stop_reason = "requested"
                            message = "Stop requested; waiting for BlueMap to shut down."
                        elif timeout > 0 and now - started >= timeout:
                            stop_reason = "timeout"
                            message = "Render time limit reached; waiting for BlueMap to shut down."
                        if stop_reason:
                            RenderLogChunk.objects.create(job=job, stream="stderr", content=message)
                            stop_started = now
                            signal_render_process(process)
                    elif not forced and now - stop_started >= STOP_GRACE_SECONDS:
                        RenderLogChunk.objects.create(
                            job=job,
                            stream="stderr",
                            content=f"BlueMap did not stop within {STOP_GRACE_SECONDS} seconds; forcing termination.",
                        )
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

    if stop_reason == "timeout":
        raise subprocess.TimeoutExpired(command, timeout)
    return RenderProcessResult(process.returncode, stopped=stop_reason == "requested")
