# ADR-0003: Patch-Only MVP Delivery

- **Status**: Accepted
- **Date**: 2026-12-06
- **Phase**: 00 (Scope and contracts)

## Context

Automated bug-repair systems can either mutate the target repository in place, commit/push changes directly, or emit a reviewable patch artifact. Because automated verification cannot guarantee total correctness, direct mutation or automatic merging introduces high risk of silent regressions.

## Decision

The DiffSeal MVP will deliver repairs exclusively as exported unified diff/patch artifacts (alongside verification logs and metadata), leaving the target repository untouched.

## Rationale

- Preserves human-in-the-loop review before any code change enters a branch.
- Directly upholds the explicit non-goals of no automatic merge and no guaranteed correctness.
- Keeps the MVP CLI simple, composable, and safe to run against local repositories.

## Consequences

- **Positive**: Zero risk of unreviewed repository corruption; easy integration with `git apply`, code review tools, and future web UI review (General Chat Mode).
- **Negative**: Users must inspect and apply the exported patch themselves (or explicitly authorize a future publication step).
- **Future Phases**: Patch export format, diff validation, and verification summary reporting will be standardized in early MVP phases.
