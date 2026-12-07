"""Unified diff validation for Revora Phase 04."""

from __future__ import annotations

from pathlib import PurePosixPath
import re

from revora.ingest import (
    _BINARY_EXTENSIONS,
    contains_secret_content,
    is_secret_path,
    validate_repo_path,
)

_DIFF_GIT_RE = re.compile(r"^diff --git a/(.+) b/(.+)$")
_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")
_MODE_RE = re.compile(r"^(?:new file mode|deleted file mode|old mode|new mode)\s+(\d+)$")


class DiffValidationError(ValueError):
    """Raised when a unified diff fails size, format, path, or boundary validation."""


def _validate_patch_path(raw_path: str, *, role: str) -> str:
    if not raw_path or raw_path.startswith('"') or raw_path.endswith('"'):
        raise DiffValidationError(f"Unsupported or ambiguous {role} path: {raw_path!r}")
    # Strip optional git diff timestamp suffix after tab if present on ---/+++ lines
    clean = raw_path.split("\t", 1)[0]
    safe = validate_repo_path(clean)
    if safe is None:
        raise DiffValidationError(f"Unsafe {role} path rejected: {clean!r}")
    parts = PurePosixPath(safe).parts
    if parts and parts[0].lower() == ".git":
        raise DiffValidationError(f"Protected .git path rejected: {safe!r}")
    if is_secret_path(safe):
        raise DiffValidationError(f"Protected secret path rejected: {safe!r}")
    if PurePosixPath(safe).suffix.lower() in _BINARY_EXTENSIONS:
        raise DiffValidationError(f"Binary file extension rejected: {safe!r}")
    return safe


def _strip_prefix(header_path: str, prefix: str) -> str:
    clean = header_path.split("\t", 1)[0]
    if clean == "/dev/null":
        return "/dev/null"
    if not clean.startswith(prefix):
        raise DiffValidationError(
            f"Malformed diff header path {clean!r}; expected {prefix!r} prefix or /dev/null"
        )
    return clean[len(prefix) :]


def validate_unified_diff(diff_text: str, *, max_diff_bytes: int) -> list[str]:
    """Validate diff size, unified diff syntax, all paths, and protected boundaries."""
    raw_bytes = diff_text.encode("utf-8")
    if not raw_bytes:
        raise DiffValidationError("Diff must not be empty")
    if len(raw_bytes) > max_diff_bytes:
        raise DiffValidationError(
            f"Diff size {len(raw_bytes)} bytes exceeds maximum {max_diff_bytes} bytes"
        )

    lines = diff_text.splitlines()
    if any(line.startswith("GIT binary patch") or line.startswith("Binary files ") for line in lines):
        raise DiffValidationError("Binary diffs are not permitted")

    sections: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if line.startswith("diff --git "):
            if current:
                sections.append(current)
            current = [line]
        else:
            current.append(line)
    if current:
        sections.append(current)

    changed_paths: list[str] = []
    for section in sections:
        if not section:
            continue

        src_path: str | None = None
        dst_path: str | None = None
        rename_from: str | None = None
        rename_to: str | None = None
        old_header: str | None = None
        new_header: str | None = None
        has_hunk = False

        idx = 0
        if section[0].startswith("diff --git "):
            m = _DIFF_GIT_RE.match(section[0])
            if not m:
                raise DiffValidationError(f"Malformed diff --git header: {section[0]!r}")
            src_path = _validate_patch_path(m.group(1), role="source")
            dst_path = _validate_patch_path(m.group(2), role="destination")
            idx = 1

        while idx < len(section):
            line = section[idx]
            mode_match = _MODE_RE.match(line)
            if mode_match and mode_match.group(1) in ("120000", "160000"):
                raise DiffValidationError(
                    f"Unsupported special git mode {mode_match.group(1)} (symlink/submodule)"
                )
            if line.startswith("rename from "):
                rename_from = _validate_patch_path(line[len("rename from ") :], role="rename source")
            elif line.startswith("rename to "):
                rename_to = _validate_patch_path(line[len("rename to ") :], role="rename destination")
            elif line.startswith("--- "):
                stripped = _strip_prefix(line[4:], "a/")
                old_header = "/dev/null" if stripped == "/dev/null" else _validate_patch_path(stripped, role="old")
            elif line.startswith("+++ "):
                stripped = _strip_prefix(line[4:], "b/")
                new_header = "/dev/null" if stripped == "/dev/null" else _validate_patch_path(stripped, role="new")
            elif _HUNK_RE.match(line):
                has_hunk = True
            elif line.startswith("+") and not line.startswith("+++ "):
                if contains_secret_content(line[1:]):
                    raise DiffValidationError("Diff contains secret content in added lines")
            idx += 1

        is_pure_rename = rename_from is not None and rename_to is not None
        if not has_hunk and not is_pure_rename:
            raise DiffValidationError("Malformed unified diff: missing valid @@ hunk headers")

        if (old_header is None or new_header is None) and not is_pure_rename:
            raise DiffValidationError("Malformed unified diff: missing ---/+++ file headers")

        if src_path is not None and old_header is not None and old_header != "/dev/null":
            if old_header != src_path and old_header != rename_from:
                raise DiffValidationError(
                    f"Mismatched source path between diff --git ({src_path}) and --- ({old_header})"
                )
        if dst_path is not None and new_header is not None and new_header != "/dev/null":
            if new_header != dst_path and new_header != rename_to:
                raise DiffValidationError(
                    f"Mismatched destination path between diff --git ({dst_path}) and +++ ({new_header})"
                )

        if is_pure_rename:
            assert rename_to is not None
            changed_paths.append(rename_to)
        elif new_header is not None and new_header != "/dev/null":
            changed_paths.append(new_header)
        elif old_header is not None and old_header != "/dev/null":
            changed_paths.append(old_header)
        else:
            raise DiffValidationError("Unable to determine target path from diff section")

    if not changed_paths:
        raise DiffValidationError("Unified diff contained no valid file changes")

    return sorted(set(changed_paths))
