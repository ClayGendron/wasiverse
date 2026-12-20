"""A session that ends, whatever ended it, lets go of the bytes the path adapter staged for the
program's open files: its idle time, its lifetime, a close, a drop, a stop at a limit, and the
program's own exit. The adapter's own count and table of open files say so."""

from __future__ import annotations

import gc
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import wasiverse

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._python_session_cases import LoggingSource

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

# A turn that leaves a file open with a megabyte staged for it.
STAGE = "f = open('/m/big.bin', 'wb', buffering=0)\nf.write(b'A' * (1 << 20))\n"


def _held(dispatcher: Any) -> tuple[int, int]:
    """The bytes the session's staging counts, and the open files its path adapter keeps."""
    return dispatcher.staging.staged_bytes, len(dispatcher._adapters[1]._handles)


def _read_reason(s: wasiverse.Session) -> None:
    assert s.ended_reason is not None


def _past_idle(s: wasiverse.Session) -> None:
    time.sleep(1.5)
    assert s.ended_reason == "idle"


def _past_lifetime(s: wasiverse.Session) -> None:
    time.sleep(3)
    assert s.ended_reason == "lifetime"


def _turn(code: str, **limits: Any) -> Callable[[wasiverse.Session], None]:
    def end(s: wasiverse.Session) -> None:
        s.run(code, **limits)
        _read_reason(s)

    return end


ENDINGS: dict[str, tuple[dict[str, Any], Callable[[wasiverse.Session], None]]] = {
    "idle": ({"idle_timeout_s": 1}, _past_idle),
    "lifetime": ({"lifetime_s": 2}, _past_lifetime),
    "close": ({}, lambda s: s.close()),
    "a close with no time for a shutdown": ({"shutdown_timeout_s": 0}, lambda s: s.close()),
    "a stop at a time limit": ({}, _turn("while True: pass", timeout_s=1)),
    "a stop at a fuel limit": ({}, _turn("while True: pass", max_fuel=10**7)),
    "the program's exit": ({}, _turn("import os\nos._exit(3)")),
}


@pytest.mark.parametrize("ending", list(ENDINGS))
def test_an_ending_lets_go_of_the_staged_bytes(artifacts_ready: Path, ending: str) -> None:
    options, end = ENDINGS[ending]
    s = wasiverse.open_session(
        "python", mounts=[wasiverse.Mount(LoggingSource(), "/m", writable=True)], **options
    )
    dispatcher = s._dispatcher
    try:
        assert s.run(STAGE).exit_code == 0
        assert _held(dispatcher) == (1 << 20, 1)
        end(s)
        assert _held(dispatcher) == (0, 0)
    finally:
        s.close()


def test_a_dropped_session_lets_go_of_the_staged_bytes(artifacts_ready: Path) -> None:
    s = wasiverse.open_session(
        "python", mounts=[wasiverse.Mount(LoggingSource(), "/m", writable=True)]
    )
    dispatcher = s._dispatcher
    assert s.run(STAGE).exit_code == 0
    assert _held(dispatcher) == (1 << 20, 1)
    del s
    gc.collect()
    assert _held(dispatcher) == (0, 0)
