"""SQLite-backed user accounts, Argon2id password hashing, and revocable sessions."""

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Iterator
import uuid

from argon2 import PasswordHasher, Type
from argon2.exceptions import VerifyMismatchError
from pydantic import BaseModel, ConfigDict, Field

from revora.security import ActionScope

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_DEFAULT_SCOPES: list[ActionScope] = ["read", "run", "cancel", "publish"]
_SESSION_TTL_SECONDS = 7 * 24 * 60 * 60
_RATE_LIMIT_MAX_FAILURES = 5
_RATE_LIMIT_WINDOW_SECONDS = 60.0


class AuthError(ValueError):
    """Base error for account registration, login, and session operations."""


class DuplicateEmailError(AuthError):
    """Raised when registering an email that already exists."""


class InvalidCredentialsError(AuthError):
    """Raised on invalid email or password (always generic externally)."""


class RateLimitExceededError(AuthError):
    """Raised when login attempts exceed the configured rate limit."""

    def __init__(self, retry_after_seconds: int) -> None:
        super().__init__("Too many failed login attempts. Please try again later.")
        self.retry_after_seconds = retry_after_seconds


class AccountRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    account_id: str
    email: str
    scopes: list[ActionScope] = Field(default_factory=lambda: list(_DEFAULT_SCOPES))
    created_at: str


class SessionRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    account: AccountRecord
    csrf_token: str
    expires_at: str


def normalize_email(raw_email: str) -> str:
    cleaned = raw_email.strip().lower()
    if not cleaned or len(cleaned) > 254 or not _EMAIL_RE.match(cleaned):
        raise AuthError("Please enter a valid email address.")
    return cleaned


def validate_password(password: str) -> str:
    if len(password) < 8:
        raise AuthError("Password must be at least 8 characters long.")
    if len(password.encode("utf-8")) > 256:
        raise AuthError("Password is too long.")
    return password


def _hash_session_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class AuthStore:
    """SQLite WAL store for accounts, Argon2id hashes, revocable sessions, and rate limits."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._hasher = PasswordHasher(type=Type.ID)
        self._failed_attempts: dict[tuple[str, str], list[float]] = defaultdict(list)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    account_id TEXT PRIMARY KEY,
                    email TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    scopes_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS auth_sessions (
                    session_token_hash TEXT PRIMARY KEY,
                    account_id TEXT NOT NULL,
                    csrf_token TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                """
            )

    def register_account(
        self,
        *,
        email: str,
        password: str,
        scopes: list[ActionScope] | None = None,
    ) -> AccountRecord:
        normalized = normalize_email(email)
        validate_password(password)
        pw_hash = self._hasher.hash(password)
        account_id = f"acct-{uuid.uuid4().hex[:12]}"
        now = _utc_now().isoformat()
        assigned_scopes = list(scopes) if scopes is not None else list(_DEFAULT_SCOPES)
        import json

        try:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO accounts (account_id, email, password_hash, scopes_json, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (account_id, normalized, pw_hash, json.dumps(assigned_scopes), now),
                )
        except sqlite3.IntegrityError as exc:
            raise DuplicateEmailError("An account with this email already exists.") from exc

        return AccountRecord(
            account_id=account_id,
            email=normalized,
            scopes=assigned_scopes,
            created_at=now,
        )

    def _check_rate_limit(self, key: tuple[str, str]) -> None:
        now = time.monotonic()
        cutoff = now - _RATE_LIMIT_WINDOW_SECONDS
        recent = [ts for ts in self._failed_attempts.get(key, []) if ts > cutoff]
        self._failed_attempts[key] = recent
        if len(recent) >= _RATE_LIMIT_MAX_FAILURES:
            retry_after = max(1, int(_RATE_LIMIT_WINDOW_SECONDS - (now - recent[0])))
            raise RateLimitExceededError(retry_after)

    def _record_failure(self, key: tuple[str, str]) -> None:
        self._failed_attempts[key].append(time.monotonic())

    def _clear_failures(self, key: tuple[str, str]) -> None:
        self._failed_attempts.pop(key, None)

    def authenticate_password(
        self,
        *,
        email: str,
        password: str,
        client_ip: str = "unknown",
    ) -> AccountRecord:
        import json

        normalized = email.strip().lower()
        rate_key = (client_ip, normalized)
        self._check_rate_limit(rate_key)

        if not normalized or not password:
            self._record_failure(rate_key)
            raise InvalidCredentialsError("Invalid email or password.")

        with self._connect() as conn:
            row = conn.execute(
                "SELECT account_id, email, password_hash, scopes_json, created_at FROM accounts WHERE email = ?",
                (normalized,),
            ).fetchone()

        if row is None:
            # Perform dummy hash verification to avoid timing oracle on non-existent emails.
            try:
                self._hasher.verify(
                    "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHR2YWx1ZQ$AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                    password,
                )
            except Exception:
                pass
            self._record_failure(rate_key)
            raise InvalidCredentialsError("Invalid email or password.")

        try:
            self._hasher.verify(row["password_hash"], password)
        except (VerifyMismatchError, Exception) as exc:
            self._record_failure(rate_key)
            raise InvalidCredentialsError("Invalid email or password.") from exc

        self._clear_failures(rate_key)
        return AccountRecord(
            account_id=row["account_id"],
            email=row["email"],
            scopes=json.loads(row["scopes_json"]),
            created_at=row["created_at"],
        )

    def create_session(
        self,
        account: AccountRecord,
        *,
        rotate_existing_token: str | None = None,
        ttl_seconds: int = _SESSION_TTL_SECONDS,
    ) -> tuple[str, SessionRecord]:
        if rotate_existing_token:
            self.revoke_session(rotate_existing_token)

        raw_token = secrets.token_urlsafe(32)
        token_hash = _hash_session_token(raw_token)
        csrf_token = secrets.token_urlsafe(24)
        now = _utc_now()
        expires_at = (now + timedelta(seconds=ttl_seconds)).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO auth_sessions (session_token_hash, account_id, csrf_token, created_at, expires_at, revoked)
                VALUES (?, ?, ?, ?, ?, 0)
                """,
                (token_hash, account.account_id, csrf_token, now.isoformat(), expires_at),
            )
        return raw_token, SessionRecord(
            account=account,
            csrf_token=csrf_token,
            expires_at=expires_at,
        )

    def get_active_session(self, raw_token: str | None) -> SessionRecord | None:
        import json

        if not raw_token or not raw_token.strip():
            return None
        token_hash = _hash_session_token(raw_token.strip())
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT s.csrf_token, s.expires_at, s.revoked,
                       a.account_id, a.email, a.scopes_json, a.created_at
                FROM auth_sessions s
                JOIN accounts a ON a.account_id = s.account_id
                WHERE s.session_token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
        if row is None or int(row["revoked"]) != 0:
            return None
        expires_at = datetime.fromisoformat(row["expires_at"])
        if expires_at <= _utc_now():
            return None
        return SessionRecord(
            account=AccountRecord(
                account_id=row["account_id"],
                email=row["email"],
                scopes=json.loads(row["scopes_json"]),
                created_at=row["created_at"],
            ),
            csrf_token=row["csrf_token"],
            expires_at=row["expires_at"],
        )

    def revoke_session(self, raw_token: str | None) -> None:
        if not raw_token or not raw_token.strip():
            return
        token_hash = _hash_session_token(raw_token.strip())
        with self._connect() as conn:
            conn.execute(
                "UPDATE auth_sessions SET revoked = 1 WHERE session_token_hash = ?",
                (token_hash,),
            )

    @staticmethod
    def verify_csrf(session: SessionRecord, provided_csrf: str | None) -> bool:
        if not provided_csrf:
            return False
        return hmac.compare_digest(
            provided_csrf.encode("utf-8"), session.csrf_token.encode("utf-8")
        )
