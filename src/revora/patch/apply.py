"""Disposable worktree patch application for Revora Phase 04."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import subprocess
import tempfile
import uuid

from revora.baseline import _rmtree_force
from revora.config import DiffSealConfig
from revora.ingest import _resolve_commit_sha
from revora.models import PatchRequest, PatchResult
from revora.patch.validate import DiffValidationError, validate_unified_diff


def _run_git_bytes(
    args: list[str],
    *,
    cwd: Path,
    timeout_seconds: int,
    stdin_bytes: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        input=stdin_bytes,
        capture_output=True,
        timeout=timeout_seconds,
        check=False,
    )


def _persist_artifact(result: PatchResult, artifact_dir: Path) -> PatchResult:
    artifact_dir.mkdir(parents=True, exist_ok=True)
    artifact_file = artifact_dir / "patch-result.json"
    saved = result.model_copy(update={"artifact_path": str(artifact_file)})
    artifact_file.write_text(saved.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return saved


def apply_patch_in_worktree(
    request: PatchRequest,
    config: DiffSealConfig,
    *,
    artifact_dir: Path | None = None,
    on_applied: Callable[[Path], None] | None = None,
) -> PatchResult:
    """Validate diff, verify expected base SHA, check and apply in a disposable worktree."""
    patch_bytes = request.diff_text.encode("utf-8")
    diff_size = len(patch_bytes)
    effective_max = (
        request.max_diff_bytes if request.max_diff_bytes is not None else config.max_diff_bytes
    )

    run_id = uuid.uuid4().hex[:12]
    retained_dir = (
        artifact_dir.resolve()
        if artifact_dir is not None
        else (Path(config.evidence_root) / f"patch-{run_id}").resolve()
    )

    try:
        changed_paths = validate_unified_diff(request.diff_text, max_diff_bytes=effective_max)
    except DiffValidationError as exc:
        return _persist_artifact(
            PatchResult(
                status="rejected",
                failure_stage="validation",
                rejection_reason=str(exc),
                expected_base_sha=request.expected_base_sha,
                diff_size_bytes=diff_size,
                worktree_cleaned=True,
            ),
            retained_dir,
        )

    repo_dir = Path(request.repo_path).resolve()
    if not repo_dir.is_dir():
        return _persist_artifact(
            PatchResult(
                status="rejected",
                failure_stage="repo_error",
                rejection_reason=f"Repository directory not found: {repo_dir}",
                expected_base_sha=request.expected_base_sha,
                diff_size_bytes=diff_size,
                changed_paths=changed_paths,
                worktree_cleaned=True,
            ),
            retained_dir,
        )

    try:
        actual_base_sha = _resolve_commit_sha(repo_dir, request.target_ref, config.timeout_seconds)
    except Exception as exc:
        return _persist_artifact(
            PatchResult(
                status="rejected",
                failure_stage="repo_error",
                rejection_reason=str(exc),
                expected_base_sha=request.expected_base_sha,
                diff_size_bytes=diff_size,
                changed_paths=changed_paths,
                worktree_cleaned=True,
            ),
            retained_dir,
        )

    if actual_base_sha != request.expected_base_sha:
        return _persist_artifact(
            PatchResult(
                status="rejected",
                failure_stage="stale_base",
                rejection_reason=(
                    f"Stale base SHA: expected {request.expected_base_sha}, "
                    f"resolved {request.target_ref!r} to {actual_base_sha}"
                ),
                expected_base_sha=request.expected_base_sha,
                actual_base_sha=actual_base_sha,
                diff_size_bytes=diff_size,
                changed_paths=changed_paths,
                worktree_cleaned=True,
            ),
            retained_dir,
        )

    wt_parent = Path(tempfile.mkdtemp(prefix="diffseal-wt-"))
    worktree_dir = wt_parent / "worktree"

    try:
        add_proc = _run_git_bytes(
            ["worktree", "add", "--detach", str(worktree_dir), actual_base_sha],
            cwd=repo_dir,
            timeout_seconds=config.timeout_seconds,
        )
        if add_proc.returncode != 0:
            detail = add_proc.stderr.decode("utf-8", errors="replace").strip()
            return _persist_artifact(
                PatchResult(
                    status="rejected",
                    failure_stage="repo_error",
                    rejection_reason=f"Failed to create disposable worktree: {detail}",
                    expected_base_sha=request.expected_base_sha,
                    actual_base_sha=actual_base_sha,
                    diff_size_bytes=diff_size,
                    changed_paths=changed_paths,
                    worktree_cleaned=True,
                ),
                retained_dir,
            )

        check_proc = _run_git_bytes(
            ["apply", "--check", "-"],
            cwd=worktree_dir,
            timeout_seconds=config.timeout_seconds,
            stdin_bytes=patch_bytes,
        )
        if check_proc.returncode != 0:
            detail = check_proc.stderr.decode("utf-8", errors="replace").strip()
            return _persist_artifact(
                PatchResult(
                    status="rejected",
                    failure_stage="git_preflight",
                    rejection_reason=f"git apply --check failed: {detail}",
                    expected_base_sha=request.expected_base_sha,
                    actual_base_sha=actual_base_sha,
                    diff_size_bytes=diff_size,
                    changed_paths=changed_paths,
                    check_exit_code=check_proc.returncode,
                    worktree_cleaned=True,
                ),
                retained_dir,
            )

        apply_proc = _run_git_bytes(
            ["apply", "-"],
            cwd=worktree_dir,
            timeout_seconds=config.timeout_seconds,
            stdin_bytes=patch_bytes,
        )
        if apply_proc.returncode != 0:
            detail = apply_proc.stderr.decode("utf-8", errors="replace").strip()
            return _persist_artifact(
                PatchResult(
                    status="rejected",
                    failure_stage="git_apply",
                    rejection_reason=f"git apply failed: {detail}",
                    expected_base_sha=request.expected_base_sha,
                    actual_base_sha=actual_base_sha,
                    diff_size_bytes=diff_size,
                    changed_paths=changed_paths,
                    check_exit_code=0,
                    apply_exit_code=apply_proc.returncode,
                    worktree_cleaned=True,
                ),
                retained_dir,
            )

        diff_proc = _run_git_bytes(
            ["diff"],
            cwd=worktree_dir,
            timeout_seconds=config.timeout_seconds,
        )
        resulting_diff = diff_proc.stdout.decode("utf-8", errors="replace")

        if on_applied is not None:
            on_applied(worktree_dir)

        return _persist_artifact(
            PatchResult(
                status="ok",
                expected_base_sha=request.expected_base_sha,
                actual_base_sha=actual_base_sha,
                diff_size_bytes=diff_size,
                changed_paths=changed_paths,
                check_exit_code=0,
                apply_exit_code=0,
                resulting_diff=resulting_diff,
                worktree_cleaned=True,
            ),
            retained_dir,
        )
    finally:
        _run_git_bytes(
            ["worktree", "remove", "--force", str(worktree_dir)],
            cwd=repo_dir,
            timeout_seconds=config.timeout_seconds,
        )
        _run_git_bytes(
            ["worktree", "prune"],
            cwd=repo_dir,
            timeout_seconds=config.timeout_seconds,
        )
        _rmtree_force(wt_parent)
