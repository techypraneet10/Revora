"""Phase 05 bounded repair loop orchestrator."""

from __future__ import annotations

from pathlib import Path
import tempfile
import uuid

from revora.baseline import (
    DockerIsolationBackend,
    IsolationBackend,
    RuntimeUnavailableError,
    _rmtree_force,
    classify_outcome,
    parse_junit_xml,
    stage_committed_tree,
)
from revora.config import DiffSealConfig
from revora.ingest import (
    _resolve_commit_sha,
    contains_secret_content,
    is_binary_content,
    is_secret_path,
    validate_repo_path,
)
from revora.models import (
    AttemptRecord,
    BaselineOutcome,
    JUnitSummary,
    PatchRequest,
    RepairLoopRequest,
    RepairLoopResult,
)
from revora.patch.apply import apply_patch_in_worktree
from revora.provider import (
    ProviderResponseError,
    RepairProvider,
    ScriptedRepairProvider,
    validate_provider_candidate,
)


def _stage_candidate_worktree(worktree_dir: Path, staging_dir: Path) -> None:
    """Copy eligible non-.git, non-secret, non-binary files from applied worktree to staging_dir."""
    root = worktree_dir.resolve()
    staging_root = staging_dir.resolve()
    for item in root.rglob("*"):
        if not item.is_file() or item.is_symlink():
            continue
        rel = item.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        safe_path = validate_repo_path(rel)
        if safe_path is None or is_secret_path(safe_path):
            continue
        raw_bytes = item.read_bytes()
        if is_binary_content(safe_path, raw_bytes):
            continue
        if contains_secret_content(raw_bytes.decode("utf-8")):
            continue
        dest = (staging_root / safe_path).resolve()
        if staging_root not in dest.parents:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw_bytes)


def _run_isolated_suite(
    *,
    staging_dir: Path,
    evidence_dir: Path,
    pytest_args: list[str],
    timeout_seconds: int,
    backend: IsolationBackend,
) -> tuple[str, int | None, BaselineOutcome, JUnitSummary]:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    exec_out = backend.run_pytest(
        workspace_dir=staging_dir,
        evidence_dir=evidence_dir,
        pytest_args=pytest_args,
        timeout_seconds=timeout_seconds,
    )
    (evidence_dir / "stdout.log").write_text(exec_out.stdout, encoding="utf-8")
    (evidence_dir / "stderr.log").write_text(exec_out.stderr, encoding="utf-8")

    junit = parse_junit_xml(evidence_dir / "junit.xml")
    if exec_out.timed_out and not junit.valid:
        junit = JUnitSummary(
            valid=False,
            validation_error="Execution timed out; complete JUnit XML was not produced",
        )
    outcome = classify_outcome(
        exit_code=exec_out.exit_code,
        timed_out=exec_out.timed_out,
        runner_error=exec_out.runner_error,
        junit=junit,
    )
    return exec_out.runtime_identity, exec_out.exit_code, outcome, junit


def _persist_loop_artifact(result: RepairLoopResult, evidence_dir: Path) -> RepairLoopResult:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    artifact_file = evidence_dir / "repair-result.json"
    saved = result.model_copy(update={"artifact_path": str(artifact_file)})
    artifact_file.write_text(saved.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return saved


def run_repair_loop(
    request: RepairLoopRequest,
    config: DiffSealConfig,
    *,
    evidence_dir: Path | None = None,
    provider: RepairProvider | None = None,
    backend: IsolationBackend | None = None,
) -> RepairLoopResult:
    """Run baseline verification and bounded repair attempts against a pinned commit SHA."""
    max_attempts = (
        request.max_attempts if request.max_attempts is not None else config.max_repair_attempts
    )
    timeout = (
        request.timeout_seconds if request.timeout_seconds is not None else config.timeout_seconds
    )
    active_provider = provider or ScriptedRepairProvider()
    active_backend = backend or DockerIsolationBackend(config.runtime_image)

    run_id = uuid.uuid4().hex[:12]
    root_evidence = (
        evidence_dir.resolve()
        if evidence_dir is not None
        else (Path(config.evidence_root) / f"repair-{run_id}").resolve()
    )
    root_evidence.mkdir(parents=True, exist_ok=True)

    repo_dir = Path(request.repo_path).resolve()
    if not repo_dir.is_dir():
        return _persist_loop_artifact(
            RepairLoopResult(
                status="runner_error",
                issue_id=request.issue_id,
                max_attempts=max_attempts,
                attempts_used=0,
                evidence_dir=str(root_evidence),
                error_detail=f"Repository directory not found: {repo_dir}",
            ),
            root_evidence,
        )

    try:
        base_sha = _resolve_commit_sha(repo_dir, request.target_ref, timeout)
    except Exception as exc:
        return _persist_loop_artifact(
            RepairLoopResult(
                status="runner_error",
                issue_id=request.issue_id,
                max_attempts=max_attempts,
                attempts_used=0,
                evidence_dir=str(root_evidence),
                error_detail=str(exc),
            ),
            root_evidence,
        )

    # Phase 03 baseline against exact pinned base_sha.
    baseline_work = Path(tempfile.mkdtemp(prefix="diffseal-base-"))
    baseline_evidence = root_evidence / "baseline"
    try:
        stage_committed_tree(repo_dir, base_sha, baseline_work, timeout)
        runtime_identity, base_exit, base_outcome, base_junit = _run_isolated_suite(
            staging_dir=baseline_work,
            evidence_dir=baseline_evidence,
            pytest_args=request.pytest_args,
            timeout_seconds=timeout,
            backend=active_backend,
        )
    except RuntimeUnavailableError as exc:
        return _persist_loop_artifact(
            RepairLoopResult(
                status="runner_error",
                issue_id=request.issue_id,
                base_sha=base_sha,
                max_attempts=max_attempts,
                attempts_used=0,
                evidence_dir=str(root_evidence),
                error_detail=str(exc),
            ),
            root_evidence,
        )
    finally:
        _rmtree_force(baseline_work)

    baseline_failed_tests = [
        c.name for c in base_junit.cases if c.outcome in ("failed", "error")
    ]
    if base_outcome != "reproduced_failure" or not base_junit.valid or not baseline_failed_tests:
        return _persist_loop_artifact(
            RepairLoopResult(
                status="baseline_not_reproduced",
                issue_id=request.issue_id,
                base_sha=base_sha,
                runtime_identity=runtime_identity,
                max_attempts=max_attempts,
                attempts_used=0,
                baseline_outcome=base_outcome,
                baseline_exit_code=base_exit,
                baseline_failed_tests=baseline_failed_tests,
                evidence_dir=str(root_evidence),
                error_detail=(
                    f"Baseline outcome was {base_outcome!r} (expected 'reproduced_failure' with valid JUnit)"
                ),
            ),
            root_evidence,
        )

    attempts: list[AttemptRecord] = []
    for attempt_num in range(1, max_attempts + 1):
        attempt_dir = root_evidence / f"attempt-{attempt_num}"
        attempt_dir.mkdir(parents=True, exist_ok=True)

        raw_candidate = active_provider.generate_candidate(
            request=request,
            base_sha=base_sha,
            attempt=attempt_num,
            previous_attempts=list(attempts),
            config=config,
        )
        try:
            candidate = validate_provider_candidate(raw_candidate)
        except ProviderResponseError as exc:
            attempts.append(
                AttemptRecord(
                    attempt=attempt_num,
                    outcome="provider_invalid",
                    reason=str(exc),
                    evidence_dir=str(attempt_dir),
                )
            )
            continue

        verify_holder: dict[str, object] = {}

        def _verify_in_worktree(worktree_dir: Path) -> None:
            cand_stage = Path(tempfile.mkdtemp(prefix="diffseal-cand-"))
            try:
                _stage_candidate_worktree(worktree_dir, cand_stage)
                _, v_exit, v_outcome, v_junit = _run_isolated_suite(
                    staging_dir=cand_stage,
                    evidence_dir=attempt_dir / "verify",
                    pytest_args=request.pytest_args,
                    timeout_seconds=timeout,
                    backend=active_backend,
                )
                verify_holder["exit_code"] = v_exit
                verify_holder["outcome"] = v_outcome
                verify_holder["junit"] = v_junit
            finally:
                _rmtree_force(cand_stage)

        patch_req = PatchRequest(
            repo_path=str(repo_dir),
            expected_base_sha=base_sha,
            target_ref=request.target_ref,
            diff_text=candidate.diff_text,
        )
        patch_res = apply_patch_in_worktree(
            patch_req,
            config,
            artifact_dir=attempt_dir / "patch",
            on_applied=_verify_in_worktree,
        )

        if patch_res.status != "ok":
            attempts.append(
                AttemptRecord(
                    attempt=attempt_num,
                    candidate_id=candidate.candidate_id,
                    provider_name=candidate.provider_name,
                    model_name=candidate.model_name,
                    outcome="patch_rejected",
                    reason=patch_res.rejection_reason or "Patch rejected",
                    patch_status=patch_res.status,
                    patch_failure_stage=patch_res.failure_stage,
                    evidence_dir=str(attempt_dir),
                )
            )
            continue

        v_exit = verify_holder.get("exit_code")
        v_outcome = verify_holder.get("outcome")
        v_junit = verify_holder.get("junit")
        assert isinstance(v_junit, JUnitSummary)

        passed_names = {c.name for c in v_junit.cases if c.outcome == "passed"}
        missing_baseline_tests = [
            name for name in baseline_failed_tests if name not in passed_names
        ]

        if (
            v_outcome == "passed"
            and v_exit == 0
            and v_junit.valid
            and v_junit.errors == 0
            and v_junit.failed == 0
            and v_junit.total > 0
            and not missing_baseline_tests
        ):
            attempts.append(
                AttemptRecord(
                    attempt=attempt_num,
                    candidate_id=candidate.candidate_id,
                    provider_name=candidate.provider_name,
                    model_name=candidate.model_name,
                    outcome="resolved",
                    reason=f"All {v_junit.passed} tests passed in isolated verification",
                    patch_status="ok",
                    pytest_exit_code=v_exit,
                    verification_outcome=v_outcome,
                    junit_valid=v_junit.valid,
                    evidence_dir=str(attempt_dir),
                )
            )
            return _persist_loop_artifact(
                RepairLoopResult(
                    status="resolved",
                    issue_id=request.issue_id,
                    base_sha=base_sha,
                    runtime_identity=runtime_identity,
                    max_attempts=max_attempts,
                    attempts_used=attempt_num,
                    baseline_outcome=base_outcome,
                    baseline_exit_code=base_exit,
                    baseline_failed_tests=baseline_failed_tests,
                    attempts=attempts,
                    winning_patch=patch_res.resulting_diff,
                    winning_candidate_id=candidate.candidate_id,
                    evidence_dir=str(root_evidence),
                ),
                root_evidence,
            )

        if not v_junit.valid or v_outcome in ("setup_or_collection_error", "timeout", "runner_error"):
            att_outcome = "verification_error"
            reason = (
                v_junit.validation_error
                or f"Verification error: outcome={v_outcome}, exit_code={v_exit}"
            )
        elif missing_baseline_tests:
            att_outcome = "verification_failed"
            reason = f"Baseline regression test(s) did not pass: {missing_baseline_tests}"
        else:
            att_outcome = "verification_failed"
            reason = f"Verification failed: {v_junit.failed} failed, exit_code={v_exit}"

        attempts.append(
            AttemptRecord(
                attempt=attempt_num,
                candidate_id=candidate.candidate_id,
                provider_name=candidate.provider_name,
                model_name=candidate.model_name,
                outcome=att_outcome,
                reason=reason,
                patch_status="ok",
                pytest_exit_code=v_exit if isinstance(v_exit, int) else None,
                verification_outcome=v_outcome,
                junit_valid=v_junit.valid,
                evidence_dir=str(attempt_dir),
            )
        )

    return _persist_loop_artifact(
        RepairLoopResult(
            status="exhausted",
            issue_id=request.issue_id,
            base_sha=base_sha,
            runtime_identity=runtime_identity,
            max_attempts=max_attempts,
            attempts_used=len(attempts),
            baseline_outcome=base_outcome,
            baseline_exit_code=base_exit,
            baseline_failed_tests=baseline_failed_tests,
            attempts=attempts,
            evidence_dir=str(root_evidence),
            error_detail=f"Retry limit ({max_attempts}) exhausted without a passing repair",
        ),
        root_evidence,
    )
