"""Phase 06 repository intelligence: AST indexing, SHA-keyed cache, and BM25 search."""

from __future__ import annotations

import ast
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re

from pydantic import ValidationError

from revora.ingest import (
    _list_tree_entries,
    _read_blob,
    _resolve_commit_sha,
    contains_secret_content,
    is_binary_content,
    is_secret_path,
    validate_repo_path,
)
from revora.models import (
    IndexedImport,
    IndexedSymbol,
    IndexParseError,
    RepoIndex,
    SearchHit,
    SourceSpan,
    SymbolKind,
)

INDEX_SCHEMA_VERSION = "1"
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_CAMEL_RE = re.compile(r"([a-z0-9])([A-Z])")


def tokenize_text(text: str) -> list[str]:
    """Tokenize code/query text into lowercase identifier subtokens and full identifiers."""
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(text):
        lowered = raw.lower()
        tokens.append(lowered)
        camel_split = _CAMEL_RE.sub(r"\1 \2", raw).lower()
        for part in camel_split.replace("_", " ").split():
            if part and part != lowered:
                tokens.append(part)
    return tokens


def _slice_source(lines: list[str], start_line: int, end_line: int) -> str:
    lo = max(0, start_line - 1)
    hi = min(len(lines), end_line)
    return "\n".join(lines[lo:hi])


def extract_python_units(
    path: str, source: str
) -> tuple[list[IndexedSymbol], list[IndexedImport], IndexParseError | None]:
    """Extract AST symbols, imports, and 1-indexed source spans from Python source."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        detail = f"SyntaxError: {exc.msg}"
        if exc.lineno is not None:
            detail += f" (line {exc.lineno})"
        return [], [], IndexParseError(path=path, error=detail)

    lines = source.splitlines()
    total_lines = max(1, len(lines))
    symbols: list[IndexedSymbol] = [
        IndexedSymbol(
            path=path,
            name=Path(path).stem,
            qualified_name=Path(path).stem,
            kind="module",
            span=SourceSpan(start_line=1, end_line=total_lines),
            source_text=source,
        )
    ]
    imports: list[IndexedImport] = []

    def _visit(node: ast.AST, scope: list[str], parent_is_class: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                qname = ".".join([*scope, child.name])
                start = child.lineno
                end = child.end_lineno or child.lineno
                symbols.append(
                    IndexedSymbol(
                        path=path,
                        name=child.name,
                        qualified_name=qname,
                        kind="class",
                        span=SourceSpan(start_line=start, end_line=end),
                        source_text=_slice_source(lines, start, end),
                    )
                )
                _visit(child, [*scope, child.name], True)
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qname = ".".join([*scope, child.name])
                start = child.lineno
                end = child.end_lineno or child.lineno
                if isinstance(child, ast.AsyncFunctionDef):
                    kind: SymbolKind = "async_method" if parent_is_class else "async_function"
                else:
                    kind = "method" if parent_is_class else "function"
                symbols.append(
                    IndexedSymbol(
                        path=path,
                        name=child.name,
                        qualified_name=qname,
                        kind=kind,
                        span=SourceSpan(start_line=start, end_line=end),
                        source_text=_slice_source(lines, start, end),
                    )
                )
                _visit(child, [*scope, child.name], False)
            elif isinstance(child, ast.Import):
                start = child.lineno
                end = child.end_lineno or child.lineno
                for alias in child.names:
                    imports.append(
                        IndexedImport(
                            path=path,
                            module=alias.name,
                            names=[],
                            alias=alias.asname,
                            level=0,
                            span=SourceSpan(start_line=start, end_line=end),
                        )
                    )
            elif isinstance(child, ast.ImportFrom):
                start = child.lineno
                end = child.end_lineno or child.lineno
                imports.append(
                    IndexedImport(
                        path=path,
                        module=child.module or "",
                        names=[alias.name for alias in child.names],
                        alias=child.names[0].asname if len(child.names) == 1 else None,
                        level=child.level,
                        span=SourceSpan(start_line=start, end_line=end),
                    )
                )

    _visit(tree, [], False)
    return symbols, imports, None


def build_repo_index(
    repo_dir: Path,
    commit_sha: str,
    repo_identity: str,
    *,
    timeout_seconds: int = 30,
) -> RepoIndex:
    """Build a RepoIndex from eligible committed Python files at commit_sha."""
    indexed_files: list[str] = []
    all_symbols: list[IndexedSymbol] = []
    all_imports: list[IndexedImport] = []
    parse_errors: list[IndexParseError] = []

    entries = _list_tree_entries(repo_dir, commit_sha, timeout_seconds)
    entries.sort(key=lambda item: item[3])

    for mode, obj_type, obj_sha, raw_path in entries:
        if obj_type != "blob" or mode in ("120000", "160000"):
            continue
        safe_path = validate_repo_path(raw_path)
        if safe_path is None or not safe_path.endswith(".py") or is_secret_path(safe_path):
            continue
        raw_bytes = _read_blob(repo_dir, obj_sha, timeout_seconds)
        if is_binary_content(safe_path, raw_bytes):
            continue
        source = raw_bytes.decode("utf-8")
        if contains_secret_content(source):
            continue

        indexed_files.append(safe_path)
        symbols, imports, parse_err = extract_python_units(safe_path, source)
        all_symbols.extend(symbols)
        all_imports.extend(imports)
        if parse_err is not None:
            parse_errors.append(parse_err)

    return RepoIndex(
        schema_version=INDEX_SCHEMA_VERSION,
        repo_identity=repo_identity,
        commit_sha=commit_sha,
        indexed_files=indexed_files,
        symbols=all_symbols,
        imports=all_imports,
        parse_errors=parse_errors,
    )


def _cache_file_for(cache_root: Path, repo_identity: str, commit_sha: str) -> Path:
    repo_hash = hashlib.sha256(repo_identity.encode("utf-8")).hexdigest()[:16]
    return cache_root / repo_hash / f"{commit_sha}-v{INDEX_SCHEMA_VERSION}.json"


def load_or_build_index(
    repo_dir: Path,
    *,
    ref: str = "HEAD",
    repo_identity: str | None = None,
    cache_root: Path,
    timeout_seconds: int = 30,
) -> tuple[RepoIndex, bool, Path]:
    """Load a SHA-keyed cached index if valid, otherwise build and persist it."""
    resolved_dir = repo_dir.resolve()
    identity = repo_identity or str(resolved_dir)
    commit_sha = _resolve_commit_sha(resolved_dir, ref, timeout_seconds)
    cache_path = _cache_file_for(cache_root.resolve(), identity, commit_sha)

    if cache_path.is_file():
        try:
            loaded = RepoIndex.model_validate_json(cache_path.read_text(encoding="utf-8"))
            if (
                loaded.schema_version == INDEX_SCHEMA_VERSION
                and loaded.repo_identity == identity
                and loaded.commit_sha == commit_sha
            ):
                return loaded, True, cache_path
        except (OSError, ValidationError, json.JSONDecodeError):
            pass

    index = build_repo_index(
        resolved_dir,
        commit_sha,
        identity,
        timeout_seconds=timeout_seconds,
    )
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(index.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return index, False, cache_path


def search_index(
    index: RepoIndex,
    query: str,
    *,
    top_k: int = 5,
) -> list[SearchHit]:
    """Rank indexed Python symbol units with Okapi BM25 and deterministic tie-breaking."""
    query_tokens = tokenize_text(query)
    if not query_tokens or not index.symbols or top_k < 1:
        return []

    docs_tokens: list[list[str]] = []
    for sym in index.symbols:
        doc_text = f"{sym.path} {sym.qualified_name} {sym.source_text}"
        docs_tokens.append(tokenize_text(doc_text))

    num_docs = len(docs_tokens)
    avgdl = sum(len(dt) for dt in docs_tokens) / num_docs if num_docs else 1.0
    if avgdl == 0:
        avgdl = 1.0

    df: Counter[str] = Counter()
    for dt in docs_tokens:
        for term in set(dt):
            df[term] += 1

    k1 = 1.5
    b = 0.75
    scored: list[tuple[float, IndexedSymbol]] = []
    unique_query = list(dict.fromkeys(query_tokens))

    for sym, dt in zip(index.symbols, docs_tokens, strict=True):
        if not dt:
            continue
        tf = Counter(dt)
        doc_len = len(dt)
        score = 0.0
        for term in unique_query:
            freq = tf.get(term, 0)
            if freq == 0:
                continue
            term_df = df[term]
            idf = math.log((num_docs - term_df + 0.5) / (term_df + 0.5) + 1.0)
            denom = freq + k1 * (1.0 - b + b * (doc_len / avgdl))
            score += idf * ((freq * (k1 + 1.0)) / denom)
        if score > 0.0:
            scored.append((score, sym))

    scored.sort(
        key=lambda item: (
            -round(item[0], 12),
            item[1].path,
            item[1].span.start_line,
            item[1].qualified_name,
        )
    )

    hits: list[SearchHit] = []
    for rank, (score, sym) in enumerate(scored[:top_k], start=1):
        hits.append(
            SearchHit(
                rank=rank,
                score=round(score, 6),
                path=sym.path,
                qualified_name=sym.qualified_name,
                kind=sym.kind,
                span=sym.span,
            )
        )
    return hits
