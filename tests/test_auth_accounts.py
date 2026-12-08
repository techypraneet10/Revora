from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from revora.api import create_app
from revora.auth_store import AuthStore
from revora.chat_store import ChatStore
from revora.models import RepairLoopRequest
from revora.orchestrator import DurableStore


def _make_auth_client(tmp_path: Path) -> tuple[TestClient, DurableStore, AuthStore]:
    store = DurableStore(tmp_path / "api.db")
    chat_store = ChatStore(tmp_path / "chat.db")
    auth_store = AuthStore(tmp_path / "auth.db")
    app = create_app(
        store=store,
        chat_store=chat_store,
        auth_store=auth_store,
        evidence_root=tmp_path / "evidence",
    )
    return TestClient(app), store, auth_store


def test_register_argon2id_duplicate_email_login_rotation_csrf_and_logout(
    tmp_path: Path,
) -> None:
    client, _, auth_store = _make_auth_client(tmp_path)

    # 1. Register new account
    reg = client.post(
        "/auth/register",
        json={"email": "  Alice@Example.COM ", "password": "StrongPassword123!"},
    )
    assert reg.status_code == 201
    reg_body = reg.json()
    assert reg_body["email"] == "alice@example.com"
    assert reg_body["account_id"].startswith("acct-")
    csrf1 = reg_body["csrf_token"]
    cookie1 = client.cookies.get("revora_session")
    assert cookie1

    # Verify Argon2id hash stored (never plaintext)
    with auth_store._connect() as conn:
        pw_hash = conn.execute(
            "SELECT password_hash FROM accounts WHERE account_id = ?",
            (reg_body["account_id"],),
        ).fetchone()["password_hash"]
    assert pw_hash.startswith("$argon2id$")
    assert "StrongPassword123!" not in pw_hash

    # 2. Duplicate normalized email rejected
    dup = client.post(
        "/auth/register",
        json={"email": "alice@example.com", "password": "AnotherPassword123!"},
    )
    assert dup.status_code == 409

    # 3. Invalid password returns generic error
    bad_pw = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "WrongPassword!"},
    )
    assert bad_pw.status_code == 401
    assert bad_pw.json()["detail"] == "Invalid email or password."

    # Unknown email returns same generic error
    bad_email = client.post(
        "/auth/login",
        json={"email": "nobody@example.com", "password": "WrongPassword!"},
    )
    assert bad_email.status_code == 401
    assert bad_email.json()["detail"] == "Invalid email or password."

    # 4. Login rotates session token and revokes old cookie
    login = client.post(
        "/auth/login",
        json={"email": "alice@example.com", "password": "StrongPassword123!"},
    )
    assert login.status_code == 200
    cookie2 = client.cookies.get("revora_session")
    csrf2 = login.json()["csrf_token"]
    assert cookie2 and cookie2 != cookie1
    assert auth_store.get_active_session(cookie1) is None
    assert auth_store.get_active_session(cookie2) is not None

    # 5. CSRF enforced on cookie-authenticated POST
    no_csrf = client.post("/chat/sessions", json={"title": "Test"})
    assert no_csrf.status_code == 403
    with_csrf = client.post(
        "/chat/sessions",
        json={"title": "Test"},
        headers={"X-CSRF-Token": csrf2},
    )
    assert with_csrf.status_code == 201

    # 6. Logout revokes session
    out = client.post("/auth/logout", headers={"X-CSRF-Token": csrf2})
    assert out.status_code == 200
    assert auth_store.get_active_session(cookie2) is None
    assert client.get("/auth/me").status_code == 401


def test_login_rate_limiting(tmp_path: Path) -> None:
    client, _, _ = _make_auth_client(tmp_path)
    client.post(
        "/auth/register",
        json={"email": "ratelimit@example.com", "password": "ValidPassword123!"},
    )
    for _ in range(5):
        res = client.post(
            "/auth/login",
            json={"email": "ratelimit@example.com", "password": "WrongPassword!"},
        )
        assert res.status_code == 401
    blocked = client.post(
        "/auth/login",
        json={"email": "ratelimit@example.com", "password": "ValidPassword123!"},
    )
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers


def test_legacy_run_migration_and_cross_account_isolation(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("REVORA_EXTERNAL_WORKER", "1")
    db_path = tmp_path / "legacy.db"
    # Create a legacy DB schema without owner_subject
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE jobs (
                job_id TEXT PRIMARY KEY,
                stage TEXT NOT NULL,
                request_json TEXT NOT NULL,
                state_json TEXT NOT NULL,
                cancel_requested INTEGER NOT NULL DEFAULT 0,
                error_detail TEXT
            );
            """
        )
        req_json = RepairLoopRequest(
            issue_id="legacy-1",
            title="Legacy issue",
            description="Legacy description",
            repo_path=str(tmp_path),
        ).model_dump_json()
        conn.execute(
            "INSERT INTO jobs (job_id, stage, request_json, state_json) VALUES (?, ?, ?, ?)",
            ("job-legacy1", "completed", req_json, '{"stage": "completed"}'),
        )

    store = DurableStore(db_path)
    chat_store = ChatStore(tmp_path / "chat.db")
    auth_store = AuthStore(tmp_path / "auth.db")
    app = create_app(
        store=store,
        chat_store=chat_store,
        auth_store=auth_store,
        evidence_root=tmp_path / "evidence",
    )

    alice = TestClient(app)
    bob = TestClient(app)

    r_a = alice.post(
        "/auth/register",
        json={"email": "alice@example.com", "password": "PasswordAlice123!"},
    ).json()
    r_b = bob.post(
        "/auth/register",
        json={"email": "bob@example.com", "password": "PasswordBob123!"},
    ).json()

    # Legacy run is preserved and denied to new accounts until explicitly mapped
    legacy_job = store.get_job("job-legacy1")
    assert legacy_job is not None
    assert legacy_job.owner_subject is None
    assert alice.get("/runs/job-legacy1").status_code == 403
    assert alice.get("/runs/job-legacy1/evidence").status_code == 403

    # Explicit ownership mapping exposes legacy run only to the mapped account
    assert store.map_legacy_owner("job-legacy1", r_a["account_id"]) is True
    assert alice.get("/runs/job-legacy1").status_code == 200
    assert bob.get("/runs/job-legacy1").status_code == 403

    # Alice creates a run via handoff; Bob is denied access to run, events, diff, evidence
    s_a = alice.post(
        "/chat/sessions",
        json={"title": "Alice chat"},
        headers={"X-CSRF-Token": r_a["csrf_token"]},
    ).json()["session_id"]
    h_a = alice.post(
        f"/chat/sessions/{s_a}/handoff",
        json={
            "repo_path": str(tmp_path),
            "target_ref": "HEAD",
            "task": "Fix bug",
            "confirmed": True,
        },
        headers={"X-CSRF-Token": r_a["csrf_token"]},
    )
    assert h_a.status_code == 202
    job_a = h_a.json()["job_id"]

    assert alice.get(f"/runs/{job_a}/evidence").status_code == 200
    assert bob.get(f"/runs/{job_a}").status_code == 403
    assert bob.get(f"/runs/{job_a}/events").status_code == 403
    assert bob.get(f"/runs/{job_a}/diff").status_code == 403
    assert bob.get(f"/runs/{job_a}/evidence").status_code == 403


def test_production_env_rejects_dev_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("REVORA_ENV", "production")
    store = DurableStore(tmp_path / "api.db")
    app = create_app(store=store, evidence_root=tmp_path / "evidence")
    client = TestClient(app)

    for dev_token in ("revora-dev-token", "diffseal-dev-token"):
        resp = client.get(
            "/chat/sessions", headers={"Authorization": f"Bearer {dev_token}"}
        )
        assert resp.status_code == 401
