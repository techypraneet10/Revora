"""Durable Compose worker consumer for Revora Phase 16."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

from revora.baseline import DockerIsolationBackend
from revora.config import DiffSealConfig, load_config
from revora.pg_orchestrator import PostgresDurableStore, run_langgraph_postgres_job
from revora.provider import ScriptedRepairProvider


def _ensure_fixture_git_repo(repo_path: str, work_root: Path) -> str:
    """If repo_path is a non-git fixture dir (e.g. /fixtures/totals-discount), materialize a temp Git repo."""
    src = Path(repo_path)
    if (src / ".git").exists():
        return str(src)
    if src.is_dir():
        dest = work_root / f"repo-{src.name}"
        if not dest.exists():
            shutil.copytree(src, dest)
            for args in (
                ("init", "-b", "main"),
                ("config", "user.email", "worker@diffseal.local"),
                ("config", "user.name", "DiffSeal Worker"),
                ("add", "."),
                ("commit", "-m", f"Materialize {src.name}"),
            ):
                subprocess.run(["git", *args], cwd=str(dest), check=True, capture_output=True)
        return str(dest)
    return repo_path


def process_one_job(
    store: PostgresDurableStore,
    config: DiffSealConfig,
    *,
    evidence_root: Path,
    cache_dir: Path,
) -> str | None:
    """Claim and process a single queued job using hardened DockerIsolationBackend."""
    job = store.claim_next_queued_job()
    if job is None:
        return None

    print(json.dumps({"event": "worker_claimed", "job_id": job.job_id, "stage": job.stage}), flush=True)

    req_data = json.loads(job.request_json)
    with tempfile.TemporaryDirectory(prefix="diffseal-worker-repo-") as tmp_dir:
        materialized = _ensure_fixture_git_repo(req_data["repo_path"], Path(tmp_dir))
        if materialized != req_data["repo_path"]:
            req_data["repo_path"] = materialized
            with store._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE jobs SET request_json = %s WHERE job_id = %s",
                        (json.dumps(req_data), job.job_id),
                    )
                conn.commit()

        final = run_langgraph_postgres_job(
            store.dsn,
            job.job_id,
            config,
            evidence_root=evidence_root,
            cache_dir=cache_dir,
            provider=ScriptedRepairProvider(),
            backend=DockerIsolationBackend(config.runtime_image),
        )

    print(
        json.dumps(
            {
                "event": "worker_finished",
                "job_id": final.job_id,
                "stage": final.stage,
                "evidence_dir": str(evidence_root / final.job_id),
            }
        ),
        flush=True,
    )
    return final.job_id


def main() -> int:
    dsn = os.environ.get("REVORA_DATABASE_URL") or os.environ["DIFFSEAL_DATABASE_URL"]
    evidence_root = Path(
        os.environ.get("REVORA_EVIDENCE_ROOT")
        or os.environ.get("DIFFSEAL_EVIDENCE_ROOT")
        or "/evidence"
    )
    cache_dir = Path(
        os.environ.get("REVORA_INDEX_CACHE_ROOT")
        or os.environ.get("DIFFSEAL_INDEX_CACHE_ROOT")
        or "/cache"
    )
    poll_interval = float(
        os.environ.get("REVORA_WORKER_POLL_SECONDS")
        or os.environ.get("DIFFSEAL_WORKER_POLL_SECONDS")
        or "0.5"
    )
    once = "--once" in sys.argv[1:]

    config = load_config()
    store = PostgresDurableStore(dsn)
    print(
        json.dumps(
            {
                "event": "worker_started",
                "evidence_root": str(evidence_root),
                "runtime_image": config.runtime_image,
            }
        ),
        flush=True,
    )

    while True:
        processed = process_one_job(
            store,
            config,
            evidence_root=evidence_root,
            cache_dir=cache_dir,
        )
        if once:
            return 0
        if processed is None:
            time.sleep(poll_interval)


if __name__ == "__main__":
    raise SystemExit(main())
