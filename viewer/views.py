from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from accounts.models import ProjectMembership
from projects.models import Render
from projects.permissions import can_manage_project
from renders.models import RenderJob
from renders.logs import public_summary
from .log_output import log_page, page_info
from rendering_extensions.runtime import extension_status
from renders.services import (
    ACTIVE_RENDER_STATUSES,
    STOPPABLE_RENDER_STATUSES,
    cancel_queued_render_job,
    enqueue_render,
    has_active_render_job,
    preview_render_config,
    render_world_folder_is_available,
    request_render_job_stop,
    request_render_job_pause,
    resume_render_job,
    user_can_trigger_render,
)


def get_visible_render_or_404(request, render_id: int):
    render_obj = get_object_or_404(
        Render.objects.select_related("atlas__project", "atlas__world_folder"),
        id=render_id,
        is_enabled=True,
        atlas__is_active=True,
        atlas__project__is_active=True,
    )
    if not request.user.is_superuser:
        get_object_or_404(ProjectMembership, user=request.user, project=render_obj.project)
    return render_obj


def get_visible_job_or_404(request, job_id: int, *, include_logs=True):
    jobs = RenderJob.objects.select_related(
        "render__atlas__project", "render__atlas__world_folder", "requested_by",
    )
    if include_logs:
        jobs = jobs.prefetch_related("log_chunks", "artifacts")
    job = get_object_or_404(
        jobs,
        id=job_id,
    )
    if not (request.user.is_superuser or request.user.is_staff):
        get_object_or_404(ProjectMembership, user=request.user, project=job.render.project)
    return job


@login_required
def render_viewer(request, render_id: int):
    render_obj = get_visible_render_or_404(request, render_id)

    jobs = render_obj.jobs.prefetch_related("log_chunks").all()[:10]
    active_job = render_obj.jobs.filter(status__in=ACTIVE_RENDER_STATUSES).first()
    source_available = render_world_folder_is_available(render_obj)
    return render(
        request,
        "viewer/render_viewer.html",
        {
            "render": render_obj,
            "jobs": jobs,
            "can_manage_render": can_manage_project(request.user, render_obj.project),
            "can_trigger_render": user_can_trigger_render(request.user, render_obj),
            "source_available": source_available,
            "active_job": active_job,
            "has_active_job": active_job is not None,
            "render_output_exists": render_output_exists(render_obj),
            "extension_status": extension_status(render_obj),
        },
    )


@login_required
def render_config_preview(request, render_id: int):
    render_obj = get_visible_render_or_404(request, render_id)
    if not user_can_trigger_render(request.user, render_obj):
        raise PermissionDenied("You do not have permission to preview this Render config.")

    render_config, content = preview_render_config(render_obj)
    return render(
        request,
        "viewer/render_config_preview.html",
        {
            "render": render_obj,
            "render_config": render_config,
            "config_content": content,
        },
    )


@login_required
@require_POST
def trigger_render(request, render_id: int):
    render_obj = get_visible_render_or_404(request, render_id)
    if not user_can_trigger_render(request.user, render_obj):
        raise PermissionDenied("You do not have permission to trigger this Render.")

    if has_active_render_job(render_obj):
        messages.warning(request, "This Render already has a queued, running, or stopping job.")
        return redirect("render_viewer", render_id=render_obj.id)

    job = enqueue_render(render_obj, requested_by=request.user)
    if job.status == RenderJob.Status.FAILED:
        messages.error(
            request,
            (
                f"Render job #{job.id} failed preflight. Open its logs for details."
            ),
        )
    else:
        messages.success(request, f"Render job #{job.id} queued.")
    return redirect("render_viewer", render_id=render_obj.id)


@login_required
@require_POST
def rebuild_render(request, render_id: int):
    render_obj = get_visible_render_or_404(request, render_id)
    if not can_manage_project(request.user, render_obj.project):
        raise PermissionDenied("You do not have permission to rebuild this Render.")

    if has_active_render_job(render_obj):
        messages.warning(request, "This Render already has a queued, running, or stopping job.")
        return redirect("render_viewer", render_id=render_obj.id)

    job = enqueue_render(
        render_obj,
        requested_by=request.user,
        operation=RenderJob.Operation.REBUILD,
    )
    if job.status == RenderJob.Status.FAILED:
        messages.error(
            request,
            (
                f"Rebuild job #{job.id} failed preflight. Open its logs for details."
            ),
        )
    else:
        messages.success(request, f"Full rebuild job #{job.id} queued.")
    return redirect("render_viewer", render_id=render_obj.id)


@login_required
def render_job_detail(request, job_id: int):
    job = get_visible_job_or_404(request, job_id, include_logs=False)
    initial_status = job_status_payload(job, request.user)
    can_control_job = user_can_trigger_render(request.user, job.render)
    return render(
        request,
        "viewer/render_job_detail.html",
        {
            "job": job,
            "render": job.render,
            "can_control_job": can_control_job,
            "can_cancel_job": job.status == RenderJob.Status.QUEUED and can_control_job,
            "can_stop_job": job.status in STOPPABLE_RENDER_STATUSES and can_control_job,
            "can_pause_job": job.status == RenderJob.Status.RUNNING and can_control_job,
            "can_resume_job": job.status == RenderJob.Status.PAUSED and can_control_job,
            "job_is_active": job.status in ACTIVE_RENDER_STATUSES,
            "summary": initial_status["summary"],
            "initial_status": initial_status,
        },
    )


@login_required
def render_job_status(request, job_id: int):
    job = get_visible_job_or_404(request, job_id, include_logs=False)
    try:
        after = max(0, int(request.GET.get("after", "0")))
    except ValueError:
        return JsonResponse({"error": "Invalid log cursor."}, status=400)
    output_stream = request.GET.get("output_stream")
    if output_stream is not None and output_stream not in {"stdout", "stderr"}:
        return JsonResponse({"error": "Invalid output stream."}, status=400)
    chunks = list(job.log_chunks.filter(pk__gt=after).order_by("pk")[:101]) if request.GET.get("include_logs", "1") != "0" else []
    response = JsonResponse({
        **job_status_payload(job, request.user),
        "output_paging": page_info(job, output_stream) if output_stream else None,
        "has_more_logs": len(chunks) > 100,
        "logs": [{
            "id": chunk.pk, "stream": chunk.stream, "content": chunk.content,
            "created_at": chunk.created_at.isoformat(), "origin": chunk.origin,
        } for chunk in chunks[:100]],
    })
    response["Cache-Control"] = "no-store"
    return response


def job_status_payload(job, user):
    can_control_job = user_can_trigger_render(user, job.render)
    return {
        "job": {
            **serialize_job(job),
            "exit_code": job.exit_code,
            "command": job.command,
            "started_at": job.started_at.isoformat() if job.started_at else None,
        },
        "active": job.status in ACTIVE_RENDER_STATUSES,
        "can_cancel": can_control_job and job.status == RenderJob.Status.QUEUED,
        "can_stop": can_control_job and job.status in STOPPABLE_RENDER_STATUSES,
        "can_pause": can_control_job and job.status == RenderJob.Status.RUNNING,
        "can_resume": can_control_job and job.status == RenderJob.Status.PAUSED,
        "summary": public_summary(job),
    }


@login_required
def render_job_logs(request, job_id: int):
    job = get_visible_job_or_404(request, job_id, include_logs=False)
    stream = request.GET.get("stream", "stdout")
    try:
        after = int(request.GET["after"]) if "after" in request.GET else None
        before = int(request.GET["before"]) if "before" in request.GET else None
        page = request.GET.get("page")
        if page is not None and page != "latest":
            page = int(page)
            if page < 1:
                raise ValueError
        if stream not in {"stdout", "stderr"} or sum(value is not None for value in (after, before, page)) > 1 or any(value is not None and value < 0 for value in (after, before)):
            raise ValueError
    except (ValueError, TypeError):
        return JsonResponse({"error": "Invalid output stream or cursor."}, status=400)
    response = JsonResponse(log_page(job, stream, after=after, before=before, page=page))
    response["Cache-Control"] = "no-store"
    return response


@login_required
@require_POST
def stop_render_job(request, job_id: int):
    job = get_visible_job_or_404(request, job_id, include_logs=False)
    if request_render_job_stop(job, request.user):
        messages.success(request, f"Stop requested for render job #{job.id}.")
    else:
        messages.warning(request, "This job is already stopping or has finished.")
    if request.POST.get("next") == "panel_jobs":
        return redirect("panel_jobs")
    return redirect("render_job_detail", job_id=job.id)


@login_required
@require_POST
def pause_render_job(request, job_id: int):
    job = get_visible_job_or_404(request, job_id, include_logs=False)
    if request_render_job_pause(job, request.user):
        messages.success(request, f"Pause requested for render job #{job.pk}.")
    else:
        messages.warning(request, "Only running jobs can be paused.")
    if request.POST.get("next") == "panel_jobs":
        return redirect("panel_jobs")
    return redirect("render_job_detail", job_id=job.pk)


@login_required
@require_POST
def resume_render_job_view(request, job_id: int):
    job = get_visible_job_or_404(request, job_id, include_logs=False)
    if resume_render_job(job, request.user):
        messages.success(request, f"Render job #{job.pk} queued to resume.")
    else:
        messages.warning(request, "Only paused jobs can be resumed.")
    if request.POST.get("next") == "panel_jobs":
        return redirect("panel_jobs")
    return redirect("render_job_detail", job_id=job.pk)


@login_required
@require_POST
def cancel_render_job(request, job_id: int):
    job = get_visible_job_or_404(request, job_id)
    if not user_can_trigger_render(request.user, job.render):
        raise PermissionDenied("You do not have permission to cancel this Render job.")

    if cancel_queued_render_job(job, request.user):
        messages.success(request, f"Render job #{job.id} canceled.")
    else:
        messages.warning(request, "Only queued render jobs can be canceled.")
    return redirect("render_job_detail", job_id=job.id)


@login_required
def render_status(request, render_id: int):
    render_obj = get_visible_render_or_404(request, render_id)
    active_job = render_obj.jobs.filter(status__in=ACTIVE_RENDER_STATUSES).first()
    latest_job = render_obj.jobs.first()
    job = active_job or latest_job

    return JsonResponse(
        {
            "has_active_job": active_job is not None,
            "job": serialize_job(job),
        }
    )


def serialize_job(job):
    if job is None:
        return None
    return {
        "id": job.id,
        "operation": job.operation,
        "operation_label": job.get_operation_display(),
        "status": job.status,
        "status_label": job.get_status_display(),
        "updated_at": job.updated_at.isoformat(),
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }


def render_output_exists(render_obj: Render) -> bool:
    if not (settings.BLUEMAP_WEBROOT_DIR / "index.html").is_file():
        return False
    return any(
        (settings.BLUEMAP_WEBROOT_DIR / "maps" / map_id / "settings.json").is_file()
        or (settings.BLUEMAP_WEBROOT_DIR / "maps" / map_id / "settings.json.gz").is_file()
        for map_id in viewer_map_ids(render_obj)
    )


def viewer_map_ids(render_obj: Render) -> set[str]:
    return {render_obj.bluemap_map_id, render_obj.bluemap_map_id.replace("-", "_")}
