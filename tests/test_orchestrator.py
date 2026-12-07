"""Phase 11 durable orchestration tests: crash/restart recovery and outbox idempotency."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import pytest

from revora.baseline import ExecutionOutput
from revora.config import DiffSealConfig
from revora.models import RepairLoopRequest
from revora.orchestrator import DurableStore, OutboxEvent, SimulatedCrashError, run_durable_job
from revora.planning import build_issue_plan
from revora.provider import ScriptedRepairProvider


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


def _create_totals_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "orch_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")
    shutil.copytree(Path("fixtures/totals-discount/src"), repo / "src")
    shutil.copytree(Path("fixtures/totals-discount/tests"), repo / "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Commit totals fixture")
    return repo


class _FastBackend:
    def run_pytest(self, *, workspace_dir: Path, evidence_dir: Path, pytest_args: list[str], timeout_seconds: int) -> ExecutionOutput:
        src = (workspace_dir / "src" / "totals.py").read_text(encoding="utf-8")
        fixed = 'item["qty"] for item in items' in src
        (evidence_dir / "junit.xml").write_text(
            '<testsuite tests="1" failures="0" errors="0"><testcase classname="t" name="test_calculate_total_applies_discount_once"/></testsuite>'
            if fixed
            else '<testsuite tests="1" failures="1" errors="0"><testcase classname="t" name="test_calculate_total_applies_discount_once"><failure message="81 != 90"/></testcase></testsuite>',
            encoding="utf-8",
        )
        return ExecutionOutput(
            runtime_identity="orch-unit-rt",
            pytest_command=["pytest", *pytest_args],
            exit_code=0 if fixed else 1,
            timed_out=False,
            runner_error=None,
            stdout="ok" if fixed else "fail",
            stderr="",
        )


def test_crash_and_restart_resumes_from_checkpoint_without_duplicate_side_effects(tmp_path: Path):
    repo = _create_totals_repo(tmp_path)
    db_path = tmp_path / "diffseal.db"
    store = DurableStore(db_path)
    req = RepairLoopRequest(
        issue_id="totals-orch-001",
        title="calculate_total double-counts discount_pct",
        description="calculate_total applies discount_pct per item and again to subtotal.",
        repo_path=str(repo),
    )
    job = store.enqueue_job(req, job_id="job-crash-test")

    plan_calls = 0

    def tracked_plan(r, c):
        nonlocal plan_calls
        plan_calls += 1
        return build_issue_plan(r, c, cache_dir=tmp_path / "cache")

    dispatched: list[OutboxEvent] = []

    # Run 1: crashes right after 'planned' checkpoint commits
    with pytest.raises(SimulatedCrashError):
        run_durable_job(
            store,
            job.job_id,
            DiffSealConfig(),
            evidence_root=tmp_path / "ev",
            cache_dir=tmp_path / "cache",
            provider=ScriptedRepairProvider(),
            backend=_FastBackend(),
            crash_after_stage="planned",
            plan_fn=tracked_plan,
        )

    assert plan_calls == 1
    assert store.get_job(job.job_id).stage == "planned"
    assert store.drain_outbox(dispatched.append) == 1

    # Run 2: restart with a fresh DurableStore handle on same SQLite DB
    restarted_store = DurableStore(db_path)
    final_job = run_durable_job(
        restarted_store,
        job.job_id,
        DiffSealConfig(),
        evidence_root=tmp_path / "ev",
        cache_dir=tmp_path / "cache",
        provider=ScriptedRepairProvider(),
        backend=_FastBackend(),
        plan_fn=tracked_plan,
    )

    assert final_job.stage == "completed"
    # Planning was NOT re-executed after restart!
    assert plan_calls == 1
    # Outbox delivers only the remaining 2 events (repaired, completed), never duplicating 'planned'.
    assert restarted_store.drain_outbox(dispatched.append) == 2
    dedup_keys = [e.dedup_key for e in dispatched]
    assert len(dedup_keys) == len(set(dedup_keys)) == 3
