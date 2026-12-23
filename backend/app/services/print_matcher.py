"""Automatic print detection, job matching, multi-plate tracking, and idempotent completion handler.

Important firmware safeguard:
Bambu Lab printers echo the last gcode_file and subtask_name even while IDLE or after power cycle.
This matcher ONLY creates/updates a PrintRun on a genuine transition into PREPARE/RUNNING
(or updates an already-active PrintRun). When ambiguous, it NEVER mutates a random job — instead
it records an UnknownPrintEvent so the administrator can link, mark external, or ignore it.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    FilamentTxType,
    JobStatus,
    Printer,
    PrinterState,
    PrintJob,
    PrintJobStatusHistory,
    PrintRun,
    PrintRunStatus,
    UnknownPrintEvent,
)
from app.services.audit_svc import log_event
from app.services.filament_svc import record_filament_transaction, release_reservations_for_job
from app.services.ws_manager import ws_manager

logger = logging.getLogger("printhub.matcher")

JOB_NUMBER_RE = re.compile(r"(PH-\d{4,})", re.IGNORECASE)
ACTIVE_STATES = {PrinterState.PREPARING, PrinterState.HEATING, PrinterState.CALIBRATING, PrinterState.PRINTING}
IDLE_STATES = {PrinterState.OFFLINE, PrinterState.READY, PrinterState.FINISHED, PrinterState.ERROR}


async def _add_status_history(
    db: AsyncSession,
    job: PrintJob,
    to_status: JobStatus,
    trigger: str,
    comment: str | None = None,
) -> None:
    if job.status == to_status:
        return
    prev = job.status.value
    job.status = to_status
    db.add(
        PrintJobStatusHistory(
            job_id=job.id,
            from_status=prev,
            to_status=to_status.value,
            trigger=trigger,
            comment=comment,
        )
    )


async def _find_candidate_job(
    db: AsyncSession,
    printer: Printer,
    subtask_name: str | None,
    gcode_file: str | None,
) -> tuple[PrintJob | None, str | None]:
    """Try unambiguous matching signals in strict priority order."""
    search_text = " ".join(filter(None, [subtask_name, gcode_file]))

    # 1. Exact PrintHub job number (e.g. PH-0042) in subtask_name or gcode_file
    match = JOB_NUMBER_RE.search(search_text)
    if match:
        job_num = match.group(1).upper()
        job = (
            await db.execute(select(PrintJob).where(PrintJob.job_number == job_num))
        ).scalar_one_or_none()
        if job and job.status not in {JobStatus.REJECTED, JobStatus.CANCELLED, JobStatus.PICKED_UP}:
            return job, "job_number"

    # 2. Exact prepared filename stem match
    if gcode_file or subtask_name:
        candidate_jobs = (
            await db.execute(
                select(PrintJob).where(
                    PrintJob.status.in_(
                        [JobStatus.PREPARING, JobStatus.SCHEDULED, JobStatus.APPROVED, JobStatus.PARTIALLY_COMPLETED]
                    ),
                    PrintJob.prepared_filename.is_not(None),
                )
            )
        ).scalars().all()
        norm_sub = (subtask_name or "").lower().strip()
        norm_file = (gcode_file or "").lower().strip()
        for job in candidate_jobs:
            pf = (job.prepared_filename or "").lower()
            stem = pf.rsplit(".", 1)[0]
            if stem and (stem in norm_file or stem in norm_sub):
                return job, "filename"

    # 3. Single unambiguously prepared job for this printer within last 3 hours
    cutoff = datetime.now(UTC) - timedelta(hours=3)
    recent_prepared = (
        await db.execute(
            select(PrintJob).where(
                PrintJob.status == JobStatus.PREPARING,
                PrintJob.prepared_at >= cutoff,
                (PrintJob.prepared_printer_id == printer.id)
                | (PrintJob.planned_printer_id == printer.id)
                | (PrintJob.prepared_printer_id.is_(None)),
            )
        )
    ).scalars().all()
    if len(recent_prepared) == 1:
        return recent_prepared[0], "prepared_window"

    return None, None


async def handle_printer_state_transition(
    db: AsyncSession,
    printer: Printer,
    old_state: PrinterState,
    new_state: PrinterState,
    telemetry: dict[str, Any],
) -> None:
    """React safely to genuine MQTT state transitions and update active PrintRuns/PrintJobs."""
    printer_job_id = telemetry.get("printer_job_id") or telemetry.get("subtask_id")
    subtask_name = telemetry.get("subtask_name")
    gcode_file = telemetry.get("gcode_file")
    progress = int(telemetry.get("progress_percent") or 0)
    reported_g = telemetry.get("reported_filament_g")

    # Fetch currently active print run on this printer (if any)
    active_run = (
        await db.execute(
            select(PrintRun)
            .where(
                PrintRun.printer_id == printer.id,
                PrintRun.status.in_([PrintRunStatus.PREPARING, PrintRunStatus.PRINTING, PrintRunStatus.PAUSED]),
            )
            .order_by(PrintRun.id.desc())
        )
    ).scalars().first()

    # Transition INTO active print (must come from a non-active state to ignore idle echoes!)
    if old_state not in ACTIVE_STATES and new_state in ACTIVE_STATES:
        if active_run is None and not (old_state == PrinterState.PAUSED and new_state in ACTIVE_STATES):
            job, matched_by = await _find_candidate_job(db, printer, subtask_name, gcode_file)
            if job is not None:
                run = PrintRun(
                    job_id=job.id,
                    printer_id=printer.id,
                    is_external=False,
                    printer_job_id=str(printer_job_id) if printer_job_id else None,
                    subtask_name=subtask_name,
                    gcode_file=gcode_file,
                    matched_by=matched_by,
                    status=PrintRunStatus.PRINTING if new_state == PrinterState.PRINTING else PrintRunStatus.PREPARING,
                    progress_percent=progress,
                    estimated_weight_g=round(
                        (job.estimated_weight_g or 0.0) / max(1, job.required_runs), 1
                    )
                    if job.estimated_weight_g
                    else None,
                    weight_source="profile",
                )
                db.add(run)
                await db.flush()
                job.planned_printer_id = printer.id
                await _add_status_history(
                    db,
                    job,
                    JobStatus.PRINTING,
                    trigger="mqtt_start",
                    comment=f"Druckstart auf {printer.name} automatisch erkannt (Zuordnung: {matched_by}).",
                )
                await log_event(
                    db,
                    "printer",
                    f"Druckstart für {job.job_number} auf {printer.name} automatisch erkannt.",
                    details={"job_number": job.job_number, "matched_by": matched_by},
                )
                await ws_manager.broadcast(
                    "job_updated", {"job_id": job.id, "job_number": job.job_number, "status": job.status.value}
                )
                return
            else:
                # Ambiguous print! Prompt admin — NEVER modify a random job!
                existing_pending = (
                    await db.execute(
                        select(UnknownPrintEvent).where(
                            UnknownPrintEvent.printer_id == printer.id,
                            UnknownPrintEvent.resolution == "pending",
                            UnknownPrintEvent.subtask_name == subtask_name,
                        )
                    )
                ).scalar_one_or_none()
                if not existing_pending:
                    evt = UnknownPrintEvent(
                        printer_id=printer.id,
                        printer_job_id=str(printer_job_id) if printer_job_id else None,
                        subtask_name=subtask_name,
                        gcode_file=gcode_file,
                    )
                    db.add(evt)
                    await db.flush()
                    await log_event(
                        db,
                        "printer",
                        f"Auf {printer.name} wurde ein neuer nicht zugeordneter Druck erkannt ({subtask_name or gcode_file or 'Unbekannt'}).",
                        level="warning",
                    )
                    await ws_manager.broadcast(
                        "unknown_print_detected",
                        {
                            "event_id": evt.id,
                            "printer_id": printer.id,
                            "printer_name": printer.name,
                            "subtask_name": subtask_name,
                            "gcode_file": gcode_file,
                        },
                        admin_only=True,
                    )
                return

    # Update ongoing active run progress & pause/resume
    if active_run is not None:
        if new_state == PrinterState.PAUSED:
            active_run.status = PrintRunStatus.PAUSED
            if active_run.job_id:
                job = await db.get(PrintJob, active_run.job_id)
                if job and job.status == JobStatus.PRINTING:
                    await _add_status_history(db, job, JobStatus.PAUSED, trigger="mqtt_pause", comment="Druck pausiert.")
        elif new_state in ACTIVE_STATES:
            active_run.status = PrintRunStatus.PRINTING
            active_run.progress_percent = max(active_run.progress_percent, progress)
            if reported_g:
                active_run.actual_weight_g = float(reported_g)
                active_run.weight_source = "measured"
            if active_run.job_id:
                job = await db.get(PrintJob, active_run.job_id)
                if job and job.status == JobStatus.PAUSED:
                    await _add_status_history(db, job, JobStatus.PRINTING, trigger="mqtt_resume", comment="Druck fortgesetzt.")
        elif new_state == PrinterState.FINISHED:
            await finalize_print_run(
                db,
                active_run,
                outcome=PrintRunStatus.FINISHED,
                reported_weight_g=float(reported_g) if reported_g else None,
                trigger="mqtt_finish",
            )
        elif new_state == PrinterState.ERROR:
            await finalize_print_run(
                db,
                active_run,
                outcome=PrintRunStatus.FAILED,
                reported_weight_g=float(reported_g) if reported_g else None,
                trigger="mqtt_error",
                failure_reason=f"Druckerfehler gemeldet ({telemetry.get('print_error') or 'unbekannt'}).",
            )


async def finalize_print_run(
    db: AsyncSession,
    run: PrintRun,
    *,
    outcome: PrintRunStatus,
    reported_weight_g: float | None = None,
    trigger: str = "mqtt_finish",
    failure_reason: str | None = None,
    is_manual_cancel: bool = False,
) -> bool:
    """Idempotently finalize a PrintRun and deduct filament at most ONCE."""
    if run.completion_processed:
        return False  # Duplicate MQTT message guard!

    now = datetime.now(UTC)
    run.completion_processed = True
    run.status = outcome
    run.finished_at = now
    run.is_manual_cancel = is_manual_cancel
    if outcome == PrintRunStatus.FINISHED:
        run.progress_percent = 100
    if failure_reason:
        run.failure_reason = failure_reason

    started = run.started_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    run.duration_seconds = max(0, int((now - started).total_seconds()))

    if reported_weight_g is not None and reported_weight_g > 0:
        run.actual_weight_g = round(reported_weight_g, 1)
        run.weight_source = "measured"

    job: PrintJob | None = await db.get(PrintJob, run.job_id) if run.job_id else None

    # Deduct filament idempotently per spool
    if not run.filament_deducted and job is not None:
        await _deduct_filament_for_run(db, run, job, outcome)

    if job is not None:
        # Accumulate actual duration
        job.actual_duration_seconds = (job.actual_duration_seconds or 0) + (run.duration_seconds or 0)

        if outcome == PrintRunStatus.FINISHED:
            job.completed_runs = (job.completed_runs or 0) + 1
            if job.completed_runs >= max(1, job.required_runs or 1):
                await _add_status_history(
                    db,
                    job,
                    JobStatus.FINISHED,
                    trigger=trigger,
                    comment=f"Alle {job.required_runs} benötigten Druckvorgänge erfolgreich abgeschlossen.",
                )
                job.completed_at = now
                await release_reservations_for_job(db, job.id)
            else:
                await _add_status_history(
                    db,
                    job,
                    JobStatus.PARTIALLY_COMPLETED,
                    trigger=trigger,
                    comment=f"Druckvorgang {job.completed_runs} von {job.required_runs} abgeschlossen.",
                )
        elif outcome == PrintRunStatus.FAILED:
            await _add_status_history(
                db,
                job,
                JobStatus.FAILED,
                trigger=trigger,
                comment=failure_reason or "Druckvorgang fehlgeschlagen.",
            )
            await release_reservations_for_job(db, job.id)
        elif outcome == PrintRunStatus.CANCELLED:
            await _add_status_history(
                db,
                job,
                JobStatus.CANCELLED,
                trigger=trigger,
                comment="Druckvorgang abgebrochen.",
            )
            await release_reservations_for_job(db, job.id)

        await ws_manager.broadcast(
            "job_updated", {"job_id": job.id, "job_number": job.job_number, "status": job.status.value}
        )

    await db.flush()
    return True


async def _deduct_filament_for_run(
    db: AsyncSession,
    run: PrintRun,
    job: PrintJob,
    outcome: PrintRunStatus,
) -> None:
    """Deduct actual (or clearly marked estimated) filament consumption per spool atomically."""
    assignments = job.filament_assignments_json or []
    if not assignments:
        return

    runs_divisor = max(1, job.required_runs or 1)
    # Determine scaling factor for partial failed/cancelled prints (conservative, marked as estimate!)
    if outcome == PrintRunStatus.FINISHED:
        ratio = 1.0
    else:
        ratio = max(0.05, min(1.0, (run.progress_percent or 0) / 100.0))

    # Source priority: measured > sliced > profile > manual
    source = run.weight_source if run.actual_weight_g else (job.weight_source or "profile")
    if outcome != PrintRunStatus.FINISHED and source != "measured":
        source = "estimated_partial"

    total_est = sum(float(a.get("total_grams") or 0.0) for a in assignments)
    total_deducted = 0.0
    usage_records: list[dict[str, Any]] = []

    for idx, assign in enumerate(assignments):
        spool_id = assign.get("spool_id")
        if not spool_id:
            continue
        base_g = float(assign.get("total_grams") or 0.0) / runs_divisor
        if run.actual_weight_g and total_est > 0:
            share = float(assign.get("total_grams") or 0.0) / total_est
            deduct_g = round(run.actual_weight_g * share, 1)
        else:
            deduct_g = round(base_g * ratio, 1)

        if deduct_g <= 0:
            continue

        idem_key = f"run:{run.id}:spool:{spool_id}:idx:{idx}"
        tx = await record_filament_transaction(
            db,
            int(spool_id),
            -deduct_g,
            FilamentTxType.CONSUMPTION,
            reason=f"Druck {job.job_number} ({outcome.value})",
            data_source=source,
            is_automatic=True,
            job_id=job.id,
            print_run_id=run.id,
            idempotency_key=idem_key,
        )
        if tx is not None:
            total_deducted += deduct_g
            usage_records.append(
                {
                    "spool_id": int(spool_id),
                    "grams": deduct_g,
                    "data_source": source,
                }
            )

    if total_deducted > 0:
        run.filament_deducted = True
        run.filament_usage_json = usage_records
        if not run.actual_weight_g:
            run.actual_weight_g = round(total_deducted, 1)
            run.weight_source = source
        job.actual_weight_g = round((job.actual_weight_g or 0.0) + total_deducted, 1)
        # Compute actual CHF cost based on stored snapshot price_per_kg_chf
        total_cost = 0.0
        has_price = False
        for assign in assignments:
            p = assign.get("price_per_kg_chf")
            if p is not None and total_est > 0:
                has_price = True
                share = float(assign.get("total_grams") or 0.0) / total_est
                total_cost += (total_deducted * share * float(p)) / 1000.0
        if has_price:
            job.actual_cost_chf = round((job.actual_cost_chf or 0.0) + total_cost, 2)
