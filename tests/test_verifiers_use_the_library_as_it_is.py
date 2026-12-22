"""The scripts that verify the built programs speak the library's names as they are today.

Those scripts run only when a release builds the programs, so a name the library renamed fails
there and nowhere sooner. This check reads each script without running it. Every `wasiverse.<name>`
it mentions must be a name the library has, and every keyword it passes to one of the library's
callables must be a parameter of that callable.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import wasiverse

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = sorted((REPO_ROOT / "guests").glob("*.py"))


def stale_names(source: str, where: str) -> list[str]:
    """Each use of the library in `source` that the library does not have, as `where:line: why`."""
    tree = ast.parse(source)
    found: list[str] = []
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "wasiverse"
        ):
            continue
        if not hasattr(wasiverse, node.attr):
            found.append(f"{where}:{node.lineno}: wasiverse has no {node.attr}")
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
            continue
        func = node.func
        if not (isinstance(func.value, ast.Name) and func.value.id == "wasiverse"):
            continue
        target = getattr(wasiverse, func.attr, None)
        if target is None:
            continue
        parameters = inspect.signature(target).parameters
        if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
            continue
        for keyword in node.keywords:
            if keyword.arg is not None and keyword.arg not in parameters:
                found.append(
                    f"{where}:{keyword.value.lineno}: wasiverse.{func.attr} takes no {keyword.arg}"
                )
    return found


def test_the_check_finds_a_retired_keyword_and_a_retired_name() -> None:
    source = "import wasiverse\nwasiverse.run_wasm(b'', argv=['x'])\nwasiverse.NoSuchName\n"
    assert stale_names(source, "s") == [
        "s:3: wasiverse has no NoSuchName",
        "s:2: wasiverse.run_wasm takes no argv",
    ]


def test_every_library_name_the_verifiers_use_is_current() -> None:
    assert SCRIPTS, "no verifier script was found"
    found: list[str] = []
    for script in SCRIPTS:
        found += stale_names(script.read_text(encoding="utf-8"), f"guests/{script.name}")
    assert not found, "the verifiers use names the library does not have:\n" + "\n".join(found)
