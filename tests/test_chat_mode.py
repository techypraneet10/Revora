from __future__ import annotations

import io
import json
from pathlib import Path
import zipfile

from fastapi.testclient import TestClient

from revora.api import create_app
from revora.baseline import ExecutionOutput, RuntimeUnavailableError
from revora.chat_provider import ChatTurnResult, DeterministicChatProvider
from revora.chat_store import (
    MAX_FILE_BYTES,
    ChatStore,
    WorkspaceValidationError,
    validate_workspace_files,
)
from revora.orchestrator import DurableStore
from revora.security import Principal


class _FakePassingBackend:
    """Test-only IsolationBackend that runs pytest-like verification and writes junit.xml."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def run_pytest(
        self,
        *,
        workspace_dir: Path,
        evidence_dir: Path,
        pytest_args: list[str],
        timeout_seconds: int,
    ) -> ExecutionOutput:
        self.calls.append(
            {
                "files": sorted(
                    p.relative_to(workspace_dir).as_posix()
                    for p in workspace_dir.rglob("*")
                    if p.is_file()
                ),
                "pytest_args": pytest_args,
                "timeout_seconds": timeout_seconds,
            }
        )
        (evidence_dir / "junit.xml").write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<testsuite name="pytest" tests="2" failures="0" errors="0" skipped="0">'
            '<testcase classname="tests.test_app" name="test_create_and_list_notes" time="0.01"/>'
            '<testcase classname="tests.test_app" name="test_smoke" time="0.01"/>'
            "</testsuite>",
            encoding="utf-8",
        )
        return ExecutionOutput(
            runtime_identity="sha256:fake-isolated-runner",
            pytest_command=["python", "-m", "pytest", *pytest_args],
            exit_code=0,
            timed_out=False,
            runner_error=None,
            stdout="2 passed in 0.02s\n",
            stderr="",
        )


class _UnavailableBackend:
    def run_pytest(
        self,
        *,
        workspace_dir: Path,
        evidence_dir: Path,
        pytest_args: list[str],
        timeout_seconds: int,
    ) -> ExecutionOutput:
        raise RuntimeUnavailableError("Docker daemon is unavailable")


def _make_client(tmp_path: Path, *, backend=None, chat_provider=None) -> tuple[TestClient, DurableStore]:
    store = DurableStore(tmp_path / "api.db")
    chat_store = ChatStore(tmp_path / "chat.db")
    registry = {
        "alice-token": Principal(subject="alice", scopes=["read", "run", "cancel", "publish"]),
        "bob-token": Principal(subject="bob", scopes=["read", "run", "cancel", "publish"]),
        "reader-token": Principal(subject="reader", scopes=["read"]),
    }
    app = create_app(
        store=store,
        chat_store=chat_store,
        token_registry=registry,
        evidence_root=tmp_path / "evidence",
        backend=backend,
        chat_provider=chat_provider,
    )
    return TestClient(app), store


def _parse_sse(raw_text: str) -> list[tuple[str, dict[str, object]]]:
    events: list[tuple[str, dict[str, object]]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        ev_name = "message"
        data_line = "{}"
        for line in block.splitlines():
            if line.startswith("event:"):
                ev_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data_line = line.split(":", 1)[1].strip()
        events.append((ev_name, json.loads(data_line)))
    return events


def test_streamed_coding_question_without_repository(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path, backend=_FakePassingBackend())
    headers = {"Authorization": "Bearer alice-token"}

    sess_res = client.post("/chat/sessions", json={"title": "New chat"}, headers=headers)
    assert sess_res.status_code == 201
    session_id = sess_res.json()["session_id"]

    stream_res = client.post(
        f"/chat/sessions/{session_id}/messages/stream",
        json={"prompt": "Explain why paginate() drops the last item when end = start + page_size - 1"},
        headers=headers,
    )
    assert stream_res.status_code == 200
    assert stream_res.headers["content-type"].startswith("text/event-stream")

    events = _parse_sse(stream_res.text)
    deltas = [payload["text"] for ev, payload in events if ev == "delta"]
    done_events = [payload for ev, payload in events if ev == "done"]
    assert len(deltas) >= 2
    assert len(done_events) == 1
    assert done_events[0]["provider"] == "deterministic-local"
    assert done_events[0]["version_id"] is None
    assert "".join(str(d) for d in deltas).strip() != ""


def test_scaffold_revision_diff_zip_and_verification_isolation(tmp_path: Path) -> None:
    backend = _FakePassingBackend()
    client, _ = _make_client(tmp_path, backend=backend)
    headers = {"Authorization": "Bearer alice-token"}

    session_id = client.post("/chat/sessions", json={}, headers=headers).json()["session_id"]

    # Turn 1: Generate FastAPI + SQLite scaffold (v1)
    r1 = client.post(
        f"/chat/sessions/{session_id}/messages/stream",
        json={"prompt": "Generate a small FastAPI and SQLite scaffold with tests"},
        headers=headers,
    )
    assert r1.status_code == 200
    events1 = _parse_sse(r1.text)
    v1 = next(p for ev, p in events1 if ev == "version")
    assert v1["version_number"] == 1
    assert v1["verification_status"] == "generated"
    assert v1["verification"] is None
    assert "app/main.py" in v1["files"]
    assert "app/db.py" in v1["files"]
    assert "README.md" in v1["files"]
    v1_readme = v1["files"]["README.md"]
    v1_db = v1["files"]["app/db.py"]

    # Verify v1 in isolated runner
    verify_res = client.post(
        f"/chat/sessions/{session_id}/versions/{v1['version_id']}/verify",
        headers=headers,
    )
    assert verify_res.status_code == 200
    v1_verified = verify_res.json()
    assert v1_verified["verification_status"] == "passed"
    assert v1_verified["verification"]["outcome"] == "passed"
    assert v1_verified["verification"]["tests_passed"] == 2
    assert v1_verified["verification"]["runtime_identity"] == "sha256:fake-isolated-runner"
    assert Path(v1_verified["verification"]["evidence_dir"]).exists()

    # Turn 2: Revise scaffold in plain English (v2)
    r2 = client.post(
        f"/chat/sessions/{session_id}/messages/stream",
        json={"prompt": "Add a /health endpoint and test", "base_version_id": v1["version_id"]},
        headers=headers,
    )
    assert r2.status_code == 200
    events2 = _parse_sse(r2.text)
    v2 = next(p for ev, p in events2 if ev == "version")
    assert v2["version_number"] == 2
    assert v2["parent_version_id"] == v1["version_id"]
    # New revision must NOT inherit v1's passed verification result
    assert v2["verification_status"] == "generated"
    assert v2["verification"] is None

    # Check diff and preservation of unrelated files + v1 immutability
    diff_res = client.get(
        f"/chat/sessions/{session_id}/versions/{v2['version_id']}/diff",
        headers=headers,
    )
    assert diff_res.status_code == 200
    diff = diff_res.json()["diff"]
    assert "app/routes_health.py" in diff["added"]
    assert "app/main.py" in diff["changed"]
    assert "README.md" not in diff["changed"]
    assert "app/db.py" not in diff["changed"]
    assert v2["files"]["README.md"] == v1_readme
    assert v2["files"]["app/db.py"] == v1_db
    assert "+++ b/app/main.py" in diff["unified_diff"]

    # Ensure v1 remained immutable and kept its verification
    v1_refetch = client.get(
        f"/chat/sessions/{session_id}/versions/{v1['version_id']}",
        headers=headers,
    ).json()
    assert "/health" not in v1_refetch["files"]["app/main.py"]
    assert v1_refetch["verification_status"] == "passed"

    # Download ZIP for v1 and verify exact contents
    zip_res = client.get(
        f"/chat/sessions/{session_id}/versions/{v1['version_id']}/zip",
        headers=headers,
    )
    assert zip_res.status_code == 200
    assert zip_res.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(zip_res.content), "r") as zf:
        assert sorted(zf.namelist()) == sorted(v1["files"].keys())
        for name in zf.namelist():
            assert zf.read(name).decode("utf-8") == v1["files"][name]


def test_unavailable_runner_marks_version_unverified(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path, backend=_UnavailableBackend())
    headers = {"Authorization": "Bearer alice-token"}
    session_id = client.post("/chat/sessions", json={}, headers=headers).json()["session_id"]

    r1 = client.post(
        f"/chat/sessions/{session_id}/messages/stream",
        json={"prompt": "Generate a small FastAPI and SQLite scaffold"},
        headers=headers,
    )
    v1 = next(p for ev, p in _parse_sse(r1.text) if ev == "version")
    verify_res = client.post(
        f"/chat/sessions/{session_id}/versions/{v1['version_id']}/verify",
        headers=headers,
    )
    assert verify_res.status_code == 200
    body = verify_res.json()
    assert body["verification_status"] == "unverified"
    assert body["verification"]["outcome"] == "runtime_unavailable"


def test_cross_user_access_rejected(tmp_path: Path) -> None:
    client, _ = _make_client(tmp_path, backend=_FakePassingBackend())
    alice = {"Authorization": "Bearer alice-token"}
    bob = {"Authorization": "Bearer bob-token"}

    session_id = client.post("/chat/sessions", json={"title": "Alice private"}, headers=alice).json()[
        "session_id"
    ]
    r1 = client.post(
        f"/chat/sessions/{session_id}/messages/stream",
        json={"prompt": "Generate a small FastAPI and SQLite scaffold"},
        headers=alice,
    )
    v1_id = next(p for ev, p in _parse_sse(r1.text) if ev == "version")["version_id"]

    assert client.get("/chat/sessions", headers=bob).json() == []
    assert client.get(f"/chat/sessions/{session_id}", headers=bob).status_code == 403
    assert (
        client.post(
            f"/chat/sessions/{session_id}/messages/stream",
            json={"prompt": "hi"},
            headers=bob,
        ).status_code
        == 403
    )
    assert client.get(f"/chat/sessions/{session_id}/versions/{v1_id}", headers=bob).status_code == 403
    assert client.get(f"/chat/sessions/{session_id}/versions/{v1_id}/zip", headers=bob).status_code == 403
    assert (
        client.post(f"/chat/sessions/{session_id}/versions/{v1_id}/verify", headers=bob).status_code
        == 403
    )
    assert (
        client.post(
            f"/chat/sessions/{session_id}/handoff",
            json={
                "repo_path": str(tmp_path),
                "target_ref": "HEAD",
                "task": "test",
                "confirmed": True,
            },
            headers=bob,
        ).status_code
        == 403
    )


def test_unsafe_generated_paths_and_limits_rejected(tmp_path: Path) -> None:
    class _UnsafeProvider(DeterministicChatProvider):
        def generate_turn(self, *, prompt, attachments, current_files, history):
            return ChatTurnResult(
                provider_name="unsafe-test",
                model_name="unsafe-v1",
                reply="bad",
                files={"../outside.py": "print('escape')"},
                version_summary="bad",
            )

    client, _ = _make_client(tmp_path, chat_provider=_UnsafeProvider())
    headers = {"Authorization": "Bearer alice-token"}
    session_id = client.post("/chat/sessions", json={}, headers=headers).json()["session_id"]

    res = client.post(
        f"/chat/sessions/{session_id}/messages/stream",
        json={"prompt": "create file"},
        headers=headers,
    )
    assert res.status_code == 400

    for bad_files in [
        {"/abs/path.py": "x = 1"},
        {".git/config": "x = 1"},
        {".env": "API_KEY=123"},
        {"big.py": "a" * (MAX_FILE_BYTES + 1)},
    ]:
        try:
            validate_workspace_files(bad_files)
            raise AssertionError(f"Expected WorkspaceValidationError for {list(bad_files)}")
        except WorkspaceValidationError:
            pass


def test_unconfirmed_handoff_creates_no_run_and_confirmed_creates_run(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("REVORA_EXTERNAL_WORKER", "1")
    client, store = _make_client(tmp_path, backend=_FakePassingBackend())
    alice = {"Authorization": "Bearer alice-token"}
    reader = {"Authorization": "Bearer reader-token"}

    session_id = client.post("/chat/sessions", json={}, headers=alice).json()["session_id"]

    # Unconfirmed handoff must fail and create zero jobs
    unconfirmed = client.post(
        f"/chat/sessions/{session_id}/handoff",
        json={
            "repo_path": str(tmp_path),
            "target_ref": "HEAD",
            "task": "Fix bug",
            "confirmed": False,
        },
        headers=alice,
    )
    assert unconfirmed.status_code == 400
    with store._connect() as conn:
        count_before = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    assert count_before == 0

    # Reader without 'run' scope cannot hand off
    forbidden = client.post(
        f"/chat/sessions/{session_id}/handoff",
        json={
            "repo_path": str(tmp_path),
            "target_ref": "HEAD",
            "task": "Fix bug",
            "confirmed": True,
        },
        headers=reader,
    )
    assert forbidden.status_code == 403

    # Confirmed handoff enqueues a real job
    confirmed = client.post(
        f"/chat/sessions/{session_id}/handoff",
        json={
            "repo_path": str(tmp_path),
            "target_ref": "HEAD",
            "task": "Fix bug",
            "confirmed": True,
        },
        headers=alice,
    )
    assert confirmed.status_code == 202
    job_id = confirmed.json()["job_id"]
    assert store.get_job(job_id) is not None
