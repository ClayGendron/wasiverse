"""The one table of platforms, as a workflow and the host scripts read it."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

TABLE = ROOT / "release" / "platforms.py"


def _said(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-I", str(TABLE), *args], capture_output=True, text=True)


def test_the_matrix_has_a_row_for_each_platform() -> None:
    rows = json.loads(_said("matrix").stdout)["include"]
    listed = [line.split("\t") for line in _said("list").stdout.splitlines()]
    assert [[r["platform"], r["target"]] for r in rows] == listed
    assert len({r["runner"] for r in rows}) == len(rows) == 6
    # One row of each system runs the tests that compile whole programs.
    assert sorted(r["platform"].split("-")[0] for r in rows if r["full_tests"]) == [
        "linux",
        "macos",
        "windows",
    ]


def test_each_npm_package_has_its_platform() -> None:
    folders = {f.name for f in (ROOT / "crates" / "wasiverse-node" / "npm").iterdir() if f.is_dir()}
    assert folders == {line.split("\t")[0] for line in _said("list").stdout.splitlines()}


def test_bun_is_pinned_where_it_has_a_build() -> None:
    pins = (ROOT / "guests" / "SHA256SUMS").read_text(encoding="utf-8")
    for line in _said("list").stdout.splitlines():
        name = line.split("\t")[0]
        bun = _said("bun", name).stdout.strip()
        assert (bun == "") == (name == "windows-aarch64"), (name, bun)
        assert f"  {bun}  " in pins or not bun
    assert _said("bun", "plan9-mips").returncode == 2
    assert _said().returncode == 2


def test_the_linux_files_have_an_oldest_glibc() -> None:
    assert _said("floor").stdout == "2.28\n"
