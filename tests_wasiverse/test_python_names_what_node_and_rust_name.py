"""Python names three things as Node and Rust do: whether a display was cut, the bytes a run's
mounts may stage together, and what a mount's source serves."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import _run, _validate

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


class _PathSource:
    """A writable source that answers by path and keeps what is written in a dict."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def stat(self, path: str) -> wasiverse.Stat | wasiverse.Errno:
        if path == "/":
            return wasiverse.Stat("dir")
        if path in self.files:
            return wasiverse.Stat("file", len(self.files[path]))
        return wasiverse.Errno.ENOENT

    def list(self, path: str) -> list[tuple[str, str]]:
        return [(name.lstrip("/"), "file") for name in sorted(self.files)]

    def read(self, path: str) -> bytes | wasiverse.Errno:
        return self.files.get(path, wasiverse.Errno.ENOENT)

    def write(self, path: str, data: bytes) -> None:
        self.files[path] = bytes(data)

    def mkdir(self, path: str) -> wasiverse.Errno:
        return wasiverse.Errno.EPERM

    def remove(self, path: str) -> None:
        self.files.pop(path, None)

    def rmdir(self, path: str) -> wasiverse.Errno:
        return wasiverse.Errno.EPERM

    def rename(self, src: str, dst: str) -> None:
        self.files[dst] = self.files.pop(src)


class _HandleSource:
    """A source that answers by open handle: having `read_at` is what marks it."""

    def read_at(self, handle: int, offset: int, max_bytes: int) -> Any:
        return b""


def test_completed_names_a_display_cut_as_its_own_field() -> None:
    names = [f.name for f in dataclasses.fields(wasiverse.Completed)]
    assert names[-1] == "displays_truncated"
    done = wasiverse.Completed(0, b"", b"", None, None)
    assert done.displays_truncated is False


def test_a_plain_run_reports_no_display_cut(artifacts_ready: Path) -> None:
    done = wasiverse.run("python", ["-c", "print(1)"])
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.displays_truncated is False
    assert "displays" not in done.truncated


def test_a_mount_names_what_its_source_serves() -> None:
    assert wasiverse.Mount(_PathSource(), "/m").kind == "paths"
    assert wasiverse.Mount(_HandleSource(), "/h").kind == "handles"
    assert not hasattr(wasiverse.Mount(_PathSource(), "/m"), "serves_handles")


def test_max_staged_bytes_is_the_limit_the_mounts_are_held_to() -> None:
    limits = _validate._check_limits({"max_staged_bytes": 10})
    assert limits == {"max_staged_bytes": 10}
    assert _run.dispatcher((), limits).recorder.staging_limit == 10
    # `None` is the default bound, never no bound, so it is not sent.
    assert "max_staged_bytes" not in _validate._check_limits({"max_staged_bytes": None})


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


def test_a_write_past_max_staged_bytes_is_refused(artifacts_ready: Path) -> None:
    """A mount that stages more than the limit is refused with EFBIG, as Node's is."""
    source = _PathSource()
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
        mounts=[wasiverse.Mount(source, "/m", writable=True)],
        max_staged_bytes=1024,
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout == b"refused EFBIG\n"
    assert "/a.bin" not in source.files or source.files["/a.bin"] == b""
