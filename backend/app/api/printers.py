"""Printer management, telemetry, diagnostics, and camera proxy routes."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Response, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.deps import get_current_user, require_admin
from app.core.security import decrypt_secret, encrypt_secret, hash_token, mask_secret
from app.database import get_db
from app.models import Printer, PrintJob, PrintRun, PrintRunStatus, User, UserRole
from app.schemas import PrinterCreateRequest, PrinterTestRequest, PrinterUpdateRequest
from app.services.audit_svc import log_event
from app.services.bambu_mqtt import (
    PRINTER_MODELS,
    mqtt_manager,
    resolve_camera_protocol,
    test_mqtt_connection_sync,
)
from app.services.camera_proxy import camera_proxy, test_camera_socket_sync

router = APIRouter(prefix="/api/printers", tags=["Drucker"])


def serialize_printer(printer: Printer, *, is_admin: bool, active_job_info: dict[str, Any] | None = None) -> dict[str, Any]:
    cam_proto, cam_port = resolve_camera_protocol(printer.model_code, printer.camera_protocol)
    cam_status = camera_proxy.get_camera_status(printer.id)
    mqtt_status = mqtt_manager.get_status(printer.id)

    data: dict[str, Any] = {
        "id": printer.id,
        "name": printer.name,
        "model": printer.model,
        "model_code": printer.model_code,
        "camera_enabled": printer.camera_enabled,
        "camera_protocol": cam_proto,
        "camera_status": cam_status,
        "camera_stream_url": f"/api/printers/{printer.id}/camera/stream" if printer.camera_enabled and cam_proto != "none" else None,
        "camera_snapshot_url": f"/api/printers/{printer.id}/camera/snapshot" if printer.camera_enabled and cam_proto != "none" else None,
        "has_ams": printer.has_ams,
        "ams_type": printer.ams_type,
        "ams_slots_count": printer.ams_slots_count,
        "image_path": printer.image_path,
        "is_enabled": printer.is_enabled,
        "is_online": printer.is_online,
        "state": printer.state.value,
        "telemetry": printer.telemetry_json or {},
        "last_seen_at": printer.last_seen_at.isoformat() if printer.last_seen_at else None,
        "last_error": printer.last_error,
        "active_job": active_job_info,
        "sort_order": printer.sort_order,
        "notes": printer.notes,
        "mqtt_connected": mqtt_status["connected"],
    }

    # NEVER expose IP, serial number, or access codes to normal users!
    if is_admin:
        data["ip_address"] = printer.ip_address
        data["mqtt_port"] = printer.mqtt_port
        data["tls_verify"] = printer.tls_verify
        data["has_tls_cert"] = bool(printer.tls_cert_pem)
        data["serial_number_masked"] = printer.serial_number_masked or ""
        data["has_access_code"] = bool(printer.access_code_enc)
        data["camera_port"] = printer.camera_port or cam_port
        data["has_custom_camera_url"] = bool(printer.camera_custom_url_enc)
        data["camera_protocol_configured"] = printer.camera_protocol.value

    return data


async def _get_active_job_map(db: AsyncSession) -> dict[int, dict[str, Any]]:
    runs = (
        await db.execute(
            select(PrintRun).where(
                PrintRun.status.in_([PrintRunStatus.PREPARING, PrintRunStatus.PRINTING, PrintRunStatus.PAUSED])
            )
        )
    ).scalars().all()
    mapping: dict[int, dict[str, Any]] = {}
    for run in runs:
        if run.job_id:
            job = await db.get(PrintJob, run.job_id)
            if job:
                submitter = await db.get(User, job.submitted_by_id)
                mapping[run.printer_id] = {
                    "job_id": job.id,
                    "job_number": job.job_number,
                    "model_name": job.model_name,
                    "model_image_url": job.model_image_url,
                    "submitted_by_name": submitter.display_name if submitter else "Unbekannt",
                    "run_id": run.id,
                    "is_external": False,
                }
        else:
            mapping[run.printer_id] = {
                "job_id": None,
                "job_number": None,
                "model_name": run.subtask_name or run.gcode_file or "Externer Druck",
                "model_image_url": None,
                "submitted_by_name": None,
                "run_id": run.id,
                "is_external": True,
            }
    return mapping


@router.get("/models")
async def list_printer_models(_user: User = Depends(get_current_user)):
    return PRINTER_MODELS


@router.get("")
async def list_printers(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    is_admin = user.role == UserRole.ADMIN
    printers = (await db.execute(select(Printer).order_by(Printer.sort_order, Printer.id))).scalars().all()
    active_map = await _get_active_job_map(db)
    return [serialize_printer(p, is_admin=is_admin, active_job_info=active_map.get(p.id)) for p in printers]


@router.get("/{printer_id}")
async def get_printer(
    printer_id: int,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    printer = await db.get(Printer, printer_id)
    if not printer:
        raise HTTPException(status_code=404, detail="Drucker nicht gefunden.")
    active_map = await _get_active_job_map(db)
    return serialize_printer(printer, is_admin=user.role == UserRole.ADMIN, active_job_info=active_map.get(printer.id))


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_printer(
    payload: PrinterCreateRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    printer = Printer(
        name=payload.name.strip(),
        model=payload.model.strip(),
        model_code=payload.model_code.strip().lower(),
        ip_address=payload.ip_address.strip(),
        serial_number_enc=encrypt_secret(payload.serial_number.strip()),
        serial_number_masked=mask_secret(payload.serial_number.strip(), visible_end=4),
        serial_hash=hash_token(payload.serial_number.strip()),
        access_code_enc=encrypt_secret(payload.access_code.strip()),
        mqtt_port=payload.mqtt_port,
        tls_verify=payload.tls_verify,
        tls_cert_pem=payload.tls_cert_pem,
        camera_enabled=payload.camera_enabled,
        camera_protocol=payload.camera_protocol,
        camera_port=payload.camera_port,
        camera_custom_url_enc=encrypt_secret(payload.camera_custom_url.strip()) if payload.camera_custom_url else None,
        has_ams=payload.has_ams,
        ams_type=payload.ams_type,
        ams_slots_count=payload.ams_slots_count,
        is_enabled=payload.is_enabled,
        notes=payload.notes,
    )
    db.add(printer)
    await db.flush()
    await log_event(db, "printer", f"Drucker '{printer.name}' ({printer.model}) wurde hinzugefügt.", user_id=admin.id)
    await db.commit()
    await db.refresh(printer)

    if not get_settings().disable_mqtt_workers and printer.is_enabled:
        mqtt_manager.start_printer(printer)

    return serialize_printer(printer, is_admin=True)


@router.patch("/{printer_id}")
async def update_printer(
    printer_id: int,
    payload: PrinterUpdateRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    printer = await db.get(Printer, printer_id)
    if not printer:
        raise HTTPException(status_code=404, detail="Drucker nicht gefunden.")

    simple_fields = [
        "name", "model", "model_code", "ip_address", "mqtt_port", "tls_verify",
        "tls_cert_pem", "camera_enabled", "camera_protocol", "camera_port",
        "has_ams", "ams_type", "ams_slots_count", "is_enabled", "sort_order", "notes",
    ]
    for f in simple_fields:
        val = getattr(payload, f)
        if val is not None:
            setattr(printer, f, val.strip() if isinstance(val, str) and f in {"name", "model", "ip_address"} else val)

    if payload.serial_number:
        s = payload.serial_number.strip()
        printer.serial_number_enc = encrypt_secret(s)
        printer.serial_number_masked = mask_secret(s, visible_end=4)
        printer.serial_hash = hash_token(s)
    if payload.access_code:
        printer.access_code_enc = encrypt_secret(payload.access_code.strip())
    if payload.camera_custom_url is not None:
        printer.camera_custom_url_enc = (
            encrypt_secret(payload.camera_custom_url.strip()) if payload.camera_custom_url.strip() else None
        )

    await log_event(db, "printer", f"Drucker '{printer.name}' wurde aktualisiert.", user_id=admin.id)
    await db.commit()
    await db.refresh(printer)

    camera_proxy.stop_printer(printer.id)
    if not get_settings().disable_mqtt_workers:
        if printer.is_enabled:
            mqtt_manager.start_printer(printer)
        else:
            mqtt_manager.stop_printer(printer.id)

    return serialize_printer(printer, is_admin=True)


@router.delete("/{printer_id}")
async def delete_printer(
    printer_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    printer = await db.get(Printer, printer_id)
    if not printer:
        raise HTTPException(status_code=404, detail="Drucker nicht gefunden.")
    name = printer.name
    mqtt_manager.stop_printer(printer.id)
    camera_proxy.stop_printer(printer.id)
    await db.delete(printer)
    await log_event(db, "printer", f"Drucker '{name}' wurde entfernt.", user_id=admin.id)
    await db.commit()
    return {"ok": True}


@router.post("/test-connection")
async def test_connection_preview(
    payload: PrinterTestRequest,
    _admin: User = Depends(require_admin),
):
    mqtt_res, cam_res = await asyncio.gather(
        asyncio.to_thread(
            test_mqtt_connection_sync,
            payload.ip_address.strip(),
            payload.mqtt_port,
            payload.serial_number.strip(),
            payload.access_code.strip(),
            payload.tls_verify,
            payload.tls_cert_pem,
        ),
        asyncio.to_thread(
            test_camera_socket_sync,
            payload.ip_address.strip(),
            payload.model_code,
            payload.camera_protocol,
            payload.camera_port,
        ),
    )
    return {"mqtt": mqtt_res, "camera": cam_res}


@router.post("/{printer_id}/test")
async def test_existing_printer(
    printer_id: int,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    printer = await db.get(Printer, printer_id)
    if not printer:
        raise HTTPException(status_code=404, detail="Drucker nicht gefunden.")
    serial = decrypt_secret(printer.serial_number_enc) or ""
    access_code = decrypt_secret(printer.access_code_enc) or ""
    mqtt_res, cam_res = await asyncio.gather(
        asyncio.to_thread(
            test_mqtt_connection_sync,
            printer.ip_address,
            printer.mqtt_port,
            serial,
            access_code,
            printer.tls_verify,
            printer.tls_cert_pem,
        ),
        asyncio.to_thread(
            test_camera_socket_sync,
            printer.ip_address,
            printer.model_code,
            printer.camera_protocol,
            printer.camera_port,
        ),
    )
    return {"mqtt": mqtt_res, "camera": cam_res}


@router.post("/{printer_id}/image")
async def upload_printer_image(
    printer_id: int,
    file: UploadFile = File(...),
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    printer = await db.get(Printer, printer_id)
    if not printer:
        raise HTTPException(status_code=404, detail="Drucker nicht gefunden.")
    settings = get_settings()
    if file.content_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise HTTPException(status_code=400, detail="Nur PNG, JPEG oder WebP Bilder sind erlaubt.")
    content = await file.read(settings.max_image_upload_bytes + 1)
    if len(content) > settings.max_image_upload_bytes:
        raise HTTPException(status_code=400, detail="Bilddatei ist grösser als 10 MB.")
    ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}[file.content_type]
    folder = settings.uploads_dir / "printers"
    folder.mkdir(parents=True, exist_ok=True)
    filename = f"printer_{printer.id}{ext}"
    (folder / filename).write_bytes(content)
    try:
        from PIL import Image
        with Image.open(folder / filename) as img:
            img.verify()
    except Exception as exc:
        Path(folder / filename).unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Ungültige Bilddatei.") from exc
    printer.image_path = f"/api/uploads/printers/{filename}"
    await db.commit()
    return {"image_path": printer.image_path}


@router.get("/{printer_id}/camera/stream")
async def printer_camera_stream(
    printer_id: int,
    _user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Proxied MJPEG camera stream — authenticated, single upstream connection per printer."""
    printer = await db.get(Printer, printer_id)
    if not printer:
        raise HTTPException(status_code=404, detail="Drucker nicht gefunden.")
    if not printer.camera_enabled:
        raise HTTPException(status_code=404, detail="Kamera für diesen Drucker deaktiviert.")
    return StreamingResponse(
        camera_proxy.stream_mjpeg(printer),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@router.get("/{printer_id}/camera/snapshot")
async def printer_camera_snapshot(
    printer_id: int,
    _user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    printer = await db.get(Printer, printer_id)
    if not printer:
        raise HTTPException(status_code=404, detail="Drucker nicht gefunden.")
    if not printer.camera_enabled:
        raise HTTPException(status_code=404, detail="Kamera für diesen Drucker deaktiviert.")
    frame = await camera_proxy.get_snapshot(printer, wait_seconds=3.0)
    if not frame:
        raise HTTPException(status_code=503, detail="Aktuell kein Kamerabild verfügbar.")
    return Response(content=frame, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
