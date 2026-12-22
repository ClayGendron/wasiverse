"""No module of the Python library makes a lock when it is imported: a lock made then is shared
with a forked child in whatever state the parent left it."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "python" / "wasiverse"
LOCKS = {"Lock", "RLock", "Event", "Condition", "Semaphore"}
# The one module that owns the process's state, and remakes it in a forked child.
OWNS_THE_LOCKS = "_process.py"

FILES = sorted(p for p in PACKAGE.glob("*.py") if p.name != OWNS_THE_LOCKS)


def test_the_package_has_files_to_judge() -> None:
    assert len(FILES) > 10


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_no_module_makes_a_lock_when_it_is_imported(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = []
    for statement in tree.body:
        if not isinstance(statement, (ast.Assign, ast.AnnAssign)) or statement.value is None:
            continue
        for node in ast.walk(statement.value):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "threading"
                and node.func.attr in LOCKS
            ):
                found.append(f"threading.{node.func.attr} at line {node.lineno}")
    assert found == []
