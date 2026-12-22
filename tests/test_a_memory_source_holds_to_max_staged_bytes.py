"""The memory mounts of a run or a session hold at most `max_staged_bytes` together: their
starting files, read-only or writable, and the program's writes.

A write past the limit fails with EFBIG. Starting files at the limit are taken, and starting
files past it are refused before the run, with words that name the mount, the limit, and the
sizes. The program, `memory_budget.wat`, is shared with the Node and Rust checks: it sets the
sizes of files in `/m` from a script and writes each change's errno as one byte.
"""

from __future__ import annotations

import copy
import hashlib
from pathlib import Path
from typing import Any

import pytest
import wasiverse
import wasmtime
from wasiverse import MemorySource, Mount, _artifacts

from tests._embedding_cases import MemoryProvider
from tests._fixtures import REPO_ROOT, _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

PROGRAM = bytes(
    wasmtime.wat2wasm(
        (
            REPO_ROOT / "crates" / "wasiverse-node" / "test" / "fixtures" / "memory_budget.wat"
        ).read_text(encoding="utf-8")
    )
)
LIMIT = 1000
# The errnos as WASI numbers them, which the program writes.
EFBIG = bytes([22])
# A read-only mount refuses a create with EPERM.
EPERM = bytes([63])


def _mount(files: dict[str, bytes], at: str = "/m", *, writable: bool = True) -> Mount:
    return Mount(MemorySource(files), at, writable=writable)


def _run(script: str, mounts: list[Mount], limit: int | None = LIMIT) -> bytes:
    done = wasiverse.run_wasm(PROGRAM, ["budget", script], mounts=mounts, max_staged_bytes=limit)
    assert done.exit_code == 0, done.stderr
    return done.stdout


def test_a_write_past_the_limit_fails_with_efbig() -> None:
    assert _run("a6b6", [_mount({})]) == b"\0" + EFBIG


def test_with_no_limit_given_the_default_binds_the_memory_mounts() -> None:
    # The default is the smaller of max_memory_bytes and 64 MiB, so a small memory limit makes
    # a small one here: a write of 100 bytes fits beside starting files 200 bytes under it, starting
    # files at it leave no room, and one byte more is refused.
    small = 2 * 65536
    for size, held in [(small - 200, b"\0"), (small, EFBIG)]:
        done = wasiverse.run_wasm(
            PROGRAM, ["budget", "a1"], mounts=[_mount({"s": b"x" * size})], max_memory_bytes=small
        )
        assert done.stdout == held, size
    with pytest.raises(ValueError) as info:
        wasiverse.run_wasm(
            PROGRAM, ["budget"], mounts=[_mount({"s": b"x" * (small + 1)})], max_memory_bytes=small
        )
    assert str(info.value) == (
        "mounts[0] at '/m': its starting files hold 131073 bytes, more than the 131072 that "
        "max_staged_bytes allows"
    )


def test_starting_files_at_the_limit_are_taken_and_leave_no_room() -> None:
    for writable in (True, False):
        mount = _mount({"s": b"x" * LIMIT}, writable=writable)
        out = _run("a1", [mount])
        assert out == (EFBIG if writable else EPERM), writable


def _refused(mounts: list[Mount]) -> str:
    before = wasiverse.stats()
    with pytest.raises(ValueError) as info:
        wasiverse.run_wasm(PROGRAM, ["budget", "a1"], mounts=mounts, max_staged_bytes=LIMIT)
    assert wasiverse.stats()["compiled"] == before["compiled"]
    return str(info.value)


def test_starting_files_past_the_limit_are_refused_before_the_run() -> None:
    for writable in (True, False):
        words = _refused([_mount({"s": b"x" * (LIMIT + 1)}, writable=writable)])
        assert words == (
            "mounts[0] at '/m': its starting files hold 1001 bytes, more than the 1000 that "
            "max_staged_bytes allows"
        )


def test_two_memory_mounts_share_the_limit() -> None:
    half = b"x" * (LIMIT // 2)
    assert _run("", [_mount({"s": half}), _mount({"s": half}, "/n")]) == b""
    words = _refused([_mount({"s": half}, writable=False), _mount({"s": half + b"x"}, "/n")])
    assert words == (
        "mounts[1] at '/n': its starting files hold 501 bytes, and 1001 with those of the "
        "memory mounts before it, more than the 1000 that max_staged_bytes allows"
    )
    # The program's writes to one mount leave less room in the other.
    assert _run("a6", [_mount({"s": b"x" * 400}, "/n"), _mount({})]) == b"\0"
    assert _run("a7", [_mount({"s": b"x" * 400}, "/n"), _mount({})]) == EFBIG


@pytest.fixture
def budget_program(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A program of the catalog, `budget`, whose session runs the shared program."""
    cat = _artifacts._catalog()
    tag = cat.default_tag
    (tmp_path / tag).mkdir()
    (tmp_path / tag / "budget.wasm").write_bytes(PROGRAM)
    sha = hashlib.sha256(PROGRAM).hexdigest()
    entry = {
        "name": "budget",
        "aliases": [],
        "tier": 3,
        "version": "1.0",
        "license": "MIT",
        "description": "a program written for these checks",
        "exec_model": "command",
        "tools": False,
        "sessions": True,
        "snapshots": False,
        "files": [
            {"role": "plain", "local_path": "budget.wasm", "sha256": sha},
            {"role": "reactor", "local_path": "budget.wasm", "sha256": sha},
        ],
    }
    by_name = {**cat.by_name, "budget": entry}
    added = cat._replace(programs=[*copy.deepcopy(cat.programs), entry], by_name=by_name)
    monkeypatch.setattr(_artifacts, "_catalog", lambda: added)
    monkeypatch.setenv("WASIVERSE_STORE", str(tmp_path))


def test_a_session_holds_its_writes_to_the_limit_across_turns(budget_program: Any) -> None:
    with wasiverse.open_session("budget", mounts=[_mount({})], max_staged_bytes=LIMIT) as s:
        turns = [s.run(script).stdout for script in ["a6", "b6", "a0", "b6"]]
    # The second turn finds the first's 600 bytes still held, and the room comes back when the
    # third turn empties the file.
    assert turns == [b"\0", EFBIG, b"\0", b"\0"]
    with pytest.raises(ValueError, match="more than the 1000 that max_staged_bytes allows"):
        wasiverse.open_session(
            "budget", mounts=[_mount({"s": b"x" * (LIMIT + 1)})], max_staged_bytes=LIMIT
        )


@pytest.mark.parametrize(
    ("value", "error", "words"),
    [
        (-1, ValueError, "max_staged_bytes must be >= 0; got -1"),
        ("10", TypeError, "max_staged_bytes must be an int, not str"),
        (True, TypeError, "max_staged_bytes must be an int, not bool"),
    ],
)
def test_max_staged_bytes_is_refused_as_the_other_limits_are(
    value: object, error: type[Exception], words: str
) -> None:
    with pytest.raises(error) as caught:
        wasiverse.run("python", ["-c", "pass"], max_staged_bytes=value)  # type: ignore[arg-type]
    assert str(caught.value) == words


def test_a_write_past_max_staged_bytes_is_refused_on_a_provider_mount(
    artifacts_ready: Path,
) -> None:
    source = MemoryProvider()
    done = wasiverse.run(
        "python",
        [
            "-c",
            "import errno\n"
            "try:\n"
            "    with open('/m/a.bin', 'wb', buffering=0) as f:\n"
            "        f.write(b'x' * 4096)\n"
            "    print('kept')\n"
            "except OSError as e:\n"
            "    print('refused', errno.errorcode[e.errno])\n",
        ],
        mounts=[Mount(source, "/m", writable=True)],
        max_staged_bytes=1024,
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout == b"refused EFBIG\n"
    assert "/a.bin" not in source.tree or source.tree["/a.bin"] == b""


def test_a_mount_names_what_its_source_serves() -> None:
    class Handles:
        """A source that answers by open handle: having `read_at` is what marks it."""

        def read_at(self, handle: int, offset: int, max_bytes: int) -> bytes:
            return b""

    assert Mount(MemoryProvider(), "/m").kind == "paths"
    assert Mount(Handles(), "/h").kind == "handles"
