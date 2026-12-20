"""Python refuses only what it cannot send, and the front door refuses every value.

Python checks that each argument is the kind of thing its option takes: a `str`, a `Grant`, a
mapping of strings, a number that is not negative. It sends the rest to the front door, which
decides whether a value is allowed, in the same words and the same order for every language. A
refusal of either kind comes before any module is loaded or compiled.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import Grant, Mount
from wasiverse.tools import tool

from tests_wasiverse._fixtures import _wasiverse_test_env
from tests_wasiverse._stored_modules import SyncProvider

__all__ = ["_wasiverse_test_env"]

PACKAGE = Path(wasiverse.__file__).resolve().parent
PY_ARGS = ["-c", "pass"]
LIBRARY = "/usr/local/lib"


@tool
def echo(text: str) -> str:
    """Echo the text."""
    return text


def _programs() -> str:
    return ", ".join(sorted(p.name for p in wasiverse.catalog()))


def _refused(call: Callable[[], Any], exc: type[BaseException]) -> BaseException:
    """The refusal of `call`, of exactly the type `exc`, with nothing loaded or compiled."""
    before = wasiverse.stats()
    with pytest.raises(exc) as info:
        call()
    after = wasiverse.stats()
    assert type(info.value) is exc, repr(info.value)
    assert (after["compiled"], after["loaded_from_cache"]) == (
        before["compiled"],
        before["loaded_from_cache"],
    )
    return info.value


def _run(**options: Any) -> Callable[[], Any]:
    return lambda: wasiverse.run("python", PY_ARGS, **options)


def _session(program: str = "python", **options: Any) -> Callable[[], Any]:
    return lambda: wasiverse.open_session(program, **options)


def _rows(tmp: Path) -> list[tuple[str, Callable[[], Any], str]]:
    """Each value the front door refuses for a Python caller, with its words."""
    host = str(tmp)
    provider = SyncProvider({})
    return [
        ("gate without tools", _run(gate=lambda call: True), "gate requires tools"),
        (
            "tools beside a raw host",
            _run(tools=[echo], on_host_call=lambda frame: b""),
            "tools and on_host_call cannot be passed together",
        ),
        (
            "results beside a raw host",
            _run(results=True, on_host_call=lambda frame: b""),
            "results and host cannot be used together: the displays come through the import "
            "that host hands to your function; pass one",
        ),
        (
            "a mount that is not absolute",
            _run(mounts=[Mount(provider, "a")]),
            "mounts[0]: sandbox_path must be absolute, got 'a'",
        ),
        (
            "a mount with a bad part",
            _run(mounts=[Mount(provider, "/a/../b")]),
            "mounts[0]: invalid path '/a/../b'",
        ),
        (
            "an import path entry that is not absolute",
            _run(import_path=["lib"]),
            "import_path[0]: must be absolute, got 'lib'",
        ),
        (
            "an import path entry with a bad part",
            _run(import_path=["/a/../b"]),
            "import_path[0]: invalid path '/a/../b'",
        ),
        (
            "a grant that is not absolute",
            _run(grants=[Grant(host, "lib")]),
            "grants[0]: sandbox_path must be absolute, got 'lib'",
        ),
        ("a grant at /", _run(grants=[Grant(host, "/")]), "grants[0]: '/' is reserved for root"),
        (
            "a grant with a bad part",
            _run(grants=[Grant(host, "/a/../b")]),
            "grants[0]: invalid path '/a/../b'",
        ),
        (
            "a grant of an empty host path",
            _run(grants=[Grant("", "/a")]),
            "grants[0]: the host path is empty",
        ),
        ("an empty root", _run(root=""), "root: the path is empty"),
        (
            "two grants at one path",
            _run(grants=[Grant(host, "/a"), Grant(host, "/a")]),
            "grants[1]: '/a' is already granted by grants[0]",
        ),
        (
            "a mount at a grant's path",
            _run(grants=[Grant(host, "/a")], mounts=[Mount(provider, "/a")]),
            "mounts[0]: '/a' is already granted by grants[0]",
        ),
        (
            "two mounts at one path",
            _run(mounts=[Mount(provider, "/a"), Mount(provider, "/a")]),
            "mounts[1]: '/a' is already mounted by mounts[0]",
        ),
        (
            "a mount at / beside a root",
            _run(root=True, mounts=[Mount(provider, "/")]),
            "mounts[0]: a mount at '/' serves the whole filesystem and cannot be combined with "
            "a root",
        ),
        (
            "an import path served only by a root",
            _run(root=True, import_path=["/lib"]),
            "import_path[0] '/lib' is served by root, which is writable; only a read-only grant "
            "may serve it",
        ),
        (
            "Python's library folder",
            _run(grants=[Grant(host, f"{LIBRARY}/x")]),
            f"mounting the library of 'python' failed: sandbox path '{LIBRARY}/x' is reserved "
            f"for Python's library ({LIBRARY})",
        ),
        (
            "import_path= for an alias",
            lambda: wasiverse.run("jaq", ["."], grants=[Grant(host, "/lib")], import_path=["/lib"]),
            "import_path= is for the Python program alone, not 'jq'",
        ),
        (
            "results= for an alias",
            _session("node", results=True),
            "results= is for the Python program alone, not 'js'",
        ),
        ("an env key with =", _run(env={"A=B": "1"}), "invalid env key 'A=B'"),
        ("an empty env key", _run(env={"": "1"}), "invalid env key ''"),
        (
            "an env key that steers CPython",
            _run(env={"_PYTHON_X": "1"}),
            "env key '_PYTHON_X' is reserved: a name that begins with _PYTHON_ steers CPython's "
            "start",
        ),
        (
            "a NUL in an env key",
            _run(env={"A\0B": "1"}),
            "env: a key must not contain a NUL character",
        ),
        (
            "a NUL in an env value",
            _run(env={"A": "1\0"}),
            "env['A'] must not contain a NUL character",
        ),
        (
            "a NUL in an argument",
            lambda: wasiverse.run("python", ["-c", "pa\0ss"]),
            "args[1] must not contain a NUL character",
        ),
        (
            "a NUL in the working directory",
            _run(root=True, cwd="/a\0"),
            "cwd must not contain a NUL character",
        ),
        (
            "no memory",
            _run(max_memory_bytes=0),
            "max_memory_bytes must be positive, or None for no limit",
        ),
        (
            "memory past 4 GiB",
            _run(max_memory_bytes=(4 << 30) + 1),
            "max_memory_bytes cannot exceed 4 GiB (4294967296)",
        ),
        (
            "no open files",
            _run(max_open_files=0),
            "max_open_files must be positive, or None for no limit",
        ),
        ("no time", _run(timeout_s=0), "timeout must be positive, or None for no limit"),
        (
            "no idle time",
            _session(idle_timeout_s=0),
            "idle_timeout must be positive, or None for no limit",
        ),
        ("no lifetime", _session(lifetime_s=0), "lifetime must be positive, or None for no limit"),
    ]


ROWS = [label for label, _, _ in _rows(Path("/"))]


@pytest.mark.parametrize("label", ROWS)
def test_each_value_is_the_front_doors_refusal_in_its_words(label: str, tmp_path: Path) -> None:
    _, call, words = next(row for row in _rows(tmp_path) if row[0] == label)
    assert str(_refused(call, ValueError)) == words


def test_the_options_python_once_refused_for_every_program_reach_another_program(
    tmp_path: Path,
) -> None:
    """Python's library folder is Python's alone, and so is the flag that turns results on: a
    snapshot of another program may be granted a folder there, and another program takes the
    flag as an argument of its own. With an empty store, each call goes past every refusal of
    its arguments to the program that is not there."""
    empty = tmp_path / "empty"
    empty.mkdir()
    wv = wasiverse.Wasiverse(store=str(empty), cache_dir=False)
    snap = _refused(
        lambda: wv.make_snapshot("js", "1", grants=[Grant(str(tmp_path), f"{LIBRARY}/x")]),
        wasiverse.NotDownloaded,
    )
    assert str(snap) == "js is not downloaded; run 'wasiverse download js' first"
    ran = _refused(lambda: wv.run("jq", ["-Xhost-results", "."]), wasiverse.NotDownloaded)
    assert str(ran) == "jq is not downloaded; run 'wasiverse download jq' first"


@pytest.mark.parametrize("names", [[], "", " , "])
def test_a_download_of_no_names_is_the_front_doors_refusal(names: Any, tmp_path: Path) -> None:
    wv = wasiverse.Wasiverse(store=str(tmp_path / "store"), cache_dir=False)
    refused = _refused(lambda: wv.download(names), wasiverse.UnknownProgram)
    assert str(refused) == f"name a program; the catalog holds {_programs()}"


@pytest.mark.parametrize(
    "call",
    [
        lambda: wasiverse.run("nope", PY_ARGS, max_fuel="lots"),
        lambda: wasiverse.open_session("nope", max_fuel="lots"),
    ],
    ids=["run", "session"],
)
def test_a_wrong_type_is_refused_before_the_program(call: Callable[[], Any]) -> None:
    assert str(_refused(call, TypeError)) == "max_fuel must be an int, not str"


@pytest.mark.parametrize(
    "call",
    [
        lambda: wasiverse.run("nope", PY_ARGS, env={"_PYTHON_X": "1"}),
        lambda: wasiverse.run("nope", PY_ARGS, max_memory_bytes=0),
        lambda: wasiverse.open_session("nope", idle_timeout_s=0),
        lambda: wasiverse.open_session("nope", grants=[Grant("", "a")]),
    ],
    ids=["run env", "run limit", "session idle", "session grant"],
)
def test_the_program_is_refused_before_a_bad_value(call: Callable[[], Any]) -> None:
    refused = _refused(call, wasiverse.UnknownProgram)
    assert str(refused) == f"unknown program 'nope'; the catalog holds {_programs()}"


@pytest.mark.parametrize(
    ("call", "words"),
    [
        (_run(max_memory_bytes=-1), "max_memory_bytes must be >= 0; got -1"),
        (_run(max_open_files=-1), "max_open_files must be >= 0; got -1"),
        (
            _run(max_memory_bytes=2**64),
            f"max_memory_bytes must be at most {2**64 - 1}; got {2**64}",
        ),
        (_run(max_fuel=2**70), f"max_fuel must be at most {2**64 - 1}; got {2**70}"),
        (
            _session(max_open_files=2**64),
            f"max_open_files must be at most {2**64 - 1}; got {2**64}",
        ),
        (_run(timeout_s=-1), "timeout_s must be >= 0; got -1"),
        (_run(timeout_s=float("inf")), "timeout_s must be finite; got inf"),
        (_session(idle_timeout_s=-0.5), "idle_timeout_s must be >= 0; got -0.5"),
        (_session(lifetime_s=float("nan")), "lifetime_s must be finite; got nan"),
        (_run(output_keep="middle"), "output_keep must be 'head' or 'tail'; got 'middle'"),
    ],
    ids=[
        "memory",
        "open files",
        "memory past 64 bits",
        "fuel past 64 bits",
        "open files past 64 bits",
        "deadline",
        "deadline inf",
        "idle",
        "lifetime nan",
        "keep",
    ],
)
def test_python_keeps_what_the_front_doors_types_cannot_hold(
    call: Callable[[], Any], words: str
) -> None:
    assert str(_refused(call, ValueError)) == words


# The names that made Python's own refusals from the catalog, and the comparison of a program's
# name to Python's that decided its own reservations.
GONE = (
    "canonical_program_name",
    "session_program",
    "has_snapshots",
    "programs_with",
    "_unknown_program",
    "refuse_what_python_alone_has",
    "native_check_cwd",
    "reserve_stdlib",
)
IS_PYTHON = re.compile(
    r"""[=!]=\s*["']python3?["']|["']python3?["']\s*[=!]=|in\s*[(\[{]\s*["']python"""
)


def test_no_python_file_decides_from_the_catalog_or_asks_whether_a_program_is_python() -> None:
    files = sorted([*PACKAGE.glob("*.py"), PACKAGE / "_native.pyi"])
    assert len(files) > 10
    found = []
    for path in files:
        text = path.read_text(encoding="utf-8")
        found += [f"{path.name}: {name}" for name in GONE if name in text]
        found += [f"{path.name}: {m.group(0)}" for m in IS_PYTHON.finditer(text)]
    assert found == []
