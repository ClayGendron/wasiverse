"""Python and Node each turn a mount served by path into the engine's open handles, with an
adapter of their own. Until the two are one, these checks hold them to the same answers.

Each case of `conformance/adapters.json` runs one Python program over the same in-memory provider
through both libraries: Python here, and Node in a child process through
`conformance/adapter_driver.mjs`. A case names the adapter's rule it holds: the handle table, an
open with truncate, a created file, a rename or a removal of an open file, the bound on staged
bytes, when a write reaches the provider, a cancel set inside a provider call, and a path whose
last part is `.`. The program's output, the changes the provider was asked to make in their
order, the provider's tree after the run, and the run's file record must be the same in both.

The Node side needs Node and the addon, and is skipped where either is absent. Where
`WASIVERSE_REQUIRE_JAVASCRIPT` is 1, as in the job that builds the addon, that is a failure.
"""

from __future__ import annotations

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

    def __init__(
        self, files: dict[str, str], cancel_on: list[str] | None, cancel: threading.Event
    ) -> None:
        self.files = {p: text.encode("latin-1") for p, text in files.items()}
        self.dirs = {"/"}
        for p in self.files:
            d = _parent(p)
            while d != "/":
                self.dirs.add(d)
                d = _parent(d)
        self.log: list[list[str]] = []
        self.cancel_on = cancel_on
        self.cancel = cancel

    def _asked(self, *entry: str) -> None:
        self.log.append(list(entry))
        if self.cancel_on is not None and list(entry[:2]) == self.cancel_on:
            self.cancel.set()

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
        self._asked("stat", path)
        if path in self.dirs:
            return Stat("dir")
        if path in self.files:
            return Stat("file", len(self.files[path]))
        return Errno.ENOENT

    def list(self, path: str) -> list[tuple[str, str]] | Errno:
        self._asked("list", path)
        if path in self.files:
            return Errno.ENOTDIR
        if path not in self.dirs:
            return Errno.ENOENT
        return self._children(path)

    def read(self, path: str) -> bytes | Errno:
        self._asked("read", path)
        if path in self.dirs:
            return Errno.EISDIR
        return self.files.get(path, Errno.ENOENT)

    def write(self, path: str, data: bytes) -> Errno | None:
        self._asked("write", path, bytes(data).decode("latin-1"))
        if path in self.dirs:
            return Errno.EISDIR
        if _parent(path) not in self.dirs:
            return Errno.ENOENT
        self.files[path] = bytes(data)
        return None

    def mkdir(self, path: str) -> Errno | None:
        self._asked("mkdir", path)
        if path in self.dirs or path in self.files:
            return Errno.EEXIST
        if _parent(path) not in self.dirs:
            return Errno.ENOENT
        self.dirs.add(path)
        return None

    def remove(self, path: str) -> Errno | None:
        self._asked("remove", path)
        if path in self.dirs:
            return Errno.EISDIR
        if self.files.pop(path, None) is None:
            return Errno.ENOENT
        return None

    def rmdir(self, path: str) -> Errno | None:
        self._asked("rmdir", path)
        if path in self.files:
            return Errno.ENOTDIR
        if path not in self.dirs:
            return Errno.ENOENT
        if self._children(path):
            return Errno.ENOTEMPTY
        self.dirs.discard(path)
        return None

    def rename(self, old_path: str, new_path: str) -> Errno | None:
        self._asked("rename", old_path, new_path)
        if old_path not in self.files:
            return Errno.ENOENT
        self.files[new_path] = self.files.pop(old_path)
        return None

    def tree(self) -> dict[str, Any]:
        files = {p: data.decode("latin-1") for p, data in sorted(self.files.items())}
        return {"files": files, "dirs": sorted(self.dirs)}


def python_row(case: dict[str, Any]) -> dict[str, Any]:
    cancel = threading.Event()
    tree = Tree(case["files"], case.get("cancel_on"), cancel)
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
        "faults": [[f.method, f.path] for f in done.files.faults],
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


CHANGES = ("write", "mkdir", "remove", "rmdir", "rename")

# The full logs are held apart from the changes, since the lookups an open makes still differ.
LOOKUPS_DIFFER = "Python opens a file with `read` alone, and Node asks `stat` before the `read`."


def _param(case: dict[str, Any]) -> Any:
    # A rule the two adapters do not yet share is expected to fail, and a pass is reported, so
    # the mark goes when they come to agree.
    marks = [pytest.mark.xfail(strict=True, reason=case["differs"])] if "differs" in case else []
    return pytest.param(case, id=case["id"], marks=marks)


def _seen(row: dict[str, Any]) -> dict[str, Any]:
    changes = [entry for entry in row["asked"] if entry[0] in CHANGES]
    return {key: value for key, value in row.items() if key != "asked"} | {"changes": changes}


@pytest.mark.usefixtures("artifacts_ready")
@pytest.mark.parametrize("case", [_param(c) for c in CASES])
def test_python_and_node_serve_a_path_mount_alike(case: dict[str, Any]) -> None:
    """The program sees the same, the provider is asked to make the same changes in the same
    order and ends with the same tree, and the run's file record is the same."""
    nodes = node_rows()
    python = python_row(case)
    assert python["stderr"] == "", python["stderr"]
    assert _seen(python) == _seen(nodes[case["id"]])


@pytest.mark.usefixtures("artifacts_ready")
@pytest.mark.xfail(strict=True, reason=LOOKUPS_DIFFER)
def test_python_and_node_ask_the_provider_the_same_calls() -> None:
    """Over every case that agrees, the provider is asked the same calls in the same order, the
    lookups too."""
    nodes = node_rows()
    agreed = [c for c in CASES if "differs" not in c]
    assert [python_row(c)["asked"] for c in agreed] == [nodes[c["id"]]["asked"] for c in agreed]


def test_each_case_names_a_rule_once() -> None:
    """The cases file holds each case once, each with a program and a starting tree, and says
    which rules the adapters do not yet share."""
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids)) == 10
    assert all({"id", "files", "code"} <= set(c) for c in CASES)
    assert [c["id"] for c in CASES if "differs" in c] == [
        "an_open_with_truncate_empties_the_file_at_once",
        "a_created_file_exists_before_it_is_closed",
    ]
