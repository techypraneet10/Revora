"""SQLite-backed chat sessions, immutable workspace versions, and verification records."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import difflib
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Iterator, Literal
import uuid

from pydantic import BaseModel, ConfigDict, Field

from revora.ingest import (
    contains_secret_content,
    is_binary_content,
    is_secret_path,
    validate_repo_path,
)
from revora.security import SecurityPolicyError

MAX_WORKSPACE_FILES = 100
MAX_FILE_BYTES = 131_072
MAX_TOTAL_BYTES = 1_048_576

VerificationStatus = Literal["generated", "passed", "failed", "unverified"]


class SessionNotFoundError(KeyError):
    """Raised when a chat session or version does not exist."""


class SessionAccessError(SecurityPolicyError):
    """Raised when a principal attempts to access another user's session."""


class WorkspaceValidationError(ValueError):
    """Raised when generated files violate path, secret, or size limits."""


class FileManifestEntry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    path: str
    sha256: str
    size_bytes: int


class VersionDiff(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    added: list[str] = Field(default_factory=list)
    changed: list[str] = Field(default_factory=list)
    deleted: list[str] = Field(default_factory=list)
    unified_diff: str = ""


class VersionVerification(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: VerificationStatus
    checks_performed: list[str] = Field(default_factory=list)
    outcome: str
    exit_code: int | None = None
    runtime_identity: str | None = None
    tests_total: int = 0
    tests_passed: int = 0
    tests_failed: int = 0
    tests_errors: int = 0
    tests_skipped: int = 0
    stdout: str = ""
    stderr: str = ""
    evidence_dir: str | None = None
    detail: str = ""
    verified_at: str


class WorkspaceVersion(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    version_id: str
    session_id: str
    version_number: int
    parent_version_id: str | None = None
    language: str = "python"
    run_command: str = ""
    summary: str
    created_at: str
    manifest: list[FileManifestEntry] = Field(default_factory=list)
    files: dict[str, str] = Field(default_factory=dict)
    diff: VersionDiff
    verification_status: VerificationStatus = "generated"
    verification: VersionVerification | None = None


class ChatMessage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    message_id: str
    session_id: str
    role: Literal["user", "assistant"]
    content: str
    version_id: str | None = None
    created_at: str


class ChatSessionSummary(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    session_id: str
    owner_subject: str
    title: str
    created_at: str
    updated_at: str
    latest_version_id: str | None = None
    version_count: int = 0


class ChatSessionDetail(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    session_id: str
    owner_subject: str
    title: str
    created_at: str
    updated_at: str
    messages: list[ChatMessage] = Field(default_factory=list)
    versions: list[WorkspaceVersion] = Field(default_factory=list)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_workspace_files(
    files: dict[str, str],
    *,
    max_files: int = MAX_WORKSPACE_FILES,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_BYTES,
) -> list[FileManifestEntry]:
    """Validate generated workspace paths, secrets, and size bounds."""
    if not files:
        raise WorkspaceValidationError("Workspace version must contain at least one file")
    if len(files) > max_files:
        raise WorkspaceValidationError(
            f"Workspace exceeds maximum file count ({len(files)} > {max_files})"
        )

    total_bytes = 0
    manifest: list[FileManifestEntry] = []
    for path in sorted(files):
        normalized = validate_repo_path(path)
        if normalized is None:
            raise WorkspaceValidationError(f"Unsafe workspace path {path!r}")
        if path == ".git" or path.startswith(".git/"):
            raise WorkspaceValidationError(f"Unsafe workspace path {path!r}: .git is forbidden")
        if is_secret_path(path):
            raise WorkspaceValidationError(f"Secret-like workspace path rejected: {path!r}")

        content = files[path]
        if contains_secret_content(content):
            raise WorkspaceValidationError(f"Secret-like content rejected in {path!r}")

        raw_bytes = content.encode("utf-8")
        if is_binary_content(path, raw_bytes):
            raise WorkspaceValidationError(f"Binary file content rejected: {path!r}")

        size_bytes = len(raw_bytes)
        if size_bytes > max_file_bytes:
            raise WorkspaceValidationError(
                f"File {path!r} exceeds size limit ({size_bytes} > {max_file_bytes} bytes)"
            )
        total_bytes += size_bytes
        if total_bytes > max_total_bytes:
            raise WorkspaceValidationError(
                f"Total workspace size exceeds limit ({total_bytes} > {max_total_bytes} bytes)"
            )

        digest = hashlib.sha256(raw_bytes).hexdigest()
        manifest.append(FileManifestEntry(path=path, sha256=digest, size_bytes=size_bytes))
    return manifest


def compute_version_diff(
    parent_files: dict[str, str],
    current_files: dict[str, str],
) -> VersionDiff:
    """Compute added/changed/deleted paths and unified diff against parent_files."""
    added = sorted(p for p in current_files if p not in parent_files)
    deleted = sorted(p for p in parent_files if p not in current_files)
    changed = sorted(
        p for p in current_files if p in parent_files and current_files[p] != parent_files[p]
    )

    chunks: list[str] = []
    for path in sorted(set(parent_files) | set(current_files)):
        old_text = parent_files.get(path)
        new_text = current_files.get(path)
        if old_text == new_text:
            continue
        old_lines = old_text.splitlines(keepends=True) if old_text is not None else []
        new_lines = new_text.splitlines(keepends=True) if new_text is not None else []
        fromfile = f"a/{path}" if old_text is not None else "/dev/null"
        tofile = f"b/{path}" if new_text is not None else "/dev/null"
        diff_lines = list(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=fromfile,
                tofile=tofile,
            )
        )
        chunks.append("".join(diff_lines))

    return VersionDiff(
        added=added,
        changed=changed,
        deleted=deleted,
        unified_diff="".join(chunks),
    )


class ChatStore:
    """SQLite WAL store for authenticated General Chat Mode sessions and versions."""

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
                CREATE TABLE IF NOT EXISTS chat_sessions (
                    session_id TEXT PRIMARY KEY,
                    owner_subject TEXT NOT NULL,
                    title TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_messages (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT NOT NULL UNIQUE,
                    session_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    version_id TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workspace_versions (
                    version_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    version_number INTEGER NOT NULL,
                    parent_version_id TEXT,
                    language TEXT NOT NULL DEFAULT 'python',
                    run_command TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    manifest_json TEXT NOT NULL,
                    files_json TEXT NOT NULL,
                    diff_json TEXT NOT NULL,
                    verification_status TEXT NOT NULL DEFAULT 'generated',
                    verification_json TEXT
                );
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(workspace_versions)").fetchall()
            }
            if "language" not in cols:
                conn.execute(
                    "ALTER TABLE workspace_versions ADD COLUMN language TEXT NOT NULL DEFAULT 'python'"
                )
            if "run_command" not in cols:
                conn.execute(
                    "ALTER TABLE workspace_versions ADD COLUMN run_command TEXT NOT NULL DEFAULT ''"
                )

    def create_session(
        self,
        *,
        owner_subject: str,
        title: str = "New chat",
        session_id: str | None = None,
    ) -> ChatSessionSummary:
        sid = session_id or f"chat-{uuid.uuid4().hex[:12]}"
        now = _utc_now()
        clean_title = title.strip() or "New chat"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO chat_sessions (session_id, owner_subject, title, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (sid, owner_subject, clean_title, now, now),
            )
        return ChatSessionSummary(
            session_id=sid,
            owner_subject=owner_subject,
            title=clean_title,
            created_at=now,
            updated_at=now,
            latest_version_id=None,
            version_count=0,
        )

    def list_sessions(self, *, owner_subject: str) -> list[ChatSessionSummary]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT s.session_id, s.owner_subject, s.title, s.created_at, s.updated_at,
                       (SELECT v.version_id FROM workspace_versions v
                        WHERE v.session_id = s.session_id
                        ORDER BY v.version_number DESC LIMIT 1) AS latest_version_id,
                       (SELECT COUNT(*) FROM workspace_versions v
                        WHERE v.session_id = s.session_id) AS version_count
                FROM chat_sessions s
                WHERE s.owner_subject = ?
                ORDER BY s.updated_at DESC, s.rowid DESC
                """,
                (owner_subject,),
            ).fetchall()
        return [
            ChatSessionSummary(
                session_id=row["session_id"],
                owner_subject=row["owner_subject"],
                title=row["title"],
                created_at=row["created_at"],
                updated_at=row["updated_at"],
                latest_version_id=row["latest_version_id"],
                version_count=int(row["version_count"]),
            )
            for row in rows
        ]

    def _require_owned_session_row(
        self,
        conn: sqlite3.Connection,
        *,
        session_id: str,
        owner_subject: str,
    ) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM chat_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise SessionNotFoundError(f"Chat session {session_id!r} not found")
        if row["owner_subject"] != owner_subject:
            raise SessionAccessError(
                f"Principal {owner_subject!r} cannot access session {session_id!r}"
            )
        return row

    def _row_to_version(self, row: sqlite3.Row) -> WorkspaceVersion:
        verification = (
            VersionVerification.model_validate_json(row["verification_json"])
            if row["verification_json"]
            else None
        )
        return WorkspaceVersion(
            version_id=row["version_id"],
            session_id=row["session_id"],
            version_number=int(row["version_number"]),
            parent_version_id=row["parent_version_id"],
            language=row["language"] if "language" in row.keys() and row["language"] else "python",
            run_command=row["run_command"] if "run_command" in row.keys() and row["run_command"] else "",
            summary=row["summary"],
            created_at=row["created_at"],
            manifest=[
                FileManifestEntry.model_validate(item)
                for item in json.loads(row["manifest_json"])
            ],
            files=json.loads(row["files_json"]),
            diff=VersionDiff.model_validate_json(row["diff_json"]),
            verification_status=row["verification_status"],
            verification=verification,
        )

    def get_session(self, *, session_id: str, owner_subject: str) -> ChatSessionDetail:
        with self._connect() as conn:
            srow = self._require_owned_session_row(
                conn, session_id=session_id, owner_subject=owner_subject
            )
            msg_rows = conn.execute(
                """
                SELECT message_id, session_id, role, content, version_id, created_at
                FROM chat_messages
                WHERE session_id = ?
                ORDER BY seq ASC
                """,
                (session_id,),
            ).fetchall()
            ver_rows = conn.execute(
                """
                SELECT * FROM workspace_versions
                WHERE session_id = ?
                ORDER BY version_number ASC
                """,
                (session_id,),
            ).fetchall()
        return ChatSessionDetail(
            session_id=srow["session_id"],
            owner_subject=srow["owner_subject"],
            title=srow["title"],
            created_at=srow["created_at"],
            updated_at=srow["updated_at"],
            messages=[
                ChatMessage(
                    message_id=r["message_id"],
                    session_id=r["session_id"],
                    role=r["role"],
                    content=r["content"],
                    version_id=r["version_id"],
                    created_at=r["created_at"],
                )
                for r in msg_rows
            ],
            versions=[self._row_to_version(r) for r in ver_rows],
        )

    def update_session_title(
        self, *, session_id: str, owner_subject: str, title: str
    ) -> None:
        now = _utc_now()
        with self._connect() as conn:
            self._require_owned_session_row(
                conn, session_id=session_id, owner_subject=owner_subject
            )
            conn.execute(
                "UPDATE chat_sessions SET title = ?, updated_at = ? WHERE session_id = ?",
                (title.strip() or "New chat", now, session_id),
            )

    def add_message(
        self,
        *,
        session_id: str,
        owner_subject: str,
        role: Literal["user", "assistant"],
        content: str,
        version_id: str | None = None,
    ) -> ChatMessage:
        mid = f"msg-{uuid.uuid4().hex[:12]}"
        now = _utc_now()
        with self._connect() as conn:
            self._require_owned_session_row(
                conn, session_id=session_id, owner_subject=owner_subject
            )
            conn.execute(
                """
                INSERT INTO chat_messages (message_id, session_id, role, content, version_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (mid, session_id, role, content, version_id, now),
            )
            conn.execute(
                "UPDATE chat_sessions SET updated_at = ? WHERE session_id = ?",
                (now, session_id),
            )
        return ChatMessage(
            message_id=mid,
            session_id=session_id,
            role=role,
            content=content,
            version_id=version_id,
            created_at=now,
        )

    def create_version(
        self,
        *,
        session_id: str,
        owner_subject: str,
        files: dict[str, str],
        summary: str,
        parent_version_id: str | None = None,
        language: str = "python",
        run_command: str = "",
        max_files: int = MAX_WORKSPACE_FILES,
        max_file_bytes: int = MAX_FILE_BYTES,
        max_total_bytes: int = MAX_TOTAL_BYTES,
    ) -> WorkspaceVersion:
        manifest = validate_workspace_files(
            files,
            max_files=max_files,
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
        )
        now = _utc_now()
        vid = f"ver-{uuid.uuid4().hex[:12]}"
        with self._connect() as conn:
            self._require_owned_session_row(
                conn, session_id=session_id, owner_subject=owner_subject
            )
            parent_files: dict[str, str] = {}
            if parent_version_id is not None:
                prow = conn.execute(
                    "SELECT files_json FROM workspace_versions WHERE session_id = ? AND version_id = ?",
                    (session_id, parent_version_id),
                ).fetchone()
                if prow is None:
                    raise SessionNotFoundError(
                        f"Parent version {parent_version_id!r} not found in session {session_id!r}"
                    )
                parent_files = json.loads(prow["files_json"])

            max_row = conn.execute(
                "SELECT COALESCE(MAX(version_number), 0) AS max_num FROM workspace_versions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            version_number = int(max_row["max_num"]) + 1
            diff = compute_version_diff(parent_files, dict(sorted(files.items())))

            conn.execute(
                """
                INSERT INTO workspace_versions (
                    version_id, session_id, version_number, parent_version_id,
                    language, run_command, summary, created_at, manifest_json, files_json, diff_json,
                    verification_status, verification_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'generated', NULL)
                """,
                (
                    vid,
                    session_id,
                    version_number,
                    parent_version_id,
                    language.strip().lower() or "python",
                    run_command.strip(),
                    summary,
                    now,
                    json.dumps([entry.model_dump() for entry in manifest]),
                    json.dumps(dict(sorted(files.items()))),
                    diff.model_dump_json(),
                ),
            )
            conn.execute(
                "UPDATE chat_sessions SET updated_at = ? WHERE session_id = ?",
                (now, session_id),
            )

        return WorkspaceVersion(
            version_id=vid,
            session_id=session_id,
            version_number=version_number,
            parent_version_id=parent_version_id,
            language=language.strip().lower() or "python",
            run_command=run_command.strip(),
            summary=summary,
            created_at=now,
            manifest=manifest,
            files=dict(sorted(files.items())),
            diff=diff,
            verification_status="generated",
            verification=None,
        )

    def get_version(
        self, *, session_id: str, version_id: str, owner_subject: str
    ) -> WorkspaceVersion:
        with self._connect() as conn:
            self._require_owned_session_row(
                conn, session_id=session_id, owner_subject=owner_subject
            )
            row = conn.execute(
                "SELECT * FROM workspace_versions WHERE session_id = ? AND version_id = ?",
                (session_id, version_id),
            ).fetchone()
            if row is None:
                raise SessionNotFoundError(
                    f"Version {version_id!r} not found in session {session_id!r}"
                )
            return self._row_to_version(row)

    def record_verification(
        self,
        *,
        session_id: str,
        version_id: str,
        owner_subject: str,
        verification: VersionVerification,
    ) -> WorkspaceVersion:
        with self._connect() as conn:
            self._require_owned_session_row(
                conn, session_id=session_id, owner_subject=owner_subject
            )
            row = conn.execute(
                "SELECT * FROM workspace_versions WHERE session_id = ? AND version_id = ?",
                (session_id, version_id),
            ).fetchone()
            if row is None:
                raise SessionNotFoundError(
                    f"Version {version_id!r} not found in session {session_id!r}"
                )
            conn.execute(
                """
                UPDATE workspace_versions
                SET verification_status = ?, verification_json = ?
                WHERE session_id = ? AND version_id = ?
                """,
                (
                    verification.status,
                    verification.model_dump_json(),
                    session_id,
                    version_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM workspace_versions WHERE session_id = ? AND version_id = ?",
                (session_id, version_id),
            ).fetchone()
            assert updated is not None
            return self._row_to_version(updated)
