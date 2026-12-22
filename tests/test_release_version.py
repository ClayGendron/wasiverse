"""One command sets the release version in every file that holds it, and refuses to leave any file
that disagrees with the workspace version.

The version lives in Cargo.toml, Cargo.lock, the root and six platform npm package manifests,
python/pyproject.toml, python/wasiverse/__init__.py, README.md, and docs/install.md. Pre-releases
take a hyphen in Cargo, npm, and tags (`0.1.0-rc.1`), and PEP 440 spelling in Python (`0.1.0rc1`).
The committed catalogs keep their own `release_tag` and are never touched.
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


NODE_JSON = "crates/wasiverse-node/package.json"
# The file, what to find in it, and what to put there. `{v}` is the tree's version, `{py}` its
# Python spelling.
MUTATIONS = {
    "workspace version": ("Cargo.toml", 'version = "{v}"', 'version = "0.1.0rc1"'),
    "crate pin": ("Cargo.toml", 'wasiverse-core = {{ version = "={v}"',
                  'wasiverse-core = {{ version = "=9.9.9"'),
    "loose crate pin": ("Cargo.toml", 'wasiverse-core = {{ version = "={v}"',
                        'wasiverse-core = {{ version = "{v}"'),
    "broken manifest": ("Cargo.toml", "[workspace.package]", "[workspace.package"),
    "locked member": ("Cargo.lock", 'name = "wasiverse"\nversion = "{v}"',
                      'name = "wasiverse"\nversion = "9.9.9"'),
    "unpublished member in the lock": ("Cargo.lock", 'name = "embedder-check"\nversion = "{v}"',
                                       'name = "embedder-check"\nversion = "9.9.9"'),
    "member missing from the lock": ("Cargo.lock", 'name = "embedder-check"',
                                     'name = "embedder-check-removed"'),
    "member locked twice": ("Cargo.lock", '[[package]]\nname = "embedder-check"',
                            '[[package]]\nname = "embedder-check"\nversion = "9.9.9"\n\n'
                            '[[package]]\nname = "embedder-check"'),
    "npm root": (NODE_JSON, '"version": "{v}"', '"version": "9.9.9"'),
    "npm dependency": (NODE_JSON, '"@wasiverse/native-windows-aarch64": "{v}"',
                       '"@wasiverse/native-windows-aarch64": "9.9.9"'),
    "npm dependency too many": (NODE_JSON, '"@wasiverse/native-linux-x86_64"',
                                '"@wasiverse/native-freebsd-x86_64": "{v}",\n'
                                '    "@wasiverse/native-linux-x86_64"'),
    "npm dependency missing": (NODE_JSON, '"@wasiverse/native-linux-x86_64"', '"other"'),
    "npm platform": ("crates/wasiverse-node/npm/macos-aarch64/package.json",
                     '"version": "{v}"', '"version": "9.9.9"'),
    "pyproject": ("python/pyproject.toml", 'version = "{py}"', 'version = "9.9.9"'),
    "python module": ("python/wasiverse/__init__.py", '__version__ = "{py}"',
                      '__version__ = "9.9.9"'),
    "readme tag": ("README.md", "wasiverse-v{v}", "wasiverse-v9.9.9"),
    "readme malformed tag": ("README.md", "wasiverse-v{v}", "wasiverse-v{v}_rc1"),
    "install tag": ("docs/install.md", "refs/tags/wasiverse-v{v}", "refs/tags/wasiverse-v9.9.9"),
    "install word after the tag": ("docs/install.md", "refs/tags/wasiverse-v{v}",
                                   "wasiverse-vbad refs/tags/wasiverse-v{v}"),
    "install archive": ("docs/install.md", "archive=wasiverse-{v}-x86_64-unknown-linux-gnu",
                        "archive=wasiverse-9.9.9-x86_64-unknown-linux-gnu"),
    "install shell variable": ("docs/install.md", "archive=wasiverse-",
                               "version=0.1.0_rc1\narchive=wasiverse-"),
}  # fmt: skip


def tree_version(root: Path) -> str:
    cargo = tomllib.loads((root / "Cargo.toml").read_text(encoding="utf-8"))
    return str(cargo["workspace"]["package"]["version"])


@pytest.mark.parametrize("case", MUTATIONS)
def test_version_faults_catches_every_file_disagreement(tmp_path: Path, case: str) -> None:
    mod = load_script()
    copy_version_tree(tmp_path)
    assert mod.version_faults(tmp_path) == []
    ver = tree_version(tmp_path)
    rel, old, new = MUTATIONS[case]
    named = {"v": ver, "py": mod.python_version(ver)}
    _bump_str(tmp_path / rel, old.format(**named), new.format(**named))
    faults = mod.version_faults(tmp_path)
    assert any(rel in f for f in faults), faults


@pytest.mark.parametrize("change", ["added", "removed"])
def test_a_platform_package_too_many_or_too_few_is_a_fault(tmp_path: Path, change: str) -> None:
    mod = load_script()
    copy_version_tree(tmp_path)
    if change == "added":
        extra = tmp_path / "crates/wasiverse-node/npm/freebsd-x86_64/package.json"
        extra.parent.mkdir(parents=True)
        extra.write_text(json.dumps({"version": tree_version(tmp_path)}), encoding="utf-8")
    else:
        (tmp_path / "crates/wasiverse-node/npm/linux-x86_64/package.json").unlink()
    faults = mod.version_faults(tmp_path)
    assert any("crates/wasiverse-node/npm" in f for f in faults), faults


def test_set_version_refuses_malformed_tags_and_handles_array_of_tables(tmp_path: Path) -> None:
    mod = load_script()
    copy_version_tree(tmp_path)

    # A malformed tag in docs/install.md must raise VersionError instead of partial rewriting.
    bad_install = tmp_path / "bad_install"
    copy_version_tree(bad_install)
    ver = tree_version(bad_install)
    _bump_str(
        bad_install / "docs/install.md",
        f"wasiverse-v{ver}/install.sh",
        f"wasiverse-v{ver}_rc1/install.sh",
    )
    before_bytes = {p: p.read_bytes() for p in bad_install.rglob("*") if p.is_file()}
    with pytest.raises(mod.VersionError):
        mod.set_version("0.1.0-rc.1", root=bad_install, refresh_lock=fake_refresh_lock)
    assert {p: p.read_bytes() for p in before_bytes} == before_bytes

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
    original = tree_version(tmp_path)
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


def test_real_cargo_moves_the_lock_both_ways(tmp_path: Path) -> None:
    mod = load_script()
    _build_minimal_offline_workspace(tmp_path)
    initial_lock = (tmp_path / "Cargo.lock").read_bytes()

    changed = mod.set_version("0.1.0-rc.1", root=tmp_path)
    assert "Cargo.lock" in changed
    assert mod.version_faults(tmp_path) == []
    lock_rc = (tmp_path / "Cargo.lock").read_bytes()
    assert b'version = "0.1.0-rc.1"' in lock_rc
    assert b'version = "0.1.0"' not in lock_rc
    assert mod.set_version("0.1.0-rc.1", root=tmp_path) == []

    mod.set_version("0.1.0", root=tmp_path)
    assert mod.version_faults(tmp_path) == []
    assert (tmp_path / "Cargo.lock").read_bytes() == initial_lock


def test_the_command_line_refuses_a_bad_version() -> None:
    done = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "0.1.0rc1"], capture_output=True, text=True
    )
    assert done.returncode == 1
    assert "0.1.0rc1" in done.stderr
