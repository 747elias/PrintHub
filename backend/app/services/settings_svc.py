"""Persistent typed system settings service with Swiss defaults."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_secret, encrypt_secret
from app.models import FilamentManufacturer, FilamentMaterial, SystemSetting

DEFAULT_SETTINGS: dict[str, Any] = {
    "instance_name": "PrintHub",
    "currency": "CHF",
    "timezone": "Europe/Zurich",
    "language": "de-CH",
    "theme": "dark",
    "logo_path": None,
    "default_spool_id": None,
    "auto_mark_in_review_on_admin_open": True,
    "default_warn_threshold_g": 150.0,
    "auto_update_enabled": False,
    "auto_update_check_enabled": True,
    "backup_retention_days": 30,
    "scheduled_backup_enabled": False,
    "scheduled_backup_interval_hours": 24,
    "makerworld_cache_ttl_seconds": 86400,
    "makerworld_enabled": True,
    "bambu_studio_enabled": True,
    "bambu_studio_public_path": "/bambu-studio/",
    "update_only_when_idle": True,
}

SECRET_KEYS = {
    "makerworld_session_cookie",
    "makerworld_access_token",
    "github_token",
}

DEFAULT_MATERIALS = [
    ("PLA Basic", 150.0, False, 4),
    ("PLA Matte", 150.0, False, 3),
    ("PLA Silk", 150.0, False, -4),
    ("PETG", 150.0, False, -3),
    ("PETG HF", 150.0, False, -2),
    ("TPU", 150.0, False, -12),
    ("ABS", 150.0, True, -15),
    ("ASA", 150.0, True, -14),
    ("PLA-CF", 150.0, False, -6),
    ("PA-CF", 150.0, True, -18),
]

DEFAULT_MANUFACTURERS = [
    ("Bambu Lab", "https://eu.store.bambulab.com"),
    ("Prusament", "https://www.prusa3d.com"),
    ("Polymaker", "https://polymaker.com"),
    ("eSUN", "https://www.esun3d.com"),
    ("SUNLU", "https://www.sunlu.com"),
    ("Extrudr", "https://www.extrudr.com"),
    ("3DJake", "https://www.3djake.ch"),
]


async def get_setting(db: AsyncSession, key: str, default: Any = None) -> Any:
    result = await db.execute(select(SystemSetting).where(SystemSetting.key == key))
    row = result.scalar_one_or_none()
    if row is None:
        return DEFAULT_SETTINGS.get(key, default)
    if row.is_secret:
        return decrypt_secret(row.encrypted_value)
    return row.value if row.value is not None else DEFAULT_SETTINGS.get(key, default)


async def set_setting(db: AsyncSession, key: str, value: Any, *, is_secret: bool | None = None) -> SystemSetting:
    secret_flag = is_secret if is_secret is not None else (key in SECRET_KEYS)
    result = await db.execute(select(SystemSetting).where(SystemSetting.key == key))
    row = result.scalar_one_or_none()
    if row is None:
        row = SystemSetting(key=key, is_secret=secret_flag)
        db.add(row)
    row.is_secret = secret_flag
    if secret_flag:
        row.value = None
        row.encrypted_value = encrypt_secret(str(value) if value is not None else None)
    else:
        row.encrypted_value = None
        row.value = value
    await db.flush()
    return row


async def get_public_settings(db: AsyncSession) -> dict[str, Any]:
    result = await db.execute(select(SystemSetting).where(SystemSetting.is_secret.is_(False)))
    merged = dict(DEFAULT_SETTINGS)
    for row in result.scalars().all():
        if row.key in DEFAULT_SETTINGS or not row.is_secret:
            merged[row.key] = row.value
    return merged


async def seed_defaults(db: AsyncSession) -> None:
    """Seed reference materials, manufacturers, and default settings idempotently (NO fake printers/jobs/spools!)."""
    for name, warn_g, enclosure, mod in DEFAULT_MATERIALS:
        exists = await db.execute(select(FilamentMaterial).where(FilamentMaterial.name == name))
        if exists.scalar_one_or_none() is None:
            db.add(
                FilamentMaterial(
                    name=name,
                    default_warn_threshold_g=warn_g,
                    requires_enclosure=enclosure,
                    risk_modifier=mod,
                )
            )
    for name, website in DEFAULT_MANUFACTURERS:
        exists = await db.execute(select(FilamentManufacturer).where(FilamentManufacturer.name == name))
        if exists.scalar_one_or_none() is None:
            db.add(FilamentManufacturer(name=name, website=website))

    for key, val in DEFAULT_SETTINGS.items():
        exists = await db.execute(select(SystemSetting).where(SystemSetting.key == key))
        if exists.scalar_one_or_none() is None:
            db.add(SystemSetting(key=key, value=val, is_secret=False))

    await db.commit()
