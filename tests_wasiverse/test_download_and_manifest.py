"""Tests for built-in wasiverse.download() and Stage 1 pinned manifest generation."""

from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import socketserver
import subprocess
import sys
import threading
import tomllib
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import _download, cli
from wasiverse._process import process

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_manifest_generator() -> Any:
    script = REPO_ROOT / "release" / "generate_wasiverse_manifest.py"
    spec = importlib.util.spec_from_file_location("generate_wasiverse_manifest", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _CountingHandler(http.server.BaseHTTPRequestHandler):
    routes: dict[str, bytes] = {}
    hit_lock = threading.Lock()
    hits = 0

    def do_GET(self) -> None:
        with self.hit_lock:
            type(self).hits += 1
        body = self.routes.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        return


def _start_http_server(routes: dict[str, bytes]) -> tuple[socketserver.TCPServer, str, type]:
    class Handler(_CountingHandler):
        pass

    Handler.routes = dict(routes)
    Handler.hit_lock = threading.Lock()
    Handler.hits = 0
    httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    host, port = httpd.server_address
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, f"http://{host}:{port}", Handler


def test_generate_wasiverse_manifest_pins_all_guests_and_six_cwasm_platforms(
    tmp_path: Path,
) -> None:
    """Stage 1 manifest generator pins all 9 programs and all 6 portable .cwasm platforms."""
    gen = _load_manifest_generator()
    guests_dir = tmp_path / "guests"
    cwasm_dir = tmp_path / "cwasm"
    guests_dir.mkdir()
    cwasm_dir.mkdir()

    # Populate synthetic Stage 1 guest artifacts for all 9 catalog programs.
    for _prog, entries in gen._PROGRAM_LAYOUT.items():
        for role, _local, unpacked_name, comp_name, _req in entries:
            payload = f"payload:{unpacked_name}".encode()
            (guests_dir / unpacked_name).write_bytes(payload)
            if comp_name is not None:
                (guests_dir / comp_name).write_bytes(b"zst:" + payload)
            if role in ("snapshot", "plain", "reactor"):
                stem = unpacked_name.removesuffix(".wasm")
                for plat in gen.REQUIRED_CWASM_PLATFORMS:
                    raw_cwasm = f"cwasm:{stem}:{plat}".encode()
                    base = f"{stem}-{plat}-portable.cwasm"
                    (cwasm_dir / f"{base}.zst").write_bytes(b"zst:" + raw_cwasm)
                    (cwasm_dir / f"{base}.json").write_text(
                        json.dumps(
                            {
                                "sha256": _sha256(raw_cwasm),
                                "size_bytes": len(raw_cwasm),
                                "cpu_profile": "portable",
                                "engine_compat_hash": "0123456789abcdef",
                            }
                        ),
                        encoding="utf-8",
                    )

    out_path = tmp_path / "artifacts.toml"
    mirror_path = tmp_path / "mirror.toml"
    rc = gen.main(
        [
            "--template",
            str(REPO_ROOT / "manifests" / "artifacts.toml"),
            "--guests-dir",
            str(guests_dir),
            "--cwasm-dir",
            str(cwasm_dir),
            "--release-tag",
            "wasiverse-v0.1.0",
            "--require-all-programs",
            "--out",
            str(out_path),
            "--mirror",
            str(mirror_path),
        ]
    )
    assert rc == 0
    rendered = out_path.read_text(encoding="utf-8")
    assert rendered == mirror_path.read_text(encoding="utf-8")

    parsed = tomllib.loads(rendered)
    assert parsed["release_tag"] == "wasiverse-v0.1.0"
    assert len(parsed["programs"]) == 9
    by_name = {p["name"]: p for p in parsed["programs"]}

    py_files = by_name["python"]["files"]
    py_roles = [f["role"] for f in py_files]
    assert "snapshot" in py_roles and "plain" in py_roles and "stdlib" in py_roles
    assert "manifest" in py_roles and "checksums" in py_roles and "notices" in py_roles
    snap_cwasm = [f for f in py_files if f["role"] == "cwasm" and f.get("guest_role") == "snapshot"]
    plain_cwasm = [f for f in py_files if f["role"] == "cwasm" and f.get("guest_role") == "plain"]
    # The six desktop and server platforms, and none for Android.
    assert len(snap_cwasm) == 6
    assert len(plain_cwasm) == 6
    assert not [f["platform"] for f in snap_cwasm + plain_cwasm if "android" in f["platform"]]
    assert {f["platform"] for f in snap_cwasm} == set(gen.REQUIRED_CWASM_PLATFORMS)
    assert {f["platform"] for f in plain_cwasm} == set(gen.REQUIRED_CWASM_PLATFORMS)
    for prog in parsed["programs"]:
        for f in prog["files"]:
            if f["role"] == "cwasm":
                assert f["platform"] in gen.REQUIRED_CWASM_PLATFORMS, (prog["name"], f)

    # The release keeps each program's manual map and the digest of every manual it names.
    template = tomllib.loads((REPO_ROOT / "manifests" / "artifacts.toml").read_text("utf-8"))
    for want in template["programs"]:
        got = by_name[want["name"]]
        assert want["manuals"] and want["manual_sha256"], want["name"]
        assert got["manuals"] == want["manuals"], want["name"]
        assert got["manual_sha256"] == want["manual_sha256"], want["name"]

    # Missing even one platform fails loudly both for full releases and sec-guest subsets.
    (cwasm_dir / "awk-windows-aarch64-portable.cwasm.zst").unlink()
    for req_all in (True, False):
        with pytest.raises(ValueError, match="windows-aarch64"):
            gen.generate_manifest(
                template_path=REPO_ROOT / "manifests" / "artifacts.toml",
                guests_dir=guests_dir,
                cwasm_dir=cwasm_dir,
                release_tag="wasiverse-v0.1.0",
                repo_root=REPO_ROOT,
                require_all_programs=req_all,
            )


def test_python_download_delivers_python_set_and_precompiled_zero_compile_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """wasiverse.download('python') populates store + guarded cache, runs with 0 HTTP on retry."""
    checkout_art = REPO_ROOT / "build" / "artifacts"
    if not (checkout_art / "python-snapshot.wasm").is_file():
        pytest.skip("build/artifacts/python-snapshot.wasm not staged")

    # Build a minimal valid manifest pointing at a loopback HTTP server serving the real Python
    # artifact set files (MANIFEST, SHA256SUMS, snapshot, plain, stdlib) under wasiverse-v0.1.0.
    files_to_serve = {
        "python-snapshot.wasm": checkout_art / "python-snapshot.wasm",
        "python.wasm": checkout_art / "python.wasm",
        "python-stdlib.zip": checkout_art / "python-stdlib.zip",
        "python-MANIFEST": checkout_art / "MANIFEST",
        "python-SHA256SUMS": checkout_art / "SHA256SUMS",
    }
    routes = {f"/wasiverse-v0.1.0/{name}": p.read_bytes() for name, p in files_to_serve.items()}
    httpd, base_url, handler_cls = _start_http_server(routes)
    try:
        store_dir = tmp_path / "store"
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(mode=0o700)

        # Also test CLI default-cache alias refusal on unattested custom manifests.
        custom_manifest = tmp_path / "custom.toml"
        shutil.copy2(REPO_ROOT / "manifests" / "artifacts.toml", custom_manifest)
        with pytest.raises(ValueError, match="explicit non-default cache_dir"):
            _download.fetch(
                {"programs": "python", "from_dir": None, "store": str(store_dir)},
                manifest=custom_manifest,
                allow_unattested_test_manifest=True,
            )

        monkeypatch.setenv("WASIVERSE_BASE_URL", base_url)
        downloaded = wasiverse.Wasiverse(store=store_dir, cache_dir=cache_dir).download("python")
        roles = {row.role for row in downloaded}
        assert {"snapshot", "plain", "stdlib", "manifest", "checksums"}.issubset(roles)
        assert handler_cls.hits == 5

        # Read-only fast-path on second download makes 0 HTTP requests.
        handler_cls.hits = 0
        again = wasiverse.Wasiverse(store=store_dir, cache_dir=cache_dir).download("python")
        assert len(again) == len(downloaded)
        assert handler_cls.hits == 0

        # Copy any pre-warmed .cwasm from the local default cache into cache_dir so this test
        # verifies the downloaded store without repeating a 60s cold Cranelift compile of Python.
        warm_cache_str = process().load_native().native_default_cache_dir()
        if warm_cache_str:
            warm_cache = Path(warm_cache_str)
            if warm_cache.is_dir():
                for entry in warm_cache.iterdir():
                    if entry.is_file() and entry.name.endswith((".cwasm", ".blake3", ".meta")):
                        shutil.copy2(entry, cache_dir / entry.name)

        # Running from a clean environment pointing ONLY at the downloaded store works end-to-end.
        monkeypatch.setenv("WASIVERSE_STORE", str(store_dir))
        monkeypatch.delenv("WASI_PYTHON_ARTIFACTS", raising=False)
        monkeypatch.setenv("WASIVERSE_CACHE", str(cache_dir))

        assert {p.name: p.downloaded for p in wasiverse.catalog()}["python"]
        done = wasiverse.run("python", ["-c", "print(6 * 7)"])
        assert done.exit_code == 0 and done.stopped is None and done.stdout == b"42\n"

        # CLI `wasiverse-py download --programs python --json` also hits the 0-HTTP fast-path.
        rc = cli.main(
            [
                "download",
                "--programs",
                "python",
                "--dir",
                str(store_dir),
                "--cache-dir",
                str(cache_dir),
                "--base-url",
                base_url,
                "--json",
            ]
        )
        assert rc == 0 and handler_cls.hits == 0
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_python_download_precompiled_cwasm_runs_with_zero_compile(tmp_path: Path) -> None:
    """W3 live-download check: downloaded .cwasm executes with compiled == 0 and loaded == 1."""
    # Compile a tiny WASI command module and cross-compile its portable .cwasm via wasiverse CLI.
    cli_name = "wasiverse.exe" if os.name == "nt" else "wasiverse"
    cli_bin = REPO_ROOT / "target" / "debug" / cli_name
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
        _download.fetch(
            {"programs": "demo", "from_dir": None, "store": str(store_dir), "cache_dir": cache_dir},
            base_url=base_url,
            manifest=manifest_path,
            allow_unattested_test_manifest=True,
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


def test_wasiverse_release_workflow_and_npm_matrix_contracts() -> None:
    """Release workflow enforces two-stage ordering, 6 host targets, and pinned SHAs."""
    import re

    wf = (REPO_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    release = REPO_ROOT / "release"
    github_release = (release / "github_release.py").read_text(encoding="utf-8")
    crates_release = (release / "crates_release.py").read_text(encoding="utf-8")
    publish_common = (release / "publish_common.py").read_text(encoding="utf-8")
    assert 'RUST_TOOLCHAIN: "1.100.0"' in wf
    assert "--locked" in wf
    # The GitHub release is made by its script, from the pushed tag only.
    assert "release/github_release.py upload" in wf
    assert '"--verify-tag"' in github_release
    assert "!= 'full'" not in wf
    assert "build_layered.sh --verify-parity" in wf
    assert "set_key.py verify" in wf
    assert "cargo package" in wf
    assert 'cargo package -p "$crate"' not in wf
    # crates.io: cargo publishes what it packs, so the packed tarball must be the attested one,
    # and a version held with the attested checksum is skipped, any other stops the run.
    assert "release/crates_release.py publish" in wf
    assert '["cargo", "publish", "-p", crate, "--locked", "--allow-dirty", "--no-verify"]' in (
        crates_release
    )
    assert "packs to {got} here, not the attested" in crates_release
    assert "is on {registry} with the attested digest" in publish_common
    assert "release/npm_release.py publish" in wf
    # The package and CPython suites' shards are wasiverse's own: listed, fetched and run by
    # tests_wasiverse/suites; the legacy and own-guest shards still run through the adapter.
    assert "python3 -I tests_wasiverse/suites/shards.py --list" in wf
    assert 'python -m tests_wasiverse.suites.fetch --shard "$SHARD"' in wf
    assert 'python -m tests_wasiverse.suites --shard "$SHARD"' in wf
    assert "tests/upstream/fetch.py" not in wf
    assert '--upstream-shard "$SHARD"' in wf
    assert "--list-upstream-shards" in wf
    assert 'startswith(("legacy-", "own-guest-"))' in wf
    assert "max-parallel: 18" in wf
    assert "sec-runner publish refused" in wf
    assert 'WASI_PYTHON_ARTIFACTS="$PY_SET_DIR"' in wf
    assert "needs: [plan-lane, stage2-attest-and-verify]" in wf

    # Every non-comment line in guests/SHA256SUMS must pin a strictly 64-hex SHA-256 digest.
    sums_lines = (REPO_ROOT / "guests" / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    pin_count = 0
    for lineno, raw in enumerate(sums_lines, start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        assert len(parts) >= 3, f"guests/SHA256SUMS:{lineno}: expected '<sha256> <name> <url>'"
        assert re.fullmatch(r"[0-9a-f]{64}", parts[0]), (
            f"guests/SHA256SUMS:{lineno}: malformed SHA-256 ({len(parts[0])} chars): {parts[0]!r}"
        )
        pin_count += 1
    assert pin_count >= 40

    layered_sh = (REPO_ROOT / "guests" / "python" / "build_layered.sh").read_text(encoding="utf-8")
    assert "artifacts/LICENSES" in layered_sh

    # Publishing and attestation commands must never swallow errors with `|| true`.
    for line in wf.splitlines():
        if "|| true" in line:
            for forbidden in (
                "gh release",
                "gh attestation",
                "twine",
                "npm publish",
                "cargo publish",
            ):
                assert forbidden not in line, (
                    f"swallowed failure in release command: {line.strip()}"
                )

    for required_job in (
        "plan-lane:",
        "build-guests-linux:",
        "verify-guest-digests:",
        "precompile-cwasm:",
        "stage1-manifest-and-attest:",
        "test-built-guests:",
        "build-runners:",
        "sign-macos:",
        "sign-windows:",
        "pack:",
        "test-hosted:",
        "test-containers:",
        "verify-w3-live-download-and-upstream:",
        "verify-upstream-python-shards:",
        "stage2-attest-and-verify:",
        "publish-github-release:",
        "publish-pypi:",
        "verify-pypi:",
        "publish-npm:",
        "publish-crates:",
        "post-publish-confirm:",
    ):
        assert required_job in wf, f"missing release job {required_job}"

    for target_key in (
        "linux-x86_64",
        "linux-aarch64",
        "macos-x86_64",
        "macos-aarch64",
        "windows-x86_64",
        "windows-aarch64",
    ):
        assert f"platform: {target_key}" in wf, f"missing host matrix target {target_key}"
    # This release has no Android row and no musl row.
    assert "platform: android" not in wf
    assert "-musl" not in wf

    # Every third-party GitHub Action reference must be pinned to a 40-hex commit SHA.
    for match in re.finditer(r"^\s*-?\s*uses:\s*([^\s#]+)", wf, re.MULTILINE):
        ref = match.group(1)
        assert re.match(r"^[^@]+@[0-9a-f]{40}$", ref), f"unpinned action reference: {ref}"

    # Verify every npm platform package is declared and present on disk.
    root_pkg = json.loads((REPO_ROOT / "crates" / "wasiverse-node" / "package.json").read_text())
    opt_deps = root_pkg["optionalDependencies"]
    expected_npm = {
        "linux-x86_64": "@wasiverse/native-linux-x86_64",
        "linux-aarch64": "@wasiverse/native-linux-aarch64",
        "macos-x86_64": "@wasiverse/native-macos-x86_64",
        "macos-aarch64": "@wasiverse/native-macos-aarch64",
        "windows-x86_64": "@wasiverse/native-windows-x86_64",
        "windows-aarch64": "@wasiverse/native-windows-aarch64",
    }
    assert set(opt_deps.keys()) == set(expected_npm.values())
    for folder, pkg_name in expected_npm.items():
        plat_pkg = json.loads(
            (REPO_ROOT / "crates" / "wasiverse-node" / "npm" / folder / "package.json").read_text()
        )
        assert plat_pkg["name"] == pkg_name
        assert plat_pkg["version"] == opt_deps[pkg_name] == root_pkg["version"]


def test_upstream_shard_list_and_fail_closed_junit_gate(tmp_path: Path) -> None:
    """Stage-2 release runner exposes all 100 shards and fails closed on blocked skips."""
    script = REPO_ROOT / "tests_wasiverse" / "run_legacy_parity.py"
    spec = importlib.util.spec_from_file_location("run_legacy_parity", script)
    assert spec is not None and spec.loader is not None
    parity = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(parity)

    shards = parity.list_upstream_shards()
    assert len(shards) == 100
    assert "upstream-meta" in shards
    assert {
        "legacy-v14-core",
        "legacy-v14-teardown",
        "legacy-v14-embedding",
        "legacy-v12-hostile",
    } <= set(shards)
    assert "upstream-release-001" in shards
    assert "own-guest-a" in shards and "own-guest-d" in shards

    # Blocked source-tree skip must fail closed.
    blocked_xml = tmp_path / "blocked.xml"
    blocked_xml.write_text(
        '<testsuites><testsuite tests="2" failures="0" errors="0" skipped="1">'
        '<testcase classname="a" name="ok"/>'
        '<testcase classname="tests.checks.test_v1_3_upstream_suites" '
        'name="test_upstream_suite[numpy-slow-linalg]">'
        '<skipped type="pytest.skip" message="needs: source tree numpy"/>'
        "</testcase></testsuite></testsuites>",
        encoding="utf-8",
    )
    assert parity._check_junit_xml_fail_closed(blocked_xml) == 1

    # Zero passing tests must fail closed even when only xfails or oracle skips ran.
    zero_pass_xml = tmp_path / "zero_pass.xml"
    zero_pass_xml.write_text(
        '<testsuites><testsuite tests="1" failures="0" errors="0" skipped="1">'
        '<testcase classname="tests.checks.test_v1_3_data_stack" '
        'name="test_goldens_reproduce_under_the_pinned_oracle">'
        '<skipped type="pytest.skip" message="needs: oracle"/>'
        "</testcase></testsuite></testsuites>",
        encoding="utf-8",
    )
    assert parity._check_junit_xml_fail_closed(zero_pass_xml) == 1

    # Passing shard with plugin-verified pytest.xfail and CI-only oracle skip passes.
    ok_xml = tmp_path / "ok.xml"
    ok_xml.write_text(
        '<testsuites><testsuite tests="3" failures="0" errors="0" skipped="2">'
        '<testcase classname="tests.checks.test_v1_3_data_stack" name="test_pass"/>'
        '<testcase classname="tests.checks.test_v1_3_upstream_suites" name="test_gap">'
        '<skipped type="pytest.xfail" message="known gap"/>'
        "</testcase>"
        '<testcase classname="tests.checks.test_v1_3_data_stack" '
        'name="test_goldens_reproduce_under_the_pinned_oracle">'
        '<skipped type="pytest.skip" message="needs: oracle"/>'
        "</testcase></testsuite></testsuites>",
        encoding="utf-8",
    )
    assert parity._check_junit_xml_fail_closed(ok_xml) is None


def test_an_unknown_name_is_the_same_error_in_download_and_run(tmp_path: Path) -> None:
    """`download` and `run` refuse a name the catalog does not hold with one class and the
    same words, before any request."""
    wv = wasiverse.Wasiverse(store=str(tmp_path / "store"))
    with pytest.raises(wasiverse.UnknownProgram) as fetched:
        wv.download("pythn", from_dir=str(tmp_path))
    with pytest.raises(wasiverse.UnknownProgram) as ran:
        wv.run("pythn", [])
    assert str(fetched.value) == str(ran.value)
    assert str(ran.value).startswith("unknown program 'pythn'; the catalog holds ")


def test_a_download_that_cannot_reach_its_file_raises_download_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A download whose file cannot be reached, from a folder that lacks it or a loopback port
    nothing listens on, raises `DownloadFailed`, a `RuntimeError` and not a `NotDownloaded`, in
    words that name the file and no token of the address. Nothing leaves this machine."""
    empty = tmp_path / "empty"
    empty.mkdir()
    probe = socketserver.TCPServer(("127.0.0.1", 0), http.server.BaseHTTPRequestHandler)
    port = probe.server_address[1]
    probe.server_close()
    wv = wasiverse.Wasiverse(store=str(tmp_path / "store"), cache_dir=False)
    attempts = [
        lambda: wv.download("jq", from_dir=str(empty)),
        lambda: wv.download("jq"),
    ]
    monkeypatch.setenv("WASIVERSE_BASE_URL", f"http://127.0.0.1:{port}/base?token=hidden")
    for attempt in attempts:
        with pytest.raises(wasiverse.DownloadFailed) as failed:
            attempt()
        assert isinstance(failed.value, RuntimeError)
        assert not isinstance(failed.value, wasiverse.NotDownloaded)
        said = str(failed.value)
        assert said.startswith("downloading jq failed: "), said
        assert "'jq.wasm" in said, said
        assert "hidden" not in said, said
    assert not any(p.is_file() for p in (tmp_path / "store").rglob("*"))


def test_download_reads_the_catalog_that_stands_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With a catalog standing in for the built-in one, `download` checks each file against
    that catalog's pins and no other: a file the stand-in pins is fetched from a folder,
    though the built-in catalog pins other bytes for it."""
    from wasiverse import _artifacts

    data = b"jq built by this check"
    folder = tmp_path / "release"
    folder.mkdir()
    cat = _artifacts._catalog()
    programs = []
    for p in cat.programs:
        p = dict(p)
        if p["name"] == "jq":
            files = [f for f in p["files"] if f["role"] in ("plain",)]
            p["files"] = [
                {
                    **{k: v for k, v in f.items() if not k.startswith("compressed_")},
                    "asset_name": "jq.wasm",
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "size_bytes": len(data),
                }
                for f in files
            ]
            for f in p["files"]:
                (folder / str(f["asset_name"])).write_bytes(data)
        programs.append(p)
    stand_in = cat._replace(programs=programs, by_name={**cat.by_name})
    monkeypatch.setattr(_artifacts, "_catalog", lambda: stand_in)
    store = tmp_path / "store"
    rows = wasiverse.Wasiverse(store=str(store), cache_dir=False).download(
        "jq", from_dir=str(folder)
    )
    assert [r.sha256 for r in rows] == [hashlib.sha256(data).hexdigest()]
    assert Path(rows[0].path).read_bytes() == data
    assert Path(rows[0].path).is_relative_to(store)
