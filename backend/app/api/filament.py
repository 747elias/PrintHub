"""Filament-Hub API: spools, availability, materials, manufacturers, and transaction ledger."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.deps import get_current_user, require_admin
from app.database import get_db
from app.models import (
    FilamentManufacturer,
    FilamentMaterial,
    FilamentSpool,
    FilamentTransaction,
    FilamentTxType,
    Printer,
    PrintJob,
    User,
)
from app.schemas import (
    FilamentAdjustRequest,
    FilamentCreateRequest,
    FilamentUpdateRequest,
    ManufacturerCreateRequest,
    MaterialCreateRequest,
)
from app.services.audit_svc import log_event
from app.services.filament_svc import (
    compute_spool_availability,
    generate_next_spool_code,
    record_filament_transaction,
)
from app.services.makerworld import validate_external_image_url

router = APIRouter(prefix="/api/filament", tags=["Filament"])


def serialize_spool(spool: FilamentSpool, printer_name: str | None = None) -> dict[str, Any]:
    avail = compute_spool_availability(spool)
    return {
        "id": spool.id,
        "spool_code": spool.spool_code,
        "manufacturer": spool.manufacturer,
        "product_series": spool.product_series,
        "material_type": spool.material_type,
        "color_name": spool.color_name,
        "color_hex": spool.color_hex,
        "image_path": spool.image_path,
        "image_url": spool.image_url,
        "price_per_kg_chf": round(float(spool.price_per_kg_chf), 2),
        "price_per_g_chf": avail["price_per_g_chf"],
        "initial_weight_g": round(float(spool.initial_weight_g), 1),
        "remaining_weight_g": avail["physical_g"],
        "reserved_weight_g": avail["reserved_g"],
        "free_weight_g": avail["free_g"],
        "fill_percent": avail["fill_percent"],
        "warn_threshold_g": round(float(spool.warn_threshold_g), 1),
        "availability_status": avail["availability_status"],
        "storage_location": spool.storage_location,
        "printer_id": spool.printer_id,
        "printer_name": printer_name,
        "ams_unit": spool.ams_unit,
        "ams_slot": spool.ams_slot,
        "rfid_tag": spool.rfid_tag,
        "purchase_date": spool.purchase_date.isoformat() if spool.purchase_date else None,
        "notes": spool.notes,
        "is_empty": spool.is_empty,
        "is_archived": spool.is_archived,
        "is_default": spool.is_default,
        "created_at": spool.created_at.isoformat() if spool.created_at else None,
        "updated_at": spool.updated_at.isoformat() if spool.updated_at else None,
    }


@router.get("/materials")
async def list_materials(_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(FilamentMaterial).order_by(FilamentMaterial.name))).scalars().all()
    return [
        {
            "id": r.id,
            "name": r.name,
            "default_warn_threshold_g": r.default_warn_threshold_g,
            "requires_enclosure": r.requires_enclosure,
            "risk_modifier": r.risk_modifier,
            "is_active": r.is_active,
        }
        for r in rows
    ]


@router.post("/materials", status_code=201)
async def create_material(
    payload: MaterialCreateRequest,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    existing = (await db.execute(select(FilamentMaterial).where(FilamentMaterial.name == payload.name.strip()))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Material existiert bereits.")
    mat = FilamentMaterial(
        name=payload.name.strip(),
        default_warn_threshold_g=payload.default_warn_threshold_g,
        requires_enclosure=payload.requires_enclosure,
        risk_modifier=payload.risk_modifier,
    )
    db.add(mat)
    await db.commit()
    await db.refresh(mat)
    return {"id": mat.id, "name": mat.name, "default_warn_threshold_g": mat.default_warn_threshold_g, "requires_enclosure": mat.requires_enclosure, "risk_modifier": mat.risk_modifier}


@router.delete("/materials/{material_id}")
async def delete_material(material_id: int, _admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    mat = await db.get(FilamentMaterial, material_id)
    if not mat:
        raise HTTPException(status_code=404, detail="Material nicht gefunden.")
    await db.delete(mat)
    await db.commit()
    return {"ok": True}


@router.get("/manufacturers")
async def list_manufacturers(_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(FilamentManufacturer).order_by(FilamentManufacturer.name))).scalars().all()
    return [{"id": r.id, "name": r.name, "website": r.website, "is_active": r.is_active} for r in rows]


@router.post("/manufacturers", status_code=201)
async def create_manufacturer(
    payload: ManufacturerCreateRequest,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    existing = (await db.execute(select(FilamentManufacturer).where(FilamentManufacturer.name == payload.name.strip()))).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Hersteller existiert bereits.")
    m = FilamentManufacturer(name=payload.name.strip(), website=payload.website)
    db.add(m)
    await db.commit()
    await db.refresh(m)
    return {"id": m.id, "name": m.name, "website": m.website}


@router.delete("/manufacturers/{manufacturer_id}")
async def delete_manufacturer(manufacturer_id: int, _admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    m = await db.get(FilamentManufacturer, manufacturer_id)
    if not m:
        raise HTTPException(status_code=404, detail="Hersteller nicht gefunden.")
    await db.delete(m)
    await db.commit()
    return {"ok": True}


@router.get("")
async def list_spools(
    include_archived: bool = Query(False),
    material: str | None = Query(None),
    manufacturer: str | None = Query(None),
    color: str | None = Query(None),
    availability: str | None = Query(None),
    search: str | None = Query(None),
    _user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    q = select(FilamentSpool).order_by(desc(FilamentSpool.is_default), FilamentSpool.material_type, FilamentSpool.color_name)
    if not include_archived:
        q = q.where(FilamentSpool.is_archived.is_(False))
    spools = (await db.execute(q)).scalars().all()
    printers = {p.id: p.name for p in (await db.execute(select(Printer))).scalars().all()}

    results = []
    for s in spools:
        item = serialize_spool(s, printers.get(s.printer_id) if s.printer_id else None)
        if material and material.lower() not in s.material_type.lower():
            continue
        if manufacturer and manufacturer.lower() not in s.manufacturer.lower():
            continue
        if color and color.lower() not in s.color_name.lower():
            continue
        if availability and item["availability_status"] != availability:
            continue
        if search:
            hay = f"{s.spool_code} {s.manufacturer} {s.product_series} {s.material_type} {s.color_name} {s.storage_location or ''}".lower()
            if search.lower() not in hay:
                continue
        results.append(item)
    return results


@router.get("/transactions")
async def list_all_transactions(
    spool_id: int | None = Query(None),
    limit: int = Query(100, ge=1, le=500),
    _user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    q = select(FilamentTransaction).order_by(desc(FilamentTransaction.created_at)).limit(limit)
    if spool_id is not None:
        q = q.where(FilamentTransaction.spool_id == spool_id)
    txs = (await db.execute(q)).scalars().all()

    spool_map = {s.id: s for s in (await db.execute(select(FilamentSpool))).scalars().all()}
    job_map = {j.id: j.job_number for j in (await db.execute(select(PrintJob))).scalars().all()}
    user_map = {u.id: u.display_name for u in (await db.execute(select(User))).scalars().all()}

    out = []
    for t in txs:
        sp = spool_map.get(t.spool_id)
        out.append(
            {
                "id": t.id,
                "spool_id": t.spool_id,
                "spool_code": sp.spool_code if sp else f"#{t.spool_id}",
                "spool_name": f"{sp.manufacturer} {sp.product_series} {sp.color_name}" if sp else "Entfernte Spule",
                "color_hex": sp.color_hex if sp else "#666666",
                "job_id": t.job_id,
                "job_number": job_map.get(t.job_id) if t.job_id else None,
                "print_run_id": t.print_run_id,
                "user_name": user_map.get(t.user_id) if t.user_id else "System",
                "tx_type": t.tx_type.value,
                "previous_weight_g": t.previous_weight_g,
                "delta_weight_g": t.delta_weight_g,
                "new_weight_g": t.new_weight_g,
                "reason": t.reason,
                "data_source": t.data_source,
                "is_automatic": t.is_automatic,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
        )
    return out


@router.get("/{spool_id}")
async def get_spool(spool_id: int, _user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    spool = await db.get(FilamentSpool, spool_id)
    if not spool:
        raise HTTPException(status_code=404, detail="Filamentspule nicht gefunden.")
    printer = await db.get(Printer, spool.printer_id) if spool.printer_id else None
    return serialize_spool(spool, printer.name if printer else None)


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_spool(
    payload: FilamentCreateRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    if payload.image_url and not validate_external_image_url(payload.image_url):
        raise HTTPException(status_code=400, detail="Ungültige oder unsichere Bild-URL (nur öffentliche HTTPS-URLs erlaubt).")

    if payload.is_default:
        defaults = (await db.execute(select(FilamentSpool).where(FilamentSpool.is_default.is_(True)))).scalars().all()
        for d in defaults:
            d.is_default = False

    spool_code = await generate_next_spool_code(db)
    spool = FilamentSpool(
        spool_code=spool_code,
        manufacturer=payload.manufacturer.strip(),
        product_series=payload.product_series.strip(),
        material_type=payload.material_type.strip(),
        color_name=payload.color_name.strip(),
        color_hex=payload.color_hex.upper(),
        image_url=payload.image_url.strip() if payload.image_url else None,
        price_per_kg_chf=round(payload.price_per_kg_chf, 2),
        initial_weight_g=round(payload.initial_weight_g, 1),
        remaining_weight_g=round(payload.remaining_weight_g, 1),
        warn_threshold_g=round(payload.warn_threshold_g, 1),
        storage_location=payload.storage_location,
        printer_id=payload.printer_id,
        ams_unit=payload.ams_unit,
        ams_slot=payload.ams_slot,
        rfid_tag=payload.rfid_tag,
        purchase_date=payload.purchase_date,
        notes=payload.notes,
        is_empty=payload.remaining_weight_g <= 0.1,
        is_default=payload.is_default,
    )
    db.add(spool)
    await db.flush()

    db.add(
        FilamentTransaction(
            spool_id=spool.id,
            user_id=admin.id,
            tx_type=FilamentTxType.INITIAL,
            previous_weight_g=0.0,
            delta_weight_g=spool.remaining_weight_g,
            new_weight_g=spool.remaining_weight_g,
            reason="Anfangsbestand bei Spulenerfassung",
            data_source="manual",
            is_automatic=False,
        )
    )
    await log_event(
        db,
        "filament",
        f"Filamentspule {spool.spool_code} ({spool.manufacturer} {spool.material_type} {spool.color_name}) erfasst.",
        user_id=admin.id,
    )
    await db.commit()
    await db.refresh(spool)
    printer = await db.get(Printer, spool.printer_id) if spool.printer_id else None
    return serialize_spool(spool, printer.name if printer else None)


@router.patch("/{spool_id}")
async def update_spool(
    spool_id: int,
    payload: FilamentUpdateRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    spool = await db.get(FilamentSpool, spool_id)
    if not spool:
        raise HTTPException(status_code=404, detail="Filamentspule nicht gefunden.")

    if payload.image_url is not None and payload.image_url != "" and not validate_external_image_url(payload.image_url):
        raise HTTPException(status_code=400, detail="Ungültige oder unsichere Bild-URL.")

    if payload.is_default is True:
        defaults = (await db.execute(select(FilamentSpool).where(FilamentSpool.is_default.is_(True)))).scalars().all()
        for d in defaults:
            d.is_default = False

    data = payload.model_dump(exclude_unset=True)
    for k, v in data.items():
        if k == "color_hex" and isinstance(v, str):
            v = v.upper()
        setattr(spool, k, v)
    if data.get("is_empty") is True:
        spool.remaining_weight_g = 0.0

    await log_event(db, "filament", f"Filamentspule {spool.spool_code} aktualisiert.", user_id=admin.id)
    await db.commit()
    await db.refresh(spool)
    printer = await db.get(Printer, spool.printer_id) if spool.printer_id else None
    return serialize_spool(spool, printer.name if printer else None)


@router.post("/{spool_id}/duplicate", status_code=201)
async def duplicate_spool(
    spool_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    src = await db.get(FilamentSpool, spool_id)
    if not src:
        raise HTTPException(status_code=404, detail="Filamentspule nicht gefunden.")
    new_code = await generate_next_spool_code(db)
    copy_spool = FilamentSpool(
        spool_code=new_code,
        manufacturer=src.manufacturer,
        product_series=src.product_series,
        material_type=src.material_type,
        color_name=src.color_name,
        color_hex=src.color_hex,
        image_path=src.image_path,
        image_url=src.image_url,
        price_per_kg_chf=src.price_per_kg_chf,
        initial_weight_g=src.initial_weight_g,
        remaining_weight_g=src.initial_weight_g,
        warn_threshold_g=src.warn_threshold_g,
        storage_location=src.storage_location,
        notes=src.notes,
        is_empty=False,
        is_archived=False,
        is_default=False,
    )
    db.add(copy_spool)
    await db.flush()
    db.add(
        FilamentTransaction(
            spool_id=copy_spool.id,
            user_id=admin.id,
            tx_type=FilamentTxType.INITIAL,
            previous_weight_g=0.0,
            delta_weight_g=copy_spool.remaining_weight_g,
            new_weight_g=copy_spool.remaining_weight_g,
            reason=f"Dupliziert von {src.spool_code}",
            data_source="manual",
            is_automatic=False,
        )
    )
    await db.commit()
    await db.refresh(copy_spool)
    return serialize_spool(copy_spool)


@router.post("/{spool_id}/adjust")
async def adjust_spool_weight(
    spool_id: int,
    payload: FilamentAdjustRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    spool = await db.get(FilamentSpool, spool_id)
    if not spool:
        raise HTTPException(status_code=404, detail="Filamentspule nicht gefunden.")
    delta = round(payload.new_remaining_weight_g - spool.remaining_weight_g, 1)
    if abs(delta) < 0.05:
        return serialize_spool(spool)
    tx_type = FilamentTxType.RESTOCK if delta > 0 else FilamentTxType.CORRECTION
    await record_filament_transaction(
        db,
        spool.id,
        delta,
        tx_type,
        reason=payload.reason,
        data_source="manual",
        is_automatic=False,
        user_id=admin.id,
    )
    await log_event(
        db,
        "filament",
        f"Bestand von {spool.spool_code} korrigiert ({delta:+.1f} g, Grund: {payload.reason}).",
        user_id=admin.id,
    )
    await db.commit()
    await db.refresh(spool)
    printer = await db.get(Printer, spool.printer_id) if spool.printer_id else None
    return serialize_spool(spool, printer.name if printer else None)


@router.post("/{spool_id}/image")
async def upload_spool_image(
    spool_id: int,
    file: UploadFile = File(...),
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    spool = await db.get(FilamentSpool, spool_id)
    if not spool:
        raise HTTPException(status_code=404, detail="Filamentspule nicht gefunden.")
    settings = get_settings()
    if file.content_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise HTTPException(status_code=400, detail="Nur PNG, JPEG oder WebP Bilder sind erlaubt.")
    content = await file.read(settings.max_image_upload_bytes + 1)
    if len(content) > settings.max_image_upload_bytes:
        raise HTTPException(status_code=400, detail="Bilddatei überschreitet 10 MB.")
    ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}[file.content_type]
    folder = settings.uploads_dir / "filaments"
    folder.mkdir(parents=True, exist_ok=True)
    filename = f"spool_{spool.id}{ext}"
    (folder / filename).write_bytes(content)
    try:
        from PIL import Image
        with Image.open(folder / filename) as img:
            img.verify()
    except Exception as exc:
        Path(folder / filename).unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Ungültige Bilddatei.") from exc
    spool.image_path = f"/api/uploads/filaments/{filename}"
    await db.commit()
    return {"image_path": spool.image_path}
