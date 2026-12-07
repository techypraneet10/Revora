"""Phase 10 adaptive repair tests: failure routing, repeated-diff, repeated-failure, budget."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

from revora.adaptive import run_adaptive_repair
from revora.baseline import ExecutionOutput
from revora.config import DiffSealConfig
from revora.models import RepairLoopRequest
from revora.provider import ScriptedRepairProvider, _DEFAULT_FIXTURE_DIFFS


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


def _create_totals_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "adaptive_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")
    shutil.copytree(Path("fixtures/totals-discount/src"), repo / "src")
    shutil.copytree(Path("fixtures/totals-discount/tests"), repo / "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Commit totals fixture")
    return repo


class _AdaptiveFakeBackend:
    """Fast deterministic backend simulating baseline fail -> candidate fail or pass."""

    def __init__(self, *, pass_on_diff_substring: str | None = None) -> None:
        self.pass_sub = pass_on_diff_substring

    def run_pytest(
        self,
        *,
        workspace_dir: Path,
        evidence_dir: Path,
        pytest_args: list[str],
        timeout_seconds: int,
    ) -> ExecutionOutput:
        totals_src = (workspace_dir / "src" / "totals.py").read_text(encoding="utf-8")
        junit_file = evidence_dir / "junit.xml"
        if self.pass_sub and self.pass_sub in totals_src:
            junit_file.write_text(
                '<testsuite tests="1" failures="0" errors="0">'
                '<testcase classname="tests.test_totals" name="test_calculate_total_applies_discount_once"/>'
                "</testsuite>",
                encoding="utf-8",
            )
            return ExecutionOutput(
                runtime_identity="adaptive-unit-rt",
                pytest_command=["pytest", *pytest_args],
                exit_code=0,
                timed_out=False,
                runner_error=None,
                stdout="1 passed",
                stderr="",
            )

        junit_file.write_text(
            '<testsuite tests="1" failures="1" errors="0">'
            '<testcase classname="tests.test_totals" name="test_calculate_total_applies_discount_once">'
            '<failure message="assert 81.0 == 90.0">81.0 != 90.0</failure>'
            "</testcase></testsuite>",
            encoding="utf-8",
        )
        return ExecutionOutput(
            runtime_identity="adaptive-unit-rt",
            pytest_command=["pytest", *pytest_args],
            exit_code=1,
            timed_out=False,
            runner_error=None,
            stdout="1 failed",
            stderr="",
        )


def test_adaptive_routes_recoverable_failure_to_resolution(tmp_path: Path):
    repo = _create_totals_repo(tmp_path)
    _, valid_diff, _ = _DEFAULT_FIXTURE_DIFFS["totals-discount"]
    wrong_diff = valid_diff.replace(
        '+    subtotal = sum(item["price"] * item["qty"] for item in items)',
        '+    subtotal = sum(item["price"] * item["qty"] * factor for item in items)  # wrong',
    )
    provider = ScriptedRepairProvider(
        scripted_sequence=[
            {
                "candidate_id": "c1",
                "provider_name": "fake",
                "model_name": "scripted",
                "diagnosis": "first try",
                "diff_text": wrong_diff,
                "summary": "wrong",
            },
            {
                "candidate_id": "c2",
                "provider_name": "fake",
                "model_name": "scripted",
                "diagnosis": "fixed",
                "diff_text": valid_diff,
                "summary": "fix",
            },
        ]
    )
    req = RepairLoopRequest(
        issue_id="adapt-1",
        title="totals bug",
        description="discount double counted",
        repo_path=str(repo),
        max_attempts=3,
    )
    res = run_adaptive_repair(
        req,
        DiffSealConfig(),
        evidence_dir=tmp_path / "ev1",
        provider=provider,
        backend=_AdaptiveFakeBackend(pass_on_diff_substring='item["qty"] for item in items'),
    )
    assert res.status == "resolved"
    assert res.attempts_used == 2
    assert provider.call_count == 2
    assert res.decisions[0].action == "retry_with_feedback"
    assert res.decisions[0].failure_category == "assertion_mismatch"
    assert res.decisions[1].action == "terminate_resolved"


def test_adaptive_terminates_on_repeated_diff_without_extra_provider_call(tmp_path: Path):
    repo = _create_totals_repo(tmp_path)
    _, valid_diff, _ = _DEFAULT_FIXTURE_DIFFS["totals-discount"]
    wrong_diff = valid_diff.replace(
        '+    subtotal = sum(item["price"] * item["qty"] for item in items)',
        '+    subtotal = sum(item["price"] * item["qty"] * factor for item in items)  # wrong',
    )
    cand = {
        "candidate_id": "dup",
        "provider_name": "fake",
        "model_name": "scripted",
        "diagnosis": "dup",
        "diff_text": wrong_diff,
        "summary": "dup",
    }
    provider = ScriptedRepairProvider(scripted_sequence=[cand, cand, cand])
    req = RepairLoopRequest(
        issue_id="adapt-dup",
        title="totals bug",
        description="discount double counted",
        repo_path=str(repo),
        max_attempts=5,
    )
    res = run_adaptive_repair(
        req,
        DiffSealConfig(),
        evidence_dir=tmp_path / "ev_dup",
        provider=provider,
        backend=_AdaptiveFakeBackend(),
    )
    assert res.status == "terminated_repeated_diff"
    assert res.attempts_used == 2
    assert provider.call_count == 2
    assert res.decisions[-1].action == "terminate_repeated_diff"


def test_adaptive_budget_exhaustion_stops_at_max_attempts(tmp_path: Path):
    repo = _create_totals_repo(tmp_path)
    _, valid_diff, _ = _DEFAULT_FIXTURE_DIFFS["totals-discount"]
    wrong_a = valid_diff.replace(
        "factor = 1.0 - (discount_pct / 100.0)",
        "nonexistent_context_line = 123",
    )
    wrong_b = valid_diff.replace(
        '+    subtotal = sum(item["price"] * item["qty"] for item in items)',
        '+    subtotal = sum(item["price"] * item["qty"] * factor for item in items)  # try 2',
    )
    provider = ScriptedRepairProvider(
        scripted_sequence=[
            {
                "candidate_id": "try-1",
                "provider_name": "fake",
                "model_name": "scripted",
                "diagnosis": "attempt 1",
                "diff_text": wrong_a,
                "summary": "try 1",
            },
            {
                "candidate_id": "try-2",
                "provider_name": "fake",
                "model_name": "scripted",
                "diagnosis": "attempt 2",
                "diff_text": wrong_b,
                "summary": "try 2",
            },
            {
                "candidate_id": "never-called-3",
                "provider_name": "fake",
                "model_name": "scripted",
                "diagnosis": "unused",
                "diff_text": valid_diff,
                "summary": "unused",
            },
        ]
    )
    req = RepairLoopRequest(
        issue_id="adapt-budget",
        title="totals bug",
        description="discount double counted",
        repo_path=str(repo),
        max_attempts=2,
    )
    res = run_adaptive_repair(
        req,
        DiffSealConfig(),
        evidence_dir=tmp_path / "ev_budget",
        provider=provider,
        backend=_AdaptiveFakeBackend(),
    )
    assert res.status == "budget_exhausted"
    assert res.attempts_used == 2
    assert provider.call_count == 2
    assert res.decisions[-1].action == "terminate_budget_exhausted"
