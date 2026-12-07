from django.core.management.base import BaseCommand, CommandError

from renders.models import RenderJob
from renders.services import RUNNING_RENDER_STATUSES, RenderConfigurationError, recover_interrupted_jobs


class Command(BaseCommand):
    help = "Recover interrupted render jobs without touching executions that still hold their ownership lock."

    def add_arguments(self, parser):
        parser.add_argument("--job", type=int, help="Recover only this job ID.")
        parser.add_argument(
            "--include-legacy", action="store_true",
            help="Also recover old jobs without ownership records. Stop all render workers before using this option.",
        )

    def handle(self, *args, **options):
        try:
            recovered = recover_interrupted_jobs(
                include_legacy=options["include_legacy"], job_id=options["job"],
            )
        except (RenderConfigurationError, OSError) as exc:
            raise CommandError(str(exc)) from exc
        for job_id in recovered:
            self.stdout.write(self.style.SUCCESS(f"Recovered interrupted render job #{job_id}."))
        if not recovered:
            self.stdout.write("No interrupted render jobs recovered.")
        if options["job"] is not None and RenderJob.objects.filter(
            pk=options["job"], status__in=RUNNING_RENDER_STATUSES,
        ).exists():
            raise CommandError(
                "The job still has an execution owner, or is a legacy job excluded from recovery. "
                "For legacy jobs, stop all workers and use --include-legacy."
            )
