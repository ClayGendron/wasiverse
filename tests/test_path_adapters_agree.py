"""Python and Node each turn a mount served by path into the engine's open handles, with an
adapter of their own. Until the two are one, these checks hold them to the same answers.

Each case of `conformance/adapters.json` runs one Python program over the same in-memory provider
through both libraries: Python here, and Node in a child process through
`conformance/adapter_driver.mjs`. The provider is mounted writable at `/w`, and a second one,
read-only, at `/r`. Each library runs each case three ways: a run that blocks, an async run
whose provider is async, and an async run whose provider is not. Python's async run is stopped
by cancelling its task, which gives no result, so a case that cancels runs blocking in Python.
A case that holds what a run that blocks does runs blocking in both, each way.

A case names the adapter's rule it holds: the handle table, an open with truncate, a created
file, a rename or a removal of an open file, the bound on staged bytes, when a write reaches
the provider, a staged file that keeps what the provider was given and reads zeros where it
grew, what a stop leaves behind, a failed lookup at a create, setting times and reading a link,
which errors are answers and which are faults, the cut on a fault's reason, the caps on the
record, a cancel set inside a provider call, a path whose last part is `.`, a name with a
colon, every errno a provider may raise, what a method that changes files returns, a root that
`stat` calls a file, the inode a rename keeps, a listing of a removed folder, a truncating open
beside another open file, a read-only mount, the creates, mkdirs, removes, and renames Linux
refuses, which reach no method that changes anything, an open that asks for a folder, what a
stat gives and what the adapter makes, an errno a lookup returns, and an emptying open whose
lookup is refused, a promise or a coroutine in a run that blocks, the inode a renamed open file
keeps on a path mount and on a mount served by handle, at `/h`, over the same files, the inode
of a file made where an open one was removed and of each file under a renamed folder, and a
handle provider's answer of the wrong kind or a stat with a key it does not take. The program's
output, the calls each provider was asked in their order, the providers' trees after the run, and
the run's file record must be the same in both, and the same each way it runs.

The Node side needs Node and the addon, and is skipped where either is absent. Where
`WASIVERSE_REQUIRE_JAVASCRIPT` is 1, as in the job that builds the addon, that is a failure.
"""

from __future__ import annotations

import asyncio
import errno
import json
import shutil
import subprocess
import threading
from functools import cache
from typing import Any

import pytest
import wasiverse
from wasiverse import Errno, Mount, Stat

from tests._fixtures import (
    REPO_ROOT,
    REQUIRE_JAVASCRIPT,
    TEST_ARTIFACTS_DIR,
    TEST_CACHE_DIR,
    _wasiverse_test_env,
    absent,
    artifacts_ready,
)
from tests._install import clean_env

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

CASES_PATH = REPO_ROOT / "conformance" / "adapters.json"
DRIVER = REPO_ROOT / "conformance" / "adapter_driver.mjs"
ADDON = REPO_ROOT / "crates" / "wasiverse-node" / "wasiverse.node"
CASES: list[dict[str, Any]] = json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]


# The provider's methods that change what it holds. A case's `changes` are the calls to them.
CHANGING = ("write", "mkdir", "remove", "rmdir", "rename")


def _parent(path: str) -> str:
    at = path.rfind("/")
    return "/" if at <= 0 else path[:at]


class Tree:
    """A folder tree in memory that logs each call it answers, as the Node driver's does, and
    sets `cancel` when it is asked the call `cancel_on` names."""

    def __init__(
        self, case: dict[str, Any], files: dict[str, str], cancel: threading.Event
    ) -> None:
        self.files = {p: text.encode("latin-1") for p, text in files.items()}
        # A folder of many empty files, `[folder, count]`, named by number, too many to list.
        if "many" in case:
            folder, count = case["many"]
            self.files.update({f"{folder}/f{i:04d}": b"" for i in range(count)})
        self.denied = set(case.get("denied", []))
        self.refuses_changes = set(case.get("refuses_changes", []))
        self.raises: dict[str, list[str]] = case.get("raises", {})
        self.dirs = {"/"}
        for p in self.files:
            d = _parent(p)
            while d != "/":
                self.dirs.add(d)
                d = _parent(d)
        self.log: list[list[str]] = []
        self.cancel_on: list[str] | None = case.get("cancel_on")
        self.cancel = cancel
        self.write_returns: Any = case.get("write_returns")
        # The value each method that changes files returns in place of nothing, by method and
        # path, once it has made its change.
        self.change_returns: dict[str, Any] = case.get("change_returns", {})
        self.root_is_file: bool = case.get("root_is_file", False)
        # The time each `stat` gives, in nanoseconds; digits in the case, since it is past 2^53.
        self.mtime_ns = int(case.get("mtime_ns", "0"))
        # The answer each call gives in place of its own, by method and path, such as a stat
        # with no kind or a listing with a name `..`, each a fault in both libraries.
        self.answers: dict[str, Any] = case.get("answers", {})
        # The errno each lookup returns, rather than raises, by method and path.
        self.returns = {(m, path): Errno[name] for m, path, name in case.get("returns", [])}

    def _asked(self, *entry: str) -> Errno | None:
        """Log the call, and give the trouble the case sets for its path: EACCES for a denied
        path, EACCES for a change to a path whose changes it refuses, or the error it raises: an
        `OSError` of the errno it names, or a `TypeError`."""
        self.log.append(list(entry))
        if self.cancel_on is not None and list(entry[:2]) == self.cancel_on:
            self.cancel.set()
        path = entry[1]
        if path in self.raises:
            kind, message = self.raises[path]
            if kind == "TypeError":
                raise TypeError(message)
            number = getattr(errno, kind, None)
            if number is None:
                # This host has no number for it, and a returned errno is the same answer.
                return Errno[kind]
            raise OSError(number, message)
        if (entry[0], path) in self.returns:
            return self.returns[(entry[0], path)]
        if entry[0] in CHANGING and path in self.refuses_changes:
            return Errno.EACCES
        return Errno.EACCES if path in self.denied else None

    def _children(self, path: str) -> list[tuple[str, str]]:
        prefix = "/" if path == "/" else f"{path}/"
        out = [
            (p[len(prefix) :], "file")
            for p in self.files
            if p.startswith(prefix) and "/" not in p[len(prefix) :]
        ]
        out += [
            (d[len(prefix) :], "dir")
            for d in self.dirs
            if d != path and d.startswith(prefix) and "/" not in d[len(prefix) :]
        ]
        return sorted(out)

    def stat(self, path: str) -> Stat | Errno:
        trouble = self._asked("stat", path)
        if trouble is not None:
            return trouble
        if f"stat {path}" in self.answers:
            return _bad_answer(self.answers[f"stat {path}"])  # type: ignore[no-any-return]
        if path == "/" and self.root_is_file:
            return Stat("file", mtime_ns=self.mtime_ns)
        if path in self.dirs:
            return Stat("dir", mtime_ns=self.mtime_ns)
        if path in self.files:
            return Stat("file", len(self.files[path]), mtime_ns=self.mtime_ns)
        return Errno.ENOENT

    def list(self, path: str) -> list[tuple[str, str]] | Errno:
        trouble = self._asked("list", path)
        if trouble is not None:
            return trouble
        if f"list {path}" in self.answers:
            return _bad_answer(self.answers[f"list {path}"])  # type: ignore[no-any-return]
        if path in self.files:
            return Errno.ENOTDIR
        if path not in self.dirs:
            return Errno.ENOENT
        return self._children(path)

    def read(self, path: str) -> bytes | Errno:
        trouble = self._asked("read", path)
        if trouble is not None:
            return trouble
        if path in self.dirs:
            return Errno.EISDIR
        return self.files.get(path, Errno.ENOENT)

    def write(self, path: str, data: bytes) -> Any:
        trouble = self._asked("write", path, bytes(data).decode("latin-1"))
        if trouble is not None:
            return trouble
        if path in self.dirs:
            return Errno.EISDIR
        if _parent(path) not in self.dirs:
            return Errno.ENOENT
        # A case may have each write answer an errno, which keeps nothing.
        if isinstance(self.write_returns, dict):
            return Errno[self.write_returns["errno"]]
        self.files[path] = bytes(data)
        return self.change_returns.get(f"write {path}", self.write_returns)

    def mkdir(self, path: str) -> Any:
        trouble = self._asked("mkdir", path)
        if trouble is not None:
            return trouble
        if path in self.dirs or path in self.files:
            return Errno.EEXIST
        if _parent(path) not in self.dirs:
            return Errno.ENOENT
        self.dirs.add(path)
        return self.change_returns.get(f"mkdir {path}")

    def remove(self, path: str) -> Any:
        trouble = self._asked("remove", path)
        if trouble is not None:
            return trouble
        if path in self.dirs:
            return Errno.EISDIR
        if self.files.pop(path, None) is None:
            return Errno.ENOENT
        return self.change_returns.get(f"remove {path}")

    def rmdir(self, path: str) -> Any:
        trouble = self._asked("rmdir", path)
        if trouble is not None:
            return trouble
        if path in self.files:
            return Errno.ENOTDIR
        if path not in self.dirs:
            return Errno.ENOENT
        if self._children(path):
            return Errno.ENOTEMPTY
        self.dirs.discard(path)
        return self.change_returns.get(f"rmdir {path}")

    def rename(self, old_path: str, new_path: str) -> Any:
        trouble = self._asked("rename", old_path, new_path)
        if trouble is not None:
            return trouble
        if old_path in self.dirs:

            def moved(path: str) -> str:
                inside = path == old_path or path.startswith(f"{old_path}/")
                return new_path + path[len(old_path) :] if inside else path

            self.dirs = {moved(d) for d in self.dirs}
            self.files = {moved(p): data for p, data in self.files.items()}
            return self.change_returns.get(f"rename {old_path}")
        if old_path not in self.files:
            return Errno.ENOENT
        self.files[new_path] = self.files.pop(old_path)
        return self.change_returns.get(f"rename {old_path}")

    def tree(self) -> dict[str, Any]:
        files = {p: data.decode("latin-1") for p, data in sorted(self.files.items())}
        return {"files": files, "dirs": sorted(self.dirs)}


class AsyncTree(Tree):
    """The same tree, whose every method is `async def`."""

    async def stat(self, path: str) -> Stat | Errno:  # type: ignore[override]
        return Tree.stat(self, path)

    async def list(self, path: str) -> list[tuple[str, str]] | Errno:  # type: ignore[override]
        return Tree.list(self, path)

    async def read(self, path: str) -> bytes | Errno:  # type: ignore[override]
        return Tree.read(self, path)

    async def write(self, path: str, data: bytes) -> Any:
        return Tree.write(self, path, data)

    async def mkdir(self, path: str) -> Any:
        return Tree.mkdir(self, path)

    async def remove(self, path: str) -> Any:
        return Tree.remove(self, path)

    async def rmdir(self, path: str) -> Any:
        return Tree.rmdir(self, path)

    async def rename(self, old_path: str, new_path: str) -> Any:
        return Tree.rename(self, old_path, new_path)


class _StatWithAKey(Stat):
    """A stat that carries a key a stat does not take, as a Node stat with an `inode` would."""


def _bad_answer(spec: Any) -> Any:
    """The answer a case sets for one call, as Python spells it: `null` is None, a stat is an
    object of `kind`, `size`, `mtime`, and `extra`, and a listing is a list of entries, each a
    `[name, kind]` pair, or with a third item for a key an entry does not take."""
    if spec is None:
        return None
    if isinstance(spec, list):
        return [tuple(entry) for entry in spec]
    kind = None if spec.get("kind") == "$absent" else spec.get("kind")
    made = _StatWithAKey if spec.get("extra") else Stat
    return made(kind, spec.get("size", 0), mtime_ns=spec.get("mtime", 0))  # type: ignore[arg-type]


def _never_awaited(tree: Tree, awaits: list[str]) -> None:
    """Make each call a case names, by method and path, log itself and return a coroutine that
    would fail, as a provider written for `run_async` does in a run that blocks. Node's driver
    returns a promise that rejects."""
    for method in {call.split(" ", 1)[0] for call in awaits}:
        plain = getattr(tree, method)

        def call(path: str, *rest: Any, plain: Any = plain, method: str = method) -> Any:
            if f"{method} {path}" not in awaits:
                return plain(path, *rest)
            tree.log.append([method, path])

            async def later() -> None:
                raise OSError(errno.ENOSPC, "full")

            return later()

        setattr(tree, method, call)


class Handles:
    """A provider that serves by handle, at `/h`, which logs each call's name and paths and
    finds nothing, as Node's does. With `file`, it serves `/f.txt` as handle 1, and answers each
    call whose reply carries no value with nothing."""

    def __init__(self, file: bool = False) -> None:
        self.log: list[list[str]] = []
        if file:
            self.open = self._open  # type: ignore[method-assign]
            self.stat_handle = self._stat_handle  # type: ignore[method-assign]
            self.write = self._write  # type: ignore[method-assign]
            for name in ("sync", "set_size", "set_flags", "close"):
                setattr(self, name, self._nothing(name))

    def _open(self, path: str, **_: Any) -> Any:
        self.log.append(["open", path])
        if path != "/f.txt":
            raise OSError(errno.ENOENT, "missing")
        return 1, Stat("file", 0)

    def _stat_handle(self, handle: int) -> Any:
        self.log.append(["stat_handle"])
        return Stat("file", 0)

    def _write(self, handle: int, data: bytes, **_: Any) -> int:
        self.log.append(["write"])
        return len(data)

    def _nothing(self, name: str) -> Any:
        def call(*args: Any, **_: Any) -> None:
            self.log.append([name])

        return call

    def read_at(self, handle: int, offset: int, max_bytes: int) -> Any:
        return self._asked("read_at")

    def _asked(self, name: str, *paths: Any) -> Any:
        self.log.append([name, *(p for p in paths if isinstance(p, str))])
        raise OSError(errno.ENOENT, "missing")

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *args, **_: self._asked(name, *args)


class HandleTree:
    """A provider that serves by handle, at `/h`, over files in memory, as Node's driver does.
    It returns each errno it gives, as a handle provider may. A file's size is the one the case
    sets for it, where it sets one, but at its open for a file whose size the case sets late.
    Once a call has done its work, it returns the value the case sets for its method and path,
    where it sets one, in place of its own answer: Node's driver gives the same value as its
    reply, or as a write's count."""

    def __init__(self, case: dict[str, Any]) -> None:
        self.files = {p: text.encode("latin-1") for p, text in case["handle_files"].items()}
        self.sizes = {p: int(n) for p, n in case.get("handle_sizes", {}).items()}
        self.late = set(case.get("handle_late_sizes", []))
        self.dirs = {"/"}
        for p in self.files:
            d = _parent(p)
            while d != "/":
                self.dirs.add(d)
                d = _parent(d)
        # The path each open handle names, moved by a rename as the file it names moves.
        self.opened: dict[int, str] = {}
        self.next_handle = 1
        self.returns: dict[str, Any] = case.get("handle_returns", {})
        # The paths whose stat holds a key a stat does not take: Python's is a `Stat` subclass,
        # and Node's names its kind as a path stat would.
        self.extra = set(case.get("handle_stat_extra", []))
        # The paths whose open or listing holds an item it does not take, by which answer holds
        # it: Python's is a third item where a pair is taken, and Node's a key.
        self.reply_extra: dict[str, str] = case.get("handle_reply_extra", {})

    def _answer(self, method: str, path: str, own: Any) -> Any:
        return self.returns.get(f"{method} {path}", own)

    def _stat(self, path: str, *, at_open: bool = False) -> Stat | Errno:
        if path in self.dirs:
            return Stat("dir")
        if path not in self.files:
            return Errno.ENOENT
        if path in self.extra:
            return _StatWithAKey("file", len(self.files[path]))
        if path in self.sizes and not (at_open and path in self.late):
            return Stat("file", self.sizes[path])
        return Stat("file", len(self.files[path]))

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
    ) -> Any:
        if path not in self.dirs and path not in self.files:
            if not create:
                return Errno.ENOENT
            if _parent(path) not in self.dirs:
                return Errno.ENOENT
            self.files[path] = b""
        elif create and exclusive:
            return Errno.EEXIST
        elif folder_only and path not in self.dirs:
            return Errno.ENOTDIR
        elif truncate and path in self.files:
            self.files[path] = b""
        handle = self.next_handle
        self.next_handle += 1
        self.opened[handle] = path
        opened = (handle, self._stat(path, at_open=True))
        if self.reply_extra.get(path) == "open":
            return (*opened, path)
        return self._answer("open", path, opened)

    def read_at(self, handle: int, offset: int, max_bytes: int) -> Any:
        path = self.opened[handle]
        return self._answer("read_at", path, self.files.get(path, b"")[offset : offset + max_bytes])

    def write(self, handle: int, data: bytes, *, offset: int | None, append: bool) -> Any:
        path = self.opened[handle]
        held = bytearray(self.files.get(path, b""))
        at = len(held) if append or offset is None else offset
        held[len(held) : at] = b"\x00" * max(0, at - len(held))
        held[at : at + len(data)] = data
        self.files[path] = bytes(held)
        return self._answer("write", path, len(data))

    def set_size(self, handle: int, size: int) -> Any:
        path = self.opened[handle]
        self.files[path] = self.files.get(path, b"")[:size].ljust(size, b"\x00")
        return self._answer("set_size", path, None)

    def set_flags(self, handle: int, *, append: bool, nonblock: bool) -> None:
        return None

    def stat_handle(self, handle: int) -> Any:
        path = self.opened[handle]
        return self._answer("stat_handle", path, self._stat(path))

    def sync(self, handle: int, *, data_only: bool) -> Any:
        return self._answer("sync", self.opened[handle], None)

    def close(self, handle: int, *, commit: bool) -> Any:
        return self._answer("close", self.opened.pop(handle, ""), None)

    def readdir_page(self, handle: int, cursor: str | None, max_entries: int) -> Any:
        path = self.opened[handle]
        prefix = "/" if path == "/" else f"{path}/"
        names = {
            p[len(prefix) :]
            for p in (*self.files, *self.dirs)
            if p != path and p.startswith(prefix) and "/" not in p[len(prefix) :]
        }
        entries: list[tuple[str, ...]] = [
            (n, "dir" if prefix + n in self.dirs else "file") for n in sorted(names)
        ]
        if self.reply_extra.get(path) == "entry":
            entries = [(*entry, entry[1]) for entry in entries]
        if self.reply_extra.get(path) == "page":
            return entries, None, False
        return self._answer("readdir_page", path, (entries, None))

    def stat_path(self, path: str, *, follow_symlinks: bool) -> Any:
        return self._answer("stat_path", path, self._stat(path))

    def mkdir(self, path: str) -> Any:
        if path in self.dirs or path in self.files:
            return Errno.EEXIST
        if _parent(path) not in self.dirs:
            return Errno.ENOENT
        self.dirs.add(path)
        return self._answer("mkdir", path, None)

    def remove(self, path: str) -> Any:
        if path in self.dirs:
            return Errno.EISDIR
        if self.files.pop(path, None) is None:
            return Errno.ENOENT
        return self._answer("remove", path, None)

    def rmdir(self, path: str) -> Any:
        if path in self.files:
            return Errno.ENOTDIR
        if path not in self.dirs:
            return Errno.ENOENT
        if any(p.startswith(f"{path}/") for p in (*self.files, *self.dirs)):
            return Errno.ENOTEMPTY
        self.dirs.discard(path)
        return self._answer("rmdir", path, None)

    def rename(self, old_path: str, new_path: str) -> Any:
        if old_path not in self.files and old_path not in self.dirs:
            return Errno.ENOENT
        # A file at the destination is replaced.
        if new_path != old_path:
            self.files.pop(new_path, None)

        def moved(path: str) -> str:
            inside = path == old_path or path.startswith(f"{old_path}/")
            return new_path + path[len(old_path) :] if inside else path

        self.files = {moved(p): data for p, data in self.files.items()}
        self.dirs = {moved(d) for d in self.dirs}
        self.opened = {h: moved(p) for h, p in self.opened.items()}
        return self._answer("rename", old_path, None)


# A run that blocks, an async run whose provider is async, and an async run whose provider is not.
MODES = ("sync", "async", "async_sync")


@cache
def python_row(case_id: str, mode: str) -> dict[str, Any]:
    case = next(c for c in CASES if c["id"] == case_id)
    # A case that cancels, or one that holds what a run that blocks does, runs blocking.
    if "cancel_on" in case or case.get("blocking"):
        mode = "sync"
    cancel = threading.Event()
    kind = AsyncTree if mode == "async" else Tree
    tree = kind(case, case["files"], cancel)
    read_only = kind(case, case.get("read_only_files", {}), cancel)
    _never_awaited(tree, case.get("awaits", []))
    mounts = [Mount(tree, "/w", writable=True), Mount(read_only, "/r")]
    handles = Handles(case.get("handle_mount") == "file")
    if case.get("handle_mount"):
        mounts.append(Mount(handles, "/h", writable=True))
    elif "handle_files" in case:
        mounts.append(Mount(HandleTree(case), "/h", writable=True))
    options = case.get("options", {})
    args = ["-c", case["code"]]
    if mode == "sync":
        done = wasiverse.run("python", args, mounts=mounts, cancel=cancel, **options)
    else:
        done = asyncio.run(wasiverse.run_async("python", args, mounts=mounts, **options))
    return {
        "id": case["id"],
        "exit_code": done.exit_code,
        "stopped": done.stopped,
        "stdout": done.stdout.decode(),
        "stderr": done.stderr.decode(),
        "asked": tree.log,
        "read_only_asked": read_only.log,
        "handle_asked": handles.log,
        "tree": tree.tree(),
        "read_only_tree": read_only.tree(),
        "calls": dict(done.files.calls),
        "refused": [
            [r.mount, r.method, list(r.paths), r.errno.name, r.at, r.cause]
            for r in done.files.refused
        ],
        "refused_total": done.files.refused_total,
        # A case whose faults come from a provider's own mistakes holds each fault's method and
        # path. Each library words the reason in its own terms, such as a Python type's name.
        "faults": [
            [f.method, f.path] if case.get("faults_by_place") else [f.method, f.path, f.error]
            for f in done.files.faults
        ],
    }


@cache
def node_rows() -> dict[tuple[str, str], dict[str, Any]]:
    """Every case's row from Node, each way it runs, run once in a child process."""
    node = shutil.which("node")
    if node is None or not ADDON.is_file():
        absent("node or the addon (wasiverse.node) is absent", REQUIRE_JAVASCRIPT)
    env = clean_env(WASIVERSE_STORE=str(TEST_ARTIFACTS_DIR), WASIVERSE_CACHE=str(TEST_CACHE_DIR))
    done = subprocess.run(
        [node, str(DRIVER)],
        env=env,
        cwd=REPO_ROOT,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    assert done.returncode == 0, done.stderr.decode()
    return {(row.pop("mode"), row["id"]): row for row in json.loads(done.stdout)}


@pytest.mark.usefixtures("artifacts_ready")
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_python_and_node_serve_a_path_mount_alike(case: dict[str, Any], mode: str) -> None:
    """The program sees the same, each provider is asked the same calls in the same order and
    ends with the same tree, and the run's file record is the same, in each library and each
    way it runs. Where a case says what the rule gives, Python gives it."""
    nodes = node_rows()
    python = python_row(case["id"], mode)
    assert python["stderr"] == "", python["stderr"]
    for key, want in case.get("expect", {}).items():
        if key == "changes":
            got = [call for call in python["asked"] if call[0] in CHANGING]
        elif key.endswith("_count"):
            got = len(python[key[: -len("_count")]])
        else:
            got = python[key]
        assert got == want, (key, got)
    assert python == python_row(case["id"], "sync")
    assert python == nodes[(mode, case["id"])]


def test_each_case_names_a_rule_once() -> None:
    """The cases file holds each case once, each with a program and a starting tree, and no case
    is expected to fail."""
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids)) == 60
    assert all({"id", "files", "code"} <= set(c) for c in CASES)
    assert not any("differs" in c for c in CASES)


def test_the_errno_case_raises_every_errno_a_provider_may_give() -> None:
    """The case that raises each errno raises every one Python's `Errno` names, and Node's driver
    checks the same of Node's `Errno`."""
    case = next(
        c for c in CASES if c["id"] == "every_errno_a_provider_raises_is_the_programs_answer"
    )
    assert sorted(path[1:] for path in case["raises"]) == sorted(Errno.__members__)
