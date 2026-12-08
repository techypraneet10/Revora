"""Phase 13 FastAPI backend and SSE tests: run, stream, replay, cancel, diff, evidence, auth."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

from fastapi.testclient import TestClient

from revora.api import create_app
from revora.baseline import ExecutionOutput
from revora.config import DiffSealConfig
from revora.orchestrator import DurableStore, run_durable_job
from revora.provider import ScriptedRepairProvider
from revora.security import Principal


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True
    ).stdout.strip()


def _create_totals_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "api_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")
    shutil.copytree(Path("fixtures/totals-discount/src"), repo / "src")
    shutil.copytree(Path("fixtures/totals-discount/tests"), repo / "tests")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Commit totals fixture")
    return repo


class _ApiFastBackend:
    def run_pytest(self, *, workspace_dir: Path, evidence_dir: Path, pytest_args: list[str], timeout_seconds: int) -> ExecutionOutput:
        src = (workspace_dir / "src" / "totals.py").read_text(encoding="utf-8")
        fixed = 'item["qty"] for item in items' in src
        (evidence_dir / "junit.xml").write_text(
            '<testsuite tests="1" failures="0" errors="0"><testcase classname="t" name="test_calculate_total_applies_discount_once"/></testsuite>'
            if fixed
            else '<testsuite tests="1" failures="1" errors="0"><testcase classname="t" name="test_calculate_total_applies_discount_once"><failure message="81 != 90"/></testcase></testsuite>',
            encoding="utf-8",
        )
        return ExecutionOutput(
            runtime_identity="api-unit-rt",
            pytest_command=["pytest", *pytest_args],
            exit_code=0 if fixed else 1,
            timed_out=False,
            runner_error=None,
            stdout="ok" if fixed else "fail",
            stderr="",
        )


def test_api_run_stream_replay_diff_and_evidence(tmp_path: Path):
    repo = _create_totals_repo(tmp_path)
    store = DurableStore(tmp_path / "api.db")
    registry = {
        "tok-op": Principal(subject="op", scopes=["read", "run", "cancel"]),
        "tok-readonly": Principal(subject="ro", scopes=["read"]),
    }
    app = create_app(
        store=store,
        config=DiffSealConfig(),
        token_registry=registry,
        evidence_root=tmp_path / "ev",
        cache_dir=tmp_path / "cache",
        provider=ScriptedRepairProvider(),
        backend=_ApiFastBackend(),
        run_sync=True,
    )
    client = TestClient(app)

    # Unauthenticated -> 401; insufficient scope -> 403
    assert client.get("/runs/missing").status_code == 401
    assert (
        client.post(
            "/runs",
            headers={"Authorization": "Bearer tok-readonly"},
            json={
                "issue_id": "totals-discount-api-1",
                "title": "totals bug",
                "description": "calculate_total double-counts discount_pct",
                "repo_path": str(repo),
            },
        ).status_code
        == 403
    )

    # Authorized run submission
    headers = {"Authorization": "Bearer tok-op"}
    submit = client.post(
        "/runs",
        headers=headers,
        json={
            "issue_id": "totals-discount-api-1",
            "title": "calculate_total double-counts discount_pct",
            "description": "calculate_total applies discount_pct per item and again to subtotal",
            "repo_path": str(repo),
        },
    )
    assert submit.status_code == 202
    job_id = submit.json()["job_id"]
    assert submit.json()["stage"] == "completed"

    # Full SSE stream
    sse_full = client.get(f"/runs/{job_id}/events", headers=headers)
    assert sse_full.status_code == 200
    assert "text/event-stream" in sse_full.headers["content-type"]
    assert "event: job_queued" in sse_full.text
    assert "event: stage_completed" in sse_full.text

    # Reconnect replay using Last-Event-ID: 1 skips event id 1
    sse_replay = client.get(
        f"/runs/{job_id}/events",
        headers={**headers, "Last-Event-ID": "1"},
    )
    assert sse_replay.status_code == 200
    assert "id: 1\n" not in sse_replay.text
    assert "event: stage_completed" in sse_replay.text

    # Diff & evidence retrieval
    diff_res = client.get(f"/runs/{job_id}/diff", headers=headers)
    assert diff_res.status_code == 200
    assert 'item["qty"] for item in items' in diff_res.json()["winning_patch"]

    ev_res = client.get(f"/runs/{job_id}/evidence", headers=headers)
    assert ev_res.status_code == 200
    assert ev_res.json()["evidence"]["repair"]["status"] == "resolved"


def test_api_cancellation_stops_queued_job(tmp_path: Path):
    repo = _create_totals_repo(tmp_path)
    store = DurableStore(tmp_path / "cancel.db")
    app = create_app(
        store=store,
        config=DiffSealConfig(),
        evidence_root=tmp_path / "ev",
        cache_dir=tmp_path / "cache",
        provider=ScriptedRepairProvider(),
        backend=_ApiFastBackend(),
    )
    client = TestClient(app)
    headers = {"Authorization": "Bearer diffseal-dev-token"}

    from revora.models import RepairLoopRequest

    job = store.enqueue_job(
        RepairLoopRequest(
            issue_id="cancel-1",
            title="calculate_total double-counts discount_pct",
            description="calculate_total applies discount_pct twice",
            repo_path=str(repo),
        ),
        owner_subject="local-operator",
    )
    cancel_res = client.post(f"/runs/{job.job_id}/cancel", headers=headers)
    assert cancel_res.status_code == 200
    assert cancel_res.json()["cancel_requested"] is True

    # Running durable job after cancel transitions cleanly to 'cancelled'
    final = run_durable_job(store, job.job_id, DiffSealConfig())
    assert final.stage == "cancelled"
    assert client.get(f"/runs/{job.job_id}", headers=headers).json()["stage"] == "cancelled"
