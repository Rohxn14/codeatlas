"""The start page's facts: one card per stored snapshot, and the example repositories.

Each card is read from the snapshot's saved index report, not from the store, so the
start page stays fast however many snapshots there are: the report is one small JSON
file, while reading nodes and edges would take seconds per large snapshot.
"""

from __future__ import annotations

from typing import Any

from codeatlas.indexer.intake import IntakeError, looks_like_url, parse_repo_url
from codeatlas.models import Snapshot

# Small public repositories that index in seconds and resolve well (suite of Nov 26:
# click 2.9 s, 21% of calls without an edge; cobra 1.1 s, 30%; gson 3.6 s, 35%).
EXAMPLES: tuple[tuple[str, str, str], ...] = (
    ("pallets/click", "Python", "https://github.com/pallets/click"),
    ("spf13/cobra", "Go", "https://github.com/spf13/cobra"),
    ("google/gson", "Java", "https://github.com/google/gson"),
)
TIERS = ("deep", "structural", "text")
# Languages of documentation and data, shown after the code languages on a card.
NOT_CODE = frozenset({"text", "markdown", "rst", "json", "yaml", "toml", "xml", "ini",
                      "csv", "html", "image"})
MAX_LANGUAGES = 3


def display_name(snapshot: Snapshot) -> tuple[str, str]:
    """(name, where) for a card: `owner/repo` and its host for a URL, else the folder name.

    The snapshot id holds the repository's name only (`cli@fbc1dae2`), so two repositories
    called `cli` would look alike; the source URL tells them apart.
    """
    if looks_like_url(snapshot.source):
        try:
            remote = parse_repo_url(snapshot.source)
        except IntakeError:
            return snapshot.repo, snapshot.source
        return f"{remote.owner}/{remote.repo}", remote.host
    return snapshot.repo, "a folder on this machine"


def repo_card(snapshot: Snapshot, report: dict[str, Any] | None) -> dict[str, Any]:
    """What one card shows. Without a saved report only the name and date are known."""
    name, where = display_name(snapshot)
    card: dict[str, Any] = {
        "s": snapshot, "name": name, "where": where, "is_url": looks_like_url(snapshot.source),
        "files": None, "edges": None, "languages": [], "language_count": 0, "tiers": [],
    }
    if not report:
        return card
    files = report.get("files") or {}
    by_language: dict[str, int] = files.get("by_language") or {}
    code_first = sorted(by_language.items(), key=lambda kv: (kv[0] in NOT_CODE, -kv[1], kv[0]))
    by_tier: dict[str, int] = files.get("by_tier") or {}
    total = sum(by_tier.get(t, 0) for t in TIERS)
    card.update(
        files=files.get("total"),
        edges=(report.get("edges") or {}).get("total"),
        languages=[name for name, _ in code_first[:MAX_LANGUAGES]],
        language_count=len(by_language),
        tiers=[{"name": t, "count": by_tier.get(t, 0)} for t in TIERS
               if total and by_tier.get(t, 0)],
    )
    return card
