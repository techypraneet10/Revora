"""Phase 08 structured issue planning bound to pinned repository evidence."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from revora.config import DiffSealConfig
from revora.impact import load_or_build_impact_graph, query_impact_graph
from revora.models import RepairLoopRequest


class PlanAmbiguity(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    is_ambiguous: bool
    reason: str | None = None
    clarifying_questions: list[str] = Field(default_factory=list)


class IssuePlan(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["ready", "needs_clarification", "rejected"]
    issue_id: str
    base_sha: str
    requirements: list[str] = Field(default_factory=list)
    ambiguity: PlanAmbiguity
    edit_scope: list[str] = Field(default_factory=list)
    test_plan: list[str] = Field(default_factory=list)
    rejection_reason: str | None = None


class IssuePlanner(Protocol):
    def propose_plan(
        self,
        *,
        request: RepairLoopRequest,
        base_sha: str,
        candidate_files: list[str],
        candidate_tests: list[str],
    ) -> object: ...


_VAGUE_MARKERS = ("something is broken", "fix the bug", "doesn't work", "unknown error", "tbd")


class DeterministicPlanner:
    """Deterministic local planner grounded in ImpactGraph evidence."""

    def propose_plan(
        self,
        *,
        request: RepairLoopRequest,
        base_sha: str,
        candidate_files: list[str],
        candidate_tests: list[str],
    ) -> object:
        combined = f"{request.title} {request.description}".lower()
        words = [w for w in combined.split() if len(w) > 2]
        if len(words) < 5 or any(marker in combined for marker in _VAGUE_MARKERS):
            return {
                "status": "needs_clarification",
                "issue_id": request.issue_id,
                "base_sha": base_sha,
                "requirements": [],
                "ambiguity": {
                    "is_ambiguous": True,
                    "reason": "Issue description lacks concrete reproduction details or target behavior.",
                    "clarifying_questions": [
                        "Which function or module exhibits the defect?",
                        "What exact input and expected output define the failure?",
                    ],
                },
                "edit_scope": [],
                "test_plan": [],
            }

        return {
            "status": "ready",
            "issue_id": request.issue_id,
            "base_sha": base_sha,
            "requirements": [
                f"Address defect: {request.title}",
                f"Preserve existing behavior while satisfying: {request.description}",
            ],
            "ambiguity": {
                "is_ambiguous": False,
                "reason": None,
                "clarifying_questions": [],
            },
            "edit_scope": candidate_files[:3],
            "test_plan": candidate_tests[:5] if candidate_tests else request.pytest_args,
        }


def build_issue_plan(
    request: RepairLoopRequest,
    config: DiffSealConfig,
    *,
    cache_dir: Path | None = None,
    planner: IssuePlanner | None = None,
) -> IssuePlan:
    """Ground planning in pinned ImpactGraph evidence and enforce ambiguity/schema gates."""
    repo_dir = Path(request.repo_path).resolve()
    cache_root = cache_dir.resolve() if cache_dir is not None else Path(config.index_cache_root)
    index, graph, _ = load_or_build_impact_graph(
        repo_dir,
        ref=request.target_ref,
        cache_root=cache_root,
        timeout_seconds=config.timeout_seconds,
    )
    impact = query_impact_graph(
        index, graph, f"{request.title} {request.description}", top_k=3, max_hops=2, max_nodes=10
    )

    candidate_files = list(
        dict.fromkeys(
            n.path
            for n in impact.neighbors
            if not Path(n.path).name.startswith("test_")
        )
    )
    candidate_tests = [f"{t.path}::{t.name}" for t in impact.selected_tests]

    active_planner = planner or DeterministicPlanner()
    raw_plan = active_planner.propose_plan(
        request=request,
        base_sha=index.commit_sha,
        candidate_files=candidate_files,
        candidate_tests=candidate_tests,
    )

    try:
        plan = IssuePlan.model_validate(raw_plan)
    except ValidationError as exc:
        return IssuePlan(
            status="rejected",
            issue_id=request.issue_id,
            base_sha=index.commit_sha,
            ambiguity=PlanAmbiguity(is_ambiguous=False),
            rejection_reason=f"Malformed planner output: {exc}",
        )

    if plan.base_sha != index.commit_sha:
        return IssuePlan(
            status="rejected",
            issue_id=request.issue_id,
            base_sha=index.commit_sha,
            ambiguity=PlanAmbiguity(is_ambiguous=False),
            rejection_reason="Planner output base_sha does not match pinned commit SHA",
        )

    if plan.ambiguity.is_ambiguous or plan.status == "needs_clarification":
        return plan.model_copy(update={"status": "needs_clarification"})

    if not plan.requirements or not plan.edit_scope:
        return IssuePlan(
            status="rejected",
            issue_id=request.issue_id,
            base_sha=index.commit_sha,
            ambiguity=PlanAmbiguity(is_ambiguous=False),
            rejection_reason="Ready plan must specify non-empty requirements and edit_scope",
        )

    return plan
