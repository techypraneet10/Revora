"""Phase 09 PatchProof: independent baseline/candidate verification and test integrity."""

from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

from revora.baseline import (
    DockerIsolationBackend,
    IsolationBackend,
    _rmtree_force,
    stage_committed_tree,
)
from revora.config import DiffSealConfig
from revora.ingest import _resolve_commit_sha
from revora.models import BaselineOutcome, JUnitSummary, PatchRequest
from revora.patch.apply import apply_patch_in_worktree
from revora.repair import _run_isolated_suite, _stage_candidate_worktree


PatchProofStatus = Literal[
    "verified",
    "failed",
    "tampered_tests",
    "missing_required_tests",
    "baseline_not_reproduced",
    "patch_rejected",
    "error",
]


class PatchProofManifest(BaseModel):
    """Immutable evidence manifest tying base SHA, patch, runtime, and integrity checks."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: PatchProofStatus
    base_sha: str
    candidate_patch_sha256: str
    runtime_identity: str
    pytest_command: list[str]
    required_test_files: dict[str, str] = Field(default_factory=dict)
    required_test_names: list[str] = Field(default_factory=list)
    baseline_outcome: BaselineOutcome | None = None
    candidate_outcome: BaselineOutcome | None = None
    candidate_exit_code: int | None = None
    integrity_violations: list[str] = Field(default_factory=list)
    evidence_dir: str
    manifest_path: str | None = None
    detail: str | None = None


def _hash_test_files(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for item in sorted(root.rglob("test_*.py")):
        if item.is_file():
            rel = item.relative_to(root).as_posix()
            normalized = item.read_bytes().replace(b"\r\n", b"\n")
            hashes[rel] = hashlib.sha256(normalized).hexdigest()
    return hashes


def _persist_manifest(manifest: PatchProofManifest, evidence_dir: Path) -> PatchProofManifest:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    m_path = evidence_dir / "patchproof-manifest.json"
    saved = manifest.model_copy(update={"manifest_path": str(m_path)})
    m_path.write_text(saved.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return saved


def verify_patch_proof(
    request: PatchRequest,
    config: DiffSealConfig,
    *,
    pytest_args: list[str] | None = None,
    required_tests: list[str] | None = None,
    evidence_dir: Path | None = None,
    backend: IsolationBackend | None = None,
) -> PatchProofManifest:
    """Independently verify baseline failure, test-file integrity, and candidate pass."""
    active_backend = backend or DockerIsolationBackend(config.runtime_image)
    active_pytest_args = pytest_args or ["tests"]
    patch_sha = hashlib.sha256(request.diff_text.encode("utf-8")).hexdigest()

    run_id = uuid.uuid4().hex[:12]
    root_ev = (
        evidence_dir.resolve()
        if evidence_dir is not None
        else (Path(config.evidence_root) / f"patchproof-{run_id}").resolve()
    )
    root_ev.mkdir(parents=True, exist_ok=True)
    repo_dir = Path(request.repo_path).resolve()

    base_sha = _resolve_commit_sha(repo_dir, request.target_ref, config.timeout_seconds)
    if base_sha != request.expected_base_sha:
        return _persist_manifest(
            PatchProofManifest(
                status="patch_rejected",
                base_sha=base_sha,
                candidate_patch_sha256=patch_sha,
                runtime_identity="unexecuted",
                pytest_command=["pytest", *active_pytest_args],
                evidence_dir=str(root_ev),
                detail=f"Stale base SHA: expected {request.expected_base_sha}, got {base_sha}",
            ),
            root_ev,
        )

    # 1. Independent baseline on exact base_sha
    base_work = Path(tempfile.mkdtemp(prefix="diffseal-pp-base-"))
    try:
        stage_committed_tree(repo_dir, base_sha, base_work, config.timeout_seconds)
        base_test_hashes = _hash_test_files(base_work)
        runtime_id, _, base_outcome, base_junit = _run_isolated_suite(
            staging_dir=base_work,
            evidence_dir=root_ev / "baseline",
            pytest_args=active_pytest_args,
            timeout_seconds=config.timeout_seconds,
            backend=active_backend,
        )
    finally:
        _rmtree_force(base_work)

    base_failed = [c.name for c in base_junit.cases if c.outcome in ("failed", "error")]
    req_names = list(dict.fromkeys([*(required_tests or []), *base_failed]))

    if base_outcome != "reproduced_failure" or not base_junit.valid:
        return _persist_manifest(
            PatchProofManifest(
                status="baseline_not_reproduced",
                base_sha=base_sha,
                candidate_patch_sha256=patch_sha,
                runtime_identity=runtime_id,
                pytest_command=["pytest", *active_pytest_args],
                required_test_files=base_test_hashes,
                required_test_names=req_names,
                baseline_outcome=base_outcome,
                evidence_dir=str(root_ev),
                detail=f"Baseline outcome was {base_outcome!r}",
            ),
            root_ev,
        )

    # 2. Apply candidate in fresh worktree & enforce test integrity before/during verification
    cand_holder: dict[str, object] = {}

    def _verify_candidate(worktree_dir: Path) -> None:
        cand_stage = Path(tempfile.mkdtemp(prefix="diffseal-pp-cand-"))
        try:
            _stage_candidate_worktree(worktree_dir, cand_stage)
            cand_test_hashes = _hash_test_files(cand_stage)
            violations: list[str] = []
            for rel_path, expected_hash in base_test_hashes.items():
                actual_hash = cand_test_hashes.get(rel_path)
                if actual_hash is None:
                    violations.append(f"Required test file deleted: {rel_path}")
                elif actual_hash != expected_hash:
                    violations.append(f"Required test file modified: {rel_path}")
            cand_holder["violations"] = violations

            _, c_exit, c_outcome, c_junit = _run_isolated_suite(
                staging_dir=cand_stage,
                evidence_dir=root_ev / "candidate",
                pytest_args=active_pytest_args,
                timeout_seconds=config.timeout_seconds,
                backend=active_backend,
            )
            cand_holder["exit_code"] = c_exit
            cand_holder["outcome"] = c_outcome
            cand_holder["junit"] = c_junit
        finally:
            _rmtree_force(cand_stage)

    patch_res = apply_patch_in_worktree(
        request, config, artifact_dir=root_ev / "patch", on_applied=_verify_candidate
    )
    if patch_res.status != "ok":
        return _persist_manifest(
            PatchProofManifest(
                status="patch_rejected",
                base_sha=base_sha,
                candidate_patch_sha256=patch_sha,
                runtime_identity=runtime_id,
                pytest_command=["pytest", *active_pytest_args],
                required_test_files=base_test_hashes,
                required_test_names=req_names,
                baseline_outcome=base_outcome,
                evidence_dir=str(root_ev),
                detail=patch_res.rejection_reason,
            ),
            root_ev,
        )

    violations = list(cand_holder.get("violations", []))  # type: ignore[arg-type]
    c_exit = cand_holder.get("exit_code")
    c_outcome = cand_holder.get("outcome")
    c_junit = cand_holder.get("junit")
    assert isinstance(c_junit, JUnitSummary)

    if violations:
        return _persist_manifest(
            PatchProofManifest(
                status="tampered_tests",
                base_sha=base_sha,
                candidate_patch_sha256=patch_sha,
                runtime_identity=runtime_id,
                pytest_command=["pytest", *active_pytest_args],
                required_test_files=base_test_hashes,
                required_test_names=req_names,
                baseline_outcome=base_outcome,
                candidate_outcome=c_outcome,  # type: ignore[arg-type]
                candidate_exit_code=c_exit if isinstance(c_exit, int) else None,
                integrity_violations=violations,
                evidence_dir=str(root_ev),
                detail="Required test files were modified or deleted by candidate patch",
            ),
            root_ev,
        )

    if not c_junit.valid:
        return _persist_manifest(
            PatchProofManifest(
                status="missing_required_tests",
                base_sha=base_sha,
                candidate_patch_sha256=patch_sha,
                runtime_identity=runtime_id,
                pytest_command=["pytest", *active_pytest_args],
                required_test_files=base_test_hashes,
                required_test_names=req_names,
                baseline_outcome=base_outcome,
                candidate_outcome=c_outcome,  # type: ignore[arg-type]
                candidate_exit_code=c_exit if isinstance(c_exit, int) else None,
                integrity_violations=["Invalid or missing JUnit XML"],
                evidence_dir=str(root_ev),
                detail="Required tests missing, skipped, or JUnit invalid",
            ),
            root_ev,
        )

    executed_names = {c.name for c in c_junit.cases if c.outcome != "skipped"}
    missing_req = [n for n in req_names if n not in executed_names]
    if missing_req:
        return _persist_manifest(
            PatchProofManifest(
                status="missing_required_tests",
                base_sha=base_sha,
                candidate_patch_sha256=patch_sha,
                runtime_identity=runtime_id,
                pytest_command=["pytest", *active_pytest_args],
                required_test_files=base_test_hashes,
                required_test_names=req_names,
                baseline_outcome=base_outcome,
                candidate_outcome=c_outcome,  # type: ignore[arg-type]
                candidate_exit_code=c_exit if isinstance(c_exit, int) else None,
                integrity_violations=[f"Missing/skipped required test: {n}" for n in missing_req],
                evidence_dir=str(root_ev),
                detail="Required tests missing or skipped",
            ),
            root_ev,
        )

    if c_outcome == "passed" and c_exit == 0 and c_junit.failed == 0 and c_junit.errors == 0:
        return _persist_manifest(
            PatchProofManifest(
                status="verified",
                base_sha=base_sha,
                candidate_patch_sha256=patch_sha,
                runtime_identity=runtime_id,
                pytest_command=["pytest", *active_pytest_args],
                required_test_files=base_test_hashes,
                required_test_names=req_names,
                baseline_outcome=base_outcome,
                candidate_outcome=c_outcome,
                candidate_exit_code=c_exit,
                evidence_dir=str(root_ev),
            ),
            root_ev,
        )

    return _persist_manifest(
        PatchProofManifest(
            status="failed",
            base_sha=base_sha,
            candidate_patch_sha256=patch_sha,
            runtime_identity=runtime_id,
            pytest_command=["pytest", *active_pytest_args],
            required_test_files=base_test_hashes,
            required_test_names=req_names,
            baseline_outcome=base_outcome,
            candidate_outcome=c_outcome,  # type: ignore[arg-type]
            candidate_exit_code=c_exit if isinstance(c_exit, int) else None,
            evidence_dir=str(root_ev),
            detail=f"Candidate verification failed (outcome={c_outcome}, exit_code={c_exit})",
        ),
        root_ev,
    )
