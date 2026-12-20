"""One command sets the release version in every file that holds it, and a check refuses any file
that disagrees with the workspace version.

The version lives in Cargo.toml, Cargo.lock, the root and six platform npm package manifests,
python/pyproject.toml, python/wasiverse/__init__.py, README.md, and docs/install.md. Rehearsal
versions take a hyphen in Cargo, npm, and tags (`0.1.0-rc.1`), and PEP 440 spelling in Python
(`0.1.0rc1`). The committed catalogs keep their own `release_tag` and are never touched.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

from tests._fixtures import REPO_ROOT

SCRIPT = REPO_ROOT / "release" / "set_version.py"
PUBLISHED_CRATES = (
    "wasiverse",
    "wasiverse-catalog",
    "wasiverse-store",
    "wasiverse-wasi-p1",
    "wasiverse-core",
)
PLATFORMS = (
    "linux-x86_64",
    "linux-aarch64",
    "macos-x86_64",
    "macos-aarch64",
    "windows-x86_64",
    "windows-aarch64",
)
CATALOGS = (
    "manifests/artifacts.toml",
    "crates/wasiverse-catalog/artifacts.toml",
)


def load_script() -> ModuleType:
    assert SCRIPT.is_file(), f"{SCRIPT.relative_to(REPO_ROOT)} is missing"
    spec = importlib.util.spec_from_file_location("set_version", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["set_version"] = module
    spec.loader.exec_module(module)
    return module


def copy_version_tree(dst: Path) -> dict[str, bytes]:
    """Copy every file that holds the version, every member Cargo.toml, and both catalogs."""
    cargo = tomllib.loads((REPO_ROOT / "Cargo.toml").read_text(encoding="utf-8"))
    members = [f"{m}/Cargo.toml" for m in cargo["workspace"]["members"]]
    rels = [
        "Cargo.toml",
        "Cargo.lock",
        "crates/wasiverse-node/package.json",
        *(f"crates/wasiverse-node/npm/{p}/package.json" for p in PLATFORMS),
        "python/pyproject.toml",
        "python/wasiverse/__init__.py",
        "README.md",
        "docs/install.md",
        *CATALOGS,
        *members,
    ]
    before: dict[str, bytes] = {}
    for rel in dict.fromkeys(rels):
        src = REPO_ROOT / rel
        target = dst / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
        before[rel] = src.read_bytes()
    return before


def fake_refresh_lock(root: Path) -> None:
    """Update every workspace member's version in Cargo.lock without invoking cargo."""
    cargo = tomllib.loads((root / "Cargo.toml").read_text(encoding="utf-8"))
    version = str(cargo["workspace"]["package"]["version"])
    names = {
        str(tomllib.loads((root / m / "Cargo.toml").read_text(encoding="utf-8"))["package"]["name"])
        for m in cargo["workspace"]["members"]
    }
    lock_path = root / "Cargo.lock"
    blocks = lock_path.read_text(encoding="utf-8").split("\n[[package]]\n")
    updated = [blocks[0]]
    for block in blocks[1:]:
        match = re.search(r'^name = "([^"]+)"$', block, re.M)
        if match and match.group(1) in names and "\nsource = " not in f"\n{block}":
            block = re.sub(
                r'^version = "[^"]+"$',
                f'version = "{version}"',
                block,
                count=1,
                flags=re.M,
            )
        updated.append(block)
    lock_path.write_text("\n[[package]]\n".join(updated), encoding="utf-8")


def test_every_version_file_matches_the_workspace_version() -> None:
    mod = load_script()
    assert mod.version_faults(REPO_ROOT) == []


def test_valid_versions_map_to_expected_python_spelling() -> None:
    mod = load_script()
    cases = {
        "0.1.0": "0.1.0",
        "1.2.3": "1.2.3",
        "10.20.30": "10.20.30",
        "0.1.0-rc.0": "0.1.0rc0",
        "0.1.0-rc.1": "0.1.0rc1",
        "0.1.0-rc.12": "0.1.0rc12",
        "0.2.0-a.1": "0.2.0a1",
        "0.2.0-b.2": "0.2.0b2",
    }
    for version, py in cases.items():
        assert mod.python_version(version) == py


INVALID_VERSIONS = [
    "",
    "0.1",
    "1",
    "0.1.0.0",
    "01.0.0",
    "0.01.0",
    "0.1.00",
    "v0.1.0",
    "wasiverse-v0.1.0",
    "0.1.0rc1",
    "0.1.0-rc1",
    "0.1.0-rc.01",
    "0.1.0-rc.",
    "0.1.0-rc",
    "0.1.0-",
    "0.1.0+build",
    "0.1.0-rc.1+build",
    "0.1.0-alpha.1",
    "0.1.0-beta.1",
    "0.1.0-dev.1",
    "0.1.0-foo.1",
    "0.1.0.post1",
    "0.1.0-1",
    "0.1.0-rc.1.2",
    "0.1.0\n",
    " 0.1.0",
]


@pytest.mark.parametrize("bad", INVALID_VERSIONS)
def test_set_version_refuses_invalid_versions_without_touching_files(
    tmp_path: Path, bad: str
) -> None:
    mod = load_script()
    before = copy_version_tree(tmp_path)
    called = False

    def spy_lock(_root: Path) -> None:
        nonlocal called
        called = True

    with pytest.raises(ValueError):
        mod.set_version(bad, root=tmp_path, refresh_lock=spy_lock)
    assert not called
    for rel, raw in before.items():
        assert (tmp_path / rel).read_bytes() == raw, rel


def _bump_str(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert old in text, (path, old)
    path.write_text(text.replace(old, new, 1), encoding="utf-8")


def _bump_json(path: Path, key: str, value: str, subkey: str | None = None) -> None:
    doc = json.loads(path.read_text(encoding="utf-8"))
    if subkey is None:
        doc[key] = value
    else:
        doc[key][subkey] = value
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


MUTATIONS = [
    "Cargo.toml workspace invalid",
    *(f"Cargo.toml pin {crate}" for crate in PUBLISHED_CRATES),
    "Cargo.toml non-exact pin",
    "Cargo.toml malformed",
    "Cargo.lock wasiverse",
    "Cargo.lock embedder-check",
    "Cargo.lock missing member",
    "Cargo.lock duplicate member",
    "node root version",
    "node root extra optional",
    "node root missing optional",
    *(f"node optional {p}" for p in PLATFORMS),
    *(f"node platform {p}" for p in PLATFORMS),
    "node platform extra dir",
    "node platform missing dir",
    "python pyproject.toml",
    "python __init__.py",
    "README.md tag",
    "README.md malformed tag suffix",
    "docs/install.md download tag",
    "docs/install.md verify tag",
    "docs/install.md malformed tag suffix",
    "docs/install.md non-digit tag",
    "docs/install.md archive version",
    "docs/install.md rehearsal archive mismatch",
    "docs/install.md shell version mismatch",
]


@pytest.mark.parametrize("case", MUTATIONS)
def test_version_faults_catches_every_file_disagreement(tmp_path: Path, case: str) -> None:
    mod = load_script()
    copy_version_tree(tmp_path)
    assert mod.version_faults(tmp_path) == []

    cargo = tomllib.loads((tmp_path / "Cargo.toml").read_text(encoding="utf-8"))
    ver = str(cargo["workspace"]["package"]["version"])
    py_ver = mod.python_version(ver)
    other = "9.9.9"

    if case == "Cargo.toml workspace invalid":
        _bump_str(tmp_path / "Cargo.toml", f'version = "{ver}"', 'version = "0.1.0rc1"')
        expected_file = "Cargo.toml"
    elif case.startswith("Cargo.toml pin "):
        crate = case.removeprefix("Cargo.toml pin ")
        _bump_str(
            tmp_path / "Cargo.toml",
            f'{crate} = {{ version = "={ver}"',
            f'{crate} = {{ version = "={other}"',
        )
        expected_file = "Cargo.toml"
    elif case == "Cargo.toml non-exact pin":
        _bump_str(
            tmp_path / "Cargo.toml",
            f'wasiverse-core = {{ version = "={ver}"',
            f'wasiverse-core = {{ version = "{ver}"',
        )
        expected_file = "Cargo.toml"
    elif case == "Cargo.toml malformed":
        (tmp_path / "Cargo.toml").write_text("[workspace.package\n", encoding="utf-8")
        expected_file = "Cargo.toml"
    elif case == "Cargo.lock wasiverse":
        _bump_str(
            tmp_path / "Cargo.lock",
            f'name = "wasiverse"\nversion = "{ver}"',
            f'name = "wasiverse"\nversion = "{other}"',
        )
        expected_file = "Cargo.lock"
    elif case == "Cargo.lock embedder-check":
        _bump_str(
            tmp_path / "Cargo.lock",
            f'name = "embedder-check"\nversion = "{ver}"',
            f'name = "embedder-check"\nversion = "{other}"',
        )
        expected_file = "Cargo.lock"
    elif case == "Cargo.lock missing member":
        _bump_str(
            tmp_path / "Cargo.lock",
            'name = "embedder-check"',
            'name = "embedder-check-removed"',
        )
        expected_file = "Cargo.lock"
    elif case == "Cargo.lock duplicate member":
        lock_path = tmp_path / "Cargo.lock"
        lock_path.write_text(
            lock_path.read_text(encoding="utf-8").replace(
                '[[package]]\nname = "embedder-check"',
                f'[[package]]\nname = "embedder-check"\nversion = "{other}"\n\n'
                '[[package]]\nname = "embedder-check"',
                1,
            ),
            encoding="utf-8",
        )
        expected_file = "Cargo.lock"
    elif case == "node root version":
        _bump_json(tmp_path / "crates/wasiverse-node/package.json", "version", other)
        expected_file = "crates/wasiverse-node/package.json"
    elif case == "node root extra optional":
        _bump_json(
            tmp_path / "crates/wasiverse-node/package.json",
            "optionalDependencies",
            ver,
            subkey="@wasiverse/native-freebsd-x86_64",
        )
        expected_file = "crates/wasiverse-node/package.json"
    elif case == "node root missing optional":
        path = tmp_path / "crates/wasiverse-node/package.json"
        doc = json.loads(path.read_text(encoding="utf-8"))
        del doc["optionalDependencies"]["@wasiverse/native-linux-x86_64"]
        path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
        expected_file = "crates/wasiverse-node/package.json"
    elif case.startswith("node optional "):
        plat = case.removeprefix("node optional ")
        _bump_json(
            tmp_path / "crates/wasiverse-node/package.json",
            "optionalDependencies",
            other,
            subkey=f"@wasiverse/native-{plat}",
        )
        expected_file = "crates/wasiverse-node/package.json"
    elif case.startswith("node platform "):
        plat = case.removeprefix("node platform ")
        if plat == "extra dir":
            extra = tmp_path / "crates/wasiverse-node/npm/freebsd-x86_64/package.json"
            extra.parent.mkdir(parents=True, exist_ok=True)
            extra.write_text(json.dumps({"version": ver}, indent=2) + "\n", encoding="utf-8")
            expected_file = "crates/wasiverse-node/npm"
        elif plat == "missing dir":
            (tmp_path / "crates/wasiverse-node/npm/linux-x86_64/package.json").unlink()
            expected_file = "crates/wasiverse-node/npm"
        else:
            rel = f"crates/wasiverse-node/npm/{plat}/package.json"
            _bump_json(tmp_path / rel, "version", other)
            expected_file = rel
    elif case == "python pyproject.toml":
        _bump_str(
            tmp_path / "python/pyproject.toml", f'version = "{py_ver}"', f'version = "{other}"'
        )
        expected_file = "python/pyproject.toml"
    elif case == "python __init__.py":
        _bump_str(
            tmp_path / "python/wasiverse/__init__.py",
            f'__version__ = "{py_ver}"',
            f'__version__ = "{other}"',
        )
        expected_file = "python/wasiverse/__init__.py"
    elif case == "README.md tag":
        _bump_str(tmp_path / "README.md", f"wasiverse-v{ver}", f"wasiverse-v{other}")
        expected_file = "README.md"
    elif case == "README.md malformed tag suffix":
        _bump_str(tmp_path / "README.md", f"wasiverse-v{ver}", f"wasiverse-v{ver}_rc1")
        expected_file = "README.md"
    elif case == "docs/install.md download tag":
        _bump_str(
            tmp_path / "docs/install.md",
            f"wasiverse-v{ver}/install.sh",
            f"wasiverse-v{other}/install.sh",
        )
        expected_file = "docs/install.md"
    elif case == "docs/install.md verify tag":
        _bump_str(
            tmp_path / "docs/install.md",
            f"refs/tags/wasiverse-v{ver}",
            f"refs/tags/wasiverse-v{other}",
        )
        expected_file = "docs/install.md"
    elif case == "docs/install.md malformed tag suffix":
        _bump_str(
            tmp_path / "docs/install.md",
            f"wasiverse-v{ver}/install.sh",
            f"wasiverse-v{ver}_rc1/install.sh",
        )
        expected_file = "docs/install.md"
    elif case == "docs/install.md non-digit tag":
        install_path = tmp_path / "docs/install.md"
        install_path.write_text(
            install_path.read_text(encoding="utf-8") + "\nwasiverse-vbad\n", encoding="utf-8"
        )
        expected_file = "docs/install.md"
    elif case == "docs/install.md archive version":
        _bump_str(
            tmp_path / "docs/install.md",
            f"archive=wasiverse-{ver}-x86_64-unknown-linux-gnu.tar.gz",
            f"archive=wasiverse-{other}-x86_64-unknown-linux-gnu.tar.gz",
        )
        expected_file = "docs/install.md"
    elif case == "docs/install.md rehearsal archive mismatch":
        mod.set_version("0.1.0-rc.1", root=tmp_path, refresh_lock=fake_refresh_lock)
        assert mod.version_faults(tmp_path) == []
        _bump_str(
            tmp_path / "docs/install.md",
            "archive=wasiverse-0.1.0-rc.1-x86_64-unknown-linux-gnu.tar.gz",
            "archive=wasiverse-0.1.0-rc.2-x86_64-unknown-linux-gnu.tar.gz",
        )
        expected_file = "docs/install.md"
    elif case == "docs/install.md shell version mismatch":
        install_path = tmp_path / "docs/install.md"
        install_path.write_text(
            install_path.read_text(encoding="utf-8") + '\nversion="0.1.0_rc1"\n', encoding="utf-8"
        )
        expected_file = "docs/install.md"
    else:
        raise AssertionError(f"unhandled case: {case}")

    faults = mod.version_faults(tmp_path)
    assert faults, f"expected a fault for {case}"
    assert any(expected_file in f for f in faults), (case, expected_file, faults)


def test_set_version_refuses_malformed_tags_and_handles_array_of_tables(tmp_path: Path) -> None:
    mod = load_script()
    copy_version_tree(tmp_path)

    # A malformed tag in docs/install.md must raise VersionError instead of partial rewriting.
    bad_install = tmp_path / "bad_install"
    copy_version_tree(bad_install)
    ver = str(
        tomllib.loads((bad_install / "Cargo.toml").read_text(encoding="utf-8"))["workspace"][
            "package"
        ]["version"]
    )
    _bump_str(
        bad_install / "docs/install.md",
        f"wasiverse-v{ver}/install.sh",
        f"wasiverse-v{ver}_rc1/install.sh",
    )
    before_bytes = (bad_install / "docs/install.md").read_bytes()
    with pytest.raises(mod.VersionError):
        mod.set_version("0.1.0-rc.1", root=bad_install, refresh_lock=fake_refresh_lock)
    assert (bad_install / "docs/install.md").read_bytes() == before_bytes

    # A TOML array-of-tables header after [workspace.package] ends that section cleanly.
    array_root = tmp_path / "array_tables"
    copy_version_tree(array_root)
    cargo_path = array_root / "Cargo.toml"
    cargo_text = cargo_path.read_text(encoding="utf-8").replace(
        "[workspace.dependencies]",
        '[[workspace.metadata.items]]\nversion = "99.0.0"\n\n[workspace.dependencies]',
        1,
    )
    cargo_path.write_text(cargo_text, encoding="utf-8")
    mod.set_version("0.2.0-rc.1", root=array_root, refresh_lock=fake_refresh_lock)
    updated_cargo = cargo_path.read_text(encoding="utf-8")
    assert 'version = "99.0.0"' in updated_cargo
    assert mod.version_faults(array_root) == []

    # A stale Cargo.lock left behind by refresh_lock is refused by set_version.
    stale_root = tmp_path / "stale_lock"
    copy_version_tree(stale_root)
    with pytest.raises(mod.VersionError, match="Cargo.lock"):
        mod.set_version("0.2.0", root=stale_root, refresh_lock=lambda _root: None)


def test_set_version_round_trips_is_idempotent_and_preserves_catalogs(tmp_path: Path) -> None:
    mod = load_script()
    before = copy_version_tree(tmp_path)
    original = str(
        tomllib.loads((tmp_path / "Cargo.toml").read_text(encoding="utf-8"))["workspace"][
            "package"
        ]["version"]
    )
    target = "0.1.0-rc.2" if original == "0.1.0-rc.1" else "0.1.0-rc.1"
    target_py = mod.python_version(target)

    changed = mod.set_version(target, root=tmp_path, refresh_lock=fake_refresh_lock)
    assert len(changed) == 13
    assert mod.version_faults(tmp_path) == []

    # Check each spelling explicitly.
    cargo = tomllib.loads((tmp_path / "Cargo.toml").read_text(encoding="utf-8"))
    assert cargo["workspace"]["package"]["version"] == target
    for crate in PUBLISHED_CRATES:
        assert cargo["workspace"]["dependencies"][crate]["version"] == f"={target}"

    py_toml = tomllib.loads((tmp_path / "python/pyproject.toml").read_text(encoding="utf-8"))
    assert py_toml["project"]["version"] == target_py
    assert f'__version__ = "{target_py}"' in (tmp_path / "python/wasiverse/__init__.py").read_text(
        encoding="utf-8"
    )

    node_root = json.loads((tmp_path / "crates/wasiverse-node/package.json").read_text("utf-8"))
    assert node_root["version"] == target
    assert set(node_root["optionalDependencies"].values()) == {target}
    for plat in PLATFORMS:
        pkg = json.loads(
            (tmp_path / f"crates/wasiverse-node/npm/{plat}/package.json").read_text("utf-8")
        )
        assert pkg["version"] == target

    readme = (tmp_path / "README.md").read_text(encoding="utf-8")
    assert f"releases/download/wasiverse-v{target}/install.sh" in readme
    assert "| `js` | JavaScript and TypeScript on QuickJS-ng | 0.1.0 |" in readme
    assert "| `utils` | 16 POSIX text and file utilities in one program | 0.1.0 |" in readme

    install = (tmp_path / "docs/install.md").read_text(encoding="utf-8")
    assert f"archive=wasiverse-{target}-x86_64-unknown-linux-gnu.tar.gz" in install
    assert f"wasiverse-v{original}/" not in install
    assert f"refs/tags/wasiverse-v{original} " not in install

    # Catalogs must not change.
    for rel in CATALOGS:
        assert (tmp_path / rel).read_bytes() == before[rel], rel

    # Running a second time with the same version changes nothing.
    after_first = {rel: (tmp_path / rel).read_bytes() for rel in before}
    second_changed = mod.set_version(target, root=tmp_path, refresh_lock=fake_refresh_lock)
    assert second_changed == []
    for rel, raw in after_first.items():
        assert (tmp_path / rel).read_bytes() == raw, rel

    # Setting back to the original version restores every file byte for byte.
    mod.set_version(original, root=tmp_path, refresh_lock=fake_refresh_lock)
    assert mod.version_faults(tmp_path) == []
    for rel, raw in before.items():
        assert (tmp_path / rel).read_bytes() == raw, rel


def _build_minimal_offline_workspace(root: Path) -> None:
    """A tiny self-contained workspace with the five published crates and zero external crates,
    so real `cargo update --workspace --offline` runs in milliseconds."""
    copy_version_tree(root)
    # Replace Cargo.toml with a minimal offline workspace of the five published crates.
    members = ", ".join(f'"crates/{c}"' for c in PUBLISHED_CRATES)
    deps = "\n".join(
        f'{c} = {{ version = "=0.1.0", path = "crates/{c}" }}' for c in PUBLISHED_CRATES
    )
    (root / "Cargo.toml").write_text(
        f'[workspace]\nresolver = "3"\nmembers = [{members}]\n\n'
        f'[workspace.package]\nversion = "0.1.0"\nedition = "2024"\n\n'
        f"[workspace.dependencies]\n{deps}\n",
        encoding="utf-8",
    )
    for crate in PUBLISHED_CRATES:
        crate_dir = root / "crates" / crate
        (crate_dir / "src").mkdir(parents=True, exist_ok=True)
        extra = "wasiverse-catalog = { workspace = true }\n" if crate == "wasiverse" else ""
        (crate_dir / "Cargo.toml").write_text(
            f'[package]\nname = "{crate}"\nversion.workspace = true\n'
            f"edition.workspace = true\n\n[dependencies]\n{extra}",
            encoding="utf-8",
        )
        (crate_dir / "src" / "lib.rs").write_text("", encoding="utf-8")
    (root / "Cargo.lock").unlink()
    subprocess.run(
        ["cargo", "generate-lockfile", "--offline"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )


def test_cli_isolated_runs_cargo_update_and_is_idempotent(tmp_path: Path) -> None:
    _build_minimal_offline_workspace(tmp_path)
    initial_lock = (tmp_path / "Cargo.lock").read_bytes()

    # Invalid version fails without touching files.
    bad = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--root", str(tmp_path), "0.1.0rc1"],
        capture_output=True,
        text=True,
    )
    assert bad.returncode != 0
    assert "0.1.0rc1" in bad.stderr
    assert (tmp_path / "Cargo.lock").read_bytes() == initial_lock

    # Rehearsal bump updates files and Cargo.lock via cargo update --workspace --offline.
    first = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--root", str(tmp_path), "0.1.0-rc.1"],
        capture_output=True,
        text=True,
    )
    assert first.returncode == 0, first.stderr
    mod = load_script()
    assert mod.version_faults(tmp_path) == []
    check_ok = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--root", str(tmp_path), "--check"],
        capture_output=True,
        text=True,
    )
    assert check_ok.returncode == 0, check_ok.stderr
    lock_rc = (tmp_path / "Cargo.lock").read_bytes()
    assert b'version = "0.1.0-rc.1"' in lock_rc
    assert b'version = "0.1.0"' not in lock_rc

    # Second run changes nothing.
    second = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--root", str(tmp_path), "0.1.0-rc.1"],
        capture_output=True,
        text=True,
    )
    assert second.returncode == 0, second.stderr
    assert second.stdout == ""
    assert (tmp_path / "Cargo.lock").read_bytes() == lock_rc

    # Setting back to 0.1.0 restores Cargo.lock identically.
    back = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--root", str(tmp_path), "0.1.0"],
        capture_output=True,
        text=True,
    )
    assert back.returncode == 0, back.stderr
    assert mod.version_faults(tmp_path) == []
    assert (tmp_path / "Cargo.lock").read_bytes() == initial_lock

    # --check fails when a file disagrees.
    _bump_str(tmp_path / "README.md", "wasiverse-v0.1.0", "wasiverse-v9.9.9")
    check_bad = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--root", str(tmp_path), "--check"],
        capture_output=True,
        text=True,
    )
    assert check_bad.returncode == 1
    assert "README.md" in check_bad.stderr
