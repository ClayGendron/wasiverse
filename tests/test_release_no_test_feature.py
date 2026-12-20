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
# The core's refusal of a compiled program the built-in catalog does not pin, which only a build
# without the feature holds.
GATE = b"; only its own are installed"
CLEAN = b"\x7fELF built for users: --cache-dir, download, run" + GATE
MARKED = b"\x7fELF unknown option --allow-test-catalog-modules for download" + GATE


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
    # The addon exports `plant_panic` by its JavaScript name, which a check calls.
    planted = (REPO_ROOT / "crates/wasiverse-node/src/planted.rs").read_text(encoding="utf-8")
    checks = (REPO_ROOT / "crates/wasiverse-node/test/node_bun.test.mjs").read_text("utf-8")
    assert "pub fn plant_panic(" in planted and "native.plantPanic(" in checks
    assert "plantPanic" in names


@pytest.mark.parametrize("kind", ["command", "wheel", "npm package"])
def test_a_binary_without_the_core_s_gate_fails(
    kind: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A build with the feature compiles the core's refusal out, so a binary that lacks it was
    built so, though it holds none of the switches' names."""
    ungated = CLEAN.replace(GATE, b"")
    if kind == "command":
        path = tmp_path / "wasiverse"
        path.write_bytes(ungated)
        label = "wasiverse"
    elif kind == "wheel":
        path = wheel(tmp_path / "w.whl", {"wasiverse/_native.abi3.so": ungated})
        label = "w.whl!wasiverse/_native.abi3.so"
    else:
        path = package(tmp_path / "n.tgz", {"package/wasiverse.node": ungated})
        label = "n.tgz!package/wasiverse.node"
    code, _, err = run(capsys, path)
    assert code == 1
    assert f"ERROR: {label} lacks the core's refusal of a compiled program" in err


def test_the_gate_read_for_is_the_core_s_refusal_and_only_a_default_build_has_it() -> None:
    """The text the check requires is the one the core compiles in only without the feature: a
    refusal reworded, or moved out from under the gate, would fail every build or none."""
    assert script().GATE == GATE
    cache = (REPO_ROOT / "crates/wasiverse-core/src/cache.rs").read_text(encoding="utf-8")
    gated = cache.split('#[cfg(not(feature = "test-switches"))]\nfn built_in_catalog_pins(', 1)
    assert len(gated) == 2, "the core's refusal is no longer under the gate"
    body = gated[1].split("\n}\n", 1)[0]
    assert GATE.decode().lstrip("; ") in " ".join(body.replace("\\\n", " ").split())
    assert cache.count(GATE.decode().lstrip("; ")) == 1


# Each use of the feature in the code that ships, by file, with the names a build with it holds
# for those uses. A use with no name a binary keeps, such as the core's own check, names none.
# A new switch changes a count here, and the test below fails until the switch's name is in the
# check's list and its count is recorded.
GATED = {
    "crates/wasiverse-core/src/cache.rs": (2, ()),
    "crates/wasiverse-core/src/grants.rs": (1, ()),
    "crates/wasiverse/src/cli/args.rs": (1, ()),
    "crates/wasiverse/src/cli/download.rs": (7, ("test-catalog-modules",)),
    "crates/wasiverse/src/front_door.rs": (5, ()),
    "crates/wasiverse/src/internal.rs": (1, ()),
    "crates/wasiverse-py/src/lib.rs": (7, ("test_catalog_modules", "native_ending_words")),
    "crates/wasiverse-node/src/lib.rs": (3, ("testCatalogPath", "TEST_SWITCHES")),
}


# The same for the Node addon's feature that lets a check plant a panic.
PANIC_GATED = {
    "crates/wasiverse-node/src/planted.rs": (4, ("a panic planted at",)),
}


@pytest.mark.parametrize(
    ("feature", "gated"), [("test-switches", GATED), ("test-panic", PANIC_GATED)]
)
def test_every_use_of_the_feature_is_known_and_its_names_are_read_for(
    feature: str, gated: dict[str, tuple[int, tuple[str, ...]]]
) -> None:
    """A switch added under a feature made for tests is seen here: the uses are counted in every
    source file that ships, and each name a known use keeps is in the check's list."""
    found: dict[str, int] = {}
    for path in sorted((REPO_ROOT / "crates").glob("*/src/**/*.rs")):
        count = path.read_text(encoding="utf-8").count(f'feature = "{feature}"')
        if count:
            found[path.relative_to(REPO_ROOT).as_posix()] = count
    assert found == {path: count for path, (count, _) in gated.items()}
    names = {n.decode() for n in script().NAMES}
    for path, (_, kept) in gated.items():
        for name in kept:
            assert name in names, (path, name)
            assert name in (REPO_ROOT / path).read_text(encoding="utf-8"), (path, name)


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
