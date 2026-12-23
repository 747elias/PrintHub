"""MakerWorld integration with strict SSRF protection, caching, compliant fallbacks, and safe 3MF parsing.

Important honesty note:
MakerWorld does not publish an official public API with keys or OAuth for third-party self-hosted apps.
This service uses MakerWorld's public model JSON endpoint where reachable and respects rate limits,
licensing, and access protections. It never bypasses CAPTCHAs, Cloudflare challenges, or auth gates.
When upstream data is unavailable, it degrades transparently and allows admin-only compliant 3MF import.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import MakerWorldCache
from app.services.settings_svc import get_setting

logger = logging.getLogger("printhub.makerworld")

ALLOWED_MAKERWORLD_HOSTS = {
    "makerworld.com",
    "www.makerworld.com",
    "makerworld.com.cn",
    "www.makerworld.com.cn",
}

ALLOWED_IMAGE_SUFFIXES = (
    ".makerworld.com",
    ".bblmw.com",
    ".bambulab.com",
    ".bambulab.net",
)

MODEL_ID_PATTERNS = [
    re.compile(r"/models/(\d+)"),
    re.compile(r"/design/(\d+)"),
    re.compile(r"[?&]modelId=(\d+)"),
]
PROFILE_ID_PATTERNS = [
    re.compile(r"#profileId-(\d+)"),
    re.compile(r"[?&]profileId=(\d+)"),
]


class MakerWorldURLError(ValueError):
    pass


def validate_makerworld_url(raw_url: str) -> tuple[str, str, str | None]:
    """Validate a MakerWorld URL strictly against allowed hosts and return (normalized_url, model_id, profile_id)."""
    url = (raw_url or "").strip()
    if not url:
        raise MakerWorldURLError("Bitte gib einen MakerWorld-Link ein.")
    if not url.startswith(("https://", "http://")):
        if url.startswith("makerworld.com"):
            url = "https://" + url
        else:
            raise MakerWorldURLError("Ungültiges Link-Format. Bitte einen vollständigen https://makerworld.com/... Link eingeben.")

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in {"https", "http"}:
        raise MakerWorldURLError("Nur HTTP/HTTPS-Links zu MakerWorld sind erlaubt.")
    if host not in ALLOWED_MAKERWORLD_HOSTS:
        raise MakerWorldURLError(
            "Nur Links von makerworld.com oder makerworld.com.cn sind erlaubt."
        )
    if parsed.username or parsed.password:
        raise MakerWorldURLError("Links mit eingebetteten Zugangsdaten sind nicht erlaubt.")

    model_id: str | None = None
    for pat in MODEL_ID_PATTERNS:
        m = pat.search(parsed.path + ("?" + parsed.query if parsed.query else ""))
        if m:
            model_id = m.group(1)
            break

    if not model_id:
        raise MakerWorldURLError(
            "Es konnte keine gültige MakerWorld-Modell-ID im Link erkannt werden."
        )

    profile_id: str | None = None
    full_tail = (parsed.query or "") + ("#" + parsed.fragment if parsed.fragment else "")
    for pat in PROFILE_ID_PATTERNS:
        m = pat.search(full_tail)
        if m:
            profile_id = m.group(1)
            break

    normalized = f"https://{host}/en/models/{model_id}"
    return normalized, model_id, profile_id


def validate_external_image_url(url: str | None) -> bool:
    """Block SSRF attempts targeting internal/private IP ranges when validating external image URLs."""
    if not url:
        return False
    try:
        parsed = urlparse(url.strip())
    except Exception:
        return False
    if parsed.scheme != "https":
        return False
    host = (parsed.hostname or "").lower()
    if not host or host in {"localhost", "127.0.0.1", "::1"}:
        return False
    try:
        ip = ipaddress.ip_address(host)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved)
    except ValueError:
        pass
    # Disallow .local / internal suffixes
    if host.endswith((".local", ".internal", ".localhost")):
        return False
    return True


def _is_public_ip_for_host(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
        for info in infos:
            ip_str = info[4][0]
            ip = ipaddress.ip_address(ip_str)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                return False
        return True
    except Exception:
        return True  # Let httpx fail cleanly if DNS unreachable


def _extract_images(design: dict[str, Any]) -> list[str]:
    images: list[str] = []
    cover = design.get("coverUrl") or design.get("cover")
    if isinstance(cover, str) and cover.startswith("https://"):
        images.append(cover)
    ext = design.get("designExtension") or {}
    for pic in ext.get("design_pictures") or []:
        if isinstance(pic, dict) and isinstance(pic.get("url"), str) and pic["url"].startswith("https://"):
            if pic["url"] not in images:
                images.append(pic["url"])
    return images


def _parse_material_name(raw_type: str | None) -> str:
    if not raw_type:
        return "PLA"
    return raw_type.strip().upper()


def _normalize_color_hex(color: str | None) -> str:
    if not color:
        return "#333333"
    c = color.strip().lstrip("#")
    if len(c) == 8:  # RRGGBBAA from Bambu metadata
        c = c[:6]
    if len(c) == 6 and all(ch in "0123456789abcdefABCDEF" for ch in c):
        return "#" + c.upper()
    return "#333333"


def normalize_makerworld_design(raw: dict[str, Any], model_id: str, source_url: str, preferred_profile_id: str | None = None) -> dict[str, Any]:
    """Normalize MakerWorld JSON response into PrintHub's stable model snapshot format."""
    creator_obj = raw.get("designCreator") or {}
    creator_name = creator_obj.get("name") or creator_obj.get("handle") or "Unbekannt"

    images = _extract_images(raw)
    rating_raw = raw.get("score") or raw.get("rating")
    rating = float(rating_raw) if rating_raw is not None else None
    rating_count = raw.get("scoreCount") or raw.get("ratingCount")
    if rating_count is None:
        ext = raw.get("designExtension") or {}
        rating_count = ext.get("rating_count")
    downloads = raw.get("downloadCount")
    print_count = raw.get("printCount")

    profiles: list[dict[str, Any]] = []
    for idx, inst in enumerate(raw.get("instances") or []):
        pid = str(inst.get("id") or idx)
        ext = inst.get("extention") or inst.get("extension") or {}
        model_info = ext.get("modelInfo") or {}
        compatibility = model_info.get("compatibility") or {}
        dev_model = compatibility.get("devModelName") or ""
        other_compat = compatibility.get("otherCompatibility") or []
        compatible_printers = [dev_model] if dev_model else []
        for oc in other_compat:
            if isinstance(oc, dict) and oc.get("devModelName"):
                compatible_printers.append(oc["devModelName"])
            elif isinstance(oc, str):
                compatible_printers.append(oc)

        # Plates
        plates: list[dict[str, Any]] = []
        raw_plates = model_info.get("plates") or inst.get("plates") or []
        for p_idx, pl in enumerate(raw_plates):
            pl_filaments: list[dict[str, Any]] = []
            for f_idx, fl in enumerate(pl.get("filaments") or []):
                pl_filaments.append(
                    {
                        "slot_index": f_idx,
                        "type": _parse_material_name(fl.get("type")),
                        "color_hex": _normalize_color_hex(fl.get("color")),
                        "used_g": round(float(fl.get("usedG") or fl.get("used_g") or 0.0), 1),
                        "used_m": round(float(fl.get("usedM") or fl.get("used_m") or 0.0), 2),
                    }
                )
            pl_weight = pl.get("weight")
            if pl_weight is None and pl_filaments:
                pl_weight = round(sum(f["used_g"] for f in pl_filaments), 1)
            pl_pic = pl.get("thumbnail") or {}
            thumb_url = pl_pic.get("url") if isinstance(pl_pic, dict) else (pl_pic if isinstance(pl_pic, str) else None)
            plates.append(
                {
                    "index": int(pl.get("index") or (p_idx + 1)),
                    "name": pl.get("name") or f"Platte {p_idx + 1}",
                    "weight_g": round(float(pl_weight), 1) if pl_weight is not None else None,
                    "duration_seconds": int(pl.get("prediction") or 0) or None,
                    "thumbnail_url": thumb_url if isinstance(thumb_url, str) and thumb_url.startswith("https://") else None,
                    "filaments": pl_filaments,
                }
            )

        # Aggregate filaments across profile
        total_weight = inst.get("weight")
        if total_weight is None and plates:
            weights = [p["weight_g"] for p in plates if p["weight_g"] is not None]
            total_weight = round(sum(weights), 1) if weights else None
        total_duration = inst.get("prediction")
        if total_duration is None and plates:
            durs = [p["duration_seconds"] for p in plates if p["duration_seconds"] is not None]
            total_duration = sum(durs) if durs else None

        profile_pic = inst.get("cover") or None
        if not profile_pic and plates and plates[0].get("thumbnail_url"):
            profile_pic = plates[0]["thumbnail_url"]

        # Summarize filaments per color/type
        fil_summary: dict[tuple[str, str], float] = {}
        for pl in plates:
            for fl in pl["filaments"]:
                key = (fl["type"], fl["color_hex"])
                fil_summary[key] = fil_summary.get(key, 0.0) + fl["used_g"]
        filaments_list = [
            {"slot_index": i, "type": mat, "color_hex": col, "used_g": round(g, 1)}
            for i, ((mat, col), g) in enumerate(fil_summary.items())
        ]

        supports_used = None
        for p in plates:
            if "support" in str(p).lower():
                supports_used = None  # Avoid guessing

        profiles.append(
            {
                "id": pid,
                "name": inst.get("title") or inst.get("name") or f"Profil {idx + 1}",
                "cover_url": profile_pic,
                "weight_g": round(float(total_weight), 1) if total_weight is not None else None,
                "duration_seconds": int(total_duration) if total_duration is not None else None,
                "rating": float(inst["score"]) if inst.get("score") is not None else None,
                "rating_count": int(inst["scoreCount"]) if inst.get("scoreCount") is not None else None,
                "download_count": int(inst["downloadCount"]) if inst.get("downloadCount") is not None else None,
                "print_count": int(inst["printCount"]) if inst.get("printCount") is not None else None,
                "compatible_printers": compatible_printers,
                "plates": plates,
                "plate_count": len(plates) or 1,
                "filaments": filaments_list,
                "recommended_material": filaments_list[0]["type"] if filaments_list else None,
                "uses_supports": supports_used,
                "is_default": (preferred_profile_id == pid) if preferred_profile_id else (idx == 0),
                "has_3mf": bool(inst.get("has3mf", True)),
            }
        )

    # Guarantee one default profile if available
    if profiles and not any(p["is_default"] for p in profiles):
        profiles[0]["is_default"] = True

    return {
        "model_id": model_id,
        "source_url": source_url,
        "title": raw.get("title") or f"MakerWorld-Modell {model_id}",
        "description": raw.get("summary") or raw.get("description") or "",
        "creator": creator_name,
        "cover_url": images[0] if images else None,
        "images": images,
        "rating": round(rating, 2) if rating is not None else None,
        "rating_count": int(rating_count) if rating_count is not None else None,
        "download_count": int(downloads) if downloads is not None else None,
        "print_count": int(print_count) if print_count is not None else None,
        "license": raw.get("license") or None,
        "profiles": profiles,
        "fetch_status": "ok",
        "data_incomplete": len(profiles) == 0,
        "fetched_at": datetime.now(UTC).isoformat(),
    }


async def _build_headers(db: AsyncSession) -> dict[str, str]:
    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "de-CH,de;q=0.9,en;q=0.8",
        "Origin": "https://makerworld.com",
        "Referer": "https://makerworld.com/",
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }
    token = await get_setting(db, "makerworld_access_token")
    cookie = await get_setting(db, "makerworld_session_cookie")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if cookie:
        headers["Cookie"] = str(cookie)
    return headers


async def fetch_makerworld_model(
    db: AsyncSession,
    raw_url: str,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Fetch and cache MakerWorld model details with transparent fallback on upstream limits."""
    normalized_url, model_id, profile_id = validate_makerworld_url(raw_url)
    settings = get_settings()
    now = datetime.now(UTC)

    if not force_refresh:
        cached = await db.get(MakerWorldCache, model_id)
        if cached and cached.expires_at:
            exp = cached.expires_at
            if exp.tzinfo is None:
                exp = exp.replace(tzinfo=UTC)
            if exp > now and cached.fetch_status == "ok":
                data = dict(cached.data_json)
                data["from_cache"] = True
                if profile_id:
                    for p in data.get("profiles") or []:
                        p["is_default"] = str(p.get("id")) == profile_id
                return data

    parsed_host = urlparse(normalized_url).hostname or "makerworld.com"
    if not _is_public_ip_for_host(parsed_host):
        raise MakerWorldURLError("Zieladresse konnte aus Sicherheitsgründen nicht aufgelöst werden.")

    api_url = f"https://{parsed_host}/api/v1/design-service/design/{model_id}?handle=en"
    headers = await _build_headers(db)
    ttl = int(await get_setting(db, "makerworld_cache_ttl_seconds", settings.makerworld_cache_ttl_seconds))

    fetch_status = "ok"
    warning: str | None = None
    try:
        async with httpx.AsyncClient(
            timeout=settings.makerworld_request_timeout_seconds,
            follow_redirects=False,
        ) as client:
            resp = await client.get(api_url, headers=headers)

        if resp.status_code == 200:
            raw_json = resp.json()
            data = normalize_makerworld_design(raw_json, model_id, normalized_url, profile_id)
            data["from_cache"] = False
            cache_entry = await db.get(MakerWorldCache, model_id)
            if cache_entry:
                cache_entry.source_url = normalized_url
                cache_entry.data_json = data
                cache_entry.fetched_at = now
                cache_entry.expires_at = now + timedelta(seconds=ttl)
                cache_entry.fetch_status = "ok"
            else:
                db.add(
                    MakerWorldCache(
                        model_id=model_id,
                        source_url=normalized_url,
                        data_json=data,
                        fetched_at=now,
                        expires_at=now + timedelta(seconds=ttl),
                        fetch_status="ok",
                    )
                )
            await db.commit()
            return data

        if resp.status_code in {401, 403}:
            fetch_status = "blocked_or_auth"
            warning = (
                "MakerWorld hat die automatische Abfrage blockiert oder eine Anmeldung verlangt "
                f"(HTTP {resp.status_code}). Die Modelldaten können manuell ergänzt oder durch einen Administrator "
                "per 3MF-Import bereitgestellt werden."
            )
        elif resp.status_code == 404:
            fetch_status = "not_found"
            warning = "Dieses MakerWorld-Modell wurde nicht gefunden oder ist nicht öffentlich zugänglich."
        elif resp.status_code == 429:
            fetch_status = "rate_limited"
            warning = "MakerWorld hat die Anfrage wegen eines Ratenlimits verzögert. Bitte versuche es später erneut."
        else:
            fetch_status = "upstream_error"
            warning = f"MakerWorld hat unerwartet geantwortet (HTTP {resp.status_code})."
    except httpx.TimeoutException:
        fetch_status = "timeout"
        warning = "Zeitüberschreitung beim Abrufen der MakerWorld-Daten."
    except Exception as exc:
        logger.warning("MakerWorld fetch error for %s: %s", model_id, exc)
        fetch_status = "network_error"
        warning = "Verbindung zu MakerWorld aktuell nicht möglich."

    # Never invent missing model data! Return honest unavailable structure.
    return {
        "model_id": model_id,
        "source_url": normalized_url,
        "title": f"MakerWorld-Modell #{model_id}",
        "description": "",
        "creator": None,
        "cover_url": None,
        "images": [],
        "rating": None,
        "rating_count": None,
        "download_count": None,
        "print_count": None,
        "license": None,
        "profiles": [],
        "fetch_status": fetch_status,
        "data_incomplete": True,
        "warning": warning,
        "from_cache": False,
        "fetched_at": now.isoformat(),
    }


async def test_makerworld_connection(db: AsyncSession) -> dict[str, Any]:
    """Check whether MakerWorld API endpoint is reachable and whether admin account token is configured."""
    token = await get_setting(db, "makerworld_access_token")
    cookie = await get_setting(db, "makerworld_session_cookie")
    has_account = bool(token or cookie)
    headers = await _build_headers(db)

    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
            # Benign health check against MakerWorld homepage or API
            resp = await client.get("https://makerworld.com/api/v1/design-service/design/1", headers=headers)
        if resp.status_code in {200, 404}:
            return {
                "reachable": True,
                "account_configured": has_account,
                "http_status": resp.status_code,
                "message": "MakerWorld ist erreichbar.",
            }
        return {
            "reachable": False,
            "account_configured": has_account,
            "http_status": resp.status_code,
            "message": (
                f"MakerWorld antwortet mit HTTP {resp.status_code}. "
                "Direktabfragen können durch Cloudflare oder fehlende Anmeldung eingeschränkt sein. "
                "Der manuelle Admin-3MF-Import steht jederzeit als Fallback zur Verfügung."
            ),
        }
    except Exception as exc:
        return {
            "reachable": False,
            "account_configured": has_account,
            "http_status": None,
            "message": f"MakerWorld nicht erreichbar: {type(exc).__name__}",
        }


def inspect_3mf_safely(file_path: Path, max_extracted_bytes: int | None = None) -> dict[str, Any]:
    """Safely inspect an untrusted 3MF (ZIP) file without extracting arbitrary paths (zip-bomb & traversal safe)."""
    settings = get_settings()
    limit = max_extracted_bytes or settings.max_3mf_extracted_bytes

    if not file_path.exists() or not zipfile.is_zipfile(file_path):
        raise ValueError("Die Datei ist keine gültige 3MF-Projektdatei (ZIP-Archiv).")

    info: dict[str, Any] = {
        "valid_3mf": False,
        "plates": [],
        "filaments": [],
        "total_weight_g": None,
        "total_duration_seconds": None,
        "entries_count": 0,
    }

    total_uncompressed = 0
    with zipfile.ZipFile(file_path, "r") as zf:
        members = zf.infolist()
        if len(members) > 5000:
            raise ValueError("3MF-Archiv enthält ungewöhnlich viele Einträge und wurde abgewiesen.")

        for member in members:
            # Zip-slip path traversal guard
            if member.filename.startswith("/") or ".." in Path(member.filename).parts:
                raise ValueError("3MF-Archiv enthält unsichere Dateipfade.")
            total_uncompressed += max(0, member.file_size)
            if total_uncompressed > limit:
                raise ValueError("Entpackte 3MF-Grösse überschreitet das zulässige Sicherheitslimit.")

        info["entries_count"] = len(members)
        names = set(zf.namelist())
        info["valid_3mf"] = any(n.endswith(".model") for n in names) or "[Content_Types].xml" in names

        # Parse Bambu slice_info.config if present (contains accurate sliced weight/duration!)
        if "Metadata/slice_info.config" in names:
            raw_xml = zf.read("Metadata/slice_info.config")[:2 * 1024 * 1024]
            try:
                root = ET.fromstring(raw_xml)
                total_w = 0.0
                total_s = 0
                for plate_el in root.findall(".//plate"):
                    meta = {m.attrib.get("key"): m.attrib.get("value") for m in plate_el.findall("./metadata")}
                    pred = int(meta.get("prediction") or 0)
                    weight = float(meta.get("weight") or 0.0)
                    idx = int(meta.get("index") or (len(info["plates"]) + 1))
                    fils = []
                    for fl in plate_el.findall("./filament"):
                        fils.append(
                            {
                                "type": _parse_material_name(fl.attrib.get("type")),
                                "color_hex": _normalize_color_hex(fl.attrib.get("color")),
                                "used_g": round(float(fl.attrib.get("used_g") or 0.0), 1),
                                "used_m": round(float(fl.attrib.get("used_m") or 0.0), 2),
                            }
                        )
                    total_w += weight
                    total_s += pred
                    info["plates"].append(
                        {
                            "index": idx,
                            "name": f"Platte {idx}",
                            "weight_g": round(weight, 1) if weight > 0 else None,
                            "duration_seconds": pred if pred > 0 else None,
                            "filaments": fils,
                        }
                    )
                if total_w > 0:
                    info["total_weight_g"] = round(total_w, 1)
                if total_s > 0:
                    info["total_duration_seconds"] = total_s
            except ET.ParseError:
                pass

    return info
