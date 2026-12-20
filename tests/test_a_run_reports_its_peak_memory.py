"""A run reports the most memory its program held, in bytes, the same way in every library.

The number counts the program's WebAssembly memories and tables at their largest, so it is the
same on every platform: a module that starts with two pages of memory and grows none held 128
KiB. The command's `--json` reports it too, which the crate's command test holds.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import wasiverse

from tests._fixtures import REPO_ROOT, require_javascript

TWO_PAGES = (
    b"\x00asm\x01\x00\x00\x00"  # the header
    b"\x01\x04\x01\x60\x00\x00"  # one type: no parameters, no results
    b"\x03\x02\x01\x00"  # one function of that type
    b"\x05\x03\x01\x00\x02"  # one memory of two pages
    b"\x07\x13\x02\x06memory\x02\x00\x06_start\x00\x00"  # export the memory and `_start`
    b"\x0a\x04\x01\x02\x00\x0b"  # `_start` does nothing
)
HELD = 2 * 64 * 1024


def test_a_python_run_reports_the_memory_its_program_held() -> None:
    done = wasiverse.run_wasm(TWO_PAGES)
    assert done.exit_code == 0, done
    assert done.peak_memory_bytes == HELD


def test_a_result_made_by_hand_held_no_memory() -> None:
    done = wasiverse.Completed(exit_code=0, stdout=b"", stderr=b"", stopped=None, fuel_used=None)
    assert done.peak_memory_bytes == 0


def test_a_node_run_reports_the_memory_its_program_held(tmp_path: Path) -> None:
    node = require_javascript("node")
    entry = json.dumps(str(REPO_ROOT / "crates" / "wasiverse-node" / "index.mjs"))
    script = tmp_path / "peak.mjs"
    script.write_text(
        f"import * as api from {entry};\n"
        f"const done = api.runWasm(Buffer.from({json.dumps(TWO_PAGES.hex())}, 'hex'));\n"
        "console.log(JSON.stringify([done.exitCode, done.peakMemoryBytes]));\n",
        encoding="utf-8",
    )
    out = subprocess.run([node, str(script)], capture_output=True, check=False)
    assert out.returncode == 0, out.stderr.decode()
    assert json.loads(out.stdout) == [0, HELD]
