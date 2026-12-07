"""Phase 06 repository intelligence tests: AST extraction, BM25 recall, and SHA cache isolation."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess

from revora import cli
from revora.index import load_or_build_index, search_index
from revora.models import SearchResult


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _create_intelligence_repo(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a 2-commit Git repo with all 3 fixtures, nested symbols, secret, and syntax error."""
    repo = tmp_path / "intel_repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@diffseal.local")
    _git(repo, "config", "user.name", "DiffSeal Test")

    src_dir = repo / "src"
    src_dir.mkdir()
    for fixture in ("csv-blank-date", "pagination-boundary", "totals-discount"):
        for py_file in (Path("fixtures") / fixture / "src").glob("*.py"):
            shutil.copy2(py_file, src_dir / py_file.name)

    (src_dir / "nested.py").write_text(
        "from datetime import datetime\n"
        "import csv\n\n"
        "class OrderProcessor:\n"
        "    def apply_discount(self, amount: float) -> float:\n"
        "        return amount * 0.9\n\n"
        "def outer_helper(x: int) -> int:\n"
        "    def inner_step(y: int) -> int:\n"
        "        return y + 1\n"
        "    return inner_step(x)\n\n"
        "def legacy_discount_rate() -> float:\n"
        "    return 0.15\n",
        encoding="utf-8",
    )
    (src_dir / "broken.py").write_text("def broken_syntax(:\n    pass\n", encoding="utf-8")
    (repo / ".env").write_text("SECRET=DIFFSEAL_TEST_SECRET_INDEX_001\n", encoding="utf-8")
    (repo / "secret_config.py").write_text(
        "TOKEN = 'DIFFSEAL_TEST_SECRET_INDEX_002'\n", encoding="utf-8"
    )

    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Commit c1 with fixtures, nested symbols, and broken file")
    c1_sha = _git(repo, "rev-parse", "HEAD")

    # Commit c2: remove legacy_discount_rate and add modern_tax_rate.
    (src_dir / "nested.py").write_text(
        "from datetime import datetime\n"
        "import csv\n\n"
        "class OrderProcessor:\n"
        "    def apply_discount(self, amount: float) -> float:\n"
        "        return amount * 0.9\n\n"
        "def modern_tax_rate() -> float:\n"
        "    return 0.08\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/nested.py")
    _git(repo, "commit", "-m", "Commit c2 removing legacy_discount_rate")
    c2_sha = _git(repo, "rev-parse", "HEAD")

    return repo, c1_sha, c2_sha


def test_index_extraction_handles_nested_symbols_imports_exclusions_and_syntax_errors(
    tmp_path: Path,
):
    repo, c1_sha, _ = _create_intelligence_repo(tmp_path)
    cache_root = tmp_path / "cache"

    index, cache_hit, _ = load_or_build_index(repo, ref=c1_sha, cache_root=cache_root)
    assert cache_hit is False
    assert index.commit_sha == c1_sha

    # Ineligible .env and secret_config.py must be excluded.
    assert ".env" not in index.indexed_files
    assert "secret_config.py" not in index.indexed_files
    assert "src/totals.py" in index.indexed_files
    assert "src/nested.py" in index.indexed_files
    assert "src/broken.py" in index.indexed_files

    # Malformed broken.py is recorded observably without invalidating the rest of the index.
    assert len(index.parse_errors) == 1
    assert index.parse_errors[0].path == "src/broken.py"
    assert "SyntaxError" in index.parse_errors[0].error

    nested_syms = {s.qualified_name: s for s in index.symbols if s.path == "src/nested.py"}
    assert nested_syms["OrderProcessor"].kind == "class"
    assert nested_syms["OrderProcessor.apply_discount"].kind == "method"
    assert nested_syms["outer_helper"].kind == "function"
    assert nested_syms["outer_helper.inner_step"].kind == "function"
    assert nested_syms["OrderProcessor.apply_discount"].span.start_line == 5

    nested_imports = [i for i in index.imports if i.path == "src/nested.py"]
    assert any(i.module == "datetime" and i.names == ["datetime"] for i in nested_imports)
    assert any(i.module == "csv" and i.names == [] for i in nested_imports)


def test_bm25_retrieval_recall_and_deterministic_ordering(tmp_path: Path, capsys):
    repo, c1_sha, _ = _create_intelligence_repo(tmp_path)
    cache_root = tmp_path / "cache"
    cutoff_k = 3

    labeled_queries = [
        ("export_csv blank date strptime", "src/csv_exporter.py", "export_csv"),
        ("paginate page_size slice", "src/paginator.py", "paginate"),
        ("calculate_total discount_pct subtotal", "src/totals.py", "calculate_total"),
        ("OrderProcessor apply_discount", "src/nested.py", "OrderProcessor.apply_discount"),
        ("outer_helper inner_step", "src/nested.py", "outer_helper.inner_step"),
        ("legacy_discount_rate", "src/nested.py", "legacy_discount_rate"),
    ]

    hits_count = 0
    for query, expected_path, expected_symbol in labeled_queries:
        exit_code = cli.main(
            [
                "search",
                "--repo",
                str(repo),
                "--ref",
                c1_sha,
                "--query",
                query,
                "--top-k",
                str(cutoff_k),
                "--cache-dir",
                str(cache_root),
            ]
        )
        captured = capsys.readouterr()
        assert exit_code == 0
        res = SearchResult.model_validate_json(captured.out)
        matched = any(
            h.path == expected_path and h.qualified_name == expected_symbol for h in res.hits
        )
        if matched:
            hits_count += 1

    recall_at_3 = hits_count / len(labeled_queries)
    assert recall_at_3 >= 0.80
    assert recall_at_3 == 1.0

    # Verify deterministic ordering and empty/unmatched query behavior.
    index, _, _ = load_or_build_index(repo, ref=c1_sha, cache_root=cache_root)
    run_a = search_index(index, "calculate_total discount_pct", top_k=3)
    run_b = search_index(index, "calculate_total discount_pct", top_k=3)
    assert run_a == run_b
    assert search_index(index, "   ", top_k=3) == []
    assert search_index(index, "zzzz_nonexistent_symbol_xyz", top_k=3) == []


def test_revision_and_cache_isolation_across_commits(tmp_path: Path):
    repo, c1_sha, c2_sha = _create_intelligence_repo(tmp_path)
    cache_root = tmp_path / "cache"
    assert c1_sha != c2_sha

    # 1. First load on c1 -> cache miss, builds cache file.
    idx_c1_first, hit1, cache_c1 = load_or_build_index(repo, ref=c1_sha, cache_root=cache_root)
    assert hit1 is False
    assert cache_c1.is_file()

    # 2. Second load on c1 -> cache hit.
    idx_c1_second, hit2, cache_c1_again = load_or_build_index(repo, ref=c1_sha, cache_root=cache_root)
    assert hit2 is True
    assert cache_c1_again == cache_c1
    assert idx_c1_second == idx_c1_first

    # 3. Load c2 -> separate cache miss & separate cache file; legacy_discount_rate absent.
    idx_c2, hit_c2, cache_c2 = load_or_build_index(repo, ref=c2_sha, cache_root=cache_root)
    assert hit_c2 is False
    assert cache_c2 != cache_c1
    assert cache_c2.is_file()
    assert any(h.qualified_name == "modern_tax_rate" for h in search_index(idx_c2, "modern_tax_rate"))
    assert not any(
        h.qualified_name == "legacy_discount_rate"
        for h in search_index(idx_c2, "legacy_discount_rate")
    )

    # 4. Reopen c1 after c2 -> cache hit, still returns c1's legacy_discount_rate.
    idx_c1_reopen, hit_reopen, _ = load_or_build_index(repo, ref=c1_sha, cache_root=cache_root)
    assert hit_reopen is True
    assert any(
        h.qualified_name == "legacy_discount_rate"
        for h in search_index(idx_c1_reopen, "legacy_discount_rate")
    )

    # 5. Corrupt c1 cache file -> automatically rebuilt.
    cache_c1.write_text("{corrupt json", encoding="utf-8")
    idx_c1_rebuilt, hit_corrupt, _ = load_or_build_index(repo, ref=c1_sha, cache_root=cache_root)
    assert hit_corrupt is False
    assert idx_c1_rebuilt.commit_sha == c1_sha
