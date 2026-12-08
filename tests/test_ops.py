"""Phase 16 operations tests: live localhost staging smoke test, backup/restore, rollback."""

from __future__ import annotations

from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
import uuid

import httpx
import psycopg
import pytest
import uvicorn

from revora.api import create_app
from revora.baseline import DockerIsolationBackend, RuntimeUnavailableError
from revora.config import DiffSealConfig
from revora.models import RepairLoopRequest
from revora.ops import ReleasePointer, backup_database, perform_rollback, restore_database
from revora.orchestrator import DurableStore
from revora.pg_orchestrator import PostgresDurableStore
from revora.provider import ScriptedRepairProvider


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_staging_smoke_backup_restore_and_rollback(tmp_path: Path):
    db_path = tmp_path / "staging.db"
    store = DurableStore(db_path)
    seeded = store.enqueue_job(
        RepairLoopRequest(
            issue_id="ops-seed-001",
            title="Seeded job",
            description="Persisted before backup",
            repo_path="fixtures/totals-discount",
        ),
        job_id="job-ops-seed",
        owner_subject="local-operator",
    )
    assert seeded.stage == "queued"

    # 1. Backup & restore verification
    backup_file = tmp_path / "backups" / "staging-backup.db"
    backup_database(db_path, backup_file)
    assert backup_file.is_file()

    # Simulate data loss by deleting primary DB and WAL/SHM files, then restoring
    for suffix in ("", "-wal", "-shm"):
        p = Path(f"{db_path}{suffix}")
        if p.exists():
            p.unlink()
    assert not db_path.exists()

    restore_database(backup_file, db_path)
    recovered_store = DurableStore(db_path)
    recovered_job = recovered_store.get_job("job-ops-seed")
    assert recovered_job is not None
    assert recovered_job.stage == "queued"

    # 2. Live localhost staging smoke test
    port = _free_port()
    app = create_app(store=recovered_store)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        for _ in range(30):
            try:
                r = httpx.get(f"{base_url}/health", timeout=1.0)
                if r.status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        health = httpx.get(f"{base_url}/health", timeout=2.0)
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}

        job_res = httpx.get(
            f"{base_url}/runs/job-ops-seed",
            headers={"Authorization": "Bearer diffseal-dev-token"},
            timeout=2.0,
        )
        assert job_res.status_code == 200
        assert job_res.json()["job_id"] == "job-ops-seed"

        # 3. Rollback & health verification
        pointer = tmp_path / "release.json"
        pointer.write_text(
            ReleasePointer(active_version="0.2.0", previous_version="0.1.0").model_dump_json(),
            encoding="utf-8",
        )
        rolled = perform_rollback(pointer, target_version="0.1.0")
        assert rolled.active_version == "0.1.0"
        assert rolled.previous_version == "0.2.0"
        assert httpx.get(f"{base_url}/health", timeout=2.0).status_code == 200
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _docker_and_runner_ready() -> bool:
    try:
        DockerIsolationBackend("diffseal-runner:py312").resolve_runtime_identity(timeout_seconds=5)
        return True
    except RuntimeUnavailableError:
        return False


@pytest.mark.skipif(not _docker_and_runner_ready(), reason="Docker daemon or diffseal-runner:py312 unavailable")
def test_staging_postgres_isolated_worker_pg_dump_restore_and_rollback(tmp_path: Path):
    port = _free_port()
    cname = f"diffseal-staging-pg-{uuid.uuid4().hex[:8]}"
    dsn = f"postgresql://diffseal:diffseal_staging@127.0.0.1:{port}/diffseal"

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
            "POSTGRES_PASSWORD=diffseal_staging",
            "-p",
            f"{port}:5432",
            "postgres:16.8-alpine3.21",
        ],
        check=True,
        capture_output=True,
    )

    try:
        for _ in range(40):
            try:
                with psycopg.connect(dsn) as conn:
                    conn.execute("SELECT 1")
                break
            except psycopg.Error:
                time.sleep(0.25)
        else:
            pytest.fail("Staging PostgreSQL container did not become ready")

        repo = tmp_path / "staging_repo"
        repo.mkdir()
        for args in (
            ("init", "-b", "main"),
            ("config", "user.email", "staging@diffseal.local"),
            ("config", "user.name", "DiffSeal Staging"),
        ):
            subprocess.run(["git", *args], cwd=str(repo), check=True, capture_output=True)
        shutil.copytree(Path("fixtures/totals-discount/src"), repo / "src")
        shutil.copytree(Path("fixtures/totals-discount/tests"), repo / "tests")
        subprocess.run(["git", "add", "."], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

        pg_store = PostgresDurableStore(dsn)
        api_port = _free_port()
        app = create_app(
            store=pg_store,
            config=DiffSealConfig(),
            evidence_root=tmp_path / "ev",
            cache_dir=tmp_path / "cache",
            provider=ScriptedRepairProvider(),
            backend=DockerIsolationBackend("diffseal-runner:py312"),
            run_sync=True,
        )
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=api_port, log_level="error"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()

        try:
            base_url = f"http://127.0.0.1:{api_port}"
            headers = {"Authorization": "Bearer diffseal-dev-token"}
            for _ in range(30):
                try:
                    if httpx.get(f"{base_url}/health", timeout=1.0).status_code == 200:
                        break
                except httpx.HTTPError:
                    time.sleep(0.1)

            # 1. Staging smoke test exercising FastAPI + Postgres + real isolated Docker worker
            run_res = httpx.post(
                f"{base_url}/runs",
                headers=headers,
                json={
                    "issue_id": "totals-discount-staging-001",
                    "title": "calculate_total double-counts discount_pct",
                    "description": "calculate_total applies discount_pct per item and again to subtotal",
                    "repo_path": str(repo),
                },
                timeout=60.0,
            )
            assert run_res.status_code == 202
            job_id = run_res.json()["job_id"]
            assert run_res.json()["stage"] == "completed"

            # 2. Real pg_dump backup, drop tables, psql restore, and verify recovered job
            dump_proc = subprocess.run(
                ["docker", "exec", cname, "pg_dump", "-U", "diffseal", "diffseal"],
                capture_output=True,
                check=True,
            )
            backup_sql = tmp_path / "staging_backup.sql"
            backup_sql.write_bytes(dump_proc.stdout)
            assert backup_sql.stat().st_size > 0

            with psycopg.connect(dsn) as conn:
                with conn.cursor() as cur:
                    cur.execute("DROP TABLE IF EXISTS jobs, outbox, events_log CASCADE;")
                conn.commit()

            subprocess.run(
                ["docker", "exec", "-i", cname, "psql", "-U", "diffseal", "-d", "diffseal"],
                input=backup_sql.read_bytes(),
                capture_output=True,
                check=True,
            )

            recovered = httpx.get(f"{base_url}/runs/{job_id}", headers=headers, timeout=5.0)
            assert recovered.status_code == 200
            assert recovered.json()["stage"] == "completed"

            # 3. Rollback & health verification
            pointer = tmp_path / "staging_release.json"
            pointer.write_text(
                ReleasePointer(active_version="0.2.0", previous_version="0.1.0").model_dump_json(),
                encoding="utf-8",
            )
            rolled = perform_rollback(pointer, target_version="0.1.0")
            assert rolled.active_version == "0.1.0"
            assert httpx.get(f"{base_url}/health", timeout=2.0).status_code == 200
        finally:
            server.should_exit = True
            thread.join(timeout=5)
    finally:
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True, check=False)
