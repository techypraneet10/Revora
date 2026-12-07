"""Phase 07 ImpactGraph tests: vector seeds, typed edges, expansion caps, test selection, recall."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

from revora import cli
from revora.impact import ImpactResult, load_or_build_impact_graph
from revora.index import search_index


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _create_impact_fixture_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "impact_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")

    src_dir = repo / "src"
    tests_dir = repo / "tests"
    src_dir.mkdir()
    tests_dir.mkdir()

    for fixture in ("csv-blank-date", "pagination-boundary", "totals-discount"):
        for py_file in (Path("fixtures") / fixture / "src").glob("*.py"):
            shutil.copy2(py_file, src_dir / py_file.name)
        for test_file in (Path("fixtures") / fixture / "tests").glob("test_*.py"):
            shutil.copy2(test_file, tests_dir / test_file.name)

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Commit all 3 fixtures for ImpactGraph")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_impact_graph_edges_expansion_caps_and_test_selection(tmp_path: Path, capsys):
    repo, sha = _create_impact_fixture_repo(tmp_path)
    cache_root = tmp_path / "cache"

    # Run via normal CLI entry point
    exit_code = cli.main(
        [
            "impact",
            "--repo",
            str(repo),
            "--ref",
            sha,
            "--query",
            "calculate_total discount_pct",
            "--top-k",
            "3",
            "--max-hops",
            "2",
            "--max-nodes",
            "8",
            "--cache-dir",
            str(cache_root),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0

    res = ImpactResult.model_validate_json(captured.out)
    assert res.commit_sha == sha
    assert res.cache_hit is False
    assert len(res.vector_seeds) > 0
    assert len(res.neighbors) <= 8
    assert len({n.node_id for n in res.neighbors}) == len(res.neighbors)
    assert any(t.name == "test_calculate_total_applies_discount_once" for t in res.selected_tests)
    assert all(t.provenance for t in res.selected_tests)

    # Second run hits cache
    exit_code_2 = cli.main(
        [
            "impact",
            "--repo",
            str(repo),
            "--ref",
            sha,
            "--query",
            "calculate_total discount_pct",
            "--cache-dir",
            str(cache_root),
        ]
    )
    captured_2 = capsys.readouterr()
    assert exit_code_2 == 0
    res_2 = ImpactResult.model_validate_json(captured_2.out)
    assert res_2.cache_hit is True

    # Verify typed edges exist in graph
    index, graph, _ = load_or_build_impact_graph(repo, ref=sha, cache_root=cache_root)
    edge_types = {e.edge_type for e in graph.edges}
    assert {"CONTAINS", "IMPORTS", "CALLS", "TESTS"}.issubset(edge_types)


def test_bm25_vs_impact_graph_recall_comparison(tmp_path: Path, capsys):
    repo, sha = _create_impact_fixture_repo(tmp_path)
    cache_root = tmp_path / "cache"
    index, _, _ = load_or_build_impact_graph(repo, ref=sha, cache_root=cache_root)

    # Queries targeting both source symbols and their corresponding tests (cutoff k=3 for BM25).
    queries = [
        ("blank date csv export", "src/csv_exporter.py", "tests/test_export.py"),
        ("paginate boundary slice", "src/paginator.py", "tests/test_pagination.py"),
        ("double discount order total", "src/totals.py", "tests/test_totals.py"),
    ]

    bm25_src_hits = 0
    bm25_test_hits = 0
    impact_src_hits = 0
    impact_test_hits = 0

    for query, expected_src, expected_test in queries:
        bm25_res = search_index(index, query, top_k=3)
        bm25_paths = {h.path for h in bm25_res}
        if expected_src in bm25_paths:
            bm25_src_hits += 1
        if expected_test in bm25_paths:
            bm25_test_hits += 1

        cli.main(
            [
                "impact",
                "--repo",
                str(repo),
                "--ref",
                sha,
                "--query",
                query,
                "--top-k",
                "3",
                "--max-hops",
                "2",
                "--max-nodes",
                "12",
                "--cache-dir",
                str(cache_root),
            ]
        )
        imp_res = ImpactResult.model_validate_json(capsys.readouterr().out)
        imp_paths = {n.path for n in imp_res.neighbors}
        if expected_src in imp_paths:
            impact_src_hits += 1
        if expected_test in imp_paths or any(t.path == expected_test for t in imp_res.selected_tests):
            impact_test_hits += 1

    # ImpactGraph matches BM25 on source files and strictly improves/matches test discovery via TESTS edges
    assert bm25_src_hits == 3
    assert impact_src_hits == 3
    assert impact_test_hits >= bm25_test_hits
    assert impact_test_hits == 3
