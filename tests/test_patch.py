"""Phase 04 patch validation and disposable worktree application tests."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess

import pytest

from revora import cli
from revora.config import DiffSealConfig
from revora.models import PatchRequest, PatchResult
from revora.patch.apply import apply_patch_in_worktree

TOTALS_FIX_DIFF = (
    "diff --git a/src/totals.py b/src/totals.py\n"
    "--- a/src/totals.py\n"
    "+++ b/src/totals.py\n"
    "@@ -4,4 +4,4 @@ def calculate_total(items: list[dict[str, float]], discount_pct: float = 0.0) ->\n"
    "     factor = 1.0 - (discount_pct / 100.0)\n"
    "     # Bug: applies discount per item and then again to the subtotal.\n"
    "-    subtotal = sum(item[\"price\"] * item[\"qty\"] * factor for item in items)\n"
    "+    subtotal = sum(item[\"price\"] * item[\"qty\"] for item in items)\n"
    "     return round(subtotal * factor, 2)\n"
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _create_totals_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "totals_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")

    src_fixture = Path("fixtures/totals-discount")
    shutil.copytree(src_fixture / "src", repo / "src")
    shutil.copytree(src_fixture / "tests", repo / "tests")
    (repo / "README.md").write_text("# Totals\n", encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial totals commit c1")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_cli_apply_valid_fixture_diff_keeps_caller_repo_intact(tmp_path: Path, capsys):
    repo, c1_sha = _create_totals_repo(tmp_path)
    original_totals = (repo / "src" / "totals.py").read_text(encoding="utf-8")
    artifact_dir = tmp_path / "patch_artifacts"

    req_file = tmp_path / "patch_req.json"
    req_file.write_text(
        json.dumps(
            {
                "repo_path": str(repo),
                "expected_base_sha": c1_sha,
                "target_ref": "HEAD",
                "diff_text": TOTALS_FIX_DIFF,
            }
        ),
        encoding="utf-8",
    )

    exit_code = cli.main(
        ["apply", "--input", str(req_file), "--artifact-dir", str(artifact_dir)]
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    result = PatchResult.model_validate_json(captured.out)
    assert result.status == "ok"
    assert result.expected_base_sha == c1_sha
    assert result.actual_base_sha == c1_sha
    assert result.check_exit_code == 0
    assert result.apply_exit_code == 0
    assert result.changed_paths == ["src/totals.py"]
    assert result.resulting_diff is not None
    assert '-    subtotal = sum(item["price"] * item["qty"] * factor for item in items)' in result.resulting_diff
    assert '+    subtotal = sum(item["price"] * item["qty"] for item in items)' in result.resulting_diff
    assert result.worktree_cleaned is True
    assert result.artifact_path is not None and Path(result.artifact_path).is_file()
    assert "patch_applied" in captured.err

    # Caller's original checkout, refs, and worktree list must remain intact.
    assert (repo / "src" / "totals.py").read_text(encoding="utf-8") == original_totals
    assert _git(repo, "rev-parse", "HEAD") == c1_sha
    assert _git(repo, "status", "--porcelain") == ""
    wt_list = _git(repo, "worktree", "list", "--porcelain")
    assert wt_list.count("worktree ") == 1


@pytest.mark.parametrize(
    ("bad_diff", "max_bytes"),
    [
        (
            "diff --git a/../escape.py b/../escape.py\n"
            "--- a/../escape.py\n"
            "+++ b/../escape.py\n"
            "@@ -1,1 +1,1 @@\n-a\n+b\n",
            262_144,
        ),
        (
            "diff --git a//etc/passwd b//etc/passwd\n"
            "--- a//etc/passwd\n"
            "+++ b//etc/passwd\n"
            "@@ -1,1 +1,1 @@\n-a\n+b\n",
            262_144,
        ),
        (
            "diff --git a/.git/config b/.git/config\n"
            "--- a/.git/config\n"
            "+++ b/.git/config\n"
            "@@ -1,1 +1,1 @@\n-a\n+b\n",
            262_144,
        ),
        (
            "diff --git a/.env b/.env\n"
            "--- /dev/null\n"
            "+++ b/.env\n"
            "@@ -0,0 +1,1 @@\n+SECRET=1\n",
            262_144,
        ),
        (
            "not a unified diff at all\njust plain text\n",
            262_144,
        ),
        (
            "diff --git a/src/totals.py b/src/totals.py\nGIT binary patch\nliteral 0\n",
            262_144,
        ),
        (
            TOTALS_FIX_DIFF,
            10,  # oversized relative to max_diff_bytes=10
        ),
    ],
)
def test_invalid_diff_rejected_before_git(tmp_path: Path, bad_diff: str, max_bytes: int):
    repo, c1_sha = _create_totals_repo(tmp_path)
    req = PatchRequest(
        repo_path=str(repo),
        expected_base_sha=c1_sha,
        diff_text=bad_diff,
        max_diff_bytes=max_bytes,
    )
    result = apply_patch_in_worktree(
        req, DiffSealConfig(), artifact_dir=tmp_path / "artifacts"
    )

    assert result.status == "rejected"
    assert result.failure_stage == "validation"
    assert result.check_exit_code is None
    assert result.apply_exit_code is None
    assert result.worktree_cleaned is True


def test_non_applicable_diff_fails_git_preflight_without_applying(tmp_path: Path):
    repo, c1_sha = _create_totals_repo(tmp_path)
    bad_context_diff = (
        "diff --git a/src/totals.py b/src/totals.py\n"
        "--- a/src/totals.py\n"
        "+++ b/src/totals.py\n"
        "@@ -1,3 +1,3 @@\n"
        " def nonexistent_line():\n"
        "-    return 1\n"
        "+    return 2\n"
    )
    req = PatchRequest(
        repo_path=str(repo),
        expected_base_sha=c1_sha,
        diff_text=bad_context_diff,
    )
    result = apply_patch_in_worktree(
        req, DiffSealConfig(), artifact_dir=tmp_path / "preflight_artifacts"
    )

    assert result.status == "rejected"
    assert result.failure_stage == "git_preflight"
    assert result.check_exit_code is not None and result.check_exit_code != 0
    assert result.apply_exit_code is None
    assert result.worktree_cleaned is True
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


def test_stale_base_sha_rejected_before_worktree_even_if_context_matches(
    tmp_path: Path, capsys
):
    repo, c1_sha = _create_totals_repo(tmp_path)
    # Advance branch to c2 touching only README.md, so TOTALS_FIX_DIFF context would still apply.
    (repo / "README.md").write_text("# Totals v2\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "Advance unrelated README to c2")
    c2_sha = _git(repo, "rev-parse", "HEAD")
    assert c2_sha != c1_sha

    req_file = tmp_path / "stale_req.json"
    req_file.write_text(
        json.dumps(
            {
                "repo_path": str(repo),
                "expected_base_sha": c1_sha,
                "target_ref": "HEAD",
                "diff_text": TOTALS_FIX_DIFF,
            }
        ),
        encoding="utf-8",
    )

    exit_code = cli.main(
        ["apply", "--input", str(req_file), "--artifact-dir", str(tmp_path / "stale_artifacts")]
    )
    captured = capsys.readouterr()

    assert exit_code == 2
    result = PatchResult.model_validate_json(captured.out)
    assert result.status == "rejected"
    assert result.failure_stage == "stale_base"
    assert result.expected_base_sha == c1_sha
    assert result.actual_base_sha == c2_sha
    assert result.check_exit_code is None
    assert result.apply_exit_code is None
    assert result.worktree_cleaned is True
    assert "stale_base" in captured.err
    assert _git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1
