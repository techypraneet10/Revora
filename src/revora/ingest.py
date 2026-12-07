"""Phase 02 Git ingestion: HTTPS validation, authorization, revision pinning, and inventory."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
from typing import Protocol
from urllib.parse import urlsplit

from revora.config import DiffSealConfig
from revora.models import InventoryEntry, RepoIngestRequest, RepoSnapshot

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_SECRET_FILENAMES = {
    ".env",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".secrets",
}
_SECRET_EXTENSIONS = {".pem", ".key", ".p12", ".pfx", ".jks"}
_BINARY_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".bmp",
    ".ico",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".7z",
    ".whl",
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".pyc",
    ".pyo",
}
_SECRET_CONTENT_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"DIFFSEAL_TEST_SECRET_[A-Za-z0-9_]+"),
    re.compile(r"REVORA_TEST_SECRET_[A-Za-z0-9_]+"),
)


class UrlValidationError(ValueError):
    """Raised when a repository URL fails HTTPS/safety validation."""


class AuthorizationError(PermissionError):
    """Raised when a repository target is not authorized for ingestion."""


class IngestError(RuntimeError):
    """Raised when Git transport, ref resolution, or tree inspection fails."""


class GitTransport(Protocol):
    """Transport boundary for cloning/fetching a repository into a local bare/no-checkout dir."""

    def fetch_to_dir(
        self, repo_url: str, target_dir: Path, timeout_seconds: int
    ) -> None: ...


def _run_git(
    args: list[str],
    *,
    cwd: Path | None = None,
    timeout_seconds: int = 30,
) -> subprocess.CompletedProcess[bytes]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            ["git", "-c", "http.followRedirects=false", *args],
            cwd=str(cwd) if cwd is not None else None,
            env=env,
            capture_output=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise IngestError(f"Git operation timed out after {timeout_seconds}s") from exc
    except OSError as exc:
        raise IngestError(f"Failed to execute git: {exc}") from exc


class SubprocessGitTransport:
    """Production Git transport over HTTPS with redirects disabled and bounded execution."""

    def fetch_to_dir(
        self, repo_url: str, target_dir: Path, timeout_seconds: int
    ) -> None:
        result = _run_git(
            ["clone", "--bare", "--no-local", repo_url, str(target_dir)],
            timeout_seconds=timeout_seconds,
        )
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise IngestError(f"Git clone failed: {detail or 'unknown transport error'}")


def validate_https_url(url: str) -> tuple[str, str]:
    """Validate an HTTPS repository URL and return (canonical_identity, clean_url)."""
    candidate = url.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        raise UrlValidationError("Repository URL must be a non-empty string without whitespace")

    parsed = urlsplit(candidate)
    if parsed.scheme.lower() != "https":
        raise UrlValidationError(
            f"Unsupported URL scheme {parsed.scheme!r}; only 'https' is permitted"
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise UrlValidationError("Embedded credentials are not permitted in repository URLs")
    if parsed.query or parsed.fragment:
        raise UrlValidationError("Query strings and fragments are not permitted in repository URLs")
    if not parsed.hostname:
        raise UrlValidationError("Repository URL must include a valid hostname")

    try:
        port = parsed.port
    except ValueError as exc:
        raise UrlValidationError(f"Malformed port in repository URL: {exc}") from exc

    host = parsed.hostname.lower()
    netloc = host if port is None or port == 443 else f"{host}:{port}"

    raw_path = parsed.path.rstrip("/")
    if not raw_path or raw_path == "/":
        raise UrlValidationError("Repository URL must include a repository path")

    identity_path = raw_path[:-4] if raw_path.endswith(".git") else raw_path
    if not identity_path or identity_path == "/":
        raise UrlValidationError("Repository URL must include a repository path")

    canonical_identity = f"https://{netloc}{identity_path}"
    clean_url = f"https://{netloc}{raw_path}"
    return canonical_identity, clean_url


def check_authorization(
    repo_identity: str,
    config: DiffSealConfig,
    explicit_authorize: bool = False,
) -> None:
    """Verify repository authorization via local config allowlist or explicit user action."""
    if explicit_authorize:
        return

    normalized_allowlist: set[str] = set()
    for entry in config.authorized_repos:
        try:
            identity, _ = validate_https_url(entry)
        except UrlValidationError as exc:
            raise AuthorizationError(f"Invalid authorized_repos entry {entry!r}: {exc}") from exc
        normalized_allowlist.add(identity)

    if repo_identity not in normalized_allowlist:
        raise AuthorizationError(
            f"Repository {repo_identity} is not authorized; add it to authorized_repos or pass --authorize"
        )


def validate_repo_path(path: str) -> str | None:
    """Validate a tree path; return normalized POSIX path or None if unsafe."""
    if not path or "\x00" in path or "\\" in path:
        return None
    if path.startswith("/") or _DRIVE_RE.match(path):
        return None

    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None

    posix_path = PurePosixPath(*parts)
    if posix_path.is_absolute():
        return None
    return posix_path.as_posix()


def is_secret_path(path: str) -> bool:
    """Return True if the path matches a secret file pattern."""
    posix = PurePosixPath(path)
    name_lower = posix.name.lower()
    if name_lower in _SECRET_FILENAMES or name_lower.startswith(".env."):
        return True
    if posix.suffix.lower() in _SECRET_EXTENSIONS:
        return True
    if name_lower.startswith(("id_rsa", "id_ed25519")):
        return True
    if "secret" in name_lower or ("credentials" in name_lower and posix.suffix.lower() == ".json"):
        return True
    return False


def contains_secret_content(text: str) -> bool:
    """Return True if text contains known or synthetic secret markers."""
    return any(pattern.search(text) for pattern in _SECRET_CONTENT_PATTERNS)


def is_binary_content(path: str, raw_bytes: bytes) -> bool:
    """Return True if the file extension or content indicates binary data."""
    if PurePosixPath(path).suffix.lower() in _BINARY_EXTENSIONS:
        return True
    if b"\x00" in raw_bytes:
        return True
    try:
        raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def _resolve_commit_sha(repo_dir: Path, ref: str, timeout_seconds: int) -> str:
    result = _run_git(
        ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        cwd=repo_dir,
        timeout_seconds=timeout_seconds,
    )
    if result.returncode != 0:
        raise IngestError(f"Unable to resolve ref {ref!r} to a commit")
    sha = result.stdout.decode("utf-8", errors="replace").strip().lower()
    if not _FULL_SHA_RE.match(sha):
        raise IngestError(f"Resolved ref {ref!r} did not produce a valid 40-char commit SHA")
    return sha


def _list_tree_entries(
    repo_dir: Path, commit_sha: str, timeout_seconds: int
) -> list[tuple[str, str, str, str]]:
    result = _run_git(
        ["ls-tree", "-r", "-z", commit_sha],
        cwd=repo_dir,
        timeout_seconds=timeout_seconds,
    )
    if result.returncode != 0:
        raise IngestError(f"Failed to list tree for commit {commit_sha}")

    entries: list[tuple[str, str, str, str]] = []
    for raw_record in result.stdout.split(b"\x00"):
        if not raw_record:
            continue
        header_bytes, _, path_bytes = raw_record.partition(b"\t")
        header = header_bytes.decode("utf-8", errors="replace")
        path = path_bytes.decode("utf-8", errors="surrogateescape")
        mode, obj_type, obj_sha = header.split(" ", 2)
        entries.append((mode, obj_type, obj_sha, path))
    return entries


def _read_blob(repo_dir: Path, obj_sha: str, timeout_seconds: int) -> bytes:
    result = _run_git(
        ["cat-file", "blob", obj_sha],
        cwd=repo_dir,
        timeout_seconds=timeout_seconds,
    )
    if result.returncode != 0:
        raise IngestError(f"Failed to read git object {obj_sha}")
    return result.stdout


def _compute_snapshot_id(
    repo_identity: str, commit_sha: str, inventory: list[InventoryEntry]
) -> str:
    canonical = json.dumps(
        {
            "repo_identity": repo_identity,
            "commit_sha": commit_sha,
            "entries": [
                {"path": entry.path, "sha256": entry.sha256, "size_bytes": entry.size_bytes}
                for entry in inventory
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def ingest_repository(
    request: RepoIngestRequest,
    config: DiffSealConfig,
    *,
    transport: GitTransport | None = None,
) -> RepoSnapshot:
    """Validate, authorize, pin commit SHA, and build a deterministic, filtered inventory."""
    repo_identity, clean_url = validate_https_url(request.repo_url)
    check_authorization(repo_identity, config, explicit_authorize=request.authorize)

    active_transport = transport or SubprocessGitTransport()
    excluded_counts = {
        "unsafe_path": 0,
        "symlink_or_submodule": 0,
        "secret": 0,
        "binary": 0,
    }
    inventory: list[InventoryEntry] = []

    with tempfile.TemporaryDirectory(prefix="diffseal-ingest-") as tmp_root:
        repo_dir = Path(tmp_root) / "repo.git"
        active_transport.fetch_to_dir(clean_url, repo_dir, config.timeout_seconds)
        commit_sha = _resolve_commit_sha(repo_dir, request.ref, config.timeout_seconds)
        tree_entries = _list_tree_entries(repo_dir, commit_sha, config.timeout_seconds)

        for mode, obj_type, obj_sha, raw_path in tree_entries:
            if obj_type != "blob" or mode in ("120000", "160000"):
                excluded_counts["symlink_or_submodule"] += 1
                continue

            safe_path = validate_repo_path(raw_path)
            if safe_path is None:
                excluded_counts["unsafe_path"] += 1
                continue

            if is_secret_path(safe_path):
                excluded_counts["secret"] += 1
                continue

            raw_bytes = _read_blob(repo_dir, obj_sha, config.timeout_seconds)
            if is_binary_content(safe_path, raw_bytes):
                excluded_counts["binary"] += 1
                continue

            text_content = raw_bytes.decode("utf-8")
            if contains_secret_content(text_content):
                excluded_counts["secret"] += 1
                continue

            inventory.append(
                InventoryEntry(
                    path=safe_path,
                    size_bytes=len(raw_bytes),
                    sha256=hashlib.sha256(raw_bytes).hexdigest(),
                    mode=mode,
                )
            )

    inventory.sort(key=lambda entry: entry.path)
    snapshot_id = _compute_snapshot_id(repo_identity, commit_sha, inventory)

    return RepoSnapshot(
        status="ok",
        repo_identity=repo_identity,
        requested_ref=request.ref,
        commit_sha=commit_sha,
        snapshot_id=snapshot_id,
        inventory=inventory,
        excluded_counts=excluded_counts,
    )
