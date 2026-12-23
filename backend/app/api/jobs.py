"""Print jobs API: live estimation, submission, listing, details, Bambu Studio handoff, and unknown prints."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.deps import get_current_user, require_admin
from app.database import get_db
from app.models import (
    FilamentMaterial,
    FilamentSpool,
    JobStatus,
    Printer,
    PrintJob,
    PrintJobStatusHistory,
    PrintRun,
    PrintRunStatus,
    UnknownPrintEvent,
    User,
    UserRole,
)
from app.schemas import (
    JobCreateRequest,
    JobEstimateRequest,
    JobUpdateRequest,
    UnknownPrintResolveRequest,
)
from app.services.audit_svc import log_event
from app.services.bambu_studio import check_bambu_studio_status
from app.services.cost_calc import FilamentCostInput, calculate_material_cost
from app.services.filament_svc import (
    check_spool_sufficient,
    release_reservations_for_job,
    reserve_filament_for_job,
)
from app.services.makerworld import MakerWorldURLError, validate_makerworld_url
from app.services.risk_score import RiskInput, calculate_risk_score
from app.services.settings_svc import get_setting
from app.services.ws_manager import ws_manager

router = APIRouter(prefix="/api/jobs", tags=["Druckaufträge"])


async def _next_job_number(db: AsyncSession) -> str:
    result = await db.execute(select(func.max(PrintJob.id)))
    max_id = result.scalar() or 0
    return f"PH-{max_id + 1:04d}"


async def _gather_historical_stats(
    db: AsyncSession,
    model_id: str | None,
    profile_id: str | None,
    material: str | None,
    printer_model_code: str | None,
) -> dict[str, int]:
    """Aggregate own print outcome counts (excluding manual cancellations from technical failures)."""
    runs = (
        await db.execute(
            select(PrintRun).where(
                PrintRun.status.in_([PrintRunStatus.FINISHED, PrintRunStatus.FAILED, PrintRunStatus.CANCELLED]),
                PrintRun.is_manual_cancel.is_(False),
            )
        )
    ).scalars().all()
    if not runs:
        return {
            "hist_model_success": 0, "hist_model_fail": 0,
            "hist_profile_success": 0, "hist_profile_fail": 0,
            "hist_printer_success": 0, "hist_printer_fail": 0,
            "hist_material_success": 0, "hist_material_fail": 0,
        }

    jobs_by_id = {j.id: j for j in (await db.execute(select(PrintJob))).scalars().all()}
    printers_by_id = {p.id: p for p in (await db.execute(select(Printer))).scalars().all()}

    stats = {
        "hist_model_success": 0, "hist_model_fail": 0,
        "hist_profile_success": 0, "hist_profile_fail": 0,
        "hist_printer_success": 0, "hist_printer_fail": 0,
        "hist_material_success": 0, "hist_material_fail": 0,
    }
    for r in runs:
        if r.status == PrintRunStatus.CANCELLED:
            continue
        is_ok = r.status == PrintRunStatus.FINISHED
        key_suffix = "success" if is_ok else "fail"
        job = jobs_by_id.get(r.job_id) if r.job_id else None
        pr = printers_by_id.get(r.printer_id)

        if model_id and job and job.makerworld_model_id == model_id:
            stats[f"hist_model_{key_suffix}"] += 1
        if profile_id and job and job.makerworld_profile_id == profile_id:
            stats[f"hist_profile_{key_suffix}"] += 1
        if printer_model_code and pr and pr.model_code.lower() == printer_model_code.lower():
            stats[f"hist_printer_{key_suffix}"] += 1
        if material and job and job.material_summary and material.lower() in job.material_summary.lower():
            stats[f"hist_material_{key_suffix}"] += 1
    return stats


async def _evaluate_assignments_and_cost(
    db: AsyncSession,
    filament_assignments: list,
    quantity: int,
    currency: str,
    exclude_job_id: int | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    cost_inputs: list[FilamentCostInput] = []
    availability_checks: list[dict[str, Any]] = []
    spools_used: dict[int, FilamentSpool] = {}

    for a in filament_assignments:
        spool: FilamentSpool | None = None
        if a.spool_id:
            spool = await db.get(FilamentSpool, a.spool_id)
            if spool:
                spools_used[spool.id] = spool
        cost_inputs.append(
            FilamentCostInput(
                slot_index=a.slot_index,
                spool_id=spool.id if spool else None,
                material=(spool.material_type if spool else (a.material or "PLA")),
                color_name=(spool.color_name if spool else (a.color_name or "Unbekannt")),
                color_hex=(spool.color_hex if spool else (a.color_hex or "#333333")),
                price_per_kg_chf=spool.price_per_kg_chf if spool else None,
                total_grams_per_unit=a.grams_per_unit,
                support_grams_per_unit=a.support_grams_per_unit,
                purge_grams_per_unit=a.purge_grams_per_unit,
                breakdown_already_included=a.breakdown_already_included,
            )
        )

    cost_res = calculate_material_cost(cost_inputs, quantity=quantity, currency=currency)

    snapshot_assignments: list[dict[str, Any]] = []
    grams_by_spool: dict[int, float] = {}
    for item in cost_res.items:
        snapshot_assignments.append(
            {
                "slot_index": item.slot_index,
                "spool_id": item.spool_id,
                "material": item.material,
                "color_name": item.color_name,
                "color_hex": item.color_hex,
                "grams_per_unit": item.grams_per_unit,
                "total_grams": item.total_grams,
                "price_per_kg_chf": item.price_per_kg_chf,
                "cost_chf": item.cost_chf,
                "breakdown_already_included": item.breakdown_already_included,
                "support_grams_per_unit": item.support_grams_per_unit,
                "purge_grams_per_unit": item.purge_grams_per_unit,
            }
        )
        if item.spool_id:
            grams_by_spool[item.spool_id] = grams_by_spool.get(item.spool_id, 0.0) + item.total_grams

    for sid, req_g in grams_by_spool.items():
        chk = await check_spool_sufficient(db, sid, req_g, exclude_job_id=exclude_job_id)
        availability_checks.append(chk)

    cost_dict = {
        "quantity": cost_res.quantity,
        "total_grams": cost_res.total_grams,
        "total_cost_chf": cost_res.total_cost_chf,
        "currency": cost_res.currency,
        "is_estimate": cost_res.is_estimate,
        "missing_price_slots": cost_res.missing_price_slots,
        "items": snapshot_assignments,
    }
    return cost_dict, snapshot_assignments, availability_checks


def serialize_job(
    job: PrintJob,
    *,
    is_admin: bool,
    submitter_name: str = "Unbekannt",
    printer_name: str | None = None,
    include_details: bool = False,
    history: list[dict[str, Any]] | None = None,
    runs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": job.id,
        "job_number": job.job_number,
        "submitted_by_id": job.submitted_by_id,
        "submitted_by_name": submitter_name,
        "makerworld_url": job.makerworld_url,
        "makerworld_model_id": job.makerworld_model_id,
        "makerworld_profile_id": job.makerworld_profile_id,
        "model_name": job.model_name,
        "model_image_url": job.model_image_url,
        "model_creator": job.model_creator,
        "profile_name": job.profile_name,
        "selected_plates": job.selected_plates_json or [],
        "print_all_plates": job.print_all_plates,
        "quantity": job.quantity,
        "required_runs": job.required_runs,
        "completed_runs": job.completed_runs,
        "material_summary": job.material_summary,
        "color_summary": job.color_summary,
        "filament_assignments": job.filament_assignments_json or [],
        "estimated_weight_g": job.estimated_weight_g,
        "actual_weight_g": job.actual_weight_g,
        "weight_source": job.weight_source,
        "estimated_duration_seconds": job.estimated_duration_seconds,
        "actual_duration_seconds": job.actual_duration_seconds,
        "estimated_cost_chf": job.estimated_cost_chf,
        "actual_cost_chf": job.actual_cost_chf,
        "currency": job.currency,
        "risk_score": job.risk_score,
        "risk_level": job.risk_level,
        "risk_confidence": job.risk_confidence,
        "desired_by": job.desired_by.isoformat() if job.desired_by else None,
        "planned_printer_id": job.planned_printer_id,
        "planned_printer_name": printer_name,
        "planned_start": job.planned_start.isoformat() if job.planned_start else None,
        "planned_end": job.planned_end.isoformat() if job.planned_end else None,
        "user_note": job.user_note,
        "status": job.status.value,
        "is_read_by_admin": job.is_read_by_admin,
        "filament_warning_override": job.filament_warning_override,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }

    # Internal admin comments & Bambu Studio staging paths are ADMIN-ONLY!
    if is_admin:
        data["admin_note"] = job.admin_note
        data["prepared_filename"] = job.prepared_filename
        data["prepared_at"] = job.prepared_at.isoformat() if job.prepared_at else None

    if include_details:
        data["model_description"] = job.model_description
        data["model_snapshot"] = job.model_snapshot_json
        data["risk_details"] = job.risk_details_json
        data["status_history"] = history or []
        data["print_runs"] = runs or []

    return data


@router.post("/estimate")
async def estimate_job(
    payload: JobEstimateRequest,
    _user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Live recalculation endpoint for cost, duration, filament availability, and heuristic risk score."""
    currency = str(await get_setting(db, "currency", "CHF"))
    cost_dict, assignments, availability = await _evaluate_assignments_and_cost(
        db, payload.filament_assignments, payload.quantity, currency
    )

    printers = (await db.execute(select(Printer).where(Printer.is_enabled.is_(True)))).scalars().all()
    primary_mat = assignments[0]["material"] if assignments else None
    printer_model_code = printers[0].model_code if printers else None

    # Profile compatibility check against configured printers
    profile_compat: bool | None = None
    if payload.compatible_printers and printers:
        compat_lower = " ".join(payload.compatible_printers).lower()
        profile_compat = any(
            (p.model_code.lower().replace("_", " ") in compat_lower)
            or (p.model.lower().replace("bambu lab ", "") in compat_lower)
            for p in printers
        )

    # Material risk override from DB catalog
    mat_override: int | None = None
    if primary_mat:
        mat_row = (
            await db.execute(select(FilamentMaterial).where(func.lower(FilamentMaterial.name) == primary_mat.lower()))
        ).scalar_one_or_none()
        if mat_row:
            mat_override = mat_row.risk_modifier

    hist = await _gather_historical_stats(
        db, payload.makerworld_model_id, payload.profile_id, primary_mat, printer_model_code
    )
    plate_count = max(1, len(payload.selected_plates) or 1)
    total_duration = (
        int(payload.duration_seconds * payload.quantity) if payload.duration_seconds else None
    )

    risk_res = calculate_risk_score(
        RiskInput(
            model_rating=payload.model_rating,
            model_rating_count=payload.model_rating_count,
            profile_rating=payload.profile_rating,
            profile_rating_count=payload.profile_rating_count,
            successful_prints_reported=payload.print_count,
            downloads_count=payload.downloads_count,
            duration_seconds=total_duration,
            weight_g=cost_dict["total_grams"] or None,
            plate_count=plate_count,
            color_count=max(1, len(assignments)),
            filament_changes=payload.filament_changes,
            material_type=primary_mat,
            material_risk_override=mat_override,
            uses_supports=payload.uses_supports,
            printer_model_code=printer_model_code,
            profile_compatible=profile_compat,
            **hist,
        )
    )

    has_shortage = any(not c["sufficient"] for c in availability)
    return {
        "cost": cost_dict,
        "estimated_duration_seconds": total_duration,
        "availability": availability,
        "has_filament_shortage": has_shortage,
        "risk": {
            "score": risk_res.score,
            "level": risk_res.level,
            "level_label": risk_res.level_label,
            "color": risk_res.color,
            "confidence": risk_res.confidence,
            "confidence_label": risk_res.confidence_label,
            "is_heuristic": risk_res.is_heuristic,
            "disclaimer": risk_res.disclaimer,
            "positive_factors": risk_res.positive_factors,
            "risk_factors": risk_res.risk_factors,
            "neutral_notes": risk_res.neutral_notes,
            "breakdown": risk_res.breakdown,
        },
    }


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_job(
    payload: JobCreateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        normalized_url, mw_model_id, _ = validate_makerworld_url(payload.makerworld_url)
    except MakerWorldURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    currency = str(await get_setting(db, "currency", "CHF"))
    cost_dict, assignments, _avail = await _evaluate_assignments_and_cost(
        db, payload.filament_assignments, payload.quantity, currency
    )

    materials = list(dict.fromkeys([a["material"] for a in assignments if a.get("material")]))
    colors = list(dict.fromkeys([a["color_name"] for a in assignments if a.get("color_name")]))
    primary_mat = materials[0] if materials else None

    snap = payload.model_snapshot or {}
    hist = await _gather_historical_stats(
        db, payload.makerworld_model_id or mw_model_id, payload.makerworld_profile_id, primary_mat, None
    )
    plates_count = max(1, len(payload.selected_plates) or 1)
    required_runs = plates_count * max(1, payload.quantity)
    total_duration = (
        int(payload.estimated_duration_seconds * payload.quantity)
        if payload.estimated_duration_seconds
        else None
    )

    risk_res = calculate_risk_score(
        RiskInput(
            model_rating=snap.get("rating"),
            model_rating_count=snap.get("rating_count"),
            downloads_count=snap.get("download_count"),
            successful_prints_reported=snap.get("print_count"),
            duration_seconds=total_duration,
            weight_g=cost_dict["total_grams"] or None,
            plate_count=plates_count,
            color_count=max(1, len(assignments)),
            material_type=primary_mat,
            **hist,
        )
    )

    job_number = await _next_job_number(db)
    job = PrintJob(
        job_number=job_number,
        submitted_by_id=user.id,
        makerworld_url=normalized_url,
        makerworld_model_id=payload.makerworld_model_id or mw_model_id,
        makerworld_profile_id=payload.makerworld_profile_id,
        model_name=payload.model_name.strip(),
        model_image_url=payload.model_image_url,
        model_description=payload.model_description,
        model_creator=payload.model_creator,
        model_snapshot_json=snap,
        profile_name=payload.profile_name,
        selected_plates_json=payload.selected_plates,
        print_all_plates=payload.print_all_plates,
        quantity=payload.quantity,
        required_runs=required_runs,
        completed_runs=0,
        material_summary=", ".join(materials) if materials else None,
        color_summary=", ".join(colors) if colors else None,
        filament_assignments_json=assignments,
        estimated_weight_g=cost_dict["total_grams"] if cost_dict["total_grams"] > 0 else None,
        weight_source="profile" if cost_dict["total_grams"] > 0 else "unknown",
        estimated_duration_seconds=total_duration,
        estimated_cost_chf=cost_dict["total_cost_chf"],
        currency=currency,
        risk_score=risk_res.score,
        risk_level=risk_res.level,
        risk_confidence=risk_res.confidence,
        risk_details_json={
            "level_label": risk_res.level_label,
            "color": risk_res.color,
            "confidence_label": risk_res.confidence_label,
            "is_heuristic": risk_res.is_heuristic,
            "disclaimer": risk_res.disclaimer,
            "positive_factors": risk_res.positive_factors,
            "risk_factors": risk_res.risk_factors,
            "neutral_notes": risk_res.neutral_notes,
        },
        desired_by=payload.desired_by,
        user_note=payload.user_note.strip() if payload.user_note else None,
        status=JobStatus.SUBMITTED,
        is_read_by_admin=(user.role == UserRole.ADMIN),
    )
    db.add(job)
    await db.flush()

    db.add(
        PrintJobStatusHistory(
            job_id=job.id,
            from_status=None,
            to_status=JobStatus.SUBMITTED.value,
            changed_by_id=user.id,
            trigger="submitted",
            comment=f"Druckauftrag eingereicht von {user.display_name}.",
        )
    )
    await log_event(db, "job", f"Neuer Druckauftrag {job.job_number} ('{job.model_name}') eingereicht.", user_id=user.id)
    await db.commit()
    await db.refresh(job)

    await ws_manager.broadcast(
        "job_created",
        {"job_id": job.id, "job_number": job.job_number, "model_name": job.model_name, "status": job.status.value},
    )
    return serialize_job(job, is_admin=(user.role == UserRole.ADMIN), submitter_name=user.display_name, include_details=True)


@router.get("/unknown-prints")
async def list_unknown_prints(
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    events = (
        await db.execute(
            select(UnknownPrintEvent).where(UnknownPrintEvent.resolution == "pending").order_by(desc(UnknownPrintEvent.detected_at))
        )
    ).scalars().all()
    printers = {p.id: p.name for p in (await db.execute(select(Printer))).scalars().all()}
    return [
        {
            "id": e.id,
            "printer_id": e.printer_id,
            "printer_name": printers.get(e.printer_id, f"Drucker #{e.printer_id}"),
            "printer_job_id": e.printer_job_id,
            "subtask_name": e.subtask_name,
            "gcode_file": e.gcode_file,
            "detected_at": e.detected_at.isoformat() if e.detected_at else None,
        }
        for e in events
    ]


@router.post("/unknown-prints/{event_id}/resolve")
async def resolve_unknown_print(
    event_id: int,
    payload: UnknownPrintResolveRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    evt = await db.get(UnknownPrintEvent, event_id)
    if not evt:
        raise HTTPException(status_code=404, detail="Ereignis nicht gefunden.")
    if evt.resolution != "pending":
        raise HTTPException(status_code=400, detail="Dieses Ereignis wurde bereits bearbeitet.")

    now = datetime.now(UTC)
    if payload.action == "link":
        if not payload.job_id:
            raise HTTPException(status_code=400, detail="Bitte wähle einen Auftrag zum Zuordnen aus.")
        job = await db.get(PrintJob, payload.job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Auftrag nicht gefunden.")
        run = PrintRun(
            job_id=job.id,
            printer_id=evt.printer_id,
            is_external=False,
            printer_job_id=evt.printer_job_id,
            subtask_name=evt.subtask_name,
            gcode_file=evt.gcode_file,
            matched_by="manual",
            status=PrintRunStatus.PRINTING,
        )
        db.add(run)
        await db.flush()
        evt.resolution = "linked"
        evt.resolved_job_id = job.id
        evt.resolved_run_id = run.id
        evt.resolved_at = now
        prev = job.status.value
        job.status = JobStatus.PRINTING
        job.planned_printer_id = evt.printer_id
        db.add(
            PrintJobStatusHistory(
                job_id=job.id,
                from_status=prev,
                to_status=JobStatus.PRINTING.value,
                changed_by_id=admin.id,
                trigger="manual_link",
                comment="Aktiven Druck manuell zugeordnet.",
            )
        )
    elif payload.action == "external":
        run = PrintRun(
            job_id=None,
            printer_id=evt.printer_id,
            is_external=True,
            printer_job_id=evt.printer_job_id,
            subtask_name=evt.subtask_name,
            gcode_file=evt.gcode_file,
            matched_by="external",
            status=PrintRunStatus.PRINTING,
        )
        db.add(run)
        await db.flush()
        evt.resolution = "external"
        evt.resolved_run_id = run.id
        evt.resolved_at = now
    else:
        evt.resolution = "ignored"
        evt.resolved_at = now

    await db.commit()
    return {"ok": True, "resolution": evt.resolution}


@router.get("")
async def list_jobs(
    status_filter: str | None = Query(None, alias="status"),
    submitted_by_id: int | None = Query(None),
    printer_id: int | None = Query(None),
    material: str | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    search: str | None = Query(None),
    sort: str = Query("newest"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    q = select(PrintJob)
    if status_filter:
        q = q.where(PrintJob.status == status_filter)
    if submitted_by_id:
        q = q.where(PrintJob.submitted_by_id == submitted_by_id)
    if printer_id:
        q = q.where(PrintJob.planned_printer_id == printer_id)

    if sort == "oldest":
        q = q.order_by(PrintJob.created_at.asc())
    elif sort == "desired_by":
        q = q.order_by(PrintJob.desired_by.asc().nulls_last(), PrintJob.created_at.desc())
    elif sort == "cost_desc":
        q = q.order_by(PrintJob.estimated_cost_chf.desc().nulls_last())
    elif sort == "duration_desc":
        q = q.order_by(PrintJob.estimated_duration_seconds.desc().nulls_last())
    else:
        q = q.order_by(PrintJob.created_at.desc())

    jobs = (await db.execute(q)).scalars().all()
    users = {u.id: u.display_name for u in (await db.execute(select(User))).scalars().all()}
    printers = {p.id: p.name for p in (await db.execute(select(Printer))).scalars().all()}
    is_admin = user.role == UserRole.ADMIN

    out = []
    for j in jobs:
        if material and (not j.material_summary or material.lower() not in j.material_summary.lower()):
            continue
        if date_from and j.created_at.date() < date_from:
            continue
        if date_to and j.created_at.date() > date_to:
            continue
        if search:
            hay = f"{j.job_number} {j.model_name} {j.material_summary or ''} {j.color_summary or ''} {users.get(j.submitted_by_id, '')}".lower()
            if search.lower() not in hay:
                continue
        out.append(
            serialize_job(
                j,
                is_admin=is_admin,
                submitter_name=users.get(j.submitted_by_id, "Unbekannt"),
                printer_name=printers.get(j.planned_printer_id) if j.planned_printer_id else None,
            )
        )
    return out


@router.get("/{job_id}")
async def get_job_detail(
    job_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    job = await db.get(PrintJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Druckauftrag nicht gefunden.")

    is_admin = user.role == UserRole.ADMIN
    # Admin first-open logic: mark read and optionally switch Neu eingereicht -> In Bearbeitung.
    # Opening by normal users MUST NEVER trigger any status change!
    if is_admin and not job.is_read_by_admin:
        job.is_read_by_admin = True
        auto_review = bool(await get_setting(db, "auto_mark_in_review_on_admin_open", True))
        if auto_review and job.status == JobStatus.SUBMITTED:
            job.status = JobStatus.IN_REVIEW
            db.add(
                PrintJobStatusHistory(
                    job_id=job.id,
                    from_status=JobStatus.SUBMITTED.value,
                    to_status=JobStatus.IN_REVIEW.value,
                    changed_by_id=user.id,
                    trigger="auto_open",
                    comment="Auftrag durch Administrator geöffnet.",
                )
            )
        await db.commit()
        await db.refresh(job)

    users = {u.id: u.display_name for u in (await db.execute(select(User))).scalars().all()}
    printers = {p.id: p.name for p in (await db.execute(select(Printer))).scalars().all()}

    hist_rows = (
        await db.execute(
            select(PrintJobStatusHistory).where(PrintJobStatusHistory.job_id == job.id).order_by(PrintJobStatusHistory.created_at)
        )
    ).scalars().all()
    history = [
        {
            "id": h.id,
            "from_status": h.from_status,
            "to_status": h.to_status,
            "changed_by_name": users.get(h.changed_by_id) if h.changed_by_id else "System",
            "trigger": h.trigger,
            "comment": h.comment,
            "created_at": h.created_at.isoformat() if h.created_at else None,
        }
        for h in hist_rows
    ]

    run_rows = (
        await db.execute(select(PrintRun).where(PrintRun.job_id == job.id).order_by(desc(PrintRun.started_at)))
    ).scalars().all()
    runs = [
        {
            "id": r.id,
            "printer_id": r.printer_id,
            "printer_name": printers.get(r.printer_id, f"Drucker #{r.printer_id}"),
            "status": r.status.value,
            "progress_percent": r.progress_percent,
            "matched_by": r.matched_by,
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            "duration_seconds": r.duration_seconds,
            "actual_weight_g": r.actual_weight_g,
            "estimated_weight_g": r.estimated_weight_g,
            "weight_source": r.weight_source,
            "filament_deducted": r.filament_deducted,
            "failure_reason": r.failure_reason,
        }
        for r in run_rows
    ]

    return serialize_job(
        job,
        is_admin=is_admin,
        submitter_name=users.get(job.submitted_by_id, "Unbekannt"),
        printer_name=printers.get(job.planned_printer_id) if job.planned_printer_id else None,
        include_details=True,
        history=history,
        runs=runs,
    )


@router.patch("/{job_id}")
async def update_job(
    job_id: int,
    payload: JobUpdateRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    job = await db.get(PrintJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Druckauftrag nicht gefunden.")

    data = payload.model_dump(exclude_unset=True)
    new_status = data.pop("status", None)
    status_comment = data.pop("status_comment", None)
    new_filaments = data.pop("filament_assignments", None)

    for k, v in data.items():
        setattr(job, k, v)

    if new_filaments is not None:
        currency = job.currency or "CHF"
        cost_dict, assignments, _ = await _evaluate_assignments_and_cost(
            db, payload.filament_assignments or [], job.quantity, currency, exclude_job_id=job.id
        )
        job.filament_assignments_json = assignments
        job.estimated_weight_g = cost_dict["total_grams"]
        job.estimated_cost_chf = cost_dict["total_cost_chf"]
        job.material_summary = ", ".join(dict.fromkeys([a["material"] for a in assignments if a.get("material")]))
        job.color_summary = ", ".join(dict.fromkeys([a["color_name"] for a in assignments if a.get("color_name")]))

    if new_status is not None and new_status != job.status:
        prev = job.status.value
        job.status = new_status
        db.add(
            PrintJobStatusHistory(
                job_id=job.id,
                from_status=prev,
                to_status=new_status.value,
                changed_by_id=admin.id,
                trigger="manual",
                comment=status_comment or "Status durch Administrator angepasst.",
            )
        )
        if new_status in {JobStatus.REJECTED, JobStatus.CANCELLED, JobStatus.PICKED_UP, JobStatus.FINISHED}:
            await release_reservations_for_job(db, job.id)
        if new_status == JobStatus.FINISHED and not job.completed_at:
            job.completed_at = datetime.now(UTC)
        if new_status == JobStatus.SCHEDULED and job.filament_assignments_json:
            await reserve_filament_for_job(
                db, job.id, job.filament_assignments_json, allow_override=job.filament_warning_override
            )

    await log_event(db, "job", f"Druckauftrag {job.job_number} wurde durch Administrator bearbeitet.", user_id=admin.id)
    await db.commit()
    await db.refresh(job)
    await ws_manager.broadcast(
        "job_updated", {"job_id": job.id, "job_number": job.job_number, "status": job.status.value}
    )
    submitter = await db.get(User, job.submitted_by_id)
    printer = await db.get(Printer, job.planned_printer_id) if job.planned_printer_id else None
    return serialize_job(
        job,
        is_admin=True,
        submitter_name=submitter.display_name if submitter else "Unbekannt",
        printer_name=printer.name if printer else None,
        include_details=True,
    )


@router.delete("/{job_id}")
async def delete_job(
    job_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    job = await db.get(PrintJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Druckauftrag nicht gefunden.")
    job_num = job.job_number
    await release_reservations_for_job(db, job.id)
    await db.delete(job)
    await log_event(db, "job", f"Druckauftrag {job_num} wurde gelöscht.", user_id=admin.id)
    await db.commit()
    return {"ok": True}


@router.post("/{job_id}/open-bambu-studio")
async def open_in_bambu_studio(
    job_id: int,
    printer_id: int | None = Query(None),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Prepare a job for Bambu Studio: mark as 'wird_vorbereitet', record preparation timestamp, return URL."""
    job = await db.get(PrintJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Druckauftrag nicht gefunden.")

    prev = job.status.value
    job.status = JobStatus.PREPARING
    job.prepared_at = datetime.now(UTC)
    if printer_id:
        job.prepared_printer_id = printer_id
    elif job.planned_printer_id:
        job.prepared_printer_id = job.planned_printer_id

    if not job.prepared_filename:
        from app.services.bambu_studio import build_prepared_filename
        job.prepared_filename = build_prepared_filename(job.job_number, job.model_name, ".3mf")

    db.add(
        PrintJobStatusHistory(
            job_id=job.id,
            from_status=prev,
            to_status=JobStatus.PREPARING.value,
            changed_by_id=admin.id,
            trigger="bambu_studio",
            comment=f"Für Bambu Studio vorbereitet (Dateiname: {job.prepared_filename}).",
        )
    )
    await log_event(db, "job", f"Auftrag {job.job_number} in Bambu Studio geöffnet.", user_id=admin.id)
    await db.commit()

    bs_status = await check_bambu_studio_status()
    settings = get_settings()
    file_ready = bool(job.prepared_file_path)
    return {
        "ok": True,
        "bambu_studio_url": settings.bambu_studio_public_path,
        "bambu_studio_available": bs_status["available"],
        "prepared_filename": job.prepared_filename,
        "file_ready_in_shared_folder": file_ready,
        "instructions": (
            f"Die Datei '{job.prepared_filename}' liegt im gemeinsamen Ordner /models bereit. "
            "Öffne sie in Bambu Studio, prüfe alle Einstellungen und starte den Druck selbstständig."
            if file_ready
            else f"Da kein direkter automatischer MakerWorld-Download verfügbar ist, lade das Modell über den MakerWorld-Link herunter und importiere die .3mf-Datei als Administrator in diesen Auftrag. Empfohlener Dateiname: {job.prepared_filename}."
        ),
        "status": job.status.value,
    }
