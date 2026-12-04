"""Every machine parses with the same tree-sitter versions (D-68).

A grammar of another version finds different symbols: on Dec 4 the C# grammar 0.24.0, which
CI had installed and the owner's laptop had not, lost a core class of Newtonsoft.Json without
an error. So the parser wheels are pinned in pyproject.toml, and this test fails when the
environment it runs in has other versions, saying how to fix it.
"""

import importlib.metadata
import re
import tomllib
from pathlib import Path

PYPROJECT = Path(__file__).parents[1] / "pyproject.toml"


def pinned() -> dict[str, str]:
    deps = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"]
    found = (re.fullmatch(r"(tree-sitter[\w-]*)==(.+)", d) for d in deps)
    return {m.group(1): m.group(2) for m in found if m}


def test_every_parser_wheel_is_pinned_to_one_version() -> None:
    deps = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["dependencies"]
    parsers = [d for d in deps if d.startswith("tree-sitter")]
    assert parsers and len(pinned()) == len(parsers), "pin each tree-sitter wheel with =="


def test_the_installed_parsers_are_the_pinned_ones() -> None:
    wrong = {name: (importlib.metadata.version(name), version)
             for name, version in pinned().items()
             if importlib.metadata.version(name) != version}
    assert not wrong, (f"installed and pinned versions differ (installed, pinned): {wrong}. "
                       'Run: python -m pip install -e ".[dev]"')
