"""A first run of a program: the command fetches it, says so and runs it; with downloads off, or
offline, it says how to get it and exits 3; a library call never makes a request. Every request
is counted on a loopback server."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import wasiverse

from tests._fixtures import release_tag, require_built_guest
from tests._install import (
    DEMO_TAG,
    DemoCatalog,
    built_command,
    clean_env,
    current_install,  # noqa: F401 - a fixture, requested by name
    dead_url,
    format_bytes,
    program_files,
    serving,
    stale_install_reason,
    wire_bytes,
)

JQ_FILES = ("jq.wasm.zst", "jq-notices.zip")


def _offline_error(name: str, reason_prefix: str = "") -> tuple[str, str]:
    head = f"error: {name} is not downloaded and could not be fetched ({reason_prefix}"
    tail = (
        f"); run 'wasiverse download {name}', "
        f"or 'wasiverse download --from <folder> {name}' without a network\n"
    )
    return head, tail


def test_a_first_run_of_jq_fetches_jqs_files_and_runs_it(tmp_path: Path) -> None:
    require_built_guest("jq", JQ_FILES)
    cmd = built_command()
    with serving() as server:
        env = clean_env(WASIVERSE_BASE_URL=server.url)
        argv = [str(cmd), "run", "--store", str(tmp_path), "jq", "-n", "1"]
        done = subprocess.run(argv, env=env, capture_output=True, stdin=subprocess.DEVNULL)
        host = server.url.removeprefix("http://")
        size = format_bytes(wire_bytes("jq"))
        assert done.stderr.decode() == (
            f"wasiverse: jq is not downloaded; fetching 2 files, {size} from {host}\n"
            "wasiverse: verified jq\n"
        )
        assert (done.returncode, done.stdout) == (0, b"1\n")
        assert sorted(server.paths) == sorted(
            f"/{release_tag('jq')}/{f['asset_name']}" for f in program_files("jq")
        )
        again = subprocess.run(argv, env=env, capture_output=True, stdin=subprocess.DEVNULL)
        assert (again.returncode, again.stdout, again.stderr) == (0, b"1\n", b"")
        assert server.hits == 2


def test_with_downloads_off_or_no_server_a_run_says_how_and_exits_3(tmp_path: Path) -> None:
    cmd = built_command()
    with serving() as server:
        runs = [
            (["--no-download"], clean_env(WASIVERSE_BASE_URL=server.url)),
            ([], clean_env(WASIVERSE_BASE_URL=server.url, WASIVERSE_NO_DOWNLOAD="1")),
        ]
        for flags, env in runs:
            argv = [str(cmd), "run", "--store", str(tmp_path), *flags, "jq", "-n", "1"]
            done = subprocess.run(argv, env=env, capture_output=True, stdin=subprocess.DEVNULL)
            assert (done.returncode, done.stdout) == (3, b"")
            assert done.stderr.decode() == (
                "error: jq is not downloaded and could not be fetched (downloads are turned off); "
                "run 'wasiverse download jq', "
                "or 'wasiverse download --from <folder> jq' without a network\n"
            )
        assert server.hits == 0
    argv = [str(cmd), "run", "--store", str(tmp_path), "jq", "-n", "1"]
    env = clean_env(WASIVERSE_BASE_URL=dead_url())
    done = subprocess.run(argv, env=env, capture_output=True, stdin=subprocess.DEVNULL)
    lines = done.stderr.decode().splitlines(keepends=True)
    head, tail = _offline_error("jq")
    assert done.returncode == 3 and len(lines) == 2, done.stderr
    assert lines[0].startswith("wasiverse: jq is not downloaded; fetching 2 files, ")
    assert lines[1].startswith(head) and lines[1].endswith(tail)


def test_a_first_run_of_python_says_the_sets_size_before_it_fetches(tmp_path: Path) -> None:
    cmd = built_command()
    empty = tmp_path / "empty"
    empty.mkdir()
    with serving(empty) as server:
        argv = [str(cmd), "run", "--store", str(tmp_path / "store"), "python", "-c", "1"]
        env = clean_env(WASIVERSE_BASE_URL=server.url)
        done = subprocess.run(argv, env=env, capture_output=True, stdin=subprocess.DEVNULL)
        count = sum(1 for f in program_files("python") if f["role"] != "cwasm")
        size = format_bytes(wire_bytes("python"))
        host = server.url.removeprefix("http://")
        first = done.stderr.decode().splitlines()[0]
        assert (
            first
            == f"wasiverse: python is not downloaded; fetching {count} files, {size} from {host}"
        )
        assert size.endswith(" MiB") and float(size.split()[0]) > 200
        assert done.returncode == 3 and server.hits == 1


@pytest.fixture
def empty_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point every folder a library run searches at empty ones, and drop the mirror."""
    store = tmp_path / "store"
    store.mkdir()
    monkeypatch.setenv("WASIVERSE_STORE", str(store))
    monkeypatch.delenv("WASIVERSE_NO_DOWNLOAD", raising=False)
    return store


def test_a_library_run_never_fetches_and_names_the_command(
    empty_roots: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with serving() as server:
        monkeypatch.setenv("WASIVERSE_BASE_URL", server.url)
        with pytest.raises(wasiverse.NotDownloaded, match="run 'wasiverse download jq' first"):
            wasiverse.run("jq", ["-n", "1"])
        assert server.hits == 0


def _fetch(program: str, store: Path, manifest: Path, from_dir: Path | None = None) -> Any:
    """A library download into `store` with no compile cache, from the catalog `manifest`,
    which only the library's own download seam takes."""
    from wasiverse import _download

    params = {
        "programs": program,
        "from_dir": from_dir,
        "store": str(store),
        "cache_dir": None,
        "disable_cache": True,
    }
    return _download.fetch(params, manifest=manifest)


@pytest.mark.usefixtures("current_install")
def test_the_mirror_variable_serves_a_library_download(
    empty_roots: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    demo = DemoCatalog(tmp_path / "demo")
    with serving(demo.assets, DEMO_TAG) as server:
        monkeypatch.setenv("WASIVERSE_BASE_URL", server.url)
        rows = _fetch("demo", empty_roots, demo.manifest)
        assert {r["role"] for r in rows} == {"plain"}
        assert server.paths == [f"/{DEMO_TAG}/demo.wasm"]
    monkeypatch.setenv("WASIVERSE_BASE_URL", "http://example.com/mirror")
    with pytest.raises(Exception, match=r"\$WASIVERSE_BASE_URL"):
        _fetch("demo", empty_roots / "other", demo.manifest)


@pytest.mark.usefixtures("current_install")
def test_a_library_download_from_a_folder_makes_no_request(
    empty_roots: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    demo = DemoCatalog(tmp_path / "demo")
    with serving(demo.assets, DEMO_TAG) as server:
        monkeypatch.setenv("WASIVERSE_BASE_URL", server.url)
        rows = _fetch("demo", empty_roots, demo.manifest, from_dir=demo.assets)
        assert {r["role"] for r in rows} == {"plain"}
        assert server.hits == 0


def test_a_stale_install_is_named_before_it_can_download() -> None:
    def old_download(programs: str = "python", *, dir: object = None) -> None:
        return None

    reason = stale_install_reason(old_download)
    assert reason is not None and "older than this tree" in reason
    assert "uv pip install --force-reinstall" in reason
    assert stale_install_reason(wasiverse.download) is None
