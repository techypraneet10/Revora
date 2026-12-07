# DiffSeal Threat Model

This threat model defines the assets, trust boundaries, credible misuse and failure scenarios, security controls, and residual risks for DiffSeal across the MVP (Phases 00–13) and planned General Chat Mode web beta (post-Phase 13).

> [!NOTE]
> **Control Status Distinction (Phase 00)**
> At Phase 00 (Scope and contracts), DiffSeal consists solely of scope documentation, ADRs, this threat model, and synthetic local fixtures. Runtime execution controls (sandbox isolation, network disabling, secret scrubbing, and patch validation) are **planned controls** for Phases 01+ unless explicitly marked as **currently evidenced** in Phase 00.

## 1. Assets

| Asset | Description | Sensitivity |
| :--- | :--- | :--- |
| **Model Provider Credentials** | API keys / tokens used to authenticate with the configured LLM provider. | High (secret) |
| **Host Environment & Filesystem** | Developer workstation files, SSH keys, cloud credentials, and unrelated repositories outside the pinned target snapshot. | High |
| **Target Repository Source & History** | Revision-pinned source code, tests, and git history supplied to DiffSeal. | Medium–High (may be proprietary) |
| **Exported Patch & Verification Logs** | Generated unified diffs, reproduction outputs, and session logs. | Medium |
| **Remote Repositories & External Services** | Git remotes, PR/issue APIs, and production systems (out of scope for MVP writes). | High |
| **Beta Web Session & Auth Tokens** | User authentication credentials and chat session state in planned General Chat Mode (post-Phase 13). | High |

## 2. Trust Boundaries

1. **TB-1: Host / CLI Orchestrator ↔ Untrusted Target Repository**
   - Target repository code, `pyproject.toml`/`setup.py`, `conftest.py`, and test fixtures may contain arbitrary Python code or prompt-injection payloads in comments/strings.
2. **TB-2: CLI Orchestrator ↔ External Model Provider**
   - Prompts containing repository context cross the network boundary to the model provider; responses (patches, shell/test suggestions, explanations) return as untrusted output.
3. **TB-3: Verification Sandbox ↔ Host OS / Network**
   - Execution of target repository tests (`pytest`) and candidate patches must be isolated from host credentials, host filesystem writes outside the workspace, and outbound network access.
4. **TB-4: Local Patch Artifact ↔ Remote / External Publication**
   - Exporting a local `.patch`/`.diff` file is local-only; any remote push, PR creation, or external write crosses into privileged external state.
5. **TB-5: Web Client ↔ Authenticated General Chat Mode Backend (Planned Post-Phase 13)**
   - Browser requests cross an authentication and session-authorization boundary before accessing repair sessions or triggering actions.

## 3. Credible Misuse and Failure Cases

| ID | Threat / Failure Case | Boundary | Impact |
| :--- | :--- | :--- | :--- |
| **T-1** | **Untrusted repository code execution**: Malicious or buggy `conftest.py`, `setup.py`, or test code executes arbitrary commands during `pytest` collection/run, reading host secrets or mutating host files. | TB-1, TB-3 | Credential theft, host filesystem corruption. |
| **T-2** | **Prompt injection via repository content**: Comments, issue text, or filenames inside a target repo instruct the model to emit a backdoor patch or exfiltrate secrets into code/logs. | TB-1, TB-2 | Malicious patch output; secret leakage into diff/logs. |
| **T-3** | **Untrusted model output**: Model emits a syntactically invalid patch, a patch that deletes/weakens assertions ("reward hacking"), or a patch that introduces unsafe code (`subprocess`, `eval`, network calls). | TB-2, TB-3 | False-positive verification, insecure patch export. |
| **T-4** | **Secret exposure in logs or prompts**: Host environment variables (e.g., `OPENAI_API_KEY`, `GEMINI_API_KEY`, `AWS_*`) leak into sandboxed test subprocesses, crash tracebacks, or exported logs. | TB-2, TB-3 | Credential compromise. |
| **T-5** | **Excessive filesystem or network permissions**: Verification runner can write outside the temporary run directory or make outbound HTTP/DNS requests to exfiltrate proprietary source code. | TB-3 | Data exfiltration, unintended host mutation. |
| **T-6** | **Unauthorized external writes**: A bug or prompt injection triggers `git push`, PR creation, or external API mutations without explicit user approval. | TB-4, TB-5 | Unauthorized repository/production changes. |
| **T-7** | **Unauthenticated / cross-tenant access in General Chat Mode**: Missing auth or broken session scoping in the post-Phase 13 web beta exposes another user's repo diffs or triggers runs. | TB-5 | Unauthorized data access or compute abuse. |

## 4. Controls: Current Evidence vs. Planned

### Currently Evidenced Controls (Phase 00)
- **Synthetic-only Phase 00 fixtures**: `fixtures/csv-blank-date`, `fixtures/pagination-boundary`, and `fixtures/totals-discount` use synthetic data only and contain no real credentials or external network calls (evidenced by inspection of `fixtures/`).
- **Discovery isolation**: Root `pyproject.toml` configures `norecursedirs` to exclude `fixtures` from normal root `pytest` discovery, preventing intentional fixture failures from polluting normal test runs (evidenced by root `pytest` execution).
- **Contractual & architectural guardrails**: `README.md` and `docs/adr/0001`–`0004` formally establish revision-pinned inputs, isolated network-disabled verification, patch-only MVP delivery, and explicit authorization before external writes.

### Planned Controls (Phases 01–13 & Post-Phase 13 Beta)
- **Isolated, network-disabled verification runner (Phases 01–13, addresses T-1, T-4, T-5)**:
  - Execute `pytest` in an ephemeral workspace copy of the revision-pinned snapshot with outbound network disabled.
  - Strip/whitelist environment variables passed to test subprocesses so model provider keys and host secrets are never visible to target repo code.
  - Restrict filesystem writes to the temporary run workspace.
- **Untrusted model output & patch validation (Phases 01–13, addresses T-2, T-3)**:
  - Apply model-generated diffs only within the isolated workspace; reject patches that modify test assertions unless explicitly scoped, or flag suspicious diff patterns during verification.
  - Require reproduction test to fail before patch and pass after patch, alongside existing regression tests.
- **Secret redaction in logs & prompts (Phases 01–13, addresses T-4)**:
  - Scrub known credential patterns and configured API keys from CLI output, verification logs, and persisted artifacts.
- **Patch-only MVP delivery & explicit authorization gate (MVP + Post-Phase 13, addresses T-6)**:
  - MVP CLI only writes local patch files/logs; no `git push` or remote API write capabilities exist in MVP.
  - Post-Phase 13 General Chat Mode will require explicit per-action user confirmation before any remote publication.
- **Authenticated General Chat Mode (Post-Phase 13, addresses T-7)**:
  - Require authenticated user sessions, per-user workspace isolation, and authorization checks on all web beta endpoints.

## 5. Residual Risks

- **Verification completeness**: Passing a repository's `pytest` suite does not guarantee total semantic correctness (`README.md` non-goal: *no guaranteed correctness*). Humans must review every exported patch before applying or merging.
- **Proprietary code sent to model provider**: In the MVP, context from the target repository is sent to the configured external model provider for diagnosis and patch synthesis; users must ensure their provider's data-handling terms align with their repository's confidentiality requirements.
- **Local workstation trust**: Before Phase 01+ sandboxing is implemented, running fixture or repo tests directly on the host relies on the user trusting the inspected local files.
