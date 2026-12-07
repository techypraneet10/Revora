"""DiffSeal local Python CLI entry point (Phase 01)."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
import json
import logging
from pathlib import Path
import sys

from pydantic import ValidationError

from revora.baseline import IsolationBackend, RuntimeUnavailableError, run_baseline
from revora.benchmark import DEFAULT_BENCHMARK_TASKS, run_benchmark
from revora.config import ConfigError, DiffSealConfig, load_config
from revora.fake_model import run_fake_model
from revora.impact import load_or_build_impact_graph, query_impact_graph
from revora.index import load_or_build_index, search_index
from revora.ingest import (
    AuthorizationError,
    GitTransport,
    IngestError,
    UrlValidationError,
    ingest_repository,
)
from revora.models import (
    BaselineRequest,
    BaselineResult,
    IssueRequest,
    PatchRequest,
    PatchResult,
    RepairLoopRequest,
    RepairLoopResult,
    RepairResponse,
    RepoIngestRequest,
    RepoSnapshot,
    SearchResult,
)
from revora.patch.apply import apply_patch_in_worktree
from revora.planning import IssuePlan, build_issue_plan
from revora.provider import RepairProvider
from revora.repair import run_repair_loop


class _JsonLogFormatter(logging.Formatter):
    """Formats log records as single-line JSON for stderr."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        event = getattr(record, "event", None)
        if event is not None:
            payload["event"] = event
        return json.dumps(payload, separators=(",", ":"))


def _configure_logger(level: str) -> logging.Logger:
    logger = logging.getLogger("revora.cli")
    logger.handlers.clear()
    logger.setLevel(getattr(logging, level))
    logger.propagate = False
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_JsonLogFormatter())
    logger.addHandler(handler)
    return logger


def _emit_error(logger: logging.Logger, code: str, detail: str) -> None:
    logger.error("%s: %s", code, detail, extra={"event": code})


def _read_raw_input(input_arg: str) -> str:
    if input_arg == "-":
        return sys.stdin.read()
    path = Path(input_arg)
    if not path.is_file():
        raise FileNotFoundError(f"Input file not found: {path}")
    return path.read_text(encoding="utf-8")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="revora",
        description="Revora Phase 01 local CLI: validate an issue request and emit deterministic repair JSON.",
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to an issue request JSON file, or '-' to read JSON from stdin.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to a local JSON configuration file.",
    )
    return parser


def _build_ingest_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="revora ingest",
        description="Revora Phase 02: authorize, pin, and inventory an HTTPS Git repository.",
    )
    parser.add_argument(
        "--repo",
        required=True,
        help="Authorized HTTPS repository URL.",
    )
    parser.add_argument(
        "--ref",
        default="HEAD",
        help="Branch, tag, or full commit SHA to pin (default: HEAD).",
    )
    parser.add_argument(
        "--authorize",
        action="store_true",
        help="Explicitly authorize this repository target for this local run.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to a local JSON configuration file.",
    )
    return parser


def _run_ingest(
    argv: list[str],
    *,
    transport: GitTransport | None = None,
) -> int:
    parser = _build_ingest_parser()
    args = parser.parse_args(argv)
    logger = _configure_logger("INFO")

    try:
        config = load_config(Path(args.config) if args.config else None)
    except ConfigError as exc:
        _emit_error(logger, "invalid_config", str(exc))
        return 2

    logger = _configure_logger(config.log_level)
    logger.info(
        "Loaded local configuration for ingestion",
        extra={"event": "config_loaded"},
    )

    try:
        ingest_req = RepoIngestRequest.model_validate(
            {"repo_url": args.repo, "ref": args.ref, "authorize": args.authorize}
        )
    except ValidationError as exc:
        _emit_error(logger, "invalid_request", f"Ingestion request validation failed: {exc}")
        return 2

    try:
        snapshot = ingest_repository(ingest_req, config, transport=transport)
    except UrlValidationError as exc:
        _emit_error(logger, "invalid_url", str(exc))
        return 2
    except AuthorizationError as exc:
        _emit_error(logger, "unauthorized_repo", str(exc))
        return 2
    except IngestError as exc:
        _emit_error(logger, "ingest_error", str(exc))
        return 2

    validated_snapshot = RepoSnapshot.model_validate(snapshot.model_dump())
    logger.info(
        "Pinned %s at %s (%d eligible entries)",
        validated_snapshot.repo_identity,
        validated_snapshot.commit_sha,
        len(validated_snapshot.inventory),
        extra={"event": "snapshot_ready"},
    )
    sys.stdout.write(validated_snapshot.model_dump_json(indent=2) + "\n")
    return 0


def _build_baseline_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="revora baseline",
        description="Revora Phase 03: run isolated baseline pytest against a pinned commit.",
    )
    parser.add_argument("--repo", required=True, help="Authorized HTTPS repository URL.")
    parser.add_argument("--ref", default="HEAD", help="Branch, tag, or full commit SHA.")
    parser.add_argument(
        "--authorize",
        action="store_true",
        help="Explicitly authorize this repository target for this local run.",
    )
    parser.add_argument(
        "--pytest-arg",
        action="append",
        dest="pytest_args",
        default=None,
        help="Argument passed to pytest (repeatable; defaults to 'tests').",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="Execution timeout in seconds (1-300).",
    )
    parser.add_argument(
        "--evidence-dir",
        default=None,
        help="Directory to retain stdout.log, stderr.log, and junit.xml.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to a local JSON configuration file.",
    )
    return parser


def _run_baseline(
    argv: list[str],
    *,
    transport: GitTransport | None = None,
    backend: IsolationBackend | None = None,
) -> int:
    parser = _build_baseline_parser()
    args = parser.parse_args(argv)
    logger = _configure_logger("INFO")

    try:
        config = load_config(Path(args.config) if args.config else None)
    except ConfigError as exc:
        _emit_error(logger, "invalid_config", str(exc))
        return 2

    logger = _configure_logger(config.log_level)
    logger.info("Loaded local configuration for baseline execution", extra={"event": "config_loaded"})

    req_payload: dict[str, object] = {
        "repo_url": args.repo,
        "ref": args.ref,
        "authorize": args.authorize,
    }
    if args.pytest_args is not None:
        req_payload["pytest_args"] = args.pytest_args
    if args.timeout is not None:
        req_payload["timeout_seconds"] = args.timeout

    try:
        baseline_req = BaselineRequest.model_validate(req_payload)
    except ValidationError as exc:
        _emit_error(logger, "invalid_request", f"Baseline request validation failed: {exc}")
        return 2

    try:
        result = run_baseline(
            baseline_req,
            config,
            evidence_dir=Path(args.evidence_dir) if args.evidence_dir else None,
            transport=transport,
            backend=backend,
        )
    except UrlValidationError as exc:
        _emit_error(logger, "invalid_url", str(exc))
        return 2
    except AuthorizationError as exc:
        _emit_error(logger, "unauthorized_repo", str(exc))
        return 2
    except RuntimeUnavailableError as exc:
        _emit_error(logger, "runtime_unavailable", str(exc))
        return 2
    except IngestError as exc:
        _emit_error(logger, "ingest_error", str(exc))
        return 2

    validated = BaselineResult.model_validate(result.model_dump())
    logger.info(
        "Baseline completed (outcome=%s, pytest_exit_code=%s, workspace_cleaned=%s)",
        validated.outcome,
        validated.pytest_exit_code,
        validated.workspace_cleaned,
        extra={"event": "baseline_completed"},
    )
    sys.stdout.write(validated.model_dump_json(indent=2) + "\n")
    return 0 if validated.outcome in ("reproduced_failure", "passed") else 2


def _build_apply_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="revora apply",
        description="Revora Phase 04: validate and apply a unified diff in a disposable worktree.",
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to a PatchRequest JSON file, or '-' to read JSON from stdin.",
    )
    parser.add_argument(
        "--artifact-dir",
        default=None,
        help="Optional directory to retain the reviewable patch-result.json artifact.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to a local JSON configuration file.",
    )
    return parser


def _run_apply(argv: list[str]) -> int:
    parser = _build_apply_parser()
    args = parser.parse_args(argv)
    logger = _configure_logger("INFO")

    try:
        config = load_config(Path(args.config) if args.config else None)
    except ConfigError as exc:
        _emit_error(logger, "invalid_config", str(exc))
        return 2

    logger = _configure_logger(config.log_level)
    logger.info("Loaded local configuration for patch application", extra={"event": "config_loaded"})

    try:
        raw_text = _read_raw_input(args.input)
    except OSError as exc:
        _emit_error(logger, "input_read_error", str(exc))
        return 2

    try:
        raw_payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        _emit_error(logger, "malformed_json", f"Invalid JSON input: {exc}")
        return 2

    if not isinstance(raw_payload, dict):
        _emit_error(logger, "invalid_request", "Input JSON root must be an object")
        return 2

    try:
        patch_req = PatchRequest.model_validate(raw_payload)
    except ValidationError as exc:
        _emit_error(logger, "invalid_request", f"Patch request validation failed: {exc}")
        return 2

    result = apply_patch_in_worktree(
        patch_req,
        config,
        artifact_dir=Path(args.artifact_dir) if args.artifact_dir else None,
    )
    validated = PatchResult.model_validate(result.model_dump())

    if validated.status == "ok":
        logger.info(
            "Applied patch at base %s (%d paths)",
            validated.actual_base_sha,
            len(validated.changed_paths),
            extra={"event": "patch_applied"},
        )
    else:
        logger.error(
            "Patch rejected at stage %s: %s",
            validated.failure_stage,
            validated.rejection_reason,
            extra={"event": "patch_rejected"},
        )

    sys.stdout.write(validated.model_dump_json(indent=2) + "\n")
    return 0 if validated.status == "ok" else 2


def _build_repair_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="revora repair",
        description="Revora Phase 05: run bounded baseline + patch + isolated verification loop.",
    )
    parser.add_argument(
        "--input",
        required=True,
        help="Path to a RepairLoopRequest JSON file, or '-' to read JSON from stdin.",
    )
    parser.add_argument(
        "--evidence-dir",
        default=None,
        help="Optional directory to retain repair-result.json and per-attempt evidence.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to a local JSON configuration file.",
    )
    return parser


def _run_repair(
    argv: list[str],
    *,
    provider: RepairProvider | None = None,
    backend: IsolationBackend | None = None,
) -> int:
    parser = _build_repair_parser()
    args = parser.parse_args(argv)
    logger = _configure_logger("INFO")

    try:
        config = load_config(Path(args.config) if args.config else None)
    except ConfigError as exc:
        _emit_error(logger, "invalid_config", str(exc))
        return 2

    logger = _configure_logger(config.log_level)
    logger.info("Loaded local configuration for repair loop", extra={"event": "config_loaded"})

    try:
        raw_text = _read_raw_input(args.input)
    except OSError as exc:
        _emit_error(logger, "input_read_error", str(exc))
        return 2

    try:
        raw_payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        _emit_error(logger, "malformed_json", f"Invalid JSON input: {exc}")
        return 2

    if not isinstance(raw_payload, dict):
        _emit_error(logger, "invalid_request", "Input JSON root must be an object")
        return 2

    try:
        repair_req = RepairLoopRequest.model_validate(raw_payload)
    except ValidationError as exc:
        _emit_error(logger, "invalid_request", f"Repair request validation failed: {exc}")
        return 2

    result = run_repair_loop(
        repair_req,
        config,
        evidence_dir=Path(args.evidence_dir) if args.evidence_dir else None,
        provider=provider,
        backend=backend,
    )
    validated = RepairLoopResult.model_validate(result.model_dump())

    if validated.status == "resolved":
        logger.info(
            "Repair resolved for %s in %d attempt(s)",
            validated.issue_id,
            validated.attempts_used,
            extra={"event": "repair_resolved"},
        )
    else:
        logger.error(
            "Repair ended with status=%s: %s",
            validated.status,
            validated.error_detail,
            extra={"event": f"repair_{validated.status}"},
        )

    sys.stdout.write(validated.model_dump_json(indent=2) + "\n")
    return 0 if validated.status == "resolved" else 2


def _build_search_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="revora search",
        description="Revora Phase 06: index committed Python files at a pinned SHA and run BM25 search.",
    )
    parser.add_argument("--repo", required=True, help="Local Git repository path.")
    parser.add_argument("--query", required=True, help="BM25 search query text.")
    parser.add_argument("--ref", default="HEAD", help="Branch, tag, or full commit SHA (default: HEAD).")
    parser.add_argument("--top-k", type=int, default=5, help="Maximum ranked hits to return (default: 5).")
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="Optional directory for SHA-keyed index cache.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to a local JSON configuration file.",
    )
    return parser


def _run_search(argv: list[str]) -> int:
    parser = _build_search_parser()
    args = parser.parse_args(argv)
    logger = _configure_logger("INFO")

    try:
        config = load_config(Path(args.config) if args.config else None)
    except ConfigError as exc:
        _emit_error(logger, "invalid_config", str(exc))
        return 2

    logger = _configure_logger(config.log_level)
    if args.top_k < 1:
        _emit_error(logger, "invalid_request", "--top-k must be >= 1")
        return 2

    repo_dir = Path(args.repo)
    if not repo_dir.is_dir():
        _emit_error(logger, "repo_not_found", f"Repository directory not found: {repo_dir}")
        return 2

    cache_root = Path(args.cache_dir) if args.cache_dir else Path(config.index_cache_root)
    try:
        index, cache_hit, cache_path = load_or_build_index(
            repo_dir,
            ref=args.ref,
            cache_root=cache_root,
            timeout_seconds=config.timeout_seconds,
        )
    except IngestError as exc:
        _emit_error(logger, "index_error", str(exc))
        return 2

    hits = search_index(index, args.query, top_k=args.top_k)
    result = SearchResult(
        repo_identity=index.repo_identity,
        commit_sha=index.commit_sha,
        query=args.query,
        top_k=args.top_k,
        cache_hit=cache_hit,
        cache_path=str(cache_path),
        indexed_file_count=len(index.indexed_files),
        symbol_count=len(index.symbols),
        parse_errors=index.parse_errors,
        hits=hits,
    )
    logger.info(
        "Search completed (sha=%s, cache_hit=%s, hits=%d)",
        result.commit_sha,
        result.cache_hit,
        len(result.hits),
        extra={"event": "search_completed"},
    )
    sys.stdout.write(result.model_dump_json(indent=2) + "\n")
    return 0


def _build_impact_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="revora impact",
        description="Revora Phase 07: ImpactGraph vector + graph expansion and test selection.",
    )
    parser.add_argument("--repo", required=True, help="Local Git repository path.")
    parser.add_argument("--query", required=True, help="Query text for seeding ImpactGraph.")
    parser.add_argument("--ref", default="HEAD", help="Branch, tag, or full commit SHA (default: HEAD).")
    parser.add_argument("--top-k", type=int, default=3, help="Seed count per retriever (default: 3).")
    parser.add_argument("--max-hops", type=int, default=2, help="Max BFS hops (default: 2).")
    parser.add_argument("--max-nodes", type=int, default=12, help="Max expanded nodes (default: 12).")
    parser.add_argument("--cache-dir", default=None, help="Optional cache directory.")
    parser.add_argument("--config", default=None, help="Optional local config JSON.")
    return parser


def _run_impact(argv: list[str]) -> int:
    parser = _build_impact_parser()
    args = parser.parse_args(argv)
    logger = _configure_logger("INFO")

    try:
        config = load_config(Path(args.config) if args.config else None)
    except ConfigError as exc:
        _emit_error(logger, "invalid_config", str(exc))
        return 2

    logger = _configure_logger(config.log_level)
    repo_dir = Path(args.repo)
    if not repo_dir.is_dir():
        _emit_error(logger, "repo_not_found", f"Repository directory not found: {repo_dir}")
        return 2

    cache_root = Path(args.cache_dir) if args.cache_dir else Path(config.index_cache_root)
    try:
        index, graph, cache_hit = load_or_build_impact_graph(
            repo_dir,
            ref=args.ref,
            cache_root=cache_root,
            timeout_seconds=config.timeout_seconds,
        )
    except IngestError as exc:
        _emit_error(logger, "impact_error", str(exc))
        return 2

    res = query_impact_graph(
        index,
        graph,
        args.query,
        top_k=args.top_k,
        max_hops=args.max_hops,
        max_nodes=args.max_nodes,
    )
    res = res.model_copy(update={"cache_hit": cache_hit})
    logger.info(
        "ImpactGraph query completed (sha=%s, cache_hit=%s, neighbors=%d, tests=%d)",
        res.commit_sha,
        res.cache_hit,
        len(res.neighbors),
        len(res.selected_tests),
        extra={"event": "impact_completed"},
    )
    sys.stdout.write(res.model_dump_json(indent=2) + "\n")
    return 0


def _build_plan_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="revora plan",
        description="Revora Phase 08: generate a validated, grounded issue plan.",
    )
    parser.add_argument("--input", required=True, help="Path to RepairLoopRequest JSON or '-'.")
    parser.add_argument("--cache-dir", default=None, help="Optional index cache directory.")
    parser.add_argument("--config", default=None, help="Optional local config JSON.")
    return parser


def _run_plan(argv: list[str]) -> int:
    parser = _build_plan_parser()
    args = parser.parse_args(argv)
    logger = _configure_logger("INFO")

    try:
        config = load_config(Path(args.config) if args.config else None)
    except ConfigError as exc:
        _emit_error(logger, "invalid_config", str(exc))
        return 2

    logger = _configure_logger(config.log_level)
    try:
        raw_text = _read_raw_input(args.input)
        raw_payload = json.loads(raw_text)
        req = RepairLoopRequest.model_validate(raw_payload)
    except (OSError, json.JSONDecodeError, ValidationError) as exc:
        _emit_error(logger, "invalid_request", str(exc))
        return 2

    plan = build_issue_plan(
        req,
        config,
        cache_dir=Path(args.cache_dir) if args.cache_dir else None,
    )
    validated = IssuePlan.model_validate(plan.model_dump())
    logger.info(
        "Issue planning completed (status=%s, sha=%s)",
        validated.status,
        validated.base_sha,
        extra={"event": f"plan_{validated.status}"},
    )
    sys.stdout.write(validated.model_dump_json(indent=2) + "\n")
    return 0 if validated.status == "ready" else 2


def _build_benchmark_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="revora benchmark",
        description="Revora Phase 15: run fixed tasks across ablation modes.",
    )
    parser.add_argument(
        "--output-dir",
        default=".diffseal-benchmark",
        help="Directory to store benchmark-report.json and per-task evidence.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to a local JSON configuration file.",
    )
    return parser


def _run_benchmark(argv: list[str], *, backend: IsolationBackend | None = None) -> int:
    parser = _build_benchmark_parser()
    args = parser.parse_args(argv)
    logger = _configure_logger("INFO")

    try:
        config = load_config(Path(args.config) if args.config else None)
    except ConfigError as exc:
        _emit_error(logger, "invalid_config", str(exc))
        return 2

    logger = _configure_logger(config.log_level)
    report = run_benchmark(
        DEFAULT_BENCHMARK_TASKS,
        config=config,
        output_dir=Path(args.output_dir),
        backend=backend,
    )
    logger.info(
        "Benchmark completed (%d/%d resolved, rate=%.2f)",
        report.tasks_resolved,
        report.tasks_total,
        report.resolve_rate,
        extra={"event": "benchmark_completed"},
    )
    sys.stdout.write(report.model_dump_json(indent=2) + "\n")
    return 0 if report.tasks_resolved == report.tasks_total else 2


def main(
    argv: Sequence[str] | None = None,
    *,
    model_fn: Callable[[IssueRequest, DiffSealConfig], RepairResponse] = run_fake_model,
    transport: GitTransport | None = None,
    backend: IsolationBackend | None = None,
    provider: RepairProvider | None = None,
) -> int:
    """Run the Revora CLI pipeline and return an exit status code."""
    arg_list = list(argv) if argv is not None else sys.argv[1:]
    if arg_list and arg_list[0] == "ingest":
        return _run_ingest(arg_list[1:], transport=transport)
    if arg_list and arg_list[0] == "baseline":
        return _run_baseline(arg_list[1:], transport=transport, backend=backend)
    if arg_list and arg_list[0] == "apply":
        return _run_apply(arg_list[1:])
    if arg_list and arg_list[0] == "repair":
        return _run_repair(arg_list[1:], provider=provider, backend=backend)
    if arg_list and arg_list[0] == "search":
        return _run_search(arg_list[1:])
    if arg_list and arg_list[0] == "impact":
        return _run_impact(arg_list[1:])
    if arg_list and arg_list[0] == "plan":
        return _run_plan(arg_list[1:])
    if arg_list and arg_list[0] == "benchmark":
        return _run_benchmark(arg_list[1:], backend=backend)

    parser = _build_parser()
    args = parser.parse_args(arg_list)

    logger = _configure_logger("INFO")

    try:
        config = load_config(Path(args.config) if args.config else None)
    except ConfigError as exc:
        _emit_error(logger, "invalid_config", str(exc))
        return 2

    logger = _configure_logger(config.log_level)
    logger.info(
        "Loaded local configuration (provider=%s, model=%s, network_disabled=%s)",
        config.model_provider,
        config.model_name,
        config.network_disabled,
        extra={"event": "config_loaded"},
    )

    try:
        raw_text = _read_raw_input(args.input)
    except OSError as exc:
        _emit_error(logger, "input_read_error", str(exc))
        return 2

    try:
        raw_payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        _emit_error(logger, "malformed_json", f"Invalid JSON input: {exc}")
        return 2

    if not isinstance(raw_payload, dict):
        _emit_error(logger, "invalid_request", "Input JSON root must be an object")
        return 2

    try:
        request = IssueRequest.model_validate(raw_payload)
    except ValidationError as exc:
        _emit_error(logger, "invalid_request", f"Request validation failed: {exc}")
        return 2

    logger.info(
        "Validated issue request %s for %s",
        request.issue_id,
        request.repo_path,
        extra={"event": "request_validated"},
    )

    response = model_fn(request, config)
    validated_response = RepairResponse.model_validate(response.model_dump())

    logger.info(
        "Emitting validated repair response (hash=%s)",
        validated_response.deterministic_hash,
        extra={"event": "response_ready"},
    )
    sys.stdout.write(validated_response.model_dump_json(indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
