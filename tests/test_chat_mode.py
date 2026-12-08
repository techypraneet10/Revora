from __future__ import annotations

import io
import json
from pathlib import Path
import zipfile

from fastapi.testclient import TestClient
import httpx
import pytest

from revora.api import create_app
from revora.baseline import DockerIsolationBackend, ExecutionOutput, RuntimeUnavailableError
from revora.chat_provider import (
    ChatTurnResult,
    DeterministicChatProvider,
    LLMChatProvider,
    ProviderConfigurationError,
)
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
        def generate_turn(self, *, prompt, attachments, current_files, history, **_kwargs):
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


def test_llm_provider_mock_transport_and_missing_key_error(
    tmp_path: Path, monkeypatch
) -> None:
    # 1. Missing credentials when REVORA_CHAT_PROVIDER=llm returns 503 configuration message
    monkeypatch.setenv("REVORA_CHAT_PROVIDER", "llm")
    monkeypatch.delenv("REVORA_MODEL_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    client, _ = _make_client(tmp_path)
    headers = {"Authorization": "Bearer alice-token"}
    session_id = client.post("/chat/sessions", json={}, headers=headers).json()["session_id"]

    unconfigured = client.post(
        f"/chat/sessions/{session_id}/messages/stream",
        json={"prompt": "Write a Go hello world"},
        headers=headers,
    )
    assert unconfigured.status_code == 503
    assert "REVORA_MODEL_API_KEY" in unconfigured.json()["detail"]

    # 2. MockTransport tests real JSON payload, response parsing, and secret redaction
    captured: list[dict[str, object]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer sk-test-secret-key"
        body = json.loads(request.content.decode("utf-8"))
        captured.append(body)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "language": "javascript",
                                    "explanation": "Counts word frequencies.",
                                    "run_command": "node word_freq.js",
                                    "examples": [
                                        {"input": "a b a", "expected_output": '{"a":2,"b":1}'}
                                    ],
                                    "files": {
                                        "word_freq.js": "console.log('ok');\n"
                                    },
                                    "version_summary": "JS word frequency",
                                    "suggested_title": "JS word frequency",
                                }
                            )
                        }
                    }
                ]
            },
        )

    llm = LLMChatProvider(
        api_key="sk-test-secret-key",
        base_url="https://mock.llm.local/v1",
        model_name="mock-model-1",
        transport=httpx.MockTransport(_handler),
    )
    llm_client, _ = _make_client(tmp_path, chat_provider=llm)
    s2 = llm_client.post("/chat/sessions", json={}, headers=headers).json()["session_id"]
    res = llm_client.post(
        f"/chat/sessions/{s2}/messages/stream",
        json={"prompt": "Write a JavaScript word-frequency counter"},
        headers=headers,
    )
    assert res.status_code == 200
    events = _parse_sse(res.text)
    ver = next(p for ev, p in events if ev == "version")
    assert ver["language"] == "javascript"
    assert ver["run_command"] == "node word_freq.js"
    assert "word_freq.js" in ver["files"]
    assert len(captured) == 1

    # Verify HTTP error redacts the server API key
    def _err_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="Bad key sk-test-secret-key")

    bad_llm = LLMChatProvider(
        api_key="sk-test-secret-key",
        transport=httpx.MockTransport(_err_handler),
    )
    with pytest.raises(ProviderConfigurationError) as exc_info:
        bad_llm.generate_turn(
            prompt="hello",
            attachments=[],
            current_files=None,
            history=[],
        )
    assert "sk-test-secret-key" not in str(exc_info.value)


def test_multilanguage_palindrome_and_js_word_frequency_with_real_docker(
    tmp_path: Path,
) -> None:
    backend = DockerIsolationBackend("diffseal-runner:py312")
    try:
        backend.resolve_runtime_identity()
    except RuntimeUnavailableError:
        pytest.skip("Docker diffseal-runner:py312 unavailable")

    client, _ = _make_client(tmp_path, backend=backend)
    headers = {"Authorization": "Bearer alice-token"}
    session_id = client.post("/chat/sessions", json={}, headers=headers).json()["session_id"]

    # 1. Python palindrome checker
    r1 = client.post(
        f"/chat/sessions/{session_id}/messages/stream",
        json={"prompt": "Give me the full Python code for a palindrome checker"},
        headers=headers,
    )
    assert r1.status_code == 200
    v1 = next(p for ev, p in _parse_sse(r1.text) if ev == "version")
    assert v1["language"] == "python"
    assert "palindrome.py" in v1["files"]

    # Verify v1 in real DockerIsolationBackend
    v1_ver = client.post(
        f"/chat/sessions/{session_id}/versions/{v1['version_id']}/verify",
        headers=headers,
    ).json()
    assert v1_ver["verification_status"] == "passed"
    assert v1_ver["verification"]["exit_code"] == 0

    # Independently authored palindrome & non-palindrome check against v1 inside Docker
    ws_v1 = tmp_path / "indep_v1"
    ev_v1 = tmp_path / "indep_v1_ev"
    ws_v1.mkdir()
    ev_v1.mkdir()
    (ws_v1 / "palindrome.py").write_text(v1["files"]["palindrome.py"], encoding="utf-8")
    (ws_v1 / "test_independent.py").write_text(
        "from palindrome import is_palindrome\n"
        "def test_indep():\n"
        "    assert is_palindrome('madam') is True\n"
        "    assert is_palindrome('level') is True\n"
        "    assert is_palindrome('hello') is False\n"
        "    assert is_palindrome('Race Car') is False\n",
        encoding="utf-8",
    )
    out1 = backend.run_pytest(
        workspace_dir=ws_v1, evidence_dir=ev_v1, pytest_args=["test_independent.py"], timeout_seconds=30
    )
    assert out1.exit_code == 0

    # 2. Translate to Java -> preserves v1 Python, v2 Java is unconfigured -> Unverified
    r2 = client.post(
        f"/chat/sessions/{session_id}/messages/stream",
        json={"prompt": "Write the same program in Java", "base_version_id": v1["version_id"]},
        headers=headers,
    )
    assert r2.status_code == 200
    v2 = next(p for ev, p in _parse_sse(r2.text) if ev == "version")
    assert v2["language"] == "java"
    assert "Main.java" in v2["files"]
    v2_ver = client.post(
        f"/chat/sessions/{session_id}/versions/{v2['version_id']}/verify",
        headers=headers,
    ).json()
    assert v2_ver["verification_status"] == "unverified"
    assert v2_ver["verification"]["outcome"] == "runtime_unconfigured"
    assert "javac Main.java" in v2_ver["verification"]["detail"]

    # 3. Follow-up on v1: ignore spaces and case (language carried over as Python)
    r3 = client.post(
        f"/chat/sessions/{session_id}/messages/stream",
        json={"prompt": "Make it ignore spaces and case", "base_version_id": v1["version_id"]},
        headers=headers,
    )
    assert r3.status_code == 200
    v3 = next(p for ev, p in _parse_sse(r3.text) if ev == "version")
    assert v3["language"] == "python"
    assert v3["verification_status"] == "generated"
    v3_ver = client.post(
        f"/chat/sessions/{session_id}/versions/{v3['version_id']}/verify",
        headers=headers,
    ).json()
    assert v3_ver["verification_status"] == "passed"

    # Independently authored space/case cases against v3 inside Docker
    ws_v3 = tmp_path / "indep_v3"
    ev_v3 = tmp_path / "indep_v3_ev"
    ws_v3.mkdir()
    ev_v3.mkdir()
    (ws_v3 / "palindrome.py").write_text(v3["files"]["palindrome.py"], encoding="utf-8")
    (ws_v3 / "test_independent.py").write_text(
        "from palindrome import is_palindrome\n"
        "def test_indep_spaces_case():\n"
        "    assert is_palindrome('A man a plan a canal Panama') is True\n"
        "    assert is_palindrome('Race Car') is True\n"
        "    assert is_palindrome('Not a Palindrome') is False\n",
        encoding="utf-8",
    )
    out3 = backend.run_pytest(
        workspace_dir=ws_v3, evidence_dir=ev_v3, pytest_args=["test_independent.py"], timeout_seconds=30
    )
    assert out3.exit_code == 0

    # 4. General coding request: JavaScript word-frequency counter
    s_js = client.post("/chat/sessions", json={}, headers=headers).json()["session_id"]
    r_js = client.post(
        f"/chat/sessions/{s_js}/messages/stream",
        json={"prompt": "Write a JavaScript word-frequency counter"},
        headers=headers,
    )
    assert r_js.status_code == 200
    v_js = next(p for ev, p in _parse_sse(r_js.text) if ev == "version")
    assert v_js["language"] == "javascript"
    assert "word_frequency.js" in v_js["files"]
    v_js_ver = client.post(
        f"/chat/sessions/{s_js}/versions/{v_js['version_id']}/verify",
        headers=headers,
    ).json()
    assert v_js_ver["verification_status"] == "unverified"
    assert v_js_ver["verification"]["outcome"] == "runtime_unconfigured"
