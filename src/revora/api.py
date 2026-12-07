"""Phase 13 FastAPI backend with SSE event replay, cancellation, auth, and General Chat Mode."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import tempfile
from typing import Iterator
import uuid
import zipfile

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from revora.baseline import (
    DockerIsolationBackend,
    IsolationBackend,
    JUnitSummary,
    RuntimeUnavailableError,
    classify_outcome,
    parse_junit_xml,
)
from revora.chat_provider import ChatProvider, DeterministicChatProvider
from revora.chat_store import (
    ChatStore,
    SessionAccessError,
    SessionNotFoundError,
    VersionVerification,
    WorkspaceValidationError,
)
from revora.config import DiffSealConfig
from revora.models import RepairLoopRequest
from revora.orchestrator import DurableStore, run_durable_job
from revora.pg_orchestrator import PostgresDurableStore, run_langgraph_postgres_job
from revora.provider import RepairProvider
from revora.security import (
    ActionScope,
    Principal,
    SecurityPolicyError,
    assert_safe_write_path,
    authenticate_token,
    authorize_action,
    redact_secrets,
    sanitize_artifact,
)


class ChatCreateSessionRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    title: str = "New chat"


class ChatMessageRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    prompt: str
    attachments: list[str] = Field(default_factory=list)
    base_version_id: str | None = None

    @field_validator("prompt")
    @classmethod
    def _non_blank_prompt(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("prompt must not be blank")
        return value


class ChatHandoffRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    repo_path: str
    target_ref: str = "HEAD"
    task: str
    version_id: str | None = None
    confirmed: bool = False

    @field_validator("repo_path", "target_ref", "task")
    @classmethod
    def _non_blank_fields(cls, value: str, info) -> str:
        if not value.strip():
            raise ValueError(f"{info.field_name} must not be blank")
        return value


def create_app(
    *,
    store: DurableStore | PostgresDurableStore,
    config: DiffSealConfig | None = None,
    token_registry: dict[str, Principal] | None = None,
    evidence_root: Path | None = None,
    cache_dir: Path | None = None,
    provider: RepairProvider | None = None,
    backend: IsolationBackend | None = None,
    run_sync: bool = False,
    app_version: str | None = None,
    chat_store: ChatStore | None = None,
    chat_provider: ChatProvider | None = None,
) -> FastAPI:
    """Create the Revora FastAPI backend with Repository Mode and General Chat Mode."""
    resolved_version = (
        app_version
        or os.environ.get("REVORA_APP_VERSION")
        or os.environ.get("DIFFSEAL_APP_VERSION")
        or "0.1.0"
    )
    app = FastAPI(title="Revora Backend API", version=resolved_version)
    active_config = config or DiffSealConfig()
    registry = token_registry or {
        "revora-dev-token": Principal(
            subject="local-operator", scopes=["read", "run", "cancel", "publish"]
        ),
        "diffseal-dev-token": Principal(
            subject="local-operator", scopes=["read", "run", "cancel", "publish"]
        ),
    }
    if chat_store is not None:
        active_chat_store = chat_store
    elif isinstance(store, DurableStore):
        active_chat_store = ChatStore(store.db_path.with_name(f"{store.db_path.stem}-chat.db"))
    else:
        active_chat_store = ChatStore(
            Path(os.environ.get("REVORA_CHAT_DB_PATH") or ".revora-chat.db")
        )
    active_chat_provider: ChatProvider = chat_provider or DeterministicChatProvider()
    resolved_evidence_root = (
        evidence_root
        or Path(
            os.environ.get("REVORA_EVIDENCE_ROOT")
            or os.environ.get("DIFFSEAL_EVIDENCE_ROOT")
            or active_config.evidence_root
        )
    ).resolve()

    def _require_scope(scope: ActionScope):
        def _dep(authorization: str | None = Header(default=None)) -> Principal:
            token = None
            if authorization and authorization.lower().startswith("bearer "):
                token = authorization[7:].strip()
            try:
                principal = authenticate_token(token, registry)
            except SecurityPolicyError as exc:
                raise HTTPException(status_code=401, detail=str(exc)) from exc
            try:
                authorize_action(principal, scope)
            except SecurityPolicyError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            return principal

        return _dep

    def _execute_job(job_id: str) -> None:
        if isinstance(store, PostgresDurableStore):
            run_langgraph_postgres_job(
                store.dsn,
                job_id,
                active_config,
                evidence_root=evidence_root,
                cache_dir=cache_dir,
                provider=provider,
                backend=backend,
            )
            return
        run_durable_job(
            store,
            job_id,
            active_config,
            evidence_root=evidence_root,
            cache_dir=cache_dir,
            provider=provider,
            backend=backend,
        )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/version")
    def version() -> dict[str, str]:
        return {"version": app.version}

    @app.post("/runs", status_code=202)
    def submit_run(
        req: RepairLoopRequest,
        background_tasks: BackgroundTasks,
        _principal: Principal = Depends(_require_scope("run")),
    ) -> dict[str, str]:
        job = store.enqueue_job(req)
        ext_worker = os.environ.get("REVORA_EXTERNAL_WORKER") or os.environ.get(
            "DIFFSEAL_EXTERNAL_WORKER"
        )
        if ext_worker == "1":
            return {"job_id": job.job_id, "stage": job.stage}
        if run_sync:
            _execute_job(job.job_id)
            updated = store.get_job(job.job_id)
            assert updated is not None
            return {"job_id": updated.job_id, "stage": updated.stage}
        background_tasks.add_task(_execute_job, job.job_id)
        return {"job_id": job.job_id, "stage": job.stage}

    @app.get("/runs/{job_id}")
    def get_run(
        job_id: str,
        _principal: Principal = Depends(_require_scope("read")),
    ) -> dict[str, object]:
        job = store.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Run {job_id} not found")
        return {
            "job_id": job.job_id,
            "stage": job.stage,
            "cancel_requested": job.cancel_requested,
            "error_detail": job.error_detail,
        }

    @app.post("/runs/{job_id}/cancel")
    def cancel_run(
        job_id: str,
        _principal: Principal = Depends(_require_scope("cancel")),
    ) -> dict[str, object]:
        if store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail=f"Run {job_id} not found")
        store.request_cancel(job_id)
        return {"job_id": job_id, "cancel_requested": True}

    @app.get("/runs/{job_id}/events")
    def stream_events(
        job_id: str,
        request: Request,
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
        after_seq: int = 0,
        _principal: Principal = Depends(_require_scope("read")),
    ) -> StreamingResponse:
        if store.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail=f"Run {job_id} not found")

        cursor = after_seq
        if last_event_id is not None:
            try:
                cursor = max(cursor, int(last_event_id))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid Last-Event-ID") from exc

        def _event_iter() -> Iterator[str]:
            events = store.list_events(job_id, after_seq=cursor)
            for seq, ev_type, payload_json in events:
                yield f"id: {seq}\nevent: {ev_type}\ndata: {payload_json}\n\n"

        return StreamingResponse(_event_iter(), media_type="text/event-stream")

    @app.get("/runs/{job_id}/diff")
    def get_diff(
        job_id: str,
        _principal: Principal = Depends(_require_scope("read")),
    ) -> dict[str, object]:
        job = store.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Run {job_id} not found")
        state = json.loads(job.state_json)
        repair = state.get("repair") or {}
        return {
            "job_id": job.job_id,
            "stage": job.stage,
            "winning_patch": repair.get("winning_patch"),
        }

    @app.get("/runs/{job_id}/evidence")
    def get_evidence(
        job_id: str,
        _principal: Principal = Depends(_require_scope("read")),
    ) -> dict[str, object]:
        job = store.get_job(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"Run {job_id} not found")
        state = json.loads(job.state_json)
        return {
            "job_id": job.job_id,
            "stage": job.stage,
            "evidence": sanitize_artifact(state),
        }

    def _map_chat_error(exc: Exception) -> HTTPException:
        if isinstance(exc, SessionNotFoundError):
            return HTTPException(status_code=404, detail=str(exc))
        if isinstance(exc, SessionAccessError):
            return HTTPException(status_code=403, detail=str(exc))
        if isinstance(exc, WorkspaceValidationError):
            return HTTPException(status_code=400, detail=str(exc))
        return HTTPException(status_code=500, detail=str(exc))

    @app.get("/chat/sessions")
    def list_chat_sessions(
        principal: Principal = Depends(_require_scope("read")),
    ) -> list[dict[str, object]]:
        sessions = active_chat_store.list_sessions(owner_subject=principal.subject)
        return [s.model_dump() for s in sessions]

    @app.post("/chat/sessions", status_code=201)
    def create_chat_session(
        req: ChatCreateSessionRequest | None = None,
        principal: Principal = Depends(_require_scope("run")),
    ) -> dict[str, object]:
        title = req.title if req is not None else "New chat"
        session = active_chat_store.create_session(
            owner_subject=principal.subject,
            title=title,
        )
        return session.model_dump()

    @app.get("/chat/sessions/{session_id}")
    def get_chat_session(
        session_id: str,
        principal: Principal = Depends(_require_scope("read")),
    ) -> dict[str, object]:
        try:
            detail = active_chat_store.get_session(
                session_id=session_id,
                owner_subject=principal.subject,
            )
        except (SessionNotFoundError, SessionAccessError) as exc:
            raise _map_chat_error(exc) from exc
        return detail.model_dump()

    @app.post("/chat/sessions/{session_id}/messages/stream")
    def stream_chat_message(
        session_id: str,
        req: ChatMessageRequest,
        principal: Principal = Depends(_require_scope("run")),
    ) -> StreamingResponse:
        try:
            session_detail = active_chat_store.get_session(
                session_id=session_id,
                owner_subject=principal.subject,
            )
        except (SessionNotFoundError, SessionAccessError) as exc:
            raise _map_chat_error(exc) from exc

        current_files: dict[str, str] | None = None
        parent_version_id: str | None = None
        if req.base_version_id:
            try:
                base_ver = active_chat_store.get_version(
                    session_id=session_id,
                    version_id=req.base_version_id,
                    owner_subject=principal.subject,
                )
            except (SessionNotFoundError, SessionAccessError) as exc:
                raise _map_chat_error(exc) from exc
            current_files = dict(base_ver.files)
            parent_version_id = base_ver.version_id
        elif session_detail.versions:
            latest = session_detail.versions[-1]
            current_files = dict(latest.files)
            parent_version_id = latest.version_id

        history = [{"role": m.role, "content": m.content} for m in session_detail.messages]
        turn = active_chat_provider.generate_turn(
            prompt=req.prompt,
            attachments=req.attachments,
            current_files=current_files,
            history=history,
        )

        created_version = None
        if turn.files is not None:
            try:
                created_version = active_chat_store.create_version(
                    session_id=session_id,
                    owner_subject=principal.subject,
                    files=turn.files,
                    summary=turn.version_summary or "Generated workspace update",
                    parent_version_id=parent_version_id,
                )
            except WorkspaceValidationError as exc:
                raise _map_chat_error(exc) from exc

        if session_detail.title == "New chat" and turn.suggested_title:
            active_chat_store.update_session_title(
                session_id=session_id,
                owner_subject=principal.subject,
                title=turn.suggested_title,
            )

        user_msg = active_chat_store.add_message(
            session_id=session_id,
            owner_subject=principal.subject,
            role="user",
            content=req.prompt,
        )
        assistant_msg = active_chat_store.add_message(
            session_id=session_id,
            owner_subject=principal.subject,
            role="assistant",
            content=turn.reply,
            version_id=created_version.version_id if created_version else None,
        )
        updated_session = active_chat_store.get_session(
            session_id=session_id,
            owner_subject=principal.subject,
        )

        def _sse_iter() -> Iterator[str]:
            seq = 1
            for chunk in active_chat_provider.stream_reply_chunks(turn.reply):
                payload = json.dumps({"text": chunk})
                yield f"id: {seq}\nevent: delta\ndata: {payload}\n\n"
                seq += 1
            if created_version is not None:
                yield f"id: {seq}\nevent: version\ndata: {created_version.model_dump_json()}\n\n"
                seq += 1
            done_payload = json.dumps(
                {
                    "provider": turn.provider_name,
                    "model": turn.model_name,
                    "user_message": user_msg.model_dump(),
                    "assistant_message": assistant_msg.model_dump(),
                    "version_id": created_version.version_id if created_version else None,
                    "session": updated_session.model_dump(),
                }
            )
            yield f"id: {seq}\nevent: done\ndata: {done_payload}\n\n"

        return StreamingResponse(_sse_iter(), media_type="text/event-stream")

    @app.get("/chat/sessions/{session_id}/versions/{version_id}")
    def get_chat_version(
        session_id: str,
        version_id: str,
        principal: Principal = Depends(_require_scope("read")),
    ) -> dict[str, object]:
        try:
            ver = active_chat_store.get_version(
                session_id=session_id,
                version_id=version_id,
                owner_subject=principal.subject,
            )
        except (SessionNotFoundError, SessionAccessError) as exc:
            raise _map_chat_error(exc) from exc
        return ver.model_dump()

    @app.get("/chat/sessions/{session_id}/versions/{version_id}/diff")
    def get_chat_version_diff(
        session_id: str,
        version_id: str,
        principal: Principal = Depends(_require_scope("read")),
    ) -> dict[str, object]:
        try:
            ver = active_chat_store.get_version(
                session_id=session_id,
                version_id=version_id,
                owner_subject=principal.subject,
            )
        except (SessionNotFoundError, SessionAccessError) as exc:
            raise _map_chat_error(exc) from exc
        return {
            "version_id": ver.version_id,
            "version_number": ver.version_number,
            "parent_version_id": ver.parent_version_id,
            "diff": ver.diff.model_dump(),
        }

    @app.post("/chat/sessions/{session_id}/versions/{version_id}/verify")
    def verify_chat_version(
        session_id: str,
        version_id: str,
        principal: Principal = Depends(_require_scope("run")),
    ) -> dict[str, object]:
        try:
            ver = active_chat_store.get_version(
                session_id=session_id,
                version_id=version_id,
                owner_subject=principal.subject,
            )
        except (SessionNotFoundError, SessionAccessError) as exc:
            raise _map_chat_error(exc) from exc

        active_backend = backend or DockerIsolationBackend(active_config.runtime_image)
        ev_dir = resolved_evidence_root / "chat-verify" / version_id
        ev_dir.mkdir(parents=True, exist_ok=True)
        has_tests_dir = any(p.startswith("tests/") for p in ver.files)
        pytest_args = ["tests", "-q"] if has_tests_dir else ["-q"]
        checks_performed = [f"isolated_pytest:{' '.join(pytest_args)}"]
        now_iso = datetime.now(timezone.utc).isoformat()

        with tempfile.TemporaryDirectory(prefix=f"revora-chat-verify-{version_id}-") as tmp_dir:
            ws_dir = Path(tmp_dir)
            for rel_path, content in ver.files.items():
                dest = assert_safe_write_path(ws_dir, ws_dir / rel_path)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(content, encoding="utf-8")

            try:
                exec_out = active_backend.run_pytest(
                    workspace_dir=ws_dir,
                    evidence_dir=ev_dir,
                    pytest_args=pytest_args,
                    timeout_seconds=active_config.timeout_seconds,
                )
            except RuntimeUnavailableError as exc:
                verification = VersionVerification(
                    status="unverified",
                    checks_performed=checks_performed,
                    outcome="runtime_unavailable",
                    detail=redact_secrets(str(exc)),
                    evidence_dir=str(ev_dir),
                    verified_at=now_iso,
                )
                updated = active_chat_store.record_verification(
                    session_id=session_id,
                    version_id=version_id,
                    owner_subject=principal.subject,
                    verification=verification,
                )
                return updated.model_dump()

        junit_path = ev_dir / "junit.xml"
        junit_summary = parse_junit_xml(junit_path)
        outcome = classify_outcome(
            exit_code=exec_out.exit_code,
            timed_out=exec_out.timed_out,
            runner_error=exec_out.runner_error,
            junit=junit_summary,
        )
        detail = exec_out.runner_error or junit_summary.validation_error or outcome
        status = "passed" if outcome == "passed" else "failed"
        verification = VersionVerification(
            status=status,
            checks_performed=checks_performed,
            outcome=outcome,
            exit_code=exec_out.exit_code,
            runtime_identity=exec_out.runtime_identity,
            tests_total=junit_summary.total,
            tests_passed=junit_summary.passed,
            tests_failed=junit_summary.failed,
            tests_errors=junit_summary.errors,
            tests_skipped=junit_summary.skipped,
            stdout=redact_secrets(exec_out.stdout),
            stderr=redact_secrets(exec_out.stderr),
            evidence_dir=str(ev_dir),
            detail=redact_secrets(detail),
            verified_at=now_iso,
        )
        updated = active_chat_store.record_verification(
            session_id=session_id,
            version_id=version_id,
            owner_subject=principal.subject,
            verification=verification,
        )
        return updated.model_dump()

    @app.get("/chat/sessions/{session_id}/versions/{version_id}/zip")
    def download_chat_version_zip(
        session_id: str,
        version_id: str,
        principal: Principal = Depends(_require_scope("read")),
    ) -> Response:
        try:
            ver = active_chat_store.get_version(
                session_id=session_id,
                version_id=version_id,
                owner_subject=principal.subject,
            )
        except (SessionNotFoundError, SessionAccessError) as exc:
            raise _map_chat_error(exc) from exc

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel_path in sorted(ver.files):
                info = zipfile.ZipInfo(filename=rel_path, date_time=(2026, 1, 1, 0, 0, 0))
                info.external_attr = 0o644 << 16
                zf.writestr(info, ver.files[rel_path].encode("utf-8"))

        return Response(
            content=buf.getvalue(),
            media_type="application/zip",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="revora-workspace-v{ver.version_number}.zip"'
                )
            },
        )

    @app.post("/chat/sessions/{session_id}/handoff", status_code=202)
    def handoff_chat_to_repository(
        session_id: str,
        req: ChatHandoffRequest,
        background_tasks: BackgroundTasks,
        principal: Principal = Depends(_require_scope("run")),
    ) -> dict[str, object]:
        try:
            active_chat_store.get_session(
                session_id=session_id,
                owner_subject=principal.subject,
            )
            if req.version_id is not None:
                active_chat_store.get_version(
                    session_id=session_id,
                    version_id=req.version_id,
                    owner_subject=principal.subject,
                )
        except (SessionNotFoundError, SessionAccessError) as exc:
            raise _map_chat_error(exc) from exc

        if not req.confirmed:
            raise HTTPException(
                status_code=400,
                detail="Explicit confirmation is required before starting a repository run.",
            )

        repair_req = RepairLoopRequest(
            issue_id=f"chat-{uuid.uuid4().hex[:8]}",
            title=req.task[:80],
            description=req.task,
            repo_path=req.repo_path,
            target_ref=req.target_ref,
        )
        job = store.enqueue_job(repair_req)
        ext_worker = os.environ.get("REVORA_EXTERNAL_WORKER") or os.environ.get(
            "DIFFSEAL_EXTERNAL_WORKER"
        )
        if ext_worker == "1":
            return {
                "job_id": job.job_id,
                "stage": job.stage,
                "repo_path": req.repo_path,
                "target_ref": req.target_ref,
                "task": req.task,
                "confirmed": True,
            }
        if run_sync:
            _execute_job(job.job_id)
            updated = store.get_job(job.job_id)
            assert updated is not None
            return {
                "job_id": updated.job_id,
                "stage": updated.stage,
                "repo_path": req.repo_path,
                "target_ref": req.target_ref,
                "task": req.task,
                "confirmed": True,
            }
        background_tasks.add_task(_execute_job, job.job_id)
        return {
            "job_id": job.job_id,
            "stage": job.stage,
            "repo_path": req.repo_path,
            "target_ref": req.target_ref,
            "task": req.task,
            "confirmed": True,
        }

    return app


def create_default_app() -> FastAPI:
    """Zero-argument FastAPI factory reading REVORA_DATABASE_URL / DIFFSEAL_DATABASE_URL."""
    db_url = os.environ.get("REVORA_DATABASE_URL") or os.environ.get("DIFFSEAL_DATABASE_URL")
    if db_url:
        store: DurableStore | PostgresDurableStore = PostgresDurableStore(db_url)
    else:
        sqlite_path = Path(
            os.environ.get("REVORA_SQLITE_PATH")
            or os.environ.get("DIFFSEAL_SQLITE_PATH")
            or ".diffseal-api.db"
        )
        store = DurableStore(sqlite_path)
    return create_app(store=store)
