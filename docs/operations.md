# Revora Operations Runbook (Phase 16)

## Staging & Container Topology
- [docker-compose.yml](../docker-compose.yml) defines `postgres` (`postgres:16.8-alpine3.21`), `api` (`revora.api:create_default_app`), and `worker` (`revora.worker`) delegating execution to hardened `diffseal-runner:py312` (`--network=none`, `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`).
- [.github/workflows/ci.yml](../.github/workflows/ci.yml) runs dependency installation, builds `diffseal-runner:py312`, and executes `pytest -v`.

## Observability
- CLI and API emit structured JSON logs to `stderr` with `level`, `logger`, `message`, and `event`.
- API health endpoint `GET /health` returns `{"status": "ok"}`.

## Backup, Restore, and Rollback
1. **Backup**: Call `revora.ops.backup_database(source_db, backup_path)` (uses `sqlite3.Connection.backup()` for consistent online snapshots).
2. **Restore**: Call `revora.ops.restore_database(backup_path, target_db)` and verify job state via `DurableStore.get_job()`.
3. **Rollback**: Switch the active release pointer with `revora.ops.perform_rollback(pointer_file, target_version=...)` and confirm `GET /health` returns HTTP 200.
