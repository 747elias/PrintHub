"""PrintHub FastAPI main entry point."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from sqlalchemy import select, text

from app.api import (
    auth,
    backups,
    filament,
    jobs,
    logs,
    makerworld,
    planning,
    printers,
    setup,
    stats,
    updates,
    users,
)
from app.api import settings as settings_api
from app.config import get_settings
from app.core.logging import setup_logging
from app.core.security import SESSION_COOKIE_NAME, hash_token
from app.core.version import APP_NAME, __version__
from app.database import AsyncSessionLocal, Base, engine
from app.models import Printer, PrinterState, User, UserRole, UserSession
from app.services.bambu_mqtt import mqtt_manager
from app.services.camera_proxy import camera_proxy
from app.services.print_matcher import handle_printer_state_transition
from app.services.settings_svc import seed_defaults
from app.services.ws_manager import ws_manager

logger = logging.getLogger("printhub.main")


async def _on_printer_telemetry(
    printer_id: int,
    telemetry: dict[str, Any],
    new_state: PrinterState,
    error: str | None,
) -> None:
    """Persist live MQTT telemetry, react to genuine state transitions, and broadcast via WebSocket."""
    async with AsyncSessionLocal() as db:
        printer = await db.get(Printer, printer_id)
        if not printer:
            return
        old_state = printer.state
        printer.state = new_state
        printer.is_online = new_state != PrinterState.OFFLINE
        printer.last_error = error
        if printer.is_online:
            printer.last_seen_at = datetime.now(UTC)
        if telemetry:
            printer.telemetry_json = telemetry

        await handle_printer_state_transition(db, printer, old_state, new_state, telemetry)
        await db.commit()

        await ws_manager.broadcast(
            "printer_telemetry",
            {
                "printer_id": printer.id,
                "name": printer.name,
                "is_online": printer.is_online,
                "state": printer.state.value,
                "telemetry": telemetry,
                "last_error": printer.last_error,
                "last_seen_at": printer.last_seen_at.isoformat() if printer.last_seen_at else None,
            },
        )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = get_settings()
    settings.ensure_secrets()
    setup_logging(settings.log_level, settings.logs_dir)

    logger.info("Starte %s v%s ...", APP_NAME, __version__)

    # Ensure tables exist (idempotent alongside Alembic migrations in entrypoint.sh)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with AsyncSessionLocal() as db:
        await seed_defaults(db)
        # Log the one-time setup code locally if admin account hasn't been created yet
        admin_exists = (
            await db.execute(select(User).where(User.role == UserRole.ADMIN))
        ).scalar_one_or_none()
        if admin_exists is None:
            logger.warning(
                "================================================================="
            )
            logger.warning("ERSTEINRICHTUNG ERFORDERLICH – Einmaliger Setup-Code: %s", settings.setup_code)
            logger.warning(
                "================================================================="
            )

        if not settings.disable_mqtt_workers:
            loop = asyncio.get_running_loop()
            mqtt_manager.configure(loop, _on_printer_telemetry)
            enabled_printers = (
                await db.execute(select(Printer).where(Printer.is_enabled.is_(True)))
            ).scalars().all()
            for p in enabled_printers:
                mqtt_manager.start_printer(p)

    yield

    logger.info("Fahre %s herunter ...", APP_NAME)
    mqtt_manager.stop_all()
    camera_proxy.stop_all()


app = FastAPI(
    title=f"{APP_NAME} API",
    version=__version__,
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url=None,
    openapi_url="/api/openapi.json",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register API routers
app.include_router(auth.router)
app.include_router(setup.router)
app.include_router(users.router)
app.include_router(printers.router)
app.include_router(filament.router)
app.include_router(makerworld.router)
app.include_router(jobs.router)
app.include_router(planning.router)
app.include_router(stats.router)
app.include_router(settings_api.router)
app.include_router(backups.router)
app.include_router(updates.router)
app.include_router(logs.router)


@app.get("/api/health")
async def health_check():
    db_ok = False
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(text("SELECT 1"))
            db_ok = True
    except Exception:
        pass
    return {
        "status": "ok" if db_ok else "degraded",
        "version": __version__,
        "database": db_ok,
        "ws_clients": ws_manager.connection_count,
    }


@app.get("/api/uploads/{category}/{filename}")
async def serve_upload(category: str, filename: str):
    """Serve validated uploaded images safely with path traversal prevention."""
    allowed_categories = {"printers", "filaments", "avatars", "branding"}
    if category not in allowed_categories:
        raise HTTPException(status_code=404, detail="Nicht gefunden.")
    safe_name = Path(filename).name
    if safe_name != filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Ungültiger Dateiname.")
    file_path = get_settings().uploads_dir / category / safe_name
    if not file_path.exists() or not file_path.is_file():
        raise HTTPException(status_code=404, detail="Datei nicht gefunden.")
    return FileResponse(file_path)


@app.websocket("/ws/live")
async def websocket_live(websocket: WebSocket):
    """Authenticated WebSocket stream pushing live printer telemetry, job updates, and admin alerts."""
    token = websocket.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        await websocket.close(code=4401)
        return

    token_hash = hash_token(token)
    async with AsyncSessionLocal() as db:
        session = (
            await db.execute(select(UserSession).where(UserSession.token_hash == token_hash))
        ).scalar_one_or_none()
        if not session:
            await websocket.close(code=4401)
            return
        exp = session.expires_at if session.expires_at.tzinfo else session.expires_at.replace(tzinfo=UTC)
        if exp < datetime.now(UTC):
            await websocket.close(code=4401)
            return
        user = await db.get(User, session.user_id)
        if not user or not user.is_active:
            await websocket.close(code=4401)
            return
        user_id = user.id
        is_admin = user.role == UserRole.ADMIN

    client = await ws_manager.connect(websocket, user_id=user_id, is_admin=is_admin)
    try:
        while True:
            # Keepalive / ignore arbitrary client messages
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_text('{"event":"pong"}')
    except WebSocketDisconnect:
        pass
    finally:
        await ws_manager.disconnect(client)
