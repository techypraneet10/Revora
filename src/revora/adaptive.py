"""Phase 10 adaptive repair: failure normalization, repeated-diff detection, and routing."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

from revora.baseline import DockerIsolationBackend, IsolationBackend
from revora.config import DiffSealConfig
from revora.ingest import _resolve_commit_sha
from revora.models import AttemptRecord, PatchRequest, RepairLoopRequest
from revora.patchproof import PatchProofManifest, verify_patch_proof
from revora.provider import (
    ProviderResponseError,
    RepairProvider,
    ScriptedRepairProvider,
    validate_provider_candidate,
)

FailureCategory = Literal[
    "assertion_mismatch",
    "exception_crash",
    "syntax_or_collection",
    "patch_rejected",
    "tampered_tests",
    "timeout",
    "other",
]
RouteAction = Literal[
    "retry_with_feedback",
    "terminate_resolved",
    "terminate_repeated_diff",
    "terminate_repeated_failure",
    "terminate_budget_exhausted",
]


class RoutingDecision(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    attempt: int = Field(..., ge=1)
    action: RouteAction
    failure_category: FailureCategory | None = None
    diff_hash: str | None = None
    reason: str


class AdaptiveRepairResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal[
        "resolved",
        "terminated_repeated_diff",
        "terminated_repeated_failure",
        "budget_exhausted",
    ]
    issue_id: str
    base_sha: str
    attempts_used: int = Field(..., ge=0)
    max_attempts: int = Field(..., ge=1)
    decisions: list[RoutingDecision] = Field(default_factory=list)
    winning_patch: str | None = None
    last_manifest: PatchProofManifest | None = None
    evidence_dir: str


def normalize_failure(manifest: PatchProofManifest) -> tuple[FailureCategory, str]:
    """Normalize a PatchProofManifest failure into a canonical category and signature."""
    if manifest.status == "tampered_tests":
        return "tampered_tests", "tampered_tests"
    if manifest.status == "patch_rejected":
        return "patch_rejected", f"patch_rejected:{manifest.detail or ''}"
    if manifest.candidate_outcome == "timeout":
        return "timeout", "timeout"
    if manifest.candidate_outcome == "setup_or_collection_error":
        return "syntax_or_collection", f"collection:{manifest.detail or ''}"
    detail = (manifest.detail or "").lower()
    if "assertionerror" in detail or "assert" in detail or manifest.status == "failed":
        return "assertion_mismatch", f"failed:{manifest.candidate_exit_code}:{manifest.detail or ''}"
    if "error" in detail or "exception" in detail:
        return "exception_crash", f"exception:{manifest.detail or ''}"
    return "other", f"other:{manifest.status}:{manifest.detail or ''}"


def run_adaptive_repair(
    request: RepairLoopRequest,
    config: DiffSealConfig,
    *,
    evidence_dir: Path | None = None,
    provider: RepairProvider | None = None,
    backend: IsolationBackend | None = None,
) -> AdaptiveRepairResult:
    """Run bounded adaptive repair using PatchProof verification and duplicate/loop guards."""
    max_attempts = (
        request.max_attempts if request.max_attempts is not None else config.max_repair_attempts
    )
    active_provider = provider or ScriptedRepairProvider()
    active_backend = backend or DockerIsolationBackend(config.runtime_image)

    run_id = uuid.uuid4().hex[:12]
    root_ev = (
        evidence_dir.resolve()
        if evidence_dir is not None
        else (Path(config.evidence_root) / f"adaptive-{run_id}").resolve()
    )
    root_ev.mkdir(parents=True, exist_ok=True)
    repo_dir = Path(request.repo_path).resolve()
    base_sha = _resolve_commit_sha(repo_dir, request.target_ref, config.timeout_seconds)

    seen_diff_hashes: set[str] = set()
    seen_failure_sigs: dict[str, int] = {}
    previous_attempts: list[AttemptRecord] = []
    decisions: list[RoutingDecision] = []
    last_manifest: PatchProofManifest | None = None

    for attempt_num in range(1, max_attempts + 1):
        raw_cand = active_provider.generate_candidate(
            request=request,
            base_sha=base_sha,
            attempt=attempt_num,
            previous_attempts=previous_attempts,
            config=config,
        )
        try:
            cand = validate_provider_candidate(raw_cand)
        except ProviderResponseError as exc:
            sig = f"provider_invalid:{exc}"
            seen_failure_sigs[sig] = seen_failure_sigs.get(sig, 0) + 1
            previous_attempts.append(
                AttemptRecord(attempt=attempt_num, outcome="provider_invalid", reason=str(exc))
            )
            if seen_failure_sigs[sig] >= 2:
                decisions.append(
                    RoutingDecision(
                        attempt=attempt_num,
                        action="terminate_repeated_failure",
                        failure_category="other",
                        reason="Repeated malformed provider output",
                    )
                )
                return AdaptiveRepairResult(
                    status="terminated_repeated_failure",
                    issue_id=request.issue_id,
                    base_sha=base_sha,
                    attempts_used=attempt_num,
                    max_attempts=max_attempts,
                    decisions=decisions,
                    last_manifest=last_manifest,
                    evidence_dir=str(root_ev),
                )
            action: RouteAction = (
                "terminate_budget_exhausted" if attempt_num == max_attempts else "retry_with_feedback"
            )
            decisions.append(
                RoutingDecision(
                    attempt=attempt_num,
                    action=action,
                    failure_category="other",
                    reason=str(exc),
                )
            )
            continue

        norm_diff = "\n".join(line.rstrip() for line in cand.diff_text.strip().splitlines())
        diff_hash = hashlib.sha256(norm_diff.encode("utf-8")).hexdigest()[:16]

        if diff_hash in seen_diff_hashes:
            decisions.append(
                RoutingDecision(
                    attempt=attempt_num,
                    action="terminate_repeated_diff",
                    diff_hash=diff_hash,
                    reason=f"Candidate {cand.candidate_id} produced repeated diff hash {diff_hash}",
                )
            )
            return AdaptiveRepairResult(
                status="terminated_repeated_diff",
                issue_id=request.issue_id,
                base_sha=base_sha,
                attempts_used=attempt_num,
                max_attempts=max_attempts,
                decisions=decisions,
                last_manifest=last_manifest,
                evidence_dir=str(root_ev),
            )
        seen_diff_hashes.add(diff_hash)

        patch_req = PatchRequest(
            repo_path=str(repo_dir),
            expected_base_sha=base_sha,
            target_ref=request.target_ref,
            diff_text=cand.diff_text,
        )
        manifest = verify_patch_proof(
            patch_req,
            config,
            pytest_args=request.pytest_args,
            evidence_dir=root_ev / f"attempt-{attempt_num}",
            backend=active_backend,
        )
        last_manifest = manifest

        if manifest.status == "verified":
            decisions.append(
                RoutingDecision(
                    attempt=attempt_num,
                    action="terminate_resolved",
                    diff_hash=diff_hash,
                    reason=f"Candidate {cand.candidate_id} verified by PatchProof",
                )
            )
            return AdaptiveRepairResult(
                status="resolved",
                issue_id=request.issue_id,
                base_sha=base_sha,
                attempts_used=attempt_num,
                max_attempts=max_attempts,
                decisions=decisions,
                winning_patch=cand.diff_text,
                last_manifest=manifest,
                evidence_dir=str(root_ev),
            )

        category, sig = normalize_failure(manifest)
        seen_failure_sigs[sig] = seen_failure_sigs.get(sig, 0) + 1
        previous_attempts.append(
            AttemptRecord(
                attempt=attempt_num,
                candidate_id=cand.candidate_id,
                provider_name=cand.provider_name,
                model_name=cand.model_name,
                outcome="verification_failed",
                reason=f"{category}: {manifest.detail or manifest.status}",
            )
        )

        if seen_failure_sigs[sig] >= 2:
            decisions.append(
                RoutingDecision(
                    attempt=attempt_num,
                    action="terminate_repeated_failure",
                    failure_category=category,
                    diff_hash=diff_hash,
                    reason=f"Repeated failure signature ({sig}); stopping retries",
                )
            )
            return AdaptiveRepairResult(
                status="terminated_repeated_failure",
                issue_id=request.issue_id,
                base_sha=base_sha,
                attempts_used=attempt_num,
                max_attempts=max_attempts,
                decisions=decisions,
                last_manifest=manifest,
                evidence_dir=str(root_ev),
            )

        decisions.append(
            RoutingDecision(
                attempt=attempt_num,
                action=(
                    "terminate_budget_exhausted"
                    if attempt_num == max_attempts
                    else "retry_with_feedback"
                ),
                failure_category=category,
                diff_hash=diff_hash,
                reason=f"Routed {category} failure",
            )
        )

    return AdaptiveRepairResult(
        status="budget_exhausted",
        issue_id=request.issue_id,
        base_sha=base_sha,
        attempts_used=max_attempts,
        max_attempts=max_attempts,
        decisions=decisions,
        last_manifest=last_manifest,
        evidence_dir=str(root_ev),
    )
