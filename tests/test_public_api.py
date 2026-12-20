"""The public API of `wasiverse` and `wasiverse.tools` is what their `__all__` names, and it is
held to its record in `public_api.txt`: every name, every signature, the counters `stats()`
reports and the command the distribution installs. Each public name is documented, typed, and
not a private object under a public name."""

from __future__ import annotations

import dataclasses
import enum
import importlib.metadata
import inspect
import subprocess
import sys
import types
import typing
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import wasiverse
import wasiverse.tools as wv_tools
from wasiverse._types import _UNSET

RECORD = Path(__file__).resolve().parent / "public_api.txt"
MODULES = (wasiverse, wv_tools)


def _is_type_alias(obj: Any) -> bool:
    """Whether `obj` is a runtime typing alias (`Literal[...]`, union, or generic alias) rather
    than a class, function, or plain constant."""
    return not isinstance(obj, type) and typing.get_origin(obj) is not None


def _flatten_union(obj: Any) -> list[Any]:
    origin = typing.get_origin(obj)
    if origin in (typing.Union, types.UnionType):
        out: list[Any] = []
        for arg in typing.get_args(obj):
            out.extend(_flatten_union(arg))
        return out
    return [obj]


def _format_type(obj: Any) -> str:
    """Version-independent spelling of a typing alias so the record matches across Python
    versions."""
    origin = typing.get_origin(obj)
    if origin is typing.Literal:
        args = ", ".join(repr(a) for a in typing.get_args(obj))
        return f"Literal[{args}]"
    if origin in (typing.Union, types.UnionType):
        literals: list[Any] = []
        others: list[str] = []
        for arm in _flatten_union(obj):
            if typing.get_origin(arm) is typing.Literal:
                for val in typing.get_args(arm):
                    if val not in literals:
                        literals.append(val)
            else:
                text = _format_type(arm)
                if text not in others:
                    others.append(text)
        parts: list[str] = []
        if literals:
            parts.append(f"Literal[{', '.join(repr(v) for v in literals)}]")
        parts.extend(others)
        return " | ".join(parts)
    if isinstance(obj, type):
        return obj.__name__
    if origin is not None:
        name = getattr(origin, "__name__", str(origin))
        args = ", ".join(_format_type(a) for a in typing.get_args(obj))
        return f"{name}[{args}]"
    return repr(obj)


def _format_default(val: Any) -> str:
    if val is _UNSET:
        return "<unset>"
    if val is inspect.Parameter.empty:
        return ""
    return repr(val)


def _format_signature(obj: Any) -> str:
    parts: list[str] = []
    for p in inspect.signature(obj).parameters.values():
        if p.name == "self":
            continue
        tok = p.name
        if p.kind == inspect.Parameter.VAR_POSITIONAL:
            tok = "*" + tok
        elif p.kind == inspect.Parameter.VAR_KEYWORD:
            tok = "**" + tok
        elif p.kind == inspect.Parameter.KEYWORD_ONLY:
            tok = f"kw:{tok}"
        if p.default is not inspect.Parameter.empty:
            tok = f"{tok}={_format_default(p.default)}"
        parts.append(tok)
    return "(" + ", ".join(parts) + ")"


def _symbol_lines(name: str, obj: Any) -> list[str]:
    if dataclasses.is_dataclass(obj) and isinstance(obj, type):
        frozen = "frozen" if obj.__dataclass_params__.frozen else "mutable"  # type: ignore[attr-defined]
        fields = [f.name for f in dataclasses.fields(obj) if not f.name.startswith("_")]
        return [f"  dataclass {name} ({frozen}): {', '.join(fields)}"]
    if isinstance(obj, type) and issubclass(obj, enum.Enum):
        members = ", ".join(f"{m.name}={int(m.value)}" for m in obj)
        return [f"  enum {name}({obj.__mro__[1].__name__}): {members}"]
    if isinstance(obj, type) and issubclass(obj, BaseException):
        return [f"  exception {name}({obj.__mro__[1].__name__})"]
    if isinstance(obj, type):
        lines = [f"  class {name}"]
        if not getattr(obj, "_is_protocol", False):
            lines.append(f"    __init__{_format_signature(obj.__init__)}")
        for mname in sorted(vars(obj)):
            if mname.startswith("_"):
                continue
            member = getattr(obj, mname)
            if callable(member):
                lines.append(f"    def {mname}{_format_signature(member)}")
        return lines
    if _is_type_alias(obj):
        return [f"  type {name} = {_format_type(obj)}"]
    if callable(obj):
        kind = "async def" if inspect.iscoroutinefunction(obj) else "def"
        return [f"  {kind} {name}{_format_signature(obj)}"]
    return [f"  const {name} = {obj!r}"]


def render_public_api() -> str:
    """The public surface of `wasiverse` and `wasiverse.tools`, as `public_api.txt` records it."""
    lines: list[str] = ["module wasiverse", "exports:"]
    for name in sorted(wasiverse.__all__):
        lines.extend(_symbol_lines(name, getattr(wasiverse, name)))
    lines.append("stats_keys:")
    lines.extend(f"  {k}" for k in sorted(wasiverse.stats().keys()))
    lines.append("module wasiverse.tools")
    for name in sorted(wv_tools.__all__):
        lines.extend(_symbol_lines(name, getattr(wv_tools, name)))
    # The distribution installs one command, the native `wasiverse` binary in its scripts folder,
    # and no Python entry point; `python -m wasiverse` runs that same binary.
    dist = importlib.metadata.distribution("wasiverse")
    lines.append("distribution wasiverse")
    entry_points = sorted(f"{ep.group}:{ep.name}" for ep in dist.entry_points)
    lines.append(f"  entry_points: {' '.join(entry_points) or '(none)'}")
    # The installer records the scripts folder relative to site-packages; the package's own files
    # and the metadata folder are the only other rows.
    commands = sorted(
        f.stem
        for f in dist.files or []
        if f.parts[0] != "wasiverse" and not f.parts[0].endswith(".dist-info")
    )
    lines.append(f"  commands: {' '.join(commands) or '(none)'}")
    return "\n".join(lines) + "\n"


def test_the_public_api_matches_its_record() -> None:
    """A change to a public name or signature is made on purpose, with its record."""
    assert render_public_api() == RECORD.read_text(encoding="utf-8")


def test_the_installed_package_has_no_public_module_beyond_its_record() -> None:
    """A module a user can import by a public name is public, so the record names every one.
    `__main__` only starts the command."""
    folder = Path(wasiverse.__file__).parent
    found = {"wasiverse"} | {
        f"wasiverse.{p.stem if p.suffix == '.py' else p.name}"
        for p in folder.iterdir()
        if not p.name.startswith("_")
        and (p.suffix == ".py" or (p.is_dir() and (p / "__init__.py").is_file()))
    }
    recorded = {
        line.removeprefix("module ")
        for line in RECORD.read_text(encoding="utf-8").splitlines()
        if line.startswith("module ")
    }
    assert sorted(found) == sorted(recorded)


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_a_star_import_gives_exactly_the_sorted_all(module: ModuleType) -> None:
    names = list(module.__all__)
    assert names == sorted(names)
    assert len(names) == len(set(names))
    assert [n for n in names if n.startswith("_")] == []
    assert [n for n in names if not hasattr(module, n)] == []
    star: dict[str, Any] = {}
    exec(f"from {module.__name__} import *", star)
    star.pop("__builtins__", None)
    assert sorted(star) == names


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_no_public_name_is_a_private_object(module: ModuleType) -> None:
    """A name exported under a public name is not a private object of the library's own, as
    `_UNSET` exported as `UNSET` would be."""
    private = [
        n
        for n in module.__all__
        if str(getattr(getattr(module, n), "__name__", "")).startswith("_")
    ]
    assert private == []


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_every_public_name_has_a_docstring_of_its_own(module: ModuleType) -> None:
    """A class's docstring is its own, not one it inherits from its base."""
    missing = []
    for n in module.__all__:
        obj = getattr(module, n)
        if not callable(obj) or _is_type_alias(obj):
            continue
        doc = obj.__dict__.get("__doc__") if isinstance(obj, type) else obj.__doc__
        if not (doc or "").strip():
            missing.append(n)
    assert missing == []


def _callables(module: ModuleType) -> list[tuple[str, Any]]:
    found: list[tuple[str, Any]] = []
    for n in module.__all__:
        obj = getattr(module, n)
        if isinstance(obj, type):
            found.append((n, obj.__init__))
            found += [
                (f"{n}.{m}", v)
                for m, v in vars(obj).items()
                if not m.startswith("_") and inspect.isfunction(v)
            ]
        elif inspect.isfunction(obj):
            found.append((n, obj))
    return found


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_every_public_annotation_resolves(module: ModuleType) -> None:
    """`typing.get_type_hints` reads every public signature and dataclass, as a type checker or
    a framework that reads annotations at run time does."""
    failed = []
    for name, obj in _callables(module):
        try:
            typing.get_type_hints(obj)
        except Exception as e:
            failed.append(f"{name}: {e!r}")
    for n in module.__all__:
        obj = getattr(module, n)
        if dataclasses.is_dataclass(obj) and isinstance(obj, type):
            try:
                typing.get_type_hints(obj)
            except Exception as e:
                failed.append(f"{n}: {e!r}")
    assert failed == []


def test_the_installed_package_says_it_is_typed() -> None:
    assert (Path(wasiverse.__file__).parent / "py.typed").is_file()


@pytest.mark.parametrize(
    ("cls", "how"),
    [(wasiverse.Snapshot, "make_snapshot"), (wasiverse.Session, "open_session")],
    ids=lambda v: v if isinstance(v, str) else v.__name__,
)
def test_a_class_only_the_library_makes_refuses_a_direct_call(cls: type, how: str) -> None:
    """A snapshot and a session come from the library, which makes each through a private path;
    a direct call says where to get one, whatever it is given."""
    for args in [(), ("python",), (object(),)]:
        with pytest.raises(TypeError, match=how):
            cls(*args)
    with pytest.raises(TypeError, match=how):
        cls("python", timeout_s=1)


def test_word_types_are_public_and_check_under_mypy_strict(tmp_path: Path) -> None:
    """The five word type aliases are exported from `wasiverse`, `SessionEnded.reason` is typed
    as `SessionEnd`, and caller code annotating with all five passes `mypy --strict`."""
    names = ("StopReason", "SessionEnd", "ShutdownOutcome", "RefusedAt", "RefusedCause")
    for name in names:
        assert name in wasiverse.__all__, name
        assert hasattr(wasiverse, name), name
    assert typing.get_type_hints(wasiverse.SessionEnded.__init__)["reason"] == wasiverse.SessionEnd

    good = tmp_path / "good_words.py"
    good.write_text(
        "\n".join(
            [
                "from wasiverse import (",
                "    RefusedAt,",
                "    RefusedCause,",
                "    SessionEnd,",
                "    SessionEnded,",
                "    ShutdownOutcome,",
                "    StopReason,",
                ")",
                "",
                'stop: StopReason = "timeout"',
                'end: SessionEnd = "closed"',
                'outcome: ShutdownOutcome = "finished"',
                'at: RefusedAt = "call"',
                'cause: RefusedCause = "read-only"',
                "",
                "def take(err: SessionEnded) -> SessionEnd:",
                "    reason: SessionEnd = err.reason",
                "    return reason",
                "",
                "def describe(",
                "    a: RefusedAt, c: RefusedCause, o: ShutdownOutcome, s: StopReason",
                ") -> str:",
                '    return f"{a}:{c}:{o}:{s}:{end}"',
                "",
            ]
        ),
        encoding="utf-8",
    )
    cache_dir = str(tmp_path / ".mypy_cache")
    checked = subprocess.run(
        [sys.executable, "-m", "mypy", "--strict", "--cache-dir", cache_dir, str(good)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr

    bad = tmp_path / "bad_words.py"
    bad.write_text(
        'from wasiverse import ShutdownOutcome\noutcome: ShutdownOutcome = "bogus"\n',
        encoding="utf-8",
    )
    refused = subprocess.run(
        [sys.executable, "-m", "mypy", "--strict", "--cache-dir", cache_dir, str(bad)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert refused.returncode != 0, refused.stdout + refused.stderr
    assert "Incompatible types" in refused.stdout, refused.stdout + refused.stderr
