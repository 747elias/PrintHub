"""7-step initial Setup Wizard routes protected by a one-time local setup code."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import _set_auth_cookies, serialize_user
from app.config import get_settings
from app.core.deps import get_setup_state, require_admin
from app.core.security import (
    constant_time_equals,
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_token,
    setup_rate_limiter,
)
from app.core.version import __version__
from app.database import get_db
from app.models import FilamentSpool, Printer, User, UserRole, UserSession
from app.schemas import SetupAdminRequest, SetupGeneralRequest
from app.services.audit_svc import log_event
from app.services.bambu_studio import check_bambu_studio_status
from app.services.makerworld import test_makerworld_connection
from app.services.settings_svc import get_public_settings, set_setting

router = APIRouter(prefix="/api/setup", tags=["Ersteinrichtung"])


@router.get("/status")
async def get_status(db: AsyncSession = Depends(get_db)):
    state = await get_setup_state(db)
    settings = await get_public_settings(db)
    return {
        "completed": state.completed,
        "admin_created": state.admin_created,
        "current_step": state.current_step,
        "version": __version__,
        "instance_name": settings.get("instance_name", "PrintHub"),
        "theme": settings.get("theme", "dark"),
        "logo_path": settings.get("logo_path"),
    }


@router.get("/system-check")
async def system_check(db: AsyncSession = Depends(get_db)):
    """Step 1 check: database, storage, Bambu Studio container availability."""
    db_ok = False
    try:
        await db.execute(text("SELECT 1"))
        db_ok = True
    except Exception:
        db_ok = False

    bambu = await check_bambu_studio_status()
    settings = get_settings()
    return {
        "version": __version__,
        "database_ok": db_ok,
        "storage_ok": settings.data_dir.exists() and settings.models_dir.exists(),
        "bambu_studio": bambu,
        "services": {
            "backend": True,
            "database": db_ok,
            "bambu_studio": bambu["available"],
        },
    }


@router.post("/admin")
async def create_first_admin(
    payload: SetupAdminRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Step 2: Create the ONE initial administrator account, strictly guarded by the setup code."""
    client_ip = request.client.host if request.client else "unknown"
    if not setup_rate_limiter.is_allowed(client_ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Zu viele ungültige Setup-Code-Versuche. Bitte warte einige Minuten.",
        )

    state = await get_setup_state(db)
    existing_admin = (
        await db.execute(select(User).where(User.role == UserRole.ADMIN))
    ).scalar_one_or_none()
    if state.admin_created or existing_admin is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Der erste Administratoraccount wurde bereits erstellt.",
        )

    settings = get_settings()
    settings.ensure_secrets()
    if not constant_time_equals(payload.setup_code.strip(), settings.setup_code.strip()):
        setup_rate_limiter.record_failure(client_ip)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Ungültiger Setup-Code. Den einmaligen Code findest du lokal in den Server-Logs bzw. bei der Installation.",
        )

    if payload.password != payload.password_confirm:
        raise HTTPException(status_code=400, detail="Die Passwörter stimmen nicht überein.")

    admin = User(
        username=payload.username.strip(),
        display_name=payload.display_name.strip(),
        password_hash=hash_password(payload.password),
        role=UserRole.ADMIN,
        is_active=True,
        last_login_at=datetime.now(UTC),
    )
    db.add(admin)
    await db.flush()

    state.admin_created = True
    state.current_step = 3

    # Log the new admin in immediately for the remaining wizard steps
    raw_token = generate_session_token()
    csrf_token = generate_csrf_token()
    db.add(
        UserSession(
            user_id=admin.id,
            token_hash=hash_token(raw_token),
            csrf_token=csrf_token,
            ip_address=client_ip,
            user_agent=(request.headers.get("user-agent") or "")[:255],
            expires_at=datetime.now(UTC) + timedelta(hours=settings.session_ttl_hours),
        )
    )
    await log_event(
        db,
        "setup",
        f"Erster Administrator '{admin.username}' wurde über den Setup-Wizard erstellt.",
        user_id=admin.id,
        ip_address=client_ip,
    )
    await db.commit()

    setup_rate_limiter.reset(client_ip)
    _set_auth_cookies(response, raw_token, csrf_token)
    return {
        "user": serialize_user(admin),
        "csrf_token": csrf_token,
        "current_step": state.current_step,
    }


@router.post("/general")
async def save_general(
    payload: SetupGeneralRequest,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Step 3: General instance settings."""
    await set_setting(db, "instance_name", payload.instance_name.strip())
    await set_setting(db, "currency", payload.currency.upper())
    await set_setting(db, "timezone", payload.timezone)
    await set_setting(db, "language", payload.language)
    await set_setting(db, "theme", payload.theme)

    state = await get_setup_state(db)
    if not state.completed:
        state.current_step = max(state.current_step, 4)
    await db.commit()
    return {"ok": True, "current_step": state.current_step}


@router.post("/step/{step_number}")
async def advance_step(
    step_number: int,
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    if step_number < 1 or step_number > 7:
        raise HTTPException(status_code=400, detail="Ungültiger Schritt.")
    state = await get_setup_state(db)
    state.current_step = step_number
    await db.commit()
    return {"current_step": state.current_step}


@router.get("/summary")
async def get_summary(
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """Step 7: Summary of configured printers, filaments, and integrations."""
    printers = (await db.execute(select(Printer))).scalars().all()
    spools = (await db.execute(select(FilamentSpool))).scalars().all()
    mw = await test_makerworld_connection(db)
    bs = await check_bambu_studio_status()
    settings = await get_public_settings(db)

    warnings: list[str] = []
    if not printers:
        warnings.append("Es wurde noch kein Drucker hinzugefügt. Du kannst dies jederzeit unter «Drucker» nachholen.")
    if not spools:
        warnings.append("Es wurde noch keine Filamentspule erfasst. Du kannst dies jederzeit im «Filament»-Bereich nachholen.")
    if not mw["reachable"]:
        warnings.append("MakerWorld ist aktuell eingeschränkt erreichbar. Der manuelle Admin-3MF-Import steht als Fallback bereit.")
    if not bs["available"]:
        warnings.append("Bambu-Studio-Container ist aktuell nicht erreichbar.")

    return {
        "settings": settings,
        "printers_count": len(printers),
        "spools_count": len(spools),
        "makerworld": mw,
        "bambu_studio": bs,
        "warnings": warnings,
    }


@router.post("/complete")
async def complete_setup(
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    state = await get_setup_state(db)
    state.completed = True
    state.current_step = 7
    state.completed_at = datetime.now(UTC)
    await log_event(db, "setup", "Ersteinrichtung (Setup-Wizard) erfolgreich abgeschlossen.", user_id=admin.id)
    await db.commit()
    return {"completed": True}
