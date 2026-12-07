"""Phase 14 GitHub delivery tests: HMAC, dedup, stale approval, and mocked draft PR."""

from __future__ import annotations

import hashlib
import hmac
from pathlib import Path

import pytest

from revora.github_delivery import (
    ApprovalRecord,
    DeliveryLedger,
    MockGitHubClient,
    StaleApprovalError,
    WebhookAuthError,
    deliver_draft_pr,
)


def _sign(payload: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def test_github_delivery_dedup_stale_approval_and_mocked_draft_pr(tmp_path: Path):
    secret = "whsec_test_secret"
    payload = b'{"action":"opened","issue":{"number":1}}'
    sig = _sign(payload, secret)
    base_sha = "a" * 40
    patch_text = "--- a/src/totals.py\n+++ b/src/totals.py\n@@ -1 +1 @@\n-a\n+b\n"
    patch_sha = hashlib.sha256(patch_text.encode("utf-8")).hexdigest()

    ledger = DeliveryLedger(tmp_path / "deliveries.db")
    gh = MockGitHubClient()
    approval = ApprovalRecord(
        approved_by="maintainer",
        approved_base_sha=base_sha,
        approved_patch_sha256=patch_sha,
        explicitly_authorized=True,
    )

    # 1. Invalid signature rejected
    with pytest.raises(WebhookAuthError):
        deliver_draft_pr(
            delivery_id="deliv-bad-sig",
            payload_bytes=payload,
            signature_header="sha256=bad",
            webhook_secret=secret,
            ledger=ledger,
            installation_id=42,
            repo_full_name="org/repo",
            head_branch="diffseal/fix-1",
            base_branch="main",
            title="Fix totals",
            body="Verified by PatchProof",
            current_base_sha=base_sha,
            current_patch_text=patch_text,
            approval=approval,
            github_client=gh,
        )
    assert len(gh.created_prs) == 0

    # 2. Stale approval rejected when base_sha or patch changes
    with pytest.raises(StaleApprovalError, match="Stale approval"):
        deliver_draft_pr(
            delivery_id="deliv-stale",
            payload_bytes=payload,
            signature_header=sig,
            webhook_secret=secret,
            ledger=ledger,
            installation_id=42,
            repo_full_name="org/repo",
            head_branch="diffseal/fix-1",
            base_branch="main",
            title="Fix totals",
            body="Verified by PatchProof",
            current_base_sha="b" * 40,
            current_patch_text=patch_text,
            approval=approval,
            github_client=gh,
        )
    assert len(gh.created_prs) == 0

    # 3. Valid approval creates mocked draft PR
    res1 = deliver_draft_pr(
        delivery_id="deliv-001",
        payload_bytes=payload,
        signature_header=sig,
        webhook_secret=secret,
        ledger=ledger,
        installation_id=42,
        repo_full_name="org/repo",
        head_branch="diffseal/fix-1",
        base_branch="main",
        title="Fix totals",
        body="Verified by PatchProof",
        current_base_sha=base_sha,
        current_patch_text=patch_text,
        approval=approval,
        github_client=gh,
    )
    assert res1.status == "created_draft_pr"
    assert res1.pr_number == 101
    assert res1.pr_request is not None and res1.pr_request.draft is True
    assert len(gh.created_prs) == 1

    # 4. Duplicate delivery cannot repeat downstream side effect
    res2 = deliver_draft_pr(
        delivery_id="deliv-001",
        payload_bytes=payload,
        signature_header=sig,
        webhook_secret=secret,
        ledger=ledger,
        installation_id=42,
        repo_full_name="org/repo",
        head_branch="diffseal/fix-1",
        base_branch="main",
        title="Fix totals",
        body="Verified by PatchProof",
        current_base_sha=base_sha,
        current_patch_text=patch_text,
        approval=approval,
        github_client=gh,
    )
    assert res2.status == "duplicate_ignored"
    assert len(gh.created_prs) == 1
