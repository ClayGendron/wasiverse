"""Helpers for the checks of what a hostile program can and cannot do inside the sandbox.

A program that tries to escape, to leave code behind, to exhaust the host, or to make the host's
own code misbehave is written as a small Python script or a raw WebAssembly module. These helpers
give the checks a way to build a module from its text, and a way to run a script in a child process
when the check must change something the whole process shares: its descriptor limit, its temporary
folder, or its signal handlers.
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

REPO_ROOT = Path(__file__).resolve().parents[1]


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
