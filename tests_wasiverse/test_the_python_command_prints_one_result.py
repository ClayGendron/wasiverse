"""The Python library's command, `wasiverse.cli.main`, prints one JSON line for a run. Its exit
code says whether there is a result; the line says how the program ended. Grants and import
paths reach the program with their modes, and Ctrl-C stops a program that computes with 130."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from tests_wasiverse._fixtures import (
    TEST_ARTIFACTS_DIR,
    TEST_CACHE_DIR,
    _wasiverse_test_env,
    artifacts_ready,
)

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

FIELDS = ["exit_code", "fuel_used", "stderr", "stdout", "trapped", "truncated"]


def _command(*args: str) -> tuple[int, dict[str, Any]]:
    """The command's exit code and its one output line, in a process of its own."""
    code = f"import sys; from wasiverse.cli import main; sys.exit(main({list(args)!r}))"
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False
    )
    lines = out.stdout.splitlines()
    assert len(lines) == 1, (out.stdout, out.stderr[-2000:])
    return out.returncode, json.loads(lines[0])


def test_the_command_prints_one_line_for_every_ending(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """An exit, standard input from a file, a deadline and the fuel cap each end with exit 0 and
    the line naming how the program ended. The fuel a program used is counted on every run."""
    code, line = _command("run", "--", "-c", "print(1)")
    assert (code, sorted(line), line["stdout"], line["exit_code"]) == (0, FIELDS, "1\n", 0), line
    code, line = _command("run", "--", "-c", "import sys; sys.exit(3)")
    fuel = line.pop("fuel_used")
    assert isinstance(fuel, int) and fuel > 0, fuel
    assert (code, line) == (
        0,
        {"exit_code": 3, "stderr": "", "stdout": "", "trapped": None, "truncated": []},
    )
    (tmp_path / "in").write_bytes(b"from a file\n")
    read = "import sys; print(sys.stdin.read(), end='')"
    code, line = _command("run", "--stdin", str(tmp_path / "in"), "--", "-c", read)
    assert (code, line["stdout"]) == (0, "from a file\n"), line
    code, line = _command("run", "--deadline-s", "0.5", "--", "-c", "while True: pass")
    assert (code, line["trapped"]) == (0, "deadline"), line
    code, line = _command("run", "--fuel", "1000", "--", "-c", "while True: pass")
    assert (code, line["trapped"], line["fuel_used"]) == (0, "out of fuel", 1000), line


def test_the_command_grants_folders_with_their_modes(artifacts_ready: Path, tmp_path: Path) -> None:
    """`--grant` and `--grant-writable` reach the program with their modes. A write to the
    read-only one fails in the program, not in the command."""
    ro, rw = tmp_path / "in", tmp_path / "out"
    ro.mkdir()
    rw.mkdir()
    (ro / "in.txt").write_text("data")
    grants = ["--grant", f"/in={ro}", "--grant-writable", f"/out={rw}"]
    copy = "open('/out/out.txt', 'w').write(open('/in/in.txt').read().upper())"
    code, line = _command("run", *grants, "--", "-c", copy)
    assert (code, line["exit_code"]) == (0, 0), line
    assert (rw / "out.txt").read_text() == "DATA"
    assert (ro / "in.txt").read_text() == "data"
    code, line = _command("run", *grants, "--", "-c", "open('/in/x', 'w')")
    assert (code, line["exit_code"]) == (0, 1), line
    last = line["stderr"].strip().splitlines()[-1]
    assert last.startswith("PermissionError: [Errno 63] Operation not permitted"), last
    assert sorted(p.name for p in ro.iterdir()) == ["in.txt"]


def test_the_command_takes_import_paths(artifacts_ready: Path, tmp_path: Path) -> None:
    """`--import-path` puts a granted folder on the program's path; an entry no grant serves is
    refused before the run, with exit 1 and the refusal's kind."""
    (tmp_path / "mylib.py").write_text("VALUE = 'from the command'\n")
    use = "import mylib; print(mylib.VALUE)"
    code, line = _command(
        "run", "--grant", f"/code={tmp_path}", "--import-path", "/code", "--", "-c", use
    )
    assert (code, line["exit_code"], line["stdout"]) == (0, 0, "from the command\n"), line
    code, line = _command("run", "--import-path", "/code", "--", "-c", "pass")
    assert (code, line["kind"]) == (1, "ValueError"), line
    assert "import_path[0]" in line["error"], line


COMMAND_CTRL_C = r"""
import signal, sys, threading, time
from wasiverse.cli import main

signal.signal(signal.SIGINT, signal.default_int_handler)  # a parent may have ignored it

main(["run", "--", "-c", "pass"])  # the program is ready before the timed run
sys.stdout.flush()
threading.Thread(target=lambda: (time.sleep(1), signal.raise_signal(signal.SIGINT))).start()
code = main(["run", "--deadline-s", "none", "--", "-c", "while True: pass"])
print("exit", code, flush=True)
"""


def test_ctrl_c_stops_the_command_with_130(artifacts_ready: Path) -> None:
    """Ctrl-C stops a program that computes with no deadline; the command answers 130 and prints
    nothing more. The sleep only makes the signal likely to land while the program computes:
    either way the answer must be 130."""
    env = {
        **os.environ,
        "WASIVERSE_STORE": str(TEST_ARTIFACTS_DIR),
        "WASIVERSE_CACHE": str(TEST_CACHE_DIR),
    }
    out = subprocess.run(
        [sys.executable, "-c", COMMAND_CTRL_C],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    lines = out.stdout.splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["exit_code"] == 0, (lines, out.stderr)
    assert lines[1] == "exit 130", lines
