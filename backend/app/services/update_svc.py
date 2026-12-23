"""Safe self-update service checking stable GitHub Releases and delegating execution to the isolated updater sidecar.

Security design:
- The backend NEVER gets direct access to /var/run/docker.sock.
- Only published stable Semantic Versioning releases from the configured GitHub repository are accepted.
- Checks active prints and disk space, creates a pre-update backup, and sends a validated request
  to the dedicated minimal-privilege updater service.
"""

from __future__ import annotations

import logging
import re
import shutil
from datetime import UTC, datetime
from typing import Any

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.core.version import __version__
from app.models import PrintRun, PrintRunStatus, UpdateRecord
from app.services.backup_svc import create_backup
from app.services.settings_svc import get_setting, set_setting

logger = logging.getLogger("printhub.updates")

SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


def parse_semver(tag: str) -> tuple[int, int, int] | None:
    m = SEMVER_RE.match((tag or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def is_newer_version(current: str, candidate: str) -> bool:
    cur = parse_semver(current)
    cand = parse_semver(candidate)
    if cur is None or cand is None:
        return False
    return cand > cur


async def _get_github_token(db: AsyncSession) -> str | None:
    db_tok = await get_setting(db, "github_token")
    if db_tok:
        return str(db_tok)
    env_tok = get_settings().github_token
    return env_tok if env_tok else None


async def check_for_updates(db: AsyncSession) -> dict[str, Any]:
    """Query GitHub Releases API for the latest stable semantic version."""
    settings = get_settings()
    repo = settings.github_repo
    token = await _get_github_token(db)
    now = datetime.now(UTC)
    await set_setting(db, "last_update_check_at", now.isoformat())

    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": f"PrintHub/{__version__}",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"https://api.github.com/repos/{repo}/releases?per_page=10", headers=headers)
        if resp.status_code == 404:
            result = {
                "current_version": __version__,
                "latest_version": __version__,
                "update_available": False,
                "release_notes": None,
                "release_url": None,
                "published_at": None,
                "checked_at": now.isoformat(),
                "error": "Noch kein stabiles Release gefunden (oder privates Repository ohne Token).",
            }
            await db.commit()
            return result
        if resp.status_code in {401, 403}:
            result = {
                "current_version": __version__,
                "latest_version": __version__,
                "update_available": False,
                "release_notes": None,
                "release_url": None,
                "published_at": None,
                "checked_at": now.isoformat(),
                "error": f"GitHub API verweigert Zugriff (HTTP {resp.status_code}). Prüfe Token oder Rate-Limit.",
            }
            await db.commit()
            return result
        resp.raise_for_status()
        releases = resp.json()

        # Filter strictly for published, non-draft, non-prerelease stable semver releases
        stable = [
            r
            for r in releases
            if isinstance(r, dict)
            and not r.get("draft")
            and not r.get("prerelease")
            and parse_semver(r.get("tag_name", "")) is not None
        ]
        stable.sort(key=lambda r: parse_semver(r.get("tag_name", "")) or (0, 0, 0), reverse=True)

        if not stable:
            result = {
                "current_version": __version__,
                "latest_version": __version__,
                "update_available": False,
                "release_notes": None,
                "release_url": None,
                "published_at": None,
                "checked_at": now.isoformat(),
                "error": None,
            }
        else:
            top = stable[0]
            tag = str(top["tag_name"]).lstrip("v")
            result = {
                "current_version": __version__,
                "latest_version": tag,
                "update_available": is_newer_version(__version__, tag),
                "release_notes": top.get("body") or "",
                "release_url": top.get("html_url"),
                "published_at": top.get("published_at"),
                "checked_at": now.isoformat(),
                "error": None,
            }

        await set_setting(db, "latest_release_cache", result)
        await db.commit()
        return result
    except Exception as exc:
        await db.commit()
        return {
            "current_version": __version__,
            "latest_version": __version__,
            "update_available": False,
            "release_notes": None,
            "release_url": None,
            "published_at": None,
            "checked_at": now.isoformat(),
            "error": f"Update-Prüfung fehlgeschlagen: {type(exc).__name__}",
        }


async def count_active_prints(db: AsyncSession) -> int:
    q = select(func.count(PrintRun.id)).where(
        PrintRun.status.in_([PrintRunStatus.PREPARING, PrintRunStatus.PRINTING, PrintRunStatus.PAUSED])
    )
    return int((await db.execute(q)).scalar() or 0)


async def check_updater_sidecar() -> dict[str, Any]:
    settings = get_settings()
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(f"{settings.updater_url.rstrip('/')}/health")
        return {
            "available": resp.status_code == 200,
            "data": resp.json() if resp.status_code == 200 else None,
        }
    except Exception:
        return {"available": False, "data": None}


async def trigger_update(
    db: AsyncSession,
    target_version: str,
    *,
    user_id: int | None = None,
    force_during_print: bool = False,
) -> UpdateRecord:
    """Validate preconditions, create pre-update backup, and dispatch update to updater sidecar."""
    if parse_semver(target_version) is None:
        raise ValueError("Nur gültige stabile Semantic-Versioning-Releases dürfen installiert werden.")

    # Prevent concurrent updates
    running = (
        await db.execute(
            select(UpdateRecord).where(
                UpdateRecord.status.in_(
                    ["pending", "backing_up", "downloading", "verifying", "updating", "migrating", "healthcheck"]
                )
            )
        )
    ).scalar_one_or_none()
    if running is not None:
        raise RuntimeError("Es läuft bereits ein Update-Vorgang.")

    settings = get_settings()
    disk = shutil.disk_usage(settings.data_dir)
    free_mb = disk.free // (1024 * 1024)
    if free_mb < 512:
        raise RuntimeError(f"Zu wenig freier Speicherplatz für das Update ({free_mb} MB verfügbar, mindestens 512 MB nötig).")

    active_prints = await count_active_prints(db)
    update_only_idle = bool(await get_setting(db, "update_only_when_idle", True))
    if active_prints > 0 and update_only_idle and not force_during_print:
        rec = UpdateRecord(
            from_version=__version__,
            to_version=target_version.lstrip("v"),
            status="waiting_for_prints",
            progress_percent=5,
            current_step="Update wird nach Abschluss der laufenden Druckvorgänge installiert.",
            triggered_by_id=user_id,
        )
        db.add(rec)
        await db.commit()
        await db.refresh(rec)
        return rec

    rec = UpdateRecord(
        from_version=__version__,
        to_version=target_version.lstrip("v"),
        status="backing_up",
        progress_percent=15,
        current_step="Backup wird erstellt",
        triggered_by_id=user_id,
    )
    db.add(rec)
    await db.commit()
    await db.refresh(rec)

    # Create pre-update backup
    backup = await create_backup(
        db,
        backup_type="pre_update",
        user_id=user_id,
        notes=f"Automatisches Sicherungsbackup vor Update auf Version {rec.to_version}",
    )
    rec.backup_id = backup.id
    rec.status = "downloading"
    rec.progress_percent = 30
    rec.current_step = "Update wird heruntergeladen"
    await db.commit()

    # Hand off to isolated updater sidecar (no docker.sock in web backend!)
    sidecar = await check_updater_sidecar()
    if not sidecar["available"]:
        rec.status = "failed"
        rec.error_message = (
            "Der separate Updater-Dienst ist nicht aktiv. Das Vorab-Backup wurde erfolgreich erstellt. "
            "Bitte starte den Updater-Dienst oder aktualisiere manuell mit docker compose pull && docker compose up -d."
        )
        rec.current_step = "Updater-Dienst nicht erreichbar"
        rec.finished_at = datetime.now(UTC)
        await db.commit()
        await db.refresh(rec)
        return rec

    headers = {"Content-Type": "application/json"}
    if settings.updater_token:
        headers["X-Updater-Token"] = settings.updater_token
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{settings.updater_url.rstrip('/')}/update",
                headers=headers,
                json={
                    "update_id": rec.id,
                    "target_version": rec.to_version,
                    "repository": settings.github_repo,
                },
            )
        if resp.status_code >= 400:
            rec.status = "failed"
            rec.error_message = f"Updater hat die Anfrage abgelehnt (HTTP {resp.status_code})."
            rec.finished_at = datetime.now(UTC)
        else:
            rec.status = "updating"
            rec.progress_percent = 60
            rec.current_step = "Dienste werden aktualisiert"
    except Exception as exc:
        rec.status = "failed"
        rec.error_message = f"Fehler bei Kommunikation mit dem Updater-Dienst: {type(exc).__name__}"
        rec.finished_at = datetime.now(UTC)

    await db.commit()
    await db.refresh(rec)
    return rec
