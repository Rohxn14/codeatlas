"""The start page: repository cards from saved reports, examples, and untrusted names."""

from collections.abc import Callable
from pathlib import Path

from fastapi.testclient import TestClient

from codeatlas.config import Config
from codeatlas.indexer.pipeline import index_repository
from codeatlas.models import Snapshot
from codeatlas.web import create_app
from codeatlas.web.home import EXAMPLES, display_name, repo_card


def snap(source: str, repo: str = "cli") -> Snapshot:
    return Snapshot(f"{repo}@abc", repo, "abc" * 13 + "a", "2026-12-03T10:00:00Z", "0.1.0", source)


def test_a_url_is_shown_as_owner_and_name_so_two_clis_differ() -> None:
    assert display_name(snap("https://github.com/urfave/cli")) == ("urfave/cli", "github.com")
    gitlab = snap("https://gitlab.com/gitlab-org/cli")
    assert display_name(gitlab) == ("gitlab-org/cli", "gitlab.com")


def test_a_folder_keeps_its_name() -> None:
    assert display_name(snap("C:/work/cli")) == ("cli", "a folder on this machine")


def test_a_card_without_a_report_has_only_the_name() -> None:
    card = repo_card(snap("https://github.com/urfave/cli"), None)
    assert card["name"] == "urfave/cli" and card["files"] is None and card["tiers"] == []


def test_code_languages_come_before_documentation_however_many_files() -> None:
    report = {"files": {"total": 120, "by_language": {"markdown": 80, "go": 30, "yaml": 6, "c": 4},
                        "by_tier": {"structural": 34, "text": 86}},
              "edges": {"total": 900}}
    card = repo_card(snap("https://github.com/a/b"), report)
    assert card["languages"] == ["go", "c", "markdown"]
    assert card["language_count"] == 4 and card["edges"] == 900
    assert card["tiers"] == [{"name": "structural", "count": 34}, {"name": "text", "count": 86}]


def test_the_start_page_shows_cards_and_examples(
    make_repo: Callable[..., Path], tmp_path: Path
) -> None:
    config = Config(data_dir=(tmp_path / "data").as_posix())
    db_path = tmp_path / "data" / "codeatlas.db"
    index_repository(str(make_repo({"a.py": "def f():\n    pass\n"}, name="demo")), config, db_path)
    page = TestClient(create_app(db_path, config)).get("/")
    assert page.status_code == 200
    assert "An honest map of any repository" in page.text
    assert "demo" in page.text and "a folder on this machine" in page.text
    assert all(url in page.text for _, _, url in EXAMPLES)


def test_read_only_shows_no_examples_and_no_form(tmp_path: Path) -> None:
    config = Config(data_dir=(tmp_path / "data").as_posix())
    page = TestClient(create_app(tmp_path / "none.db", config, read_only=True)).get("/")
    assert page.status_code == 200
    assert 'action="/index"' not in page.text
    assert not any(url in page.text for _, _, url in EXAMPLES)

