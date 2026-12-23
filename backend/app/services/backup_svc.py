"""Backup and restore service for PrintHub.

Archives include all relational tables (preserving encrypted credential columns as ciphertext),
uploaded images (printers, filaments, avatars, branding), and a SHA-256 integrity manifest.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tarfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.version import __version__
from app.models import (
    AuditLog,
    BackupRecord,
    FilamentManufacturer,
    FilamentMaterial,
    FilamentReservation,
    FilamentSpool,
    FilamentTransaction,
    MakerWorldCache,
    Printer,
    PrintJob,
    PrintJobStatusHistory,
    PrintRun,
    SetupState,
    SystemSetting,
    UnknownPrintEvent,
    UpdateRecord,
    User,
    UserSession,
)

# Ordered parent -> child for safe restore
BACKUP_TABLES = [
    ("setup_state", SetupState),
    ("system_settings", SystemSetting),
    ("users", User),
    ("user_sessions", UserSession),
    ("filament_materials", FilamentMaterial),
    ("filament_manufacturers", FilamentManufacturer),
    ("printers", Printer),
    ("filament_spools", FilamentSpool),
    ("makerworld_cache", MakerWorldCache),
    ("print_jobs", PrintJob),
    ("print_job_status_history", PrintJobStatusHistory),
    ("print_runs", PrintRun),
    ("unknown_print_events", UnknownPrintEvent),
    ("filament_reservations", FilamentReservation),
    ("filament_transactions", FilamentTransaction),
    ("backup_records", BackupRecord),
    ("update_records", UpdateRecord),
    ("audit_logs", AuditLog),
]


def _serialize_value(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, date):
        return val.isoformat()
    if hasattr(val, "value"):  # Enum
        return val.value
    return val


def _deserialize_value(col, raw: Any) -> Any:
    if raw is None:
        return None
    type_name = col.type.__class__.__name__
    if type_name == "DateTime" and isinstance(raw, str):
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=UTC)
    if type_name == "Date" and isinstance(raw, str):
        return date.fromisoformat(raw[:10])
    if type_name == "Enum":
        enum_cls = col.type.enum_class
        if enum_cls is not None:
            return enum_cls(raw)
    return raw


def compute_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


async def create_backup(
    db: AsyncSession,
    *,
    backup_type: str = "manual",
    user_id: int | None = None,
    notes: str | None = None,
    include_uploads: bool = True,
) -> BackupRecord:
    settings = get_settings()
    settings.ensure_directories()

    ts = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    filename = f"printhub_backup_{__version__}_{backup_type}_{ts}.tar.gz"
    target_path = settings.backups_dir / filename

    db_dump: dict[str, list[dict[str, Any]]] = {}
    for table_name, model in BACKUP_TABLES:
        if table_name == "backup_records":
            continue  # Don't recursively snapshot backup metadata table
        rows = (await db.execute(select(model))).scalars().all()
        cols = [c.name for c in model.__table__.columns]
        db_dump[table_name] = [
            {c: _serialize_value(getattr(row, c)) for c in cols} for row in rows
        ]

    manifest = {
        "app": "PrintHub",
        "version": __version__,
        "backup_type": backup_type,
        "created_at": datetime.now(UTC).isoformat(),
        "includes_uploads": include_uploads,
        "encrypted_secrets_preserved": True,
        "note": "Zur Wiederherstellung verschlüsselter Zugangsdaten wird derselbe PRINTHUB_ENCRYPTION_KEY benötigt.",
        "table_counts": {k: len(v) for k, v in db_dump.items()},
    }

    with tarfile.open(target_path, "w:gz") as tar:
        manifest_bytes = json.dumps(manifest, indent=2, ensure_ascii=False).encode("utf-8")
        mi = tarfile.TarInfo("manifest.json")
        mi.size = len(manifest_bytes)
        tar.addfile(mi, io.BytesIO(manifest_bytes))

        db_bytes = json.dumps(db_dump, ensure_ascii=False).encode("utf-8")
        di = tarfile.TarInfo("database.json")
        di.size = len(db_bytes)
        tar.addfile(di, io.BytesIO(db_bytes))

        if include_uploads and settings.uploads_dir.exists():
            for file_path in settings.uploads_dir.rglob("*"):
                if file_path.is_file():
                    rel = file_path.relative_to(settings.uploads_dir)
                    tar.add(file_path, arcname=f"uploads/{rel.as_posix()}")

    checksum = compute_sha256(target_path)
    size_bytes = target_path.stat().st_size

    record = BackupRecord(
        filename=filename,
        file_path=str(target_path),
        size_bytes=size_bytes,
        sha256_checksum=checksum,
        backup_type=backup_type,
        includes_uploads=include_uploads,
        is_encrypted_secrets=True,
        app_version=__version__,
        status="completed",
        created_by_id=user_id,
        notes=notes,
    )
    db.add(record)
    await db.commit()
    await db.refresh(record)
    return record


def verify_backup_file(path: Path, expected_sha256: str | None = None) -> dict[str, Any]:
    if not path.exists():
        return {"valid": False, "message": "Backup-Datei nicht gefunden."}
    actual_hash = compute_sha256(path)
    if expected_sha256 and actual_hash != expected_sha256:
        return {"valid": False, "message": "Prüfsummenfehler! Die Backup-Datei wurde verändert oder ist beschädigt."}
    if not tarfile.is_tarfile(path):
        return {"valid": False, "message": "Ungültiges Archivformat."}
    try:
        with tarfile.open(path, "r:gz") as tar:
            names = set(tar.getnames())
            if "manifest.json" not in names or "database.json" not in names:
                return {"valid": False, "message": "Backup-Archiv ist unvollständig (manifest.json oder database.json fehlt)."}
            for m in tar.getmembers():
                if m.name.startswith("/") or ".." in Path(m.name).parts:
                    return {"valid": False, "message": "Backup-Archiv enthält unsichere Pfade."}
            manifest = json.loads(tar.extractfile("manifest.json").read().decode("utf-8"))  # type: ignore[union-attr]
        return {
            "valid": True,
            "sha256": actual_hash,
            "manifest": manifest,
            "message": "Backup-Integrität erfolgreich bestätigt.",
        }
    except Exception as exc:
        return {"valid": False, "message": f"Backup konnte nicht geprüft werden: {type(exc).__name__}"}


async def restore_backup_file(db: AsyncSession, path: Path) -> dict[str, Any]:
    """Restore database tables and uploads from a verified PrintHub backup archive."""
    check = verify_backup_file(path)
    if not check["valid"]:
        raise ValueError(check["message"])

    settings = get_settings()
    settings.ensure_directories()

    with tarfile.open(path, "r:gz") as tar:
        db_dump: dict[str, list[dict[str, Any]]] = json.loads(
            tar.extractfile("database.json").read().decode("utf-8")  # type: ignore[union-attr]
        )

        # Delete child tables first
        for table_name, model in reversed(BACKUP_TABLES):
            if table_name == "backup_records":
                continue
            await db.execute(delete(model))
        await db.flush()

        restored_counts: dict[str, int] = {}
        for table_name, model in BACKUP_TABLES:
            if table_name == "backup_records":
                continue
            rows_data = db_dump.get(table_name) or []
            col_map = {c.name: c for c in model.__table__.columns}
            for row_dict in rows_data:
                kwargs = {}
                for k, v in row_dict.items():
                    if k in col_map:
                        kwargs[k] = _deserialize_value(col_map[k], v)
                db.add(model(**kwargs))
            restored_counts[table_name] = len(rows_data)
            await db.flush()

        await db.commit()

        # Restore uploads safely
        upload_members = [m for m in tar.getmembers() if m.isfile() and m.name.startswith("uploads/")]
        if upload_members:
            tmp_dir = settings.uploads_dir.parent / "_uploads_restore_tmp"
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)
            tmp_dir.mkdir(parents=True, exist_ok=True)
            for member in upload_members:
                rel = Path(member.name).relative_to("uploads")
                if ".." in rel.parts:
                    continue
                dst = tmp_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                extracted = tar.extractfile(member)
                if extracted:
                    dst.write_bytes(extracted.read())
            for item in tmp_dir.rglob("*"):
                if item.is_file():
                    rel = item.relative_to(tmp_dir)
                    target = settings.uploads_dir / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(item, target)
            shutil.rmtree(tmp_dir, ignore_errors=True)

    return {
        "restored": True,
        "manifest": check["manifest"],
        "table_counts": restored_counts,
        "message": "Backup wurde erfolgreich wiederhergestellt.",
    }


async def cleanup_old_backups(db: AsyncSession, retention_days: int) -> int:
    cutoff = datetime.now(UTC) - timedelta(days=max(1, retention_days))
    old = (
        await db.execute(select(BackupRecord).where(BackupRecord.created_at < cutoff))
    ).scalars().all()
    removed = 0
    for rec in old:
        p = Path(rec.file_path)
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass
        await db.delete(rec)
        removed += 1
    if removed:
        await db.commit()
    return removed
