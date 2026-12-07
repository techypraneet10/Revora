"""Phase 15 benchmark harness: fixed tasks, ablations, held-out isolation, cost/timing."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import time
from typing import Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

from revora.adaptive import run_adaptive_repair
from revora.baseline import DockerIsolationBackend, IsolationBackend
from revora.config import DiffSealConfig
from revora.models import RepairLoopRequest
from revora.provider import RepairProvider, ScriptedRepairProvider

BenchmarkMode = Literal["bm25_baseline", "impact_graph_adaptive"]


class BenchmarkTask(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    task_id: str
    fixture_dir: str
    title: str
    description: str
    held_out_marker: str = "HELD_OUT_DO_NOT_EXPOSE"


class BenchmarkTaskResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    task_id: str
    mode: BenchmarkMode
    resolved: bool
    status: str
    attempts_used: int = Field(..., ge=0)
    duration_ms: float = Field(..., ge=0.0)
    estimated_cost_usd: float = Field(..., ge=0.0)
    provider_name: str
    evidence_dir: str


class BenchmarkReport(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    benchmark_id: str
    provider_name: str
    tasks_total: int = Field(..., ge=0)
    tasks_resolved: int = Field(..., ge=0)
    resolve_rate: float = Field(..., ge=0.0, le=1.0)
    ablation_summary: dict[str, dict[str, float]]
    results: list[BenchmarkTaskResult]
    artifact_path: str | None = None


DEFAULT_BENCHMARK_TASKS = [
    BenchmarkTask(
        task_id="csv-blank-date",
        fixture_dir="fixtures/csv-blank-date",
        title="export_csv crashes on blank date",
        description="export_csv raises ValueError when date is empty string.",
    ),
    BenchmarkTask(
        task_id="pagination-boundary",
        fixture_dir="fixtures/pagination-boundary",
        title="paginate drops boundary item",
        description="paginate skips the last item of each page due to off-by-one slice.",
    ),
    BenchmarkTask(
        task_id="totals-discount",
        fixture_dir="fixtures/totals-discount",
        title="calculate_total double-counts discount",
        description="calculate_total applies discount_pct per item and again to subtotal.",
    ),
]


def _materialize_temp_git_repo(fixture_dir: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for args in (
        ("init", "-b", "main"),
        ("config", "user.email", "bench@diffseal.local"),
        ("config", "user.name", "DiffSeal Bench"),
    ):
        subprocess.run(["git", *args], cwd=str(dest), check=True, capture_output=True)
    shutil.copytree(fixture_dir / "src", dest / "src")
    shutil.copytree(fixture_dir / "tests", dest / "tests")
    subprocess.run(["git", "add", "."], cwd=str(dest), check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", f"Benchmark fixture {fixture_dir.name}"],
        cwd=str(dest),
        check=True,
        capture_output=True,
    )


def run_benchmark(
    tasks: list[BenchmarkTask] | None = None,
    *,
    modes: list[BenchmarkMode] | None = None,
    config: DiffSealConfig | None = None,
    output_dir: Path,
    provider_factory: type[ScriptedRepairProvider] = ScriptedRepairProvider,
    backend: IsolationBackend | None = None,
) -> BenchmarkReport:
    """Run fixed benchmark tasks across ablation modes and retain scored JSON report."""
    active_tasks = tasks or DEFAULT_BENCHMARK_TASKS
    active_modes = modes or ["bm25_baseline", "impact_graph_adaptive"]
    active_config = config or DiffSealConfig()
    active_backend = backend or DockerIsolationBackend(active_config.runtime_image)

    bench_id = f"bench-{uuid.uuid4().hex[:8]}"
    root = output_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)

    results: list[BenchmarkTaskResult] = []
    ablation_summary: dict[str, dict[str, float]] = {}

    for mode in active_modes:
        mode_resolved = 0
        mode_ms = 0.0
        for task in active_tasks:
            repo_dir = root / "repos" / mode / task.task_id
            _materialize_temp_git_repo(Path(task.fixture_dir), repo_dir)

            # Held-out markers are intentionally excluded from RepairLoopRequest.
            req = RepairLoopRequest(
                issue_id=f"{task.task_id}-{mode}",
                title=task.title,
                description=task.description,
                repo_path=str(repo_dir),
                max_attempts=active_config.max_repair_attempts,
            )
            assert task.held_out_marker not in req.model_dump_json()

            provider: RepairProvider = provider_factory()
            ev_dir = root / "runs" / mode / task.task_id
            t0 = time.perf_counter()
            res = run_adaptive_repair(
                req,
                active_config,
                evidence_dir=ev_dir,
                provider=provider,
                backend=active_backend,
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            is_resolved = res.status == "resolved"
            if is_resolved:
                mode_resolved += 1
            mode_ms += elapsed_ms

            results.append(
                BenchmarkTaskResult(
                    task_id=task.task_id,
                    mode=mode,
                    resolved=is_resolved,
                    status=res.status,
                    attempts_used=res.attempts_used,
                    duration_ms=elapsed_ms,
                    estimated_cost_usd=0.0,
                    provider_name=active_config.model_provider,
                    evidence_dir=str(ev_dir),
                )
            )

        ablation_summary[mode] = {
            "resolved": float(mode_resolved),
            "total": float(len(active_tasks)),
            "resolve_rate": round(mode_resolved / max(1, len(active_tasks)), 4),
            "total_duration_ms": round(mode_ms, 2),
        }

    total_runs = len(results)
    total_resolved = sum(1 for r in results if r.resolved)
    report_path = root / "benchmark-report.json"
    report = BenchmarkReport(
        benchmark_id=bench_id,
        provider_name=active_config.model_provider,
        tasks_total=total_runs,
        tasks_resolved=total_resolved,
        resolve_rate=round(total_resolved / max(1, total_runs), 4),
        ablation_summary=ablation_summary,
        results=results,
        artifact_path=str(report_path),
    )
    report_path.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return report
