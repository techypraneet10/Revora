"""Phase 11 durable orchestration: SQLite checkpoints, job queue, and transactional outbox."""

from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from typing import Callable, Iterator, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

from revora.adaptive import AdaptiveRepairResult, run_adaptive_repair
from revora.baseline import IsolationBackend
from revora.config import DiffSealConfig
from revora.models import RepairLoopRequest
from revora.planning import IssuePlan, build_issue_plan
from revora.provider import RepairProvider

WorkflowStage = Literal[
    "queued",
    "claimed",
    "planned",
    "repaired",
    "completed",
    "cancelled",
    "failed",
]


class SimulatedCrashError(RuntimeError):
    """Test-only exception to simulate process crash after a committed checkpoint."""


class JobRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    job_id: str
    stage: WorkflowStage
    request_json: str
    state_json: str
    cancel_requested: bool = False
    error_detail: str | None = None
    owner_subject: str | None = None


class OutboxEvent(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    event_id: str
    job_id: str
    dedup_key: str
    event_type: str
    payload_json: str
    dispatched: bool = False


class DurableStore:
    """SQLite-backed durable checkpoint store, job queue, and transactional outbox."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    stage TEXT NOT NULL,
                    request_json TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    cancel_requested INTEGER NOT NULL DEFAULT 0,
                    error_detail TEXT,
                    owner_subject TEXT,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS checkpoints (
                    checkpoint_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    state_json TEXT NOT NULL,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS outbox (
                    event_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    dedup_key TEXT NOT NULL UNIQUE,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    dispatched INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS events_log (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                """
            )
            cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()
            }
            if "owner_subject" not in cols:
                conn.execute("ALTER TABLE jobs ADD COLUMN owner_subject TEXT")

    def enqueue_job(
        self,
        request: RepairLoopRequest,
        *,
        job_id: str | None = None,
        owner_subject: str | None = None,
    ) -> JobRecord:
        jid = job_id or f"job-{uuid.uuid4().hex[:12]}"
        req_json = request.model_dump_json()
        state_json = json.dumps({"stage": "queued"})
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO jobs (job_id, stage, request_json, state_json, owner_subject) VALUES (?, ?, ?, ?, ?)",
                (jid, "queued", req_json, state_json, owner_subject),
            )
            conn.execute(
                "INSERT INTO events_log (job_id, event_type, payload_json) VALUES (?, ?, ?)",
                (jid, "job_queued", json.dumps({"stage": "queued"})),
            )
        return self.get_job(jid)  # type: ignore[return-value]

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            return None
        return JobRecord(
            job_id=row["job_id"],
            stage=row["stage"],
            request_json=row["request_json"],
            state_json=row["state_json"],
            cancel_requested=bool(row["cancel_requested"]),
            error_detail=row["error_detail"],
            owner_subject=row["owner_subject"] if "owner_subject" in row.keys() else None,
        )

    def map_legacy_owner(self, job_id: str, owner_subject: str) -> bool:
        """Explicitly assign an owner to an unmapped legacy job (owner_subject IS NULL)."""
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE jobs SET owner_subject = ? WHERE job_id = ? AND owner_subject IS NULL",
                (owner_subject, job_id),
            )
        return cur.rowcount > 0

    def request_cancel(self, job_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE jobs SET cancel_requested = 1, updated_at = CURRENT_TIMESTAMP WHERE job_id = ?",
                (job_id,),
            )
            if cur.rowcount:
                conn.execute(
                    "INSERT INTO events_log (job_id, event_type, payload_json) VALUES (?, ?, ?)",
                    (job_id, "cancel_requested", json.dumps({"job_id": job_id})),
                )
        return cur.rowcount > 0

    def commit_checkpoint(
        self,
        job_id: str,
        stage: WorkflowStage,
        state: dict[str, object],
        *,
        outbox_event: tuple[str, str, dict[str, object]] | None = None,
        error_detail: str | None = None,
    ) -> None:
        state_json = json.dumps(state, sort_keys=True)
        with self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET stage = ?, state_json = ?, error_detail = ?, updated_at = CURRENT_TIMESTAMP WHERE job_id = ?",
                (stage, state_json, error_detail, job_id),
            )
            conn.execute(
                "INSERT INTO checkpoints (job_id, stage, state_json) VALUES (?, ?, ?)",
                (job_id, stage, state_json),
            )
            conn.execute(
                "INSERT INTO events_log (job_id, event_type, payload_json) VALUES (?, ?, ?)",
                (job_id, f"stage_{stage}", state_json),
            )
            if outbox_event is not None:
                dedup_key, ev_type, payload = outbox_event
                conn.execute(
                    "INSERT OR IGNORE INTO outbox (event_id, job_id, dedup_key, event_type, payload_json) VALUES (?, ?, ?, ?, ?)",
                    (f"ev-{uuid.uuid4().hex[:12]}", job_id, dedup_key, ev_type, json.dumps(payload)),
                )

    def list_events(self, job_id: str, *, after_seq: int = 0) -> list[tuple[int, str, str]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT seq, event_type, payload_json FROM events_log WHERE job_id = ? AND seq > ? ORDER BY seq ASC",
                (job_id, after_seq),
            ).fetchall()
        return [(int(r["seq"]), r["event_type"], r["payload_json"]) for r in rows]

    def drain_outbox(self, sink: Callable[[OutboxEvent], None]) -> int:
        dispatched_count = 0
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT event_id, job_id, dedup_key, event_type, payload_json, dispatched FROM outbox WHERE dispatched = 0"
            ).fetchall()
            for r in rows:
                ev = OutboxEvent(
                    event_id=r["event_id"],
                    job_id=r["job_id"],
                    dedup_key=r["dedup_key"],
                    event_type=r["event_type"],
                    payload_json=r["payload_json"],
                    dispatched=False,
                )
                sink(ev)
                conn.execute("UPDATE outbox SET dispatched = 1 WHERE event_id = ?", (ev.event_id,))
                dispatched_count += 1
        return dispatched_count


def run_durable_job(
    store: DurableStore,
    job_id: str,
    config: DiffSealConfig,
    *,
    evidence_root: Path | None = None,
    cache_dir: Path | None = None,
    provider: RepairProvider | None = None,
    backend: IsolationBackend | None = None,
    crash_after_stage: WorkflowStage | None = None,
    plan_fn: Callable[[RepairLoopRequest, DiffSealConfig], IssuePlan] | None = None,
) -> JobRecord:
    """Execute or resume a durable workflow job from its last committed checkpoint."""
    job = store.get_job(job_id)
    if job is None:
        raise KeyError(f"Unknown job_id: {job_id}")
    if job.stage in ("completed", "cancelled", "failed"):
        return job

    req = RepairLoopRequest.model_validate_json(job.request_json)
    state: dict[str, object] = json.loads(job.state_json)

    if job.cancel_requested:
        store.commit_checkpoint(job_id, "cancelled", state)
        return store.get_job(job_id)  # type: ignore[return-value]

    # Stage 1: Planning
    if job.stage == "queued":
        if plan_fn is not None:
            plan = plan_fn(req, config)
        else:
            plan = build_issue_plan(req, config, cache_dir=cache_dir)
        state["plan"] = plan.model_dump()
        if plan.status != "ready":
            store.commit_checkpoint(
                job_id,
                "failed",
                state,
                error_detail=plan.rejection_reason or plan.ambiguity.reason or plan.status,
            )
            return store.get_job(job_id)  # type: ignore[return-value]

        store.commit_checkpoint(
            job_id,
            "planned",
            state,
            outbox_event=(f"{job_id}:planned", "plan_ready", {"base_sha": plan.base_sha}),
        )
        if crash_after_stage == "planned":
            raise SimulatedCrashError("Simulated crash after 'planned' checkpoint")
        job = store.get_job(job_id)  # type: ignore[return-value]

    if job.cancel_requested:
        store.commit_checkpoint(job_id, "cancelled", state)
        return store.get_job(job_id)  # type: ignore[return-value]

    # Stage 2: Adaptive repair + PatchProof verification
    if job.stage == "planned":
        ev_dir = (
            (evidence_root / job_id)
            if evidence_root is not None
            else Path(config.evidence_root) / job_id
        )
        repair_res: AdaptiveRepairResult = run_adaptive_repair(
            req,
            config,
            evidence_dir=ev_dir,
            provider=provider,
            backend=backend,
        )
        state["repair"] = repair_res.model_dump()
        store.commit_checkpoint(
            job_id,
            "repaired",
            state,
            outbox_event=(
                f"{job_id}:repaired",
                "repair_finished",
                {"status": repair_res.status, "attempts_used": repair_res.attempts_used},
            ),
        )
        if crash_after_stage == "repaired":
            raise SimulatedCrashError("Simulated crash after 'repaired' checkpoint")
        job = store.get_job(job_id)  # type: ignore[return-value]

    # Stage 3: Final completion
    if job.stage == "repaired":
        store.commit_checkpoint(
            job_id,
            "completed",
            state,
            outbox_event=(f"{job_id}:completed", "job_completed", {"job_id": job_id}),
        )

    return store.get_job(job_id)  # type: ignore[return-value]
