"""Incremental output summaries; raw chunks remain the source of truth."""

import logging
import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.db import transaction
from django.utils import timezone

HEAD_LINES = 3
LINE_LIMIT = 16384
PREVIEW_LIMIT = 2048
ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
PROGRESS = re.compile(r"(?:^|\[\d{2}:\d{2}:\d{2}\s+INFO\]\s*)updating map ['\"](?P<map>[^'\"]+)['\"]:\s*(?P<percent>\d+(?:[.,]\d+)?)%\s*(?:\(ETA:\s*(?P<eta>[^)]*)\))?\s*$", re.I)
ETA = re.compile(r"(\d+(?:[.,]\d+)?)\s*(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b", re.I)
APP_PREFIXES = ("Rendering extensions:", "Extension compatibility:", "Resuming with", "Resume requested", "Pause requested", "Stop requested", "Worker is shutting down", "Render job ", "BlueMap render timed out", "Executable was not found:")


def eta_seconds(text):
    if not text:
        return None
    matches = list(ETA.finditer(text))
    if not matches or ETA.sub("", text).strip():
        return None
    seconds = Decimal(0)
    for match in matches:
        unit = match[2].lower()[0]
        seconds += Decimal(match[1].replace(",", ".")) * {"s": 1, "m": 60, "h": 3600}[unit]
    return int(seconds) if seconds <= 315360000 else None


def parse_progress(line, map_ids):
    match = PROGRESS.search(ANSI.sub("", line).strip())
    if not match or match["map"] not in map_ids:
        return None
    try:
        percent = Decimal(match["percent"].replace(",", "."))
        if not percent.is_finite() or not 0 <= percent <= 100:
            return None
        return {"map_id": match["map"], "percent": str(percent.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
                "eta_text": match["eta"] or "", "eta_seconds": eta_seconds(match["eta"])}
    except (InvalidOperation, ValueError, OverflowError):
        return None


def initial_state():
    return {"version": 1, "cursor": 0, "attempt": 0, "streams": {}, "latest": None, "progress": None}


def stream_state(state, stream):
    return state["streams"].setdefault(stream, {"head": [], "count": 0, "last": None, "pending": "", "pending_at": None, "discarding": False})


def record_line(state, stream, line, observed_at, job, *, process=True):
    line = ANSI.sub("", line)
    if not line.strip():
        return
    output = stream_state(state, stream)
    shortened = line[:PREVIEW_LIMIT] + (" … [line shortened]" if len(line) > PREVIEW_LIMIT else "")
    if len(output["head"]) < HEAD_LINES:
        output["head"].append(shortened)
    output["count"] += 1
    output["last"] = shortened
    state["latest"] = {"line": shortened, "stream": stream, "observed_at": observed_at}
    if process and job.operation != "markers":
        map_id = job.render.bluemap_map_id
        progress = parse_progress(line, {map_id, map_id.replace("-", "_")})
        if progress:
            state["progress"] = {**progress, "observed_at": observed_at, "attempt": state["attempt"]}


def consume_chunk(state, chunk, job):
    observed_at = chunk.created_at.isoformat()
    output = stream_state(state, chunk.stream)
    content = str(chunk.content)
    event = chunk.origin == "panel" or (chunk.origin == "legacy" and content.startswith(APP_PREFIXES))
    if event:
        for line in content.splitlines():
            record_line(state, chunk.stream, line, observed_at, job, process=False)
    else:
        output["pending_at"] = observed_at
        # A CR at the end of a read and LF at the start of the next read yield an
        # empty second line, which record_line ignores. Partial text stays intact.
        parts = re.split(r"\r\n|\r|\n", content)
        for index, part in enumerate(parts):
            if not output["discarding"]:
                combined = output["pending"] + part
                output["pending"] = combined[:LINE_LIMIT]
                output["discarding"] = len(combined) > LINE_LIMIT
            if index < len(parts) - 1:
                line = output["pending"] + (" … [line shortened]" if output["discarding"] else "")
                record_line(state, chunk.stream, line, observed_at, job)
                output["pending"], output["discarding"] = "", False
    state["cursor"] = chunk.pk
    return state


def flush_pending(state, job):
    for stream, output in state["streams"].items():
        if output["pending"]:
            record_line(state, stream, output["pending"], output.get("pending_at") or timezone.now().isoformat(), job)
            output["pending"], output["discarding"] = "", False


def save_state(job, state):
    from .models import RenderJob
    progress = state.get("progress")
    RenderJob.objects.filter(pk=job.pk).update(log_summary=state, progress=Decimal(progress["percent"]) if progress else None)
    job.log_summary = state


def summarize_chunk(job, chunk):
    state = job.log_summary or initial_state()
    try:
        for pending in job.log_chunks.filter(pk__gt=state["cursor"], pk__lte=chunk.pk).order_by("pk").iterator(chunk_size=100):
            consume_chunk(state, pending, job)
        save_state(job, state)
    except Exception:
        # Presentation/parser failures must never discard captured output or stop Java.
        logging.getLogger(__name__).exception("Could not summarize output for job %s", job.pk)


def ensure_summary(job):
    """Backfill old jobs once, and catch chunks inserted through bulk operations."""
    from .models import RenderJob
    newest = job.log_chunks.order_by("-pk").values_list("pk", flat=True).first() or 0
    terminal = job.status in {"succeeded", "failed", "canceled", "paused"}
    pending_final_line = terminal and any(output.get("pending") for output in (job.log_summary or {}).get("streams", {}).values())
    if (job.log_summary or {}).get("version") == 1 and job.log_summary["cursor"] == newest and not pending_final_line:
        return job.log_summary
    with transaction.atomic():
        locked = RenderJob.objects.select_for_update(of=("self",)).select_related("render").get(pk=job.pk)
        state = locked.log_summary or initial_state()
        for chunk in locked.log_chunks.filter(pk__gt=state["cursor"]).order_by("pk").iterator(chunk_size=100):
            consume_chunk(state, chunk, locked)
        if locked.status in {"succeeded", "failed", "canceled", "paused"}:
            flush_pending(state, locked)
        save_state(locked, state)
        job.log_summary = state
        return state


def begin_attempt(job):
    from .models import RenderJob
    ensure_summary(job)
    with transaction.atomic():
        locked = RenderJob.objects.select_for_update(of=("self",)).select_related("render").get(pk=job.pk)
        state = locked.log_summary or initial_state()
        flush_pending(state, locked)
        state["attempt"] += 1
        save_state(locked, state)


def invalidate_progress(job):
    """A resumed job may spend time preparing files before Java starts again."""
    from .models import RenderJob
    ensure_summary(job)
    with transaction.atomic():
        locked = RenderJob.objects.select_for_update().get(pk=job.pk)
        state = locked.log_summary
        if state.get("progress"):
            state["progress"]["stale"] = True
            save_state(locked, state)


def finish_attempt(job):
    from .models import RenderJob
    with transaction.atomic():
        locked = RenderJob.objects.select_for_update(of=("self",)).select_related("render").get(pk=job.pk)
        state = locked.log_summary or initial_state()
        flush_pending(state, locked)
        save_state(locked, state)


def public_summary(job):
    state = ensure_summary(job)
    report = state.get("progress")
    current = bool(report and not report.get("stale") and report.get("attempt") == state["attempt"] and job.status == "running")
    percent = float(report["percent"]) if report else None
    if job.status == "succeeded" and job.operation != "markers":
        percent = 100
    if job.status == "succeeded":
        label = "Completed"
    elif job.status in {"paused", "pausing", "stopping", "failed", "canceled", "queued"}:
        label = f"{job.get_status_display()} · last reported progress" if report else job.get_status_display()
    elif current and percent == 100:
        label = "Map updated · finalizing job"
    elif current:
        label = "Reported map progress"
    elif report:
        label = "Last reported progress · waiting for fresh output"
    else:
        label = "Publishing markers" if job.operation == "markers" else "Waiting for progress report"
    return {"cursor": state["cursor"], "latest": state.get("latest"),
            "streams": {stream: {"first_lines": output["head"], "last_line": output["last"], "line_count": output["count"]}
                        for stream, output in state["streams"].items()},
            "progress": {"percent": percent, "label": label, "map_id": report["map_id"] if report else "",
                         "eta_seconds": report["eta_seconds"] if current else None,
                         "eta_text": report["eta_text"] if current else "",
                         "observed_at": report["observed_at"] if report else None}}
