"""The npm packages: what `npm pack` puts in the root and in a platform package, and the
`wasiverse` command an offline install gives, started by npx, by Bun, and with no Node at all.
Every install reads local tarballs; the registry is a loopback address nothing listens on."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests_wasiverse._fixtures import REPO_ROOT, REQUIRE_JAVASCRIPT, absent
from tests_wasiverse._install import (
    EXE,
    DemoCatalog,
    built_command,
    check_the_commands,
    check_the_help,
    check_the_signal,
    clean_env,
    dead_url,
    tool,
    version_line,
)

NODE_PKG = REPO_ROOT / "crates" / "wasiverse-node"
ADDON = NODE_PKG / "wasiverse.node"
BUN_ENV = "WASIVERSE_BUN"


def _platform_key() -> str:
    machine = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}
    arch = machine[os.uname().machine.lower()]
    musl = any(Path("/lib").glob("ld-musl-*.so.1"))
    return f"linux-{arch}{'-musl' if musl else ''}"


def _need(name: str) -> str:
    found = tool(name)
    if found is None:
        absent(f"{name} is not on PATH", REQUIRE_JAVASCRIPT)
    return found


def _bun() -> str:
    named = os.environ.get(BUN_ENV)
    if named:
        return named
    return _need("bun")


def _npm_env(tmp_path: Path) -> dict[str, str]:
    """npm with a private cache and config, the registry a dead loopback address."""
    return clean_env(
        npm_config_registry=dead_url() + "/",
        npm_config_cache=str(tmp_path / "npm-cache"),
        npm_config_userconfig=str(tmp_path / "npmrc"),
        npm_config_audit="false",
        npm_config_fund="false",
        npm_config_update_notifier="false",
        npm_config_offline="true",
    )


def _stage(tmp_path: Path) -> tuple[Path, Path]:
    """Copies of the root package and this machine's platform package, filled as the release fills
    them: the addon, the command and the notices."""
    if sys.platform != "linux":
        pytest.skip("the npm install checks stage a Linux platform package")
    if not ADDON.is_file():
        absent(
            "the addon is not built: crates/wasiverse-node/wasiverse.node is absent",
            REQUIRE_JAVASCRIPT,
        )
    root = tmp_path / "root"
    shutil.copytree(
        NODE_PKG,
        root,
        ignore=shutil.ignore_patterns("npm", "test", "src", "wasiverse.node", "target", "*.rs"),
    )
    key = _platform_key()
    plat = tmp_path / key
    shutil.copytree(NODE_PKG / "npm" / key, plat)
    shutil.copy2(ADDON, plat / "wasiverse.node")
    (plat / "bin").mkdir()
    shutil.copy2(built_command(), plat / "bin" / f"wasiverse{EXE}")
    target = f"{os.uname().machine}-unknown-linux-{'musl' if key.endswith('musl') else 'gnu'}"
    subprocess.run(
        [sys.executable, "-I", str(REPO_ROOT / "release" / "third_party_notices.py")]
        + ["--target", target, "--binary", "command", "--binary", "node"]
        + ["--out", str(plat / "THIRD-PARTY-NOTICES.md")],
        check=True,
        capture_output=True,
    )
    return root, plat


def _packed_files(folder: Path, env: dict[str, str]) -> list[str]:
    done = subprocess.run(
        [_need("npm"), "pack", "--dry-run", "--json"],
        cwd=folder,
        env=env,
        capture_output=True,
        check=True,
    )
    return sorted(f["path"] for f in json.loads(done.stdout)[0]["files"])


def test_npm_pack_holds_the_shim_the_binary_and_the_licences(tmp_path: Path) -> None:
    root, plat = _stage(tmp_path)
    env = _npm_env(tmp_path)
    root_files = _packed_files(root, env)
    for needed in ("bin/wasiverse.cjs", "README.md", "LICENSE"):
        assert needed in root_files
    assert not [f for f in root_files if f.endswith(".node") or f.startswith("npm/")]
    assert _packed_files(plat, env) == sorted(
        [
            "LICENSE",
            "README.md",
            "THIRD-PARTY-NOTICES.md",
            "bin/wasiverse",
            "package.json",
            "wasiverse.node",
        ]
    )
    for folder in (root, plat):
        assert (folder / "LICENSE").read_bytes() == (REPO_ROOT / "LICENSE").read_bytes()


def _installed_project(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    """A project with the packed root and platform packages installed offline."""
    root, plat = _stage(tmp_path)
    env = _npm_env(tmp_path)
    npm = _need("npm")
    tarballs = tmp_path / "tarballs"
    tarballs.mkdir()
    for folder in (plat, root):
        subprocess.run(
            [npm, "pack", "--pack-destination", str(tarballs)],
            cwd=folder,
            env=env,
            capture_output=True,
            check=True,
        )
    project = tmp_path / "project"
    project.mkdir()
    (project / "package.json").write_text('{"name": "demo", "private": true}\n')
    tgz = sorted(str(p) for p in tarballs.glob("*.tgz"))
    done = subprocess.run(
        [npm, "install", "--offline", "--no-save", *tgz],
        cwd=project,
        env=env,
        capture_output=True,
    )
    assert done.returncode == 0, done.stderr.decode()
    command = project / "node_modules" / "@wasiverse" / f"native-{_platform_key()}" / "bin"
    assert os.access(command / "wasiverse", os.X_OK)
    return project, env


def _run_env(env: dict[str, str], store: Path, path: str | None = None) -> dict[str, str]:
    out = {**env, "WASIVERSE_STORE": str(store), "WASIVERSE_NO_DOWNLOAD": "1"}
    if path is not None:
        out["PATH"] = path
    return out


def test_npx_runs_the_command_offline(tmp_path: Path) -> None:
    project, env = _installed_project(tmp_path)
    cmd = built_command()
    demo = DemoCatalog(tmp_path / "demo")
    store = demo.stock(cmd, tmp_path / "store")
    expected = version_line(cmd)
    run_env = _run_env(env, store)
    npx = [_need("npx"), "--offline", "wasiverse"]
    check_the_commands(npx, run_env, expected, demo, cwd=project, signal=False)
    shim = project / "node_modules" / ".bin" / "wasiverse"
    check_the_signal([_need("node"), str(shim)], run_env, demo, cwd=project)
    check_the_help([_need("node"), str(shim)], [str(cmd)], run_env, cwd=project)


def test_bun_runs_the_shim_itself(tmp_path: Path) -> None:
    bun = _bun()
    project, env = _installed_project(tmp_path)
    cmd = built_command()
    demo = DemoCatalog(tmp_path / "demo")
    store = demo.stock(cmd, tmp_path / "store")
    expected = version_line(cmd)
    # A preload that records which runtime ran the shim.
    marker = tmp_path / "runtime.txt"
    probe = tmp_path / "probe.cjs"
    probe.write_text(
        "require('node:fs').appendFileSync("
        f"{json.dumps(str(marker))}, (process.versions.bun ? 'bun' : 'node') + '\\n');\n"
    )
    (project / "bunfig.toml").write_text(f"preload = [{json.dumps(str(probe))}]\n")
    run_env = _run_env(env, store)
    bunx = [bun, "x", "--bun", "wasiverse"]
    check_the_commands(bunx, run_env, expected, demo, cwd=project, signal=False)
    runtimes = set(marker.read_text().split())
    assert runtimes == {"bun"}, runtimes
    shim = project / "node_modules" / ".bin" / "wasiverse"
    check_the_signal([bun, str(shim)], run_env, demo, cwd=project)
    check_the_help([bun, str(shim)], [str(cmd)], run_env, cwd=project)


def test_bun_runs_the_command_with_no_node_on_path(tmp_path: Path) -> None:
    bun = Path(_bun()).resolve()
    project, env = _installed_project(tmp_path)
    cmd = built_command()
    demo = DemoCatalog(tmp_path / "demo")
    store = demo.stock(cmd, tmp_path / "store")
    only_bun = tmp_path / "only-bun"
    only_bun.mkdir()
    (only_bun / "bun").symlink_to(bun)
    (only_bun / "sh").symlink_to(Path(shutil.which("sh") or "/bin/sh").resolve())
    run_env = _run_env(env, store, path=str(only_bun))
    assert shutil.which("node", path=run_env["PATH"]) is None
    check_the_commands(
        [str(only_bun / "bun"), "x", "--bun", "wasiverse"],
        run_env,
        version_line(cmd),
        demo,
        cwd=project,
        signal=False,
    )
    shim = project / "node_modules" / ".bin" / "wasiverse"
    check_the_signal([str(only_bun / "bun"), str(shim)], run_env, demo, cwd=project)
