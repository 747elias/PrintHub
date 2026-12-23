"""Authentication, session management, profile, and Nginx admin verification routes."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.deps import get_current_session, get_current_user
from app.core.security import (
    CSRF_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    generate_csrf_token,
    generate_session_token,
    hash_password,
    hash_token,
    login_rate_limiter,
    needs_rehash,
    verify_password,
)
from app.database import get_db
from app.models import User, UserRole, UserSession
from app.schemas import LoginRequest, PasswordChangeRequest, ProfileUpdateRequest
from app.services.audit_svc import log_event

router = APIRouter(prefix="/api/auth", tags=["Authentifizierung"])


def serialize_user(user: User) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role.value,
        "avatar_path": user.avatar_path,
        "is_active": user.is_active,
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
    }


def _set_auth_cookies(response: Response, token: str, csrf_token: str) -> None:
    settings = get_settings()
    max_age = settings.session_ttl_hours * 3600
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=settings.secure_cookies,
        max_age=max_age,
        path="/",
    )
    response.set_cookie(
        key=CSRF_COOKIE_NAME,
        value=csrf_token,
        httponly=False,  # Readable by frontend JS to send in X-CSRF-Token header
        samesite="lax",
        secure=settings.secure_cookies,
        max_age=max_age,
        path="/",
    )


def _clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    response.delete_cookie(CSRF_COOKIE_NAME, path="/")


@router.post("/login")
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    client_ip = request.client.host if request.client else "unknown"
    rate_key = f"{client_ip}:{payload.username.lower()}"
    if not login_rate_limiter.is_allowed(rate_key):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Zu viele fehlgeschlagene Anmeldeversuche. Bitte warte einige Minuten.",
        )

    result = await db.execute(select(User).where(User.username == payload.username.strip()))
    user = result.scalar_one_or_none()
    if not user or not user.is_active or not verify_password(payload.password, user.password_hash):
        login_rate_limiter.record_failure(rate_key)
        await log_event(
            db,
            "auth",
            f"Fehlgeschlagener Anmeldeversuch für Benutzer '{payload.username.strip()}'.",
            level="warning",
            ip_address=client_ip,
            commit=True,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Benutzername oder Passwort ist ungültig.",
        )

    login_rate_limiter.reset(rate_key)
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(payload.password)

    settings = get_settings()
    raw_token = generate_session_token()
    csrf_token = generate_csrf_token()
    expires = datetime.now(UTC) + timedelta(hours=settings.session_ttl_hours)

    session = UserSession(
        user_id=user.id,
        token_hash=hash_token(raw_token),
        csrf_token=csrf_token,
        ip_address=client_ip,
        user_agent=(request.headers.get("user-agent") or "")[:255],
        expires_at=expires,
    )
    db.add(session)
    user.last_login_at = datetime.now(UTC)
    await log_event(
        db,
        "auth",
        f"Benutzer '{user.username}' hat sich angemeldet.",
        user_id=user.id,
        ip_address=client_ip,
    )
    await db.commit()

    _set_auth_cookies(response, raw_token, csrf_token)
    return {
        "user": serialize_user(user),
        "csrf_token": csrf_token,
    }


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    session = await get_current_session(request, db)
    if session:
        await db.delete(session)
        await db.commit()
    _clear_auth_cookies(response)
    return {"ok": True}


@router.get("/me")
async def get_me(
    request: Request,
    user: User = Depends(get_current_user),
):
    session: UserSession = request.state.current_session
    return {
        "user": serialize_user(user),
        "csrf_token": session.csrf_token,
    }


@router.get("/verify-admin")
async def verify_admin_for_proxy(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Subrequest endpoint used by Nginx auth_request to protect the Bambu Studio container."""
    session = await get_current_session(request, db)
    if not session:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Nicht angemeldet.")
    user = await db.get(User, session.user_id)
    if not user or not user.is_active or user.role != UserRole.ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Nur für Administratoren.")
    return {"ok": True, "username": user.username}


@router.patch("/profile")
async def update_profile(
    payload: ProfileUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if payload.display_name is not None:
        user.display_name = payload.display_name.strip()
    await db.commit()
    await db.refresh(user)
    return {"user": serialize_user(user)}


@router.post("/change-password")
async def change_password(
    payload: PasswordChangeRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Das aktuelle Passwort ist nicht korrekt.",
        )
    user.password_hash = hash_password(payload.new_password)
    await log_event(db, "auth", f"Benutzer '{user.username}' hat sein Passwort geändert.", user_id=user.id)
    await db.commit()
    return {"ok": True, "message": "Passwort wurde erfolgreich geändert."}


@router.post("/avatar")
async def upload_avatar(
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    settings = get_settings()
    if file.content_type not in {"image/png", "image/jpeg", "image/webp"}:
        raise HTTPException(status_code=400, detail="Nur PNG, JPEG oder WebP Bilder sind erlaubt.")
    content = await file.read(settings.max_image_upload_bytes + 1)
    if len(content) > settings.max_image_upload_bytes:
        raise HTTPException(status_code=400, detail="Bilddatei überschreitet das Limit von 10 MB.")

    ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}[file.content_type]
    avatar_dir = settings.uploads_dir / "avatars"
    avatar_dir.mkdir(parents=True, exist_ok=True)
    filename = f"user_{user.id}{ext}"
    (avatar_dir / filename).write_bytes(content)

    # Verify valid image using Pillow
    try:
        from PIL import Image
        with Image.open(avatar_dir / filename) as img:
            img.verify()
    except Exception as exc:
        Path(avatar_dir / filename).unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="Ungültige Bilddatei.") from exc

    user.avatar_path = f"/api/uploads/avatars/{filename}"
    await db.commit()
    return {"avatar_path": user.avatar_path}
