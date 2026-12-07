"""Typed local configuration for Revora Phase 01."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal, Mapping

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


class ConfigError(ValueError):
    """Raised when DiffSeal configuration is missing, malformed, or invalid."""


class RevoraConfig(BaseModel):
    """Local CLI configuration independent of external provider credentials."""

    model_config = ConfigDict(strict=True, extra="forbid")

    model_provider: Literal["fake"] = Field(
        default="fake", description="Model provider identifier (Phase 01 supports 'fake' only)"
    )
    model_name: str = Field(
        default="diffseal-fake-v1", description="Model name used for repair synthesis"
    )
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(
        default="INFO", description="Structured log level emitted to stderr"
    )
    timeout_seconds: int = Field(
        default=30, ge=1, le=300, description="Execution timeout in seconds (1-300)"
    )
    network_disabled: bool = Field(
        default=True, description="Whether network access is disabled during verification"
    )
    authorized_repos: list[str] = Field(
        default_factory=list,
        description="Allowlisted HTTPS repository URLs authorized for ingestion",
    )
    runtime_image: str = Field(
        default="diffseal-runner:py312",
        description="Pinned container image used for isolated baseline execution",
    )
    evidence_root: str = Field(
        default=".diffseal-evidence",
        description="Directory where retained baseline execution evidence is stored",
    )
    max_diff_bytes: int = Field(
        default=262_144,
        ge=1,
        le=10_485_760,
        description="Maximum allowed unified diff size in bytes",
    )
    max_repair_attempts: int = Field(
        default=3,
        ge=1,
        le=10,
        description="Maximum bounded repair attempts per issue",
    )
    index_cache_root: str = Field(
        default=".diffseal-cache",
        description="Directory where SHA-keyed repository index caches are stored",
    )

    @field_validator("model_name", "runtime_image", "evidence_root", "index_cache_root")
    @classmethod
    def _validate_non_blank_strings(cls, value: str, info) -> str:
        if not value.strip():
            raise ValueError(f"{info.field_name} must not be blank")
        return value

    @field_validator("authorized_repos")
    @classmethod
    def _validate_authorized_repos(cls, value: list[str]) -> list[str]:
        for item in value:
            if not item.strip():
                raise ValueError("authorized_repos entries must not be blank")
        return value


DiffSealConfig = RevoraConfig


def _env_get(source_env: Mapping[str, str], suffix: str) -> tuple[str | None, str | None]:
    """Return (value, var_name) preferring REVORA_<suffix> and falling back to DIFFSEAL_<suffix>."""
    revora_key = f"REVORA_{suffix}"
    if revora_key in source_env:
        return source_env[revora_key], revora_key
    legacy_key = f"DIFFSEAL_{suffix}"
    if legacy_key in source_env:
        return source_env[legacy_key], legacy_key
    return None, None


def load_config(
    config_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> RevoraConfig:
    """Load and validate configuration from defaults, optional JSON file, and env overrides."""
    data: dict[str, object] = {}

    if config_path is not None:
        if not config_path.is_file():
            raise ConfigError(f"Configuration file not found: {config_path}")
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"Malformed JSON in configuration file {config_path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ConfigError("Configuration file root must be a JSON object")
        data.update(raw)

    source_env = os.environ if env is None else env
    for suffix, key in (
        ("MODEL_PROVIDER", "model_provider"),
        ("MODEL_NAME", "model_name"),
        ("LOG_LEVEL", "log_level"),
        ("RUNTIME_IMAGE", "runtime_image"),
        ("EVIDENCE_ROOT", "evidence_root"),
        ("INDEX_CACHE_ROOT", "index_cache_root"),
    ):
        val, _ = _env_get(source_env, suffix)
        if val is not None:
            data[key] = val

    for suffix, key in (
        ("TIMEOUT_SECONDS", "timeout_seconds"),
        ("MAX_DIFF_BYTES", "max_diff_bytes"),
        ("MAX_REPAIR_ATTEMPTS", "max_repair_attempts"),
    ):
        val, var_name = _env_get(source_env, suffix)
        if val is not None:
            try:
                data[key] = int(val)
            except ValueError as exc:
                raise ConfigError(f"{var_name} must be an integer, got {val!r}") from exc

    raw_repos, _ = _env_get(source_env, "AUTHORIZED_REPOS")
    if raw_repos is not None:
        data["authorized_repos"] = [
            entry.strip() for entry in raw_repos.split(",") if entry.strip()
        ]

    try:
        return RevoraConfig.model_validate(data)
    except ValidationError as exc:
        raise ConfigError(f"Invalid configuration: {exc}") from exc
