"""Dashboard summary and system/audit logs routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.jobs import serialize_job
from app.api.printers import _get_active_job_map, serialize_printer
from app.config import get_settings
from app.core.deps import get_current_user, require_admin
from app.core.logging import redact_secrets
from app.database import get_db
from app.models import (
    AuditLog,
    FilamentSpool,
    JobStatus,
    Printer,
    PrinterState,
    PrintJob,
    UnknownPrintEvent,
    User,
    UserRole,
)
from app.services.filament_svc import compute_spool_availability

router = APIRouter(prefix="/api", tags=["Dashboard & Protokolle"])


@router.get("/dashboard")
async def get_dashboard(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    is_admin = user.role == UserRole.ADMIN
    printers = (await db.execute(select(Printer).order_by(Printer.sort_order, Printer.id))).scalars().all()
    spools = (await db.execute(select(FilamentSpool).where(FilamentSpool.is_archived.is_(False)))).scalars().all()
    all_jobs = (await db.execute(select(PrintJob).order_by(desc(PrintJob.created_at)))).scalars().all()
    users = {u.id: u.display_name for u in (await db.execute(select(User))).scalars().all()}
    printer_names = {p.id: p.name for p in printers}
    active_map = await _get_active_job_map(db)

    active_printers = sum(1 for p in printers if p.is_online)
    running_prints = sum(
        1 for p in printers if p.state in {PrinterState.PRINTING, PrinterState.HEATING, PrinterState.CALIBRATING, PrinterState.PREPARING}
    )
    open_jobs = sum(
        1 for j in all_jobs if j.status in {JobStatus.SUBMITTED, JobStatus.IN_REVIEW, JobStatus.APPROVED}
    )
    scheduled_jobs = sum(1 for j in all_jobs if j.status == JobStatus.SCHEDULED)

    available_spools = 0
    low_filament_alerts = []
    for s in spools:
        avail = compute_spool_availability(s)
        if avail["availability_status"] == "verfuegbar":
            available_spools += 1
        elif avail["availability_status"] in {"niedriger_bestand", "leer"}:
            low_filament_alerts.append(
                {
                    "spool_id": s.id,
                    "spool_code": s.spool_code,
                    "name": f"{s.manufacturer} {s.product_series} {s.color_name}",
                    "material_type": s.material_type,
                    "color_hex": s.color_hex,
                    "remaining_weight_g": avail["physical_g"],
                    "free_weight_g": avail["free_g"],
                    "warn_threshold_g": s.warn_threshold_g,
                    "status": avail["availability_status"],
                }
            )

    printer_alerts = [
        {"printer_id": p.id, "printer_name": p.name, "state": p.state.value, "message": p.last_error or "Drucker meldet einen Fehler."}
        for p in printers
        if p.state == PrinterState.ERROR or p.last_error
    ]

    queue_jobs = [
        serialize_job(j, is_admin=is_admin, submitter_name=users.get(j.submitted_by_id, "Unbekannt"), printer_name=printer_names.get(j.planned_printer_id) if j.planned_printer_id else None)
        for j in all_jobs
        if j.status in {JobStatus.SCHEDULED, JobStatus.PREPARING, JobStatus.PRINTING, JobStatus.PAUSED, JobStatus.APPROVED}
    ]
    queue_jobs.sort(key=lambda x: x.get("planned_start") or "9999")

    recent_submitted = [
        serialize_job(j, is_admin=is_admin, submitter_name=users.get(j.submitted_by_id, "Unbekannt"), printer_name=printer_names.get(j.planned_printer_id) if j.planned_printer_id else None)
        for j in all_jobs[:6]
    ]
    recent_completed = [
        serialize_job(j, is_admin=is_admin, submitter_name=users.get(j.submitted_by_id, "Unbekannt"), printer_name=printer_names.get(j.planned_printer_id) if j.planned_printer_id else None)
        for j in sorted(
            [x for x in all_jobs if x.status in {JobStatus.FINISHED, JobStatus.PICKED_UP}],
            key=lambda x: x.completed_at or x.updated_at,
            reverse=True,
        )[:6]
    ]

    unknown_prints = []
    if is_admin:
        u_rows = (
            await db.execute(
                select(UnknownPrintEvent).where(UnknownPrintEvent.resolution == "pending").order_by(desc(UnknownPrintEvent.detected_at))
            )
        ).scalars().all()
        unknown_prints = [
            {
                "id": e.id,
                "printer_id": e.printer_id,
                "printer_name": printer_names.get(e.printer_id, f"Drucker #{e.printer_id}"),
                "subtask_name": e.subtask_name,
                "gcode_file": e.gcode_file,
                "detected_at": e.detected_at.isoformat() if e.detected_at else None,
            }
            for e in u_rows
        ]

    return {
        "kpis": {
            "active_printers": active_printers,
            "total_printers": len(printers),
            "running_prints": running_prints,
            "open_jobs": open_jobs,
            "scheduled_jobs": scheduled_jobs,
            "available_spools": available_spools,
            "low_filament_count": len(low_filament_alerts),
        },
        "printers": [serialize_printer(p, is_admin=is_admin, active_job_info=active_map.get(p.id)) for p in printers],
        "queue": queue_jobs[:10],
        "recent_submitted": recent_submitted,
        "recent_completed": recent_completed,
        "filament_alerts": low_filament_alerts,
        "printer_alerts": printer_alerts,
        "unknown_prints": unknown_prints,
    }


@router.get("/logs/audit")
async def get_audit_logs(
    category: str | None = Query(None),
    level: str | None = Query(None),
    limit: int = Query(150, ge=1, le=500),
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    q = select(AuditLog).order_by(desc(AuditLog.created_at)).limit(limit)
    if category:
        q = q.where(AuditLog.category == category)
    if level:
        q = q.where(AuditLog.level == level)
    rows = (await db.execute(q)).scalars().all()
    users = {u.id: u.display_name for u in (await db.execute(select(User))).scalars().all()}
    return [
        {
            "id": r.id,
            "category": r.category,
            "level": r.level,
            "message": r.message,
            "details": r.details_json,
            "user_name": users.get(r.user_id) if r.user_id else "System",
            "ip_address": r.ip_address,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@router.get("/logs/system")
async def get_system_log_tail(
    lines: int = Query(200, ge=10, le=1000),
    _admin: User = Depends(require_admin),
):
    log_path = get_settings().logs_dir / "printhub.log"
    if not log_path.exists():
        return {"lines": []}
    content = log_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    return {"lines": [redact_secrets(line) for line in content[-lines:]]}
