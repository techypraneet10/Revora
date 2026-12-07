"""Phase 11 LangGraph + PostgreSQL durable orchestration & real process crash/restart test."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import uuid

from langgraph.checkpoint.postgres import PostgresSaver
import psycopg
import pytest

from revora.config import DiffSealConfig
from revora.models import RepairLoopRequest
from revora.orchestrator import OutboxEvent
from revora.pg_orchestrator import PostgresDurableStore, build_repair_graph


def _docker_available() -> bool:
    r = subprocess.run(["docker", "info"], capture_output=True, check=False)
    return r.returncode == 0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _create_totals_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "pg_repo"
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
    return repo


@pytest.mark.skipif(not _docker_available(), reason="Docker daemon unavailable for PostgreSQL")
def test_langgraph_postgres_real_process_crash_and_restart(tmp_path: Path):
    port = _free_port()
    cname = f"diffseal-pg-test-{uuid.uuid4().hex[:8]}"
    dsn = f"postgresql://diffseal:diffseal_test@127.0.0.1:{port}/diffseal"

    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            cname,
            "-e",
            "POSTGRES_DB=diffseal",
            "-e",
            "POSTGRES_USER=diffseal",
            "-e",
            "POSTGRES_PASSWORD=diffseal_test",
            "-p",
            f"{port}:5432",
            "postgres:16.8-alpine3.21",
        ],
        check=True,
        capture_output=True,
    )

    try:
        # Wait for PostgreSQL readiness
        for _ in range(40):
            try:
                with psycopg.connect(dsn) as conn:
                    conn.execute("SELECT 1")
                break
            except psycopg.Error:
                time.sleep(0.25)
        else:
            pytest.fail("Disposable PostgreSQL container did not become ready in time")

        repo = _create_totals_repo(tmp_path)
        store = PostgresDurableStore(dsn)
        job_id = f"pg-job-{uuid.uuid4().hex[:8]}"
        store.enqueue_job(
            RepairLoopRequest(
                issue_id="totals-discount-pg-001",
                title="calculate_total double-counts discount_pct",
                description="calculate_total applies discount_pct per item and again to subtotal.",
                repo_path=str(repo),
            ),
            job_id=job_id,
        )

        plan_log = tmp_path / "plan_calls.log"
        worker_script = tmp_path / "worker.py"
        worker_script.write_text(
            "import os, sys\n"
            "from pathlib import Path\n"
            "from revora.baseline import ExecutionOutput\n"
            "from revora.config import DiffSealConfig\n"
            "from revora.pg_orchestrator import run_langgraph_postgres_job\n"
            "from revora.planning import build_issue_plan\n"
            "from revora.provider import ScriptedRepairProvider\n"
            "\n"
            "class FastBackend:\n"
            "    def run_pytest(self, *, workspace_dir, evidence_dir, pytest_args, timeout_seconds):\n"
            "        src = (workspace_dir / 'src' / 'totals.py').read_text(encoding='utf-8')\n"
            "        fixed = 'item[\"qty\"] for item in items' in src\n"
            "        (evidence_dir / 'junit.xml').write_text(\n"
            "            '<testsuite tests=\"1\" failures=\"0\" errors=\"0\"><testcase classname=\"t\" name=\"test_calculate_total_applies_discount_once\"/></testsuite>' if fixed\n"
            "            else '<testsuite tests=\"1\" failures=\"1\" errors=\"0\"><testcase classname=\"t\" name=\"test_calculate_total_applies_discount_once\"><failure message=\"81 != 90\"/></testcase></testsuite>',\n"
            "            encoding='utf-8',\n"
            "        )\n"
            "        return ExecutionOutput(runtime_identity='pg-test-rt', pytest_command=['pytest'], exit_code=0 if fixed else 1, timed_out=False, runner_error=None, stdout='ok', stderr='')\n"
            "\n"
            "dsn, job_id, mode, log_path, ev_dir, cache_dir = sys.argv[1:7]\n"
            "def tracked_plan(req, cfg):\n"
            "    with open(log_path, 'a', encoding='utf-8') as f:\n"
            "        f.write('plan\\n')\n"
            "    return build_issue_plan(req, cfg, cache_dir=Path(cache_dir))\n"
            "\n"
            "def crash():\n"
            "    if mode == 'crash':\n"
            "        os._exit(1)\n"
            "\n"
            "run_langgraph_postgres_job(\n"
            "    dsn, job_id, DiffSealConfig(),\n"
            "    evidence_root=Path(ev_dir), cache_dir=Path(cache_dir),\n"
            "    provider=ScriptedRepairProvider(), backend=FastBackend(),\n"
            "    plan_fn=tracked_plan, on_after_plan=crash,\n"
            ")\n",
            encoding="utf-8",
        )

        # Process 1: runs plan node, commits PostgresSaver + outbox, crashes via os._exit(1)
        p1 = subprocess.run(
            [
                sys.executable,
                str(worker_script),
                dsn,
                job_id,
                "crash",
                str(plan_log),
                str(tmp_path / "ev"),
                str(tmp_path / "cache"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p1.returncode == 1
        assert plan_log.read_text(encoding="utf-8").splitlines() == ["plan"]
        assert store.get_job(job_id).stage == "planned"  # type: ignore[union-attr]

        # Verify LangGraph PostgresSaver persisted checkpoint pointing to 'repair' next
        with PostgresSaver.from_conn_string(dsn) as cp:
            g = build_repair_graph(store, DiffSealConfig(), checkpointer=cp)
            snap = g.get_state({"configurable": {"thread_id": job_id}})
            assert snap.next == ("repair",)

        dispatched: list[OutboxEvent] = []
        assert store.drain_outbox(dispatched.append) == 1
        assert dispatched[0].dedup_key == f"{job_id}:planned"

        # Process 2: restarts and resumes from PostgreSQL checkpoint
        p2 = subprocess.run(
            [
                sys.executable,
                str(worker_script),
                dsn,
                job_id,
                "resume",
                str(plan_log),
                str(tmp_path / "ev"),
                str(tmp_path / "cache"),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert p2.returncode == 0, p2.stderr

        # Plan node was NOT re-executed after restart
        assert plan_log.read_text(encoding="utf-8").splitlines() == ["plan"]
        final_job = store.get_job(job_id)
        assert final_job is not None and final_job.stage == "completed"

        # Outbox emits only the remaining 2 events (never duplicating 'planned')
        assert store.drain_outbox(dispatched.append) == 2
        keys = [e.dedup_key for e in dispatched]
        assert len(keys) == 3
        assert set(keys) == {f"{job_id}:planned", f"{job_id}:repaired", f"{job_id}:completed"}
    finally:
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True, check=False)
