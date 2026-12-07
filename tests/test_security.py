"""Phase 12 security hardening tests: authz, path write boundaries, redaction, Docker flags."""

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
from revora.security import (
    Principal,
    SecurityPolicyError,
    assert_safe_write_path,
    authenticate_token,
    authorize_action,
    redact_secrets,
    sanitize_artifact,
)


def test_authentication_and_authorization_deny_unauthorized_writes():
    registry = {
        "tok-reader": Principal(subject="ci-reader", scopes=["read", "run"]),
        "tok-admin": Principal(subject="release-bot", scopes=["read", "run", "cancel", "publish"]),
    }

    with pytest.raises(SecurityPolicyError, match="Missing"):
        authenticate_token(None, registry)
    with pytest.raises(SecurityPolicyError, match="Invalid"):
        authenticate_token("wrong-token", registry)

    reader = authenticate_token("tok-reader", registry)
    authorize_action(reader, "read")
    authorize_action(reader, "run")
    with pytest.raises(SecurityPolicyError, match="publish"):
        authorize_action(reader, "publish")


def test_safe_write_path_blocks_traversal(tmp_path: Path):
    allowed = tmp_path / "artifacts"
    allowed.mkdir()
    ok = assert_safe_write_path(allowed, allowed / "run-1" / "result.json")
    assert allowed.resolve() in ok.parents

    with pytest.raises(SecurityPolicyError, match="escapes"):
        assert_safe_write_path(allowed, tmp_path / "outside.txt")


def test_secret_redaction_in_logs_and_artifacts():
    raw_log = (
        "token=DIFFSEAL_TEST_SECRET_XYZ123 "
        "bearer my-secret-token-value-999 "
        "ghp_abcdefghijklmnopqrstuvwxyz1234 "
        "custom=SUPER_SECRET_VALUE"
    )
    redacted = redact_secrets(raw_log, extra_secrets=["SUPER_SECRET_VALUE"])
    assert "DIFFSEAL_TEST_SECRET_XYZ123" not in redacted
    assert "my-secret-token-value-999" not in redacted
    assert "ghp_abcdefghijklmnopqrstuvwxyz1234" not in redacted
    assert "SUPER_SECRET_VALUE" not in redacted
    assert "[REDACTED]" in redacted

    artifact = {"nested": [{"msg": "api_key=sk-1234567890abcdef"}]}
    cleaned = sanitize_artifact(artifact)
    assert "sk-1234567890abcdef" not in str(cleaned)


def test_docker_backend_hardening_flags(tmp_path: Path):
    backend = DockerIsolationBackend("diffseal-runner:py312")
    cmd = backend.build_docker_command(
        container_name="sec-check",
        workspace_dir=tmp_path / "w",
        evidence_dir=tmp_path / "e",
        pytest_args=["tests"],
    )
    assert "--cap-drop=ALL" in cmd
    assert "--security-opt=no-new-privileges" in cmd
    assert "--network=none" in cmd
    assert "--read-only" in cmd


def test_allowed_patchproof_still_works_with_hardened_docker(tmp_path: Path):
    try:
        DockerIsolationBackend("diffseal-runner:py312").resolve_runtime_identity(timeout_seconds=5)
    except RuntimeUnavailableError:
        pytest.skip("Docker daemon or diffseal-runner:py312 unavailable")

    repo = tmp_path / "sec_repo"
    repo.mkdir()
    for args in (
        ("init", "-b", "main"),
        ("config", "user.email", "test@diffseal.local"),
        ("config", "user.name", "DiffSeal Test"),
    ):
        subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True)
    shutil.copytree(Path("fixtures/totals-discount/src"), repo / "src")
    shutil.copytree(Path("fixtures/totals-discount/tests"), repo / "tests")
    subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True
    ).stdout.strip()

    _, valid_diff, _ = _DEFAULT_FIXTURE_DIFFS["totals-discount"]
    manifest = verify_patch_proof(
        PatchRequest(repo_path=str(repo), expected_base_sha=sha, diff_text=valid_diff),
        DiffSealConfig(),
        evidence_dir=tmp_path / "sec_ev",
    )
    assert manifest.status == "verified"
