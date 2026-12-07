# Revora v0.1.0 Release Notes

## Overview
**Revora** (formerly **DiffSeal**) v0.1.0 delivers a local-first, verification-driven automated bug-repair CLI, FastAPI backend, and React web workspace (Phases 00–17 plus the General Chat Mode extension). Canonical package and CLI names are `revora` (`src/revora/`), with `diffseal` CLI, `diffseal.*` import, and `DIFFSEAL_*` environment compatibility aliases preserved.

Revora's core contribution is **conversational code generation with version-specific verification evidence**, combining plain-English scaffold generation and follow-up edits with immutable version tracking, readable diffs, isolated container verification, and confirmation-gated Repository Mode handoff.

## Release Gate Mapping
- **Phases 00–06**: Documented scope/ADRs/threat model, typed CLI (`revora` / `diffseal`), HTTPS Git ingestion, `--network=none` `--read-only` Docker baseline (`diffseal-runner:py312`), worktree patch application, bounded repair loop, and AST + BM25 SHA-cached index.
- **Phases 07–10**: ImpactGraph vector + typed graph retrieval, grounded issue planning with ambiguity gate, PatchProof independent verification & test-tampering rejection, and adaptive failure routing.
- **Phases 11–14**: `LangGraph` (`StateGraph`) + PostgreSQL (`PostgresSaver` + `PostgresDurableStore` in `pg_orchestrator.py`) and optional SQLite WAL (`orchestrator.py`), RBAC/redaction/container hardening (`security.py`), FastAPI + SSE `Last-Event-ID` replay + cancellation (`api.py`), and GitHub webhook HMAC + dedup + stale-approval + mocked draft PR delivery (`github_delivery.py`).
- **Phases 15–17**: Benchmark harness (`benchmark.py` — 6/6 real Docker runs recorded in `.diffseal-benchmark/benchmark-report.json`), Compose staging/rollback/restore (`docker-compose.yml`, `ops.py`, `docs/operations.md`), and canonical `revora` rename.
- **General Chat Mode & React Workspace (Post-Phase 17)**:
  - **Authenticated streaming chat**: Bearer-token auth (`Principal.subject` session isolation) and SSE streaming (`POST /chat/sessions/{session_id}/messages/stream`) backed by server-side `DeterministicChatProvider` (`chat_provider.py`).
  - **Immutable workspace versions & diffs**: Each generated scaffold or plain-English revision is stored as an immutable `WorkspaceVersion` in `ChatStore` (`chat_store.py`) with path/secret/size validation and `VersionDiff` (`added`, `changed`, `deleted`, unified diff).
  - **Explicit version verification & retained JUnit evidence**: `Verify version` (`POST /chat/sessions/{session_id}/versions/{version_id}/verify`) stages the version into a disposable workspace and executes `DockerIsolationBackend` (`--network=none`, `--read-only`, `--cap-drop=ALL`). Versions display `Generated` until verified and transition to `Passed`, `Failed`, or `Unverified` based on actual JUnit/runner evidence; new revisions start as `Generated` and never inherit prior results.
  - **Exact-version ZIP export & confirmation-gated handoff**: `GET /chat/sessions/{session_id}/versions/{version_id}/zip` exports the exact selected version, and `POST /chat/sessions/{session_id}/handoff` requires explicit UI + API confirmation (`confirmed: true`) with repository, base revision, and task before creating a Repository Mode run.

## Final Verification Summary
Per the supplied Full Project Report and locally retained artifacts:
- `python -m pytest -rs -q`: **86 passed, 0 skipped** (Full Project Report; executed with Docker available).
- `python -m pytest tests/test_chat_mode.py -rs -q`: **6 passed, 0 skipped** (Full Project Report).
- **Live browser and Docker verification**: `v1` of the FastAPI + SQLite scaffold passed `pytest` (exit code `0`) inside `DockerIsolationBackend` (`diffseal-runner:py312`) and retained JUnit XML evidence; follow-up `v2` started as `Generated` while `v1` retained its `Passed` result (Full Project Report; visual evidence persisted in `C:\Users\Praneet\.gemini\antigravity\brain\7bcf0d84-2bd3-429b-ba56-f9bf866d37ce\chat-docker-v1-passed.png` and `chat-docker-v2-generated.png`).
- **Frontend typecheck and production build**: `npm run typecheck` (`tsc --noEmit`) and `npm run build` (`vite build`) passed (Full Project Report).
- **Live browser E2E & responsive screenshots**: Persisted in `C:\Users\Praneet\.gemini\antigravity\brain\7bcf0d84-2bd3-429b-ba56-f9bf866d37ce\` (`chat-e2e-welcome-981x548.png`, `chat-e2e-workspace-diff.png`, `chat-e2e-handoff-modal.png`, `chat-e2e-mobile-390x844.png`).

## Release Status, Providers & Pending Items
- **Local Verification**: Passed (backend suite, focused chat suite, frontend typecheck/build, and live browser + Docker verification).
- **Hosted CI Execution**: `.github/workflows/ci.yml` is validated as workflow configuration only; hosted GitHub Actions CI remains **unverified** locally.
- **Release Tag (`v0.1.0`)**: **Pending / blocked** — `d:\DiffSeal` has no project-local `.git` metadata or verified release commit, so the `v0.1.0` tag cannot be created locally without initializing Git.
- **Providers & Remote GitHub**: Repair (`ScriptedRepairProvider`) and General Chat Mode (`DeterministicChatProvider`) use deterministic providers (`$0.00` external API cost), and GitHub draft PR delivery was verified with `MockGitHubClient`.
- **Historical Context**: At Phase 13, the React dashboard and General Chat Mode were initially deferred; both were subsequently implemented and verified post-Phase 17.
