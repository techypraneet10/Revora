"""Phase 07 ImpactGraph: deterministic vector retrieval, typed graph edges, and test selection."""

from __future__ import annotations

import ast
from collections import Counter, deque
import hashlib
import json
import math
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from revora.index import load_or_build_index, search_index, tokenize_text
from revora.ingest import _read_blob, _list_tree_entries, _resolve_commit_sha
from revora.models import IndexedSymbol, RepoIndex, SourceSpan

EdgeType = Literal["CONTAINS", "IMPORTS", "CALLS", "TESTS"]
IMPACT_SCHEMA_VERSION = "1"


class GraphEdge(BaseModel):
    """Typed directed edge between two symbol/file nodes."""

    model_config = ConfigDict(strict=True, extra="forbid")

    source_id: str
    target_id: str
    edge_type: EdgeType


class VectorHit(BaseModel):
    """Deterministic vector-similarity seed hit."""

    model_config = ConfigDict(strict=True, extra="forbid")

    node_id: str
    score: float
    path: str
    qualified_name: str
    span: SourceSpan


class ImpactNeighbor(BaseModel):
    """Deduplicated graph-expanded neighbor with provenance."""

    model_config = ConfigDict(strict=True, extra="forbid")

    node_id: str
    path: str
    qualified_name: str
    hop: int = Field(..., ge=0)
    provenance: str


class SelectedTest(BaseModel):
    """Selected test with graph provenance."""

    model_config = ConfigDict(strict=True, extra="forbid")

    path: str
    name: str
    provenance: str


class ImpactGraphData(BaseModel):
    """Revision-pinned ImpactGraph and vector index."""

    model_config = ConfigDict(strict=True, extra="forbid")

    schema_version: str = IMPACT_SCHEMA_VERSION
    repo_identity: str
    commit_sha: str
    nodes: dict[str, IndexedSymbol]
    edges: list[GraphEdge]
    vectors: dict[str, dict[str, float]]


class ImpactResult(BaseModel):
    """CLI/API output contract for Phase 07 ImpactGraph retrieval."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["ok"] = "ok"
    repo_identity: str
    commit_sha: str
    query: str
    cache_hit: bool
    vector_seeds: list[VectorHit]
    neighbors: list[ImpactNeighbor]
    selected_tests: list[SelectedTest]
    edges_count: int


def _node_id(sym: IndexedSymbol) -> str:
    return f"{sym.path}::{sym.qualified_name}"


def _build_sparse_tfidf_vector(tokens: list[str], idf: dict[str, float]) -> dict[str, float]:
    if not tokens:
        return {}
    counts = Counter(tokens)
    vec: dict[str, float] = {}
    norm_sq = 0.0
    for term, tf in counts.items():
        w = (1.0 + math.log(tf)) * idf.get(term, 1.0)
        vec[term] = w
        norm_sq += w * w
    norm = math.sqrt(norm_sq) or 1.0
    return {k: v / norm for k, v in vec.items()}


def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    return sum(v * b.get(k, 0.0) for k, v in a.items())


def _extract_calls(source_text: str) -> set[str]:
    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return set()
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                names.add(node.func.attr)
    return names


def build_impact_graph(index: RepoIndex) -> ImpactGraphData:
    """Construct typed graph edges and normalized TF-IDF vectors from RepoIndex."""
    nodes: dict[str, IndexedSymbol] = {}
    by_short_name: dict[str, list[str]] = {}
    module_nodes_by_stem: dict[str, list[str]] = {}

    for sym in index.symbols:
        nid = _node_id(sym)
        nodes[nid] = sym
        by_short_name.setdefault(sym.name, []).append(nid)
        if sym.kind == "module":
            stem = Path(sym.path).stem
            module_nodes_by_stem.setdefault(stem, []).append(nid)

    edges: list[GraphEdge] = []
    seen_edges: set[tuple[str, str, EdgeType]] = set()

    def _add_edge(src: str, dst: str, etype: EdgeType) -> None:
        if src == dst:
            return
        key = (src, dst, etype)
        if key not in seen_edges:
            seen_edges.add(key)
            edges.append(GraphEdge(source_id=src, target_id=dst, edge_type=etype))

    # CONTAINS edges (module -> top-level, parent -> nested)
    for sym in index.symbols:
        nid = _node_id(sym)
        if sym.kind != "module":
            mod_id = f"{sym.path}::{Path(sym.path).stem}"
            if mod_id in nodes:
                _add_edge(mod_id, nid, "CONTAINS")
        if "." in sym.qualified_name:
            parent_q = sym.qualified_name.rsplit(".", 1)[0]
            parent_id = f"{sym.path}::{parent_q}"
            if parent_id in nodes:
                _add_edge(parent_id, nid, "CONTAINS")

    # IMPORTS and TESTS edges
    for imp in index.imports:
        src_mod = f"{imp.path}::{Path(imp.path).stem}"
        is_test_file = Path(imp.path).name.startswith("test_") or "/tests/" in f"/{imp.path}"
        target_stem = imp.module.split(".")[-1] if imp.module else ""
        for target_mod_id in module_nodes_by_stem.get(target_stem, []):
            _add_edge(src_mod, target_mod_id, "IMPORTS")
            if is_test_file:
                _add_edge(src_mod, target_mod_id, "TESTS")
        for imported_name in imp.names:
            for target_sym_id in by_short_name.get(imported_name, []):
                _add_edge(src_mod, target_sym_id, "IMPORTS")
                if is_test_file:
                    _add_edge(src_mod, target_sym_id, "TESTS")

    # CALLS edges (and test function -> target TESTS edges)
    for sym in index.symbols:
        if sym.kind == "module":
            continue
        src_id = _node_id(sym)
        is_test_fn = sym.name.startswith("test_")
        for called in _extract_calls(sym.source_text):
            for target_id in by_short_name.get(called, []):
                _add_edge(src_id, target_id, "CALLS")
                if is_test_fn and not nodes[target_id].name.startswith("test_"):
                    _add_edge(src_id, target_id, "TESTS")

    # Vector index
    doc_tokens = {nid: tokenize_text(f"{s.path} {s.qualified_name} {s.source_text}") for nid, s in nodes.items()}
    n_docs = max(1, len(doc_tokens))
    df: Counter[str] = Counter()
    for toks in doc_tokens.values():
        for t in set(toks):
            df[t] += 1
    idf = {t: math.log((n_docs + 1.0) / (count + 0.5)) + 1.0 for t, count in df.items()}
    vectors = {nid: _build_sparse_tfidf_vector(toks, idf) for nid, toks in doc_tokens.items()}

    return ImpactGraphData(
        repo_identity=index.repo_identity,
        commit_sha=index.commit_sha,
        nodes=nodes,
        edges=edges,
        vectors=vectors,
    )


def load_or_build_impact_graph(
    repo_dir: Path,
    *,
    ref: str = "HEAD",
    cache_root: Path,
    timeout_seconds: int = 30,
) -> tuple[RepoIndex, ImpactGraphData, bool]:
    """Load or build both RepoIndex and ImpactGraphData bound to commit_sha."""
    index, _, _ = load_or_build_index(
        repo_dir, ref=ref, cache_root=cache_root, timeout_seconds=timeout_seconds
    )
    repo_hash = hashlib.sha256(index.repo_identity.encode("utf-8")).hexdigest()[:16]
    graph_cache = cache_root.resolve() / repo_hash / f"{index.commit_sha}-impact-v{IMPACT_SCHEMA_VERSION}.json"

    if graph_cache.is_file():
        try:
            loaded = ImpactGraphData.model_validate_json(graph_cache.read_text(encoding="utf-8"))
            if (
                loaded.schema_version == IMPACT_SCHEMA_VERSION
                and loaded.repo_identity == index.repo_identity
                and loaded.commit_sha == index.commit_sha
            ):
                return index, loaded, True
        except (OSError, ValidationError, json.JSONDecodeError):
            pass

    graph = build_impact_graph(index)
    graph_cache.parent.mkdir(parents=True, exist_ok=True)
    graph_cache.write_text(graph.model_dump_json(indent=2) + "\n", encoding="utf-8")
    return index, graph, False


def query_impact_graph(
    index: RepoIndex,
    graph: ImpactGraphData,
    query: str,
    *,
    top_k: int = 3,
    max_hops: int = 2,
    max_nodes: int = 12,
) -> ImpactResult:
    """Run vector + BM25 seeding, capped deduplicated BFS expansion, and test selection."""
    q_tokens = tokenize_text(query)
    if not q_tokens:
        return ImpactResult(
            repo_identity=index.repo_identity,
            commit_sha=index.commit_sha,
            query=query,
            cache_hit=False,
            vector_seeds=[],
            neighbors=[],
            selected_tests=[],
            edges_count=len(graph.edges),
        )

    # Compute query vector using uniform IDF weighting over query tokens.
    q_vec = _build_sparse_tfidf_vector(q_tokens, {})
    scored_vecs: list[tuple[float, str]] = []
    for nid, vec in graph.vectors.items():
        sim = _cosine(q_vec, vec)
        if sim > 0.0:
            scored_vecs.append((sim, nid))
    scored_vecs.sort(key=lambda x: (-round(x[0], 12), x[1]))

    vector_seeds = [
        VectorHit(
            node_id=nid,
            score=round(score, 6),
            path=graph.nodes[nid].path,
            qualified_name=graph.nodes[nid].qualified_name,
            span=graph.nodes[nid].span,
        )
        for score, nid in scored_vecs[:top_k]
    ]

    # Combine vector seeds and BM25 seeds for expansion.
    bm25_hits = search_index(index, query, top_k=top_k)
    seed_ids: list[tuple[str, str]] = []
    for vh in vector_seeds:
        seed_ids.append((vh.node_id, f"vector_seed(score={vh.score})"))
    for bh in bm25_hits:
        nid = f"{bh.path}::{bh.qualified_name}"
        if nid in graph.nodes:
            seed_ids.append((nid, f"bm25_seed(rank={bh.rank})"))

    adj: dict[str, list[tuple[str, EdgeType, str]]] = {}
    for e in graph.edges:
        adj.setdefault(e.source_id, []).append((e.target_id, e.edge_type, "out"))
        adj.setdefault(e.target_id, []).append((e.source_id, e.edge_type, "in"))

    visited: dict[str, ImpactNeighbor] = {}
    queue: deque[tuple[str, int, str]] = deque()
    for nid, prov in seed_ids:
        if nid not in visited and len(visited) < max_nodes:
            sym = graph.nodes[nid]
            neighbor = ImpactNeighbor(
                node_id=nid,
                path=sym.path,
                qualified_name=sym.qualified_name,
                hop=0,
                provenance=prov,
            )
            visited[nid] = neighbor
            queue.append((nid, 0, prov))

    while queue and len(visited) < max_nodes:
        curr_id, hop, curr_prov = queue.popleft()
        if hop >= max_hops:
            continue
        for nbr_id, etype, direction in sorted(adj.get(curr_id, [])):
            if nbr_id in visited:
                continue
            if len(visited) >= max_nodes:
                break
            sym = graph.nodes[nbr_id]
            prov = f"{curr_prov} -> {etype}({direction}) -> {sym.qualified_name}"
            visited[nbr_id] = ImpactNeighbor(
                node_id=nbr_id,
                path=sym.path,
                qualified_name=sym.qualified_name,
                hop=hop + 1,
                provenance=prov,
            )
            queue.append((nbr_id, hop + 1, prov))

    neighbors = list(visited.values())
    selected_tests: list[SelectedTest] = []
    seen_tests: set[tuple[str, str]] = set()
    for nbr in neighbors:
        sym = graph.nodes[nbr.node_id]
        is_test_fn = sym.name.startswith("test_") and sym.kind in ("function", "async_function")
        if is_test_fn:
            key = (sym.path, sym.qualified_name)
            if key not in seen_tests:
                seen_tests.add(key)
                selected_tests.append(
                    SelectedTest(path=sym.path, name=sym.qualified_name, provenance=nbr.provenance)
                )

    return ImpactResult(
        repo_identity=index.repo_identity,
        commit_sha=index.commit_sha,
        query=query,
        cache_hit=False,
        vector_seeds=vector_seeds,
        neighbors=neighbors,
        selected_tests=selected_tests,
        edges_count=len(graph.edges),
    )
