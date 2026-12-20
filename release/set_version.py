"""Set the release or rehearsal version in every file that holds it, and refresh Cargo.lock.

    python3 -I release/set_version.py <version>
    python3 -I release/set_version.py --check

Accepted versions are `MAJOR.MINOR.PATCH` for a release (such as `0.1.0`) and
`MAJOR.MINOR.PATCH-<stage>.<n>` for a rehearsal where `<stage>` is `a`, `b`, or `rc`
(such as `0.1.0-rc.1`). Each number has no leading zero.

Python packages carry the PEP 440 spelling (`0.1.0rc1`). Cargo, npm, and release tags carry the
SemVer spelling (`0.1.0-rc.1` and `wasiverse-v0.1.0-rc.1`). After updating the files, the script
runs `cargo update --workspace --offline` to keep `Cargo.lock` in step. The committed catalogs in
`manifests/artifacts.toml` and `crates/wasiverse-catalog/artifacts.toml` keep their own
`release_tag` and are never modified. Standard library only.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from types import ModuleType

HERE = Path(__file__).resolve().parent
REPO = HERE.parent


def _load_sibling(name: str) -> ModuleType:
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


_PLATFORMS = _load_sibling("platforms")
_CRATES = _load_sibling("crates_release")

PLATFORMS: tuple[str, ...] = tuple(_PLATFORMS.NAMES)
TARGETS: tuple[str, ...] = tuple(_PLATFORMS.TARGETS)
PUBLISHED_CRATES: tuple[str, ...] = tuple(_CRATES.ORDER)

VERSION_RE = re.compile(
    r"\A(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-(a|b|rc)\.(0|[1-9][0-9]*))?\Z"
)
# Matches both [table] and [[array.of.tables]] headers so an array-of-tables ends the table above.
SECTION_RE = re.compile(r"^\s*(\[{1,2}[^\]]+\]{1,2})\s*(?:#.*)?$")
VERSION_LINE_RE = re.compile(r'^(\s*version\s*=\s*)"([^"]+)"(.*)$')
DEP_NAME_RE = re.compile(r"^\s*([A-Za-z0-9_-]+)\s*=\s*\{")
DEP_PIN_RE = re.compile(r'(\bversion\s*=\s*)"=([^"]+)"')
PY_INIT_RE = re.compile(r'^(__version__ = )"([^"]+)"$')
TAG_TOKEN_RE = re.compile(r"wasiverse-v([^\s/\"'`)]*)")
SHELL_VERSION_RE = re.compile(r"^(\s*version=)(\S*)$", re.M)
ARCHIVE_RE = re.compile(
    r"\bwasiverse-([0-9][0-9A-Za-z.+-]*)-("
    + "|".join(re.escape(t) for t in TARGETS)
    + r")(?=\.(?:tar\.gz|zip)\b)"
)

INSTALL_URL_PREFIX = "https://github.com/ClayGendron/wasiverse/releases/download/"


class VersionError(Exception):
    """A file does not hold its version where expected, or refreshing Cargo.lock failed."""


def python_version(version: str) -> str:
    """Validate `version` as a release or rehearsal version and return its PEP 440 spelling."""
    match = VERSION_RE.fullmatch(version)
    if match is None:
        raise ValueError(
            f"{version!r} is not a valid release or rehearsal version "
            "(expected MAJOR.MINOR.PATCH or MAJOR.MINOR.PATCH-(a|b|rc).N)"
        )
    major, minor, patch, stage, num = match.groups()
    if stage is None:
        return f"{major}.{minor}.{patch}"
    return f"{major}.{minor}.{patch}{stage}{num}"


def _update_cargo_toml(text: str, version: str) -> str:
    lines = text.splitlines(keepends=True)
    section = ""
    workspace_hits = 0
    pinned_crates: list[str] = []
    out: list[str] = []

    for line in lines:
        header = SECTION_RE.match(line)
        if header:
            section = header.group(1).strip()
            out.append(line)
            continue

        if section == "[workspace.package]":
            stripped = line.rstrip("\r\n")
            newline = line[len(stripped) :]
            m = VERSION_LINE_RE.match(stripped)
            if m:
                workspace_hits += 1
                out.append(f'{m.group(1)}"{version}"{m.group(3)}{newline}')
                continue

        if section == "[workspace.dependencies]":
            dep_match = DEP_NAME_RE.match(line)
            if dep_match and dep_match.group(1) in PUBLISHED_CRATES:
                crate = dep_match.group(1)
                replaced, count = DEP_PIN_RE.subn(
                    lambda m: f'{m.group(1)}"={version}"', line, count=1
                )
                if count != 1:
                    raise VersionError(
                        f"Cargo.toml: {crate} is missing an exact '=...' version pin"
                    )
                pinned_crates.append(crate)
                out.append(replaced)
                continue

        out.append(line)

    if workspace_hits != 1:
        raise VersionError(
            f"Cargo.toml: expected 1 [workspace.package] version line, found {workspace_hits}"
        )
    missing = sorted(set(PUBLISHED_CRATES) - set(pinned_crates))
    duplicates = sorted({c for c in pinned_crates if pinned_crates.count(c) > 1})
    if missing or duplicates:
        raise VersionError(
            f"Cargo.toml: expected 1 exact pin for each of {len(PUBLISHED_CRATES)} published "
            f"crates (missing: {missing}, duplicates: {duplicates})"
        )

    updated = "".join(out)
    parsed = tomllib.loads(updated)
    if parsed["workspace"]["package"]["version"] != version:
        raise VersionError("Cargo.toml: parsed [workspace.package].version does not match")
    for crate in PUBLISHED_CRATES:
        if parsed["workspace"]["dependencies"][crate]["version"] != f"={version}":
            raise VersionError(f"Cargo.toml: parsed pin for {crate} does not match ={version}")
    return updated


def _update_node_root(text: str, version: str) -> str:
    doc = json.loads(text)
    if not isinstance(doc, dict) or "version" not in doc:
        raise VersionError(
            "crates/wasiverse-node/package.json: expected a JSON object with a version field"
        )
    opt = doc.get("optionalDependencies")
    expected_keys = {f"@wasiverse/native-{plat}" for plat in PLATFORMS}
    if not isinstance(opt, dict) or set(opt) != expected_keys:
        raise VersionError(
            "crates/wasiverse-node/package.json: optionalDependencies do not match the "
            f"{len(PLATFORMS)} platforms"
        )
    doc["version"] = version
    doc["optionalDependencies"] = {k: version for k in opt}
    return json.dumps(doc, indent=2) + "\n"


def _update_node_platform(text: str, version: str, rel: str) -> str:
    doc = json.loads(text)
    if not isinstance(doc, dict) or "version" not in doc:
        raise VersionError(f"{rel}: expected a JSON object with a version field")
    doc["version"] = version
    return json.dumps(doc, indent=2) + "\n"


def _update_pyproject(text: str, py_ver: str) -> str:
    lines = text.splitlines(keepends=True)
    section = ""
    hits = 0
    out: list[str] = []

    for line in lines:
        header = SECTION_RE.match(line)
        if header:
            section = header.group(1).strip()
            out.append(line)
            continue
        if section == "[project]":
            stripped = line.rstrip("\r\n")
            newline = line[len(stripped) :]
            m = VERSION_LINE_RE.match(stripped)
            if m:
                hits += 1
                out.append(f'{m.group(1)}"{py_ver}"{m.group(3)}{newline}')
                continue
        out.append(line)

    if hits != 1:
        raise VersionError(
            f"python/pyproject.toml: expected 1 [project] version line, found {hits}"
        )
    updated = "".join(out)
    parsed = tomllib.loads(updated)
    if parsed["project"]["version"] != py_ver:
        raise VersionError("python/pyproject.toml: parsed [project].version does not match")
    return updated


def _update_python_init(text: str, py_ver: str) -> str:
    lines = text.splitlines(keepends=True)
    hits = 0
    out: list[str] = []
    for line in lines:
        stripped = line.rstrip("\r\n")
        newline = line[len(stripped) :]
        m = PY_INIT_RE.match(stripped)
        if m:
            hits += 1
            out.append(f'{m.group(1)}"{py_ver}"{newline}')
        else:
            out.append(line)
    if hits != 1:
        raise VersionError(
            f"python/wasiverse/__init__.py: expected 1 __version__ line, found {hits}"
        )
    return "".join(out)


def _replace_tags(text: str, version: str, rel: str) -> str:
    def _sub(match: re.Match[str]) -> str:
        found = match.group(1)
        if VERSION_RE.fullmatch(found) is None:
            raise VersionError(f"{rel}: malformed tag {match.group(0)!r}")
        return f"wasiverse-v{version}"

    updated, count = TAG_TOKEN_RE.subn(_sub, text)
    if count < 1:
        raise VersionError(f"{rel}: found no wasiverse-v<version> tag")
    return updated


def _update_readme(text: str, version: str) -> str:
    updated = _replace_tags(text, version, "README.md")
    expected_line = f"{INSTALL_URL_PREFIX}wasiverse-v{version}/install.sh"
    if expected_line not in updated:
        raise VersionError(f"README.md: missing install line {expected_line}")
    return updated


def _update_install_doc(text: str, version: str) -> str:
    updated = _replace_tags(text, version, "docs/install.md")
    updated, archive_count = ARCHIVE_RE.subn(lambda m: f"wasiverse-{version}-{m.group(2)}", updated)
    if archive_count < 1:
        raise VersionError("docs/install.md: found no release archive filename")

    def _sub_shell(match: re.Match[str]) -> str:
        found = match.group(2)
        if VERSION_RE.fullmatch(found) is None:
            raise VersionError(f"docs/install.md: malformed version assignment {match.group(0)!r}")
        return f"{match.group(1)}{version}"

    updated = SHELL_VERSION_RE.sub(_sub_shell, updated)
    return updated


def refresh_cargo_lock(root: Path) -> None:
    """Refresh workspace member versions in Cargo.lock offline."""
    done = subprocess.run(
        ["cargo", "update", "--workspace", "--offline"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        detail = done.stderr.strip() or done.stdout.strip()
        raise VersionError(f"cargo update --workspace --offline failed: {detail}")


def set_version(
    version: str,
    *,
    root: Path = REPO,
    refresh_lock: Callable[[Path], None] = refresh_cargo_lock,
) -> list[str]:
    """Set `version` in every version-bearing file under `root` and refresh Cargo.lock.

    Returns the relative paths of files whose bytes changed. Validates every file before writing
    any of them, so a bad version or unexpected file layout leaves the tree untouched.
    """
    py_ver = python_version(version)

    node_npm_dir = root / "crates" / "wasiverse-node" / "npm"
    found_platforms = sorted(p.parent.name for p in node_npm_dir.glob("*/package.json"))
    if found_platforms != sorted(PLATFORMS):
        raise VersionError(
            f"crates/wasiverse-node/npm: expected platforms {sorted(PLATFORMS)}, "
            f"found {found_platforms}"
        )

    plan: dict[str, str] = {}

    def stage(rel: str, transform: Callable[[str], str]) -> None:
        path = root / rel
        if not path.is_file():
            raise VersionError(f"{rel}: file is missing")
        plan[rel] = transform(path.read_bytes().decode("utf-8"))

    stage("Cargo.toml", lambda text: _update_cargo_toml(text, version))
    stage("crates/wasiverse-node/package.json", lambda text: _update_node_root(text, version))
    for plat in PLATFORMS:
        rel = f"crates/wasiverse-node/npm/{plat}/package.json"
        stage(rel, lambda text, r=rel: _update_node_platform(text, version, r))
    stage("python/pyproject.toml", lambda text: _update_pyproject(text, py_ver))
    stage("python/wasiverse/__init__.py", lambda text: _update_python_init(text, py_ver))
    stage("README.md", lambda text: _update_readme(text, version))
    stage("docs/install.md", lambda text: _update_install_doc(text, version))

    changed: list[str] = []
    for rel, new_text in plan.items():
        path = root / rel
        new_bytes = new_text.encode("utf-8")
        if path.read_bytes() != new_bytes:
            path.write_bytes(new_bytes)
            changed.append(rel)

    lock_path = root / "Cargo.lock"
    lock_before = lock_path.read_bytes() if lock_path.is_file() else None
    refresh_lock(root)
    lock_after = lock_path.read_bytes() if lock_path.is_file() else None
    if lock_after != lock_before:
        changed.append("Cargo.lock")

    remaining = version_faults(root)
    if remaining:
        raise VersionError("; ".join(remaining))

    return changed


def _load_toml(path: Path, rel: str, faults: list[str]) -> dict[str, object] | None:
    if not path.is_file():
        faults.append(f"{rel} is missing")
        return None
    try:
        doc = tomllib.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as err:
        faults.append(f"{rel}: cannot parse TOML ({err})")
        return None
    return doc


def _load_json(path: Path, rel: str, faults: list[str]) -> dict[str, object] | None:
    if not path.is_file():
        faults.append(f"{rel} is missing")
        return None
    try:
        doc = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as err:
        faults.append(f"{rel}: cannot parse JSON ({err})")
        return None
    if not isinstance(doc, dict):
        faults.append(f"{rel}: expected a JSON object")
        return None
    return doc


def _workspace_member_names(root: Path, cargo: dict[str, object], faults: list[str]) -> list[str]:
    workspace = cargo.get("workspace")
    if not isinstance(workspace, dict) or not isinstance(workspace.get("members"), list):
        faults.append("Cargo.toml: missing [workspace].members list")
        return []
    names: list[str] = []
    for member in workspace["members"]:
        pattern = str(member)
        matches = (
            sorted(root.glob(pattern)) if any(c in pattern for c in "*?[") else [root / pattern]
        )
        manifests = [m / "Cargo.toml" for m in matches if (m / "Cargo.toml").is_file()]
        if not manifests:
            faults.append(f"Cargo.toml: workspace member {pattern!r} has no Cargo.toml")
            continue
        for manifest in manifests:
            rel = manifest.relative_to(root).as_posix()
            doc = _load_toml(manifest, rel, faults)
            if doc is None:
                continue
            pkg = doc.get("package")
            if isinstance(pkg, dict) and isinstance(pkg.get("name"), str):
                names.append(pkg["name"])
            else:
                faults.append(f"{rel}: missing [package].name")
    if not names:
        faults.append("Cargo.toml: resolved no workspace members")
    return names


def version_faults(root: Path = REPO) -> list[str]:
    """Return a list of every version disagreement across the release's files under `root`."""
    faults: list[str] = []

    cargo = _load_toml(root / "Cargo.toml", "Cargo.toml", faults)
    if cargo is None:
        return faults
    workspace = cargo.get("workspace")
    ws_pkg = workspace.get("package") if isinstance(workspace, dict) else None
    raw_version = ws_pkg.get("version") if isinstance(ws_pkg, dict) else None
    if not isinstance(raw_version, str):
        faults.append("Cargo.toml: missing [workspace.package].version")
        return faults
    version = raw_version
    try:
        py_ver = python_version(version)
    except ValueError as err:
        faults.append(f"Cargo.toml: {err}")
        return faults

    deps = workspace.get("dependencies") if isinstance(workspace, dict) else None
    if not isinstance(deps, dict):
        faults.append("Cargo.toml: missing [workspace.dependencies]")
        deps = {}
    for crate in PUBLISHED_CRATES:
        entry = deps.get(crate)
        got = entry.get("version") if isinstance(entry, dict) else entry
        want = f"={version}"
        if got != want:
            faults.append(f"Cargo.toml: {crate} pin is {got!r}, expected {want!r}")

    lock = _load_toml(root / "Cargo.lock", "Cargo.lock", faults)
    if lock is not None:
        packages = lock.get("package")
        if not isinstance(packages, list):
            faults.append("Cargo.lock: missing [[package]] list")
        else:
            workspace_pkgs: dict[str, list[str]] = {}
            for pkg in packages:
                if isinstance(pkg, dict) and "source" not in pkg:
                    pkg_name = pkg.get("name")
                    pkg_ver = pkg.get("version")
                    if isinstance(pkg_name, str) and isinstance(pkg_ver, str):
                        workspace_pkgs.setdefault(pkg_name, []).append(pkg_ver)
            for name in _workspace_member_names(root, cargo, faults):
                versions = workspace_pkgs.get(name, [])
                if not versions:
                    faults.append(f"Cargo.lock: workspace member {name} is missing")
                elif versions != [version]:
                    faults.append(
                        f"Cargo.lock: {name} has versions {versions!r}, expected [{version!r}]"
                    )

    node_root_rel = "crates/wasiverse-node/package.json"
    node_root = _load_json(root / node_root_rel, node_root_rel, faults)
    if node_root is not None:
        if node_root.get("version") != version:
            faults.append(
                f"{node_root_rel}: version is {node_root.get('version')!r}, expected {version!r}"
            )
        opt = node_root.get("optionalDependencies")
        expected_opt = {f"@wasiverse/native-{plat}" for plat in PLATFORMS}
        if not isinstance(opt, dict):
            faults.append(f"{node_root_rel}: optionalDependencies is missing or not an object")
        else:
            if set(opt) != expected_opt:
                faults.append(
                    f"{node_root_rel}: optionalDependencies keys {sorted(opt)} do not match "
                    "platforms"
                )
            for pkg_name, pkg_ver in opt.items():
                if pkg_ver != version:
                    faults.append(
                        f"{node_root_rel}: optionalDependencies[{pkg_name!r}] is {pkg_ver!r}, "
                        f"expected {version!r}"
                    )

    node_npm_dir = root / "crates" / "wasiverse-node" / "npm"
    found_plats = sorted(p.parent.name for p in node_npm_dir.glob("*/package.json"))
    if found_plats != sorted(PLATFORMS):
        faults.append(
            f"crates/wasiverse-node/npm: platforms {found_plats} do not match {sorted(PLATFORMS)}"
        )
    for plat in PLATFORMS:
        rel = f"crates/wasiverse-node/npm/{plat}/package.json"
        pkg = _load_json(root / rel, rel, faults)
        if pkg is not None and pkg.get("version") != version:
            faults.append(f"{rel}: version is {pkg.get('version')!r}, expected {version!r}")

    py_toml_rel = "python/pyproject.toml"
    py_toml = _load_toml(root / py_toml_rel, py_toml_rel, faults)
    if py_toml is not None:
        project = py_toml.get("project")
        got_py = project.get("version") if isinstance(project, dict) else None
        if got_py != py_ver:
            faults.append(f"{py_toml_rel}: version is {got_py!r}, expected {py_ver!r}")

    py_init_rel = "python/wasiverse/__init__.py"
    py_init_path = root / py_init_rel
    if not py_init_path.is_file():
        faults.append(f"{py_init_rel} is missing")
    else:
        found_init = [
            m.group(2)
            for line in py_init_path.read_bytes().decode("utf-8").splitlines()
            if (m := PY_INIT_RE.match(line))
        ]
        if found_init != [py_ver]:
            faults.append(f"{py_init_rel}: __version__ is {found_init!r}, expected [{py_ver!r}]")

    readme_path = root / "README.md"
    if not readme_path.is_file():
        faults.append("README.md is missing")
    else:
        readme = readme_path.read_bytes().decode("utf-8")
        tags = set(TAG_TOKEN_RE.findall(readme))
        if tags != {version}:
            faults.append(f"README.md: tags {sorted(tags)} do not match [{version!r}]")
        install_url = f"{INSTALL_URL_PREFIX}wasiverse-v{version}/install.sh"
        if install_url not in readme:
            faults.append(f"README.md: missing install line {install_url}")

    install_path = root / "docs" / "install.md"
    if not install_path.is_file():
        faults.append("docs/install.md is missing")
    else:
        install = install_path.read_bytes().decode("utf-8")
        tags = set(TAG_TOKEN_RE.findall(install))
        if tags != {version}:
            faults.append(f"docs/install.md: tags {sorted(tags)} do not match [{version!r}]")
        archive_vers = {m.group(1) for m in ARCHIVE_RE.finditer(install)}
        if archive_vers != {version}:
            faults.append(
                f"docs/install.md: archive versions {sorted(archive_vers)} "
                f"do not match [{version!r}]"
            )
        shell_vers = {m.group(2) for m in SHELL_VERSION_RE.finditer(install)}
        if not shell_vers <= {version}:
            faults.append(
                f"docs/install.md: shell version assignments {sorted(shell_vers)} "
                f"disagree with {version!r}"
            )

    return faults


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "version",
        nargs="?",
        help="target release or rehearsal version (such as 0.1.0 or 0.1.0-rc.1)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="check that every file agrees with Cargo.toml without changing anything",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO,
        help="repository root to update or check (defaults to this repository)",
    )
    ns = parser.parse_args(argv)

    if ns.check:
        if ns.version is not None:
            print("set_version: --check takes no version argument", file=sys.stderr)
            return 2
        faults = version_faults(ns.root)
        if faults:
            for fault in faults:
                print(f"set_version: {fault}", file=sys.stderr)
            return 1
        return 0

    if ns.version is None:
        parser.error("the following arguments are required: version")

    try:
        changed = set_version(ns.version, root=ns.root)
    except (ValueError, VersionError, OSError) as err:
        print(f"set_version: {err}", file=sys.stderr)
        return 1

    for rel in changed:
        print(rel)
    return 0


if __name__ == "__main__":
    sys.exit(main())
