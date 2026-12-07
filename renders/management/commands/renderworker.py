import signal
import threading
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from renders.models import RenderJob
from renders.services import RUNNING_RENDER_STATUSES, claim_next_queued_job, execute_render_job, recover_interrupted_jobs


class Command(BaseCommand):
    help = "Process queued BlueMap render jobs."

    def add_arguments(self, parser):
        parser.add_argument(
            "--once",
            action="store_true",
            help="Process currently available jobs and exit.",
        )
        parser.add_argument(
            "--concurrency",
            type=int,
            default=settings.BLUEMAP_RENDER_WORKER_CONCURRENCY,
            help="Maximum number of render jobs this worker may run in parallel.",
        )
        parser.add_argument(
            "--poll-seconds",
            type=int,
            default=settings.BLUEMAP_RENDER_WORKER_POLL_SECONDS,
            help="Seconds to wait before polling for queued jobs again.",
        )

    def handle(self, *args, **options):
        concurrency = max(1, options["concurrency"])
        poll_seconds = max(1, options["poll_seconds"])
        once = options["once"]
        futures = set()
        shutdown_event = threading.Event()
        previous_handlers = {}

        def request_shutdown(signum, frame):
            # Keep signal handling independent of database transactions and I/O.
            shutdown_event.set()

        self.stdout.write(
            self.style.SUCCESS(
                f"Render worker started with concurrency={concurrency}"
            )
        )
        if RenderJob.objects.filter(status__in=RUNNING_RENDER_STATUSES, execution_token__isnull=True).exists():
            self.stderr.write(
                "Legacy active jobs have no worker ownership record. After stopping all old workers, "
                "run: python manage.py recoverrenderjobs --include-legacy"
            )

        executor = ThreadPoolExecutor(max_workers=concurrency)
        shutdown_announced = False
        try:
            if threading.current_thread() is threading.main_thread():
                for signum in (signal.SIGTERM, signal.SIGINT):
                    previous_handlers[signum] = signal.signal(signum, request_shutdown)
            while True:
                close_old_connections()
                if shutdown_event.is_set():
                    if not shutdown_announced:
                        self.stdout.write("Worker shutdown requested; pausing running jobs and leaving queued jobs queued.")
                        shutdown_announced = True
                    if not futures:
                        break
                else:
                    for recovered_id in recover_interrupted_jobs():
                        self.stdout.write(f"Recovered interrupted render job #{recovered_id}")

                while not shutdown_event.is_set() and len(futures) < concurrency:
                    job = claim_next_queued_job(max_running=concurrency)
                    if job is None:
                        break
                    self.stdout.write(f"Claimed render job #{job.id}")
                    futures.add(executor.submit(run_claimed_job, job.id, job._execution_lock, shutdown_event))

                if once and not futures:
                    if not RenderJob.objects.filter(status=RenderJob.Status.QUEUED).exists():
                        break

                if futures:
                    done, futures = wait(
                        futures,
                        timeout=min(poll_seconds, 0.5),
                        return_when=FIRST_COMPLETED,
                    )
                    for future in done:
                        job_id = future.result()
                        self.stdout.write(f"Finished render job #{job_id}")
                elif once:
                    break
                else:
                    shutdown_event.wait(poll_seconds)
        finally:
            shutdown_event.set()
            try:
                executor.shutdown(wait=True)
            finally:
                for signum, handler in previous_handlers.items():
                    signal.signal(signum, handler)


def run_claimed_job(job_id: int, execution_lock=None, shutdown_event=None) -> int:
    close_old_connections()
    try:
        job = RenderJob.objects.select_related(
            "render__atlas__project",
            "render__atlas__world_folder__default_resource_source",
            "render__atlas__world_folder__minecraft_server__resource_source",
            "render__resource_source",
            "requested_by",
        ).get(id=job_id)
        execute_render_job(job, execution_lock=execution_lock, shutdown_event=shutdown_event)
        return job_id
    finally:
        if execution_lock is not None:
            execution_lock.close()
        close_old_connections()
