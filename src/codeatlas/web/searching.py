"""The search box: words and meaning together, and code listed before its tests.

Until Dec 4 the box matched words only (BM25), the weakest of the measured searches on
the fixture (recall@5 0.267, against 0.733 for vectors alone). On pallets/click the
question "parse a boolean flag value" then returned six tests and no code. Now, when a
snapshot has vectors, the box uses the same `HybridSearch` as `codeatlas search`; and
unless the question is about tests, code comes before tests, because test names repeat
the words of what they test and win on words alone. The agent and the command line
rank as before.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np

from codeatlas.models import Node, NodeKind
from codeatlas.repo.test_conventions import classify
from codeatlas.search import HybridSearch
from codeatlas.search.embed import Embedder
from codeatlas.store import GraphStore

_ABOUT_TESTS = re.compile(r"\btest(s|ed|ing)?\b|\bspec(s)?\b|\bfixtures?\b", re.IGNORECASE)


class QueryEmbedder:
    """One embedding model for every search, made on first use and used under a lock.

    The model takes seconds to load, so it is kept. It is shared by requests that run on
    different threads, so `embed` takes a lock; one question is a few milliseconds of
    work. `make` must give a client without the vector cache: that cache holds a SQLite
    connection, which only the thread that opened it may use.
    """

    def __init__(self, make: Callable[[], Embedder]) -> None:
        self._make = make
        self._model: Embedder | None = None
        self._lock = threading.Lock()

    def _get(self) -> Embedder:
        with self._lock:
            if self._model is None:
                self._model = self._make()
            return self._model

    @property
    def model(self) -> str:
        return self._get().model

    def embed(self, texts: list[str]) -> np.ndarray:
        model = self._get()
        with self._lock:
            return model.embed(texts)


@dataclass(slots=True)
class Found:
    """What the search page lists, and how it was found."""

    code: list[Node]
    docs: list[Node]
    by_meaning: bool  # False: words only
    notes: list[str] = field(default_factory=list)


def find(store: GraphStore, snapshot_id: str, query: str, embedder: Embedder | None,
         code_k: int, docs_k: int) -> Found:
    """Code and documentation hits for one question; never the graph hop, which adds
    neighbours of a hit rather than answers to the question."""
    search = HybridSearch(store, snapshot_id, embedder)
    code = [hit.node for hit in search.search(query, k=code_k, expand=False)]
    by_meaning = embedder is not None and not search.notes
    notes = list(search.notes)
    docs = [hit.node for hit in search.search(query, k=docs_k, expand=False, docs=True)]
    return Found(code, docs, by_meaning, notes)


def is_test(node: Node) -> bool:
    """A test, or anything in a test file by its language's naming convention."""
    return node.kind is NodeKind.TEST or classify(node.path, node.language) is not None


def code_first(nodes: list[Node], query: str) -> list[Node]:
    """Code before tests, each keeping its order, unless the question is about tests."""
    if _ABOUT_TESTS.search(query):
        return nodes
    return [n for n in nodes if not is_test(n)] + [n for n in nodes if is_test(n)]
