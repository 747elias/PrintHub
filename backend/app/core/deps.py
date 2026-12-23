"""FastAPI dependencies for authentication, CSRF protection, and RBAC enforcement."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import (
    CSRF_COOKIE_NAME,
    CSRF_HEADER_NAME,
    SESSION_COOKIE_NAME,
    constant_time_equals,
    hash_token,
)
from app.database import get_db
from app.models import SetupState, User, UserRole, UserSession


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


async def get_current_session(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> UserSession | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        auth_header = request.headers.get("authorization")
        if auth_header and auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()
    if not token:
        return None

    token_hash = hash_token(token)
    result = await db.execute(
        select(UserSession).where(UserSession.token_hash == token_hash)
    )
    session = result.scalar_one_or_none()
    if not session:
        return None

    if _ensure_utc(session.expires_at) < datetime.now(UTC):
        await db.delete(session)
        await db.commit()
        return None
    return session


async def get_current_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> User:
    session = await get_current_session(request, db)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Anmeldung erforderlich.",
        )

    result = await db.execute(select(User).where(User.id == session.user_id))
    user = result.scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Benutzerkonto nicht aktiv oder nicht gefunden.",
        )

    # Enforce CSRF token for state-changing requests authenticated via cookies
    if (
        request.method in {"POST", "PUT", "PATCH", "DELETE"}
        and request.cookies.get(SESSION_COOKIE_NAME)
        and not request.headers.get("authorization")
    ):
        csrf_header = request.headers.get(CSRF_HEADER_NAME) or ""
        csrf_cookie = request.cookies.get(CSRF_COOKIE_NAME) or ""
        if not csrf_header or not csrf_cookie:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="CSRF-Token fehlt. Bitte lade die Seite neu.",
            )
        if not (
            constant_time_equals(csrf_header, session.csrf_token)
            and constant_time_equals(csrf_cookie, session.csrf_token)
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Ungültiges CSRF-Token. Bitte lade die Seite neu.",
            )

    request.state.current_session = session
    return user


async def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Für diese Aktion sind Administratorrechte erforderlich.",
        )
    return user


async def get_setup_state(db: AsyncSession) -> SetupState:
    result = await db.execute(select(SetupState).where(SetupState.id == 1))
    state = result.scalar_one_or_none()
    if state is None:
        state = SetupState(id=1, admin_created=False, completed=False, current_step=1)
        db.add(state)
        await db.commit()
        await db.refresh(state)
    return state
