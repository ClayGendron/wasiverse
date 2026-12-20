"""The check that the shipped binaries were built without the feature made for tests: it reads the
packed command whole, each extension module in a wheel, and each addon in an npm package, and
fails on any that holds the feature's word, or on a package with nothing to read."""

from __future__ import annotations

import importlib.util
import io
import sys
import tarfile
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

from tests._fixtures import REPO_ROOT

SCRIPT = REPO_ROOT / "release" / "no_test_feature.py"
CLEAN = b"\x7fELF built for users: --cache-dir, download, run"
MARKED = b"\x7fELF unknown option --allow-test-catalog-modules for download"


def script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("no_test_feature", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["no_test_feature"] = module
    spec.loader.exec_module(module)
    return module


def wheel(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("wasiverse/__init__.py", b"")
        for name, data in members.items():
            z.writestr(name, data)
    return path


def package(path: Path, members: dict[str, bytes]) -> Path:
    with tarfile.open(path, "w:gz") as t:
        for name, data in {"package/package.json": b"{}", **members}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return path


def run(capsys: pytest.CaptureFixture[str], *paths: Path) -> tuple[int, str, str]:
    code = script().main([str(p) for p in paths])
    out, err = capsys.readouterr()
    return code, out, err


def test_binaries_built_without_the_feature_pass_and_each_is_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    command = tmp_path / "wasiverse-1.2.3-x86_64-unknown-linux-gnu"
    command.write_bytes(CLEAN)
    whl = wheel(tmp_path / "w.whl", {"wasiverse/_native.abi3.so": CLEAN})
    tgz = package(tmp_path / "n.tgz", {"package/wasiverse.node": CLEAN})
    code, out, err = run(capsys, command, whl, tgz)
    assert (code, err) == (0, "")
    assert out.splitlines() == [
        f"{command.name}: built without the test switches",
        "w.whl!wasiverse/_native.abi3.so: built without the test switches",
        "n.tgz!package/wasiverse.node: built without the test switches",
    ]


@pytest.mark.parametrize("name", [n.decode() for n in script().NAMES])
def test_each_switch_s_name_fails_a_binary(
    name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "wasiverse"
    path.write_bytes(CLEAN + name.encode() + CLEAN)
    code, _, err = run(capsys, path)
    assert code == 1
    assert f"ERROR: wasiverse holds {name}" in err


def test_the_names_read_for_are_those_the_switches_are_spelled_with() -> None:
    """The names follow the code: a switch renamed without the check would pass unseen."""
    names = {n.decode() for n in script().NAMES}
    spelled = {
        "crates/wasiverse/src/cli/download.rs": "--allow-test-catalog-modules",
        "crates/wasiverse-py/src/lib.rs": "native_download_test_catalog_modules",
        "crates/wasiverse-node/src/lib.rs": '"testCatalogPath"',
    }
    for path, name in spelled.items():
        assert name in (REPO_ROOT / path).read_text(encoding="utf-8"), path
        assert any(n in name for n in names), name
    node = (REPO_ROOT / "crates/wasiverse-node/src/lib.rs").read_text(encoding="utf-8")
    assert "pub const TEST_SWITCHES" in node and "TEST_SWITCHES" in names


@pytest.mark.parametrize("kind", ["command", "wheel", "npm package"])
def test_a_binary_that_holds_the_features_word_fails_by_name(
    kind: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if kind == "command":
        path = tmp_path / "wasiverse.exe"
        path.write_bytes(MARKED)
        label = "wasiverse.exe"
    elif kind == "wheel":
        path = wheel(tmp_path / "w.whl", {"wasiverse/_native.pyd": MARKED})
        label = "w.whl!wasiverse/_native.pyd"
    else:
        path = package(
            tmp_path / "n.tgz", {"package/wasiverse.node": b"native_download_test_catalog_modules"}
        )
        label = "n.tgz!package/wasiverse.node"
    code, _, err = run(capsys, path)
    assert code == 1
    assert f"ERROR: {label} holds test" in err and "built with test switches" in err


@pytest.mark.parametrize("kind", ["wheel", "npm package"])
def test_a_package_with_no_binary_to_read_fails(
    kind: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if kind == "wheel":
        path = wheel(tmp_path / "w.whl", {"wasiverse/_native.pyi": MARKED})
    else:
        path = package(tmp_path / "n.tgz", {"package/index.js": MARKED})
    code, _, err = run(capsys, path)
    assert code == 1
    assert "holds no binary to check" in err


def test_a_file_that_cannot_be_read_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = tmp_path / "w.whl"
    broken.write_bytes(b"not a zip")
    assert run(capsys, broken)[0] == 2
    assert run(capsys, tmp_path / "absent")[0] == 2
    assert script().main([]) == 2
