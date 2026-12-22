"""One command moves the workspace to a new Wasmtime, whole or not at all."""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _tool():
    path = ROOT / "release" / "wasmtime_update.py"
    spec = importlib.util.spec_from_file_location("wasmtime_update", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _workspace(tmp_path: Path) -> Path:
    for name in ("Cargo.toml", "Cargo.lock"):
        (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    return tmp_path


def _next_patch(version: str) -> str:
    major, minor, patch = version.split(".")
    return f"{major}.{minor}.{int(patch) + 1}"


def _resolver(locked: str):
    """A stand-in for cargo that locks Wasmtime at `locked`."""

    def resolve(root: Path) -> None:
        lock = root / "Cargo.lock"
        now = _tool().locked_versions(root)["wasmtime"]
        text = lock.read_text()
        for name in ("wasmtime", "wasmtime-environ"):
            text = text.replace(
                f'name = "{name}"\nversion = "{now}"', f'name = "{name}"\nversion = "{locked}"'
            )
        lock.write_text(text)

    return resolve


def test_the_version_is_written_in_one_place_alone():
    version = _tool().current(ROOT)
    for manifest in [*ROOT.glob("crates/*/Cargo.toml"), *ROOT.glob("examples/*/Cargo.toml")]:
        assert version not in manifest.read_text(), manifest
    assert set(_tool().locked_versions(ROOT).values()) == {version}


def test_an_update_moves_the_manifest_and_the_lock(tmp_path):
    root = _workspace(tmp_path)
    new = _next_patch(_tool().current(root))
    _tool().update(root, new, resolve=_resolver(new))
    assert _tool().current(root) == new
    deps = tomllib.loads((root / "Cargo.toml").read_text())["workspace"]["dependencies"]
    assert deps["wasmtime"]["version"] == deps["wasmtime-environ"]["version"] == new


def test_a_lock_at_another_version_changes_nothing(tmp_path):
    root = _workspace(tmp_path)
    before = {n: (root / n).read_bytes() for n in ("Cargo.toml", "Cargo.lock")}
    new = _next_patch(_tool().current(root))
    with pytest.raises(SystemExit, match="locked"):
        _tool().update(root, new, resolve=_resolver(_next_patch(new)))
    assert before == {n: (root / n).read_bytes() for n in before}


@pytest.mark.parametrize("version", ["", "51", "51.0", "v51.0.3", "51.0.3-rc.1", "1.0.0"])
def test_a_version_that_is_not_a_newer_release_is_refused(tmp_path, version):
    root = _workspace(tmp_path)
    before = (root / "Cargo.toml").read_bytes()
    with pytest.raises(SystemExit):
        _tool().update(root, version, resolve=_resolver(version))
    assert (root / "Cargo.toml").read_bytes() == before
