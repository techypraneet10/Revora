# ADR-0001: Revision-Pinned Repository Inputs

- **Status**: Accepted
- **Date**: 2026-12-06
- **Phase**: 00 (Scope and contracts)

## Context

DiffSeal analyzes a target repository, reproduces a reported failure, and synthesizes a candidate patch. If the target working tree mutates concurrently during diagnosis or verification, reproduction results become non-deterministic and generated patches may not apply cleanly to the original state.

## Decision

DiffSeal will treat every target repository input as a revision-pinned snapshot (an explicit commit hash or clean materialized working copy at a recorded revision). All reproduction runs, patch synthesis, and verification checks operate against that pinned snapshot rather than an unpinned mutable working tree.

## Rationale

- Guarantees deterministic reproduction and patch-application baselines.
- Prevents race conditions with concurrent user edits or background IDE tooling.
- Enables auditable provenance linking each exported patch to the exact base revision it targets.

## Consequences

- **Positive**: Reproducible runs, clean `git diff` / patch generation, and clear audit trails.
- **Negative**: Uncommitted local changes in a user's workspace are not included unless explicitly snapshotted or committed into a temporary ref before running DiffSeal.
- **Future Phases**: Phase 01+ CLI input handling must record the resolved revision identifier in run metadata and fail fast if the requested revision cannot be materialized.
