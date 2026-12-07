# Revora (formerly DiffSeal)

Revora is a local-first, verification-driven automated bug-repair tool that diagnoses and proposes minimal, testable patches for ordinary software defects without mutating your target repository in place or bypassing human review.

> [!NOTE]
> **Compatibility Aliases**: The canonical package and CLI command are `revora` (`src/revora/`). Existing `diffseal` CLI invocations, `diffseal.*` Python imports, `DIFFSEAL_*` environment variables, and existing `.diffseal-*` / `diffseal_*` databases, volumes, and evidence paths remain supported.

## Purpose

DiffSeal takes a revision-pinned local repository and a failing reproduction or issue description, reproduces the defect in an isolated environment, synthesizes a minimal repair patch using a configured model provider, verifies the patch against the reproduction and regression tests, and exports a reviewable diff/patch artifact.

## Scope

### MVP Scope (Phases 00–13)
- **Local CLI** targeting small Python repositories using `pytest`.
- **Single model provider** integration for diagnosis and patch synthesis.
- **Network-disabled execution** during untrusted code reproduction and test verification.
- **Patch-only delivery**: exports unified diffs/patches for human review rather than modifying or merging into target branches automatically.
- **Revision-pinned inputs**: operates against an explicit commit/revision snapshot so runs are reproducible.

### Web Workspace & General Chat Mode (Implemented Post-Phase 13)
- **Authenticated General Chat Mode**: an interactive React + TypeScript web workspace (`frontend/`) enabling authenticated users to stream coding answers, generate and revise Python project scaffolds as immutable versions, inspect diffs, verify specific versions in the isolated runner with retained JUnit evidence, export exact-version ZIPs, and hand off to Repository Mode after explicit confirmation.

## Explicit Non-Goals

DiffSeal explicitly does **not** support or aim to provide:
1. **Automatic merge**: DiffSeal never automatically merges, pushes, or lands patches into any branch without explicit human authorization.
2. **Unrestricted shell**: Model-driven repair and verification never receive unrestricted host shell access.
3. **Arbitrary production access**: DiffSeal does not connect to or mutate production systems, live databases, or external services during repair runs.
4. **Guaranteed correctness**: Automated patches are verified against available tests and reproductions, which cannot prove total semantic correctness.
5. **Foundation-model training**: DiffSeal consumes model APIs for inference only and does not train, fine-tune, or distill foundation models.

## Phase 02 Git Ingestion (`diffseal ingest`)

### Invocation
```powershell
diffseal ingest --repo https://github.com/org/repo.git --ref main --authorize
```

### Authorization & URL Policy
- **HTTPS only**: Only `https://` URLs without embedded credentials (`user:pass@`), query strings, or fragments are accepted. Unsupported schemes (`http://`, `ssh://`, `git://`, `file://`) and malformed URLs are rejected before any Git transport call.
- **Canonical identity**: URLs are normalized to `https://<lowercase-host>[:<non-443-port>]/<path>` with trailing `/` and `.git` stripped.
- **Authorization**: A target is authorized if its canonical identity is listed in `authorized_repos` (via `--config` JSON or `DIFFSEAL_AUTHORIZED_REPOS` comma-separated env var) **or** if the user explicitly passes `--authorize` locally.
- **Redirect & transport safety**: Git runs via argument lists (`shell=False`) with `GIT_TERMINAL_PROMPT=0` and `-c http.followRedirects=false`.

### Revision Pinning & Exclusions
- The requested `--ref` (default `HEAD`) is resolved once to a full 40-character commit SHA, and all tree/blob reads come strictly from that committed tree (unaffected by subsequent branch moves, dirty working trees, or untracked files).
- **Path validation**: Rejects absolute paths, `..` traversal, backslashes, NUL bytes, drive prefixes, symlinks (`120000`), and submodules (`160000`).
- **Exclusions**: Secret files (`.env`, `*.pem`, `*.key`, `*secret*`, `*credentials*.json`, etc.), files containing secret markers, and binary files (NUL bytes, non-UTF-8, or binary extensions) are omitted before any content is exposed or hashed into the inventory.

### Output Contract & Errors
- **stdout**: Emits one validated `RepoSnapshot` JSON object (`status`, `repo_identity`, `requested_ref`, `commit_sha`, `snapshot_id`, sorted `inventory`, and `excluded_counts`) on exit code `0`.
- **stderr**: Emits structured JSON logs (`config_loaded`, `snapshot_ready`, or `invalid_url` / `unauthorized_repo` / `ingest_error`) and exits nonzero (`2`) with empty `stdout` on failure.

## Phase 03 Baseline Execution (`diffseal baseline`)

### Pinned Runtime Preparation
Build the pinned, network-disabled runner image (`pytest==9.1.1` on `python:3.12-slim`):
```powershell
docker build -f Dockerfile.runner -t diffseal-runner:py312 .
```
Override the image name or evidence directory via `runtime_image` / `DIFFSEAL_RUNTIME_IMAGE` and `evidence_root` / `DIFFSEAL_EVIDENCE_ROOT`.

### Invocation
```powershell
diffseal baseline --repo https://github.com/org/repo.git --ref <commit_sha> --authorize --pytest-arg tests
```

### Isolation, Outcome Classification & Evidence
- **Staging**: Eligible, non-secret, non-binary files from the pinned `commit_sha` are staged into a fresh disposable temporary workspace.
- **Docker isolation**: `DockerIsolationBackend` runs `pytest` with `--network=none`, `--read-only`, `--tmpfs /tmp:rw,noexec,nosuid,size=64m`, scrubbed environment, read-only `/workspace` mount, and writable `/evidence` mount.
- **Timeouts & cleanup**: Exceeding `--timeout` force-removes the container (`docker rm -f`) so child processes stop. Temporary clone/workspace directories are deleted in `finally:`, while `stdout.log`, `stderr.log`, and `junit.xml` are retained in `evidence_dir`.
- **Outcome classification**: `reproduced_failure` (pytest exit `1` + valid JUnit with `failed > 0` and `errors == 0`), `passed`, `setup_or_collection_error` (pytest exits `2–5` or JUnit `errors > 0`), `timeout`, or `runner_error` (including missing/invalid JUnit XML).

## Phase 04 Patch Application (`diffseal apply`)

### Invocation
```powershell
diffseal apply --input path\to\patch_request.json [--artifact-dir path\to\artifacts]
```

### Input Contract (`PatchRequest`)
- `repo_path`: Local Git repository path.
- `expected_base_sha`: Full 40-character lowercase hex commit SHA the patch targets.
- `target_ref`: Ref to resolve and compare against `expected_base_sha` (default `"HEAD"`).
- `diff_text`: Unified diff string (size bounded by `max_diff_bytes`, default 262,144 bytes / `DIFFSEAL_MAX_DIFF_BYTES`).

### Validation, Worktree Preflight & Output
- **Pre-Git validation** (`diffseal.patch.validate`): Enforces max diff size, rejects binary diffs and symlink/submodule modes, validates all source/destination/rename paths against traversal/absolute/`.git`/secret/binary rules, and rejects secret markers in added lines.
- **Stale-base check & disposable worktree** (`diffseal.patch.apply`): Verifies `actual_base_sha == expected_base_sha` before creating a detached worktree (`git worktree add --detach`), runs `git apply --check` and `git apply` with the exact validated patch bytes, captures `resulting_diff`, and cleans up the worktree (`git worktree remove --force` + `git worktree prune`) while retaining `patch-result.json` in `artifact_dir`.
- **Exit behavior**: Emits `PatchResult` JSON on `stdout` (`0` when `status == "ok"`, `2` when `status == "rejected"`). Malformed JSON or invalid `PatchRequest` emits nothing on `stdout` and exits `2` with structured error logs on `stderr`.

## Phase 05 Minimal Repair Loop (`diffseal repair`)

### Invocation
```powershell
diffseal repair --input path\to\repair_request.json [--evidence-dir path\to\evidence]
```

### Flow & Bounded Retry Contract
1. **Pinned baseline**: Resolves `target_ref` to `base_sha` and runs isolated Docker `pytest` (`DockerIsolationBackend`) against the staged `base_sha` tree. Requires `baseline_outcome == "reproduced_failure"` with valid JUnit before calling the provider.
2. **Bounded attempts**: Up to `max_attempts` (default `3`, configurable via `max_repair_attempts` / `DIFFSEAL_MAX_REPAIR_ATTEMPTS`), requests a `ProviderCandidate`, validates its structured schema before Git, applies it in a fresh disposable worktree at `base_sha` via Phase 04 `apply_patch_in_worktree`, and verifies the staged candidate tree in Docker `pytest`.
3. **Resolution & exhaustion**: Resolves (`0`) only when `pytest` exits `0`, JUnit is valid with `failed == 0, errors == 0`, and all baseline-failing tests pass. Missing/invalid JUnit, collection errors, or timeouts never resolve. Stops at `max_attempts` and emits `status="exhausted"` (`2`) with per-attempt reasons and retained `repair-result.json`.

## Phase 06 Repository Intelligence (`diffseal search`)

### Invocation
```powershell
diffseal search --repo path\to\repo --ref <commit_sha> --query "calculate_total discount" --top-k 5
```

### Indexing, Cache & Search Contract
- **Eligible Python files**: Reads committed `.py` blobs directly from the pinned `commit_sha` via `git ls-tree`/`git cat-file`, reusing Phase 02 path and secret/binary exclusions.
- **AST extraction**: Extracts `module`, `class`, `function`, `method`, `async_function`, and `async_method` symbols with qualified names (`Outer.inner`) and 1-indexed `SourceSpan`s, plus `import`/`from ... import` metadata. Syntax errors in individual `.py` files are recorded in `parse_errors` without failing the rest of the index.
- **SHA-keyed cache**: Persists `RepoIndex` under `index_cache_root` (`DIFFSEAL_INDEX_CACHE_ROOT`, default `.diffseal-cache`) keyed by `(schema_version, repo_identity, commit_sha)`. Invalid/corrupted cache entries are automatically rebuilt.
- **BM25 ranking**: Ranks symbol units with Okapi BM25 and deterministic tie-breaking (`(-score, path, start_line, qualified_name)`). Empty or unmatched queries return `hits: []`.

## Backend API & Operations (Phases 13–17)
- **Install & Start Backend**:
  ```powershell
  python -m pip install -e .
  python -m uvicorn revora.api:create_default_app --factory --host 127.0.0.1 --port 8000
  ```
- **FastAPI Backend**: `revora.api:create_app` / `create_default_app` exposes `GET /health`, `GET /version`, Repository Mode endpoints (`POST /runs`, `GET /runs/{job_id}`, `POST /runs/{job_id}/cancel`, `GET /runs/{job_id}/events` with SSE `Last-Event-ID` replay, `GET /runs/{job_id}/diff`, `GET /runs/{job_id}/evidence`), and General Chat Mode endpoints (`GET /chat/sessions`, `POST /chat/sessions`, `GET /chat/sessions/{session_id}`, `POST /chat/sessions/{session_id}/messages/stream`, `GET /chat/sessions/{session_id}/versions/{version_id}`, `/diff`, `POST .../verify`, `GET .../zip`, `POST /chat/sessions/{session_id}/handoff`). Set `REVORA_DATABASE_URL` (or `DIFFSEAL_DATABASE_URL`) for PostgreSQL + `LangGraph` checkpoints or omit for local SQLite (`REVORA_SQLITE_PATH` / `DIFFSEAL_SQLITE_PATH`).
- **Frontend & Release**: Start the React workspace with `cd frontend; npm run dev`. See [docs/operations.md](docs/operations.md), [docs/release-notes.md](docs/release-notes.md), and [docs/phase-ledger.md](docs/phase-ledger.md).

## Repository Layout

- `src/revora/` — Canonical Revora Python package (CLI, ingestion, baseline isolation, repair, retrieval, durable orchestration, FastAPI backend, and General Chat Mode)
- `frontend/` — React + TypeScript welcome screen, versioned chat workspace, and Repository Mode UI
- `tests/` — Unit, API, security, isolation, operations, and General Chat Mode tests for Revora
- `docs/adr/` — Architecture Decision Records ([ADR-0001](docs/adr/0001-revision-pinned-inputs.md), [ADR-0002](docs/adr/0002-isolated-verification.md), [ADR-0003](docs/adr/0003-patch-only-mvp-delivery.md), [ADR-0004](docs/adr/0004-explicit-authorization-before-publication.md))
- `docs/acceptance.md` — Phase 00 acceptance criteria and verification gates
- `docs/threat-model.md` — Assets, trust boundaries, threats, planned controls, and residual risks
- `fixtures/` — Self-contained synthetic Python bug fixtures for reproduction and repair verification
- `pyproject.toml` — Packaging (`revora` and `diffseal` scripts) and root `pytest` configuration isolating `fixtures/`

## Phase 01 Local CLI

### Environment Setup
Install the package in editable mode from the repository root (`d:\DiffSeal`):
```powershell
python -m pip install -e . --no-build-isolation --no-deps
```

### Invocation
Run the CLI with a JSON issue request file (`--input <path>`) or stdin (`--input -`), and an optional local config file (`--config <path>`):
```powershell
diffseal --input path\to\request.json
# or without editable install:
python -m diffseal.cli --input -
```

### Configuration & Overrides
`DiffSealConfig` uses local defaults independent of any provider credentials:
- `model_provider`: `"fake"` (`DIFFSEAL_MODEL_PROVIDER`)
- `model_name`: `"diffseal-fake-v1"` (`DIFFSEAL_MODEL_NAME`)
- `log_level`: `"INFO"` (`DIFFSEAL_LOG_LEVEL`: `DEBUG`, `INFO`, `WARNING`, `ERROR`)
- `timeout_seconds`: `30` (`DIFFSEAL_TIMEOUT_SECONDS`: `1`–`300`)
- `network_disabled`: `true`

### Request Input Shape
```json
{
  "issue_id": "totals-discount-001",
  "title": "calculate_total double-counts percentage discount",
  "description": "calculate_total applies discount_pct to each line item and again to the subtotal.",
  "repo_path": "fixtures/totals-discount",
  "reproduction_command": "pytest fixtures/totals-discount/tests/test_totals.py",
  "expected_behavior": "calculate_total([{'price': 100.0, 'qty': 1}], discount_pct=10.0) returns 90.0"
}
```

### Output & Stream Separation
- **stdout**: Emits exactly one validated JSON `RepairResponse` object on exit code `0`, and remains empty on validation/config errors.
- **stderr**: Emits single-line JSON structured logs and actionable errors. Invalid config or input exits nonzero (`2`).

Sample stdout:
```json
{
  "status": "ok",
  "request_id": "totals-discount-001",
  "model_provider": "fake",
  "model_name": "diffseal-fake-v1",
  "diagnosis": "calculate_total applies discount_pct twice: once per line item and again on subtotal.",
  "patch": "--- a/src/totals.py\n+++ b/src/totals.py\n...",
  "summary": "Remove the per-item discount multiplication so discount_pct is applied once to subtotal.",
  "deterministic_hash": "..."
}
```

## Fixture Reproductions

All three fixtures under `fixtures/` are self-contained synthetic Python repositories containing intentional defects for later repair phases. They are excluded from root `pytest` discovery via `pyproject.toml` (`norecursedirs`) so normal project test runs do not fail on intentional fixture bugs.

Run each fixture reproduction directly from the repository root (`d:\DiffSeal`) or from inside the fixture directory:

### 1. CSV Export Blank Date (`fixtures/csv-blank-date`)
- **Defect**: `export_csv` crashes with `ValueError` when a record has a blank (`""` or `None`) date field instead of formatting it as an empty cell.
- **Command** (from repo root):
  ```powershell
  pytest fixtures/csv-blank-date/tests/test_export.py
  ```

### 2. Pagination Boundary Off-by-One (`fixtures/pagination-boundary`)
- **Defect**: `paginate` skips the boundary item between pages due to an off-by-one slice offset (`end - 1` or `start + 1` error).
- **Command** (from repo root):
  ```powershell
  pytest fixtures/pagination-boundary/tests/test_pagination.py
  ```

### 3. Totals Double-Counted Discount (`fixtures/totals-discount`)
- **Defect**: `calculate_total` applies the percentage discount twice (once per line item and again on the subtotal), undercharging the order total.
- **Command** (from repo root):
  ```powershell
  pytest fixtures/totals-discount/tests/test_totals.py
  ```

## Project Regression Checks

Run root test discovery from the repository root to verify that normal project checks do not collect intentional fixture failures:

```powershell
pytest
```
