"""The four programs with Rust in them (js, jq, rg and utils) build with one Rust version, the one
the release workflow installs. `guests/rust-toolchain.toml` names it, with the components and the
target the builds use. Each of the four build scripts sources `guests/common/rust.sh`, which reads
that file, makes rustup use that version, and stops in one line, naming the rustup command, when
the version or a part of it is missing. It installs nothing itself.

The behaviour runs against stand-ins for rustup and rustc on a made-up PATH, so no toolchain on
the machine is read or changed."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

from tests_wasiverse._fixtures import REPO_ROOT

GUESTS = REPO_ROOT / "guests"
TOOLCHAIN = GUESTS / "rust-toolchain.toml"
RUST_SH = GUESTS / "common" / "rust.sh"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
RUST_PROGRAMS = ("js", "jq", "rg", "utils")
OTHER_PROGRAMS = ("awk", "perl", "sed", "sqlite3")

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the program builds run in bash")


def workflow_rust() -> str:
    m = re.search(r'^  RUST_TOOLCHAIN: "([^"]+)"$', WORKFLOW.read_text(encoding="utf-8"), re.M)
    assert m, "the release workflow names no RUST_TOOLCHAIN"
    return m[1]


def pinned() -> dict[str, Any]:
    assert TOOLCHAIN.is_file(), "guests/rust-toolchain.toml is missing"
    return tomllib.loads(TOOLCHAIN.read_text(encoding="utf-8"))["toolchain"]


def test_the_programs_name_the_release_workflows_rust() -> None:
    toolchain = pinned()
    assert toolchain["channel"] == workflow_rust(), (
        f"guests/rust-toolchain.toml says {toolchain['channel']}, "
        f"the release workflow installs {workflow_rust()}"
    )
    assert {"rustfmt", "clippy"} <= set(toolchain["components"])
    assert "wasm32-wasip1" in toolchain["targets"]
    # The release's program build installs exactly what the file asks for.
    text = WORKFLOW.read_text(encoding="utf-8")
    assert (
        'rustup toolchain install "$RUST_TOOLCHAIN" --profile minimal '
        "--component rustfmt,clippy --target wasm32-wasip1"
    ) in text


@pytest.mark.parametrize("program", RUST_PROGRAMS)
def test_each_rust_build_takes_the_pin_before_its_first_cargo(program: str) -> None:
    lines = (GUESTS / program / "build.sh").read_text(encoding="utf-8").splitlines()
    source = [i for i, line in enumerate(lines) if line.startswith(". ") and "rust.sh" in line]
    cargo = [i for i, line in enumerate(lines) if re.search(r"^\s*(\S+=\S+\s+)*cargo ", line)]
    assert source, f"guests/{program}/build.sh does not source guests/common/rust.sh"
    assert cargo and source[0] < cargo[0], f"guests/{program}/build.sh runs cargo before the pin"


@pytest.mark.parametrize("program", OTHER_PROGRAMS)
def test_a_build_with_no_rust_needs_no_rust(program: str) -> None:
    text = (GUESTS / program / "build.sh").read_text(encoding="utf-8")
    assert "rust.sh" not in text and not re.search(r"^\s*cargo ", text, re.M)


def run_rust_sh(
    tmp_path: Path, rustc: str, installed: str, toolchains: str
) -> subprocess.CompletedProcess[str]:
    """Source guests/common/rust.sh with stand-ins that report `toolchains`, the `installed`
    components, and `rustc` as the compiler's version line, then print RUSTUP_TOOLCHAIN."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "rustup").write_text(
        "#!/bin/sh\n"
        'case "$1 $2" in\n'
        f'  "toolchain list") printf "%s\\n" {toolchains} ;;\n'
        f'  "component list") printf "%s\\n" {installed} ;;\n'
        '  *) echo "rustup stand-in: unexpected $*" >&2; exit 9 ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    (bin_dir / "rustc").write_text(f"#!/bin/sh\necho '{rustc}'\n", encoding="utf-8")
    for tool in ("rustup", "rustc"):
        (bin_dir / tool).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin"}
    env.pop("RUSTUP_TOOLCHAIN", None)
    script = f'REPO_ROOT="{REPO_ROOT}"; . "{RUST_SH}"; echo "pin=$RUSTUP_TOOLCHAIN"'
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, env=env, timeout=60, check=False
    )


WHOLE = "rustfmt-aarch64-apple-darwin clippy-aarch64-apple-darwin rust-std-wasm32-wasip1"


def test_the_pin_is_taken_when_the_toolchain_is_whole(tmp_path: Path) -> None:
    version = str(pinned()["channel"])
    result = run_rust_sh(
        tmp_path, f"rustc {version} (0000000 2026-01-01)", WHOLE, f"{version}-aarch64-apple-darwin"
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"pin={version}"


@pytest.mark.parametrize(
    ("toolchains", "installed"),
    [
        ("stable-aarch64-apple-darwin", WHOLE),
        ("{v}-aarch64-apple-darwin", "rustfmt-aarch64-apple-darwin rust-std-wasm32-wasip1"),
        ("{v}-aarch64-apple-darwin", "rustfmt-aarch64-apple-darwin clippy-aarch64-apple-darwin"),
    ],
    ids=["no-toolchain", "no-clippy", "no-wasm32-wasip1"],
)
def test_a_missing_part_stops_in_one_line_naming_rustup(
    tmp_path: Path, toolchains: str, installed: str
) -> None:
    version = str(pinned()["channel"])
    result = run_rust_sh(
        tmp_path, f"rustc {version} (0000000 2026-01-01)", installed, toolchains.format(v=version)
    )
    assert result.returncode != 0 and "pin=" not in result.stdout
    lines = result.stderr.strip().splitlines()
    assert len(lines) == 1, result.stderr
    assert f"rustup toolchain install {version}" in lines[0], lines[0]
