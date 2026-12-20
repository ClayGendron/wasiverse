"""Python and Node each turn a mount served by path into the engine's open handles, with an
adapter of their own. Until the two are one, these checks hold them to the same answers.

Each case of `conformance/adapters.json` runs one Python program over the same in-memory provider
through both libraries: Python here, and Node in a child process through
`conformance/adapter_driver.mjs`. A case names the adapter's rule it holds: the handle table, an
open with truncate, a created file, a rename or a removal of an open file, the bound on staged
bytes, when a write reaches the provider, what a stop leaves behind, a failed lookup at a
create, setting times and reading a link, which errors are answers and which are faults, the
cut on a fault's reason, the caps on the record, a cancel set inside a provider call, and a path
whose last part is `.`. The program's output, the calls the provider was asked in their order,
the provider's tree after the run, and the run's file record must be the same in both.

The Node side needs Node and the addon, and is skipped where either is absent. Where
`WASIVERSE_REQUIRE_JAVASCRIPT` is 1, as in the job that builds the addon, that is a failure.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import threading
from functools import cache
from typing import Any

import pytest
import wasiverse
from wasiverse import Errno, Mount, Stat

from tests_wasiverse._fixtures import (
    REPO_ROOT,
    TEST_ARTIFACTS_DIR,
    TEST_CACHE_DIR,
    _wasiverse_test_env,
    artifacts_ready,
)
from tests_wasiverse._install import clean_env

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

CASES_PATH = REPO_ROOT / "conformance" / "adapters.json"
DRIVER = REPO_ROOT / "conformance" / "adapter_driver.mjs"
ADDON = REPO_ROOT / "crates" / "wasiverse-node" / "wasiverse.node"
REQUIRE_JAVASCRIPT = "WASIVERSE_REQUIRE_JAVASCRIPT"
CASES: list[dict[str, Any]] = json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]


def _parent(path: str) -> str:
    at = path.rfind("/")
    return "/" if at <= 0 else path[:at]


class Tree:
    """A folder tree in memory that logs each call it answers, as the Node driver's does, and
    sets `cancel` when it is asked the call `cancel_on` names."""

    def __init__(self, case: dict[str, Any], cancel: threading.Event) -> None:
        files: dict[str, str] = case["files"]
        self.files = {p: text.encode("latin-1") for p, text in files.items()}
        self.denied = set(case.get("denied", []))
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

    def _asked(self, *entry: str) -> Errno | None:
        """Log the call, and give the trouble the case sets for its path: EACCES for a denied
        path, or the error it raises."""
        self.log.append(list(entry))
        if self.cancel_on is not None and list(entry[:2]) == self.cancel_on:
            self.cancel.set()
        path = entry[1]
        if path in self.raises:
            kind, message = self.raises[path]
            if kind == "EIO":
                raise OSError(errno.EIO, message)
            raise TypeError(message)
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
        if path in self.dirs:
            return Stat("dir")
        if path in self.files:
            return Stat("file", len(self.files[path]))
        return Errno.ENOENT

    def list(self, path: str) -> list[tuple[str, str]] | Errno:
        trouble = self._asked("list", path)
        if trouble is not None:
            return trouble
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

    def write(self, path: str, data: bytes) -> Errno | None:
        trouble = self._asked("write", path, bytes(data).decode("latin-1"))
        if trouble is not None:
            return trouble
        if path in self.dirs:
            return Errno.EISDIR
        if _parent(path) not in self.dirs:
            return Errno.ENOENT
        self.files[path] = bytes(data)
        return None

    def mkdir(self, path: str) -> Errno | None:
        trouble = self._asked("mkdir", path)
        if trouble is not None:
            return trouble
        if path in self.dirs or path in self.files:
            return Errno.EEXIST
        if _parent(path) not in self.dirs:
            return Errno.ENOENT
        self.dirs.add(path)
        return None

    def remove(self, path: str) -> Errno | None:
        trouble = self._asked("remove", path)
        if trouble is not None:
            return trouble
        if path in self.dirs:
            return Errno.EISDIR
        if self.files.pop(path, None) is None:
            return Errno.ENOENT
        return None

    def rmdir(self, path: str) -> Errno | None:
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
        return None

    def rename(self, old_path: str, new_path: str) -> Errno | None:
        trouble = self._asked("rename", old_path, new_path)
        if trouble is not None:
            return trouble
        if old_path not in self.files:
            return Errno.ENOENT
        self.files[new_path] = self.files.pop(old_path)
        return None

    def tree(self) -> dict[str, Any]:
        files = {p: data.decode("latin-1") for p, data in sorted(self.files.items())}
        return {"files": files, "dirs": sorted(self.dirs)}


def python_row(case: dict[str, Any]) -> dict[str, Any]:
    cancel = threading.Event()
    tree = Tree(case, cancel)
    options = case.get("options", {})
    done = wasiverse.run(
        "python",
        ["-c", case["code"]],
        mounts=[Mount(tree, "/w", writable=True)],
        cancel=cancel,
        **options,
    )
    return {
        "id": case["id"],
        "exit_code": done.exit_code,
        "stopped": done.stopped,
        "stdout": done.stdout.decode(),
        "stderr": done.stderr.decode(),
        "asked": tree.log,
        "tree": tree.tree(),
        "calls": dict(done.files.calls),
        "refused": [
            [r.mount, r.method, list(r.paths), r.errno.name, r.at, r.cause]
            for r in done.files.refused
        ],
        "faults": [[f.method, f.path, f.error] for f in done.files.faults],
    }


@cache
def node_rows() -> dict[str, dict[str, Any]]:
    """Every case's row from Node, run once in a child process."""
    node = shutil.which("node")
    if node is None or not ADDON.is_file():
        reason = "node or the addon (wasiverse.node) is absent"
        if os.environ.get(REQUIRE_JAVASCRIPT) == "1":
            pytest.fail(f"{reason}, and {REQUIRE_JAVASCRIPT} is 1", pytrace=False)
        pytest.skip(reason)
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
    return {row["id"]: row for row in json.loads(done.stdout)}


@pytest.mark.usefixtures("artifacts_ready")
@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_python_and_node_serve_a_path_mount_alike(case: dict[str, Any]) -> None:
    """The program sees the same, the provider is asked the same calls in the same order and
    ends with the same tree, and the run's file record is the same. Where a case says what the
    rule gives, Python gives it."""
    nodes = node_rows()
    python = python_row(case)
    assert python["stderr"] == "", python["stderr"]
    for key, want in case.get("expect", {}).items():
        got = len(python[key[: -len("_count")]]) if key.endswith("_count") else python[key]
        assert got == want, (key, got)
    assert python == nodes[case["id"]]


def test_each_case_names_a_rule_once() -> None:
    """The cases file holds each case once, each with a program and a starting tree, and no case
    is expected to fail."""
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids)) == 16
    assert all({"id", "files", "code"} <= set(c) for c in CASES)
    assert not any("differs" in c for c in CASES)
