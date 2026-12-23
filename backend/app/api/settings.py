"""Settings, branding logo upload, Bambu Studio status, and diagnostics routes."""

from __future__ import annotations

import platform
import shutil
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.deps import get_current_user, require_admin
from app.core.version import __version__
from app.database import get_db
from app.models import User
from app.schemas import SettingsUpdateRequest
from app.services.audit_svc import log_event
from app.services.bambu_studio import check_bambu_studio_status, list_staged_files
from app.services.settings_svc import DEFAULT_SETTINGS, get_public_settings, set_setting

router = APIRouter(prefix="/api/settings", tags=["Einstellungen"])


@router.get("/public")
async def get_settings_public(
    _user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await get_public_settings(db)


@router.patch("")
async def update_settings(
    payload: SettingsUpdateRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    updated_keys: list[str] = []
    for k, v in payload.settings.items():
        if k not in DEFAULT_SETTINGS:
            continue
        await set_setting(db, k, v, is_secret=False)
        updated_keys.append(k)
    if updated_keys:
        await log_event(
            db,
            "system",
            f"Systemeinstellungen aktualisiert: {', '.join(updated_keys)}.",
            user_id=admin.id,
        )
    await db.commit()
    return await get_public_settings(db)


@router.post("/logo")
async def upload_logo(
    file: UploadFile = File(...),
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    settings = get_settings()
    if file.content_type not in {"image/png", "image/jpeg", "image/webp", "image/svg+xml"}:
        raise HTTPException(status_code=400, detail="Nur PNG, JPEG, WebP oder SVG Logos sind erlaubt.")
    content = await file.read(5 * 1024 * 1024 + 1)
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Logo überschreitet 5 MB.")
    ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/svg+xml": ".svg"}[file.content_type]
    folder = settings.uploads_dir / "branding"
    folder.mkdir(parents=True, exist_ok=True)
    filename = f"custom_logo{ext}"
    out_path = folder / filename
    out_path.write_bytes(content)

    # Disallow unsafe embedded script tags in SVG uploads
    if ext == ".svg":
        text_content = content.decode("utf-8", errors="ignore").lower()
        if "<script" in text_content or "javascript:" in text_content:
            out_path.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="SVG-Datei enthält unzulässigen Skriptinhalt.")
    else:
        try:
            from PIL import Image
            with Image.open(out_path) as img:
                img.verify()
        except Exception as exc:
            Path(out_path).unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail="Ungültige Bilddatei.") from exc

    logo_url = f"/api/uploads/branding/{filename}"
    await set_setting(db, "logo_path", logo_url)
    await log_event(db, "system", "Eigenes PrintHub-Logo hochgeladen.", user_id=admin.id)
    await db.commit()
    return {"logo_path": logo_url}


@router.get("/bambu-studio")
async def get_bambu_studio_info(_admin: User = Depends(require_admin)):
    status_info = await check_bambu_studio_status()
    status_info["staged_files"] = list_staged_files()
    return status_info


@router.get("/diagnostics")
async def get_diagnostics(
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    settings = get_settings()
    db_ok = False
    try:
        await db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        pass
    disk = shutil.disk_usage(settings.data_dir)
    bs = await check_bambu_studio_status()
    return {
        "version": __version__,
        "python_version": platform.python_version(),
        "architecture": platform.machine(),
        "database_ok": db_ok,
        "database_dialect": "postgresql" if "postgres" in settings.database_url else "sqlite",
        "disk_total_gb": round(disk.total / (1024**3), 2),
        "disk_used_gb": round(disk.used / (1024**3), 2),
        "disk_free_gb": round(disk.free / (1024**3), 2),
        "ffmpeg_available": shutil.which("ffmpeg") is not None,
        "bambu_studio": bs,
        "models_dir_exists": settings.models_dir.exists(),
        "uploads_dir_exists": settings.uploads_dir.exists(),
        "backups_dir_exists": settings.backups_dir.exists(),
    }
