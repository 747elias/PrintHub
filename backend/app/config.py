"""Application configuration with automatic persistent secret generation."""

from __future__ import annotations

import json
import os
import secrets
from functools import lru_cache
from pathlib import Path

from cryptography.fernet import Fernet
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PRINTHUB_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    env: str = "production"
    debug: bool = False
    log_level: str = "INFO"

    # Database (PostgreSQL in production, SQLite supported for automated tests)
    database_url: str = Field(
        default="sqlite+aiosqlite:///./data/printhub.db",
        alias="DATABASE_URL",
    )

    # Storage paths
    data_dir: Path = Path("/data")
    models_dir: Path = Path("/models")
    uploads_dir: Path = Path("/data/uploads")
    backups_dir: Path = Path("/data/backups")
    logs_dir: Path = Path("/data/logs")
    secrets_file: Path = Path("/data/.secrets/keys.json")

    # Security keys (auto-generated and persisted if omitted)
    secret_key: str = ""
    encryption_key: str = ""
    setup_code: str = ""
    secure_cookies: bool = False
    session_ttl_hours: int = 24 * 7
    trusted_hosts: str = "localhost,127.0.0.1"

    # Locale defaults (Switzerland)
    default_currency: str = "CHF"
    default_timezone: str = "Europe/Zurich"
    default_language: str = "de-CH"

    # Bambu Studio integration
    bambu_studio_enabled: bool = True
    bambu_studio_url: str = "http://bambustudio:3000"
    bambu_studio_public_path: str = "/bambu-studio/"

    # MakerWorld integration
    makerworld_cache_ttl_seconds: int = 86400
    makerworld_request_timeout_seconds: int = 12

    # Camera proxy
    camera_idle_timeout_seconds: int = 30
    camera_max_concurrent_streams: int = 6

    # Update system
    github_repo: str = "747elias/PrintHub"
    github_token: str = ""
    updater_url: str = "http://updater:9090"
    updater_token: str = ""

    # Upload limits (bytes)
    max_image_upload_bytes: int = 10 * 1024 * 1024  # 10 MB
    max_3mf_upload_bytes: int = 200 * 1024 * 1024  # 200 MB
    max_3mf_extracted_bytes: int = 500 * 1024 * 1024  # 500 MB (zip bomb guard)
    max_backup_upload_bytes: int = 1024 * 1024 * 1024  # 1 GB

    # Runtime flags (strictly false in production)
    disable_mqtt_workers: bool = False

    def ensure_directories(self) -> None:
        for directory in (
            self.data_dir,
            self.models_dir,
            self.uploads_dir,
            self.uploads_dir / "printers",
            self.uploads_dir / "filaments",
            self.uploads_dir / "avatars",
            self.uploads_dir / "branding",
            self.uploads_dir / "models",
            self.backups_dir,
            self.logs_dir,
            self.secrets_file.parent,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def ensure_secrets(self) -> None:
        """Load or generate persistent cryptographic keys without ever using hardcoded secrets."""
        self.ensure_directories()
        stored: dict[str, str] = {}
        if self.secrets_file.exists():
            try:
                stored = json.loads(self.secrets_file.read_text(encoding="utf-8"))
            except Exception:
                stored = {}

        changed = False
        if not self.secret_key:
            self.secret_key = stored.get("secret_key") or secrets.token_urlsafe(48)
            if stored.get("secret_key") != self.secret_key:
                stored["secret_key"] = self.secret_key
                changed = True

        if not self.encryption_key:
            self.encryption_key = stored.get("encryption_key") or Fernet.generate_key().decode("ascii")
            if stored.get("encryption_key") != self.encryption_key:
                stored["encryption_key"] = self.encryption_key
                changed = True

        # Validate Fernet key format
        Fernet(self.encryption_key.encode("ascii"))

        if not self.setup_code:
            self.setup_code = stored.get("setup_code") or f"PH-{secrets.token_hex(4).upper()}-{secrets.token_hex(4).upper()}"
            if stored.get("setup_code") != self.setup_code:
                stored["setup_code"] = self.setup_code
                changed = True

        if changed:
            self.secrets_file.write_text(json.dumps(stored, indent=2), encoding="utf-8")
            try:
                os.chmod(self.secrets_file, 0o600)
            except OSError:
                pass


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = Settings()
    # Allow DATABASE_URL override with standard postgresql:// -> postgresql+asyncpg://
    if settings.database_url.startswith("postgresql://"):
        settings.database_url = settings.database_url.replace("postgresql://", "postgresql+asyncpg://", 1)
    elif settings.database_url.startswith("postgres://"):
        settings.database_url = settings.database_url.replace("postgres://", "postgresql+asyncpg://", 1)
    # In local non-container dev without /data permission, fall back cleanly to ./data
    if settings.data_dir == Path("/data") and not Path("/data").exists():
        try:
            Path("/data").mkdir(parents=True, exist_ok=True)
        except OSError:
            local = Path("./data").resolve()
            settings.data_dir = local
            settings.models_dir = Path("./models").resolve()

    if settings.uploads_dir == Path("/data/uploads") and settings.data_dir != Path("/data"):
        settings.uploads_dir = settings.data_dir / "uploads"
    if settings.backups_dir == Path("/data/backups") and settings.data_dir != Path("/data"):
        settings.backups_dir = settings.data_dir / "backups"
    if settings.logs_dir == Path("/data/logs") and settings.data_dir != Path("/data"):
        settings.logs_dir = settings.data_dir / "logs"
    if settings.secrets_file == Path("/data/.secrets/keys.json") and settings.data_dir != Path("/data"):
        settings.secrets_file = settings.data_dir / ".secrets" / "keys.json"
    return settings
