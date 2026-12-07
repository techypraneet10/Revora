# Revora Phase Ledger

> Historical records for Phases 00–17 preserve the original `DiffSeal` milestone names and evidence; the canonical product, package, and CLI are now `Revora` (`revora`) with `diffseal` compatibility aliases retained.

| Phase | Name | Status | Key Evidence / Notes |
| :--- | :--- | :--- | :--- |
| 00 | Scope & contracts | PASS | `README.md`, `docs/adr/0001-0004`, `docs/acceptance.md`, `docs/threat-model.md`, 3 fixtures. |
| 01 | Python CLI | PASS | `models.py`, `config.py`, `fake_model.py`, `cli.py`, `test_cli.py` (9 passed). |
| 02 | Git ingestion | PASS | `ingest.py`, `diffseal ingest`, `test_ingest.py` (14 passed; mock transport + temp Git repo). |
| 03 | Baseline execution | PASS | `baseline.py`, `Dockerfile.runner`, `test_baseline.py` (10 passed; real Docker `diffseal-runner:py312`). |
| 04 | Patch application | PASS | `patch/validate.py`, `patch/apply.py`, `test_patch.py` (10 passed). |
| 05 | Minimal repair loop | PASS | `provider.py`, `repair.py`, `test_repair.py` (5 passed; 3 fixtures resolved in real Docker). |
| 06 | Repository intelligence | PASS | `index.py`, `diffseal search`, `test_index.py` (3 passed; `Recall@3 = 1.0`). |
| 07 | ImpactGraph | PASS | `impact.py`, `diffseal impact`, `test_impact.py` (2 passed; BM25 vs ImpactGraph recall). |
| 08 | Issue planning | PASS | `planning.py`, `diffseal plan`, `test_planning.py` (3 passed; ambiguity gate verified). |
| 09 | PatchProof | PASS | `patchproof.py`, `test_patchproof.py` (2 passed in real Docker; test-tampering rejected). |
| 10 | Adaptive repair | PASS | `adaptive.py`, `test_adaptive.py` (3 passed): recoverable retry, repeated-diff termination, `budget_exhausted` with zero extra provider calls. |
| 11 | Durable orchestration | PASS | `pg_orchestrator.py` (`LangGraph` `StateGraph` + `PostgresSaver` + `PostgresDurableStore`) & `orchestrator.py` (optional SQLite WAL): `test_pg_orchestrator.py` (1 passed) + `test_orchestrator.py` (1 passed). |
| 12 | Security hardening | PASS | `security.py`, `baseline.py`, `test_security.py` (5 passed; authz, redaction, `--cap-drop=ALL`). |
| 13 | Backend API & SSE | PASS | `api.py`, `test_api.py` (2 passed; FastAPI `/runs`, SSE replay, cancel). Frontend & General Chat Mode were deferred at Phase 13 and implemented post-Phase 17. |
| 14 | GitHub delivery | PASS | `github_delivery.py`, `test_github_delivery.py` (1 passed; HMAC, dedup, stale approval, mocked draft PR via `MockGitHubClient`). |
| 15 | Benchmark harness | PASS | `benchmark.py`, `diffseal benchmark`, `test_benchmark.py` (1 passed): `6/6` real Docker runs (`bm25_baseline` & `impact_graph_adaptive`), `.diffseal-benchmark/benchmark-report.json`. |
| 16 | Deployment & operations | PASS | Live Compose lifecycle (`job-a851a32fe112`: `queued -> claimed -> planned -> repaired -> completed` via `diffseal.worker` + `postgres`), 2-build rollback rehearsal (`rehearsal-v2` `sha256:5738683e...` -> `rehearsal-v1` `sha256:d4d8966e...` with `/health` `200` and job intact), `pg_dump`/`psql` restore (`test_ops.py`: `2 passed`). Hosted CI (`ci.yml`) unverified locally. |
| 17 | Release & portfolio | PASS | Clean venv `pip install -e .` + `uvicorn diffseal.api:create_default_app --factory` (`/health` `200`), `docs/release-notes.md`, final `pytest -v`. Tag `v0.1.0` pending/blocked (no project-local `.git` in `d:\DiffSeal`). |
| Post-17 | Revora rename & General Chat Mode | PASS | Canonical `revora` package/CLI with `diffseal` aliases; authenticated streaming chat (`chat_store.py`, `chat_provider.py`, `api.py`), React welcome & versioned workspace UI (`frontend/src/App.tsx`, `WorkspacePanel.tsx`, `RepositoryView.tsx`), immutable versions + diffs + ZIP export + `DockerIsolationBackend` verification (`v1` `Passed` with JUnit evidence, `v2` `Generated`) + confirmation-gated Repository Mode handoff. Reported checks (Full Project Report): `tests/test_chat_mode.py` (6 passed, 0 skipped), full `pytest` (86 passed, 0 skipped), frontend `typecheck` & `build` passed, and live browser + Docker screenshots retained locally. |
