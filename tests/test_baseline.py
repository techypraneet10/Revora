"""Phase 03 baseline execution tests: staging, JUnit, classification, timeout, cleanup, and CLI."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys

import pytest

from revora import cli
from revora.baseline import (
    DockerIsolationBackend,
    ExecutionOutput,
    RuntimeUnavailableError,
    classify_outcome,
    parse_junit_xml,
    run_baseline,
)
from revora.config import DiffSealConfig
from revora.models import BaselineRequest, BaselineResult, JUnitSummary


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _create_totals_git_fixture(tmp_path: Path) -> tuple[Path, str]:
    """Commit the Phase 00 totals-discount fixture + a synthetic .env secret to a temp Git repo."""
    repo = tmp_path / "totals_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")

    src_fixture = Path("fixtures/totals-discount")
    shutil.copytree(src_fixture / "src", repo / "src")
    shutil.copytree(src_fixture / "tests", repo / "tests")
    (repo / ".env").write_text("SECRET=DIFFSEAL_TEST_SECRET_STAGING_GUARD\n", encoding="utf-8")

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Commit totals-discount fixture")
    return repo, _git(repo, "rev-parse", "HEAD")


def _create_timeout_git_fixture(tmp_path: Path, pid_file: Path) -> tuple[Path, str]:
    """Commit a benign test that spawns a child process and sleeps past timeout."""
    repo = tmp_path / "slow_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")

    (repo / "tests").mkdir()
    pid_literal = repr(str(pid_file))
    (repo / "tests" / "test_slow.py").write_text(
        "import subprocess, sys, time\n"
        "def test_spawns_child_and_sleeps():\n"
        "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"    open({pid_literal}, 'w').write(str(child.pid))\n"
        "    time.sleep(30)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Commit slow timeout fixture")
    return repo, _git(repo, "rev-parse", "HEAD")


class _LocalFixtureTransport:
    def __init__(self, local_repo: Path) -> None:
        self.local_repo = local_repo

    def fetch_to_dir(self, repo_url: str, target_dir: Path, timeout_seconds: int) -> None:
        subprocess.run(
            ["git", "clone", "--bare", str(self.local_repo), str(target_dir)],
            capture_output=True,
            timeout=timeout_seconds,
            check=True,
        )


class _LocalSubprocessTestBackend:
    """Test-only local subprocess backend to verify staging, JUnit, timeout, and cleanup."""

    def __init__(self) -> None:
        self.saw_secret_file: bool | None = None
        self.observed_workspace_dir: Path | None = None

    def run_pytest(
        self,
        *,
        workspace_dir: Path,
        evidence_dir: Path,
        pytest_args: list[str],
        timeout_seconds: int,
    ) -> ExecutionOutput:
        self.observed_workspace_dir = workspace_dir
        self.saw_secret_file = (workspace_dir / ".env").exists()
        junit_file = evidence_dir / "junit.xml"
        pytest_cmd = [
            sys.executable,
            "-m",
            "pytest",
            f"--junitxml={junit_file}",
            *pytest_args,
        ]
        creationflags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        proc = subprocess.Popen(
            pytest_cmd,
            cwd=str(workspace_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=creationflags,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout_seconds)
            return ExecutionOutput(
                runtime_identity="local-test-double-python",
                pytest_command=pytest_cmd,
                exit_code=proc.returncode,
                timed_out=False,
                runner_error=None,
                stdout=stdout,
                stderr=stderr,
            )
        except subprocess.TimeoutExpired:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    check=False,
                )
            else:
                os.killpg(proc.pid, signal.SIGKILL)
            stdout, stderr = proc.communicate()
            return ExecutionOutput(
                runtime_identity="local-test-double-python",
                pytest_command=pytest_cmd,
                exit_code=None,
                timed_out=True,
                runner_error=f"Execution timed out after {timeout_seconds}s",
                stdout=stdout or "",
                stderr=stderr or "",
            )


def test_outcome_classification_guards_against_false_defect_reports():
    valid_fail = JUnitSummary(valid=True, total=2, passed=1, failed=1, errors=0)
    valid_pass = JUnitSummary(valid=True, total=2, passed=2, failed=0, errors=0)
    valid_error = JUnitSummary(valid=True, total=1, passed=0, failed=0, errors=1)
    invalid_junit = JUnitSummary(valid=False, validation_error="missing")

    assert classify_outcome(exit_code=1, timed_out=False, runner_error=None, junit=valid_fail) == "reproduced_failure"
    assert classify_outcome(exit_code=0, timed_out=False, runner_error=None, junit=valid_pass) == "passed"
    assert classify_outcome(exit_code=2, timed_out=False, runner_error=None, junit=invalid_junit) == "setup_or_collection_error"
    assert classify_outcome(exit_code=1, timed_out=False, runner_error=None, junit=invalid_junit) == "runner_error"
    assert classify_outcome(exit_code=1, timed_out=False, runner_error=None, junit=valid_error) == "setup_or_collection_error"
    assert classify_outcome(exit_code=None, timed_out=True, runner_error="timeout", junit=invalid_junit) == "timeout"


def test_docker_backend_command_enforces_network_none_and_mounts(tmp_path: Path):
    backend = DockerIsolationBackend("diffseal-runner:py312")
    immutable_id = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    cmd = backend.build_docker_command(
        container_name="diffseal-test-123",
        workspace_dir=tmp_path / "work",
        evidence_dir=tmp_path / "ev",
        pytest_args=["tests"],
        image_ref=immutable_id,
    )
    assert "--network=none" in cmd
    assert "--read-only" in cmd
    assert "--rm" in cmd
    assert "diffseal-test-123" in cmd
    assert immutable_id in cmd
    assert "diffseal-runner:py312" not in cmd
    assert any(arg.endswith("dst=/workspace,readonly") for arg in cmd)
    assert any(arg.endswith("dst=/evidence") for arg in cmd)
    assert "--junitxml=/evidence/junit.xml" in cmd


def test_docker_backend_reports_runtime_unavailable_when_daemon_offline():
    backend = DockerIsolationBackend("diffseal-nonexistent-image:0.0.0")
    with pytest.raises(RuntimeUnavailableError):
        backend.resolve_runtime_identity()


def test_baseline_reproduces_totals_fixture_and_cleans_workspace(tmp_path: Path):
    repo, commit_sha = _create_totals_git_fixture(tmp_path)
    transport = _LocalFixtureTransport(repo)
    backend = _LocalSubprocessTestBackend()
    evidence_dir = tmp_path / "retained_evidence"
    config = DiffSealConfig(authorized_repos=["https://github.com/diffseal/totals.git"])
    req = BaselineRequest(repo_url="https://github.com/diffseal/totals.git", ref=commit_sha)

    result = run_baseline(
        req, config, evidence_dir=evidence_dir, transport=transport, backend=backend
    )

    assert result.status == "ok"
    assert result.outcome == "reproduced_failure"
    assert result.commit_sha == commit_sha
    assert result.pytest_exit_code == 1
    assert result.workspace_cleaned is True
    assert backend.saw_secret_file is False
    assert backend.observed_workspace_dir is not None and not backend.observed_workspace_dir.exists()

    assert result.junit.valid is True
    assert result.junit.failed == 1
    failed_cases = [c for c in result.junit.cases if c.outcome == "failed"]
    assert failed_cases[0].name == "test_calculate_total_applies_discount_once"
    assert Path(result.stdout_path).is_file()
    assert Path(result.stderr_path).is_file()
    assert result.junit_path is not None and Path(result.junit_path).is_file()


def test_baseline_timeout_stops_children_cleans_workspace_and_retains_evidence(tmp_path: Path):
    pid_file = tmp_path / "child.pid"
    repo, commit_sha = _create_timeout_git_fixture(tmp_path, pid_file)
    transport = _LocalFixtureTransport(repo)
    backend = _LocalSubprocessTestBackend()
    evidence_dir = tmp_path / "timeout_evidence"
    config = DiffSealConfig(authorized_repos=["https://github.com/diffseal/slow.git"])
    req = BaselineRequest(
        repo_url="https://github.com/diffseal/slow.git",
        ref=commit_sha,
        timeout_seconds=1,
    )

    result = run_baseline(
        req, config, evidence_dir=evidence_dir, transport=transport, backend=backend
    )

    assert result.status == "error"
    assert result.outcome == "timeout"
    assert result.pytest_exit_code is None
    assert result.junit.valid is False
    assert result.workspace_cleaned is True
    assert backend.observed_workspace_dir is not None and not backend.observed_workspace_dir.exists()
    assert Path(result.stdout_path).is_file()
    assert Path(result.stderr_path).is_file()

    if pid_file.is_file():
        child_pid = int(pid_file.read_text().strip())
        # Verify the child process is no longer running.
        check = subprocess.run(
            ["tasklist", "/FI", f"PID eq {child_pid}"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert str(child_pid) not in check.stdout


def test_parse_junit_xml_rejects_malformed_xml(tmp_path: Path):
    bad_xml = tmp_path / "junit.xml"
    bad_xml.write_text("<testsuite><broken", encoding="utf-8")
    summary = parse_junit_xml(bad_xml)
    assert summary.valid is False
    assert summary.validation_error is not None


def test_cli_baseline_entrypoint_with_authored_fixture(tmp_path: Path, capsys):
    repo, commit_sha = _create_totals_git_fixture(tmp_path)
    transport = _LocalFixtureTransport(repo)
    backend = _LocalSubprocessTestBackend()
    evidence_dir = tmp_path / "cli_evidence"

    exit_code = cli.main(
        [
            "baseline",
            "--repo",
            "https://github.com/diffseal/totals.git",
            "--ref",
            commit_sha,
            "--authorize",
            "--evidence-dir",
            str(evidence_dir),
        ],
        transport=transport,
        backend=backend,
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    result = BaselineResult.model_validate_json(captured.out)
    assert result.outcome == "reproduced_failure"
    assert result.pytest_exit_code == 1
    assert "baseline_completed" in captured.err


def _docker_available() -> bool:
    try:
        DockerIsolationBackend("diffseal-runner:py312").resolve_runtime_identity(timeout_seconds=5)
        return True
    except RuntimeUnavailableError:
        return False


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon or diffseal-runner:py312 unavailable")
def test_docker_real_totals_fixture_through_cli(tmp_path: Path, capsys):
    repo, commit_sha = _create_totals_git_fixture(tmp_path)
    transport = _LocalFixtureTransport(repo)
    evidence_dir = tmp_path / "docker_totals_evidence"

    exit_code = cli.main(
        [
            "baseline",
            "--repo",
            "https://github.com/diffseal/totals.git",
            "--ref",
            commit_sha,
            "--authorize",
            "--evidence-dir",
            str(evidence_dir),
        ],
        transport=transport,
    )
    captured = capsys.readouterr()

    assert exit_code == 0
    result = BaselineResult.model_validate_json(captured.out)
    assert result.outcome == "reproduced_failure"
    assert result.commit_sha == commit_sha
    assert result.runtime_identity.startswith("sha256:")
    assert result.pytest_exit_code == 1
    assert result.network_disabled is True
    assert result.workspace_cleaned is True
    assert result.junit.valid is True
    assert result.junit.failed == 1
    failed = [c for c in result.junit.cases if c.outcome == "failed"]
    assert failed[0].name == "test_calculate_total_applies_discount_once"
    assert "81.0 == 90.0" in (failed[0].message or "")
    assert Path(result.stdout_path).is_file()
    assert Path(result.stderr_path).is_file()
    assert result.junit_path is not None and Path(result.junit_path).is_file()


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon or diffseal-runner:py312 unavailable")
def test_docker_real_network_none_and_readonly_workspace(tmp_path: Path):
    repo = tmp_path / "isolation_probe_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_isolation.py").write_text(
        "import pathlib, socket, pytest\n"
        "def test_network_is_disabled():\n"
        "    with pytest.raises(OSError):\n"
        "        socket.create_connection(('1.1.1.1', 80), timeout=1)\n"
        "def test_workspace_is_readonly():\n"
        "    with pytest.raises(OSError):\n"
        "        pathlib.Path('/workspace/should_fail.txt').write_text('x')\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Isolation probe")
    commit_sha = _git(repo, "rev-parse", "HEAD")

    result = run_baseline(
        BaselineRequest(repo_url="https://github.com/diffseal/probe.git", ref=commit_sha),
        DiffSealConfig(authorized_repos=["https://github.com/diffseal/probe.git"]),
        evidence_dir=tmp_path / "probe_evidence",
        transport=_LocalFixtureTransport(repo),
    )
    assert result.outcome == "passed"
    assert result.pytest_exit_code == 0
    assert result.junit.valid is True
    assert result.junit.passed == 2
    assert result.workspace_cleaned is True


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon or diffseal-runner:py312 unavailable")
def test_docker_real_timeout_removes_container_and_cleans_workspace(tmp_path: Path, capsys):
    repo = tmp_path / "docker_slow_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_slow.py").write_text(
        "import subprocess, sys, time\n"
        "def test_spawns_child_and_sleeps():\n"
        "    subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "    time.sleep(30)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Slow Docker timeout fixture")
    commit_sha = _git(repo, "rev-parse", "HEAD")

    evidence_dir = tmp_path / "docker_timeout_evidence"
    exit_code = cli.main(
        [
            "baseline",
            "--repo",
            "https://github.com/diffseal/slow.git",
            "--ref",
            commit_sha,
            "--authorize",
            "--timeout",
            "2",
            "--evidence-dir",
            str(evidence_dir),
        ],
        transport=_LocalFixtureTransport(repo),
    )
    captured = capsys.readouterr()

    assert exit_code == 2
    result = BaselineResult.model_validate_json(captured.out)
    assert result.outcome == "timeout"
    assert result.pytest_exit_code is None
    assert result.junit.valid is False
    assert result.workspace_cleaned is True
    assert Path(result.stdout_path).is_file()
    assert Path(result.stderr_path).is_file()

    ps = subprocess.run(
        ["docker", "ps", "-a", "--filter", "name=diffseal-run-", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert ps.stdout.strip() == ""
