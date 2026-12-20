"""The `host` package a sandboxed Python program imports is held to its record in
`host_api.txt`: each module, each public name, each function's signature, and each class's bases,
public attributes, and public methods. A program's author calls these names, so a change to one is
made on purpose, with its record.

The package runs only inside the sandbox, and it imports the program's own `_host` module and
matplotlib. So its source is read here, not imported. Every module and subpackage whose name has no
leading underscore is read. A public name is any name without one that a module binds at its top,
inside an `if`, `try`, `with`, or loop there too: by assignment, `def`, `class`, or import. A
decorator is part of what it decorates.
"""

from __future__ import annotations

import ast
import builtins
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE = REPO_ROOT / "recipes" / "guest" / "host"
RECORD = Path(__file__).resolve().parent / "host_api.txt"


def _module_name(path: Path) -> str:
    parts = path.relative_to(PACKAGE).with_suffix("").parts
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(("host", *parts))


def _is_public_module(path: Path) -> bool:
    parts = path.relative_to(PACKAGE).parts
    return not any(p.startswith("_") for p in parts[:-1]) and (
        not parts[-1].startswith("_") or parts[-1] == "__init__.py"
    )


def _top_level(body: list[ast.stmt]) -> list[ast.stmt]:
    """A module's statements, with those inside its `if`, `try`, `with`, and loops in line: a
    name bound there is bound at the top too."""
    found: list[ast.stmt] = []
    for node in body:
        if isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While)):
            found += _top_level(node.body) + _top_level(node.orelse)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            found += _top_level(node.body)
        elif isinstance(node, (ast.Try, ast.TryStar)):
            found += _top_level(node.body)
            for handler in node.handlers:
                found += _top_level(handler.body)
            found += _top_level(node.orelse) + _top_level(node.finalbody)
        else:
            found.append(node)
    return found


def _imported(node: ast.stmt) -> list[str]:
    """Each public name an import binds, as the line that binds it."""
    lines = []
    if isinstance(node, ast.Import):
        for alias in node.names:
            bound = alias.asname or alias.name.split(".")[0]
            shown = f" as {alias.asname}" if alias.asname else ""
            if not bound.startswith("_"):
                lines.append(f"import {alias.name}{shown}")
    elif isinstance(node, ast.ImportFrom):
        source = "." * node.level + (node.module or "")
        for alias in node.names:
            bound = alias.asname or alias.name
            shown = f" as {alias.asname}" if alias.asname else ""
            if not bound.startswith("_"):
                lines.append(f"from {source} import {alias.name}{shown}")
    return lines


def _decorated(fn: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef, indent: str) -> list[str]:
    return [f"{indent}@{ast.unparse(d)}" for d in fn.decorator_list]


def _signature(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    kind = "async def" if isinstance(fn, ast.AsyncFunctionDef) else "def"
    returns = f" -> {ast.unparse(fn.returns)}" if fn.returns is not None else ""
    return f"{kind} {fn.name}({ast.unparse(fn.args)}){returns}"


def _assigned(node: ast.stmt) -> list[tuple[str, ast.expr | None]]:
    """The plain names a top-level or class-level assignment binds, with the value bound."""
    if isinstance(node, ast.Assign):
        return [(t.id, node.value) for t in node.targets if isinstance(t, ast.Name)]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [(node.target.id, node.value)]
    return []


def _is_exception(cls: ast.ClassDef, exceptions: set[str]) -> bool:
    """Whether a base is a built-in exception or an exception class of the same module."""
    for base in cls.bases:
        name = ast.unparse(base)
        found = getattr(builtins, name, None)
        if name in exceptions or (isinstance(found, type) and issubclass(found, BaseException)):
            return True
    return False


def _class_lines(cls: ast.ClassDef, exceptions: set[str]) -> list[str]:
    bases = ", ".join(ast.unparse(b) for b in [*cls.bases, *cls.keywords])
    word = "exception" if _is_exception(cls, exceptions) else "class"
    if word == "exception":
        exceptions.add(cls.name)
    lines = [*_decorated(cls, "  "), f"  {word} {cls.name}({bases})"]
    for node in cls.body:
        for name, value in _assigned(node):
            if not name.startswith("_"):
                shown = ast.unparse(value) if value is not None else ""
                lines.append(f"    {name} = {shown}")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_") or node.name == "__init__":
                lines += [*_decorated(node, "    "), f"    {_signature(node)}"]
    return lines


def _module_lines(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    lines = [f"module {_module_name(path)}"]
    exported = "(none)"
    public: list[str] = []
    exceptions: set[str] = set()
    for node in _top_level(tree.body):
        public += [f"  {line}" for line in _imported(node)]
        for name, value in _assigned(node):
            if name == "__all__":
                # A literal list is the module's fixed names; anything else is made at import.
                exported = (
                    ", ".join(ast.literal_eval(value))
                    if isinstance(value, ast.List)
                    else "made at import"
                )
            elif not name.startswith("_"):
                public.append(f"  {name} = {ast.unparse(value) if value is not None else ''}")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_") or node.name in ("__getattr__", "__dir__"):
                public += [*_decorated(node, "  "), f"  {_signature(node)}"]
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            public.extend(_class_lines(node, exceptions))
    lines.append(f"  __all__: {exported}")
    return lines + public


def render_host_api() -> str:
    """The public surface of the `host` package, as `host_api.txt` records it."""
    paths = sorted((p for p in PACKAGE.rglob("*.py") if _is_public_module(p)), key=_module_name)
    lines: list[str] = []
    for path in paths:
        lines.extend(_module_lines(path))
    return "\n".join(lines) + "\n"


def test_the_host_package_matches_its_record() -> None:
    """A change to a name or a signature a program calls is made on purpose, with its record."""
    assert render_host_api() == RECORD.read_text(encoding="utf-8")


def test_every_name_in_a_fixed_all_is_defined() -> None:
    """`from host import *` gives each name its `__all__` lists."""
    for path in PACKAGE.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        defined = {
            name
            for node in tree.body
            for name in (
                [node.name]
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                else [n for n, _ in _assigned(node)]
            )
        }
        for node in tree.body:
            for name, value in _assigned(node):
                if name == "__all__" and isinstance(value, ast.List):
                    missing = sorted(set(ast.literal_eval(value)) - defined)
                    assert missing == [], (path.name, missing)


# The renderer, on altered copies of the package: each kind of public change shows in the record.


def _render_altered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: Callable[[Path], None]
) -> tuple[str, str]:
    """The record of the package as it is, and of a copy `change` alters."""
    before = render_host_api()
    copy = tmp_path / "host"
    shutil.copytree(PACKAGE, copy)
    change(copy)
    monkeypatch.setattr(sys.modules[__name__], "PACKAGE", copy)
    return before, render_host_api()


def _append(path: Path, text: str) -> None:
    path.write_text(path.read_text(encoding="utf-8") + text, encoding="utf-8")


def test_a_new_public_import_shows_in_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before, after = _render_altered(
        tmp_path,
        monkeypatch,
        lambda h: _append(h / "display.py", "\nfrom json import dumps\nimport base64\n"),
    )
    assert after != before
    assert "  from json import dumps\n" in after
    assert "  import base64\n" in after


def test_a_name_bound_inside_try_or_if_shows_in_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    code = (
        "\ntry:\n    from json import loads as parse\nexcept ImportError:\n    parse = None\n"
        "if True:\n    LIMIT = 3\nelse:\n    def fallback():\n        pass\n"
    )
    before, after = _render_altered(
        tmp_path, monkeypatch, lambda h: _append(h / "display.py", code)
    )
    assert after != before
    for line in ("  from json import loads as parse\n", "  parse = None\n", "  LIMIT = 3\n"):
        assert line in after
    assert "  def fallback()\n" in after


def test_a_new_decorator_on_a_public_function_shows_in_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def decorate(h: Path) -> None:
        path = h / "figures.py"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("\ndef show(", "\n@_cached\ndef show("), encoding="utf-8")

    before, after = _render_altered(tmp_path, monkeypatch, decorate)
    assert after != before
    assert "  @_cached\n  def show(*args, **kwargs)\n" in after


def test_a_new_subpackage_shows_in_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def add(h: Path) -> None:
        (h / "extra").mkdir()
        (h / "extra" / "__init__.py").write_text("def ping():\n    pass\n", encoding="utf-8")
        (h / "extra" / "more.py").write_text("PONG = 1\n", encoding="utf-8")

    before, after = _render_altered(tmp_path, monkeypatch, add)
    assert after != before
    assert "module host.extra\n  __all__: (none)\n  def ping()\n" in after
    assert "module host.extra.more\n  __all__: (none)\n  PONG = 1\n" in after


def test_private_names_imports_and_folders_stay_out_of_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def add(h: Path) -> None:
        _append(h / "display.py", "\nimport base64 as _b64\nfrom json import dumps as _dumps\n")
        (h / "_inner").mkdir()
        (h / "_inner" / "__init__.py").write_text("SECRET = 1\n", encoding="utf-8")
        (h / "_helpers.py").write_text("HIDDEN = 1\n", encoding="utf-8")

    before, after = _render_altered(tmp_path, monkeypatch, add)
    assert after == before
