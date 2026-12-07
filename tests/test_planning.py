"""Phase 08 issue planning tests: concrete plan, malformed rejection, and ambiguity gate."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

from revora import cli
from revora.config import DiffSealConfig
from revora.models import RepairLoopRequest
from revora.planning import IssuePlan, build_issue_plan


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


def _create_totals_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "plan_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")
    shutil.copytree(Path("fixtures/totals-discount/src"), repo / "src")
    shutil.copytree(Path("fixtures/totals-discount/tests"), repo / "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Commit totals fixture")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_concrete_issue_produces_valid_grounded_plan(tmp_path: Path, capsys):
    repo, sha = _create_totals_repo(tmp_path)
    req_file = tmp_path / "plan_req.json"
    req_file.write_text(
        json.dumps(
            {
                "issue_id": "totals-plan-001",
                "title": "calculate_total double-counts discount_pct",
                "description": "calculate_total applies discount_pct per item and again to subtotal.",
                "repo_path": str(repo),
            }
        ),
        encoding="utf-8",
    )
    exit_code = cli.main(
        ["plan", "--input", str(req_file), "--cache-dir", str(tmp_path / "cache")]
    )
    captured = capsys.readouterr()
    assert exit_code == 0
    plan = IssuePlan.model_validate_json(captured.out)
    assert plan.status == "ready"
    assert plan.base_sha == sha
    assert "src/totals.py" in plan.edit_scope
    assert any("test_calculate_total_applies_discount_once" in t for t in plan.test_plan)


def test_ambiguous_issue_returns_needs_clarification(tmp_path: Path, capsys):
    repo, sha = _create_totals_repo(tmp_path)
    req_file = tmp_path / "ambig_req.json"
    req_file.write_text(
        json.dumps(
            {
                "issue_id": "totals-ambig-001",
                "title": "Fix the bug",
                "description": "Something is broken",
                "repo_path": str(repo),
            }
        ),
        encoding="utf-8",
    )
    exit_code = cli.main(
        ["plan", "--input", str(req_file), "--cache-dir", str(tmp_path / "cache")]
    )
    captured = capsys.readouterr()
    assert exit_code == 2
    plan = IssuePlan.model_validate_json(captured.out)
    assert plan.status == "needs_clarification"
    assert plan.base_sha == sha
    assert plan.ambiguity.is_ambiguous is True


def test_malformed_planner_output_is_rejected(tmp_path: Path):
    repo, _ = _create_totals_repo(tmp_path)

    class _BadPlanner:
        def propose_plan(self, **kwargs):
            return {"unexpected": "schema"}

    req = RepairLoopRequest(
        issue_id="totals-bad-plan",
        title="calculate_total discount bug",
        description="calculate_total double-counts discount_pct on subtotal.",
        repo_path=str(repo),
    )
    plan = build_issue_plan(
        req, DiffSealConfig(), cache_dir=tmp_path / "cache", planner=_BadPlanner()
    )
    assert plan.status == "rejected"
    assert plan.rejection_reason is not None and "Malformed planner output" in plan.rejection_reason
