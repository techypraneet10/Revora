# Phase 00 Acceptance Criteria

This document defines the acceptance gates for **DiffSeal Phase 00 — Scope and contracts**.

## Gate 1: Scope and Non-Goals
- **Requirement**: The root [README.md](../README.md) documents:
  - DiffSeal's purpose.
  - MVP scope: local CLI for small Python repositories using `pytest`, single model provider, network-disabled execution, revision-pinned inputs, and patch-only export.
  - Planned web beta scope (post-Phase 13): authenticated General Chat Mode.
  - All five explicit non-goals:
    1. Automatic merge
    2. Unrestricted shell
    3. Arbitrary production access
    4. Guaranteed correctness
    5. Foundation-model training
  - Exact local reproduction commands for all three fixtures.
- **Verification**: Inspect `README.md` and confirm all sections and commands are present and accurate.

## Gate 2: Contracts and Risks
- **Requirement**: Architecture Decision Records (`docs/adr/`) and the Threat Model (`docs/threat-model.md`) exist, agree with `README.md`, and cover:
  - Revision-pinned repository inputs (`ADR-0001`)
  - Isolated, network-disabled verification (`ADR-0002`)
  - Patch-only MVP delivery (`ADR-0003`)
  - Explicit authorization before publication (`ADR-0004`)
  - Threat model covering assets, trust boundaries, credible misuse/failure cases, planned vs. currently evidenced controls, and residual risks (including untrusted repo content, untrusted model output, secret exposure, filesystem/network permissions, and unauthorized external writes).
- **Verification**: Cross-check `docs/adr/*.md`, `docs/threat-model.md`, and `README.md` for consistency.

## Gate 3: Three Reproducible Defects
- **Requirement**: Three small, self-contained synthetic Python bug fixtures exist under `fixtures/`:
  - `fixtures/csv-blank-date`
  - `fixtures/pagination-boundary`
  - `fixtures/totals-discount`
  - Each fixture includes a plain-English issue description, minimal buggy implementation, explicit expected behavior, `pytest` regression assertion, and a documented local reproduction command.
  - Running each reproduction command fails at the intended assertion (or expected error) with the documented mismatch, without import, dependency, or collection errors.
- **Verification**: Execute each documented `pytest` command and confirm non-zero exit code with the expected assertion/defect output.

## Gate 4: Regression Checks & Discovery Boundary
- **Requirement**: Intentional fixture failures are excluded from ordinary project test discovery (`pytest` at repository root) while remaining directly runnable when targeted.
- **Verification**: Run `pytest` at the repository root and confirm it does not collect or fail on `fixtures/`.
