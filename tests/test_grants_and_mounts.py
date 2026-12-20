"""Tests for root=, Grant, import_path=, protected-dir refusal, and Mount, by path and by handle."""

from __future__ import annotations

import asyncio
import typing
from collections.abc import Awaitable
from pathlib import Path
from typing import Any

import pytest
import wasiverse

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._stored_modules import raises_both, run_wasm_both, run_wasm_through_async

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


class _MemProvider:
    """In-memory `WritableFileProvider` supporting both sync and fault/refusal injection."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files: dict[str, bytes] = dict(files or {})
        self.dirs: set[str] = {"/"}
        self.raise_on_read: set[str] = set()
        self.refuse_write: set[str] = set()

    def stat(self, path: str) -> wasiverse.Stat | wasiverse.Errno:
        if path in self.dirs:
            return wasiverse.Stat("dir", 0, 1234)
        if path in self.files:
            return wasiverse.Stat("file", len(self.files[path]), 5678)
        return wasiverse.Errno.ENOENT

    def list(self, path: str) -> list[tuple[str, str]] | wasiverse.Errno:
        if path not in self.dirs:
            return wasiverse.Errno.ENOENT
        prefix = "/" if path == "/" else path + "/"
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for p in sorted(self.files):
            if p.startswith(prefix):
                rest = p[len(prefix) :]
                if "/" not in rest and rest and rest not in seen:
                    seen.add(rest)
                    out.append((rest, "file"))
        for d in sorted(self.dirs):
            if d != "/" and d.startswith(prefix):
                rest = d[len(prefix) :]
                if "/" not in rest and rest and rest not in seen:
                    seen.add(rest)
                    out.append((rest, "dir"))
        return out

    def read(self, path: str) -> bytes | wasiverse.Errno:
        if path in self.raise_on_read:
            raise RuntimeError("boom-from-provider")
        if path in self.dirs:
            return wasiverse.Errno.EISDIR
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write(self, path: str, data: bytes) -> None | wasiverse.Errno:
        if path in self.refuse_write:
            return wasiverse.Errno.EACCES
        self.files[path] = data
        return None

    def mkdir(self, path: str) -> None | wasiverse.Errno:
        if path in self.dirs or path in self.files:
            return wasiverse.Errno.EEXIST
        self.dirs.add(path)
        return None

    def remove(self, path: str) -> None | wasiverse.Errno:
        if path in self.dirs:
            return wasiverse.Errno.EISDIR
        if path not in self.files:
            return wasiverse.Errno.ENOENT
        del self.files[path]
        return None

    def rmdir(self, path: str) -> None | wasiverse.Errno:
        if path not in self.dirs or path == "/":
            return wasiverse.Errno.ENOENT
        self.dirs.remove(path)
        return None

    def rename(self, src: str, dst: str) -> None | wasiverse.Errno:
        if src not in self.files:
            return wasiverse.Errno.ENOENT
        self.files[dst] = self.files.pop(src)
        return None


class _AsyncMemProvider:
    """Async `WritableFileProvider` whose methods are `async def` coroutines."""

    def __init__(self) -> None:
        self.inner = _MemProvider({"/hello.txt": b"from-async-provider"})

    async def stat(self, path: str) -> wasiverse.Stat | wasiverse.Errno:
        await asyncio.sleep(0)
        return self.inner.stat(path)

    async def list(self, path: str) -> list[tuple[str, str]] | wasiverse.Errno:
        await asyncio.sleep(0)
        return self.inner.list(path)

    async def read(self, path: str) -> bytes | wasiverse.Errno:
        await asyncio.sleep(0)
        return self.inner.read(path)

    async def write(self, path: str, data: bytes) -> None | wasiverse.Errno:
        await asyncio.sleep(0)
        return self.inner.write(path, data)

    async def mkdir(self, path: str) -> None | wasiverse.Errno:
        await asyncio.sleep(0)
        return self.inner.mkdir(path)

    async def remove(self, path: str) -> None | wasiverse.Errno:
        await asyncio.sleep(0)
        return self.inner.remove(path)

    async def rmdir(self, path: str) -> None | wasiverse.Errno:
        await asyncio.sleep(0)
        return self.inner.rmdir(path)

    async def rename(self, src: str, dst: str) -> None | wasiverse.Errno:
        await asyncio.sleep(0)
        return self.inner.rename(src, dst)


class _SimpleHandleProvider:
    """Minimal `HandleFileProvider` exercising the direct 18-operation handle protocol."""

    def __init__(self) -> None:
        self.files: dict[str, bytearray] = {"/data.bin": bytearray(b"handle-hello")}
        self._handles: dict[int, tuple[str, bool]] = {}
        self._next = 1
        self.commits: list[str] = []

    def open(
        self,
        path: str,
        *,
        folder_only: bool,
        follow_symlinks: bool,
        create: bool,
        exclusive: bool,
        truncate: bool,
        access: str,
        append: bool,
    ) -> tuple[int, wasiverse.Stat] | wasiverse.Errno:
        if path == "/":
            h = self._next
            self._next += 1
            self._handles[h] = ("/", True)
            return h, wasiverse.Stat("dir", 0, 0)
        if path not in self.files:
            if not create:
                return wasiverse.Errno.ENOENT
            self.files[path] = bytearray()
        elif truncate:
            self.files[path].clear()
        h = self._next
        self._next += 1
        self._handles[h] = (path, False)
        return h, wasiverse.Stat("file", len(self.files[path]), 0)

    def read_at(self, handle: int, offset: int, max_bytes: int) -> bytes:
        path, _ = self._handles[handle]
        buf = self.files[path]
        return bytes(buf[offset : offset + max_bytes])

    def write(
        self, handle: int, data: bytes, *, offset: int | None = None, append: bool = False
    ) -> int:
        path, _ = self._handles[handle]
        buf = self.files[path]
        pos = len(buf) if append or offset is None else offset
        if pos > len(buf):
            buf.extend(b"\x00" * (pos - len(buf)))
        end = pos + len(data)
        if end > len(buf):
            buf.extend(b"\x00" * (end - len(buf)))
        buf[pos:end] = data
        return len(data)

    def set_size(self, handle: int, size: int) -> None:
        path, _ = self._handles[handle]
        buf = self.files[path]
        if size < len(buf):
            del buf[size:]
        else:
            buf.extend(b"\x00" * (size - len(buf)))

    def set_flags(self, handle: int, *, append: bool = False, nonblock: bool = False) -> None:
        return None

    def stat_handle(self, handle: int) -> wasiverse.Stat:
        path, is_dir = self._handles[handle]
        return wasiverse.Stat("dir" if is_dir else "file", 0 if is_dir else len(self.files[path]))

    def sync(self, handle: int, *, data_only: bool = False) -> None:
        return None

    def close(self, handle: int, *, commit: bool = True) -> None:
        path, is_dir = self._handles.pop(handle, ("", True))
        if commit and not is_dir:
            self.commits.append(path)

    def readdir_page(
        self, handle: int, cursor: str | None = None, max_entries: int = 256
    ) -> tuple[list[tuple[str, str]], str | None]:
        names = [(p.lstrip("/"), "file") for p in sorted(self.files)]
        return names, None

    def stat_path(
        self, path: str, *, follow_symlinks: bool = True
    ) -> wasiverse.Stat | wasiverse.Errno:
        if path == "/":
            return wasiverse.Stat("dir")
        if path in self.files:
            return wasiverse.Stat("file", len(self.files[path]))
        return wasiverse.Errno.ENOENT

    def mkdir(self, path: str) -> wasiverse.Errno:
        return wasiverse.Errno.ENOTSUP

    def remove(self, path: str) -> None | wasiverse.Errno:
        if path not in self.files:
            return wasiverse.Errno.ENOENT
        del self.files[path]
        return None

    def rmdir(self, path: str) -> wasiverse.Errno:
        return wasiverse.Errno.ENOTSUP

    def rename(self, old_path: str, new_path: str) -> None | wasiverse.Errno:
        if old_path not in self.files:
            return wasiverse.Errno.ENOENT
        self.files[new_path] = self.files.pop(old_path)
        return None


def test_root_grants_import_path_and_cache_overlap_refusal(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    ro_dir = tmp_path / "pkg_ro"
    ro_dir.mkdir()
    (ro_dir / "mymod.py").write_text("VALUE = 123\n", encoding="utf-8")

    rw_dir = tmp_path / "work_rw"
    rw_dir.mkdir()

    done = wasiverse.run(
        "python",
        [
            "-c",
            "import mymod\n"
            "with open('/work/out.txt', 'w') as f:\n"
            "    f.write(str(mymod.VALUE))\n"
            "print(mymod.VALUE)\n",
        ],
        grants=[
            wasiverse.Grant(ro_dir, "/lib_extra"),
            wasiverse.Grant(rw_dir, "/work", writable=True),
        ],
        import_path=["/lib_extra"],
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout.strip() == b"123"
    assert (rw_dir / "out.txt").read_text(encoding="utf-8") == "123"

    # Writable import_path must be refused.
    with pytest.raises(ValueError, match="writable"):
        wasiverse.run(
            "python",
            ["-c", "pass"],
            grants=[wasiverse.Grant(rw_dir, "/work", writable=True)],
            import_path=["/work"],
        )

    # Writable grant overlapping artifacts_dir must be refused with ValueError.
    with pytest.raises(ValueError, match="overlap"):
        wasiverse.run(
            "python",
            ["-c", "pass"],
            grants=[wasiverse.Grant(artifacts_ready, "/bad", writable=True)],
        )

    # root=True creates a writable private root that works inside the guest and cleans up after.
    priv = wasiverse.run(
        "python",
        ["-c", "open('/hello.txt', 'w').write('ok'); print(open('/hello.txt').read())"],
        root=True,
    )
    assert priv.exit_code == 0
    assert priv.stdout.strip() == b"ok"


def test_mount_provider_reads_writes_faults_refusals_and_max_file_calls(
    artifacts_ready: Path,
) -> None:
    prov = _MemProvider({"/a.txt": b"alpha", "/bad.txt": b"x"})
    prov.raise_on_read.add("/bad.txt")
    prov.refuse_write.add("/denied.txt")

    done = wasiverse.run(
        "python",
        [
            "-c",
            "import errno, os\n"
            "assert open('/m/a.txt').read() == 'alpha'\n"
            "assert sorted(os.listdir('/m')) == ['a.txt', 'bad.txt']\n"
            "with open('/m/b.txt', 'w') as f:\n"
            "    f.write('beta')\n"
            "os.rename('/m/b.txt', '/m/c.txt')\n"
            "try:\n"
            "    open('/m/bad.txt').read()\n"
            "except OSError as e:\n"
            "    assert e.errno == errno.EIO\n"
            "try:\n"
            "    open('/m/denied.txt', 'w')\n"
            "except OSError as e:\n"
            "    assert e.errno == errno.EACCES\n"
            "print('mount-ok')\n",
        ],
        mounts=[wasiverse.Mount(prov, "/m", writable=True)],
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout.strip() == b"mount-ok"
    assert prov.files["/c.txt"] == b"beta"
    assert done.files.calls["read_at"] >= 1
    assert any(f.path == "/m/bad.txt" and "RuntimeError" in f.error for f in done.files.faults)
    assert done.files.refused_total >= 1
    assert any(
        r.paths == ("/m/denied.txt",) and r.errno == wasiverse.Errno.EACCES
        for r in done.files.refused
    )

    # max_file_calls cap stops the guest cleanly with "out of file calls".
    capped = wasiverse.run(
        "python",
        ["-c", "for i in range(50): open('/m/a.txt').close()"],
        mounts=[wasiverse.Mount(prov, "/m")],
        max_file_calls=3,
    )
    assert capped.exit_code is None
    assert capped.stopped == "out of file calls"


def test_async_mount_and_handle_mount(artifacts_ready: Path) -> None:
    async def _run_async_mount() -> None:
        aprov = _AsyncMemProvider()
        done = await wasiverse.run_async(
            "python",
            [
                "-c",
                "data = open('/am/hello.txt').read()\n"
                "with open('/am/out.txt', 'w') as f:\n"
                "    f.write(data.upper())\n"
                "print(data)\n",
            ],
            mounts=[wasiverse.Mount(aprov, "/am", writable=True)],
        )
        assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
        assert done.stdout.strip() == b"from-async-provider"
        assert aprov.inner.files["/out.txt"] == b"FROM-ASYNC-PROVIDER"

    asyncio.run(_run_async_mount())

    hprov: Any = _SimpleHandleProvider()
    hdone = wasiverse.run(
        "python",
        [
            "-c",
            "data = open('/hm/data.bin', 'rb').read()\n"
            "with open('/hm/written.bin', 'wb') as f:\n"
            "    f.write(data + b'!')\n"
            "print(data.decode())\n",
        ],
        mounts=[wasiverse.Mount(hprov, "/hm", writable=True)],
    )
    assert hdone.exit_code == 0, hdone.stderr.decode("utf-8", "replace")
    assert hdone.stdout.strip() == b"handle-hello"
    assert bytes(hprov.files["/written.bin"]) == b"handle-hello!"
    assert "/written.bin" in hprov.commits


class _OpensKept(_SimpleHandleProvider):
    """The same provider, which keeps the names of the keywords each open is given."""

    def __init__(self) -> None:
        super().__init__()
        self.opened: list[tuple[str, dict[str, Any]]] = []

    def open(self, path: str, **kw: Any) -> tuple[int, wasiverse.Stat] | wasiverse.Errno:  # type: ignore[override]
        self.opened.append((path, kw))
        return super().open(path, **kw)


def test_a_handle_providers_open_names_a_folder_by_one_keyword(artifacts_ready: Path) -> None:
    """`folder_only` is the one keyword that asks for a folder, set by `O_DIRECTORY` and by a
    path that ends in `/` alike."""
    prov = _OpensKept()
    code = (
        "import os\n"
        "os.close(os.open('/hm', os.O_RDONLY | os.O_DIRECTORY))\n"
        "print(sorted(os.listdir('/hm/')))\n"
        "print(open('/hm/data.bin', 'rb').read())\n"
    )
    done = wasiverse.run("python", ["-c", code], mounts=[wasiverse.Mount(prov, "/hm")])
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert prov.opened, done
    for path, kw in prov.opened:
        assert sorted(kw) == [
            "access",
            "append",
            "create",
            "exclusive",
            "folder_only",
            "follow_symlinks",
            "truncate",
        ], (path, kw)
    folders = [kw["folder_only"] for path, kw in prov.opened if path == "/"]
    assert len(folders) >= 2 and all(folders), prov.opened
    assert [kw["folder_only"] for path, kw in prov.opened if path == "/data.bin"] == [False]


def test_a_memory_source_serves_its_files_and_empty_folders(artifacts_ready: Path) -> None:
    """Files held in memory, by path within the mount, as bytes or text, and empty folders, as
    Node's `MemorySource` and Rust's `MountSource::Memory` serve them. A writable one keeps the
    program's writes for the run alone, and the caller's mapping is never changed."""
    from wasiverse import MemorySource

    files = {"/a.txt": b"bytes", "sub/b.txt": "text \u00e9"}
    source = MemorySource(files, dirs=["/empty"])
    mount = wasiverse.Mount(source, "/m", writable=True)
    assert mount.kind == "memory"
    code = (
        "import os\n"
        "print(sorted(os.listdir('/m')), os.listdir('/m/empty'))\n"
        "print(open('/m/a.txt', 'rb').read(), open('/m/sub/b.txt').read())\n"
        "open('/m/new.txt', 'w').write('kept')\n"
        "print(open('/m/new.txt').read())\n"
    )
    done = wasiverse.run("python", ["-c", code], mounts=[mount])
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout.decode().splitlines() == [
        "['a.txt', 'empty', 'sub'] []",
        "b'bytes' text \u00e9",
        "kept",
    ]
    assert files == {"/a.txt": b"bytes", "sub/b.txt": "text \u00e9"}
    again = wasiverse.run(
        "python", ["-c", "import os; print(os.path.exists('/m/new.txt'))"], mounts=[mount]
    )
    assert again.stdout == b"False\n"
    read_only = wasiverse.run(
        "python", ["-c", "open('/m/a.txt', 'w')"], mounts=[wasiverse.Mount(source, "/m")]
    )
    assert b"PermissionError" in read_only.stderr or b"OSError" in read_only.stderr


def test_a_memory_source_takes_paths_to_bytes_or_text_alone() -> None:
    from wasiverse import MemorySource

    for files, dirs in [
        ([("/a", b"x")], ()),
        ({1: b"x"}, ()),
        ({"/a": 1}, ()),
        ({"/a": b"x"}, "/d"),
        ({"/a": b"x"}, [1]),
    ]:
        with pytest.raises(TypeError):
            MemorySource(files, dirs=dirs)  # type: ignore[arg-type]


class _NestedHandles(_SimpleHandleProvider):
    """The same provider over two folders that each hold a file named `x`."""

    def __init__(self) -> None:
        super().__init__()
        self.files = {"/d/x": bytearray(b"dx"), "/e/x": bytearray(b"ex")}
        self.dirs = {"/", "/d", "/e"}

    def open(self, path: str, **kw: Any) -> tuple[int, wasiverse.Stat] | wasiverse.Errno:  # type: ignore[override]
        if path in self.dirs:
            h = self._next
            self._next += 1
            self._handles[h] = (path, True)
            return h, wasiverse.Stat("dir")
        return super().open(path, **kw)

    def readdir_page(
        self, handle: int, cursor: str | None = None, max_entries: int = 256
    ) -> tuple[list[tuple[str, str]], str | None]:
        at, _ = self._handles[handle]
        inside = [p for p in sorted(self.dirs | set(self.files)) if p != at]
        names = [
            (p.rsplit("/", 1)[1], "dir" if p in self.dirs else "file")
            for p in inside
            if p.rsplit("/", 1)[0] == at.rstrip("/")
        ]
        return names, None

    def stat_path(
        self, path: str, *, follow_symlinks: bool = True
    ) -> wasiverse.Stat | wasiverse.Errno:
        if path in self.dirs:
            return wasiverse.Stat("dir")
        return super().stat_path(path, follow_symlinks=follow_symlinks)


def test_a_handle_mount_gives_each_file_one_inode_from_its_full_path(artifacts_ready: Path) -> None:
    """A file's stat, its open handle's stat, and its folder's listing give one inode number,
    made from its full path, so two files of one name in two folders get two numbers."""
    code = (
        "import os\n"
        "for p in ('/m/d/x', '/m/e/x', '/m/d'):\n"
        "    fd = os.open(p, os.O_RDONLY)\n"
        "    parent, name = p.rsplit('/', 1)\n"
        "    listed = [e.inode() for e in os.scandir(parent) if e.name == name]\n"
        "    print(os.stat(p).st_ino == os.fstat(fd).st_ino == listed[0])\n"
        "print(os.stat('/m/d/x').st_ino != os.stat('/m/e/x').st_ino)\n"
    )
    done = wasiverse.run("python", ["-c", code], mounts=[wasiverse.Mount(_NestedHandles(), "/m")])
    assert done.stderr == b"", done.stderr.decode("utf-8", "replace")
    assert done.stdout == b"True\nTrue\nTrue\nTrue\n"


class _RenamingHandles:
    """A writable provider by handle over files in memory, whose rename moves a file and every
    handle open on it, as a disk does."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.dirs = {"/"}
        self.opened: dict[int, str] = {}
        self.next = 1

    def _stat(self, path: str) -> wasiverse.Stat | wasiverse.Errno:
        if path in self.dirs:
            return wasiverse.Stat("dir")
        if path in self.files:
            return wasiverse.Stat("file", len(self.files[path]))
        return wasiverse.Errno.ENOENT

    def open(self, path: str, *, create: bool, truncate: bool, **_: Any) -> Any:
        if path not in self.dirs and path not in self.files:
            if not create:
                return wasiverse.Errno.ENOENT
            self.files[path] = b""
        elif truncate and path in self.files:
            self.files[path] = b""
        self.opened[self.next] = path
        self.next += 1
        return self.next - 1, self._stat(path)

    def read_at(self, handle: int, offset: int, max_bytes: int) -> bytes:
        return self.files.get(self.opened[handle], b"")[offset : offset + max_bytes]

    def write(self, handle: int, data: bytes, *, offset: int | None, append: bool) -> int:
        path = self.opened[handle]
        held = bytearray(self.files.get(path, b""))
        at = len(held) if append or offset is None else offset
        held[at : at + len(data)] = data
        self.files[path] = bytes(held)
        return len(data)

    def stat_handle(self, handle: int) -> wasiverse.Stat | wasiverse.Errno:
        return self._stat(self.opened[handle])

    def stat_path(self, path: str, **_: Any) -> wasiverse.Stat | wasiverse.Errno:
        return self._stat(path)

    def readdir_page(self, handle: int, cursor: Any, max_entries: int) -> Any:
        return [(p[1:], "file") for p in sorted(self.files)], None

    def rename(self, old_path: str, new_path: str) -> None:
        self.files[new_path] = self.files.pop(old_path)
        self.opened = {h: new_path if p == old_path else p for h, p in self.opened.items()}

    def close(self, handle: int, **_: Any) -> None:
        self.opened.pop(handle, None)

    def set_size(self, handle: int, size: int) -> None:
        path = self.opened[handle]
        self.files[path] = self.files[path][:size].ljust(size, b"\0")

    def set_flags(self, handle: int, **_: Any) -> None:
        return None

    def sync(self, handle: int, **_: Any) -> None:
        return None

    def mkdir(self, path: str) -> wasiverse.Errno:
        return wasiverse.Errno.EPERM

    def remove(self, path: str) -> None:
        self.files.pop(path, None)

    def rmdir(self, path: str) -> wasiverse.Errno:
        return wasiverse.Errno.EPERM


def test_a_renamed_open_file_on_a_handle_mount_takes_its_new_paths_inode(
    artifacts_ready: Path,
) -> None:
    """A log a program rotates by a rename, with a new empty log made at the old name, is told
    apart from the new one by its inode number, so `WatchedFileHandler` writes the records after
    the rotation to the new log, as on a disk and on a mount served by path."""
    code = (
        "import logging, logging.handlers, os\n"
        "handler = logging.handlers.WatchedFileHandler('/m/log')\n"
        "log = logging.getLogger('rotated')\n"
        "log.addHandler(handler)\n"
        "for i in range(5):\n"
        "    log.warning('before %d', i)\n"
        "os.rename('/m/log', '/m/log.1')\n"
        "open('/m/log', 'w').close()\n"
        "for i in range(3):\n"
        "    log.warning('after %d', i)\n"
        "handler.close()\n"
    )
    provider = _RenamingHandles()
    done = wasiverse.run(
        "python", ["-c", code], mounts=[wasiverse.Mount(provider, "/m", writable=True)]
    )
    assert done.stderr == b"", done.stderr.decode("utf-8", "replace")
    assert provider.files["/log"].decode().splitlines() == ["after 0", "after 1", "after 2"]
    assert provider.files["/log.1"].decode().count("before") == 5
    assert b"after" not in provider.files["/log.1"]


REPLACE_OVER_AN_OPEN_FILE = (
    "import os\n"
    "fb = os.open('/m/b', os.O_RDONLY)\n"
    "b0 = os.fstat(fb).st_ino\n"
    "a0 = os.stat('/m/a').st_ino\n"
    "os.replace('/m/a', '/m/b')\n"
    "print(os.fstat(fb).st_ino == b0, os.stat('/m/b').st_ino == a0, a0 != b0)\n"
    "os.close(fb)\n"
    "fb = os.open('/m/b', os.O_RDONLY)\n"
    "print(os.fstat(fb).st_ino == a0)\n"
)


def test_a_file_open_where_a_rename_lands_keeps_its_own_inode(artifacts_ready: Path) -> None:
    """A file open at the path a rename replaces keeps its own inode number, and the path takes
    the moved file's, on a mount served by handle as on one served by path, as on a disk."""
    handles = _RenamingHandles()
    handles.files.update({"/a": b"new", "/b": b"old"})
    paths = _MemProvider({"/a": b"new", "/b": b"old"})
    for provider in (paths, handles):
        done = wasiverse.run(
            "python",
            ["-c", REPLACE_OVER_AN_OPEN_FILE],
            mounts=[wasiverse.Mount(provider, "/m", writable=True)],
        )
        assert done.stderr == b"", done.stderr.decode("utf-8", "replace")
        assert done.stdout == b"True True True\nTrue\n", (provider, done.stdout)


class _FolderHandles(_RenamingHandles):
    """`_RenamingHandles` with folders, whose rename moves a folder and what is under it."""

    def mkdir(self, path: str) -> None:
        self.dirs.add(path)

    def rename(self, old_path: str, new_path: str) -> None:
        def moved(path: str) -> str:
            inside = path == old_path or path.startswith(f"{old_path}/")
            return new_path + path[len(old_path) :] if inside else path

        self.files = {moved(p): data for p, data in self.files.items()}
        self.dirs = {moved(d) for d in self.dirs}
        self.opened = {h: moved(p) for h, p in self.opened.items()}


# A rename of a path onto itself, by its own spelling and by others, of an open file, a file that
# is not open, and a folder with a file in it. Each keeps its number.
RENAME_ONTO_ITSELF = (
    "import os\n"
    "os.mkdir('/m/d')\n"
    "open('/m/d/f', 'w').close()\n"
    "fd = os.open('/m/a', os.O_RDONLY)\n"
    "a = os.fstat(fd).st_ino\n"
    "for there in ('/m/a', '/m//a', '/m/./a', '/m/d/../a'):\n"
    "    os.rename('/m/a', there)\n"
    "os.replace('/m/a', '/m/a')\n"
    "print(os.fstat(fd).st_ino == a, os.stat('/m/a').st_ino == a)\n"
    "os.close(fd)\n"
    "b = os.stat('/m/b').st_ino\n"
    "os.rename('/m/b', '/m/b')\n"
    "print(os.stat('/m/b').st_ino == b)\n"
    "d, f = os.stat('/m/d').st_ino, os.stat('/m/d/f').st_ino\n"
    "os.rename('/m/d', '/m/d')\n"
    "os.rename('/m/d', '/m/d/')\n"
    "print(os.stat('/m/d').st_ino == d, os.stat('/m/d/f').st_ino == f)\n"
)


def test_a_rename_onto_itself_keeps_every_number(artifacts_ready: Path) -> None:
    """A rename of a path onto itself changes nothing, as on Linux: an open file and its path
    keep one number, and a file that is not open and a folder and what it holds keep theirs, on
    a mount served by handle as on one served by path."""
    handles = _FolderHandles()
    handles.files.update({"/a": b"a", "/b": b"b"})
    paths = _MemProvider({"/a": b"a", "/b": b"b"})
    for provider in (paths, handles):
        done = wasiverse.run(
            "python",
            ["-c", RENAME_ONTO_ITSELF],
            mounts=[wasiverse.Mount(provider, "/m", writable=True)],
        )
        assert done.stderr == b"", done.stderr.decode("utf-8", "replace")
        assert done.stdout == b"True True\nTrue\nTrue True\n", (provider, done.stdout)


def test_a_method_that_changes_files_is_typed_to_return_none_or_an_errno() -> None:
    """A type checker refuses a provider whose change returns what its last call gave, such as
    the count `Path.write_bytes` returns, as the adapter refuses it when it runs. A write by
    handle returns its count."""
    nothing = wasiverse.Errno | None
    changes = {
        wasiverse.WritableFileProvider: ("write", "mkdir", "remove", "rmdir", "rename"),
        wasiverse.HandleFileProvider: (
            "set_size",
            "set_flags",
            "sync",
            "close",
            "mkdir",
            "remove",
            "rmdir",
            "rename",
        ),
    }
    for protocol, names in changes.items():
        for name in names:
            hints = typing.get_type_hints(getattr(protocol, name))
            assert hints["return"] == nothing | Awaitable[nothing], (protocol, name)
    count = int | wasiverse.Errno
    hints = typing.get_type_hints(wasiverse.HandleFileProvider.write)
    assert hints["return"] == count | Awaitable[count]


# Providers as a developer writes them, each given to `Mount` as the pages show. Every correct
# one type-checks: sync, `async def`, methods annotated `-> None`, a subclass, a read-only one,
# and one served by handle. A writable mount over a provider whose write returns its count is
# refused, and its ignore comment is then used, which `--strict` holds to.
MOUNTED_PROVIDERS = """
from __future__ import annotations

from wasiverse import Errno, MemorySource, Mount, Stat


class Reads:
    def stat(self, path: str) -> Stat | Errno:
        return Stat("dir") if path == "/" else Errno.ENOENT

    def list(self, path: str) -> list[tuple[str, str]]:
        return []

    def read(self, path: str) -> bytes:
        return b""


class Store(Reads):
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    def write(self, path: str, data: bytes) -> None:
        self.files[path] = data

    def mkdir(self, path: str) -> Errno | None:
        return Errno.EEXIST if path in self.files else None

    def remove(self, path: str) -> None:
        self.files.pop(path, None)

    def rmdir(self, path: str) -> None: ...
    def rename(self, old_path: str, new_path: str) -> None: ...


class Saved(Store):
    def write(self, path: str, data: bytes) -> None:
        super().write(path, data)


class Later(Reads):
    async def write(self, path: str, data: bytes) -> None: ...
    async def mkdir(self, path: str) -> Errno | None:
        return None

    async def remove(self, path: str) -> None: ...
    async def rmdir(self, path: str) -> None: ...
    async def rename(self, old_path: str, new_path: str) -> None: ...


class Counts(Reads):
    def write(self, path: str, data: bytes) -> int:
        return len(data)

    def mkdir(self, path: str) -> None: ...
    def remove(self, path: str) -> None: ...
    def rmdir(self, path: str) -> None: ...
    def rename(self, old_path: str, new_path: str) -> None: ...


class Handles:
    def open(self, path: str, *, folder_only: bool, follow_symlinks: bool, create: bool,
             exclusive: bool, truncate: bool, access: str, append: bool) -> tuple[int, Stat]:
        return 3, Stat("file")

    def read_at(self, handle: int, offset: int, max_bytes: int) -> bytes:
        return b""

    def write(self, handle: int, data: bytes, *, offset: int | None = None,
              append: bool = False) -> int:
        return len(data)

    def set_size(self, handle: int, size: int) -> None: ...
    def set_flags(self, handle: int, *, append: bool = False, nonblock: bool = False) -> None: ...
    def stat_handle(self, handle: int) -> Stat:
        return Stat("file")

    def sync(self, handle: int, *, data_only: bool = False) -> None: ...
    def close(self, handle: int, *, commit: bool = True) -> None: ...
    def readdir_page(self, handle: int, cursor: str | None = None,
                     max_entries: int = 256) -> tuple[list[tuple[str, str]], str | None]:
        return [], None

    def stat_path(self, path: str, *, follow_symlinks: bool = True) -> Stat:
        return Stat("dir")

    def mkdir(self, path: str) -> None: ...
    def remove(self, path: str) -> None: ...
    def rmdir(self, path: str) -> None: ...
    def rename(self, old_path: str, new_path: str) -> None: ...


def writable(flag: bool) -> list[Mount]:
    return [
        Mount(Store(), "/m", writable=True),
        Mount(Saved(), "/m", writable=True),
        Mount(Later(), "/m", writable=True),
        Mount(Handles(), "/h", writable=True),
        Mount(MemorySource({"a": b"a"}), "/m", writable=True),
        Mount(Store(), "/m", writable=flag),
        Mount(Reads(), "/m"),
        Mount(Reads(), "/m", writable=False),
        Mount(Counts(), "/m"),
        Mount(Counts(), "/m", writable=True),  # type: ignore[call-overload]
    ]
"""


def test_a_writable_mount_type_checks_its_providers_changes(tmp_path: Path) -> None:
    """`Mount(provider, path, writable=True)` takes a path provider as a `WritableFileProvider`,
    so `mypy --strict` refuses a write that returns the count `Path.write_bytes` gives in the call
    that makes the mount, and takes every correct provider."""
    mypy = pytest.importorskip("mypy.api")
    source = tmp_path / "mounted.py"
    source.write_text(MOUNTED_PROVIDERS, encoding="utf-8")
    out, err, status = mypy.run(
        [
            "--strict",
            "--python-version",
            "3.11",
            "--cache-dir",
            str(tmp_path / "cache"),
            str(source),
        ]
    )
    assert status == 0, out + err


class _AnswersWrongly(_RenamingHandles):
    """A provider by handle that does each call's work, then returns the value `answers` sets
    for its method in place of its own answer, as `return self.files.pop(path)` would."""

    def __init__(self, answers: dict[str, Any]) -> None:
        super().__init__()
        self.answers = answers
        self.files.update({"/a": b"a", "/b": b"b", "/r": b"r"})
        self.dirs.add("/e")

    def _answer(self, method: str, own: Any) -> Any:
        return self.answers.get(method, own)

    def mkdir(self, path: str) -> Any:  # type: ignore[override]
        self.dirs.add(path)
        return self._answer("mkdir", None)

    def remove(self, path: str) -> Any:
        super().remove(path)
        return self._answer("remove", None)

    def rmdir(self, path: str) -> Any:  # type: ignore[override]
        self.dirs.discard(path)
        return self._answer("rmdir", None)

    def rename(self, old_path: str, new_path: str) -> Any:
        super().rename(old_path, new_path)
        return self._answer("rename", None)

    def set_size(self, handle: int, size: int) -> Any:
        super().set_size(handle, size)
        return self._answer("set_size", None)

    def sync(self, handle: int, **_: Any) -> Any:
        return self._answer("sync", None)

    def close(self, handle: int, **_: Any) -> Any:
        super().close(handle)
        return self._answer("close", None)

    def read_at(self, handle: int, offset: int, max_bytes: int) -> Any:
        return self._answer("read_at", super().read_at(handle, offset, max_bytes))

    def write(self, handle: int, data: bytes, *, offset: int | None, append: bool) -> Any:
        return self._answer("write", super().write(handle, data, offset=offset, append=append))

    def readlink(self, req: dict[str, Any]) -> Any:
        return self._answer("readlink", "target")


EACH_HANDLE_CALL = (
    "import os\n"
    "def t(name, f):\n"
    "    try:\n"
    "        f()\n"
    "        print(name, 'ok')\n"
    "    except OSError as e:\n"
    "        print(name, e.errno)\n"
    "t('mkdir', lambda: os.mkdir('/m/n'))\n"
    "t('remove', lambda: os.remove('/m/a'))\n"
    "t('rmdir', lambda: os.rmdir('/m/e'))\n"
    "t('rename', lambda: os.rename('/m/b', '/m/c'))\n"
    "t('readlink', lambda: os.readlink('/m/r'))\n"
    "fd = os.open('/m/r', os.O_RDWR)\n"
    "t('read', lambda: os.read(fd, 10))\n"
    "t('write', lambda: os.write(fd, b'xy'))\n"
    "t('truncate', lambda: os.ftruncate(fd, 1))\n"
    "t('sync', lambda: os.fsync(fd))\n"
    "t('close', lambda: os.close(fd))\n"
)
CHANGE_MAY_STAND = "The program got EIO, but the change may stand."


def _change_fault(method: str, kind: str) -> str:
    return (
        f"{method}: returned {kind}. {CHANGE_MAY_STAND} Return None or an Errno, not what the last "
        "call gave."
    )


def _write_fault(what: str) -> str:
    return (
        f"write: returned {what}. {CHANGE_MAY_STAND} Return the bytes written, an int from 0 to 2, "
        "or an Errno."
    )


@pytest.mark.parametrize(
    ("answers", "reasons"),
    [
        (
            {
                "mkdir": False,
                "remove": True,
                "rmdir": 0,
                "rename": "done",
                "set_size": False,
                "sync": 1,
                "close": False,
                "read_at": 3,
                "readlink": None,
                "write": True,
            },
            [
                _change_fault("mkdir", "bool"),
                _change_fault("remove", "bool"),
                _change_fault("rmdir", "int"),
                _change_fault("rename", "str"),
                "readlink: returned NoneType, where it returns a str or an Errno",
                "read_at: returned int, where it returns bytes or an Errno",
                _write_fault("bool, which is no count"),
                _change_fault("set_size", "bool"),
                _change_fault("sync", "int"),
                _change_fault("close", "bool"),
            ],
        ),
        (
            {"read_at": "abc", "readlink": b"t", "write": 3},
            [
                "readlink: returned bytes, where it returns a str or an Errno",
                "read_at: returned str, where it returns bytes or an Errno",
                _write_fault("the count 3"),
            ],
        ),
        ({"write": -1}, [_write_fault("the count -1")]),
    ],
    ids=["each_method", "more", "a_negative_count"],
)
def test_a_handle_providers_answer_of_the_wrong_kind_is_a_fault_that_names_it(
    artifacts_ready: Path, answers: dict[str, Any], reasons: list[str]
) -> None:
    """A method that changes files returns None or an Errno, a read bytes or an Errno, `readlink`
    a str, and `write` the count it wrote, from 0 to the bytes it was given. Any other value is
    the provider's fault, whose reason names the method and what it returned, and the program
    gets EIO, never a success, NUL bytes, or the target "None". The change was made."""
    provider = _AnswersWrongly(answers)
    done = wasiverse.run(
        "python", ["-c", EACH_HANDLE_CALL], mounts=[wasiverse.Mount(provider, "/m", writable=True)]
    )
    assert done.stderr == b"", done.stderr.decode("utf-8", "replace")
    wrong = {
        "mkdir": "mkdir",
        "remove": "remove",
        "rmdir": "rmdir",
        "rename": "rename",
        "readlink": "readlink",
        "read_at": "read",
        "write": "write",
        "set_size": "truncate",
        "sync": "sync",
        "close": "close",
    }
    failing = {wrong[method] for method in answers}
    told = [line.split(" ") for line in done.stdout.decode().splitlines()]
    assert told == [[n, "29" if n in failing else "ok"] for n in EACH_HANDLE_WORDS], told
    assert [f.error for f in done.files.faults] == reasons
    if "mkdir" in answers:
        assert "/n" in provider.dirs and "/a" not in provider.files and "/c" in provider.files


def test_a_handle_provider_that_answers_rightly_is_answered(artifacts_ready: Path) -> None:
    """The same calls, each answered as its method says, all pass."""
    provider = _AnswersWrongly({})
    done = wasiverse.run(
        "python", ["-c", EACH_HANDLE_CALL], mounts=[wasiverse.Mount(provider, "/m", writable=True)]
    )
    assert done.stderr == b"", done.stderr.decode("utf-8", "replace")
    assert done.stdout.decode().split() == [w for n in EACH_HANDLE_WORDS for w in (n, "ok")]
    assert done.files.faults == ()
    assert provider.files["/r"] == b"r"


# The record keeps a fault's first 200 characters.
RECORD = 200
_LONG = "L" * 300
_Long = type(_LONG, (), {})


def test_every_reason_for_a_providers_wrong_answer_fits_the_record() -> None:
    """Each reason a provider's wrong answer gives says what came and what to return within the
    record's 200 characters. Each is built here at its longest: the longest method, a type whose
    name is 300 characters, which a reason cuts, and the largest count and size."""
    from wasiverse import _mounts

    adapter = _mounts._HandleMountAdapter(wasiverse.Mount(_AnswersWrongly({}), "/m", writable=True))

    def fits(reason: str, end: str) -> None:
        assert len(reason) <= RECORD, (len(reason), reason)
        assert reason.endswith(end), reason

    for method in ("write", "mkdir", "remove", "rmdir", "rename"):
        fits(f"{method}: {_mounts._change_returned(_Long())}", "not what the last call gave.")
    request = {"data": range(2**53), "handle": 1}
    for op in ("mkdir", "remove", "rmdir", "rename", "set_size", "set_flags", "sync", "close"):
        reply = adapter._encode_result(1, op, "/a", _Long(), request)
        fits(reply["message"], "not what the last call gave.")
    for answer in (_Long(), 10**100, -(10**100)):
        reply = adapter._encode_result(1, "write", "/a", answer, request)
        fits(reply["message"], f"from 0 to {2**53}, or an Errno.")
    for op, end in (("read_at", "bytes or an Errno"), ("readlink", "a str or an Errno")):
        fits(adapter._encode_result(1, op, "/a", _Long(), request)["message"], end)
    reply = adapter._encode_result(1, "write", "/a", True, request)
    fits(reply["message"], f"from 0 to {2**53}, or an Errno.")
    many = (_Long(),) * (2**20)
    for answer in (_Long(), many, (_Long(), wasiverse.Stat("file"))):
        fits(adapter._encode_result(1, "open", "/a", answer, request)["message"], "or an Errno")
    for answer in (_Long(), many, (_Long(), None), ([many], None)):
        reply = adapter._encode_result(1, "readdir_page", "/d", answer, request)
        fits(reply["message"], "or an Errno")


_OPEN_TAKES = "where it returns an (int, Stat) pair or an Errno"
_LIST_TAKES = "where it returns (entries, cursor), each entry a (name, kind) pair, or an Errno"


@pytest.mark.parametrize(
    ("op", "answer", "reason"),
    [
        ("open", None, f"returned NoneType, {_OPEN_TAKES}"),
        ("open", 3, f"returned int, {_OPEN_TAKES}"),
        ("open", (3, wasiverse.Stat("file"), "/a"), f"returned a tuple of 3 items, {_OPEN_TAKES}"),
        (
            "open",
            ("3", wasiverse.Stat("file")),
            f"returned a pair whose handle is str, {_OPEN_TAKES}",
        ),
        (
            "open",
            (True, wasiverse.Stat("file")),
            f"returned a pair whose handle is bool, {_OPEN_TAKES}",
        ),
        ("readdir_page", None, f"returned NoneType, {_LIST_TAKES}"),
        ("readdir_page", ([], None, False), f"returned a tuple of 3 items, {_LIST_TAKES}"),
        ("readdir_page", (5, None), f"returned entries of int, {_LIST_TAKES}"),
        ("readdir_page", ("ab", None), f"returned entries of str, {_LIST_TAKES}"),
        ("readdir_page", ([None], None), f"returned an entry of NoneType, {_LIST_TAKES}"),
        (
            "readdir_page",
            ([("a", "file", "file")], None),
            f"returned an entry of a tuple of 3 items, {_LIST_TAKES}",
        ),
        (
            "write",
            True,
            "returned bool, which is no count. The program got EIO, but the change may stand. "
            "Return the bytes written, an int from 0 to 2, or an Errno.",
        ),
    ],
)
def test_a_handle_providers_open_listing_and_count_of_the_wrong_shape_say_what_came(
    op: str, answer: Any, reason: str
) -> None:
    """An open's answer is a pair of an int handle and a `Stat`, a page of a listing a pair of
    its entries and the next cursor, each entry a pair of a name and a kind, and a write's count
    an int that is not a bool. Any other is the provider's fault, whose reason names what came
    and what the method returns, in the form of every other method's."""
    from wasiverse import _mounts

    adapter = _mounts._HandleMountAdapter(wasiverse.Mount(_AnswersWrongly({}), "/m", writable=True))
    reply = adapter._encode_result(1, op, "/d", answer, {"data": b"xy", "handle": 1})
    assert (reply["errno"], reply["is_fault"]) == (int(wasiverse.Errno.EIO), True)
    assert reply["message"] == f"{op}: {reason}"
    for good in ([3, wasiverse.Stat("file")], (3, wasiverse.Stat("file"))):
        assert adapter._encode_result(1, "open", "/a", good, {})["handle"] == 3
    page = adapter._encode_result(1, "readdir_page", "/d", (iter([["a", "file"]]), "c"), {})
    assert [entry[:2] for entry in page["entries"]] == [("a", "file")]


EACH_HANDLE_WORDS = (
    "mkdir",
    "remove",
    "rmdir",
    "rename",
    "readlink",
    "read",
    "write",
    "truncate",
    "sync",
    "close",
)


def test_default_root_false_has_nothing_writable_and_symlink_root_never_mutates_disk(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    # Default root=False grants nothing writable: neither /tmp nor $HOME may be written.
    ro_check = wasiverse.run(
        "python",
        [
            "-c",
            "import os\n"
            "for path in ['/tmp/escape.txt', os.environ['HOME'] + '/home_escape.txt']:\n"
            "    try:\n"
            "        open(path, 'w').write('x')\n"
            "        raise AssertionError('unexpected write succeeded: ' + path)\n"
            "    except OSError:\n"
            "        pass\n"
            "print('nothing-writable')\n",
        ],
    )
    assert ro_check.exit_code == 0, ro_check.stderr.decode("utf-8", "replace")
    assert ro_check.stdout.strip() == b"nothing-writable"

    # Passing a symlink as root= must fail BEFORE creating any subdirectories on target.
    real_target = tmp_path / "real_target"
    real_target.mkdir()
    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(real_target)
    with pytest.raises(ValueError, match="symlink|root"):
        wasiverse.run("python", ["-c", "pass"], root=sym_root)
    assert list(real_target.iterdir()) == []

    # Reserved _PYTHON_* env keys must be rejected.
    with pytest.raises(ValueError) as reserved:
        wasiverse.run("python", ["-c", "pass"], env={"_PYTHON_SYSCONFIGDATA_PATH": "/bad"})
    assert str(reserved.value) == (
        "env key '_PYTHON_SYSCONFIGDATA_PATH' is reserved: a name that begins with _PYTHON_ "
        "steers CPython's start"
    )


def test_a_guest_sees_only_its_root(artifacts_ready: Path, tmp_path: Path) -> None:
    """A guest given a writable root lists exactly what that folder holds, cannot climb above it
    and sees nothing of the host. The runner makes `tmp` in a writable root, so the guest lists
    it and the folder keeps it; nothing else is added."""
    root = tmp_path / "root"
    (root / "data").mkdir(parents=True)
    (root / "data" / "x.txt").write_text("x", encoding="utf-8")
    done = wasiverse.run(
        "python",
        [
            "-c",
            "import os\n"
            "print(sorted(os.listdir('/')))\n"
            "try:\n"
            "    up = sorted(os.listdir('/..'))\n"
            "except OSError:\n"
            "    up = 'refused'\n"
            "print(up)\n"
            "print(os.path.exists('/etc/hosts'))\n",
        ],
        root=root,
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    root_listing = str(sorted(p.name for p in root.iterdir()))
    lines = done.stdout.decode("utf-8").splitlines()
    assert root_listing == "['data', 'tmp']", f"the runner left {root_listing} in the root"
    assert lines[0] == root_listing, f"/ lists {lines[0]}, the root holds {root_listing}"
    assert lines[1] in ("refused", root_listing), f"/.. escaped the root: {lines[1]}"
    assert lines[2] == "False", "the guest sees /etc/hosts"


def test_mount_staging_cap_refuses_oversize_ftruncate_and_sparse_write(
    artifacts_ready: Path,
) -> None:
    prov = _MemProvider()
    cap_bytes = 64 * 1024 * 1024
    done = wasiverse.run(
        "python",
        [
            "-c",
            "import errno, os\n"
            "with open('/m/big.bin', 'wb', buffering=0) as f:\n"
            "    try:\n"
            "        os.ftruncate(f.fileno(), 70 * 1024 * 1024)\n"
            "        raise AssertionError('ftruncate should fail with EFBIG')\n"
            "    except OSError as e:\n"
            "        assert e.errno == errno.EFBIG, e\n"
            "    f.seek(70 * 1024 * 1024)\n"
            "    try:\n"
            "        f.write(b'x')\n"
            "        raise AssertionError('sparse write should fail with EFBIG')\n"
            "    except OSError as e:\n"
            "        assert e.errno == errno.EFBIG, e\n"
            "print('efbig-ok')\n",
        ],
        mounts=[wasiverse.Mount(prov, "/m", writable=True)],
        max_memory_bytes=cap_bytes,
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout.strip() == b"efbig-ok"
    assert done.files is not None
    assert any(r.errno == wasiverse.Errno.EFBIG and r.cause == "limit" for r in done.files.refused)


def test_missing_host_root_overlap_and_atomic_validation(
    artifacts_ready: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sib_parent = tmp_path / "sib_parent"
    sib_parent.mkdir()
    missing_cache = sib_parent / "my_cache_missing"
    missing_root_ok = sib_parent / "my_root_missing"

    # Non-existent root= under a shared parent with cache must succeed (pre-warmed cache).
    res = wasiverse.run(
        "python",
        ["-c", "open('/ok.txt', 'w').write('yes'); print(open('/ok.txt').read())"],
        root=missing_root_ok,
    )
    assert res.exit_code == 0, res.stderr.decode("utf-8", "replace")
    assert res.stdout.strip() == b"yes"
    assert (missing_root_ok / "ok.txt").read_text(encoding="utf-8") == "yes"

    # Non-existent root= paired with a refused grant must NOT be created on disk.
    uncreated_root = sib_parent / "should_not_exist"
    with pytest.raises(ValueError, match="overlap"):
        wasiverse.run(
            "python",
            ["-c", "pass"],
            root=uncreated_root,
            grants=[wasiverse.Grant(artifacts_ready, "/bad", writable=True)],
        )
    assert not uncreated_root.exists()

    # Non-existent root= beside vs inside a non-existent $WASIVERSE_CACHE (via fast run_wasm).
    minimal_wasm = bytes(
        [
            0x00,
            0x61,
            0x73,
            0x6D,
            0x01,
            0x00,
            0x00,
            0x00,
            0x01,
            0x04,
            0x01,
            0x60,
            0x00,
            0x00,
            0x03,
            0x02,
            0x01,
            0x00,
            0x07,
            0x0A,
            0x01,
            0x06,
            *b"_start",
            0x00,
            0x00,
            0x0A,
            0x04,
            0x01,
            0x02,
            0x00,
            0x0B,
        ]
    )
    monkeypatch.setenv("WASIVERSE_CACHE", str(missing_cache))
    sibling_root = sib_parent / "sibling_missing_root"
    ok_sib = run_wasm_both(minimal_wasm, root=sibling_root)
    assert ok_sib.exit_code == 0
    assert sibling_root.is_dir()
    async_root = sib_parent / "sibling_missing_root_async"
    assert not async_root.exists()
    ok_async = run_wasm_through_async(minimal_wasm, root=async_root)
    assert ok_async.exit_code == 0
    assert async_root.is_dir()

    bad_nested = missing_cache / "sub"
    raises_both(ValueError, "overlap", minimal_wasm, root=bad_nested)
    assert not bad_nested.exists()
    assert not missing_cache.exists()


def test_the_staged_bytes_bound_is_the_front_doors() -> None:
    """The bytes Python's served mounts may hold together are the number the front door decides:
    the memory limit when it is smaller than 64 MiB, else 64 MiB."""
    from wasiverse import _run, _validate

    for memory, bound in ((64 << 10, 64 << 10), (None, 64 << 20), (1 << 30, 64 << 20)):
        limits = _validate._check_limits({"max_memory_bytes": memory})
        assert _run.dispatcher((), limits).staging.staging_limit == bound
    # A call that names no memory limit gets the front door's, and the bound that follows from it.
    assert _run.dispatcher((), _validate._check_limits({})).staging.staging_limit == 64 << 20


def test_a_second_large_file_in_a_served_mount_is_refused(artifacts_ready: Path) -> None:
    """With the default limits, served mounts hold at most 64 MiB of writes not yet closed: a
    first file of 40 MiB is kept, and a second one written while the first is open is refused."""
    prov = _MemProvider()
    done = wasiverse.run(
        "python",
        [
            "-c",
            "import errno\n"
            "block = b'x' * (40 << 20)\n"
            "one = open('/m/one.bin', 'wb')\n"
            "one.write(block)\n"
            "one.flush()\n"
            "try:\n"
            "    with open('/m/two.bin', 'wb') as f:\n"
            "        f.write(block)\n"
            "    print('kept')\n"
            "except OSError as e:\n"
            "    print('refused', errno.errorcode[e.errno])\n"
            "one.close()\n",
        ],
        mounts=[wasiverse.Mount(prov, "/m", writable=True)],
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout.startswith(b"refused"), done.stdout
    assert len(prov.files["/one.bin"]) == 40 << 20
