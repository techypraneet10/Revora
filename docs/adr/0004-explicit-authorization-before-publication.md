# ADR-0004: Explicit Authorization Before Publication or External Writes

- **Status**: Accepted
- **Date**: 2026-12-06
- **Phase**: 00 (Scope and contracts)

## Context

In the MVP, DiffSeal exports local patches only. In later phases and the planned authenticated General Chat Mode web beta (post-Phase 13), users may want DiffSeal to open pull requests, push branches, or post comments to external issue trackers.

## Decision

Any external write, publication, deployment, or destructive action (such as pushing commits, opening PRs, or modifying remote state) requires explicit, per-action user authorization and authenticated credentials scoped to the authorized action.

## Rationale

- Prevents accidental or unauthorized external side effects caused by model hallucinations or prompt injection inside untrusted repositories.
- Separates read-only diagnosis and local patch synthesis from privileged write operations.

## Consequences

- **Positive**: Clear security boundary between local repair generation and external publication; aligns with least-privilege principles.
- **Negative**: Adds an explicit confirmation gate before any future remote workflow can complete.
- **Future Phases**: Post-Phase 13 General Chat Mode must implement authentication, session authorization checks, and explicit user confirmation prompts prior to any external write.
