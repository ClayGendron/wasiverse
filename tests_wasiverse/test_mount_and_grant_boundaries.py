"""The edges of a mount and a grant: a bad one is refused before any work, a source is asked
only for clean paths inside its own folder, and the files a program opens through either count
against the same limits."""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path
from typing import Any

import pytest
import wasiverse

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready
from tests_wasiverse._python_session_cases import LoggingSource

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


class _NoRead:
    def stat(self, path: str) -> wasiverse.Stat:
        return wasiverse.Stat("dir")

    def list(self, path: str) -> list[tuple[str, str]]:
        return []


class _Missing(LoggingSource):
    def __init__(self, method: str) -> None:
        super().__init__()
        setattr(self, method, None)


def _both(**options: Any) -> list[BaseException]:
    """What `run` and `run_async` raise for a call of `pass` with `options`."""
    raised: list[BaseException] = []
    for call in (
        lambda: wasiverse.run("python", ["-c", "pass"], **options),
        lambda: asyncio.run(wasiverse.run_async("python", ["-c", "pass"], **options)),
    ):
        try:
            call()
        except Exception as e:
            raised.append(e)
    return raised


@pytest.mark.parametrize(
    ("make", "error", "words"),
    [
        (lambda s: "/work", TypeError, "mounts"),
        (lambda s: wasiverse.Mount(s, "/w"), TypeError, "mounts"),
        (lambda s: [("/w", s)], TypeError, "mounts[0]"),
        (lambda s: [wasiverse.Mount(_NoRead(), "/w")], TypeError, "read"),
        (lambda s: [wasiverse.Mount(object(), "/w")], TypeError, "stat"),  # type: ignore[arg-type]
        (lambda s: [wasiverse.Mount(s, b"/w")], TypeError, "mounts[0]"),  # type: ignore[arg-type]
        (lambda s: [wasiverse.Mount(s, "/w/")], ValueError, "mounts[0]"),
        (lambda s: [wasiverse.Mount(s, "/a//b")], ValueError, "mounts[0]"),
        (lambda s: [wasiverse.Mount(s, "/a/./b")], ValueError, "mounts[0]"),
        (lambda s: [wasiverse.Mount(s, "/a\0")], ValueError, "mounts[0]"),
        (lambda s: [wasiverse.Mount(s, "/usr/local/lib")], ValueError, "reserved"),
        (lambda s: [wasiverse.Mount(s, "/w", writable="yes")], TypeError, "writable"),  # type: ignore[arg-type]
        (lambda s: [wasiverse.Mount(s, "/w", writable=None)], TypeError, "writable"),  # type: ignore[arg-type]
        (lambda s: [wasiverse.Mount(_Missing("write"), "/w", writable=True)], TypeError, "write"),
        (lambda s: [wasiverse.Mount(_Missing("rename"), "/w", writable=True)], TypeError, "rename"),
    ],
    ids=[
        "a string",
        "one mount",
        "a pair",
        "no read",
        "no stat",
        "a bytes path",
        "a trailing slash",
        "an empty part",
        "a dot part",
        "a NUL",
        "the library's folder",
        "writable a string",
        "writable None",
        "writable without write",
        "writable without rename",
    ],
)
def test_a_bad_mount_is_refused_before_any_work(
    make: Any, error: type[Exception], words: str
) -> None:
    """A run and an async run refuse a bad mount with the same error, naming it, before the
    program starts: the source and the caller's host function are never called."""
    source, frames = LoggingSource(), []
    raised = _both(mounts=make(source), on_host_call=frames.append)
    assert [type(e) for e in raised] == [error, error], raised
    assert all(words in str(e) for e in raised), raised
    assert (source.paths, frames) == ([], [])


@pytest.mark.parametrize(
    "sandbox_path",
    ["data", "/", "/data/", "/a//b", "/a/./b", "/a/../b", "/usr/local/lib", "/a\0b"],
)
def test_a_grant_at_a_bad_sandbox_path_is_refused(tmp_path: Path, sandbox_path: str) -> None:
    raised = _both(grants=[wasiverse.Grant(tmp_path, sandbox_path)])
    assert [type(e) for e in raised] == [ValueError, ValueError], raised
    named = "reserved" if sandbox_path == "/usr/local/lib" else "grants[0]"
    assert all(named in str(e) for e in raised), raised


@pytest.mark.parametrize(
    ("grants", "error"),
    [
        (lambda p: [wasiverse.Grant(p, "/d", writable="no")], TypeError),
        (lambda p: [wasiverse.Grant(bytes(p), "/d")], TypeError),
        (lambda p: [(str(p), "/d")], TypeError),
        (lambda p: "/d", TypeError),
        (lambda p: wasiverse.Grant(p, "/d"), TypeError),
        (lambda p: [wasiverse.Grant(p, "/d"), wasiverse.Grant(p, "/d", writable=True)], ValueError),
    ],
    ids=["writable a string", "a bytes host path", "a pair", "a string", "one grant", "twice"],
)
def test_a_bad_grant_is_refused_before_any_work(
    tmp_path: Path, grants: Any, error: type[Exception]
) -> None:
    raised = _both(grants=grants(tmp_path))
    assert [type(e) for e in raised] == [error, error], raised


def test_a_missing_root_is_made_for_this_user_alone(artifacts_ready: Path, tmp_path: Path) -> None:
    """Folders made for a root that did not exist can be entered by this user alone, whatever
    the process's umask would give a plain `mkdir`."""
    root = tmp_path / "made" / "root"
    old = os.umask(0o022)
    try:
        done = wasiverse.run("python", ["-c", "open('/x.txt', 'w').write('x')"], root=root)
    finally:
        os.umask(old)
    assert done.exit_code == 0, done.stderr
    for folder in (tmp_path / "made", root):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700, (folder, oct(folder.stat().st_mode))


def test_a_source_is_asked_only_for_clean_paths_inside_its_folder(artifacts_ready: Path) -> None:
    """Dots, doubled slashes and a `..` that stays inside the mount are resolved before the
    source is asked; a climb above the mount is refused as not permitted, and a backslash and
    a part too long are refused, none of them asking the source; a folder open of a file is
    refused without listing anything."""
    source = LoggingSource({"/a.txt": b"A", "/d/x.txt": b"X"})
    code = (
        "import errno, os\n"
        "def answer(path):\n"
        "    try:\n"
        "        return open(path).read()\n"
        "    except OSError as e:\n"
        "        return errno.errorcode[e.errno]\n"
        "for path in ['/m/./a.txt', '/m//a.txt', '/m/d/../a.txt', '/m/../etc/passwd',\n"
        "             '/m/d\\\\x.txt', '/m/a\\\\..\\\\..\\\\x', '/m/' + 'x' * 256]:\n"
        "    print(answer(path))\n"
        "try:\n"
        "    os.listdir('/m/a.txt')\n"
        "except OSError as e:\n"
        "    print(errno.errorcode[e.errno])\n"
    )
    done = wasiverse.run("python", ["-c", code], mounts=[wasiverse.Mount(source, "/m")])
    assert done.exit_code == 0, done.stderr
    lines = done.stdout.decode().split()
    assert lines[:3] == ["A", "A", "A"], lines
    assert lines[3] == "EPERM", lines
    assert lines[4:6] == ["EINVAL", "EINVAL"], lines
    assert lines[6] == "ENAMETOOLONG", lines
    assert lines[7] == "ENOTDIR", lines
    asked = set(source.paths)
    assert all(p.startswith("/") and ".." not in p and "//" not in p for p in asked), asked
    assert all("\\" not in p and len(p) < 256 for p in asked), asked


def test_files_open_on_a_mount_count_against_the_cap_on_open_files(artifacts_ready: Path) -> None:
    """Files open on a mount and files open on a grant are held to one cap."""
    source = LoggingSource({"/a.txt": b"A"})
    code = (
        "import errno\nkept = []\n"
        "try:\n"
        "    while True:\n"
        "        kept.append(open('/m/a.txt'))\n"
        "        kept.append(open('/usr/local/lib/python315.zip', 'rb'))\n"
        "except OSError as e:\n"
        "    print(len(kept), errno.errorcode[e.errno])\n"
    )
    done = wasiverse.run(
        "python", ["-c", code], mounts=[wasiverse.Mount(source, "/m")], max_open_files=8
    )
    assert done.exit_code == 0, done.stderr
    count, name = done.stdout.split()
    assert name == b"EMFILE" and 0 < int(count) <= 8, done.stdout


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes on this system")
def test_a_named_pipe_or_a_socket_in_a_grant_is_refused_without_waiting(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """Opening a named pipe that nothing writes, or a socket, in a grant answers at once with
    ENXIO, never waiting on the host; a link to the pipe, followed, too."""
    import socket

    os.mkfifo(tmp_path / "fifo")
    os.symlink("fifo", tmp_path / "link")
    here = Path.cwd()
    os.chdir(tmp_path)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind("sock")
    finally:
        os.chdir(here)
    try:
        code = (
            "import errno\n"
            "for name in ('fifo', 'link', 'sock'):\n"
            "    try:\n"
            "        open('/g/' + name, 'rb')\n"
            "        print(name, 'opened')\n"
            "    except OSError as e:\n"
            "        print(name, errno.errorcode[e.errno])\n"
        )
        done = wasiverse.run(
            "python", ["-c", code], grants=[wasiverse.Grant(tmp_path, "/g")], timeout_s=60
        )
    finally:
        sock.close()
    assert done.exit_code == 0, done
    assert done.stdout.decode().splitlines() == ["fifo ENXIO", "link ENXIO", "sock ENXIO"]


MISSING_WITH_A_SLASH = r"""
import errno, os
for path in ("/w/missing/", "/w/sub/missing/"):
    for mode in ("wb", "rb", "ab", "xb"):
        try:
            open(path, mode).close()
            print(path, mode, "opened")
        except OSError as e:
            print(path, mode, errno.errorcode.get(e.errno))
print(sorted(os.listdir("/w")), os.listdir("/w/sub"))
"""


def test_a_missing_name_with_a_trailing_slash_is_no_such_file(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A trailing slash asks for a folder. Where the name is missing, a writable grant answers
    that there is no such file, whatever the host's own kernel would answer, and makes
    nothing."""
    (tmp_path / "sub").mkdir()
    done = wasiverse.run(
        "python",
        ["-c", MISSING_WITH_A_SLASH],
        grants=[wasiverse.Grant(tmp_path, "/w", writable=True)],
    )
    assert done.exit_code == 0, done
    lines = done.stdout.decode().splitlines()
    assert lines[-1] == "['sub'] []", done
    assert [line.split()[2] for line in lines[:-1]] == ["ENOENT"] * 8, done
