"""The `host` package a sandboxed Python program imports is held to its record in
`host_api.txt`: each module, each public name, each function's signature, and each class's bases,
public attributes, and public methods. A program's author calls these names, so a change to one is
made on purpose, with its record.

The package runs only inside the sandbox, and it imports the program's own `_host` module and
matplotlib. So its source is read here, not imported.
"""

from __future__ import annotations

import ast
import builtins
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE = REPO_ROOT / "recipes" / "guest" / "host"
RECORD = Path(__file__).resolve().parent / "host_api.txt"


def _module_name(path: Path) -> str:
    return "host" if path.name == "__init__.py" else f"host.{path.stem}"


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
    lines = [f"  {word} {cls.name}({bases})"]
    for node in cls.body:
        for name, value in _assigned(node):
            if not name.startswith("_"):
                shown = ast.unparse(value) if value is not None else ""
                lines.append(f"    {name} = {shown}")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_") or node.name == "__init__":
                lines.append(f"    {_signature(node)}")
    return lines


def _module_lines(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    lines = [f"module {_module_name(path)}"]
    exported = "(none)"
    public: list[str] = []
    exceptions: set[str] = set()
    for node in tree.body:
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
                public.append(f"  {_signature(node)}")
        elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
            public.extend(_class_lines(node, exceptions))
    lines.append(f"  __all__: {exported}")
    return lines + public


def render_host_api() -> str:
    """The public surface of the `host` package, as `host_api.txt` records it."""
    paths = sorted(
        (p for p in PACKAGE.glob("*.py") if not p.name.startswith("_") or p.name == "__init__.py"),
        key=_module_name,
    )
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
