"""No page a user reads and no public docstring names a private object of wasiverse's.

A name that starts with an underscore, such as `wasiverse._process`, is wasiverse's own and may
change in any release. So no page under `docs/wasiverse/` names one, and no docstring a user
reaches through `help()` does: the package's and `wasiverse.tools`'s, each name either lists in
its `__all__`, and each public method and property of a class among them.
"""

from __future__ import annotations

import inspect
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import wasiverse
import wasiverse.tools

REPO_ROOT = Path(__file__).resolve().parent.parent
PAGES = "docs/wasiverse/"
PRIVATE = re.compile(r"\bwasiverse\._\w+")


def private_names(text: str) -> list[str]:
    """Each private wasiverse name `text` holds, in order."""
    return PRIVATE.findall(text)


def _pages() -> list[str]:
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", PAGES],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    return sorted(p for p in listed.split("\0") if p.endswith(".md"))


def _docstrings(modules: tuple[ModuleType, ...]) -> Iterator[tuple[str, str]]:
    """Each public docstring, with the name a user reaches it by."""
    for module in modules:
        yield module.__name__, inspect.getdoc(module) or ""
        for name in module.__all__:
            obj = getattr(module, name)
            where = f"{module.__name__}.{name}"
            yield where, inspect.getdoc(obj) or ""
            if not inspect.isclass(obj):
                continue
            for attr, value in vars(obj).items():
                if attr.startswith("_") and attr != "__init__":
                    continue
                if isinstance(value, (staticmethod, classmethod)):
                    value = value.__func__
                yield f"{where}.{attr}", inspect.getdoc(value) or ""


def test_no_page_names_a_private_object() -> None:
    pages = _pages()
    assert f"{PAGES}index.md" in pages
    found = {
        page: names
        for page in pages
        if (names := private_names((REPO_ROOT / page).read_text(encoding="utf-8")))
    }
    assert found == {}


def test_no_public_docstring_names_a_private_object() -> None:
    docs = dict(_docstrings((wasiverse, wasiverse.tools)))
    assert "wasiverse.Session.close" in docs
    found = {where: names for where, doc in docs.items() if (names := private_names(doc))}
    assert found == {}


def test_a_private_name_is_found_and_a_public_one_is_not() -> None:
    text = "Call `wasiverse.run`, not `wasiverse._run.run` or wasiverse._native.\n"
    assert private_names(text) == ["wasiverse._run", "wasiverse._native"]
    assert private_names("wasiverse.Session and my_wasiverse.thing") == []
