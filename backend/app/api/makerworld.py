"""MakerWorld import, cache management, central admin account config, and admin-only 3MF fallback."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.deps import get_current_user, require_admin
from app.database import get_db
from app.models import MakerWorldCache, PrintJob, PrintJobStatusHistory, User
from app.schemas import MakerWorldAccountRequest, MakerWorldParseRequest
from app.services.audit_svc import log_event
from app.services.bambu_studio import stage_file_for_bambu_studio
from app.services.makerworld import (
    MakerWorldURLError,
    fetch_makerworld_model,
    inspect_3mf_safely,
    test_makerworld_connection,
)
from app.services.settings_svc import get_setting, set_setting

router = APIRouter(prefix="/api/makerworld", tags=["MakerWorld"])


@router.post("/parse")
async def parse_makerworld_link(
    payload: MakerWorldParseRequest,
    _user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        data = await fetch_makerworld_model(db, payload.url, force_refresh=payload.force_refresh)
        return data
    except MakerWorldURLError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/status")
async def makerworld_status(
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    has_token = bool(await get_setting(db, "makerworld_access_token"))
    has_cookie = bool(await get_setting(db, "makerworld_session_cookie"))
    cache_rows = (await db.execute(select(MakerWorldCache))).scalars().all()
    ttl = await get_setting(db, "makerworld_cache_ttl_seconds", 86400)
    return {
        "account_connected": has_token or has_cookie,
        "has_access_token": has_token,
        "has_session_cookie": has_cookie,
        "cached_models_count": len(cache_rows),
        "cache_ttl_seconds": ttl,
        "official_oauth_supported": False,
        "info_notice": (
            "MakerWorld bietet derzeit keine offizielle öffentliche OAuth-API für selbst gehostete Drittanwendungen. "
            "Optionale autorisierte Sitzungsdaten werden verschlüsselt gespeichert. Falls ein Download eine Anmeldung "
            "oder ein Captcha erfordert, nutze bitte den transparenten manuellen Admin-3MF-Import als Fallback."
        ),
    }


@router.post("/test")
async def test_connection(
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    return await test_makerworld_connection(db)


@router.post("/account")
async def save_account_credentials(
    payload: MakerWorldAccountRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    if payload.access_token is not None:
        await set_setting(db, "makerworld_access_token", payload.access_token.strip() or None, is_secret=True)
    if payload.session_cookie is not None:
        await set_setting(db, "makerworld_session_cookie", payload.session_cookie.strip() or None, is_secret=True)
    await log_event(db, "integration", "MakerWorld-Zugangsdaten (verschlüsselt) wurden aktualisiert.", user_id=admin.id)
    await db.commit()
    return {"ok": True, "message": "MakerWorld-Verbindungsdaten verschlüsselt gespeichert."}


@router.delete("/account")
async def disconnect_account(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    await set_setting(db, "makerworld_access_token", None, is_secret=True)
    await set_setting(db, "makerworld_session_cookie", None, is_secret=True)
    await log_event(db, "integration", "MakerWorld-Accountverbindung wurde getrennt.", user_id=admin.id)
    await db.commit()
    return {"ok": True, "message": "MakerWorld-Accountverbindung getrennt."}


@router.get("/cache")
async def list_cache(
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    rows = (await db.execute(select(MakerWorldCache).order_by(desc(MakerWorldCache.fetched_at)).limit(100))).scalars().all()
    return [
        {
            "model_id": r.model_id,
            "source_url": r.source_url,
            "title": (r.data_json or {}).get("title"),
            "fetched_at": r.fetched_at.isoformat() if r.fetched_at else None,
            "expires_at": r.expires_at.isoformat() if r.expires_at else None,
            "fetch_status": r.fetch_status,
        }
        for r in rows
    ]


@router.delete("/cache")
async def clear_cache(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    rows = (await db.execute(select(MakerWorldCache))).scalars().all()
    for r in rows:
        await db.delete(r)
    await log_event(db, "integration", f"MakerWorld-Cache geleert ({len(rows)} Einträge).", user_id=admin.id)
    await db.commit()
    return {"ok": True, "cleared": len(rows)}


@router.post("/admin-import-3mf")
async def admin_import_3mf(
    job_id: int = Form(...),
    file: UploadFile = File(...),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Admin-only compliant fallback: import a legally downloaded 3MF file directly into a job's shared folder.

    Normal users do NOT have access to this endpoint (no general file upload portal).
    """
    job = await db.get(PrintJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Druckauftrag nicht gefunden.")

    if not file.filename or not file.filename.lower().endswith(".3mf"):
        raise HTTPException(status_code=400, detail="Bitte wähle eine gültige .3mf-Datei aus.")

    settings = get_settings()
    tmp_dir = settings.uploads_dir / "models"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = tmp_dir / f"import_job_{job.id}.3mf"

    total_written = 0
    try:
        with tmp_path.open("wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                total_written += len(chunk)
                if total_written > settings.max_3mf_upload_bytes:
                    raise HTTPException(status_code=400, detail="Die 3MF-Datei überschreitet das Limit von 200 MB.")
                out.write(chunk)

        meta = inspect_3mf_safely(tmp_path)
        if not meta["valid_3mf"]:
            raise HTTPException(status_code=400, detail="Die Datei enthält keine gültige 3MF-Struktur.")

        staged_path, staged_filename = stage_file_for_bambu_studio(job, tmp_path)
        job.prepared_file_path = str(staged_path)
        job.prepared_filename = staged_filename

        # Update sliced estimates if present inside 3MF metadata
        if meta.get("total_weight_g") and not job.actual_weight_g:
            job.estimated_weight_g = round(meta["total_weight_g"] * max(1, job.quantity), 1)
            job.weight_source = "sliced"
        if meta.get("total_duration_seconds") and not job.actual_duration_seconds:
            job.estimated_duration_seconds = int(meta["total_duration_seconds"] * max(1, job.quantity))

        db.add(
            PrintJobStatusHistory(
                job_id=job.id,
                from_status=job.status.value,
                to_status=job.status.value,
                changed_by_id=admin.id,
                trigger="admin_3mf_import",
                comment=f"3MF-Datei als '{staged_filename}' für Bambu Studio bereitgestellt.",
            )
        )
        await log_event(db, "job", f"3MF-Datei für {job.job_number} importiert ({staged_filename}).", user_id=admin.id)
        await db.commit()
        return {
            "ok": True,
            "filename": staged_filename,
            "metadata": meta,
            "message": f"3MF-Datei erfolgreich als {staged_filename} bereitgestellt.",
        }
    except ValueError as exc:
        Path(tmp_path).unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        Path(tmp_path).unlink(missing_ok=True)
