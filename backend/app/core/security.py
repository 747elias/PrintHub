"""Cryptographic primitives: Argon2id, Fernet encryption, session tokens, CSRF, and rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import defaultdict, deque

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.fernet import Fernet, InvalidToken

from app.config import get_settings

_ph = PasswordHasher(time_cost=2, memory_cost=65536, parallelism=2)

SESSION_COOKIE_NAME = "printhub_session"
CSRF_COOKIE_NAME = "printhub_csrf"
CSRF_HEADER_NAME = "x-csrf-token"


def hash_password(password: str) -> str:
    return _ph.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _ph.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    try:
        return _ph.check_needs_rehash(password_hash)
    except Exception:
        return False


def _get_fernet() -> Fernet:
    settings = get_settings()
    settings.ensure_secrets()
    return Fernet(settings.encryption_key.encode("ascii"))


def encrypt_secret(plaintext: str | None) -> str | None:
    if plaintext is None or plaintext == "":
        return None
    token = _get_fernet().encrypt(plaintext.encode("utf-8"))
    return token.decode("ascii")


def decrypt_secret(ciphertext: str | None) -> str | None:
    if not ciphertext:
        return None
    try:
        return _get_fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError):
        return None


def mask_secret(value: str | None, visible_end: int = 2) -> str:
    if not value:
        return ""
    if len(value) <= visible_end:
        return "••••••••"
    return "••••••••" + value[-visible_end:]


def generate_session_token() -> str:
    return secrets.token_urlsafe(48)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_csrf_token() -> str:
    return secrets.token_urlsafe(32)


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


class LoginRateLimiter:
    """Simple sliding-window rate limiter to protect authentication endpoints."""

    def __init__(self, max_attempts: int = 10, window_seconds: int = 300) -> None:
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._attempts: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, key: str, now: float) -> deque[float]:
        dq = self._attempts[key]
        cutoff = now - self.window_seconds
        while dq and dq[0] < cutoff:
            dq.popleft()
        return dq

    def is_allowed(self, key: str) -> bool:
        now = time.monotonic()
        dq = self._prune(key, now)
        return len(dq) < self.max_attempts

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        dq = self._prune(key, now)
        dq.append(now)

    def reset(self, key: str) -> None:
        self._attempts.pop(key, None)


login_rate_limiter = LoginRateLimiter(max_attempts=10, window_seconds=300)
setup_rate_limiter = LoginRateLimiter(max_attempts=8, window_seconds=600)
