"""No test starts a second WebAssembly engine in the process the tests share."""

from __future__ import annotations

import ast
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Each of these starts the other engine, or needs one that was started.
STARTS_AN_ENGINE = {"Engine", "Store", "Module", "Linker", "Instance", "Config"}


def engine_starts(source: str) -> list[int]:
    """The lines of `source` that start the `wasmtime` package's engine in this process. A
    script held in a string runs in a child, so it does not count."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "wasmtime"
            and node.attr in STARTS_AN_ENGINE
        ):
            found.append(node.lineno)
        if isinstance(node, ast.ImportFrom) and node.module == "wasmtime":
            found += [node.lineno for a in node.names if a.name in STARTS_AN_ENGINE]
    return sorted(set(found))


def test_a_second_engine_is_seen_in_code_and_not_in_a_childs_script() -> None:
    assert engine_starts("import wasmtime\ne = wasmtime.Engine()\n") == [2]
    assert engine_starts("from wasmtime import Store\n") == [1]
    assert engine_starts("import wasmtime\nb = wasmtime.wat2wasm('(module)')\n") == []
    assert engine_starts("CHILD = '''import wasmtime\\ne = wasmtime.Engine()'''\n") == []


def test_no_test_starts_a_second_engine_in_the_shared_process() -> None:
    """Another engine takes the process's fault handlers when it starts. Wasiverse then refuses
    every later run in that process, so one such test would fail the tests that follow it on
    the same worker. A test that needs the other engine runs it in a child."""
    found = {
        path.relative_to(HERE).as_posix(): lines
        for path in sorted(HERE.rglob("*.py"))
        if "suites/in_sandbox" not in path.as_posix()
        and (lines := engine_starts(path.read_text(encoding="utf-8")))
    }
    assert found == {}
