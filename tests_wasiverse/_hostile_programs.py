"""Helpers for the checks of what a hostile program can and cannot do inside the sandbox.

A program that tries to escape, to leave code behind, to exhaust the host, or to make the host's
own code misbehave is written as a small Python script or a raw WebAssembly module. These helpers
give the checks a mount provider that records every call it is asked, a way to build a module from
its text, and a way to run a script in a child process when the check must change something the
whole process shares: its descriptor limit, its temporary folder, or its signal handlers.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import wasiverse

REPO_ROOT = Path(__file__).resolve().parents[1]


class MemoryProvider:
    """A writable mount provider that keeps its files in memory and records what it is asked.

    `log` holds every change it was asked to make, in order; `paths` every path it was asked
    about, with the method. `answers` maps `(method, path)` to a function that answers in place of
    the provider's own code, so a check can make one call misbehave."""

    def __init__(self, files: dict[str, bytes] | None = None) -> None:
        self.files: dict[str, bytes] = dict(files or {})
        self.dirs: set[str] = {"/"}
        for path in self.files:
            parent = path.rsplit("/", 1)[0]
            while parent:
                self.dirs.add(parent)
                parent = parent.rsplit("/", 1)[0]
        self.log: list[tuple[Any, ...]] = []
        self.paths: list[tuple[str, str]] = []
        self.answers: dict[tuple[str, str], Callable[..., Any]] = {}

    def _asked(self, method: str, path: str, *rest: Any) -> Any:
        self.paths.append((method, path))
        answer = self.answers.get((method, path))
        if answer is not None:
            return (True, answer(path, *rest))
        return (False, None)

    def stat(self, path: str) -> wasiverse.Stat | wasiverse.Errno:
        given, answer = self._asked("stat", path)
        if given:
            return answer
        if path in self.dirs:
            return wasiverse.Stat("dir")
        if path in self.files:
            return wasiverse.Stat("file", len(self.files[path]))
        return wasiverse.Errno.ENOENT

    def list(self, path: str) -> list[tuple[str, str]] | wasiverse.Errno:
        given, answer = self._asked("list", path)
        if given:
            return answer
        if path not in self.dirs:
            return wasiverse.Errno.ENOENT
        prefix = "/" if path == "/" else path + "/"
        found = [(p[len(prefix) :], "file") for p in self.files if p.startswith(prefix)]
        found += [(d[len(prefix) :], "dir") for d in self.dirs if d != "/" and d.startswith(prefix)]
        return sorted((name, kind) for name, kind in found if name and "/" not in name)

    def read(self, path: str) -> bytes | wasiverse.Errno:
        given, answer = self._asked("read", path)
        if given:
            return answer
        if path in self.dirs:
            return wasiverse.Errno.EISDIR
        return self.files.get(path, wasiverse.Errno.ENOENT)

    def write(self, path: str, data: bytes) -> wasiverse.Errno | None:
        self.log.append(("write", path, bytes(data)))
        given, answer = self._asked("write", path, data)
        if given:
            return answer
        self.files[path] = bytes(data)
        return None

    def mkdir(self, path: str) -> wasiverse.Errno | None:
        self.log.append(("mkdir", path))
        given, answer = self._asked("mkdir", path)
        if given:
            return answer
        if path in self.dirs or path in self.files:
            return wasiverse.Errno.EEXIST
        self.dirs.add(path)
        return None

    def remove(self, path: str) -> wasiverse.Errno | None:
        self.log.append(("remove", path))
        if path not in self.files:
            return wasiverse.Errno.ENOENT
        del self.files[path]
        return None

    def rmdir(self, path: str) -> wasiverse.Errno | None:
        self.log.append(("rmdir", path))
        if path not in self.dirs or path == "/":
            return wasiverse.Errno.ENOENT
        self.dirs.discard(path)
        return None

    def rename(self, src: str, dst: str) -> wasiverse.Errno | None:
        self.log.append(("rename", src, dst))
        if src not in self.files:
            return wasiverse.Errno.ENOENT
        self.files[dst] = self.files.pop(src)
        return None

    def writes(self, path: str) -> list[bytes]:
        """The bytes of each write the provider was asked to make to `path`, in order."""
        return [entry[2] for entry in self.log if entry[:2] == ("write", path)]


def wasm_of(text: str) -> bytes:
    """A WebAssembly module from its text."""
    import wasmtime

    return bytes(wasmtime.wat2wasm(text))


def returns_within(call: Callable[[], Any], seconds: float = 120.0) -> Any:
    """What `call()` returns, run on a daemon thread; the check fails if it has not returned after
    `seconds`. A safeguard against waiting forever on a run whose limit did not hold, not a
    measure of time; a daemon thread cannot keep the test process alive."""
    box: list[Any] = []
    worker = threading.Thread(target=lambda: box.append(call()), daemon=True)
    worker.start()
    worker.join(seconds)
    assert box, f"the call had not returned after {seconds:.0f} s"
    return box[0]


def run_child(
    script: str,
    *args: str,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    timeout: float = 300,
) -> subprocess.CompletedProcess[str]:
    """Run `script` with this interpreter in a child process, with the test's environment (and so
    its store and cache) and `env` on top. A child that has not ended at `timeout` fails the check
    by name rather than hanging the run."""
    full = {k: v for k, v in os.environ.items() if k != "PYTHONFAULTHANDLER"}
    full.update(env or {})
    full["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO_ROOT), full.get("PYTHONPATH")]))
    try:
        return subprocess.run(
            [sys.executable, "-c", script, *args],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            env=full,
            cwd=cwd,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"the child process had not ended after {timeout:.0f} s: {args}")


def last_json(stdout: bytes | str) -> Any:
    """The last line a program printed, read as JSON."""
    text = stdout.decode() if isinstance(stdout, bytes) else stdout
    return json.loads(text.strip().splitlines()[-1])
