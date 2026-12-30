"""The build's recipes keep two rules that wasiverse's checks also keep, each in a file of its own:
the names an operating system leaves in a folder, and the modules the Python snapshot imports
before a run. Each pair is held equal here."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import ModuleType
from typing import Any

from tests._fixtures import REPO_ROOT
from tests.suites import places
from tests.test_python_packages_are_built_in import PREIMPORT

LITTER = REPO_ROOT / "scripts" / "litter.py"
START_RECIPE = REPO_ROOT / "recipes" / "reactor_main.c"
# Names to judge both rules on, beside each listed name: the prefix rule, a path, and near misses.
SAMPLES = ("._x", "x", "Icon", "a/.DS_Store/b", "a\\._b", ".ds_store", "Thumbs.db.txt")


def _module(path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def litter_differences(build: Any, checks: Any) -> list[str]:
    """Each way the build's litter rule differs from the checks'."""
    found = []
    if build.OS_LITTER != checks.OS_LITTER:
        found.append(f"the names differ: {sorted(build.OS_LITTER ^ checks.OS_LITTER)}")
    for name in (*sorted(checks.OS_LITTER), *SAMPLES):
        if build.is_litter(name) != checks.is_litter(name):
            found.append(f"is_litter({name!r})")
        if build.has_litter(name) != checks.has_litter(name):
            found.append(f"has_litter({name!r})")
    return found


def test_the_build_and_the_suites_name_the_same_litter() -> None:
    assert litter_differences(_module(LITTER), places) == []


def preimport(recipe: str) -> tuple[str, ...]:
    """The modules the start recipe's PREIMPORT names, in order."""
    found = re.search(r'^#define PREIMPORT((?: \\\n +"[^"]+")+)$', recipe, re.MULTILINE)
    assert found, "the start recipe defines no PREIMPORT"
    statement = "".join(re.findall(r'"([^"]+)"', found.group(1)))
    return tuple(name.strip() for name in statement.removeprefix("import ").split(","))


def test_the_snapshot_imports_what_the_checks_expect_at_a_runs_start() -> None:
    recipe = preimport(START_RECIPE.read_text(encoding="utf-8"))
    assert recipe == PREIMPORT
