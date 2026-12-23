"""Structured logging with automatic redaction of secrets and credentials."""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path

_SECRET_PATTERNS = [
    re.compile(r"(access[_-]?code[\"']?\s*[:=]\s*[\"']?)([^\"'\s&,;]+)", re.IGNORECASE),
    re.compile(r"(password[\"']?\s*[:=]\s*[\"']?)([^\"'\s&,;]+)", re.IGNORECASE),
    re.compile(r"(token[\"']?\s*[:=]\s*[\"']?)([^\"'\s&,;]+)", re.IGNORECASE),
    re.compile(r"(authorization[\"']?\s*[:=]\s*[\"']?(?:bearer\s+)?)([^\"'\s&,;]+)", re.IGNORECASE),
    re.compile(r"(rtsps?://bblp:)([^@]+)(@)", re.IGNORECASE),
    re.compile(r"(gh[pousr]_[A-Za-z0-9_]{10,})"),
]


def redact_secrets(message: str) -> str:
    result = message
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 3:
            result = pattern.sub(r"\1***\3", result)
        elif pattern.groups == 2:
            result = pattern.sub(r"\1***", result)
        else:
            result = pattern.sub("***", result)
    return result


class SecretRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            formatted = record.getMessage()
            redacted = redact_secrets(formatted)
            if redacted != formatted:
                record.msg = redacted
                record.args = ()
        except Exception:
            pass
        return True


def setup_logging(log_level: str = "INFO", logs_dir: Path | None = None) -> None:
    root = logging.getLogger()
    level = getattr(logging, log_level.upper(), logging.INFO)
    root.setLevel(level)

    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    redactor = SecretRedactingFilter()

    # Clear duplicate handlers on reload
    if not any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(redactor)
        root.addHandler(stream_handler)

    if logs_dir is not None:
        try:
            logs_dir.mkdir(parents=True, exist_ok=True)
            log_path = logs_dir / "printhub.log"
            if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
                file_handler = RotatingFileHandler(
                    log_path, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8"
                )
                file_handler.setFormatter(formatter)
                file_handler.addFilter(redactor)
                root.addHandler(file_handler)
        except OSError:
            pass

    # Silence overly verbose loggers
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
