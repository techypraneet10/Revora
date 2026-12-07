"""Deterministic, side-effect-free fake model for Revora Phase 01."""

from __future__ import annotations

import hashlib
import json

from revora.config import DiffSealConfig
from revora.models import IssueRequest, RepairResponse

_FIXTURE_RESPONSES: dict[str, tuple[str, str, str]] = {
    "totals-discount": (
        "calculate_total applies discount_pct twice: once per line item and again on subtotal.",
        (
            "--- a/src/totals.py\n"
            "+++ b/src/totals.py\n"
            "@@ -5,4 +5,4 @@ def calculate_total(items: list[dict[str, float]], discount_pct: float = 0.0) ->\n"
            "     factor = 1.0 - (discount_pct / 100.0)\n"
            "-    subtotal = sum(item[\"price\"] * item[\"qty\"] * factor for item in items)\n"
            "+    subtotal = sum(item[\"price\"] * item[\"qty\"] for item in items)\n"
            "     return round(subtotal * factor, 2)\n"
        ),
        "Remove the per-item discount multiplication so discount_pct is applied once to subtotal.",
    ),
    "csv-blank-date": (
        "export_csv passes blank or None date strings directly to datetime.strptime.",
        (
            "--- a/src/csv_exporter.py\n"
            "+++ b/src/csv_exporter.py\n"
            "@@ -11,4 +11,7 @@ def export_csv(records: list[dict[str, object]]) -> str:\n"
            "     for record in records:\n"
            "-        raw_date = str(record.get(\"date\") or \"\")\n"
            "-        formatted_date = datetime.strptime(raw_date, \"%Y-%m-%d\").strftime(\"%Y/%m/%d\")\n"
            "+        raw_date = str(record.get(\"date\") or \"\").strip()\n"
            "+        formatted_date = (\n"
            "+            datetime.strptime(raw_date, \"%Y-%m-%d\").strftime(\"%Y/%m/%d\") if raw_date else \"\"\n"
            "+        )\n"
            "         writer.writerow([record[\"name\"], formatted_date])\n"
        ),
        "Guard datetime.strptime so blank dates export as empty CSV cells.",
    ),
    "pagination-boundary": (
        "paginate subtracts 1 from slice end, dropping the boundary item on every page.",
        (
            "--- a/src/paginator.py\n"
            "+++ b/src/paginator.py\n"
            "@@ -9,3 +9,3 @@ def paginate(items: list[T], page: int, page_size: int) -> list[T]:\n"
            "     start = (page - 1) * page_size\n"
            "-    end = start + page_size - 1\n"
            "+    end = start + page_size\n"
            "     return items[start:end]\n"
        ),
        "Use end = start + page_size so page slices include the boundary item.",
    ),
}


def _compute_deterministic_hash(request: IssueRequest, config: DiffSealConfig) -> str:
    canonical = json.dumps(
        {
            "issue_id": request.issue_id,
            "title": request.title,
            "description": request.description,
            "repo_path": request.repo_path,
            "reproduction_command": request.reproduction_command,
            "expected_behavior": request.expected_behavior,
            "model_provider": config.model_provider,
            "model_name": config.model_name,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def run_fake_model(request: IssueRequest, config: DiffSealConfig) -> RepairResponse:
    """Produce a deterministic, validated RepairResponse for a validated IssueRequest."""
    matched = None
    for key, template in _FIXTURE_RESPONSES.items():
        if key in request.issue_id or key in request.repo_path:
            matched = template
            break

    if matched is not None:
        diagnosis, patch, summary = matched
    else:
        diagnosis = f"Deterministic fake diagnosis for '{request.title}' in '{request.repo_path}'."
        patch = (
            f"--- a/{request.repo_path}/placeholder.py\n"
            f"+++ b/{request.repo_path}/placeholder.py\n"
            "@@ -1,1 +1,1 @@\n"
            "-# defective implementation\n"
            "+# deterministic fake repair\n"
        )
        summary = f"Proposed deterministic repair for issue {request.issue_id}."

    return RepairResponse(
        status="ok",
        request_id=request.issue_id,
        model_provider=config.model_provider,
        model_name=config.model_name,
        diagnosis=diagnosis,
        patch=patch,
        summary=summary,
        deterministic_hash=_compute_deterministic_hash(request, config),
    )
