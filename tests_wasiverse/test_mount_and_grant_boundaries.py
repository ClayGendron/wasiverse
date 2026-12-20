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


class _WithFolders(LoggingSource):
    """A logging source that also answers `stat` for the folders its files' paths imply, as
    every source must, so a program's `..` and `chdir` there work."""

    def __init__(self, files: dict[str, bytes], folders: set[str]) -> None:
        super().__init__(files)
        self.folders = folders

    def stat(self, path: str) -> wasiverse.Stat | wasiverse.Errno:
        if path in self.folders:
            self.paths.append(path)
            return wasiverse.Stat("dir")
        return super().stat(path)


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
    refused without listing anything. A climb out of `d` first asks the source what `d` is."""
    source = _WithFolders({"/a.txt": b"A", "/d/x.txt": b"X"}, {"/d"})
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
    assert asked == {"/a.txt", "/d"}, asked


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


@pytest.mark.parametrize("where", ["grant", "source"])
def test_a_create_with_a_trailing_slash_is_eisdir_and_a_read_of_a_missing_name_enoent(
    artifacts_ready: Path, tmp_path: Path, where: str
) -> None:
    """A trailing slash asks for a folder, where a create never makes a file. A create is
    EISDIR for every name, a missing one too, as on a Linux host. A plain read of a missing
    name is ENOENT. Nothing is made."""
    if where == "grant":
        (tmp_path / "sub").mkdir()
        options: dict[str, Any] = {"grants": [wasiverse.Grant(tmp_path, "/w", writable=True)]}
    else:
        source = _Tree()
        source.files.clear()
        source.dirs = {"/", "/sub"}
        options = {"mounts": [wasiverse.Mount(source, "/w", writable=True)]}
    done = wasiverse.run("python", ["-c", MISSING_WITH_A_SLASH], **options)
    assert done.exit_code == 0, done
    lines = done.stdout.decode().splitlines()
    assert lines[-1] == "['sub'] []", done
    by_mode = {"wb": "EISDIR", "rb": "ENOENT", "ab": "EISDIR", "xb": "EISDIR"}
    assert [line.split()[2] for line in lines[:-1]] == list(by_mode.values()) * 2, done
    if where == "source":
        assert (source.files, source.dirs) == ({}, {"/", "/sub"})


class _Tree:
    """A writable source by path with the file `/f` and the folder `/d`, which holds the empty
    folder `/d/e`."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {"/f": b"x"}
        self.dirs: set[str] = {"/", "/d", "/d/e"}

    def stat(self, path: str) -> wasiverse.Stat | wasiverse.Errno:
        if path in self.dirs:
            return wasiverse.Stat("dir")
        if path in self.files:
            return wasiverse.Stat("file", len(self.files[path]))
        return wasiverse.Errno.ENOENT

    def list(self, path: str) -> list[tuple[str, str]] | wasiverse.Errno:
        if path not in self.dirs:
            return wasiverse.Errno.ENOTDIR if path in self.files else wasiverse.Errno.ENOENT
        base = path.rstrip("/") + "/"
        return [
            (name[len(base) :], kind)
            for kind, names in (("dir", self.dirs), ("file", self.files))
            for name in sorted(names)
            if name != path and name.startswith(base) and "/" not in name[len(base) :]
        ]

    def read(self, path: str) -> bytes | wasiverse.Errno:
        return self.files.get(path, wasiverse.Errno.ENOENT)

    def write(self, path: str, data: bytes) -> None:
        self.files[path] = bytes(data)

    def mkdir(self, path: str) -> None:
        self.dirs.add(path)

    def remove(self, path: str) -> None:
        self.files.pop(path, None)

    def rmdir(self, path: str) -> None:
        self.dirs.discard(path)

    def rename(self, old_path: str, new_path: str) -> None:
        self.files[new_path] = self.files.pop(old_path)


ANSWERS = r"""
import errno, os, sys
for row in sys.argv[1:]:
    call, *paths = row.split(",")
    try:
        getattr(os, call)(*paths)
        print("OK")
    except OSError as e:
        print(errno.errorcode[e.errno])
"""


def _answers(where: str, tmp_path: Path, rows: list[str]) -> list[str]:
    """What each of `rows`, an `os` call and its paths, answers in a program, on a writable
    grant or a writable mount served by path, either at `/w` over a file `f` and a folder `d`
    that holds the empty folder `e`. No row changes the tree."""
    if where == "grant":
        (tmp_path / "f").write_bytes(b"x")
        (tmp_path / "d" / "e").mkdir(parents=True)
        options: dict[str, Any] = {"grants": [wasiverse.Grant(tmp_path, "/w", writable=True)]}
    else:
        source = _Tree()
        options = {"mounts": [wasiverse.Mount(source, "/w", writable=True)]}
    done = wasiverse.run("python", ["-c", ANSWERS, *rows], **options)
    assert done.exit_code == 0, done
    if where == "grant":
        assert sorted(p.name for p in tmp_path.iterdir()) == ["d", "f"]
        assert [p.name for p in (tmp_path / "d").iterdir()] == ["e"]
    else:
        assert (source.files, source.dirs) == ({"/f": b"x"}, {"/", "/d", "/d/e"})
    return done.stdout.decode().split()


@pytest.mark.parametrize("where", ["grant", "source"])
def test_unlink_of_a_path_that_names_a_folder_answers_as_on_linux(
    artifacts_ready: Path, tmp_path: Path, where: str
) -> None:
    """A last `/` or `.` asks for a folder, which unlink never removes: a folder there is
    EISDIR, a file ENOTDIR, and a missing name ENOENT."""
    rows = ["unlink,/w/f/", "unlink,/w/f/.", "unlink,/w/d/", "unlink,/w/new/"]
    assert _answers(where, tmp_path, rows) == ["ENOTDIR", "ENOTDIR", "EISDIR", "ENOENT"]


def test_a_new_name_that_names_a_folder_is_never_made_by_link_or_symlink(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A new name whose path ends in `/` is EEXIST when the name is there and ENOENT when it is
    not. One that ends in `.` names a folder, so a file there is ENOTDIR. An old name that
    names a folder looks the name up: a file is ENOTDIR and a folder is never linked."""
    rows = [
        "link,/w/f,/w/f/",
        "link,/w/f,/w/new/",
        "link,/w/f,/w/f/.",
        "symlink,t,/w/d/",
        "symlink,t,/w/new/",
        "symlink,t,/w/f/.",
        "link,/w/f/,/w/h",
        "link,/w/d/,/w/h",
    ]
    assert _answers("grant", tmp_path, rows) == [
        "EEXIST",
        "ENOENT",
        "ENOTDIR",
        "EEXIST",
        "ENOENT",
        "ENOTDIR",
        "ENOTDIR",
        "EPERM",
    ]


@pytest.mark.parametrize("where", ["grant", "source"])
def test_rmdir_of_a_folder_through_its_own_dot_is_einval_at_the_mount_root_too(
    artifacts_ready: Path, tmp_path: Path, where: str
) -> None:
    """A folder never removes itself through its own `.`, at the mount's own root as anywhere
    else."""
    rows = ["rmdir,/w/.", "rmdir,/w/d/."]
    assert _answers(where, tmp_path, rows) == ["EINVAL", "EINVAL"]


@pytest.mark.parametrize("where", ["grant", "source"])
def test_a_climb_out_of_a_name_that_is_no_folder_fails_as_on_linux(
    artifacts_ready: Path, tmp_path: Path, where: str
) -> None:
    """A `..` names the parent of a folder only. After a file it is ENOTDIR, and after a
    missing name ENOENT, for every call and wherever it falls in the path. After a folder it
    climbs as before."""
    rows = [
        "stat,/w/f/..",
        "stat,/w/new/..",
        "listdir,/w/f/../d",
        "unlink,/w/f/../f",
        "mkdir,/w/new/../d",
        "stat,/w/d/../f",
    ]
    assert _answers(where, tmp_path, rows) == [
        "ENOTDIR",
        "ENOENT",
        "ENOTDIR",
        "ENOTDIR",
        "ENOENT",
        "OK",
    ]


@pytest.mark.parametrize("where", ["grant", "source"])
def test_a_last_dot_dot_names_a_folder_that_is_already_there(
    artifacts_ready: Path, tmp_path: Path, where: str
) -> None:
    """A last `..` names the folder it climbs to, so it is never made, unlinked, moved, or
    removed: rename is EBUSY, rmdir ENOTEMPTY, unlink EISDIR, and mkdir EEXIST."""
    rows = [
        "rename,/w/d/e/..,/w/g",
        "rename,/w/f,/w/d/e/..",
        "rmdir,/w/d/e/..",
        "unlink,/w/d/e/..",
        "mkdir,/w/d/e/..",
    ]
    assert _answers(where, tmp_path, rows) == ["EBUSY", "EBUSY", "ENOTEMPTY", "EISDIR", "EEXIST"]
