"""Bambu Studio container integration and shared model folder staging."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import httpx

from app.config import get_settings
from app.models import PrintJob


def sanitize_filename_segment(name: str, max_len: int = 60) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9ÄÖÜäöü_-]+", "_", (name or "Modell").strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    # Transliterate umlauts for universal slicer path compatibility
    table = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss"})
    cleaned = cleaned.translate(table)
    return (cleaned[:max_len] or "Modell")


def build_prepared_filename(job_number: str, model_name: str, ext: str = ".3mf") -> str:
    safe_name = sanitize_filename_segment(model_name)
    safe_ext = ext if ext.startswith(".") else f".{ext}"
    return f"{job_number}_{safe_name}{safe_ext}"


def stage_file_for_bambu_studio(job: PrintJob, source_path: Path) -> tuple[Path, str]:
    """Copy a validated 3MF file into the shared /models folder with unambiguous PH-XXXX naming."""
    settings = get_settings()
    settings.models_dir.mkdir(parents=True, exist_ok=True)
    filename = build_prepared_filename(job.job_number, job.model_name, ".3mf")
    target = settings.models_dir / filename
    shutil.copy2(source_path, target)
    return target, filename


def list_staged_files() -> list[dict[str, Any]]:
    settings = get_settings()
    if not settings.models_dir.exists():
        return []
    files: list[dict[str, Any]] = []
    for p in sorted(settings.models_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
        if p.is_file() and p.suffix.lower() in {".3mf", ".stl"}:
            st = p.stat()
            files.append(
                {
                    "filename": p.name,
                    "size_bytes": st.st_size,
                    "modified_at": st.st_mtime,
                }
            )
    return files


async def check_bambu_studio_status() -> dict[str, Any]:
    """Probe the internal Bambu Studio container availability without exposing internal addresses."""
    settings = get_settings()
    if not settings.bambu_studio_enabled:
        return {
            "enabled": False,
            "available": False,
            "public_path": settings.bambu_studio_public_path,
            "models_dir_writable": settings.models_dir.exists(),
            "message": "Bambu-Studio-Integration ist deaktiviert.",
            "staged_files_count": len(list_staged_files()),
        }

    available = False
    http_status: int | None = None
    try:
        async with httpx.AsyncClient(timeout=4.0, follow_redirects=False) as client:
            resp = await client.get(settings.bambu_studio_url)
            http_status = resp.status_code
            available = resp.status_code < 500
    except Exception:
        available = False

    writable = False
    try:
        settings.models_dir.mkdir(parents=True, exist_ok=True)
        probe = settings.models_dir / ".printhub_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        writable = True
    except OSError:
        writable = False

    return {
        "enabled": True,
        "available": available,
        "http_status": http_status,
        "public_path": settings.bambu_studio_public_path,
        "models_dir_writable": writable,
        "staged_files_count": len(list_staged_files()),
        "message": (
            "Bambu Studio ist bereit und über den geschützten Admin-Pfad erreichbar."
            if available
            else "Bambu-Studio-Container ist aktuell nicht erreichbar. Prüfe, ob der Container gestartet wurde (auf ARM64-Systemen ggf. nicht unterstützt)."
        ),
    }
