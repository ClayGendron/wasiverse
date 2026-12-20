"""A catalog of the caller's own that puts the compiled modules it pins into a cache. Only a build
made for tests can do this, so these checks need a wheel built with the `test-switches`
feature; the wheels a release ships are built without it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from wasiverse._process import process

from tests._install import cargo_target_dir
from tests.test_download_and_manifest import REPO_ROOT, _sha256, _start_http_server

FEATURE = "test-switches"


def _download_for_test() -> Callable[..., list[dict[str, Any]]]:
    """The native download a build made for tests adds; a skip on any other build. A strict run
    builds its wheel with the feature, so there the skip fails."""
    native = process().load_native()
    found = getattr(native, "native_download_test_catalog_modules", None)
    if found is None:
        pytest.skip(f"the wheel was built without the {FEATURE} feature")
    assert callable(found)
    return found  # type: ignore[no-any-return]


def test_a_catalog_of_the_callers_own_fills_no_cache_but_an_explicit_one(tmp_path: Path) -> None:
    """Even in a build made for tests, a catalog of the caller's own is let into no default
    cache: the download asks for a cache folder named outright."""
    with pytest.raises(ValueError, match="needs a cache_dir of the caller.s own, not a default"):
        _download_for_test()(
            ["python"],
            store_dir=str(tmp_path / "store"),
            from_dir=str(tmp_path),
            manifest_path=str(REPO_ROOT / "manifests" / "artifacts.toml"),
        )
    assert not (tmp_path / "store").exists()


def test_python_download_precompiled_cwasm_runs_with_zero_compile(tmp_path: Path) -> None:
    """W3 live-download check: downloaded .cwasm executes with compiled == 0 and loaded == 1."""
    # Compile a tiny WASI command module and cross-compile its portable .cwasm via wasiverse CLI.
    cli_name = "wasiverse.exe" if os.name == "nt" else "wasiverse"
    cli_bin = cargo_target_dir() / "debug" / cli_name
    if not cli_bin.is_file():
        subprocess.run(
            ["cargo", "build", "-p", "wasiverse"],
            cwd=REPO_ROOT,
            check=True,
            env={**os.environ, "CARGO_BUILD_JOBS": "2"},
        )
    # Minimal valid wasm printing nothing and exiting 0.
    wasm_bytes = (
        b"\x00asm\x01\x00\x00\x00"
        b"\x01\x04\x01\x60\x00\x00"
        b"\x03\x02\x01\x00"
        b"\x05\x03\x01\x00\x01"
        b"\x07\x13\x02\x06memory\x02\x00\x06_start\x00\x00"
        b"\x0a\x04\x01\x02\x00\x0b"
    )
    wasm_path = tmp_path / "demo.wasm"
    wasm_path.write_bytes(wasm_bytes)
    cwasm_path = tmp_path / "demo-portable.cwasm"
    proc = subprocess.run(
        [
            str(cli_bin),
            "compile",
            "--wasm",
            str(wasm_path),
            "--cpu-profile",
            "portable",
            "--out",
            str(cwasm_path),
            "--json",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    meta = json.loads(proc.stdout)
    cwasm_bytes = cwasm_path.read_bytes()

    plat_map = {
        ("linux", "x86_64"): "linux-x86_64",
        ("linux", "aarch64"): "linux-aarch64",
        ("darwin", "arm64"): "macos-aarch64",
        ("darwin", "x86_64"): "macos-x86_64",
        ("win32", "amd64"): "windows-x86_64",
        ("win32", "x86_64"): "windows-x86_64",
        ("win32", "arm64"): "windows-aarch64",
        ("win32", "aarch64"): "windows-aarch64",
    }
    import platform as _plat

    host_plat = plat_map.get((sys.platform, _plat.machine().lower()))
    if host_plat is None:
        pytest.skip(f"platform {sys.platform}/{_plat.machine()} skipped for inline cwasm test")

    manifest_path = tmp_path / "demo-manifest.toml"
    manifest_path.write_text(
        "\n".join(
            [
                "schema_version = 1",
                'release_tag = "demo-v0"',
                'wasmtime_version = "51.0"',
                'base_url = "http://127.0.0.1"',
                "",
                "[[programs]]",
                'name = "demo"',
                "aliases = []",
                "tier = 1",
                'version = "0.1.0"',
                'license = "Apache-2.0"',
                'exec_model = "command"',
                "tools = false",
                "sessions = false",
                "snapshots = false",
                'release_tag = "demo-v0"',
                'description = "demo"',
                "",
                "[[programs.files]]",
                'role = "plain"',
                'local_path = "demo/demo.wasm"',
                'asset_name = "demo.wasm"',
                f'sha256 = "{_sha256(wasm_bytes)}"',
                f"size_bytes = {len(wasm_bytes)}",
                "",
                "[[programs.files]]",
                'role = "cwasm"',
                'local_path = "demo/demo-portable.cwasm"',
                'asset_name = "demo-portable.cwasm"',
                f'sha256 = "{meta["sha256"]}"',
                f"size_bytes = {len(cwasm_bytes)}",
                f'platform = "{host_plat}"',
                'cpu_profile = "portable"',
                f'engine_compat_hash = "{meta["engine_compat_hash"]}"',
                'guest_role = "plain"',
                "",
            ]
        ),
        encoding="utf-8",
    )

    routes = {
        "/demo-v0/demo.wasm": wasm_bytes,
        "/demo-v0/demo-portable.cwasm": cwasm_bytes,
    }
    httpd, base_url, _ = _start_http_server(routes)
    try:
        store_dir = tmp_path / "store"
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(mode=0o700)
        _download_for_test()(
            ["demo"],
            store_dir=str(store_dir),
            cache_dir=str(cache_dir),
            base_url=base_url,
            manifest_path=str(manifest_path),
        )
        # A fresh process runs the downloaded program at the front door, over this store, this
        # cache folder and this catalog: its compiled module is loaded, and nothing compiled.
        probe = (
            "import json, sys, tomllib, wasiverse; "
            "from wasiverse import _native; "
            f"cat = json.dumps(tomllib.loads(open({str(manifest_path)!r}).read())); "
            f"door = _native.NativeWasiverse(store={str(store_dir)!r}, "
            f"cache_dir={str(cache_dir)!r}, disable_cache=False, pooling=False, catalog=cat); "
            "before = wasiverse.stats(); "
            "run = door.start('demo', [], {}); "
            "after = wasiverse.stats(); "
            "run.close(); "
            "assert after['compiled'] == before['compiled'] == 0, (before, after); "
            "assert after['loaded_from_cache'] == before['loaded_from_cache'] + 1 == 1, "
            "(before, after); "
            "print('W3_ZERO_COMPILE_OK')"
        )
        sub = subprocess.run(
            [sys.executable, "-c", probe],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        assert "W3_ZERO_COMPILE_OK" in sub.stdout
    finally:
        httpd.shutdown()
        httpd.server_close()
