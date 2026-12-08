"""Allowlisted execution runtime registry for isolated version verification."""

from __future__ import annotations

from dataclasses import dataclass
import os


@dataclass(frozen=True)
class RuntimeSpec:
    """Allowlisted verification runtime entry for a target language."""

    language: str
    runtime_id: str
    image: str | None
    configured: bool
    notes: str = ""


_OPTIONAL_RUNTIME_ENV: dict[str, tuple[str, str]] = {
    "java": ("java-isolated-docker", "REVORA_JAVA_RUNTIME_IMAGE"),
    "javascript": ("javascript-isolated-docker", "REVORA_JS_RUNTIME_IMAGE"),
    "typescript": ("typescript-isolated-docker", "REVORA_TS_RUNTIME_IMAGE"),
    "go": ("go-isolated-docker", "REVORA_GO_RUNTIME_IMAGE"),
    "rust": ("rust-isolated-docker", "REVORA_RUST_RUNTIME_IMAGE"),
}


def get_runtime_spec(language: str, *, python_image: str) -> RuntimeSpec:
    """Look up an allowlisted isolated runtime for the given language."""
    normalized = language.strip().lower() or "python"
    if normalized == "python":
        return RuntimeSpec(
            language="python",
            runtime_id="python-pytest-docker",
            image=python_image,
            configured=True,
            notes="Hardened Python 3.12 + pytest runner (--network=none, --read-only).",
        )

    if normalized in _OPTIONAL_RUNTIME_ENV:
        runtime_id, env_var = _OPTIONAL_RUNTIME_ENV[normalized]
        configured_image = os.environ.get(env_var, "").strip()
        if configured_image:
            return RuntimeSpec(
                language=normalized,
                runtime_id=runtime_id,
                image=configured_image,
                configured=True,
                notes=f"Configured via {env_var}.",
            )
        return RuntimeSpec(
            language=normalized,
            runtime_id=runtime_id,
            image=None,
            configured=False,
            notes=f"No isolated execution runtime is configured for {normalized} ({env_var} unset).",
        )

    return RuntimeSpec(
        language=normalized,
        runtime_id="unsupported",
        image=None,
        configured=False,
        notes=f"Language {normalized!r} is not in the allowlisted execution runtime registry.",
    )
