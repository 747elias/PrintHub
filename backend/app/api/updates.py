"""System update routes querying stable GitHub Releases and delegating to the updater sidecar."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.deps import require_admin
from app.core.version import __version__
from app.database import get_db
from app.models import UpdateRecord, User
from app.schemas import GitHubTokenRequest, UpdateInstallRequest
from app.services.audit_svc import log_event
from app.services.settings_svc import get_setting, set_setting
from app.services.update_svc import (
    check_for_updates,
    check_updater_sidecar,
    count_active_prints,
    trigger_update,
)

router = APIRouter(prefix="/api/updates", tags=["Updates"])


def _serialize_update(r: UpdateRecord) -> dict:
    return {
        "id": r.id,
        "from_version": r.from_version,
        "to_version": r.to_version,
        "status": r.status,
        "progress_percent": r.progress_percent,
        "current_step": r.current_step,
        "release_notes": r.release_notes,
        "backup_id": r.backup_id,
        "error_message": r.error_message,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
    }


@router.get("/status")
async def get_update_status(
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    settings = get_settings()
    cached = await get_setting(db, "latest_release_cache")
    last_check = await get_setting(db, "last_update_check_at")
    auto_update = bool(await get_setting(db, "auto_update_enabled", False))
    only_idle = bool(await get_setting(db, "update_only_when_idle", True))
    has_token = bool(await get_setting(db, "github_token") or settings.github_token)
    active_prints = await count_active_prints(db)
    sidecar = await check_updater_sidecar()
    history_rows = (
        await db.execute(select(UpdateRecord).order_by(desc(UpdateRecord.started_at)).limit(20))
    ).scalars().all()

    return {
        "current_version": __version__,
        "github_repo": settings.github_repo,
        "has_github_token": has_token,
        "last_check_at": last_check,
        "latest_release": cached,
        "auto_update_enabled": auto_update,
        "update_only_when_idle": only_idle,
        "active_prints_count": active_prints,
        "updater_available": sidecar["available"],
        "history": [_serialize_update(r) for r in history_rows],
    }


@router.post("/check")
async def run_update_check(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    res = await check_for_updates(db)
    await log_event(
        db,
        "update",
        f"Update-Prüfung ausgeführt: installiert {__version__}, aktuellste {res.get('latest_version')}.",
        user_id=admin.id,
        commit=True,
    )
    return res


@router.post("/install")
async def install_update(
    payload: UpdateInstallRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    try:
        rec = await trigger_update(
            db,
            payload.target_version,
            user_id=admin.id,
            force_during_print=payload.force_during_print,
        )
        await log_event(
            db,
            "update",
            f"Update auf Version {rec.to_version} gestartet (Status: {rec.status}).",
            user_id=admin.id,
            commit=True,
        )
        return _serialize_update(rec)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/github-token")
async def save_github_token(
    payload: GitHubTokenRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    tok = payload.github_token.strip() if payload.github_token else None
    await set_setting(db, "github_token", tok, is_secret=True)
    await log_event(db, "update", "GitHub-Update-Token (verschlüsselt) aktualisiert.", user_id=admin.id)
    await db.commit()
    return {"ok": True, "has_github_token": bool(tok)}
