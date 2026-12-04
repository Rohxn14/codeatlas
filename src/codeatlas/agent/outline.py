"""The flow behind an explanation question, retrieved from the graph before the model starts.

Asked how PitwallOS's race replay works, the model read the replay window's code and never
asked who starts it, so the answer left out how the data is loaded: five runs out of five
(Dec 4). Neither a prompt rule nor showing each symbol's callers changed that. The graph
holds the flow, so it is fetched before the model's first step, as the leads are: from the
best match, walk the strong callers up to where the code starts, then list what that entry
calls, in the order of the lines that call it. The model writes from that outline.

For a method nobody calls directly (`on_draw`, called by a framework), the way up goes
through whoever creates its class, which is how the replay window leads to `main.py`.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from codeatlas.agent.tools import ToolSet
from codeatlas.models import EdgeKind, Node, NodeKind
from codeatlas.repo.test_conventions import classify

# Questions that ask how something works, rather than for one fact.
_EXPLAIN = re.compile(r"\b(how|explain\w*|walk\w*|flow|steps?|works?|happens?|process)\b",
                      re.IGNORECASE)
MIN_CONFIDENCE = 0.5  # a weaker edge is a guess, and an outline built on guesses misleads
MAX_UP = 4  # callers walked up from the match
MAX_DOWN = 12  # calls of the entry listed
MAX_SEEDS = 3  # matches walked up; the entry most of them reach wins
SUMMARY_CHARS = 110  # of each call's docstring, so the outline stays a few hundred tokens
# Words of a question that say what kind of question it is, not what it is about.
_STOP = frozenset({
    "how", "does", "do", "did", "the", "a", "an", "in", "of", "on", "to", "from", "and", "or",
    "each", "every", "step", "steps", "explain", "work", "works", "working", "what", "when",
    "where", "which", "why", "is", "are", "it", "its", "for", "with", "that", "this", "like",
    "mean", "means", "happen", "happens", "walk", "through", "flow", "process", "code", "show",
    "tell", "me",
})
OUTLINE_INTRO = ("The flow around this question, found in the call graph before you start "
                 "(read these with get_symbol_source; cite them by their citation):")


def wants_outline(question: str) -> bool:
    return _EXPLAIN.search(question) is not None


def flow_outline(question: str, tools: ToolSet, leads: list[dict[str, Any]]) -> dict[str, Any]:
    """`{"seed", "up", "entry", "calls"}` for an explanation question, or `{}`.

    Up to three seeds are walked up; the entry point most of them reach wins, since the parts
    of one feature meet where it starts (Dec 4: for the race replay, the best match by meaning
    was a progress bar's method and the second `run_arcade_replay`). `up` runs from the
    chosen seed to the entry; `calls` are the entry's calls in line order. Each item is
    `(key, citation)`.
    """
    if not wants_outline(question):
        return {}
    store, sid = tools.context.store, tools.context.snapshot_id
    chains = [_walk_up(store, sid, seed) for seed in _seeds(question, tools, leads)]
    if not chains:
        return {}
    votes = Counter(chain[-1].id for chain in chains)
    top = max(votes.values())
    # The first seed (the best match) among those that reach the most-reached entry.
    chosen = next(chain for chain in chains if votes[chain[-1].id] == top)
    entry = chosen[-1]
    calls = []
    edges = sorted(store.edges_from(entry.id, [EdgeKind.CALLS], MIN_CONFIDENCE),
                   key=lambda e: e.line or 0)
    for edge in edges:
        target = store.node(edge.dst_id)
        if target is None or not target.path or _is_test(target):
            continue  # an external call (print, a library) explains nothing here
        if target.key not in {c[0] for c in calls}:
            calls.append((target.key, tools.context.citation(entry.path, edge.line or 1),
                          _summary(target)))
        if len(calls) >= MAX_DOWN:
            break
    cite = tools.context.citation
    return {"seed": chosen[0].key, "entry": entry.key,
            "up": [(n.key, cite(n.path, n.span.start_line)) for n in chosen],
            "calls": calls}


def _walk_up(store: Any, sid: str, seed: Node) -> list[Node]:
    """From `seed` up the strongest callers to where the code starts: seed first, entry last."""
    chain = [seed]
    while len(chain) <= MAX_UP:
        caller = _strongest_caller(store, sid, chain[-1])
        if caller is None or caller.id in {n.id for n in chain}:
            break
        chain.append(caller)
    return chain


def outline_text(outline: dict[str, Any]) -> str:
    """The lines added under the question, or "" when there is no outline."""
    if not outline:
        return ""
    lines = ["", "", OUTLINE_INTRO]
    if len(outline["up"]) > 1:
        chain = " <- ".join(f"{key} ({cite})" for key, cite in outline["up"])
        lines.append(f"- Called from (match first, entry point last): {chain}")
    else:
        lines.append(f"- Match, with no strong caller of its own: {outline['entry']}")
    if outline["calls"]:
        lines.append(f"- What {outline['entry']} calls, in the order of its lines:")
        lines += [f"  {n}. {key} (called at {cite})" + (f": {about}" if about else "")
                  for n, (key, cite, about) in enumerate(outline["calls"], start=1)]
    return "\n".join(lines)


def _seeds(question: str, tools: ToolSet, leads: list[dict[str, Any]]) -> list[Node]:
    """What the question is about: symbols it names, else the best code matches by meaning.

    The search gets the question's content words only: the whole question, with its "how
    does ... explain each step", matched files and not the replay's code (Dec 4).
    """
    store, sid = tools.context.store, tools.context.snapshot_id
    keys = [s["key"] for lead in leads for s in lead.get("symbols", [])]
    if not keys:
        repo = tools.context.snapshot.repo.rsplit("/", 1)[-1].lower()
        words = [w for w in re.findall(r"[A-Za-z_]+", question)
                 if len(w) > 2 and w.lower() not in _STOP and w.lower() != repo]
        found = tools.call("semantic_search", {"query": " ".join(words) or question, "k": 10})
        keys = [h["key"] for h in found.get("hits", [])]
    seeds = []
    for key in keys:
        nodes = store.nodes_by_key(key, sid)
        is_code = bool(nodes) and nodes[0].kind in (NodeKind.FUNCTION, NodeKind.CLASS)
        if is_code and not _is_test(nodes[0]):
            seeds.append(nodes[0])
        if len(seeds) == MAX_SEEDS:
            break
    return seeds


def _strongest_caller(store: Any, sid: str, node: Node) -> Node | None:
    """The code that calls `node` most surely; for an uncalled method, whoever makes its class."""
    targets = [node]
    if node.owner_key:  # a method: its class is created somewhere, often where the flow starts
        owners = store.nodes_by_key(node.owner_key, sid)
        if owners:
            targets.append(owners[0])
            targets += [m for m in store.nodes_by_key(node.owner_key + ".__init__", sid)]
    best: tuple[float, str, Node] | None = None
    for target in targets:
        for edge in store.edges_to(target.id, [EdgeKind.CALLS], MIN_CONFIDENCE):
            caller = store.node(edge.src_id)
            if caller is None or not caller.path or _is_test(caller):
                continue
            if caller.owner_key and caller.owner_key == node.owner_key:
                continue  # its own class's methods are the inside, not the way in
            rank = (edge.confidence, caller.key)
            if best is None or rank > best[:2]:
                best = (edge.confidence, caller.key, caller)
        if best is not None:
            break  # a direct caller wins over whoever creates the class
    return best[2] if best else None


def _summary(node: Node) -> str:
    """The first sentence of a docstring, short: what a step does, without opening it.

    With only names, an answer said "it first loads the session data" and never named or
    explained `load_session`, which it had not read (Dec 4).
    """
    text = " ".join((node.docstring or "").split())
    first = text.split(". ", 1)[0].rstrip(".")
    return first if len(first) <= SUMMARY_CHARS else first[:SUMMARY_CHARS - 3].rstrip() + "..."


def _is_test(node: Node) -> bool:
    return node.kind is NodeKind.TEST or classify(node.path, node.language) is not None
