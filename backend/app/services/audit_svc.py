"""Audit and system event logging helper."""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import redact_secrets
from app.models import AuditLog

logger = logging.getLogger("printhub.audit")


async def log_event(
    db: AsyncSession,
    category: str,
    message: str,
    *,
    level: str = "info",
    user_id: int | None = None,
    ip_address: str | None = None,
    details: dict[str, Any] | None = None,
    commit: bool = False,
) -> AuditLog:
    safe_message = redact_secrets(message)
    safe_details = _sanitize_details(details) if details else None

    entry = AuditLog(
        category=category,
        level=level,
        message=safe_message,
        details_json=safe_details,
        user_id=user_id,
        ip_address=ip_address,
    )
    db.add(entry)
    if commit:
        await db.commit()

    log_fn = getattr(logger, level, logger.info)
    log_fn("[%s] %s", category, safe_message)
    return entry


def _sanitize_details(data: dict[str, Any]) -> dict[str, Any]:
    sensitive_keys = {"password", "access_code", "token", "secret", "cookie", "authorization", "serial_number"}
    cleaned: dict[str, Any] = {}
    for k, v in data.items():
        lk = k.lower()
        if any(s in lk for s in sensitive_keys):
            cleaned[k] = "***"
        elif isinstance(v, str):
            cleaned[k] = redact_secrets(v)
        elif isinstance(v, dict):
            cleaned[k] = _sanitize_details(v)
        else:
            cleaned[k] = v
    return cleaned
