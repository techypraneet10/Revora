"""Phase 11 LangGraph + PostgreSQL durable orchestration, checkpoints, queue, and outbox."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, TypedDict
import uuid

from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
import psycopg
from psycopg.rows import dict_row

from revora.adaptive import run_adaptive_repair
from revora.baseline import IsolationBackend
from revora.config import DiffSealConfig
from revora.models import RepairLoopRequest
from revora.orchestrator import JobRecord, OutboxEvent, SimulatedCrashError, WorkflowStage
from revora.planning import IssuePlan, build_issue_plan
from revora.provider import RepairProvider


class RepairGraphState(TypedDict, total=False):
    job_id: str
    stage: str
    plan: dict[str, object]
    repair: dict[str, object]
    error_detail: str | None


class PostgresDurableStore:
    """PostgreSQL-backed durable job queue, checkpoint metadata, event log, and outbox."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self._init_schema()

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(self.dsn, row_factory=dict_row)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS jobs (
                        job_id TEXT PRIMARY KEY,
                        stage TEXT NOT NULL,
                        request_json TEXT NOT NULL,
                        state_json TEXT NOT NULL,
                        cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
                        error_detail TEXT,
                        owner_subject TEXT
                    );
                    ALTER TABLE jobs ADD COLUMN IF NOT EXISTS owner_subject TEXT;
                    CREATE TABLE IF NOT EXISTS outbox (
                        event_id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL,
                        dedup_key TEXT NOT NULL UNIQUE,
                        event_type TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        dispatched BOOLEAN NOT NULL DEFAULT FALSE
                    );
                    CREATE TABLE IF NOT EXISTS events_log (
                        seq BIGSERIAL PRIMARY KEY,
                        job_id TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        payload_json TEXT NOT NULL
                    );
                    """
                )
            conn.commit()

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
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO jobs (job_id, stage, request_json, state_json, owner_subject) VALUES (%s, %s, %s, %s, %s)",
                    (jid, "queued", req_json, state_json, owner_subject),
                )
                cur.execute(
                    "INSERT INTO events_log (job_id, event_type, payload_json) VALUES (%s, %s, %s)",
                    (jid, "job_queued", json.dumps({"stage": "queued"})),
                )
            conn.commit()
        return self.get_job(jid)  # type: ignore[return-value]

    def get_job(self, job_id: str) -> JobRecord | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM jobs WHERE job_id = %s", (job_id,))
                row = cur.fetchone()
        if row is None:
            return None
        return JobRecord(
            job_id=row["job_id"],
            stage=row["stage"],
            request_json=row["request_json"],
            state_json=row["state_json"],
            cancel_requested=bool(row["cancel_requested"]),
            error_detail=row["error_detail"],
            owner_subject=row.get("owner_subject"),
        )

    def request_cancel(self, job_id: str) -> bool:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE jobs SET cancel_requested = TRUE WHERE job_id = %s",
                    (job_id,),
                )
                updated = cur.rowcount > 0
                if updated:
                    cur.execute(
                        "INSERT INTO events_log (job_id, event_type, payload_json) VALUES (%s, %s, %s)",
                        (job_id, "cancel_requested", json.dumps({"job_id": job_id})),
                    )
            conn.commit()
        return updated

    def claim_next_queued_job(self) -> JobRecord | None:
        """Atomically claim the next queued job using FOR UPDATE SKIP LOCKED."""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT job_id FROM jobs
                    WHERE stage = 'queued'
                    ORDER BY job_id ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                    """
                )
                row = cur.fetchone()
                if row is None:
                    conn.commit()
                    return None
                jid = row["job_id"]
                cur.execute(
                    "UPDATE jobs SET stage = 'claimed' WHERE job_id = %s",
                    (jid,),
                )
                cur.execute(
                    "INSERT INTO events_log (job_id, event_type, payload_json) VALUES (%s, %s, %s)",
                    (jid, "job_claimed", json.dumps({"job_id": jid, "stage": "claimed"})),
                )
                cur.execute("SELECT * FROM jobs WHERE job_id = %s", (jid,))
                claimed = cur.fetchone()
            conn.commit()
        if claimed is None:
            return None
        return JobRecord(
            job_id=claimed["job_id"],
            stage=claimed["stage"],
            request_json=claimed["request_json"],
            state_json=claimed["state_json"],
            cancel_requested=bool(claimed["cancel_requested"]),
            error_detail=claimed["error_detail"],
        )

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
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE jobs SET stage = %s, state_json = %s, error_detail = %s WHERE job_id = %s",
                    (stage, state_json, error_detail, job_id),
                )
                cur.execute(
                    "INSERT INTO events_log (job_id, event_type, payload_json) VALUES (%s, %s, %s)",
                    (job_id, f"stage_{stage}", state_json),
                )
                if outbox_event is not None:
                    dedup_key, ev_type, payload = outbox_event
                    cur.execute(
                        """
                        INSERT INTO outbox (event_id, job_id, dedup_key, event_type, payload_json)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (dedup_key) DO NOTHING
                        """,
                        (f"ev-{uuid.uuid4().hex[:12]}", job_id, dedup_key, ev_type, json.dumps(payload)),
                    )
            conn.commit()

    def list_events(self, job_id: str, *, after_seq: int = 0) -> list[tuple[int, str, str]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT seq, event_type, payload_json FROM events_log WHERE job_id = %s AND seq > %s ORDER BY seq ASC",
                    (job_id, after_seq),
                )
                rows = cur.fetchall()
        return [(int(r["seq"]), r["event_type"], r["payload_json"]) for r in rows]

    def drain_outbox(self, sink: Callable[[OutboxEvent], None]) -> int:
        dispatched_count = 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT event_id, job_id, dedup_key, event_type, payload_json FROM outbox WHERE dispatched = FALSE ORDER BY event_id"
                )
                rows = cur.fetchall()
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
                    cur.execute("UPDATE outbox SET dispatched = TRUE WHERE event_id = %s", (ev.event_id,))
                    dispatched_count += 1
            conn.commit()
        return dispatched_count


def build_repair_graph(
    store: PostgresDurableStore,
    config: DiffSealConfig,
    *,
    checkpointer: PostgresSaver,
    evidence_root: Path | None = None,
    cache_dir: Path | None = None,
    provider: RepairProvider | None = None,
    backend: IsolationBackend | None = None,
    plan_fn: Callable[[RepairLoopRequest, DiffSealConfig], IssuePlan] | None = None,
    on_after_plan: Callable[[], None] | None = None,
):
    """Build and compile the LangGraph StateGraph backed by PostgresSaver."""

    def plan_node(state: RepairGraphState) -> RepairGraphState:
        job_id = state["job_id"]
        job = store.get_job(job_id)
        assert job is not None
        req = RepairLoopRequest.model_validate_json(job.request_json)
        plan = plan_fn(req, config) if plan_fn is not None else build_issue_plan(req, config, cache_dir=cache_dir)
        new_state: dict[str, object] = {"plan": plan.model_dump()}
        if plan.status != "ready":
            err = plan.rejection_reason or plan.ambiguity.reason or plan.status
            store.commit_checkpoint(job_id, "failed", new_state, error_detail=err)
            return {"job_id": job_id, "stage": "failed", "plan": plan.model_dump(), "error_detail": err}
        store.commit_checkpoint(
            job_id,
            "planned",
            new_state,
            outbox_event=(f"{job_id}:planned", "plan_ready", {"base_sha": plan.base_sha}),
        )
        return {"job_id": job_id, "stage": "planned", "plan": plan.model_dump()}

    def repair_node(state: RepairGraphState) -> RepairGraphState:
        job_id = state["job_id"]
        if state.get("stage") == "failed":
            return state
        job = store.get_job(job_id)
        assert job is not None
        if job.cancel_requested:
            store.commit_checkpoint(job_id, "cancelled", json.loads(job.state_json))
            return {"job_id": job_id, "stage": "cancelled"}

        req = RepairLoopRequest.model_validate_json(job.request_json)
        ev_dir = (
            (evidence_root / job_id) if evidence_root is not None else Path(config.evidence_root) / job_id
        )
        res = run_adaptive_repair(
            req,
            config,
            evidence_dir=ev_dir,
            provider=provider,
            backend=backend,
        )
        merged = {**json.loads(job.state_json), "repair": res.model_dump()}
        store.commit_checkpoint(
            job_id,
            "repaired",
            merged,
            outbox_event=(
                f"{job_id}:repaired",
                "repair_finished",
                {"status": res.status, "attempts_used": res.attempts_used},
            ),
        )
        return {"job_id": job_id, "stage": "repaired", "repair": res.model_dump()}

    def complete_node(state: RepairGraphState) -> RepairGraphState:
        job_id = state["job_id"]
        if state.get("stage") in ("failed", "cancelled"):
            return state
        job = store.get_job(job_id)
        assert job is not None
        store.commit_checkpoint(
            job_id,
            "completed",
            json.loads(job.state_json),
            outbox_event=(f"{job_id}:completed", "job_completed", {"job_id": job_id}),
        )
        return {"job_id": job_id, "stage": "completed"}

    builder = StateGraph(RepairGraphState)
    builder.add_node("plan", plan_node)
    builder.add_node("repair", repair_node)
    builder.add_node("complete", complete_node)
    builder.add_edge(START, "plan")
    builder.add_edge("plan", "repair")
    builder.add_edge("repair", "complete")
    builder.add_edge("complete", END)
    interrupt_after = ["plan"] if on_after_plan is not None else None
    return builder.compile(checkpointer=checkpointer, interrupt_after=interrupt_after)


def run_langgraph_postgres_job(
    dsn: str,
    job_id: str,
    config: DiffSealConfig,
    *,
    evidence_root: Path | None = None,
    cache_dir: Path | None = None,
    provider: RepairProvider | None = None,
    backend: IsolationBackend | None = None,
    plan_fn: Callable[[RepairLoopRequest, DiffSealConfig], IssuePlan] | None = None,
    on_after_plan: Callable[[], None] | None = None,
) -> JobRecord:
    """Execute or resume a durable LangGraph workflow backed by PostgresSaver."""
    store = PostgresDurableStore(dsn)
    job = store.get_job(job_id)
    if job is None:
        raise KeyError(f"Unknown job_id: {job_id}")
    if job.stage in ("completed", "cancelled", "failed"):
        return job

    with PostgresSaver.from_conn_string(dsn) as checkpointer:
        checkpointer.setup()
        graph = build_repair_graph(
            store,
            config,
            checkpointer=checkpointer,
            evidence_root=evidence_root,
            cache_dir=cache_dir,
            provider=provider,
            backend=backend,
            plan_fn=plan_fn,
            on_after_plan=on_after_plan,
        )
        lg_config = {"configurable": {"thread_id": job_id}}
        snapshot = graph.get_state(lg_config)
        initial = None if snapshot.next else {"job_id": job_id, "stage": "queued"}
        graph.invoke(initial, config=lg_config)
        if on_after_plan is not None:
            on_after_plan()

    return store.get_job(job_id)  # type: ignore[return-value]
