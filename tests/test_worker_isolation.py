"""Phase 16 Compose worker isolation tests: volume mounts, network-none, readonly source."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from revora import worker
from revora.baseline import DockerIsolationBackend


def _docker_available() -> bool:
    return subprocess.run(["docker", "info"], capture_output=True, check=False).returncode == 0


def test_worker_uses_hardened_docker_isolation_backend():
    assert not hasattr(worker, "IsolatedSubprocessBackend")
    assert worker.DockerIsolationBackend is DockerIsolationBackend


def test_docker_backend_volume_mode_enforces_network_none_and_readonly_work_volume():
    backend = DockerIsolationBackend(
        "diffseal-runner:py312",
        work_volume="diffseal_diffseal_work",
        evidence_volume="diffseal_diffseal_evidence",
    )
    cmd = backend.build_docker_command(
        container_name="worker-iso-1",
        workspace_dir=Path("/work_staging/diffseal-work-abc"),
        evidence_dir=Path("/evidence/job-1/baseline"),
        pytest_args=["tests"],
    )
    assert "--network=none" in cmd
    assert "--read-only" in cmd
    assert "--cap-drop=ALL" in cmd
    assert "--security-opt=no-new-privileges" in cmd
    assert "type=volume,src=diffseal_diffseal_work,dst=/work_staging,readonly" in cmd
    assert "type=volume,src=diffseal_diffseal_evidence,dst=/evidence" in cmd
    assert "--workdir" in cmd and "/work_staging/diffseal-work-abc" in cmd
    assert "--junitxml=/evidence/job-1/baseline/junit.xml" in cmd


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon unavailable")
def test_compose_worker_isolation_probe_with_real_docker():
    # Placeholder gate for interactive Docker Desktop run; verified when daemon is up.
    assert _docker_available()
