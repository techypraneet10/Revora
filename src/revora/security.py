"""Phase 12 security hardening: policy enforcement, auth/authz, and secret redaction."""

from __future__ import annotations

from collections.abc import Sequence
import hmac
from pathlib import Path
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

_REDACTION_PATTERNS = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), False),
    (re.compile(r"AKIA[0-9A-Z]{16}"), False),
    (re.compile(r"ghp_[A-Za-z0-9]{10,}"), False),
    (re.compile(r"sk-[A-Za-z0-9]{10,}"), False),
    (re.compile(r"DIFFSEAL_TEST_SECRET_[A-Za-z0-9_]+"), False),
    (re.compile(r"REVORA_TEST_SECRET_[A-Za-z0-9_]+"), False),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"), True),
    (re.compile(r"(?i)((?:api_key|token|secret|password)\s*[=:]\s*)([^\s,;\"']+)"), True),
)

ActionScope = Literal["read", "run", "cancel", "publish"]


class SecurityPolicyError(PermissionError):
    """Raised when an authentication, authorization, or path policy check fails."""


class Principal(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    subject: str
    scopes: list[ActionScope] = Field(default_factory=list)


def redact_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Redact known credential patterns and explicit secret strings from text."""
    out = text
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "[REDACTED]")
    for pattern, has_group in _REDACTION_PATTERNS:
        if has_group:
            out = pattern.sub(r"\1[REDACTED]", out)
        else:
            out = pattern.sub("[REDACTED]", out)
    return out


def sanitize_artifact(obj: object, extra_secrets: Sequence[str] = ()) -> object:
    """Recursively redact secrets across dict/list/string artifact structures."""
    if isinstance(obj, str):
        return redact_secrets(obj, extra_secrets)
    if isinstance(obj, list):
        return [sanitize_artifact(item, extra_secrets) for item in obj]
    if isinstance(obj, dict):
        return {k: sanitize_artifact(v, extra_secrets) for k, v in obj.items()}
    return obj


def authenticate_token(
    provided_token: str | None,
    token_registry: dict[str, Principal],
) -> Principal:
    """Authenticate a bearer token using constant-time comparison."""
    if not provided_token or not provided_token.strip():
        raise SecurityPolicyError("Missing authentication token")
    for expected_token, principal in token_registry.items():
        if hmac.compare_digest(provided_token.encode("utf-8"), expected_token.encode("utf-8")):
            return principal
    raise SecurityPolicyError("Invalid authentication token")


def authorize_action(principal: Principal, action: ActionScope) -> None:
    """Enforce least-privilege scope checks before privileged actions."""
    if action not in principal.scopes:
        raise SecurityPolicyError(
            f"Principal {principal.subject!r} lacks required scope {action!r}"
        )


def assert_safe_write_path(base_dir: Path, target_path: Path) -> Path:
    """Ensure target_path resolves strictly inside base_dir."""
    root = base_dir.resolve()
    resolved = target_path.resolve()
    if resolved == root or root not in resolved.parents:
        raise SecurityPolicyError(
            f"Write path {target_path} escapes allowed directory {base_dir}"
        )
    return resolved
