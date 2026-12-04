"""The graph tools the agent and the MCP server share.

Each tool is a plain function over a `ToolContext` (a store plus one snapshot) and a
`ToolSpec` with a JSON schema. Both front ends (the agent loop and the MCP server) take
their tool list from `ToolSet`, so they always see the same names, descriptions and
schemas.

Every result is a JSON-serialisable dict that:
- stays under `MAX_RESULT_CHARS` (a long list is cut and `truncated` says so),
- carries a `citation` (`repo@sha:path:line`) for every symbol it names,
- reports a problem as `{"error": ...}` instead of raising, so the model can recover.

`run_tests` is deliberately absent: CodeAtlas never runs code from an indexed repository.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import networkx as nx

from codeatlas.agent.snapshot_files import snapshot_bytes
from codeatlas.config import Config
from codeatlas.indexer.discover import is_secret_path
from codeatlas.llm import ToolSpec
from codeatlas.models import Edge, EdgeKind, FileRecord, Node, NodeKind, RawCall, Snapshot
from codeatlas.store import GraphStore
from codeatlas.store import graph as graph_algos

MAX_RESULT_CHARS = 4000
MAX_SOURCE_LINES = 60
DEFAULT_LIMIT = 10
MAX_DEPTH = 3
MAX_CALL_SITES = 5  # shown per caller
TESTS_WITH_EVIDENCE = 2  # the rest are listed without, so more of them fit
# Test files `impact` lists beside what a change reaches. Its rows used to carry every
# piece of evidence and the signature, so 4,000 characters held four or five of them and
# the tests never fitted: asked what would break if build_silver changed, the answer
# named one test file of the 20 that call it (Dec 4).
IMPACT_TEST_FILES = 15
MAX_CODE_CHARS = 140
SECTION_TEXT_CHARS = 800  # of a documentation section, per search hit
_NOT_SYMBOLS = frozenset({NodeKind.MODULE, NodeKind.PACKAGE, NodeKind.EXTERNAL})
# What models call our kinds. On Nov 25 both Groq models asked for kind "file"; the
# schema refused the word, Groq answered 400, and the question failed at its first step.
_KIND_WORDS = {"file": NodeKind.MODULE, "method": NodeKind.FUNCTION,
               "struct": NodeKind.CLASS, "doc": NodeKind.SECTION}
_KIND_NAMES = [*(str(k) for k in NodeKind), *_KIND_WORDS]


@dataclass(slots=True)
class ToolContext:
    """What every tool needs: the store, one snapshot, and where cloned sources live."""

    store: GraphStore
    snapshot_id: str
    config: Config = field(default_factory=Config)
    _graphs: dict[tuple[str, ...], nx.MultiDiGraph] = field(default_factory=dict)
    _files: dict[str, FileRecord] = field(default_factory=dict)
    _calls: dict[str, list[RawCall]] = field(default_factory=dict)
    _sources: dict[str, list[str] | None] = field(default_factory=dict)

    @property
    def snapshot(self) -> Snapshot:
        snapshot = self.store.get_snapshot(self.snapshot_id)
        if snapshot is None:
            raise KeyError(f"no snapshot {self.snapshot_id!r} in the store")
        return snapshot

    def file_record(self, path: str) -> FileRecord | None:
        """What the index knows of one file; the list is read once per context."""
        if not self._files:
            self._files.update({f.path: f for f in self.store.files(self.snapshot_id)})
        return self._files.get(path)

    def calls_by(self, key: str) -> list[RawCall]:
        """The calls written in one symbol; all are read once per context."""
        if not self._calls:
            for call, _ in self.store.raw_calls(self.snapshot_id):
                self._calls.setdefault(call.caller_key, []).append(call)
        return self._calls.get(key, [])

    def source_lines(self, path: str) -> list[str] | None:
        """A file's lines as indexed, or None when they cannot be read."""
        if path not in self._sources:
            record = self.file_record(path)
            data = record and snapshot_bytes(self.repo_root(), self.snapshot.commit_sha, path,
                                             record.sha256)
            self._sources[path] = (data.decode("utf-8", errors="replace").splitlines()
                                   if data else None)
        return self._sources[path]

    def graph(self, kinds: Iterable[EdgeKind]) -> nx.MultiDiGraph:
        """The NetworkX view for some edge kinds, built once per context."""
        wanted = sorted(str(k) for k in kinds)
        cache_key = tuple(wanted)
        if cache_key not in self._graphs:
            self._graphs[cache_key] = self.store.graph(
                self.snapshot_id, [EdgeKind(k) for k in wanted]
            )
        return self._graphs[cache_key]

    def citation(self, path: str, line: int) -> str:
        return f"{self.snapshot_id}:{path}:{line}"

    def repo_root(self) -> Path | None:
        """Folder of the indexed checkout: the local source, or the clone of a URL."""
        source = self.snapshot.source
        local = Path(source)
        if local.is_dir():
            return local
        from codeatlas.indexer.intake import IntakeError, looks_like_url, parse_repo_url

        if looks_like_url(source):
            try:
                clone = self.config.repos_dir / parse_repo_url(source).dirname
            except IntakeError:
                return None
            return clone if clone.is_dir() else None
        return None


# Result helpers


def _symbol(ctx: ToolContext, node: Node, **extra: object) -> dict[str, Any]:
    """The short description of a node every tool uses, with its citation."""
    out: dict[str, Any] = {
        "key": node.key,
        "kind": str(node.kind),
        "name": node.name,
        "path": node.path,
        "line": node.span.start_line,
        "citation": ctx.citation(node.path, node.span.start_line),
    }
    if node.signature:
        out["signature"] = node.signature
    out.update(extra)
    return out


def _fit(result: dict[str, Any], list_key: str) -> dict[str, Any]:
    """Drop items from the end of `result[list_key]` until the JSON fits the budget.

    Says so with `truncated` and `omitted`, because a silently short list would let the
    model claim "these are all the callers".
    """
    items: list[Any] = list(result.get(list_key, []))
    result["truncated"] = result.get("truncated", False)
    omitted = 0
    while items and len(json.dumps({**result, list_key: items})) > MAX_RESULT_CHARS:
        items.pop()
        omitted += 1
    result[list_key] = items
    if omitted:
        result["truncated"] = True
        result["omitted"] = result.get("omitted", 0) + omitted
    return result


def _error(message: str, **extra: object) -> dict[str, Any]:
    return {"error": message, **extra}


def _resolve(ctx: ToolContext, key: str) -> Node | dict[str, Any]:
    """Find a node by key; accept a bare qualname (`UserRepo.save`) when it is unique."""
    found = ctx.store.nodes_by_key(key, ctx.snapshot_id)
    if found:
        return found[0]
    if "::" not in key and key:
        matches = [
            n
            for n in ctx.store.nodes_by_name(ctx.snapshot_id, key.rsplit(".", 1)[-1])
            if n.qualname == key and n.kind not in _NOT_SYMBOLS
        ]
        if len(matches) == 1:
            return matches[0]
        if matches:
            return _error(
                f"{key!r} is ambiguous; use one of these keys",
                candidates=[n.key for n in matches[:10]],
            )
    return _error(f"no symbol with key {key!r}; use search_symbols to find the key")


def _clamp_depth(depth: object, default: int = 1) -> int:
    value = depth if isinstance(depth, int) and not isinstance(depth, bool) else default
    return max(1, min(value, MAX_DEPTH))


def _clamp_limit(limit: object, default: int = DEFAULT_LIMIT) -> int:
    value = limit if isinstance(limit, int) and not isinstance(limit, bool) else default
    return max(1, min(value, 50))


# The tools


def search_symbols(
    ctx: ToolContext, name: str, kind: str | None = None, limit: int = DEFAULT_LIMIT
) -> dict[str, Any]:
    """Symbols whose name matches `name`: exact first, then prefix, then substring.

    A dotted name also matches the end of the symbol's module path plus its qualname, so
    `contracts.validate` finds `validate` in `src/pipeline/contracts.py`. Models write
    names that way; on Nov 19 the search found nothing and the model searched again.
    """
    wanted = name.strip().lower()
    if not wanted:
        return _error("name must not be empty")
    kinds = None
    if kind:
        wanted_kind = str(kind).strip().lower()
        if wanted_kind not in _KIND_NAMES:
            return _error(f"unknown kind {kind!r}", valid_kinds=_KIND_NAMES)
        kinds = {_KIND_WORDS.get(wanted_kind) or NodeKind(wanted_kind)}
    ranked: list[tuple[int, Node]] = []
    for node in ctx.store.nodes(ctx.snapshot_id):
        if node.kind is NodeKind.MODULE and (not kinds or node.kind in kinds):
            rank = _file_match(node.path.lower(), wanted, partly=bool(kinds))
            if rank is not None:
                ranked.append((rank, node))
            continue
        if (kinds and node.kind not in kinds) or (not kinds and node.kind in _NOT_SYMBOLS):
            continue
        if "parts" in node.attrs:
            continue  # lines of a text file: its file is the match
        lowered = node.name.lower()
        if lowered == wanted or node.qualname.lower() == wanted or (
                "." in wanted and _dotted_match(node, wanted)):
            ranked.append((0, node))
        elif lowered.startswith(wanted):
            ranked.append((1, node))
        elif wanted in lowered:
            ranked.append((2, node))
    ranked.sort(key=lambda item: (item[0], item[1].path, item[1].span.start_line))
    limit = _clamp_limit(limit)
    result = {
        "query": name,
        "total": len(ranked),
        "truncated": len(ranked) > limit,
        "symbols": [_symbol(ctx, n, match="exact" if r == 0 else "partial")
                    for r, n in ranked[:limit]],
    }
    return _fit(result, "symbols")


def _file_match(path: str, wanted: str, partly: bool) -> int | None:
    """How well a file matches: 0 its path or name (`.gitignore`, also as `gitignore`),
    2 part of its path, when files were asked for; None when it does not match."""
    name = path.rsplit("/", 1)[-1]
    if wanted in (path, name, name.lstrip(".")) or path.endswith("/" + wanted):
        return 0
    return 2 if partly and wanted in path else None


def _dotted_match(node: Node, wanted: str) -> bool:
    """True when `wanted` is the end of `src.pipeline.contracts.validate`, whole parts only.

    The module part is the path without its extension, `/` read as `.`, and a package's
    `__init__` dropped. Whole parts: `contracts.validate` matches, `acts.validate` does not.
    """
    module = node.path.rsplit(".", 1)[0].replace("/", ".").removesuffix(".__init__")
    dotted = f"{module}.{node.qualname}".lower() if node.qualname else module.lower()
    return dotted == wanted or dotted.endswith("." + wanted)


def semantic_search(ctx: ToolContext, query: str, k: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """Hybrid search when `codeatlas.search.HybridSearch` exists, else BM25 text search."""
    return _search(ctx, query, k, docs=False)


def search_docs(ctx: ToolContext, query: str, k: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """The same search over documentation sections only (D-42): each hit carries its text."""
    return _search(ctx, query, k, docs=True)


def _search(ctx: ToolContext, query: str, k: int, docs: bool) -> dict[str, Any]:
    k = _clamp_limit(k)
    note = ""
    try:
        from codeatlas.search import HybridSearch  # type: ignore[attr-defined]
    except ImportError:
        note = "codeatlas.search is not available; used text search only"
    else:
        try:
            from codeatlas.llm import EmbeddingClient

            # from_config: the configured model and cache, so embeddings built under
            # CODEATLAS_EMBEDDING_MODEL are found again.
            engine = HybridSearch(ctx.store, ctx.snapshot_id, EmbeddingClient.from_config())
            found = [h for h in engine.search(query, k=k, docs=docs)
                     if h.node.path and h.node.kind is not NodeKind.EXTERNAL]
            hits = [_hit(ctx, h.node, h.score, list(getattr(h, "sources", ())))
                    for h in found[:k]]
            notes = "; ".join(getattr(engine, "notes", []) or [])
            result = {"query": query, "engine": "hybrid", "hits": hits}
            if notes:
                result["note"] = notes
            return _fit(result, "hits")
        except Exception as exc:  # search is best effort: text search still answers
            note = f"hybrid search failed ({type(exc).__name__}: {exc}); used text search only"
    hits = [_hit(ctx, n, s, ["bm25"])
            for n, s in ctx.store.search_text(ctx.snapshot_id, query, k, docs=docs)]
    return _fit({"query": query, "engine": "text", "note": note, "hits": hits}, "hits")


def _hit(ctx: ToolContext, node: Node, score: float, sources: list[str]) -> dict[str, Any]:
    out = _symbol(ctx, node, score=round(float(score), 4), found_by=sources)
    out["end_line"] = node.span.end_line
    if node.kind is NodeKind.SECTION and node.docstring:
        # The heading's text, so the model can answer without a second call.
        text = node.docstring
        if "parts" in node.attrs:
            # Numbered, or the model counts the lines itself and cites the wrong ones.
            first = node.span.start_line
            text = "\n".join(f"{n}: {line}" for n, line in enumerate(text.split("\n"), first))
        cut = len(text) > SECTION_TEXT_CHARS
        out["text"] = text[:SECTION_TEXT_CHARS] + " ..." if cut else text
    return out


def get_symbol_source(ctx: ToolContext, key: str) -> dict[str, Any]:
    """Signature, docstring, span and source lines, read from the indexed checkout."""
    node = _resolve(ctx, key)
    if isinstance(node, dict):
        return node
    out = _symbol(ctx, node)
    out.update({"end_line": node.span.end_line, "docstring": node.docstring})
    if "parts" in node.attrs:
        out["docstring"] = None  # the text itself, which the source below repeats
    if is_secret_path(node.path):
        out["source"] = None
        out["note"] = f"{node.path} may hold secrets, so its content is never read"
        return out
    root = ctx.repo_root()
    if root is None:
        out["source"] = None
        out["note"] = "the indexed checkout is not on disk, so no source lines are available"
        return out
    target = (root / node.path).resolve()
    if not target.is_relative_to(root.resolve()) or not target.is_file():
        out["source"] = None
        out["note"] = f"{node.path} is not readable in the checkout"
        return out
    # As indexed, so the map's line numbers fit: the checkout may have moved on.
    record = ctx.file_record(node.path)
    data = snapshot_bytes(root, ctx.snapshot.commit_sha, node.path,
                          record.sha256 if record else "")
    if data is None:
        data = target.read_bytes()
        out["note"] = f"{node.path} changed since it was indexed: its lines may have moved"
    lines = data.decode("utf-8", errors="replace").splitlines()
    start, end = node.span.start_line, node.span.end_line
    shown_end = min(end, start + MAX_SOURCE_LINES - 1)
    body = [f"{n}: {lines[n - 1]}" for n in range(start, shown_end + 1) if n <= len(lines)]
    out["source"] = "\n".join(body)
    out["truncated"] = shown_end < end
    # Long source can still exceed the character budget: cut whole lines from the end.
    while len(json.dumps(out)) > MAX_RESULT_CHARS and body:
        body.pop()
        out["source"] = "\n".join(body)
        out["truncated"] = True
    return out


def get_file_symbols(ctx: ToolContext, path: str) -> dict[str, Any]:
    """Everything defined in a file, in source order; a text file's lines instead."""
    path = path.replace("\\", "/").removeprefix("./")
    nodes = [n for n in ctx.store.nodes_in_file(ctx.snapshot_id, path)
             if n.kind is not NodeKind.MODULE and "parts" not in n.attrs]
    module = ctx.store.module_for_path(ctx.snapshot_id, path)
    if module is None:
        return _error(f"{path!r} is not a file of this snapshot")
    result = {
        "path": path,
        "language": module.language,
        "lines": module.span.end_line,
        "citation": ctx.citation(path, module.span.start_line),
        "truncated": False,
        "symbols": [_symbol(ctx, n, end_line=n.span.end_line) for n in nodes],
    }
    if not nodes:  # `.gitignore`, YAML, a script: what it says is all there is to know
        found = get_symbol_source(ctx, module.key)
        result.update({k: found[k] for k in ("source", "note") if found.get(k)})
        result["truncated"] = bool(found.get("truncated"))
    return _fit(result, "symbols")


def _related(
    ctx: ToolContext, key: str, depth: int, min_confidence: float, forwards: bool
) -> dict[str, Any]:
    node = _resolve(ctx, key)
    if isinstance(node, dict):
        return node
    depth = _clamp_depth(depth)
    g = ctx.graph([EdgeKind.CALLS])
    walk = graph_algos.callees if forwards else graph_algos.callers
    floor = float(min_confidence or 0.0)
    reached = walk(g, node.id, depth, floor)
    hops: dict[str, int] = {}
    for far in range(1, depth + 1):
        for node_id in walk(g, node.id, far, floor):
            hops.setdefault(node_id, far)
    # Direct ones first, and code before tests: a cut then takes the least telling rows.
    ranked = [(other, confidence) for node_id, confidence in reached.items()
              if (other := ctx.store.node(node_id)) is not None]
    ranked.sort(key=lambda item: (hops[item[0].id], item[0].kind is NodeKind.TEST,
                                  -item[1], item[0].key))
    items = []
    for other, confidence in ranked:
        row = _symbol(ctx, other, confidence=round(confidence, 3), hops=hops[other.id])
        row.pop("signature", None)
        if hops[other.id] == 1:
            caller, callee = (node, other) if forwards else (other, node)
            row["calls_at"] = _call_sites(ctx, caller, callee)
        items.append(row)
    result = {
        "symbol": _symbol(ctx, node),
        "direction": "callees" if forwards else "callers",
        "depth": depth,
        "total": len(items),
        "truncated": False,
        "results": items,
    }
    return _fit(result, "results")


def _call_sites(ctx: ToolContext, caller: Node, callee: Node) -> list[dict[str, str]]:
    """Where one symbol calls another: the place, and that line of code as indexed.

    Without this the model was given the first line of each caller, and filled in the call:
    on Nov 25 it invented five, and later took a caller's caller for a caller.
    """
    lines = {e.line for e in ctx.store.edges_from(caller.id, [EdgeKind.CALLS])
             if e.dst_id == callee.id and e.line}
    lines |= {c.line for c in ctx.calls_by(caller.key) if c.name == callee.name}
    source = ctx.source_lines(caller.path)
    sites = []
    for line in sorted(lines)[:MAX_CALL_SITES]:
        site = {"citation": ctx.citation(caller.path, line)}
        if source is not None and line <= len(source):
            site["code"] = source[line - 1].strip()[:MAX_CODE_CHARS]
        sites.append(site)
    return sites


def find_callers(
    ctx: ToolContext, key: str, depth: int = 1, min_confidence: float = 0.0
) -> dict[str, Any]:
    """Callers within `depth` hops, with each one's best path confidence."""
    return _related(ctx, key, depth, min_confidence, forwards=False)


def find_callees(
    ctx: ToolContext, key: str, depth: int = 1, min_confidence: float = 0.0
) -> dict[str, Any]:
    """Callees within `depth` hops, with each one's best path confidence."""
    return _related(ctx, key, depth, min_confidence, forwards=True)


def get_imports(ctx: ToolContext, path: str) -> dict[str, Any]:
    """A module's IMPORTS edges, both directions, and the files that name it or it names."""
    module = ctx.store.module_for_path(ctx.snapshot_id, path.replace("\\", "/"))
    if module is None:
        return _error(f"{path!r} is not a file of this snapshot")
    imports = [_edge_row(ctx, e, e.dst_id) for e in ctx.store.edges_from(module.id,
                                                                         [EdgeKind.IMPORTS])]
    # Resolvers point imports at the symbol imported (`from repo import Repo` gives
    # user_repo.py -> repo.py::Repo), so a file's importers are the importers of the file
    # and of everything defined in it, each importing module listed once.
    imported_by, seen = [], set()
    for node in ctx.store.nodes_in_file(ctx.snapshot_id, module.path):
        for e in ctx.store.edges_to(node.id, [EdgeKind.IMPORTS]):
            if (e.src_id, e.dst_id) not in seen:
                seen.add((e.src_id, e.dst_id))
                imported_by.append(_edge_row(ctx, e, e.src_id))
    result = {
        "path": module.path,
        "citation": ctx.citation(module.path, module.span.start_line),
        "truncated": False,
        "imports": imports,
        "imported_by": imported_by,
    }
    names = [_edge_row(ctx, e, e.dst_id)
             for e in ctx.store.edges_from(module.id, [EdgeKind.REFERENCES])]
    named_by = [_edge_row(ctx, e, e.src_id)
                for e in ctx.store.edges_to(module.id, [EdgeKind.REFERENCES])]
    lists = [imports, imported_by]
    for label, rows in (("names", names), ("named_by", named_by)):
        if rows:
            result[label] = rows
            lists.append(rows)
    # Shrink the longest list first so no direction is lost completely.
    while len(json.dumps(result)) > MAX_RESULT_CHARS and any(lists):
        max(lists, key=len).pop()
        result["truncated"] = True
    return result


def _edge_row(ctx: ToolContext, edge: Edge, other_id: str) -> dict[str, Any]:
    """An edge seen from one end: the node at the other end, plus how it was found."""
    other = ctx.store.node(other_id)
    row: dict[str, Any] = {
        "kind": str(edge.kind),
        "confidence": round(edge.confidence, 3),
        "resolution": str(edge.resolution),
        "line": edge.line,
    }
    if other is not None:
        row.update(_symbol(ctx, other))
    else:
        row["key"] = other_id.removeprefix(ctx.snapshot_id + "/")
    return row


def compare_symbol_across_snapshots(
    ctx: ToolContext, key: str, snapshot_a: str, snapshot_b: str
) -> dict[str, Any]:
    """Whether a symbol exists in two snapshots, with its signature and span in each."""
    sides: dict[str, Any] = {}
    for label, snapshot_id in (("a", snapshot_a), ("b", snapshot_b)):
        if ctx.store.get_snapshot(snapshot_id) is None:
            return _error(f"no snapshot {snapshot_id!r}")
        found = ctx.store.nodes_by_key(key, snapshot_id)
        if not found:
            sides[label] = {"snapshot": snapshot_id, "exists": False}
            continue
        node = found[0]
        sides[label] = {
            "snapshot": snapshot_id,
            "exists": True,
            "signature": node.signature,
            "span": [node.span.start_line, node.span.end_line],
            "citation": f"{snapshot_id}:{node.path}:{node.span.start_line}",
        }
    changed = (
        sides["a"]["exists"] != sides["b"]["exists"]
        or (sides["a"]["exists"] and sides["a"]["signature"] != sides["b"]["signature"])
    )
    return {"key": key, "a": sides["a"], "b": sides["b"], "signature_changed": changed}


def traverse(
    ctx: ToolContext,
    key: str,
    edge_kinds: list[str],
    direction: str = "out",
    depth: int = 1,
) -> dict[str, Any]:
    """A bounded breadth-first walk over the chosen edge kinds."""
    node = _resolve(ctx, key)
    if isinstance(node, dict):
        return node
    try:
        kinds = [EdgeKind(k) for k in edge_kinds]
    except ValueError as exc:
        return _error(str(exc), valid_kinds=[str(k) for k in EdgeKind])
    if not kinds:
        return _error("edge_kinds must name at least one edge kind")
    if direction not in ("out", "in", "both"):
        return _error("direction must be 'out', 'in' or 'both'")
    depth = _clamp_depth(depth)
    seen = {node.id}
    frontier = [node.id]
    rows: list[dict[str, Any]] = []
    for level in range(1, depth + 1):
        following: list[str] = []
        for current in frontier:
            steps: list[tuple[Edge, str]] = []
            if direction in ("out", "both"):
                steps += [(e, e.dst_id) for e in ctx.store.edges_from(current, kinds)]
            if direction in ("in", "both"):
                steps += [(e, e.src_id) for e in ctx.store.edges_to(current, kinds)]
            for edge, other_id in sorted(steps, key=lambda s: (-s[0].confidence, s[1])):
                if other_id in seen:
                    continue
                seen.add(other_id)
                following.append(other_id)
                row = _edge_row(ctx, edge, other_id)
                row.update({"from": current.removeprefix(ctx.snapshot_id + "/"), "depth": level})
                rows.append(row)
        frontier = following
    result = {"start": _symbol(ctx, node), "depth": depth, "total": len(rows),
              "truncated": False, "results": rows}
    return _fit(result, "results")


def _resolve_all(ctx: ToolContext, keys: list[str]) -> tuple[list[Node], list[dict[str, Any]]]:
    found: list[Node] = []
    problems: list[dict[str, Any]] = []
    for key in keys:
        node = _resolve(ctx, key)
        if isinstance(node, dict):
            problems.append({"key": key, **node})
        else:
            found.append(node)
    return found, problems


def _run_engine(ctx: ToolContext, nodes: list[Node]) -> Any:
    """The impact engine on these symbols, reusing the context's cached graph."""
    from codeatlas.impact import Change, ImpactEngine
    from codeatlas.impact.engine import LOAD_KINDS

    engine = ImpactEngine(ctx.store, ctx.snapshot_id, graph=ctx.graph(LOAD_KINDS))
    return engine.impact([Change(n.path, symbol_keys=(n.key,)) for n in nodes])


def _evidence_rows(evidence: Any) -> list[dict[str, Any]]:
    """Evidence as JSON: signal, score, the path as 'key -kind(confidence)-> key', detail."""
    rows = []
    for e in evidence:
        steps = [e.path[0].key] if e.path else []
        for hop in e.path[1:]:
            steps.append(f"<-{hop.kind}({hop.confidence:g})- {hop.key}")
        rows.append({"signal": e.signal, "score": round(e.score, 3),
                     "path": " ".join(steps), "detail": e.detail})
    return rows


def impact(ctx: ToolContext, keys: list[str]) -> dict[str, Any]:
    """What a change to these symbols could break, ranked, each with its evidence (T12)."""
    nodes, problems = _resolve_all(ctx, list(keys))
    if not nodes:
        return _error("none of the keys matched a symbol", problems=problems)
    result = _run_engine(ctx, nodes)
    affected, co_changed = [], []
    for target in result.targets:
        other = ctx.store.nodes_by_key(target.key, ctx.snapshot_id)
        if not other:
            continue
        history = [e for e in target.evidence if e.signal == "cochange"]
        structure = [e for e in target.evidence if e.signal != "cochange"]
        # Each list carries its own evidence's confidence: history is correlation, so
        # it must not lift a row in `affected`, and vice versa. A row is brief: where it
        # is, how sure, and the one path that explains it (`via`).
        if structure:
            affected.append(_brief(ctx, other[0], structure[0]))
        if history:
            co_changed.append(_brief(ctx, other[0], history[0],
                                     changed_with=history[0].path[0].key.split("::")[0]))
    affected.sort(key=lambda r: -r["confidence"])
    co_changed.sort(key=lambda r: -r["confidence"])
    # The engine's cut-off, so the count is the one the Impact page shows.
    from codeatlas.impact.models import ImpactConfig

    cutoff = ImpactConfig().test_threshold
    test_files = [{"path": t.path, "citation": ctx.citation(t.path, 1),
                   "confidence": round(t.score, 3)} for t in result.test_files(cutoff)]
    out: dict[str, Any] = {
        "changed": [_symbol(ctx, n) for n in nodes],
        "problems": problems,
        "warnings": list(result.warnings),
        "version": "v1: graph, imports, co-change and test links; highest signal wins",
        "truncated": False,
        "total_affected": len(affected),
        "total_test_files": len(test_files),
        "test_files": test_files[:IMPACT_TEST_FILES],
        "affected": affected,
        "co_changed_files": co_changed,
    }
    if len(test_files) > IMPACT_TEST_FILES:
        out["truncated"] = True
    # Cut the longest list first so none disappears completely.
    lists = (affected, co_changed, out["test_files"])
    while len(json.dumps(out)) > MAX_RESULT_CHARS and any(lists):
        max(lists, key=len).pop()
        out["truncated"] = True
    return out


def _brief(ctx: ToolContext, node: Node, best: Any, **extra: object) -> dict[str, Any]:
    """One row of `impact`: the node, its citation, how sure, and the path that explains it."""
    return {"key": node.key, "kind": str(node.kind),
            "citation": ctx.citation(node.path, node.span.start_line),
            "confidence": round(best.score, 3), "signal": best.signal,
            "via": _evidence_rows([best])[0]["path"], **extra}


def select_tests(ctx: ToolContext, keys: list[str]) -> dict[str, Any]:
    """Tests to run for a change to these symbols, ranked, each with its evidence (T12)."""
    nodes, problems = _resolve_all(ctx, list(keys))
    if not nodes:
        return _error("none of the keys matched a symbol", problems=problems)
    result = _run_engine(ctx, nodes)
    ranked = []
    for pick in result.tests:
        found = ctx.store.nodes_by_key(pick.key, ctx.snapshot_id)
        if not found:
            continue
        best = pick.evidence[0]
        covers = best.path[-2].key if len(best.path) > 1 else best.path[0].key
        row = _symbol(ctx, found[0], confidence=round(pick.score, 3), covers=covers)
        if len(ranked) < TESTS_WITH_EVIDENCE:
            row["evidence"] = _evidence_rows(pick.evidence)
        else:  # evidence for all filled the result with four tests of 125 (Nov 25)
            row = {k: row[k] for k in ("key", "citation", "confidence", "covers")}
        ranked.append(row)
    out = {
        "changed": [n.key for n in nodes],
        "problems": problems,
        "warnings": list(result.warnings),
        "version": "v1: graph, imports, co-change and test links; highest signal wins",
        "total": len(ranked),
        "truncated": False,
        "tests": ranked,
    }
    return _fit(out, "tests")


# Specs and registry

_KEY_HELP = "Node key path::qualname, e.g. 'a/users.py::User.save'; a unique bare qualname works."


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required,
            "additionalProperties": False}


_KEY = {"type": "string", "description": _KEY_HELP}
# No minimum or maximum: the tools bring a value into range; a schema would make Groq
# refuse the request instead.
_DEPTH = {"type": "integer", "default": 1}  # hops
_CONFIDENCE = {"type": "number", "default": 0,
               "description": "Ignore edges below this confidence."}
_KEYS = {"type": "array", "items": {"type": "string"}, "minItems": 1,
         "description": "Node keys of the changed symbols."}


@dataclass(frozen=True, slots=True)
class Tool:
    """A tool's spec and the function behind it."""

    spec: ToolSpec
    run: Callable[..., dict[str, Any]]


def _tool(
    name: str, description: str, schema: dict[str, Any], run: Callable[..., dict[str, Any]]
) -> Tool:
    return Tool(ToolSpec(name, description, schema), run)


_TOOLS: tuple[Tool, ...] = (
    _tool(
        "search_symbols",
        "Find symbols (functions, classes, tests, routes) and files whose name matches; "
        "exact matches come first. Use it to get a key.",
        _schema({"name": {"type": "string", "description": "Name or part of a name."},
                 # No enum: Groq refuses the whole request over a word it does not list.
                 "kind": {"type": "string", "description":
                          "Only this kind: function, class, test, file, route, section."},
                 "limit": {"type": "integer", "default": 10}},
                ["name"]),
        search_symbols,
    ),
    _tool(
        "semantic_search",
        "Search by meaning and words (hybrid search when available, otherwise BM25 text "
        "search). Use it when you do not know a name.",
        _schema({"query": {"type": "string"},
                 "k": {"type": "integer", "default": 10}},
                ["query"]),
        semantic_search,
    ),
    _tool(
        "search_docs",
        "Search the text of documentation and of every other text file: README, .gitignore, "
        "workflows, requirements, JSON and YAML settings. Use it for how to install or use "
        "the project, and for what a settings file says.",
        _schema({"query": {"type": "string"},
                 "k": {"type": "integer", "default": 10}},
                ["query"]),
        search_docs,
    ),
    _tool(
        "get_symbol_source",
        "Signature, docstring, span and numbered source lines of one symbol.",
        _schema({"key": _KEY}, ["key"]),
        get_symbol_source,
    ),
    _tool(
        "get_file_symbols",
        "Everything defined in one file, in order; for a text file, its lines.",
        _schema({"path": {"type": "string", "description": "Repo-relative path."}}, ["path"]),
        get_file_symbols,
    ),
    _tool(
        "find_callers",
        "Who calls a symbol: for each direct caller (hops 1) the place and the line of code "
        "of the call. Rows with more hops call it only through others.",
        _schema({"key": _KEY, "depth": _DEPTH, "min_confidence": _CONFIDENCE}, ["key"]),
        find_callers,
    ),
    _tool(
        "find_callees",
        "What a symbol calls: for each direct callee (hops 1) the place and the line of code "
        "of the call. Rows with more hops are called only through others.",
        _schema({"key": _KEY, "depth": _DEPTH, "min_confidence": _CONFIDENCE}, ["key"]),
        find_callees,
    ),
    _tool(
        "get_imports",
        "A file's imports, the files that import it, and the files that name it in their "
        "text (where an image, a settings file or a document is used).",
        _schema({"path": {"type": "string", "description": "Repo-relative path."}}, ["path"]),
        get_imports,
    ),
    _tool(
        "compare_symbol_across_snapshots",
        "Whether a symbol exists in two indexed snapshots, and its signature and span in each.",
        _schema({"key": _KEY, "snapshot_a": {"type": "string"}, "snapshot_b": {"type": "string"}},
                ["key", "snapshot_a", "snapshot_b"]),
        compare_symbol_across_snapshots,
    ),
    _tool(
        "traverse",
        "Walk the graph from a symbol along chosen edge kinds, at most 3 hops.",
        _schema({"key": _KEY,
                 "edge_kinds": {"type": "array", "minItems": 1,
                                "items": {"type": "string"}, "description":
                                "Any of: " + ", ".join(str(k) for k in EdgeKind)},
                 "direction": {"type": "string", "default": "out",
                               "description": "out, in or both."},
                 "depth": _DEPTH},
                ["key", "edge_kinds"]),
        traverse,
    ),
    _tool(
        "impact",
        "What depends on these symbols: everything that reaches them over calls and "
        "imports, ranked, and files that change with them. Use it for what a change breaks.",
        _schema({"keys": _KEYS}, ["keys"]),
        impact,
    ),
    _tool(
        "select_tests",
        "Which tests cover these symbols, directly or through callers, ranked. Use it for "
        "any question about tests of some code. It lists tests and never runs them.",
        _schema({"keys": _KEYS}, ["keys"]),
        select_tests,
    ),
)

TOOL_NAMES: tuple[str, ...] = tuple(t.spec.name for t in _TOOLS)


class ToolSet:
    """The twelve tools bound to one store and snapshot."""

    def __init__(self, store: GraphStore, snapshot_id: str, config: Config | None = None) -> None:
        self.context = ToolContext(store, snapshot_id, config or Config())
        self._by_name = {t.spec.name: t for t in _TOOLS}

    @property
    def specs(self) -> list[ToolSpec]:
        return [t.spec for t in _TOOLS]

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run one tool; unknown tools and bad arguments come back as `{"error": ...}`."""
        tool = self._by_name.get(name)
        if tool is None:
            return _error(f"unknown tool {name!r}", tools=list(TOOL_NAMES))
        try:
            return tool.run(self.context, **(arguments or {}))
        except TypeError as exc:
            return _error(f"bad arguments for {name}: {exc}")

    def call_json(self, name: str, arguments: dict[str, Any] | None = None) -> str:
        return json.dumps(self.call(name, arguments), ensure_ascii=False)
