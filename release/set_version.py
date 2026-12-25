"""Set the version in every file that holds it, and refresh Cargo.lock.

    python3 -I release/set_version.py <version>

A version is `MAJOR.MINOR.PATCH`, or `MAJOR.MINOR.PATCH-<stage>.<n>` for a pre-release where
`<stage>` is `a`, `b`, or `rc`, such as `0.1.0-rc.1`. No number has a leading zero. Python packages
carry the PEP 440 spelling (`0.1.0rc1`). Cargo, npm, and release tags carry `0.1.0-rc.1`.

Run it in the last change before the version is released, and no earlier. The install lines of the
README and the pages name the version, so until then they name one that a reader can install.

`PLACES` lists every spot a version is written. The script rewrites each of them, runs `cargo update
--workspace --offline` to keep `Cargo.lock` in step, and then reads each of them again. It writes
nothing when a file or a spot is missing, and it fails when any spot or any workspace package in
the lock still holds another version. The committed catalogs keep their own `release_tag` and are
never changed. Standard library only.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
from crates_release import ORDER as PUBLISHED_CRATES  # noqa: E402
from platforms import NAMES as PLATFORMS  # noqa: E402
from platforms import TARGETS  # noqa: E402

VERSION_RE = re.compile(
    r"\A(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-(a|b|rc)\.(0|[1-9][0-9]*))?\Z"
)
# The PEP 440 spelling of the same versions.
PY_VERSION_RE = re.compile(r"\A[0-9]+\.[0-9]+\.[0-9]+(?:(a|b|rc)[0-9]+)?\Z")


class Place(NamedTuple):
    """One spot a version is written: the pattern's one group is the version."""

    file: str
    pattern: str
    python: bool = False  # written in the PEP 440 spelling
    # How many times it must be found: exactly this, or, where 0, any number.
    exactly: int = 1
    at_least: int = 0


def _in_table(table: str) -> str:
    """The `version` of a TOML table: the lines up to the next table header."""
    return rf'^\[{table}\](?:\n(?!\[).*)*?\nversion\s*=\s*"([^"\n]*)"'


NODE = "crates/wasiverse-node"
# A tag as a page writes it, and everything stuck to it, so that a malformed one is seen.
TAG = r"wasiverse-v([^\s/\"'`)]*)"
ARCHIVE = (
    r"\bwasiverse-([0-9][0-9A-Za-z.+-]*)-(?:"
    + "|".join(re.escape(t) for t in TARGETS)
    + r")(?=\.(?:tar\.gz|zip)\b)"
)
NPM_VERSION = r'^  "version": "([^"\n]*)"'

PLACES: tuple[Place, ...] = (
    Place("Cargo.toml", _in_table(r"workspace\.package")),
    *(
        Place("Cargo.toml", rf'^{crate}\s*=\s*\{{[^}}\n]*\bversion\s*=\s*"=([^"\n]*)"')
        for crate in PUBLISHED_CRATES
    ),
    Place(f"{NODE}/package.json", NPM_VERSION),
    *(
        Place(f"{NODE}/package.json", rf'"@wasiverse/native-{name}": "([^"\n]*)"')
        for name in PLATFORMS
    ),
    *(Place(f"{NODE}/npm/{name}/package.json", NPM_VERSION) for name in PLATFORMS),
    Place("python/pyproject.toml", _in_table("project"), python=True),
    Place("python/wasiverse/__init__.py", r'^__version__ = "([^"\n]*)"', python=True),
    Place("README.md", TAG, exactly=0, at_least=1),
    Place(
        "README.md", r"/releases/download/wasiverse-v([^/\s]*)/install\.sh", exactly=0, at_least=1
    ),
    Place("docs/install.md", TAG, exactly=0, at_least=1),
    Place("docs/install.md", ARCHIVE, exactly=0, at_least=1),
    Place("docs/install.md", r"^\s*version=(\S*)$", exactly=0),
)


class VersionError(Exception):
    """A file does not hold its version where expected, or refreshing Cargo.lock failed."""


def python_version(version: str) -> str:
    """Validate `version` and return its PEP 440 spelling."""
    match = VERSION_RE.fullmatch(version)
    if match is None:
        raise ValueError(
            f"{version!r} is not a valid release or pre-release version "
            "(expected MAJOR.MINOR.PATCH or MAJOR.MINOR.PATCH-(a|b|rc).N)"
        )
    major, minor, patch, stage, num = match.groups()
    return f"{major}.{minor}.{patch}" + (f"{stage}{num}" if stage else "")


def _found(place: Place, text: str) -> list[re.Match[str]]:
    """The spot's matches, or VersionError when they are too few or too many."""
    found = list(re.finditer(place.pattern, text, re.M))
    if (place.exactly and len(found) != place.exactly) or len(found) < place.at_least:
        raise VersionError(f"{place.file}: found {len(found)} of {place.pattern}")
    return found


def _read(root: Path, rel: str) -> str:
    path = root / rel
    if not path.is_file():
        raise VersionError(f"{rel}: file is missing")
    return path.read_bytes().decode("utf-8")


def _platform_faults(root: Path) -> list[str]:
    """A platform package, or a root's dependency on one, that the release does not build."""
    found = sorted(p.parent.name for p in (root / NODE / "npm").glob("*/package.json"))
    faults = []
    if found != sorted(PLATFORMS):
        faults.append(f"{NODE}/npm: platforms {found} do not match {sorted(PLATFORMS)}")
    manifest = root / NODE / "package.json"
    if manifest.is_file():
        named = re.findall(r'"@wasiverse/native-([^"]+)":', manifest.read_text("utf-8"))
        if sorted(named) != sorted(PLATFORMS):
            faults.append(f"{NODE}/package.json: its platform packages are {sorted(named)}")
    return faults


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
    """Set `version` in every place under `root` and refresh Cargo.lock.

    Returns the relative paths of files whose bytes changed. Reads every place before writing any
    file, so a bad version or an unexpected layout leaves the tree untouched.
    """
    py_ver = python_version(version)
    if faults := _platform_faults(root):
        raise VersionError("; ".join(faults))
    texts: dict[str, str] = {}
    for place in PLACES:
        text = texts.get(place.file) or _read(root, place.file)
        for match in reversed(_found(place, text)):
            old = match.group(1)
            if not (VERSION_RE.fullmatch(old) or PY_VERSION_RE.fullmatch(old)):
                raise VersionError(f"{place.file}: {match.group(0)!r} holds no version")
            new = py_ver if place.python else version
            text = text[: match.start(1)] + new + text[match.end(1) :]
        texts[place.file] = text

    changed = []
    for rel, text in texts.items():
        if (root / rel).read_bytes() != text.encode("utf-8"):
            (root / rel).write_bytes(text.encode("utf-8"))
            changed.append(rel)
    lock = root / "Cargo.lock"
    before = lock.read_bytes() if lock.is_file() else None
    refresh_lock(root)
    if (lock.read_bytes() if lock.is_file() else None) != before:
        changed.append("Cargo.lock")

    if faults := version_faults(root):
        raise VersionError("; ".join(faults))
    return changed


def _lock_faults(root: Path, version: str) -> list[str]:
    """Each workspace member that Cargo.lock does not hold once, at `version`."""
    try:
        cargo = tomllib.loads(_read(root, "Cargo.toml"))
        locked: dict[str, list[str]] = {}
        for package in tomllib.loads(_read(root, "Cargo.lock"))["package"]:
            if "source" not in package:
                locked.setdefault(package["name"], []).append(package["version"])
        members = [
            tomllib.loads(_read(root, f"{member}/Cargo.toml"))["package"]["name"]
            for member in cargo["workspace"]["members"]
        ]
    except (VersionError, KeyError, tomllib.TOMLDecodeError) as err:
        return [f"Cargo.lock: cannot be checked ({err})"]
    return [
        f"Cargo.lock: {name} has versions {locked.get(name, [])}, expected [{version!r}]"
        for name in members
        if locked.get(name) != [version]
    ]


def version_faults(root: Path = REPO) -> list[str]:
    """Every place under `root` that disagrees with the workspace version in Cargo.toml."""
    try:
        version = _found(PLACES[0], _read(root, "Cargo.toml"))[0].group(1)
        py_ver = python_version(version)
    except (VersionError, ValueError) as err:
        return [f"Cargo.toml: {err}"]
    faults = _platform_faults(root) + _lock_faults(root, version)
    for place in PLACES:
        want = py_ver if place.python else version
        try:
            found = _found(place, _read(root, place.file))
        except VersionError as err:
            faults.append(str(err))
            continue
        faults += [
            f"{place.file}: {m.group(0)!r} is not version {want!r}"
            for m in found
            if m.group(1) != want
        ]
    return faults


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("version", help="such as 0.1.0 or 0.1.0-rc.1")
    ns = parser.parse_args(argv)
    try:
        changed = set_version(ns.version)
    except (ValueError, VersionError, OSError) as err:
        print(f"set_version: {err}", file=sys.stderr)
        return 1
    for rel in changed:
        print(rel)
    return 0


if __name__ == "__main__":
    sys.exit(main())
