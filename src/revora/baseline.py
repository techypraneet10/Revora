"""Phase 03 isolated baseline execution against a pinned commit SHA."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from typing import Protocol
import uuid
import xml.etree.ElementTree as ET

from revora.config import DiffSealConfig
from revora.ingest import (
    GitTransport,
    SubprocessGitTransport,
    _list_tree_entries,
    _read_blob,
    _resolve_commit_sha,
    check_authorization,
    contains_secret_content,
    is_binary_content,
    is_secret_path,
    validate_https_url,
    validate_repo_path,
)
from revora.models import (
    BaselineOutcome,
    BaselineRequest,
    BaselineResult,
    JUnitSummary,
    JUnitTestCase,
)


class RuntimeUnavailableError(RuntimeError):
    """Raised when the isolated execution runtime (Docker daemon/image) is unavailable."""


@dataclass(frozen=True)
class ExecutionOutput:
    """Raw output returned by an IsolationBackend."""

    runtime_identity: str
    pytest_command: list[str]
    exit_code: int | None
    timed_out: bool
    runner_error: str | None
    stdout: str
    stderr: str


class IsolationBackend(Protocol):
    """Backend boundary for running pytest in an isolated, network-disabled environment."""

    def run_pytest(
        self,
        *,
        workspace_dir: Path,
        evidence_dir: Path,
        pytest_args: list[str],
        timeout_seconds: int,
    ) -> ExecutionOutput: ...


class DockerIsolationBackend:
    """Production Docker isolation backend with --network=none and read-only workspace."""

    def __init__(
        self,
        runtime_image: str,
        *,
        work_volume: str | None = None,
        evidence_volume: str | None = None,
        work_mount_root: str = "/work_staging",
        evidence_mount_root: str = "/evidence",
    ) -> None:
        self.runtime_image = runtime_image
        self.work_volume = (
            work_volume
            or os.environ.get("REVORA_WORK_VOLUME")
            or os.environ.get("DIFFSEAL_WORK_VOLUME")
        )
        self.evidence_volume = (
            evidence_volume
            or os.environ.get("REVORA_EVIDENCE_VOLUME")
            or os.environ.get("DIFFSEAL_EVIDENCE_VOLUME")
        )
        self.work_mount_root = work_mount_root
        self.evidence_mount_root = evidence_mount_root

    def resolve_runtime_identity(self, timeout_seconds: int = 10) -> str:
        """Verify Docker daemon & pinned image availability and return immutable image ID."""
        try:
            result = subprocess.run(
                ["docker", "image", "inspect", "--format", "{{.Id}}", self.runtime_image],
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except OSError as exc:
            raise RuntimeUnavailableError(f"Docker CLI not executable: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeUnavailableError("Timed out querying Docker daemon") from exc

        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            raise RuntimeUnavailableError(
                f"Docker runtime unavailable for image {self.runtime_image!r}: {detail}"
            )
        image_id = result.stdout.strip()
        if not image_id:
            raise RuntimeUnavailableError(
                f"Docker returned empty image ID for {self.runtime_image!r}"
            )
        return image_id

    def build_docker_command(
        self,
        *,
        container_name: str,
        workspace_dir: Path,
        evidence_dir: Path,
        pytest_args: list[str],
        image_ref: str | None = None,
    ) -> list[str]:
        """Build the bounded, network-disabled docker run command list."""
        if self.work_volume and self.evidence_volume:
            work_mount = f"type=volume,src={self.work_volume},dst={self.work_mount_root},readonly"
            ev_mount = f"type=volume,src={self.evidence_volume},dst={self.evidence_mount_root}"
            workdir = workspace_dir.as_posix()
            junit_arg = f"--junitxml={evidence_dir.as_posix()}/junit.xml"
        else:
            work_mount = f"type=bind,src={workspace_dir.resolve()},dst=/workspace,readonly"
            ev_mount = f"type=bind,src={evidence_dir.resolve()},dst=/evidence"
            workdir = "/workspace"
            junit_arg = "--junitxml=/evidence/junit.xml"

        pytest_cmd = [
            "python",
            "-m",
            "pytest",
            junit_arg,
            *pytest_args,
        ]
        return [
            "docker",
            "run",
            "--rm",
            "--name",
            container_name,
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",
            "--mount",
            work_mount,
            "--mount",
            ev_mount,
            "--workdir",
            workdir,
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--env",
            "HOME=/tmp",
            image_ref or self.runtime_image,
            *pytest_cmd,
        ]

    def run_pytest(
        self,
        *,
        workspace_dir: Path,
        evidence_dir: Path,
        pytest_args: list[str],
        timeout_seconds: int,
    ) -> ExecutionOutput:
        runtime_identity = self.resolve_runtime_identity()
        container_name = f"diffseal-run-{uuid.uuid4().hex[:12]}"
        cmd = self.build_docker_command(
            container_name=container_name,
            workspace_dir=workspace_dir,
            evidence_dir=evidence_dir,
            pytest_args=pytest_args,
            image_ref=runtime_identity,
        )
        pytest_cmd = ["python", "-m", "pytest", "--junitxml=/evidence/junit.xml", *pytest_args]

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
            runner_error = None
            if proc.returncode in (125, 126, 127):
                runner_error = f"Docker container runner failed with exit code {proc.returncode}"
            return ExecutionOutput(
                runtime_identity=runtime_identity,
                pytest_command=pytest_cmd,
                exit_code=proc.returncode,
                timed_out=False,
                runner_error=runner_error,
                stdout=proc.stdout,
                stderr=proc.stderr,
            )
        except subprocess.TimeoutExpired as exc:
            # Force-remove the container so all child processes inside it are stopped.
            subprocess.run(
                ["docker", "rm", "-f", container_name],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            stdout_text = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr_text = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return ExecutionOutput(
                runtime_identity=runtime_identity,
                pytest_command=pytest_cmd,
                exit_code=None,
                timed_out=True,
                runner_error=f"Execution timed out after {timeout_seconds}s; container {container_name} terminated",
                stdout=stdout_text,
                stderr=stderr_text,
            )


def stage_committed_tree(
    repo_dir: Path,
    commit_sha: str,
    workspace_dir: Path,
    timeout_seconds: int,
) -> int:
    """Materialize eligible, non-secret, non-binary files from commit_sha into workspace_dir."""
    staged_count = 0
    for mode, obj_type, obj_sha, raw_path in _list_tree_entries(
        repo_dir, commit_sha, timeout_seconds
    ):
        if obj_type != "blob" or mode in ("120000", "160000"):
            continue
        safe_path = validate_repo_path(raw_path)
        if safe_path is None or is_secret_path(safe_path):
            continue
        raw_bytes = _read_blob(repo_dir, obj_sha, timeout_seconds)
        if is_binary_content(safe_path, raw_bytes):
            continue
        if contains_secret_content(raw_bytes.decode("utf-8")):
            continue

        dest = (workspace_dir / safe_path).resolve()
        workspace_root = workspace_dir.resolve()
        if workspace_root not in dest.parents:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw_bytes)
        staged_count += 1
    return staged_count


def parse_junit_xml(junit_path: Path) -> JUnitSummary:
    """Parse and validate pytest JUnit XML output."""
    if not junit_path.is_file():
        return JUnitSummary(valid=False, validation_error=f"JUnit XML missing at {junit_path}")

    raw_text = junit_path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw_text:
        return JUnitSummary(valid=False, validation_error="JUnit XML file is empty")

    try:
        root = ET.fromstring(raw_text)
    except ET.ParseError as exc:
        return JUnitSummary(valid=False, validation_error=f"Invalid JUnit XML: {exc}")

    if root.tag == "testsuite":
        suites = [root]
    elif root.tag == "testsuites":
        suites = list(root.findall("testsuite"))
    else:
        return JUnitSummary(
            valid=False, validation_error=f"Unexpected JUnit root element <{root.tag}>"
        )

    cases: list[JUnitTestCase] = []
    passed = failed = errors = skipped = 0
    for suite in suites:
        for tc in suite.findall("testcase"):
            name = tc.attrib.get("name", "")
            classname = tc.attrib.get("classname", "")
            failure_el = tc.find("failure")
            error_el = tc.find("error")
            skipped_el = tc.find("skipped")

            if failure_el is not None:
                failed += 1
                cases.append(
                    JUnitTestCase(
                        name=name,
                        classname=classname,
                        outcome="failed",
                        message=failure_el.attrib.get("message"),
                        details=(failure_el.text or "").strip() or None,
                    )
                )
            elif error_el is not None:
                errors += 1
                cases.append(
                    JUnitTestCase(
                        name=name,
                        classname=classname,
                        outcome="error",
                        message=error_el.attrib.get("message"),
                        details=(error_el.text or "").strip() or None,
                    )
                )
            elif skipped_el is not None:
                skipped += 1
                cases.append(
                    JUnitTestCase(
                        name=name,
                        classname=classname,
                        outcome="skipped",
                        message=skipped_el.attrib.get("message"),
                    )
                )
            else:
                passed += 1
                cases.append(JUnitTestCase(name=name, classname=classname, outcome="passed"))

    return JUnitSummary(
        valid=True,
        total=len(cases),
        passed=passed,
        failed=failed,
        errors=errors,
        skipped=skipped,
        cases=cases,
    )


def classify_outcome(
    *,
    exit_code: int | None,
    timed_out: bool,
    runner_error: str | None,
    junit: JUnitSummary,
) -> BaselineOutcome:
    """Classify baseline run outcome, preventing invalid/setup runs from masking as defects."""
    if timed_out:
        return "timeout"
    if runner_error is not None or exit_code is None:
        return "runner_error"
    if not junit.valid:
        if exit_code in (2, 3, 4, 5):
            return "setup_or_collection_error"
        return "runner_error"
    if exit_code in (2, 3, 4, 5) or junit.errors > 0:
        return "setup_or_collection_error"
    if exit_code == 0 and junit.failed == 0 and junit.total > 0:
        return "passed"
    if exit_code == 1 and junit.failed > 0:
        return "reproduced_failure"
    return "runner_error"


def _rmtree_force(path: Path) -> None:
    """Recursively delete a directory, clearing read-only bits on Windows Git pack files."""
    if not path.exists():
        return

    def _handle_remove_readonly(func, target_path, _exc):
        os.chmod(target_path, stat.S_IWRITE)
        func(target_path)

    shutil.rmtree(path, onexc=_handle_remove_readonly)


def run_baseline(
    request: BaselineRequest,
    config: DiffSealConfig,
    *,
    evidence_dir: Path | None = None,
    transport: GitTransport | None = None,
    backend: IsolationBackend | None = None,
) -> BaselineResult:
    """Ingest pinned revision, stage disposable workspace, run isolated pytest, and retain evidence."""
    repo_identity, clean_url = validate_https_url(request.repo_url)
    check_authorization(repo_identity, config, explicit_authorize=request.authorize)

    active_transport = transport or SubprocessGitTransport()
    active_backend = backend or DockerIsolationBackend(config.runtime_image)
    timeout = request.timeout_seconds if request.timeout_seconds is not None else config.timeout_seconds

    run_id = uuid.uuid4().hex[:12]
    retained_evidence = (
        evidence_dir.resolve()
        if evidence_dir is not None
        else (Path(config.evidence_root) / f"baseline-{run_id}").resolve()
    )
    retained_evidence.mkdir(parents=True, exist_ok=True)
    stdout_path = retained_evidence / "stdout.log"
    stderr_path = retained_evidence / "stderr.log"
    junit_path = retained_evidence / "junit.xml"

    clone_tmp = Path(tempfile.mkdtemp(prefix="diffseal-clone-"))
    workspace_dir = Path(tempfile.mkdtemp(prefix="diffseal-work-"))
    commit_sha = ""

    try:
        repo_dir = clone_tmp / "repo.git"
        active_transport.fetch_to_dir(clean_url, repo_dir, timeout)
        commit_sha = _resolve_commit_sha(repo_dir, request.ref, timeout)
        stage_committed_tree(repo_dir, commit_sha, workspace_dir, timeout)

        exec_out = active_backend.run_pytest(
            workspace_dir=workspace_dir,
            evidence_dir=retained_evidence,
            pytest_args=request.pytest_args,
            timeout_seconds=timeout,
        )
    finally:
        _rmtree_force(clone_tmp)
        _rmtree_force(workspace_dir)

    workspace_cleaned = not workspace_dir.exists() and not clone_tmp.exists()
    stdout_path.write_text(exec_out.stdout, encoding="utf-8")
    stderr_path.write_text(exec_out.stderr, encoding="utf-8")

    junit = parse_junit_xml(junit_path)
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

    return BaselineResult(
        status="ok" if outcome in ("reproduced_failure", "passed") else "error",
        outcome=outcome,
        repo_identity=repo_identity,
        commit_sha=commit_sha,
        runtime_identity=exec_out.runtime_identity,
        pytest_command=exec_out.pytest_command,
        timeout_seconds=timeout,
        pytest_exit_code=exec_out.exit_code,
        network_disabled=config.network_disabled,
        junit=junit,
        evidence_dir=str(retained_evidence),
        stdout_path=str(stdout_path),
        stderr_path=str(stderr_path),
        junit_path=str(junit_path) if junit_path.is_file() else None,
        workspace_cleaned=workspace_cleaned,
        error_detail=exec_out.runner_error or junit.validation_error,
    )
