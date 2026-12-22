"""Tests for built-in wasiverse.download()."""

from __future__ import annotations

import hashlib
import http.server
import shutil
import socketserver
import threading
import tomllib
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import _download
from wasiverse._process import process

from tests._fixtures import (
    _STAGED_PYTHON_NAMES,
    release_tag,
    require_staged_python_set,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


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


def test_python_download_delivers_python_set_and_precompiled_zero_compile_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """wasiverse.download('python') populates store + guarded cache, runs with 0 HTTP on retry."""
    checkout_art = REPO_ROOT / "build" / "artifacts"
    require_staged_python_set(checkout_art)

    # Build a minimal valid manifest pointing at a loopback HTTP server serving the real Python
    # artifact set files (MANIFEST, SHA256SUMS, snapshot, plain, stdlib) under the catalog's tag.
    # Every file the catalog names for Python but the precompiled one, by the name it is staged
    # under. The catalog a release writes names the set's notices too.
    catalog = tomllib.loads((REPO_ROOT / "manifests" / "artifacts.toml").read_text("utf-8"))
    python = next(p for p in catalog["programs"] if p["name"] == "python")
    files_to_serve = {
        name: checkout_art / _STAGED_PYTHON_NAMES.get(name, name)
        for name in (str(f["asset_name"]) for f in python["files"] if f["role"] != "cwasm")
    }
    assert {"python-snapshot.wasm", "python.wasm", "python-stdlib.zip"} <= set(files_to_serve)
    tag = release_tag("python")
    routes = {f"/{tag}/{name}": p.read_bytes() for name, p in files_to_serve.items()}
    httpd, base_url, handler_cls = _start_http_server(routes)
    try:
        store_dir = tmp_path / "store"
        cache_dir = tmp_path / "cache"
        cache_dir.mkdir(mode=0o700)

        monkeypatch.setenv("WASIVERSE_BASE_URL", base_url)
        downloaded = wasiverse.Wasiverse(store=store_dir, cache_dir=cache_dir).download("python")
        roles = {row.role for row in downloaded}
        assert {"snapshot", "plain", "stdlib", "manifest", "checksums"}.issubset(roles)
        assert handler_cls.hits == len(files_to_serve)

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
        monkeypatch.setenv("WASIVERSE_CACHE", str(cache_dir))

        assert {p.name: p.downloaded for p in wasiverse.catalog()}["python"]
        done = wasiverse.run("python", ["-c", "print(6 * 7)"])
        assert done.exit_code == 0 and done.stopped is None and done.stdout == b"42\n"
    finally:
        httpd.shutdown()
        httpd.server_close()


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
    wv = wasiverse.Wasiverse(store=str(tmp_path / "store"), disable_cache=True)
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
    rows = wasiverse.Wasiverse(store=str(store), disable_cache=True).download(
        "jq", from_dir=str(folder)
    )
    assert [r.sha256 for r in rows] == [hashlib.sha256(data).hexdigest()]
    assert Path(rows[0].path).read_bytes() == data
    assert Path(rows[0].path).is_relative_to(store)


def test_a_download_through_a_wasiverse_without_a_cache_fills_no_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A `Wasiverse` made with `disable_cache=True` downloads with the cache off, so its
    download compiles nothing into a cache folder."""
    asked: list[dict[str, Any]] = []

    class _Native:
        def native_download_programs(self, programs: list[str], **kw: Any) -> list[Any]:
            asked.append(kw)
            return []

    class _Process:
        def load_native(self) -> _Native:
            return _Native()

    monkeypatch.setattr(_download, "process", lambda: _Process())
    wasiverse.Wasiverse(store=str(tmp_path / "store"), disable_cache=True).download("jq")
    wasiverse.Wasiverse(store=str(tmp_path / "store")).download("jq")
    assert [kw["disable_cache"] for kw in asked] == [True, False]


def test_the_package_takes_no_switch_that_lets_a_catalog_fill_a_cache(tmp_path: Path) -> None:
    """Only a build made for tests lets a catalog of the caller's own put compiled code into a
    cache. The package's download takes no such switch, and its native download does not
    either, so no call into a wheel a release ships can do it."""
    import inspect

    assert "allow_test_catalog_modules" not in inspect.signature(_download.fetch).parameters
    params = {"programs": "python", "from_dir": str(tmp_path), "store": str(tmp_path / "s")}
    with pytest.raises(TypeError):
        _download.fetch(params, allow_test_catalog_modules=True)  # type: ignore[call-arg]
    native = process().load_native()
    with pytest.raises(TypeError):
        native.native_download_programs(
            ["python"],
            store_dir=str(tmp_path / "s"),
            from_dir=str(tmp_path),
            allow_test_catalog_modules=True,
        )
    assert not (tmp_path / "s").exists()


def test_the_extension_has_no_counter_reset() -> None:
    """The process's counters only grow while it lives: no call sets them back, in any build,
    and a test counts from what it reads first."""
    assert not hasattr(process().load_native(), "native_reset_stats_for_test")
