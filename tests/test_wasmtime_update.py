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
    for name in ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml"):
        (tmp_path / name).write_bytes((ROOT / name).read_bytes())
    (tmp_path / "docs").mkdir()
    page = f"You need Rust {_oldest_rust(ROOT).rpartition('.')[0]} or later.\n"
    (tmp_path / "docs" / "rust.md").write_text(page)
    return tmp_path


def _oldest_rust(root: Path) -> str:
    doc = tomllib.loads((root / "Cargo.toml").read_text())
    return str(doc["workspace"]["package"]["rust-version"])


def _next_patch(version: str) -> str:
    major, minor, patch = version.split(".")
    return f"{major}.{minor}.{int(patch) + 1}"


def _resolver(locked: str, rust: str = "1.0"):
    """A stand-in for cargo that locks Wasmtime at `locked`, which needs `rust`."""

    def resolve(root: Path) -> str:
        lock = root / "Cargo.lock"
        now = _tool().locked_versions(root)["wasmtime"]
        text = lock.read_text()
        for name in ("wasmtime", "wasmtime-environ"):
            text = text.replace(
                f'name = "{name}"\nversion = "{now}"', f'name = "{name}"\nversion = "{locked}"'
            )
        lock.write_text(text)
        return rust

    return resolve


def test_the_version_is_written_in_one_place_alone():
    version = _tool().current(ROOT)
    for manifest in [*ROOT.glob("crates/*/Cargo.toml"), *ROOT.glob("examples/*/Cargo.toml")]:
        assert version not in manifest.read_text(), manifest
    assert set(_tool().locked_versions(ROOT).values()) == {version}


def test_modules_are_measured_with_the_parser_wasmtime_reads_them_with():
    """A parser of our own would stay behind at the next Wasmtime, and read a module otherwise."""
    for manifest in [ROOT / "Cargo.toml", *ROOT.glob("crates/*/Cargo.toml")]:
        doc = tomllib.loads(manifest.read_text())
        tables = [doc.get("dependencies", {}), doc.get("workspace", {}).get("dependencies", {})]
        assert not any("wasmparser" in table for table in tables), manifest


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


def test_a_wasmtime_that_needs_a_newer_rust_raises_the_oldest_one_claimed(tmp_path):
    root = _workspace(tmp_path)
    new = _next_patch(_tool().current(root))
    major, minor, _ = (int(part) for part in _oldest_rust(root).split("."))
    _tool().update(root, new, resolve=_resolver(new, f"{major}.{minor + 1}.0"))
    assert _oldest_rust(root) == f"{major}.{minor + 1}.0"
    page = (root / "docs" / "rust.md").read_text()
    assert page == f"You need Rust {major}.{minor + 1} or later.\n"


def test_a_wasmtime_that_needs_an_older_rust_changes_no_claim(tmp_path):
    root = _workspace(tmp_path)
    new = _next_patch(_tool().current(root))
    before = _oldest_rust(root)
    _tool().update(root, new, resolve=_resolver(new, "1.70"))
    assert _oldest_rust(root) == before


def test_a_wasmtime_that_needs_more_than_our_own_rust_changes_nothing(tmp_path):
    root = _workspace(tmp_path)
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    new = _next_patch(_tool().current(root))
    with pytest.raises(SystemExit, match=r"needs Rust 1\.999.*rust-toolchain\.toml"):
        _tool().update(root, new, resolve=_resolver(new, "1.999.0"))
    assert before == {path: path.read_bytes() for path in before}
