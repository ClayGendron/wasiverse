"""A program that reads a provider's file in small pieces gets each byte right, and a mount served
by path is asked for a long piece at a time, so the caller's code is not called for each one.
"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import _mounts

from tests._embedding_cases import MemoryProvider
from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests.test_grants_and_mounts import _RenamingHandles

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

LONG = bytes(i * 7 % 251 for i in range(600_000))
READ = """
import hashlib, os
f = os.open("/m/long.bin", os.O_RDONLY)
whole = hashlib.sha256()
while piece := os.read(f, 4096):
    assert os.fstat(f).st_size == 600_000
    whole.update(piece)
assert os.lseek(f, -5, os.SEEK_END) == 599_995 and len(os.read(f, 4096)) == 5
assert os.pread(f, 10, 700_000) == b""
print(whole.hexdigest())
"""


def asked(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The number of bytes of each read the library's half in Python is asked for, as it comes."""
    sizes: list[int] = []
    own = _mounts._PathMountAdapter._read_at

    def counted(self: Any, seq: int, req: dict[str, Any]) -> dict[str, Any]:
        sizes.append(req["max_bytes"])
        return own(self, seq, req)

    monkeypatch.setattr(_mounts._PathMountAdapter, "_read_at", counted)
    return sizes


@pytest.mark.parametrize("how", ["run", "run_async", "session"])
def test_a_file_served_by_path_is_asked_for_once(
    how: str, monkeypatch: pytest.MonkeyPatch, artifacts_ready: Path
) -> None:
    sizes = asked(monkeypatch)
    mounts = [wasiverse.Mount(MemoryProvider({"/long.bin": LONG}), "/m")]
    if how == "run":
        done = wasiverse.run("python", ["-c", READ], mounts=mounts)
    elif how == "run_async":
        done = asyncio.run(wasiverse.run_async("python", ["-c", READ], mounts=mounts))
    else:
        with wasiverse.open_session("python", mounts=mounts) as session:
            done = session.run(READ)
    assert (done.stdout.decode().strip(), done.stderr) == (hashlib.sha256(LONG).hexdigest(), b"")
    assert sizes == [600_000]


def test_what_the_program_writes_is_what_it_reads_next(artifacts_ready: Path) -> None:
    provider = MemoryProvider({"/a.bin": LONG[:9000]})
    script = """
import os
f = os.open("/m/a.bin", os.O_RDWR)
other = os.open("/m/a.bin", os.O_RDONLY)
before = os.pread(f, 4, 100)
assert os.pread(other, 4, 100) == before
os.pwrite(f, b"new!", 100)
assert os.pread(f, 6, 99)[1:5] == b"new!" and os.fstat(f).st_size == 9000
os.ftruncate(f, 102)
assert os.pread(f, 100, 100) == b"ne" and os.fstat(f).st_size == 102
os.lseek(f, 0, os.SEEK_END)
os.write(f, b"end")
assert os.pread(f, 100, 100) == b"neend"
os.close(f)
again = os.open("/m/a.bin", os.O_RDONLY)
assert os.pread(again, 100, 100) == b"neend" and os.fstat(again).st_size == 105
"""
    done = wasiverse.run(
        "python", ["-c", script], mounts=[wasiverse.Mount(provider, "/m", writable=True)]
    )
    assert (done.exit_code, done.stderr) == (0, b"")
    assert provider.tree["/a.bin"] == LONG[:100] + b"neend"


def test_a_file_served_by_handle_is_asked_for_each_time(artifacts_ready: Path) -> None:
    class Live(_RenamingHandles):
        """A file that says how many times it was read."""

        reads = 0

        def read_at(self, handle: int, offset: int, max_bytes: int) -> bytes:
            self.reads += 1
            return b"%05d" % self.reads

    provider = Live({"/live.txt": b"first"})
    script = """
import os
f = os.open("/m/live.txt", os.O_RDONLY)
print([os.pread(f, 5, 0).decode() for _ in range(3)])
"""
    done = wasiverse.run("python", ["-c", script], mounts=[wasiverse.Mount(provider, "/m")])
    assert (done.stdout, done.stderr) == (b"['00001', '00002', '00003']\n", b"")
