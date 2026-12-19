"""The shape the Python library's own files keep: no file or function grows past reading in one
sitting, no code branches on the operating system (the native library owns every platform
difference), and no module makes a lock when it is imported, since a lock made then is shared
with a forked child in whatever state the parent left it."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "python" / "wasiverse"
MOST_LINES = 1500
MOST_FUNCTION_LINES = 80
OS_BRANCHES = {("sys", "platform"), ("os", "name"), ("platform", "system")}
LOCKS = {"Lock", "RLock", "Event", "Condition", "Semaphore"}
# The one module that owns the process's state, and remakes it in a forked child.
OWNS_THE_LOCKS = "_process.py"

FILES = sorted(PACKAGE.glob("*.py"))


def test_the_package_has_files_to_judge() -> None:
    assert len(FILES) > 10


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_a_file_and_its_functions_stay_short(path: Path) -> None:
    source = path.read_text(encoding="utf-8")
    assert len(source.splitlines()) <= MOST_LINES
    long = [
        f"{node.name} at line {node.lineno}"
        for node in ast.walk(ast.parse(source, filename=str(path)))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and (node.end_lineno or node.lineno) - node.lineno + 1 > MOST_FUNCTION_LINES
    ]
    assert long == []


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_no_code_branches_on_the_operating_system(path: Path) -> None:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found = [
        f"{node.value.id}.{node.attr} at line {node.lineno}"
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and (node.value.id, node.attr) in OS_BRANCHES
    ]
    assert found == []


@pytest.mark.parametrize(
    "path", [p for p in FILES if p.name != OWNS_THE_LOCKS], ids=lambda p: p.name
)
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
