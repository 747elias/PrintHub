"""Filament inventory, availability, reservation, and idempotent transaction ledger service."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    FilamentReservation,
    FilamentSpool,
    FilamentTransaction,
    FilamentTxType,
)


def compute_spool_availability(spool: FilamentSpool) -> dict[str, Any]:
    physical = max(0.0, round(float(spool.remaining_weight_g), 1))
    reserved = max(0.0, round(float(spool.reserved_weight_g), 1))
    free = max(0.0, round(physical - reserved, 1))
    price_per_g = round(float(spool.price_per_kg_chf) / 1000.0, 4)

    if spool.is_empty or physical <= 0.1:
        status = "leer"
    elif free <= 0.1 and reserved > 0:
        status = "reserviert"
    elif free <= spool.warn_threshold_g:
        status = "niedriger_bestand"
    else:
        status = "verfuegbar"

    fill_pct = 0.0
    if spool.initial_weight_g and spool.initial_weight_g > 0:
        fill_pct = min(100.0, max(0.0, round((physical / spool.initial_weight_g) * 100.0, 1)))

    return {
        "physical_g": physical,
        "reserved_g": reserved,
        "free_g": free,
        "fill_percent": fill_pct,
        "price_per_g_chf": price_per_g,
        "availability_status": status,
    }


async def generate_next_spool_code(db: AsyncSession) -> str:
    result = await db.execute(select(func.max(FilamentSpool.id)))
    max_id = result.scalar() or 0
    return f"SP-{max_id + 1:04d}"


async def recalc_spool_reserved(db: AsyncSession, spool_id: int) -> float:
    result = await db.execute(
        select(func.coalesce(func.sum(FilamentReservation.reserved_grams), 0.0)).where(
            FilamentReservation.spool_id == spool_id,
            FilamentReservation.is_active.is_(True),
        )
    )
    total_reserved = round(float(result.scalar() or 0.0), 1)
    spool = await db.get(FilamentSpool, spool_id)
    if spool:
        spool.reserved_weight_g = total_reserved
    return total_reserved


async def check_spool_sufficient(
    db: AsyncSession,
    spool_id: int,
    required_grams: float,
    *,
    exclude_job_id: int | None = None,
) -> dict[str, Any]:
    spool = await db.get(FilamentSpool, spool_id)
    if not spool:
        return {
            "spool_id": spool_id,
            "found": False,
            "sufficient": False,
            "available_g": 0.0,
            "required_g": round(required_grams, 1),
            "missing_g": round(required_grams, 1),
            "message": "Ausgewählte Filamentspule wurde nicht gefunden.",
            "alternatives": [],
        }

    # Subtract other jobs' active reservations
    res_query = select(func.coalesce(func.sum(FilamentReservation.reserved_grams), 0.0)).where(
        FilamentReservation.spool_id == spool_id,
        FilamentReservation.is_active.is_(True),
    )
    if exclude_job_id is not None:
        res_query = res_query.where(FilamentReservation.job_id != exclude_job_id)
    other_reserved = float((await db.execute(res_query)).scalar() or 0.0)
    free_g = max(0.0, round(spool.remaining_weight_g - other_reserved, 1))
    req_g = max(0.0, round(required_grams, 1))
    missing_g = max(0.0, round(req_g - free_g, 1))
    sufficient = free_g >= req_g and not spool.is_empty

    alternatives: list[dict[str, Any]] = []
    if not sufficient:
        alt_q = select(FilamentSpool).where(
            FilamentSpool.id != spool.id,
            FilamentSpool.is_archived.is_(False),
            FilamentSpool.is_empty.is_(False),
            func.lower(FilamentSpool.material_type) == spool.material_type.lower(),
        )
        alt_spools = (await db.execute(alt_q)).scalars().all()
        for alt in alt_spools:
            alt_free = max(0.0, round(alt.remaining_weight_g - alt.reserved_weight_g, 1))
            if alt_free >= req_g:
                alternatives.append(
                    {
                        "id": alt.id,
                        "spool_code": alt.spool_code,
                        "manufacturer": alt.manufacturer,
                        "product_series": alt.product_series,
                        "material_type": alt.material_type,
                        "color_name": alt.color_name,
                        "color_hex": alt.color_hex,
                        "free_g": alt_free,
                        "price_per_kg_chf": alt.price_per_kg_chf,
                    }
                )

    return {
        "spool_id": spool.id,
        "spool_code": spool.spool_code,
        "name": f"{spool.manufacturer} {spool.product_series} {spool.color_name}",
        "found": True,
        "sufficient": sufficient,
        "physical_g": round(spool.remaining_weight_g, 1),
        "reserved_g": round(other_reserved, 1),
        "available_g": free_g,
        "required_g": req_g,
        "missing_g": missing_g,
        "message": None if sufficient else "Nicht genügend Filament vorhanden.",
        "alternatives": alternatives[:5],
    }


async def reserve_filament_for_job(
    db: AsyncSession,
    job_id: int,
    assignments: list[dict[str, Any]],
    *,
    allow_override: bool = False,
) -> tuple[bool, list[str]]:
    """Create or update active filament reservations for a scheduled job."""
    warnings: list[str] = []
    # Aggregate required grams per spool
    per_spool: dict[int, float] = {}
    for item in assignments or []:
        sid = item.get("spool_id")
        grams = float(item.get("total_grams") or 0.0)
        if sid and grams > 0:
            per_spool[int(sid)] = per_spool.get(int(sid), 0.0) + grams

    for sid, grams in per_spool.items():
        check = await check_spool_sufficient(db, sid, grams, exclude_job_id=job_id)
        if not check["sufficient"]:
            msg = (
                f"{check.get('name', f'Spule {sid}')}: Verfügbar {check['available_g']:.1f} g, "
                f"Benötigt {check['required_g']:.1f} g, Fehlend {check['missing_g']:.1f} g."
            )
            if not allow_override:
                return False, [msg]
            warnings.append(msg)

    # Release old reservations not in new set
    existing_res = (
        await db.execute(select(FilamentReservation).where(FilamentReservation.job_id == job_id))
    ).scalars().all()
    existing_by_spool = {r.spool_id: r for r in existing_res}
    affected_spools = set(existing_by_spool.keys()) | set(per_spool.keys())

    now = datetime.now(UTC)
    for sid, r in existing_by_spool.items():
        if sid not in per_spool:
            r.is_active = False
            r.released_at = now

    for sid, grams in per_spool.items():
        if sid in existing_by_spool:
            r = existing_by_spool[sid]
            r.reserved_grams = round(grams, 1)
            r.is_active = True
            r.released_at = None
        else:
            db.add(
                FilamentReservation(
                    job_id=job_id,
                    spool_id=sid,
                    reserved_grams=round(grams, 1),
                    is_active=True,
                )
            )

    await db.flush()
    for sid in affected_spools:
        await recalc_spool_reserved(db, sid)

    return True, warnings


async def release_reservations_for_job(db: AsyncSession, job_id: int) -> None:
    existing_res = (
        await db.execute(
            select(FilamentReservation).where(
                FilamentReservation.job_id == job_id,
                FilamentReservation.is_active.is_(True),
            )
        )
    ).scalars().all()
    if not existing_res:
        return
    now = datetime.now(UTC)
    affected: set[int] = set()
    for r in existing_res:
        r.is_active = False
        r.released_at = now
        affected.add(r.spool_id)
    await db.flush()
    for sid in affected:
        await recalc_spool_reserved(db, sid)


async def record_filament_transaction(
    db: AsyncSession,
    spool_id: int,
    delta_weight_g: float,
    tx_type: FilamentTxType,
    reason: str,
    *,
    data_source: str = "manual",
    is_automatic: bool = False,
    job_id: int | None = None,
    print_run_id: int | None = None,
    user_id: int | None = None,
    idempotency_key: str | None = None,
) -> FilamentTransaction | None:
    """Atomically apply a filament stock delta with idempotency guard against double deduction."""
    if idempotency_key:
        existing = (
            await db.execute(
                select(FilamentTransaction).where(FilamentTransaction.idempotency_key == idempotency_key)
            )
        ).scalar_one_or_none()
        if existing is not None:
            return None  # Already processed — prevent duplicate deduction!

    spool = await db.get(FilamentSpool, spool_id)
    if not spool:
        return None

    previous_g = round(float(spool.remaining_weight_g), 1)
    delta_g = round(float(delta_weight_g), 1)
    new_g = max(0.0, round(previous_g + delta_g, 1))
    effective_delta = round(new_g - previous_g, 1)

    spool.remaining_weight_g = new_g
    spool.is_empty = new_g <= 0.1

    tx = FilamentTransaction(
        spool_id=spool_id,
        job_id=job_id,
        print_run_id=print_run_id,
        user_id=user_id,
        tx_type=tx_type,
        previous_weight_g=previous_g,
        delta_weight_g=effective_delta,
        new_weight_g=new_g,
        reason=reason,
        data_source=data_source,
        is_automatic=is_automatic,
        idempotency_key=idempotency_key,
    )
    db.add(tx)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        return None
    return tx
