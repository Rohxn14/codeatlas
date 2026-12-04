"""The snapshots the web app keeps in memory, within a budget counted in edges.

A page reads one snapshot's nodes and edges from memory (`Loaded`), because reading them
from the store on every request would repeat seconds of work. Keeping every snapshot ever
opened is what the app did until Dec 3, and memory then only grows: an 11,285-node
snapshot with 81,365 edges took about 100 MB, and 160 MB once the impact page had built
its graph. So the cache keeps snapshots until their edges pass a budget, and drops the
one used least recently first (D-65).

Why edges: memory measured on three snapshots was about 1.2 KB per edge each time
(itsdangerous 951 edges 1 MB, logfire 41,072 edges 50 MB, cli 81,365 edges 99 MB), and an
edge count is known without measuring memory, which Python cannot do cheaply.

Each snapshot is loaded under its own lock. One lock for the whole cache made every page
of every repository wait while one large snapshot loaded (2.7 s for cli).
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import Generic, Protocol, TypeVar


class Weighed(Protocol):
    """What the cache needs from a loaded snapshot: its edges, and the impact graph once built."""

    edges: list
    graph: object


def weight(loaded: Weighed) -> int:
    """The edges a loaded snapshot holds: its own list, plus the impact graph's copy if built."""
    graph = loaded.graph
    extra = graph.number_of_edges() if graph is not None else 0  # type: ignore[attr-defined]
    return len(loaded.edges) + extra


T = TypeVar("T", bound=Weighed)


class SnapshotCache(Generic[T]):
    """Loaded snapshots by slug, newest use last, kept within `budget` edges.

    The snapshot just asked for is never dropped, so one larger than the whole budget is
    still served; it is then the only one kept.
    """

    def __init__(self, load: Callable[[str], T], budget: int) -> None:
        self._load = load
        self._budget = budget
        self._items: OrderedDict[str, T] = OrderedDict()
        self._lock = threading.Lock()  # guards _items and _loading; never held while loading
        self._loading: dict[str, threading.Lock] = {}

    def get(self, slug: str) -> T:
        """The snapshot for `slug`, loaded on first use. Raises what `load` raises."""
        with self._lock:
            if slug in self._items:
                self._items.move_to_end(slug)
                return self._items[slug]
            turn = self._loading.setdefault(slug, threading.Lock())
        with turn:  # a second request for the same slug waits here, then finds it below
            with self._lock:
                if slug in self._items:
                    self._items.move_to_end(slug)
                    return self._items[slug]
            try:
                loaded = self._load(slug)  # no shared lock held: other slugs keep going
            except BaseException:
                # A made-up slug must not leave its lock behind, or every unknown address
                # a crawler tried would stay in memory.
                with self._lock:
                    self._loading.pop(slug, None)
                raise
            with self._lock:  # stored and unmarked in one step, so no request loads it twice
                self._items[slug] = loaded
                self._loading.pop(slug, None)
                self._evict(keep=slug)
            return loaded

    def forget(self, slug: str) -> None:
        """Drop one snapshot, because it was indexed again or removed."""
        with self._lock:
            self._items.pop(slug, None)

    def trim(self) -> None:
        """Drop the least recently used snapshots until the budget holds again.

        Called after a page adds to a snapshot (the impact graph), which makes it weigh more.
        """
        with self._lock:
            newest = next(reversed(self._items), None)
            if newest is not None:
                self._evict(keep=newest)

    def slugs(self) -> list[str]:
        """The cached slugs, least recently used first (for tests)."""
        with self._lock:
            return list(self._items)

    def _evict(self, keep: str) -> None:
        total = sum(weight(item) for item in self._items.values())
        for slug in list(self._items):
            if total <= self._budget:
                return
            if slug != keep:
                total -= weight(self._items.pop(slug))
