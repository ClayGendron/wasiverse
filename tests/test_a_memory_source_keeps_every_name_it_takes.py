"""A memory source refuses, when it is made, any name whose file it would lose.

The rows of `conformance/memory_sources.json` are the same in Python, Node, and Rust. A name
that holds is kept in its normal form, and a refused one is named in the refusal. A name whose
path in the sandbox is too long for a program to open is refused when a run starts with it
mounted. A program opens and reads the longest names that hold. A source copies what it is
given, once, so a caller's change after it is made never reaches a mount.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import wasiverse
import wasmtime
from wasiverse import MemorySource, Mount

from tests._fixtures import REPO_ROOT, _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

ROWS: list[dict[str, Any]] = json.loads(
    (REPO_ROOT / "conformance" / "memory_sources.json").read_text(encoding="utf-8")
)["rows"]
# The shared program that opens the file its argument names in `/m` and writes its bytes, or
# exits with the errno.
READ_NAMED = bytes(
    wasmtime.wat2wasm(
        (
            REPO_ROOT / "crates" / "wasiverse-node" / "test" / "fixtures" / "read_named.wat"
        ).read_text(encoding="utf-8")
    )
)


def _spelt(row: dict[str, Any], text: str) -> str:
    """A row's text as a caller gives it: a row marked `escaped` spells it as JSON escapes."""
    return str(json.loads(f'"{text}"')) if row.get("escaped") else text


@pytest.mark.parametrize("row", ROWS, ids=[r["id"] for r in ROWS])
def test_each_row_holds_or_is_refused_by_name(row: dict[str, Any]) -> None:
    files = {_spelt(row, key): _spelt(row, text) for key, text in row["files"].items()}
    dirs = [_spelt(row, d) for d in row["dirs"]]
    if "refused" in row:
        with pytest.raises(ValueError) as info:
            MemorySource(files, dirs=dirs)
        assert str(info.value) == f"a MemorySource's {row['refused']}"
        return
    source = MemorySource(files, dirs=dirs)
    if "refused_at_start" in row:
        with pytest.raises(ValueError) as info:
            wasiverse.run_wasm(READ_NAMED, ["read"], mounts=[Mount(source, row["at"])])
        assert str(info.value) == row["refused_at_start"]
        return
    keeps = row["keeps"]
    assert dict(source.files) == {
        _spelt(row, k): _spelt(row, v).encode() for k, v in keeps["files"].items()
    }
    assert source.dirs == tuple(_spelt(row, d) for d in keeps["dirs"])
    for name, text in row.get("opens", {}).items():
        done = wasiverse.run_wasm(
            READ_NAMED, ["read", _spelt(row, name)], mounts=[Mount(source, row["at"])]
        )
        assert (done.exit_code, done.stdout) == (0, _spelt(row, text).encode()), name[:40]


def test_content_is_bytes_or_text_and_anything_else_is_refused_by_name() -> None:
    held = MemorySource({"b": b"1", "a": bytearray(b"2"), "m": memoryview(b"3"), "t": "\u00e9"})
    assert dict(held.files) == {"b": b"1", "a": b"2", "m": b"3", "t": "\u00e9".encode()}
    for value, kind in [(1, "int"), (None, "NoneType"), ([1], "list")]:
        with pytest.raises(TypeError) as info:
            MemorySource({"a/b": value})
        assert str(info.value) == f'a MemorySource\'s file "a/b" must be bytes or text, not {kind}'


# Python alone has text that spells a character as two surrogates, or a byte as one, as
# `os.fsdecode` does for a name on disk that is not UTF-8.
@pytest.mark.parametrize(
    ("text", "holds"),
    [
        ("\ud83d\ude00", "a surrogate pair, where text holds the one character it stands for"),
        ("a\ud83d\udc80b", "a surrogate pair, where text holds the one character it stands for"),
        ("caf\udce9", "the byte 0xe9, which is not UTF-8"),
        ("x\udc80\ud800", "the byte 0x80, which is not UTF-8"),
    ],
)
def test_text_python_alone_can_hold_is_refused_for_what_it_is(text: str, holds: str) -> None:
    spelt = "".join(c if c.isascii() else f"\\u{ord(c):04x}" for c in text)
    with pytest.raises(ValueError) as info:
        MemorySource({text: b"1"})
    assert str(info.value) == f'a MemorySource\'s file "{spelt}" holds {holds}'
    with pytest.raises(ValueError) as info:
        MemorySource({}, dirs=[text])
    assert str(info.value) == f'a MemorySource\'s folder "{spelt}" holds {holds}'
    with pytest.raises(ValueError) as info:
        MemorySource({"t": text})
    assert str(info.value) == f'a MemorySource\'s file "t" is text with {holds}'


def test_a_memoryview_let_go_of_is_refused_by_the_files_name() -> None:
    view = memoryview(b"bytes")
    view.release()
    with pytest.raises(ValueError) as info:
        MemorySource({"ok": b"1", "gone": view})
    assert str(info.value) == 'a MemorySource\'s file "gone" is a memoryview that was released'


def test_a_change_to_what_the_caller_gave_never_reaches_the_source() -> None:
    data = bytearray(b"before")
    files: dict[str, Any] = {"f": data}
    dirs = ["d"]
    source = MemorySource(files, dirs=dirs)
    data[:] = b"after!"
    files["g"] = b"new"
    dirs.append("e")
    assert dict(source.files) == {"f": b"before"}
    assert source.dirs == ("d",)


def test_a_mount_serves_the_names_in_their_normal_form(artifacts_ready: Any) -> None:
    source = MemorySource({"/top.txt": b"t", "sub/in.txt": "i"}, dirs=["/empty/"])
    code = (
        "import os\n"
        "print(sorted(os.listdir('/m')), os.listdir('/m/empty'))\n"
        "print(open('/m/top.txt').read(), open('/m/sub/in.txt').read())\n"
    )
    done = wasiverse.run("python", ["-c", code], mounts=[Mount(source, "/m")])
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout.decode().splitlines() == ["['empty', 'sub', 'top.txt'] []", "t i"]


ODD = [
    "\ud800",
    "\ud800a",
    "a\ud800",
    "\udc00",
    "a\udfff",
    "\0",
    "a\0b",
    "/",
    "\\",
    "..",
    "",
    "x" * 65536,
    "123",
    "0",
    "__proto__",
    "constructor",
    "toString",
    "valueOf",
    "a\u2028b",
]


def test_odd_names_and_texts_are_taken_or_refused_by_name() -> None:
    """Each is taken, or refused when the source is made with words that can be printed, and a
    run with the ones taken sends them, never failing to encode them."""
    taken: dict[str, tuple[str, MemorySource]] = {}
    for key in ODD:
        for text in ODD:
            try:
                source = MemorySource({key: text})
            except ValueError as err:
                assert str(err).startswith("a MemorySource's "), str(err)[:80]
                str(err).encode("utf-8")
                continue
            taken.setdefault(key, (text, source))
    assert list(taken) == [
        "123",
        "0",
        "__proto__",
        "constructor",
        "toString",
        "valueOf",
        "a\u2028b",
    ]
    for key, (text, source) in taken.items():
        done = wasiverse.run_wasm(READ_NAMED, ["read", key], mounts=[Mount(source, "/m")])
        assert (done.exit_code, done.stdout) == (0, text.encode()), key
    for folder in ODD:
        try:
            made = MemorySource({}, dirs=[folder])
        except ValueError as err:
            assert str(err).startswith("a MemorySource's folder "), str(err)[:80]
            str(err).encode("utf-8")
            continue
        done = wasiverse.run_wasm(READ_NAMED, ["read", folder], mounts=[Mount(made, "/m")])
        assert done.exit_code != 0, folder
