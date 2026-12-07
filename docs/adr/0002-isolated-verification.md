# ADR-0002: Isolated, Network-Disabled Verification

- **Status**: Accepted
- **Date**: 2026-12-06
- **Phase**: 00 (Scope and contracts)

## Context

Target repositories and model-generated patches are untrusted inputs. Executing `pytest` or arbitrary repository code directly on the host with full filesystem and network access risks data exfiltration, credential leakage, unintended side effects on host files, and flaky tests that depend on external services.

## Decision

All reproduction and verification runs in the MVP will execute in an isolated workspace/sandbox with network access disabled by default and filesystem writes restricted to the temporary run directory.

## Rationale

- Prevents untrusted repository code or model-generated patches from contacting external hosts or exfiltrating host secrets.
- Eliminates host-state contamination across repair attempts.
- Enforces the explicit non-goals of no unrestricted shell and no arbitrary production access.

## Consequences

- **Positive**: Strong containment of untrusted code execution; repeatable test environments.
- **Negative**: Repositories that require live network access during `pytest` are out of scope for MVP verification unless dependencies are pre-cached or mocked.
- **Future Phases**: Runner/sandbox implementation must enforce network isolation, strip host environment secrets, and mount or copy only the pinned repository snapshot.
