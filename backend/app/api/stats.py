"""Real aggregated statistics API (strictly uses stored database data — zero fake figures)."""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_current_user
from app.database import get_db
from app.models import FilamentSpool, JobStatus, Printer, PrintJob, PrintRun, PrintRunStatus, User

router = APIRouter(prefix="/api/stats", tags=["Statistiken"])


def _resolve_range(period: str, date_from: date | None, date_to: date | None) -> tuple[datetime | None, datetime | None]:
    now = datetime.now(UTC)
    if period == "today":
        start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return start, now
    if period == "7d":
        return now - timedelta(days=7), now
    if period == "30d":
        return now - timedelta(days=30), now
    if period == "month":
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        return start, now
    if period == "year":
        start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        return start, now
    if period == "custom":
        s = datetime.combine(date_from, datetime.min.time(), tzinfo=UTC) if date_from else None
        e = datetime.combine(date_to, datetime.max.time(), tzinfo=UTC) if date_to else None
        return s, e
    return None, None  # "all"


def _in_range(dt: datetime | None, start: datetime | None, end: datetime | None) -> bool:
    if dt is None:
        return False
    aware = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    if start and aware < start:
        return False
    if end and aware > end:
        return False
    return True


@router.get("")
async def get_statistics(
    period: str = Query("30d", pattern=r"^(today|7d|30d|month|year|all|custom)$"),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    _user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    start, end = _resolve_range(period, date_from, date_to)

    all_jobs = (await db.execute(select(PrintJob))).scalars().all()
    all_runs = (await db.execute(select(PrintRun))).scalars().all()
    printers = {p.id: p for p in (await db.execute(select(Printer))).scalars().all()}
    users = {u.id: u.display_name for u in (await db.execute(select(User))).scalars().all()}
    spools = (await db.execute(select(FilamentSpool).where(FilamentSpool.is_archived.is_(False)))).scalars().all()

    jobs = [j for j in all_jobs if _in_range(j.created_at, start, end)]
    runs = [r for r in all_runs if _in_range(r.started_at, start, end)]

    successful_runs = [r for r in runs if r.status == PrintRunStatus.FINISHED]
    failed_runs = [r for r in runs if r.status == PrintRunStatus.FAILED]
    cancelled_runs = [r for r in runs if r.status == PrintRunStatus.CANCELLED]
    completed_jobs = [j for j in jobs if j.status in {JobStatus.FINISHED, JobStatus.PICKED_UP}]

    decided_count = len(successful_runs) + len(failed_runs)
    success_rate = round((len(successful_runs) / decided_count) * 100.0, 1) if decided_count > 0 else None

    total_duration_s = sum(int(r.duration_seconds or 0) for r in runs)
    avg_duration_s = round(total_duration_s / len(runs)) if runs else 0

    total_material_g = round(
        sum(float(j.actual_weight_g if j.actual_weight_g is not None else 0.0) for j in jobs), 1
    )
    if total_material_g == 0 and completed_jobs:
        total_material_g = round(sum(float(j.estimated_weight_g or 0.0) for j in completed_jobs), 1)
    total_cost_chf = round(
        sum(float(j.actual_cost_chf if j.actual_cost_chf is not None else (j.estimated_cost_chf or 0.0)) for j in completed_jobs),
        2,
    )

    # Per-printer stats
    by_printer: dict[int, dict[str, Any]] = {}
    for pid, p in printers.items():
        by_printer[pid] = {
            "printer_id": pid,
            "printer_name": p.name,
            "print_hours": 0.0,
            "successful": 0,
            "failed": 0,
            "total_runs": 0,
            "success_rate": None,
        }
    for r in runs:
        if r.printer_id not in by_printer:
            continue
        entry = by_printer[r.printer_id]
        entry["total_runs"] += 1
        entry["print_hours"] = round(entry["print_hours"] + (r.duration_seconds or 0) / 3600.0, 2)
        if r.status == PrintRunStatus.FINISHED:
            entry["successful"] += 1
        elif r.status == PrintRunStatus.FAILED:
            entry["failed"] += 1
    for entry in by_printer.values():
        d = entry["successful"] + entry["failed"]
        entry["success_rate"] = round((entry["successful"] / d) * 100.0, 1) if d > 0 else None

    # Per-material & color stats
    mat_counts: dict[str, dict[str, Any]] = defaultdict(lambda: {"material": "", "jobs": 0, "grams": 0.0, "successful": 0, "failed": 0})
    color_counts: dict[str, dict[str, Any]] = defaultdict(lambda: {"color": "", "hex": "#666666", "jobs": 0, "grams": 0.0})
    user_counts: dict[str, int] = defaultdict(int)
    monthly_grams: dict[str, float] = defaultdict(float)

    for j in jobs:
        user_counts[users.get(j.submitted_by_id, "Unbekannt")] += 1
        month_key = j.created_at.strftime("%Y-%m") if j.created_at else "Unbekannt"
        g_val = float(j.actual_weight_g if j.actual_weight_g is not None else (j.estimated_weight_g or 0.0))
        monthly_grams[month_key] = round(monthly_grams[month_key] + g_val, 1)

        seen_mats: set[str] = set()
        for a in j.filament_assignments_json or []:
            mat = a.get("material") or "Unbekannt"
            col = a.get("color_name") or "Unbekannt"
            hex_c = a.get("color_hex") or "#666666"
            grams = float(a.get("total_grams") or 0.0)
            mc = mat_counts[mat]
            mc["material"] = mat
            mc["grams"] = round(mc["grams"] + grams, 1)
            if mat not in seen_mats:
                mc["jobs"] += 1
                seen_mats.add(mat)
                if j.status in {JobStatus.FINISHED, JobStatus.PICKED_UP}:
                    mc["successful"] += 1
                elif j.status == JobStatus.FAILED:
                    mc["failed"] += 1

            cc = color_counts[f"{col}|{hex_c}"]
            cc["color"] = col
            cc["hex"] = hex_c
            cc["jobs"] += 1
            cc["grams"] = round(cc["grams"] + grams, 1)

    materials_out = []
    for m in sorted(mat_counts.values(), key=lambda x: x["grams"], reverse=True):
        d = m["successful"] + m["failed"]
        m["success_rate"] = round((m["successful"] / d) * 100.0, 1) if d > 0 else None
        materials_out.append(m)

    # Current filament stock value
    stock_total_g = round(sum(max(0.0, float(s.remaining_weight_g)) for s in spools), 1)
    stock_value_chf = round(
        sum(max(0.0, float(s.remaining_weight_g)) * (float(s.price_per_kg_chf) / 1000.0) for s in spools), 2
    )

    return {
        "period": period,
        "summary": {
            "total_jobs": len(jobs),
            "completed_jobs": len(completed_jobs),
            "successful_prints": len(successful_runs),
            "failed_prints": len(failed_runs),
            "cancelled_prints": len(cancelled_runs),
            "success_rate": success_rate,
            "total_duration_seconds": total_duration_s,
            "average_duration_seconds": avg_duration_s,
            "total_material_g": total_material_g,
            "total_material_kg": round(total_material_g / 1000.0, 3),
            "total_cost_chf": total_cost_chf,
            "current_stock_g": stock_total_g,
            "current_stock_kg": round(stock_total_g / 1000.0, 3),
            "current_stock_value_chf": stock_value_chf,
            "active_spools_count": len(spools),
        },
        "by_printer": list(by_printer.values()),
        "by_material": materials_out,
        "top_colors": sorted(color_counts.values(), key=lambda x: x["grams"], reverse=True)[:10],
        "by_user": sorted(
            [{"user": k, "jobs": v} for k, v in user_counts.items()],
            key=lambda x: x["jobs"],
            reverse=True,
        ),
        "monthly_consumption": [
            {"month": k, "grams": v} for k, v in sorted(monthly_grams.items())
        ],
    }
