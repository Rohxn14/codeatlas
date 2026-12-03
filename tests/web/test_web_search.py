"""The search box: words and meaning together, code before tests, one shared model."""

import threading
from collections.abc import Callable
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from codeatlas.config import Config
from codeatlas.indexer.pipeline import index_repository
from codeatlas.models import Node, NodeKind, Span
from codeatlas.web import create_app, snapshot_slug
from codeatlas.web.searching import QueryEmbedder, code_first, is_test

FILES = {
    "src/flags.py": "def convert_truthy(text):\n    return text == 'yes'\n",
    "tests/test_flags.py": "def test_truthy_flag():\n    pass\n",
    "README.md": "# demo\n",
}


class Meaning:
    """A fake model with one idea: "boolean" and "truthy" mean the same thing."""

    model = "fake-meaning"

    def embed(self, texts: list[str]) -> np.ndarray:
        return np.array([[1.0, 0.0] if ("truthy" in t.lower() or "boolean" in t.lower())
                         else [0.0, 1.0] for t in texts], dtype=np.float32)


def node(path: str, kind: NodeKind = NodeKind.FUNCTION, language: str = "python") -> Node:
    return Node(f"s/{path}::f", f"{path}::f", "s", kind, language, "f", "f", path, Span(1, 2))


def test_tests_go_after_code_each_keeping_its_order() -> None:
    a, t, b = node("tests/test_a.py", NodeKind.TEST), node("src/a.py"), node("src/b.py")
    helper = node("tests/test_a.py")  # a function inside a test file counts as test code
    assert code_first([a, helper, t, b], "parse a flag") == [t, b, a, helper]


@pytest.mark.parametrize("query", ["tests for parse", "which test covers it", "spec for x"])
def test_a_question_about_tests_keeps_the_order(query: str) -> None:
    a, t = node("tests/test_a.py", NodeKind.TEST), node("src/a.py")
    assert code_first([a, t], query) == [a, t]


def test_test_files_follow_each_languages_convention() -> None:
    assert is_test(node("pkg/handler_test.go", language="go"))
    assert is_test(node("src/app.test.ts", language="typescript"))
    assert not is_test(node("src/testing_utils_shared.go", language="go"))


def test_the_model_is_made_once_for_many_threads() -> None:
    made: list[int] = []

    def make() -> Meaning:
        made.append(1)
        return Meaning()

    shared = QueryEmbedder(make)
    threads = [threading.Thread(target=shared.embed, args=(["boolean"],)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert made == [1] and shared.model == "fake-meaning"


@pytest.fixture
def indexed(make_repo: Callable[..., Path], tmp_path: Path) -> tuple[Path, Config, str]:
    config = Config(data_dir=(tmp_path / "data").as_posix())
    db = tmp_path / "data" / "codeatlas.db"
    report = index_repository(str(make_repo(FILES, name="demo")), config, db, embedder=Meaning())
    return db, config, f"/s/{snapshot_slug(report.snapshot['id'])}"


def test_the_box_finds_by_meaning_and_lists_code_first(indexed: tuple[Path, Config, str]) -> None:
    db, config, base = indexed
    client = TestClient(create_app(db, config, query_embedder=Meaning))
    page = client.get(f"{base}/search", params={"q": "boolean"}).text
    # "boolean" is in no name or docstring: only the meaning finds them.
    assert "Found by its words and by meaning" in page
    assert page.index("convert_truthy") < page.index("test_truthy_flag")


def test_without_a_model_the_box_says_it_matched_words_only(
    indexed: tuple[Path, Config, str],
) -> None:
    db, config, base = indexed
    client = TestClient(create_app(db, config))
    page = client.get(f"{base}/search", params={"q": "truthy"}).text
    assert "Found by its words only" in page
    assert page.index("convert_truthy") < page.index("test_truthy_flag")
    assert "Nothing matches" in client.get(f"{base}/search", params={"q": "boolean"}).text
