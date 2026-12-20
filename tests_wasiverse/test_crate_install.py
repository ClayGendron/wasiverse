"""The published crates, packed as crates.io would receive them, build and install the command:
`cargo package` of the four published crates, then `cargo install --path` of the unpacked
`wasiverse` tarball, its siblings taken from their own tarballs. Offline throughout. It builds
the engine twice, so it runs only when asked."""

from __future__ import annotations

import os
import tarfile
from pathlib import Path

import pytest

from tests_wasiverse._fixtures import REPO_ROOT
from tests_wasiverse._install import (
    EXE,
    DemoCatalog,
    check_the_commands,
    check_the_help,
    clean_env,
    version_line,
)

SLOW_ENV = "WASIVERSE_SLOW"
PUBLISHED = (
    "wasiverse-catalog",
    "wasiverse-store",
    "wasiverse-wasi-p1",
    "wasiverse-core",
    "wasiverse",
)

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(os.environ.get(SLOW_ENV) != "1", reason="set WASIVERSE_SLOW=1 to run"),
]


def _cargo(args: list[str], cwd: Path, log: Path, env: dict[str, str]) -> None:
    import subprocess

    with log.open("ab") as out:
        done = subprocess.run(["cargo", *args], cwd=cwd, env=env, stdout=out, stderr=out)
    assert done.returncode == 0, f"cargo {' '.join(args)} failed; see {log}"


def test_the_packed_crate_installs_a_command_that_passes(tmp_path: Path) -> None:
    env = {**clean_env(), "CARGO_BUILD_JOBS": "2", "CARGO_TARGET_DIR": str(tmp_path / "target")}
    log = tmp_path / "cargo.log"
    # The workspace's unpublished members (tools, examples) are left out: they name path
    # dependencies without versions, as crates nobody downloads may.
    selected = [arg for name in PUBLISHED for arg in ("-p", name)]
    _cargo(["package", "--offline", "--locked", "--allow-dirty", *selected], REPO_ROOT, log, env)
    packed = tmp_path / "target" / "package"
    unpacked = tmp_path / "unpacked"
    unpacked.mkdir()
    folders = {}
    for name in PUBLISHED:
        (tarball,) = packed.glob(f"{name}-[0-9]*.crate")
        with tarfile.open(tarball) as tar:
            tar.extractall(unpacked, filter="data")
        folders[name] = unpacked / tarball.name.removesuffix(".crate")
    # The siblings come from their tarballs, as crates.io would serve them.
    patches = [
        f'patch.crates-io.{name}.path="{folders[name]}"'
        for name in PUBLISHED
        if name != "wasiverse"
    ]
    root = tmp_path / "installed"
    args = ["install", "--offline", "--locked", "--path", str(folders["wasiverse"])]
    args += ["--root", str(root)]
    for patch in patches:
        args += ["--config", patch]
    _cargo(args, tmp_path, log, env)
    command = root / "bin" / f"wasiverse{EXE}"
    demo = DemoCatalog(tmp_path / "demo")
    store = demo.stock(command, tmp_path / "store")
    run_env = clean_env(WASIVERSE_STORE=str(store), WASIVERSE_NO_DOWNLOAD="1")
    expected = version_line(command)
    assert expected.startswith(b"wasiverse ")
    # Help needs no guest and runs everywhere; the commands need Linux.
    check_the_help([str(command)], [str(command)], run_env)
    check_the_commands([str(command)], run_env, expected, demo)
