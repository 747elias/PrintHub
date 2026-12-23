"""Admin user management routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import serialize_user
from app.core.deps import require_admin
from app.core.security import hash_password
from app.database import get_db
from app.models import User, UserRole, UserSession
from app.schemas import UserCreateRequest, UserResetPasswordRequest, UserUpdateRequest
from app.services.audit_svc import log_event

router = APIRouter(prefix="/api/users", tags=["Benutzerverwaltung"])


@router.get("")
async def list_users(
    _admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    users = (await db.execute(select(User).order_by(User.id))).scalars().all()
    return [serialize_user(u) for u in users]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_user(
    payload: UserCreateRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    existing = (
        await db.execute(select(User).where(User.username == payload.username.strip()))
    ).scalar_one_or_none()
    if existing:
        raise HTTPException(status_code=409, detail="Dieser Benutzername existiert bereits.")

    user = User(
        username=payload.username.strip(),
        display_name=payload.display_name.strip(),
        password_hash=hash_password(payload.password),
        role=payload.role,
        is_active=True,
    )
    db.add(user)
    await db.flush()
    await log_event(
        db,
        "auth",
        f"Benutzer '{user.username}' (Rolle: {user.role.value}) wurde erstellt.",
        user_id=admin.id,
    )
    await db.commit()
    await db.refresh(user)
    return serialize_user(user)


@router.patch("/{user_id}")
async def update_user(
    user_id: int,
    payload: UserUpdateRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Benutzer nicht gefunden.")

    if user.id == admin.id and payload.is_active is False:
        raise HTTPException(status_code=400, detail="Du kannst dein eigenes Administrator-Konto nicht deaktivieren.")
    if user.id == admin.id and payload.role is not None and payload.role != UserRole.ADMIN:
        raise HTTPException(status_code=400, detail="Du kannst dir selbst nicht die Administratorrolle entziehen.")

    if payload.display_name is not None:
        user.display_name = payload.display_name.strip()
    if payload.role is not None:
        user.role = payload.role
    if payload.is_active is not None:
        user.is_active = payload.is_active
        if not payload.is_active:
            # Immediately revoke active sessions of deactivated user
            sessions = (await db.execute(select(UserSession).where(UserSession.user_id == user.id))).scalars().all()
            for s in sessions:
                await db.delete(s)

    await log_event(db, "auth", f"Benutzer '{user.username}' wurde aktualisiert.", user_id=admin.id)
    await db.commit()
    await db.refresh(user)
    return serialize_user(user)


@router.post("/{user_id}/reset-password")
async def reset_password(
    user_id: int,
    payload: UserResetPasswordRequest,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Benutzer nicht gefunden.")
    user.password_hash = hash_password(payload.new_password)
    sessions = (await db.execute(select(UserSession).where(UserSession.user_id == user.id))).scalars().all()
    for s in sessions:
        await db.delete(s)
    await log_event(db, "auth", f"Passwort für Benutzer '{user.username}' wurde zurückgesetzt.", user_id=admin.id)
    await db.commit()
    return {"ok": True, "message": "Passwort zurückgesetzt und bestehende Sitzungen abgemeldet."}
