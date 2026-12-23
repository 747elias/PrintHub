"""Print planning, queues, overlap detection, deadline warnings, and filament reservations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.jobs import serialize_job
from app.core.deps import get_current_user, require_admin
from app.database import get_db
from app.models import JobStatus, Printer, PrintJob, PrintJobStatusHistory, User, UserRole
from app.schemas import JobScheduleRequest
from app.services.audit_svc import log_event
from app.services.filament_svc import release_reservations_for_job, reserve_filament_for_job
from app.services.ws_manager import ws_manager

router = APIRouter(prefix="/api/planning", tags=["Druckplanung"])


def _ensure_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _detect_overlaps(scheduled_items: list[dict[str, Any]]) -> set[int]:
    """Detect time overlaps among jobs assigned to the same printer."""
    overlapping_ids: set[int] = set()
    by_printer: dict[int, list[dict[str, Any]]] = {}
    for item in scheduled_items:
        pid = item.get("planned_printer_id")
        if pid and item.get("planned_start") and item.get("planned_end"):
            by_printer.setdefault(pid, []).append(item)

    for _pid, items in by_printer.items():
        sorted_items = sorted(items, key=lambda x: x["planned_start"])
        for i in range(len(sorted_items)):
            for j in range(i + 1, len(sorted_items)):
                a = sorted_items[i]
                b = sorted_items[j]
                if b["planned_start"] < a["planned_end"]:
                    overlapping_ids.add(a["id"])
                    overlapping_ids.add(b["id"])
                else:
                    break
    return overlapping_ids


@router.get("")
async def get_planning_overview(
    printer_id: int | None = Query(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    is_admin = user.role == UserRole.ADMIN
    printers = (await db.execute(select(Printer).order_by(Printer.sort_order, Printer.id))).scalars().all()
    users = {u.id: u.display_name for u in (await db.execute(select(User))).scalars().all()}
    printer_names = {p.id: p.name for p in printers}

    active_statuses = [
        JobStatus.SUBMITTED,
        JobStatus.IN_REVIEW,
        JobStatus.APPROVED,
        JobStatus.SCHEDULED,
        JobStatus.PREPARING,
        JobStatus.PRINTING,
        JobStatus.PAUSED,
        JobStatus.PARTIALLY_COMPLETED,
    ]
    q = select(PrintJob).where(PrintJob.status.in_(active_statuses)).order_by(
        PrintJob.planned_start.asc().nulls_last(), PrintJob.created_at.asc()
    )
    if printer_id:
        q = q.where((PrintJob.planned_printer_id == printer_id) | (PrintJob.planned_printer_id.is_(None)))
    jobs = (await db.execute(q)).scalars().all()

    scheduled: list[dict[str, Any]] = []
    unscheduled: list[dict[str, Any]] = []
    queues: dict[int, list[dict[str, Any]]] = {p.id: [] for p in printers}

    for j in jobs:
        ser = serialize_job(
            j,
            is_admin=is_admin,
            submitter_name=users.get(j.submitted_by_id, "Unbekannt"),
            printer_name=printer_names.get(j.planned_printer_id) if j.planned_printer_id else None,
        )
        deadline_warning = False
        if j.desired_by and j.planned_end:
            deadline_warning = _ensure_utc(j.planned_end).date() > j.desired_by
        ser["deadline_warning"] = deadline_warning
        ser["has_overlap"] = False

        if j.planned_printer_id and j.planned_start:
            end_dt = _ensure_utc(j.planned_end) if j.planned_end else (
                _ensure_utc(j.planned_start) + timedelta(seconds=j.estimated_duration_seconds or 3600)
            )
            ser["planned_end"] = end_dt.isoformat()
            scheduled.append(ser)
            if j.planned_printer_id in queues:
                queues[j.planned_printer_id].append(ser)
        else:
            unscheduled.append(ser)

    overlap_ids = _detect_overlaps(scheduled)
    for item in scheduled:
        item["has_overlap"] = item["id"] in overlap_ids

    return {
        "printers": [
            {
                "id": p.id,
                "name": p.name,
                "model": p.model,
                "is_online": p.is_online,
                "state": p.state.value,
                "queue": queues.get(p.id, []),
            }
            for p in printers
        ],
        "scheduled": scheduled,
        "unscheduled": unscheduled,
        "overlaps_count": len(overlap_ids),
    }


@router.patch("/jobs/{job_id}/schedule")
async def schedule_job(
    job_id: int,
    payload: JobScheduleRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    job = await db.get(PrintJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Druckauftrag nicht gefunden.")

    warnings: list[str] = []
    if payload.planned_printer_id is None and payload.planned_start is None:
        # Unschedule
        job.planned_printer_id = None
        job.planned_start = None
        job.planned_end = None
        await release_reservations_for_job(db, job.id)
        if job.status == JobStatus.SCHEDULED:
            job.status = JobStatus.APPROVED
            db.add(
                PrintJobStatusHistory(
                    job_id=job.id,
                    from_status=JobStatus.SCHEDULED.value,
                    to_status=JobStatus.APPROVED.value,
                    changed_by_id=admin.id,
                    trigger="manual",
                    comment="Einplanung entfernt.",
                )
            )
    else:
        if payload.planned_printer_id:
            pr = await db.get(Printer, payload.planned_printer_id)
            if not pr:
                raise HTTPException(status_code=404, detail="Drucker nicht gefunden.")
            job.planned_printer_id = pr.id

        if payload.planned_start:
            start = _ensure_utc(payload.planned_start)
            job.planned_start = start
            if payload.planned_end:
                end = _ensure_utc(payload.planned_end)
                if end <= start:
                    raise HTTPException(status_code=400, detail="Die Endzeit muss nach der Startzeit liegen.")
                job.planned_end = end
            else:
                dur = job.estimated_duration_seconds or 3600
                job.planned_end = start + timedelta(seconds=dur)

        # Reserve filament when definitively scheduled
        if payload.reserve_filament and job.filament_assignments_json:
            ok, msgs = await reserve_filament_for_job(
                db,
                job.id,
                job.filament_assignments_json,
                allow_override=payload.allow_filament_override,
            )
            if not ok:
                raise HTTPException(
                    status_code=409,
                    detail="Nicht genügend Filament vorhanden für Reservierung: " + " ".join(msgs),
                )
            warnings.extend(msgs)
            if payload.allow_filament_override and msgs:
                job.filament_warning_override = True

        if job.status in {JobStatus.SUBMITTED, JobStatus.IN_REVIEW, JobStatus.APPROVED}:
            prev = job.status.value
            job.status = JobStatus.SCHEDULED
            db.add(
                PrintJobStatusHistory(
                    job_id=job.id,
                    from_status=prev,
                    to_status=JobStatus.SCHEDULED.value,
                    changed_by_id=admin.id,
                    trigger="manual",
                    comment="Auftrag eingeplant.",
                )
            )

        if job.desired_by and job.planned_end and _ensure_utc(job.planned_end).date() > job.desired_by:
            warnings.append("Hinweis: Die geplante Fertigstellung liegt nach dem Wunschdatum.")

    await log_event(db, "job", f"Planung für {job.job_number} aktualisiert.", user_id=admin.id)
    await db.commit()
    await ws_manager.broadcast("planning_updated", {"job_id": job.id})
    return {"ok": True, "warnings": warnings, "job_id": job.id, "planned_start": job.planned_start.isoformat() if job.planned_start else None, "planned_end": job.planned_end.isoformat() if job.planned_end else None}
