"""Phase 05 minimal repair loop tests: scripted provider, 3 fixtures, exhaustion, and JUnit guards."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from revora import cli
from revora.baseline import DockerIsolationBackend, ExecutionOutput, RuntimeUnavailableError
from revora.config import DiffSealConfig
from revora.models import RepairLoopRequest, RepairLoopResult
from revora.provider import ScriptedRepairProvider
from revora.repair import run_repair_loop


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _create_fixture_git_repo(tmp_path: Path, fixture_name: str) -> tuple[Path, str]:
    repo = tmp_path / f"{fixture_name}_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")

    src_fixture = Path("fixtures") / fixture_name
    shutil.copytree(src_fixture / "src", repo / "src")
    shutil.copytree(src_fixture / "tests", repo / "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", f"Commit {fixture_name} fixture")
    return repo, _git(repo, "rev-parse", "HEAD")


def _docker_available() -> bool:
    try:
        DockerIsolationBackend("diffseal-runner:py312").resolve_runtime_identity(timeout_seconds=5)
        return True
    except RuntimeUnavailableError:
        return False


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon or diffseal-runner:py312 unavailable")
@pytest.mark.parametrize(
    ("fixture_name", "expected_failed_test"),
    [
        ("csv-blank-date", "test_export_csv_allows_blank_date"),
        ("pagination-boundary", "test_paginate_includes_boundary_item"),
        ("totals-discount", "test_calculate_total_applies_discount_once"),
    ],
)
def test_repair_loop_resolves_all_three_fixtures_in_real_docker(
    tmp_path: Path,
    capsys,
    fixture_name: str,
    expected_failed_test: str,
):
    repo, base_sha = _create_fixture_git_repo(tmp_path, fixture_name)
    provider = ScriptedRepairProvider()
    evidence_dir = tmp_path / f"{fixture_name}_evidence"

    req_file = tmp_path / f"{fixture_name}_req.json"
    req_file.write_text(
        json.dumps(
            {
                "issue_id": f"{fixture_name}-001",
                "title": f"Fix {fixture_name}",
                "description": f"Repair the authored {fixture_name} defect.",
                "repo_path": str(repo),
                "target_ref": "HEAD",
            }
        ),
        encoding="utf-8",
    )

    exit_code = cli.main(
        ["repair", "--input", str(req_file), "--evidence-dir", str(evidence_dir)],
        provider=provider,
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    result = RepairLoopResult.model_validate_json(captured.out)
    assert result.status == "resolved"
    assert result.base_sha == base_sha
    assert result.runtime_identity is not None and result.runtime_identity.startswith("sha256:")
    assert result.baseline_outcome == "reproduced_failure"
    assert result.baseline_exit_code == 1
    assert result.baseline_failed_tests == [expected_failed_test]
    assert result.attempts_used == 1
    assert result.attempts[0].outcome == "resolved"
    assert result.attempts[0].pytest_exit_code == 0
    assert result.attempts[0].junit_valid is True
    assert result.winning_patch is not None
    assert result.artifact_path is not None and Path(result.artifact_path).is_file()
    assert provider.call_count == 1
    assert provider.observed_base_shas == [base_sha]
    assert "repair_resolved" in captured.err


class _FakeUnitBackend:
    """In-memory backend for unit-testing provider validation, retries, and JUnit guards."""

    def __init__(self, *, omit_junit_on_verify: bool = False) -> None:
        self.calls = 0
        self.omit_junit_on_verify = omit_junit_on_verify

    def run_pytest(
        self,
        *,
        workspace_dir: Path,
        evidence_dir: Path,
        pytest_args: list[str],
        timeout_seconds: int,
    ) -> ExecutionOutput:
        self.calls += 1
        junit_file = evidence_dir / "junit.xml"
        if self.calls == 1:
            junit_file.write_text(
                '<testsuite tests="2" failures="1" errors="0">'
                '<testcase classname="tests.test_totals" name="test_calculate_total_without_discount"/>'
                '<testcase classname="tests.test_totals" name="test_calculate_total_applies_discount_once">'
                '<failure message="assert 81.0 == 90.0">81.0 != 90.0</failure>'
                "</testcase></testsuite>",
                encoding="utf-8",
            )
            return ExecutionOutput(
                runtime_identity="unit-fake-runtime",
                pytest_command=["pytest", *pytest_args],
                exit_code=1,
                timed_out=False,
                runner_error=None,
                stdout="1 failed, 1 passed",
                stderr="",
            )

        if not self.omit_junit_on_verify:
            junit_file.write_text(
                '<testsuite tests="2" failures="1" errors="0">'
                '<testcase classname="tests.test_totals" name="test_calculate_total_without_discount"/>'
                '<testcase classname="tests.test_totals" name="test_calculate_total_applies_discount_once">'
                '<failure message="still failing">still wrong</failure>'
                "</testcase></testsuite>",
                encoding="utf-8",
            )
            return ExecutionOutput(
                runtime_identity="unit-fake-runtime",
                pytest_command=["pytest", *pytest_args],
                exit_code=1,
                timed_out=False,
                runner_error=None,
                stdout="1 failed, 1 passed",
                stderr="",
            )

        # Simulate missing JUnit even with exit_code=0 (must NEVER resolve!).
        return ExecutionOutput(
            runtime_identity="unit-fake-runtime",
            pytest_command=["pytest", *pytest_args],
            exit_code=0,
            timed_out=False,
            runner_error=None,
            stdout="no junit",
            stderr="",
        )


def test_malformed_provider_output_rejected_before_git_and_exhausts_at_limit(tmp_path: Path, capsys):
    repo, base_sha = _create_fixture_git_repo(tmp_path, "totals-discount")
    wrong_but_valid_diff = (
        "diff --git a/src/totals.py b/src/totals.py\n"
        "--- a/src/totals.py\n"
        "+++ b/src/totals.py\n"
        "@@ -4,4 +4,4 @@ def calculate_total(items: list[dict[str, float]], discount_pct: float = 0.0) ->\n"
        "     factor = 1.0 - (discount_pct / 100.0)\n"
        "     # Bug: applies discount per item and then again to the subtotal.\n"
        "-    subtotal = sum(item[\"price\"] * item[\"qty\"] * factor for item in items)\n"
        "+    subtotal = sum(item[\"price\"] * item[\"qty\"] * factor for item in items)  # still buggy\n"
        "     return round(subtotal * factor, 2)\n"
    )
    provider = ScriptedRepairProvider(
        scripted_sequence=[
            {"candidate_id": "bad-1", "diff_text": ""},  # malformed / missing fields
            {
                "candidate_id": "wrong-2",
                "provider_name": "fake",
                "model_name": "scripted",
                "diagnosis": "comment only",
                "diff_text": wrong_but_valid_diff,
                "summary": "does not fix bug",
            },
            {
                "candidate_id": "should-never-be-called",
                "provider_name": "fake",
                "model_name": "scripted",
                "diagnosis": "unused",
                "diff_text": wrong_but_valid_diff,
                "summary": "unused",
            },
        ]
    )
    backend = _FakeUnitBackend()
    req_file = tmp_path / "exhaust_req.json"
    req_file.write_text(
        json.dumps(
            {
                "issue_id": "totals-exhaust-001",
                "title": "Fix totals",
                "description": "Test retry exhaustion",
                "repo_path": str(repo),
                "max_attempts": 2,
            }
        ),
        encoding="utf-8",
    )

    exit_code = cli.main(
        ["repair", "--input", str(req_file), "--evidence-dir", str(tmp_path / "exhaust_ev")],
        provider=provider,
        backend=backend,
    )
    captured = capsys.readouterr()

    assert exit_code == 2
    result = RepairLoopResult.model_validate_json(captured.out)
    assert result.status == "exhausted"
    assert result.max_attempts == 2
    assert result.attempts_used == 2
    assert provider.call_count == 2
    assert provider.observed_base_shas == [base_sha, base_sha]
    assert result.attempts[0].outcome == "provider_invalid"
    assert result.attempts[0].patch_status is None
    assert result.attempts[1].outcome == "verification_failed"
    assert result.attempts[1].patch_status == "ok"
    assert result.artifact_path is not None and Path(result.artifact_path).is_file()
    assert "repair_exhausted" in captured.err


def test_missing_junit_cannot_produce_resolved_status(tmp_path: Path):
    repo, _ = _create_fixture_git_repo(tmp_path, "totals-discount")
    provider = ScriptedRepairProvider()
    backend = _FakeUnitBackend(omit_junit_on_verify=True)
    req = RepairLoopRequest(
        issue_id="totals-discount-missing-junit",
        title="Fix totals",
        description="Verify missing JUnit never resolves",
        repo_path=str(repo),
        max_attempts=1,
    )

    result = run_repair_loop(
        req,
        DiffSealConfig(),
        evidence_dir=tmp_path / "no_junit_ev",
        provider=provider,
        backend=backend,
    )
    assert result.status == "exhausted"
    assert result.attempts[0].outcome == "verification_error"
    assert result.attempts[0].junit_valid is False
