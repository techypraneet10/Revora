"""Provider adapter and deterministic scripted provider for Revora Phase 05."""

from __future__ import annotations

from typing import Protocol

from pydantic import ValidationError

from revora.config import DiffSealConfig
from revora.models import AttemptRecord, ProviderCandidate, RepairLoopRequest


class ProviderResponseError(ValueError):
    """Raised when a provider returns malformed or schema-invalid candidate output."""


class RepairProvider(Protocol):
    """Adapter boundary for repair candidate generation."""

    def generate_candidate(
        self,
        *,
        request: RepairLoopRequest,
        base_sha: str,
        attempt: int,
        previous_attempts: list[AttemptRecord],
        config: DiffSealConfig,
    ) -> object: ...


def validate_provider_candidate(raw: object) -> ProviderCandidate:
    """Validate raw provider output against ProviderCandidate before touching Git."""
    try:
        return ProviderCandidate.model_validate(raw)
    except ValidationError as exc:
        raise ProviderResponseError(f"Malformed provider candidate: {exc}") from exc


_DEFAULT_FIXTURE_DIFFS: dict[str, tuple[str, str, str]] = {
    "csv-blank-date": (
        "export_csv passes blank dates directly to datetime.strptime.",
        (
            "diff --git a/src/csv_exporter.py b/src/csv_exporter.py\n"
            "--- a/src/csv_exporter.py\n"
            "+++ b/src/csv_exporter.py\n"
            "@@ -9,8 +9,10 @@ def export_csv(records: list[dict[str, object]]) -> str:\n"
            "     writer = csv.writer(output, lineterminator=\"\\n\")\n"
            "     writer.writerow([\"name\", \"date\"])\n"
            "     for record in records:\n"
            "-        raw_date = str(record.get(\"date\") or \"\")\n"
            "+        raw_date = str(record.get(\"date\") or \"\").strip()\n"
            "         # Bug: fails to handle blank dates before parsing.\n"
            "-        formatted_date = datetime.strptime(raw_date, \"%Y-%m-%d\").strftime(\"%Y/%m/%d\")\n"
            "+        formatted_date = (\n"
            "+            datetime.strptime(raw_date, \"%Y-%m-%d\").strftime(\"%Y/%m/%d\") if raw_date else \"\"\n"
            "+        )\n"
            "         writer.writerow([record[\"name\"], formatted_date])\n"
            "     return output.getvalue()\n"
        ),
        "Return an empty CSV date cell when the input date is blank.",
    ),
    "pagination-boundary": (
        "paginate subtracts 1 from slice end, dropping the boundary item on each page.",
        (
            "diff --git a/src/paginator.py b/src/paginator.py\n"
            "--- a/src/paginator.py\n"
            "+++ b/src/paginator.py\n"
            "@@ -10,4 +10,4 @@ def paginate(items: list[T], page: int, page_size: int) -> list[T]:\n"
            "     start = (page - 1) * page_size\n"
            "     # Bug: off-by-one drops the boundary item on each page.\n"
            "-    end = start + page_size - 1\n"
            "+    end = start + page_size\n"
            "     return items[start:end]\n"
        ),
        "Set end = start + page_size so page slices include the boundary item.",
    ),
    "totals-discount": (
        "calculate_total applies discount_pct twice: per item and on subtotal.",
        (
            "diff --git a/src/totals.py b/src/totals.py\n"
            "--- a/src/totals.py\n"
            "+++ b/src/totals.py\n"
            "@@ -4,4 +4,4 @@ def calculate_total(items: list[dict[str, float]], discount_pct: float = 0.0) ->\n"
            "     factor = 1.0 - (discount_pct / 100.0)\n"
            "     # Bug: applies discount per item and then again to the subtotal.\n"
            "-    subtotal = sum(item[\"price\"] * item[\"qty\"] * factor for item in items)\n"
            "+    subtotal = sum(item[\"price\"] * item[\"qty\"] for item in items)\n"
            "     return round(subtotal * factor, 2)\n"
        ),
        "Remove the per-item discount multiplication so discount_pct is applied once.",
    ),
}


class ScriptedRepairProvider:
    """Deterministic scripted provider for reproducible fixture & retry-loop runs."""

    def __init__(self, scripted_sequence: list[object] | None = None) -> None:
        self._sequence = scripted_sequence
        self.call_count = 0
        self.observed_base_shas: list[str] = []

    def generate_candidate(
        self,
        *,
        request: RepairLoopRequest,
        base_sha: str,
        attempt: int,
        previous_attempts: list[AttemptRecord],
        config: DiffSealConfig,
    ) -> object:
        self.call_count += 1
        self.observed_base_shas.append(base_sha)

        if self._sequence is not None:
            idx = min(attempt - 1, len(self._sequence) - 1)
            return self._sequence[idx]

        for key, (diagnosis, diff_text, summary) in _DEFAULT_FIXTURE_DIFFS.items():
            if key in request.issue_id or key in request.repo_path:
                return {
                    "candidate_id": f"{key}-attempt-{attempt}",
                    "provider_name": config.model_provider,
                    "model_name": config.model_name,
                    "diagnosis": diagnosis,
                    "diff_text": diff_text,
                    "summary": summary,
                }

        return {
            "candidate_id": f"{request.issue_id}-attempt-{attempt}",
            "provider_name": config.model_provider,
            "model_name": config.model_name,
            "diagnosis": f"Scripted fallback diagnosis for {request.title}",
            "diff_text": "--- a/missing.py\n+++ b/missing.py\n@@ -1,1 +1,1 @@\n-a\n+b\n",
            "summary": "Fallback scripted diff.",
        }
