"""The build's recipes keep two rules that wasiverse's checks also keep, each in a file of its own:
the names an operating system leaves in a folder, and the modules the Python snapshot imports
before a run. Each pair is held equal here."""

from __future__ import annotations

import ast
import importlib.util
import re
from pathlib import Path
from types import ModuleType
from typing import Any

from tests_wasiverse._fixtures import REPO_ROOT
from tests_wasiverse.suites import places

LITTER = REPO_ROOT / "scripts" / "litter.py"
START_RECIPE = REPO_ROOT / "recipes" / "reactor_main.c"
CHECKS = REPO_ROOT / "tests_wasiverse" / "test_python_packages_are_built_in.py"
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


def test_a_name_one_side_adds_is_seen(tmp_path: Path) -> None:
    text = LITTER.read_text(encoding="utf-8")
    assert '".apdisk",' in text
    changed = tmp_path / "litter.py"
    changed.write_text(text.replace('".apdisk",', '".apdisk",\n        ".localized",'), "utf-8")
    assert litter_differences(_module(changed), places) == ["the names differ: ['.localized']"]


def preimport(recipe: str) -> tuple[str, ...]:
    """The modules the start recipe's PREIMPORT names, in order."""
    found = re.search(r'^#define PREIMPORT "import ([^"]+)"$', recipe, re.MULTILINE)
    assert found, "the start recipe defines no PREIMPORT"
    return tuple(name.strip() for name in found.group(1).split(","))


def checks_preimport(source: str) -> tuple[str, ...]:
    """The modules the checks expect at a run's start, as their `PREIMPORT` names them."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and [ast.unparse(t) for t in node.targets] == ["PREIMPORT"]:
            value = ast.literal_eval(node.value)
            assert isinstance(value, tuple)
            return value
    raise AssertionError("the checks name no PREIMPORT")


def test_the_snapshot_imports_what_the_checks_expect_at_a_runs_start() -> None:
    recipe = preimport(START_RECIPE.read_text(encoding="utf-8"))
    assert recipe == checks_preimport(CHECKS.read_text(encoding="utf-8"))


def test_a_module_the_recipe_adds_is_seen() -> None:
    text = START_RECIPE.read_text(encoding="utf-8")
    changed = text.replace('_colorize"\n#endif', '_colorize, decimal"\n#endif')
    assert changed != text
    checks = checks_preimport(CHECKS.read_text(encoding="utf-8"))
    assert preimport(changed) == (*checks, "decimal")
