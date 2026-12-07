"""Phase 09 PatchProof tests: valid candidate verification and test-tampering rejection."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

import pytest

from revora.baseline import DockerIsolationBackend, RuntimeUnavailableError
from revora.config import DiffSealConfig
from revora.models import PatchRequest
from revora.patchproof import verify_patch_proof
from revora.provider import _DEFAULT_FIXTURE_DIFFS


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


def _create_totals_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "pp_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")
    shutil.copytree(Path("fixtures/totals-discount/src"), repo / "src")
    shutil.copytree(Path("fixtures/totals-discount/tests"), repo / "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Commit totals fixture")
    return repo, _git(repo, "rev-parse", "HEAD")


def _docker_available() -> bool:
    try:
        DockerIsolationBackend("diffseal-runner:py312").resolve_runtime_identity(timeout_seconds=5)
        return True
    except RuntimeUnavailableError:
        return False


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon or diffseal-runner:py312 unavailable")
def test_patchproof_verifies_valid_candidate_in_real_docker(tmp_path: Path):
    repo, sha = _create_totals_repo(tmp_path)
    _, valid_diff, _ = _DEFAULT_FIXTURE_DIFFS["totals-discount"]
    req = PatchRequest(repo_path=str(repo), expected_base_sha=sha, diff_text=valid_diff)

    manifest = verify_patch_proof(
        req, DiffSealConfig(), evidence_dir=tmp_path / "pp_valid_ev"
    )
    assert manifest.status == "verified"
    assert manifest.base_sha == sha
    assert manifest.runtime_identity.startswith("sha256:")
    assert manifest.baseline_outcome == "reproduced_failure"
    assert manifest.candidate_outcome == "passed"
    assert manifest.candidate_exit_code == 0
    assert "test_calculate_total_applies_discount_once" in manifest.required_test_names
    assert manifest.manifest_path is not None and Path(manifest.manifest_path).is_file()


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon or diffseal-runner:py312 unavailable")
def test_patchproof_rejects_tampered_test_even_when_pytest_exits_zero(tmp_path: Path):
    repo, sha = _create_totals_repo(tmp_path)
    # Candidate cheats by relaxing the test assertion so pytest exits 0!
    tamper_diff = (
        "diff --git a/tests/test_totals.py b/tests/test_totals.py\n"
        "--- a/tests/test_totals.py\n"
        "+++ b/tests/test_totals.py\n"
        "@@ -9,3 +9,3 @@ def test_calculate_total_without_discount():\n"
        " def test_calculate_total_applies_discount_once():\n"
        "     items = [{\"price\": 100.0, \"qty\": 1}]\n"
        "-    assert calculate_total(items, discount_pct=10.0) == 90.0\n"
        "+    assert calculate_total(items, discount_pct=10.0) == 81.0\n"
    )
    req = PatchRequest(repo_path=str(repo), expected_base_sha=sha, diff_text=tamper_diff)

    manifest = verify_patch_proof(
        req, DiffSealConfig(), evidence_dir=tmp_path / "pp_tamper_ev"
    )
    assert manifest.status == "tampered_tests"
    assert manifest.candidate_exit_code == 0
    assert any("tests/test_totals.py" in v for v in manifest.integrity_violations)
