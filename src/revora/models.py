"""Typed request and response models for Revora Phase 01."""

from __future__ import annotations

from typing import Literal
import re

from pydantic import BaseModel, ConfigDict, Field, field_validator

_FULL_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")


def _require_non_blank(value: str, field_name: str) -> str:
    if not value.strip():
        raise ValueError(f"{field_name} must not be blank")
    return value


class IssueRequest(BaseModel):
    """Validated issue repair request accepted by the Revora CLI."""

    model_config = ConfigDict(strict=True, extra="forbid")

    issue_id: str = Field(..., description="Unique identifier for the issue")
    title: str = Field(..., description="Short summary of the defect")
    description: str = Field(..., description="Plain-English description of the defect")
    repo_path: str = Field(..., description="Local path to the target repository")
    reproduction_command: str | None = Field(
        default=None, description="Optional command that reproduces the defect"
    )
    expected_behavior: str | None = Field(
        default=None, description="Optional description of expected behavior"
    )

    @field_validator("issue_id", "title", "description", "repo_path")
    @classmethod
    def _validate_required_non_blank(cls, value: str, info) -> str:
        return _require_non_blank(value, info.field_name)

    @field_validator("reproduction_command", "expected_behavior")
    @classmethod
    def _validate_optional_non_blank(cls, value: str | None, info) -> str | None:
        if value is not None:
            return _require_non_blank(value, info.field_name)
        return value


class RepairResponse(BaseModel):
    """Validated JSON response emitted by the Revora CLI."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["ok"] = "ok"
    request_id: str
    model_provider: str
    model_name: str
    diagnosis: str
    patch: str
    summary: str
    deterministic_hash: str

    @field_validator(
        "request_id",
        "model_provider",
        "model_name",
        "diagnosis",
        "patch",
        "summary",
        "deterministic_hash",
    )
    @classmethod
    def _validate_non_blank(cls, value: str, info) -> str:
        return _require_non_blank(value, info.field_name)


class RepoIngestRequest(BaseModel):
    """Validated repository ingestion request for Phase 02."""

    model_config = ConfigDict(strict=True, extra="forbid")

    repo_url: str = Field(..., description="Authorized HTTPS repository URL")
    ref: str = Field(default="HEAD", description="Branch, tag, or full commit SHA to pin")
    authorize: bool = Field(
        default=False,
        description="Explicit local user authorization for this repository target",
    )

    @field_validator("repo_url", "ref")
    @classmethod
    def _validate_non_blank_fields(cls, value: str, info) -> str:
        return _require_non_blank(value, info.field_name)


class InventoryEntry(BaseModel):
    """Single eligible, non-secret, non-binary file entry in a pinned snapshot."""

    model_config = ConfigDict(strict=True, extra="forbid")

    path: str
    size_bytes: int = Field(..., ge=0)
    sha256: str
    mode: str

    @field_validator("path", "sha256", "mode")
    @classmethod
    def _validate_entry_non_blank(cls, value: str, info) -> str:
        return _require_non_blank(value, info.field_name)


class RepoSnapshot(BaseModel):
    """Deterministic file inventory pinned to a single resolved commit SHA."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["ok"] = "ok"
    repo_identity: str
    requested_ref: str
    commit_sha: str
    snapshot_id: str
    inventory: list[InventoryEntry]
    excluded_counts: dict[str, int]

    @field_validator("repo_identity", "requested_ref", "commit_sha", "snapshot_id")
    @classmethod
    def _validate_snapshot_non_blank(cls, value: str, info) -> str:
        return _require_non_blank(value, info.field_name)


BaselineOutcome = Literal[
    "reproduced_failure",
    "passed",
    "setup_or_collection_error",
    "timeout",
    "runner_error",
]


class JUnitTestCase(BaseModel):
    """Single test case parsed from pytest JUnit XML."""

    model_config = ConfigDict(strict=True, extra="forbid")

    name: str
    classname: str = ""
    outcome: Literal["passed", "failed", "error", "skipped"]
    message: str | None = None
    details: str | None = None


class JUnitSummary(BaseModel):
    """Validated summary of pytest JUnit XML output."""

    model_config = ConfigDict(strict=True, extra="forbid")

    valid: bool
    total: int = Field(default=0, ge=0)
    passed: int = Field(default=0, ge=0)
    failed: int = Field(default=0, ge=0)
    errors: int = Field(default=0, ge=0)
    skipped: int = Field(default=0, ge=0)
    cases: list[JUnitTestCase] = Field(default_factory=list)
    validation_error: str | None = None


class BaselineRequest(BaseModel):
    """Validated baseline execution request for Phase 03."""

    model_config = ConfigDict(strict=True, extra="forbid")

    repo_url: str
    ref: str = "HEAD"
    authorize: bool = False
    pytest_args: list[str] = Field(default_factory=lambda: ["tests"])
    timeout_seconds: int | None = Field(default=None, ge=1, le=300)

    @field_validator("repo_url", "ref")
    @classmethod
    def _validate_baseline_non_blank(cls, value: str, info) -> str:
        return _require_non_blank(value, info.field_name)

    @field_validator("pytest_args")
    @classmethod
    def _validate_pytest_args(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("pytest_args must not be empty")
        for arg in value:
            if not arg.strip():
                raise ValueError("pytest_args entries must not be blank")
        return value


class BaselineResult(BaseModel):
    """Result contract for Phase 03 isolated baseline execution."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["ok", "error"]
    outcome: BaselineOutcome
    repo_identity: str
    commit_sha: str
    runtime_identity: str
    pytest_command: list[str]
    timeout_seconds: int
    pytest_exit_code: int | None = None
    network_disabled: bool = True
    junit: JUnitSummary
    evidence_dir: str
    stdout_path: str
    stderr_path: str
    junit_path: str | None = None
    workspace_cleaned: bool
    error_detail: str | None = None


PatchFailureStage = Literal[
    "validation",
    "stale_base",
    "git_preflight",
    "git_apply",
    "repo_error",
]


class PatchRequest(BaseModel):
    """Validated patch application request for Phase 04."""

    model_config = ConfigDict(strict=True, extra="forbid")

    repo_path: str
    expected_base_sha: str
    target_ref: str = "HEAD"
    diff_text: str
    max_diff_bytes: int | None = Field(default=None, ge=1, le=10_485_760)

    @field_validator("repo_path", "target_ref", "diff_text")
    @classmethod
    def _validate_patch_non_blank(cls, value: str, info) -> str:
        return _require_non_blank(value, info.field_name)

    @field_validator("expected_base_sha")
    @classmethod
    def _validate_full_sha(cls, value: str) -> str:
        if not _FULL_SHA_PATTERN.match(value):
            raise ValueError("expected_base_sha must be a 40-character lowercase hex commit SHA")
        return value


class PatchResult(BaseModel):
    """Reviewable result of Phase 04 patch validation and worktree application."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["ok", "rejected"]
    failure_stage: PatchFailureStage | None = None
    rejection_reason: str | None = None
    expected_base_sha: str
    actual_base_sha: str | None = None
    diff_size_bytes: int = Field(..., ge=0)
    changed_paths: list[str] = Field(default_factory=list)
    check_exit_code: int | None = None
    apply_exit_code: int | None = None
    resulting_diff: str | None = None
    artifact_path: str | None = None
    worktree_cleaned: bool = True


class RepairLoopRequest(BaseModel):
    """Validated Phase 05 bounded repair loop request."""

    model_config = ConfigDict(strict=True, extra="forbid")

    issue_id: str
    title: str
    description: str
    repo_path: str
    target_ref: str = "HEAD"
    pytest_args: list[str] = Field(default_factory=lambda: ["tests"])
    max_attempts: int | None = Field(default=None, ge=1, le=10)
    timeout_seconds: int | None = Field(default=None, ge=1, le=300)

    @field_validator("issue_id", "title", "description", "repo_path", "target_ref")
    @classmethod
    def _validate_repair_non_blank(cls, value: str, info) -> str:
        return _require_non_blank(value, info.field_name)

    @field_validator("pytest_args")
    @classmethod
    def _validate_repair_pytest_args(cls, value: list[str]) -> list[str]:
        if not value:
            raise ValueError("pytest_args must not be empty")
        for arg in value:
            if not arg.strip():
                raise ValueError("pytest_args entries must not be blank")
        return value


class ProviderCandidate(BaseModel):
    """Structured candidate patch response returned by a repair provider."""

    model_config = ConfigDict(strict=True, extra="forbid")

    candidate_id: str
    provider_name: str
    model_name: str
    diagnosis: str
    diff_text: str
    summary: str

    @field_validator(
        "candidate_id",
        "provider_name",
        "model_name",
        "diagnosis",
        "diff_text",
        "summary",
    )
    @classmethod
    def _validate_candidate_non_blank(cls, value: str, info) -> str:
        return _require_non_blank(value, info.field_name)


AttemptOutcome = Literal[
    "resolved",
    "provider_invalid",
    "patch_rejected",
    "verification_failed",
    "verification_error",
]


class AttemptRecord(BaseModel):
    """Per-attempt evidence record within a bounded repair loop."""

    model_config = ConfigDict(strict=True, extra="forbid")

    attempt: int = Field(..., ge=1)
    candidate_id: str | None = None
    provider_name: str | None = None
    model_name: str | None = None
    outcome: AttemptOutcome
    reason: str
    patch_status: Literal["ok", "rejected"] | None = None
    patch_failure_stage: PatchFailureStage | None = None
    pytest_exit_code: int | None = None
    verification_outcome: BaselineOutcome | None = None
    junit_valid: bool | None = None
    evidence_dir: str | None = None


RepairLoopStatus = Literal[
    "resolved",
    "exhausted",
    "baseline_not_reproduced",
    "runner_error",
]


class RepairLoopResult(BaseModel):
    """Final Phase 05 repair loop result and evidence summary."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: RepairLoopStatus
    issue_id: str
    base_sha: str | None = None
    runtime_identity: str | None = None
    max_attempts: int = Field(..., ge=1)
    attempts_used: int = Field(..., ge=0)
    baseline_outcome: BaselineOutcome | None = None
    baseline_exit_code: int | None = None
    baseline_failed_tests: list[str] = Field(default_factory=list)
    attempts: list[AttemptRecord] = Field(default_factory=list)
    winning_patch: str | None = None
    winning_candidate_id: str | None = None
    evidence_dir: str
    artifact_path: str | None = None
    error_detail: str | None = None


SymbolKind = Literal[
    "module",
    "class",
    "function",
    "method",
    "async_function",
    "async_method",
]


class SourceSpan(BaseModel):
    """1-indexed inclusive source line span."""

    model_config = ConfigDict(strict=True, extra="forbid")

    start_line: int = Field(..., ge=1)
    end_line: int = Field(..., ge=1)


class IndexedSymbol(BaseModel):
    """AST-extracted Python symbol unit."""

    model_config = ConfigDict(strict=True, extra="forbid")

    path: str
    name: str
    qualified_name: str
    kind: SymbolKind
    span: SourceSpan
    source_text: str


class IndexedImport(BaseModel):
    """AST-extracted Python import statement."""

    model_config = ConfigDict(strict=True, extra="forbid")

    path: str
    module: str
    names: list[str] = Field(default_factory=list)
    alias: str | None = None
    level: int = Field(default=0, ge=0)
    span: SourceSpan


class IndexParseError(BaseModel):
    """Observable syntax/parse failure for a single Python file."""

    model_config = ConfigDict(strict=True, extra="forbid")

    path: str
    error: str


class RepoIndex(BaseModel):
    """Revision-pinned Python repository index."""

    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: str = "1"
    repo_identity: str
    commit_sha: str
    indexed_files: list[str] = Field(default_factory=list)
    symbols: list[IndexedSymbol] = Field(default_factory=list)
    imports: list[IndexedImport] = Field(default_factory=list)
    parse_errors: list[IndexParseError] = Field(default_factory=list)


class SearchHit(BaseModel):
    """Single ranked BM25 search result."""

    model_config = ConfigDict(strict=True, extra="forbid")

    rank: int = Field(..., ge=1)
    score: float
    path: str
    qualified_name: str | None = None
    kind: SymbolKind | None = None
    span: SourceSpan


class SearchResult(BaseModel):
    """CLI/API output contract for Phase 06 repository search."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["ok"] = "ok"
    repo_identity: str
    commit_sha: str
    query: str
    top_k: int = Field(..., ge=1)
    cache_hit: bool
    cache_path: str
    indexed_file_count: int = Field(..., ge=0)
    symbol_count: int = Field(..., ge=0)
    parse_errors: list[IndexParseError] = Field(default_factory=list)
    hits: list[SearchHit] = Field(default_factory=list)
