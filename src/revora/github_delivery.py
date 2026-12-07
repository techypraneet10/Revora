"""Phase 14 GitHub delivery: webhook HMAC, dedup, approval checks, and draft PR creation."""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path
import sqlite3
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict


class WebhookAuthError(PermissionError):
    """Raised when webhook HMAC signature verification fails."""


class StaleApprovalError(ValueError):
    """Raised when approval does not match current base SHA, patch SHA, or authorization."""


class ApprovalRecord(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    approved_by: str
    approved_base_sha: str
    approved_patch_sha256: str
    explicitly_authorized: bool = True


class DraftPRRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    repo_full_name: str
    title: str
    body: str
    head_branch: str
    base_branch: str
    draft: Literal[True] = True
    installation_token_id: str


class DeliveryResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["created_draft_pr", "duplicate_ignored"]
    delivery_id: str
    pr_number: int | None = None
    pr_request: DraftPRRequest | None = None


class GitHubClient(Protocol):
    def get_installation_token(self, installation_id: int) -> str: ...
    def create_pull_request(self, req: DraftPRRequest, *, token: str) -> int: ...


class MockGitHubClient:
    """Controlled mock GitHub client for offline Phase 14 verification."""

    def __init__(self) -> None:
        self.token_requests: list[int] = []
        self.created_prs: list[DraftPRRequest] = []

    def get_installation_token(self, installation_id: int) -> str:
        self.token_requests.append(installation_id)
        return f"ghs_mock_install_{installation_id}"

    def create_pull_request(self, req: DraftPRRequest, *, token: str) -> int:
        if not token.startswith("ghs_"):
            raise PermissionError("Invalid installation token")
        self.created_prs.append(req)
        return 100 + len(self.created_prs)


class DeliveryLedger:
    """SQLite-backed idempotency ledger for webhook delivery IDs."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS deliveries (delivery_id TEXT PRIMARY KEY)"
            )

    def record_once(self, delivery_id: str) -> bool:
        """Return True if delivery_id is new, False if already processed."""
        with sqlite3.connect(str(self.db_path)) as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO deliveries (delivery_id) VALUES (?)", (delivery_id,)
            )
            return cur.rowcount == 1


def verify_webhook_signature(
    payload_bytes: bytes, signature_header: str | None, secret: str
) -> None:
    """Verify X-Hub-Signature-256 header using constant-time HMAC comparison."""
    if not signature_header or not signature_header.startswith("sha256="):
        raise WebhookAuthError("Missing or malformed X-Hub-Signature-256 header")
    expected_mac = hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
    expected = f"sha256={expected_mac}"
    if not hmac.compare_digest(signature_header, expected):
        raise WebhookAuthError("Webhook signature mismatch")


def deliver_draft_pr(
    *,
    delivery_id: str,
    payload_bytes: bytes,
    signature_header: str | None,
    webhook_secret: str,
    ledger: DeliveryLedger,
    installation_id: int,
    repo_full_name: str,
    head_branch: str,
    base_branch: str,
    title: str,
    body: str,
    current_base_sha: str,
    current_patch_text: str,
    approval: ApprovalRecord,
    github_client: GitHubClient,
) -> DeliveryResult:
    """Verify webhook, deduplicate delivery, validate approval, and create a draft PR."""
    verify_webhook_signature(payload_bytes, signature_header, webhook_secret)

    if not approval.explicitly_authorized:
        raise StaleApprovalError("Delivery requires explicit user authorization")
    if approval.approved_base_sha != current_base_sha:
        raise StaleApprovalError(
            f"Stale approval base SHA: approved {approval.approved_base_sha}, current {current_base_sha}"
        )
    current_patch_sha = hashlib.sha256(current_patch_text.encode("utf-8")).hexdigest()
    if approval.approved_patch_sha256 != current_patch_sha:
        raise StaleApprovalError("Stale approval: patch content changed since approval")

    if not ledger.record_once(delivery_id):
        return DeliveryResult(status="duplicate_ignored", delivery_id=delivery_id)

    token = github_client.get_installation_token(installation_id)
    pr_req = DraftPRRequest(
        repo_full_name=repo_full_name,
        title=title,
        body=body,
        head_branch=head_branch,
        base_branch=base_branch,
        draft=True,
        installation_token_id=f"inst-{installation_id}",
    )
    pr_num = github_client.create_pull_request(pr_req, token=token)
    return DeliveryResult(
        status="created_draft_pr",
        delivery_id=delivery_id,
        pr_number=pr_num,
        pr_request=pr_req,
    )
