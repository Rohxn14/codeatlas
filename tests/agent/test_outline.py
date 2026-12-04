"""The flow behind an explanation question, retrieved before the model starts."""

import json

from codeatlas.agent.loop import ask
from codeatlas.agent.outline import OUTLINE_INTRO, flow_outline, wants_outline
from codeatlas.agent.tools import ToolSet

from .support import SNAP, make_client, reply


def test_only_a_question_about_how_something_works_gets_an_outline() -> None:
    assert wants_outline("How does saving work?") and wants_outline("Explain the replay steps")
    assert not wants_outline("Which functions call Repo.save?")
    assert not wants_outline("What would break if I changed save?")


def test_the_outline_walks_up_to_the_entry_and_lists_its_calls_in_order(store) -> None:
    tools = ToolSet(store, SNAP)
    leads = [{"name": "Repo.save", "symbols": [{"key": "app/repo.py::Repo.save"}], "more": 0}]
    out = flow_outline("How does Repo.save work?", tools, leads)
    # save <- create (0.5) <- rename (1.0); nothing calls rename, so it is the entry.
    assert [k for k, _ in out["up"]] == ["app/repo.py::Repo.save", "app/service.py::create",
                                         "app/service.py::rename"]
    assert out["entry"] == "app/service.py::rename"
    # Cited at the line of the call; this function has no docstring to summarise.
    assert out["calls"] == [("app/service.py::create", f"{SNAP}:app/service.py:7", "")]


def test_a_question_that_is_not_about_how_gets_none(store) -> None:
    assert flow_outline("Who calls Repo.save?", ToolSet(store, SNAP), []) == {}


def test_the_question_is_sent_with_its_outline_and_the_trajectory_keeps_it(store, tmp_path):
    client, provider = make_client(reply("It saves through create."))
    answer = ask("How does Repo.save work?", store, SNAP, client, data_dir=tmp_path)
    sent = provider.requests[0][1].content
    assert OUTLINE_INTRO in sent
    assert "app/repo.py::Repo.save" in sent and "<- app/service.py::rename" in sent
    first = json.loads(answer.trajectory_path.read_text(encoding="utf-8").splitlines()[0])
    assert first["outline"]["entry"] == "app/service.py::rename"


def test_each_call_carries_the_first_sentence_of_its_docstring() -> None:
    from codeatlas.agent.outline import _summary
    from codeatlas.models import Node, NodeKind, Span

    def node(doc: str) -> Node:
        return Node("x", "a.py::f", "s", NodeKind.FUNCTION, "python", "f", "f", "a.py", Span(1, 2),
                    docstring=doc)

    assert _summary(node("Load the session.\n\nThen more. And more.")) == "Load the session"
    assert _summary(node("x" * 300)).endswith("...") and len(_summary(node("x" * 300))) == 110
    assert _summary(node("")) == ""
