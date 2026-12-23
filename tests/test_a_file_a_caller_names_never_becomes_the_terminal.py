"""A path a caller names is opened so that a terminal there never becomes the process's own.

A process that leads a session and has no terminal, as a service often is, takes the first
terminal it opens as its own, and a hang-up there would then end it. Each read of a file a
caller names must leave the process with no terminal.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from tests._fixtures import _wasiverse_test_env, artifacts_ready
from tests._hostile_programs import run_child

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

CHILD = r"""
import json, os, sys
import wasiverse
from pathlib import Path
from wasiverse import Wasiverse
from wasiverse._download import fetch

way, path, folder = sys.argv[1:]

def terminal():
    with open("/proc/self/stat") as f:
        return int(f.read().rsplit(")", 1)[1].split()[4])

os.setsid()
assert terminal() == 0
master, slave = os.openpty()
os.write(master, b"not a program\n\x04")
tty = os.ttyname(slave)
try:
    if way == "a WebAssembly file":
        wasiverse.run_wasm(tty)
    elif way == "a release's file":
        os.symlink(tty, path)
        Wasiverse(store=os.path.join(folder, "store")).download("jq", from_dir=folder)
    elif way == "a catalog":
        fetch({"programs": "jq", "from_dir": folder}, manifest=tty)
except Exception as e:
    print(json.dumps([terminal(), f"{type(e).__name__}: {e}"]))
"""


@pytest.mark.skipif(sys.platform != "linux", reason="only Linux tells a process its terminal so")
@pytest.mark.parametrize(
    ("way", "said"),
    [
        ("a WebAssembly file", "it is not a WebAssembly module"),
        ("a release's file", "SHA-256 mismatch"),
        ("a catalog", "invalid catalog"),
    ],
)
def test_a_terminal_a_caller_names_is_read_and_never_taken(
    tmp_path: Path, way: str, said: str
) -> None:
    out = run_child(CHILD, way, str(tmp_path / "jq.wasm.zst"), str(tmp_path), timeout=60)
    assert out.returncode == 0, out.stderr[-1500:]
    terminal, error = json.loads(out.stdout.strip().splitlines()[-1])
    assert said in error, error
    assert terminal == 0, f"the process took the terminal it read as {way}"
