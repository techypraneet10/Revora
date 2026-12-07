"""Phase 15 benchmark harness tests: fixed tasks, ablations, held-out isolation, artifacts."""

from __future__ import annotations

from pathlib import Path

import pytest

from revora.baseline import DockerIsolationBackend, RuntimeUnavailableError
from revora.benchmark import DEFAULT_BENCHMARK_TASKS, run_benchmark


def _docker_available() -> bool:
    try:
        DockerIsolationBackend("diffseal-runner:py312").resolve_runtime_identity(timeout_seconds=5)
        return True
    except RuntimeUnavailableError:
        return False


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon or diffseal-runner:py312 unavailable")
def test_benchmark_harness_runs_fixed_tasks_and_ablations_in_real_docker(tmp_path: Path):
    out_dir = tmp_path / "bench_out"
    report = run_benchmark(
        DEFAULT_BENCHMARK_TASKS,
        modes=["bm25_baseline", "impact_graph_adaptive"],
        output_dir=out_dir,
    )

    assert report.tasks_total == 6
    assert report.tasks_resolved == 6
    assert report.resolve_rate == 1.0
    assert report.ablation_summary["bm25_baseline"]["resolve_rate"] == 1.0
    assert report.ablation_summary["impact_graph_adaptive"]["resolve_rate"] == 1.0
    assert report.artifact_path is not None and Path(report.artifact_path).is_file()
    assert all(r.duration_ms > 0.0 for r in report.results)
