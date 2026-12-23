"""Backup creation, verification, download, restore, and deletion routes (Admin-only)."""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import require_admin
from app.database import get_db
from app.models import BackupRecord, User
from app.schemas import BackupCreateRequest, BackupRestoreRequest
from app.services.audit_svc import log_event
from app.services.backup_svc import (
    cleanup_old_backups,
    create_backup,
    restore_backup_file,
    verify_backup_file,
)
from app.services.settings_svc import get_setting

router = APIRouter(prefix="/api/backups", tags=["Backups"])


def _serialize_backup(b: BackupRecord) -> dict:
    return {
        "id": b.id,
        "filename": b.filename,
        "size_bytes": b.size_bytes,
        "sha256_checksum": b.sha256_checksum,
        "backup_type": b.backup_type,
        "includes_uploads": b.includes_uploads,
        "is_encrypted_secrets": b.is_encrypted_secrets,
        "app_version": b.app_version,
        "status": b.status,
        "notes": b.notes,
        "created_at": b.created_at.isoformat() if b.created_at else None,
    }


@router.get("")
async def list_backups(
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    rows = (await db.execute(select(BackupRecord).order_by(desc(BackupRecord.created_at)))).scalars().all()
    return [_serialize_backup(r) for r in rows]


@router.post("", status_code=201)
async def create_new_backup(
    payload: BackupCreateRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    rec = await create_backup(
        db,
        backup_type="manual",
        user_id=admin.id,
        notes=payload.notes,
        include_uploads=payload.include_uploads,
    )
    retention = int(await get_setting(db, "backup_retention_days", 30))
    await cleanup_old_backups(db, retention)
    await log_event(db, "backup", f"Backup '{rec.filename}' erfolgreich erstellt.", user_id=admin.id, commit=True)
    return _serialize_backup(rec)


@router.get("/{backup_id}/download")
async def download_backup(
    backup_id: int,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    rec = await db.get(BackupRecord, backup_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Backup nicht gefunden.")
    path = Path(rec.file_path)
    if not path.exists():
        raise HTTPException(status_code=404, detail="Backup-Datei existiert nicht mehr auf dem Datenträger.")
    return FileResponse(path, media_type="application/gzip", filename=rec.filename)


@router.post("/{backup_id}/verify")
async def verify_backup(
    backup_id: int,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    rec = await db.get(BackupRecord, backup_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Backup nicht gefunden.")
    return verify_backup_file(Path(rec.file_path), expected_sha256=rec.sha256_checksum)


@router.post("/{backup_id}/restore")
async def restore_backup(
    backup_id: int,
    payload: BackupRestoreRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    if not payload.confirm:
        raise HTTPException(status_code=400, detail="Bitte bestätige die Wiederherstellung ausdrücklich.")
    rec = await db.get(BackupRecord, backup_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Backup nicht gefunden.")
    try:
        res = await restore_backup_file(db, Path(rec.file_path))
        await log_event(db, "backup", f"Backup '{rec.filename}' wurde wiederhergestellt.", user_id=admin.id, commit=True)
        return res
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/{backup_id}")
async def delete_backup(
    backup_id: int,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    rec = await db.get(BackupRecord, backup_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Backup nicht gefunden.")
    name = rec.filename
    Path(rec.file_path).unlink(missing_ok=True)
    await db.delete(rec)
    await log_event(db, "backup", f"Backup '{name}' gelöscht.", user_id=admin.id)
    await db.commit()
    return {"ok": True}
