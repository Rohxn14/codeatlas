"""The web app's snapshot cache: a budget in edges, least recently used dropped first."""

import threading
from dataclasses import dataclass, field

import networkx as nx
import pytest

from codeatlas.web.cache import SnapshotCache, weight


@dataclass
class Fake:
    """Stands in for `Loaded`: only the edge list and the graph are weighed."""

    slug: str
    edges: list = field(default_factory=list)
    graph: object = None


def sized(sizes: dict[str, int], log: list[str] | None = None):
    def load(slug: str) -> Fake:
        if slug not in sizes:
            raise KeyError(slug)
        if log is not None:
            log.append(slug)
        return Fake(slug, [0] * sizes[slug])
    return load


def test_weight_counts_the_impact_graph_once_built() -> None:
    item = Fake("a", [0] * 10)
    assert weight(item) == 10
    item.graph = nx.MultiDiGraph([(1, 2), (2, 3)])
    assert weight(item) == 12


def test_a_second_visit_does_not_load_again() -> None:
    log: list[str] = []
    cache = SnapshotCache(sized({"a": 5}, log), budget=100)
    assert cache.get("a") is cache.get("a")
    assert log == ["a"]


def test_the_least_recently_used_is_dropped_when_the_budget_is_passed() -> None:
    cache = SnapshotCache(sized({"a": 40, "b": 40, "c": 40}), budget=100)
    cache.get("a")
    cache.get("b")
    cache.get("a")  # a is now newer than b
    cache.get("c")  # 120 > 100: b goes, not a
    assert cache.slugs() == ["a", "c"]


def test_one_snapshot_larger_than_the_budget_is_still_served_alone() -> None:
    cache = SnapshotCache(sized({"small": 10, "huge": 500}), budget=100)
    cache.get("small")
    assert cache.get("huge").slug == "huge"
    assert cache.slugs() == ["huge"]


def test_trim_drops_older_snapshots_once_a_graph_makes_one_heavier() -> None:
    cache = SnapshotCache(sized({"a": 40, "b": 40}), budget=100)
    cache.get("a")
    b = cache.get("b")
    b.graph = nx.MultiDiGraph([(i, i + 1) for i in range(30)])  # b now weighs 70
    cache.trim()
    assert cache.slugs() == ["b"]


def test_forget_drops_one_snapshot() -> None:
    log: list[str] = []
    cache = SnapshotCache(sized({"a": 1}, log), budget=100)
    cache.get("a")
    cache.forget("a")
    cache.get("a")
    assert log == ["a", "a"]


def test_a_failed_load_leaves_nothing_behind() -> None:
    cache = SnapshotCache(sized({}), budget=100)
    for n in range(50):
        with pytest.raises(KeyError):
            cache.get(f"made-up-{n}")
    assert cache.slugs() == [] and cache._loading == {}


def test_requests_together_for_one_snapshot_load_it_once() -> None:
    log: list[str] = []
    gate = threading.Event()

    def slow(slug: str) -> Fake:
        log.append(slug)
        gate.wait(5)
        return Fake(slug, [0])

    cache = SnapshotCache(slow, budget=100)
    results: list[Fake] = []
    threads = [threading.Thread(target=lambda: results.append(cache.get("a")))
               for _ in range(8)]
    for t in threads:
        t.start()
    gate.set()
    for t in threads:
        t.join(5)
    assert log == ["a"] and len(results) == 8 and len({id(r) for r in results}) == 1


def test_a_slow_snapshot_does_not_hold_up_another() -> None:
    """The old code held one lock while loading, so `b` waited for `a`'s whole load."""
    started, release = threading.Event(), threading.Event()

    def load(slug: str) -> Fake:
        if slug == "slow":
            started.set()
            release.wait(5)
        return Fake(slug, [0])

    cache = SnapshotCache(load, budget=100)
    worker = threading.Thread(target=cache.get, args=("slow",))
    worker.start()
    assert started.wait(5)
    done = threading.Event()
    threading.Thread(target=lambda: (cache.get("fast"), done.set())).start()
    try:
        assert done.wait(2), "the fast snapshot waited for the slow one"
    finally:
        release.set()
        worker.join(5)
