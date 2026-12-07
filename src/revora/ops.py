"""Phase 16 operational helpers: backup, restore, rollback, and observability."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

from pydantic import BaseModel, ConfigDict


class ReleasePointer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    active_version: str
    previous_version: str | None = None


def backup_database(source_db: Path, backup_path: Path) -> Path:
    """Create a consistent online SQLite backup."""
    src = source_db.resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Source database not found: {src}")
    dst = backup_path.resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(src))) as src_conn, closing(sqlite3.connect(str(dst))) as dst_conn:
        src_conn.backup(dst_conn)
    return dst


def restore_database(backup_path: Path, target_db: Path) -> Path:
    """Restore a SQLite database from a verified backup."""
    src = backup_path.resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Backup database not found: {src}")
    dst = target_db.resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(src))) as src_conn, closing(sqlite3.connect(str(dst))) as dst_conn:
        src_conn.backup(dst_conn)
    return dst


def perform_rollback(pointer_file: Path, *, target_version: str) -> ReleasePointer:
    """Switch active release pointer back to target_version."""
    current_version: str | None = None
    if pointer_file.is_file():
        current = ReleasePointer.model_validate_json(pointer_file.read_text(encoding="utf-8"))
        current_version = current.active_version
    updated = ReleasePointer(active_version=target_version, previous_version=current_version)
    pointer_file.parent.mkdir(parents=True, exist_ok=True)
    pointer_file.write_text(updated.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return updated
