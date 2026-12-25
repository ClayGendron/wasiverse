"""Look for published faults in what wasiverse is built from.

    uv run --no-project python -I release/advisories.py

It asks GitHub's list of advisories about every crate and Python package that a lock file, a
pinned list in `release/`, or `downloads/SHA256SUMS` names, at the version named there. It fails
when one has an advisory that `release/accepted_advisories.txt` does not accept, and when that
file accepts one that no longer applies. C libraries and CPython are in no list GitHub keeps by
version, so it names them as not checked. It runs `gh`, and otherwise uses the standard library
only.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CARGO_LOCKS = (
    "Cargo.lock",
    "guests/js/Cargo.lock",
    "guests/utils/Cargo.lock",
    "recipes/rust/Cargo.lock",
)
SUMS = "downloads/SHA256SUMS"
ACCEPTED = "release/accepted_advisories.txt"
# GitHub takes up to 1000 packages in one question, but the address they are in has a limit too.
AT_ONCE = 100

# An ecosystem, a package, and its version.
Package = tuple[str, str, str]
Ask = Callable[[str, list[str]], list[dict[str, object]]]


def packages(root: Path) -> dict[Package, set[str]]:
    """Each package the tree names, with the files that name it."""
    found: dict[Package, set[str]] = {}

    def add(ecosystem: str, name: str, version: str, file: str) -> None:
        # PyPI takes `-`, `_`, and `.` in a name for one another, and an advisory names a package
        # as its own project spells it. A lock and a file name keep no spelling, so each is asked.
        names = {re.sub(r"[-_.]+", mark, name).lower() for mark in "-_."}
        for spelling in names if ecosystem == "pip" else (name,):
            found.setdefault((ecosystem, spelling, version), set()).add(file)

    for file, ecosystem in (*((lock, "rust") for lock in CARGO_LOCKS), ("uv.lock", "pip")):
        for package in tomllib.loads((root / file).read_text(encoding="utf-8"))["package"]:
            # A package of this repository has no source, or its own folder as one.
            source = package.get("source")
            if source and not (isinstance(source, dict) and "registry" not in source):
                add(ecosystem, package["name"], package["version"], file)
    for pinned in sorted((root / "release").glob("*.txt")):
        text = pinned.read_text(encoding="utf-8")
        for name, version in re.findall(r"^([\w.-]+)==([\w.+!]+)", text, re.M):
            add("pip", name, version, f"release/{pinned.name}")
    for archive in _archives(root):
        if crate := re.fullmatch(r"(.+?)-(\d[\w.+-]*)\.crate", archive):
            add("rust", *crate.groups(), SUMS)
        elif wheel := re.fullmatch(r"([^-]+)-([^-]+)-.+\.whl", archive):
            add("pip", *wheel.groups(), SUMS)
        elif source := _python_source(archive):
            add("pip", *source, SUMS)
    return found


def _archives(root: Path) -> list[str]:
    return [line.split()[1] for line in (root / SUMS).read_text(encoding="utf-8").splitlines()]


def _python_source(archive: str) -> tuple[str, str] | None:
    """The name and version of a source archive. A C library's looks the same, so it is asked
    about as well, and no advisory answers to it."""
    found = re.fullmatch(r"([A-Za-z][\w-]*?)-(\d[\w.]*?)(?:-tag)?\.tar\.(?:gz|xz)", archive)
    return (found[1], found[2]) if found else None


def accepted(text: str) -> dict[str, str]:
    """The advisories the file accepts, each with its reason."""
    lines = [line.strip() for line in text.splitlines()]
    entries: dict[str, str] = {}
    for line in lines:
        if not line or line.startswith("#"):
            continue
        entry = re.fullmatch(r"(GHSA(?:-[a-z0-9]{4}){3})\s+(\S.*)", line)
        if not entry:
            sys.exit(f"ERROR: {ACCEPTED}: each line is an advisory and a reason, not {line!r}")
        entries[entry[1]] = entry[2]
    return entries


def ask_github(ecosystem: str, wanted: list[str]) -> list[dict[str, object]]:
    """Every reviewed advisory for the packages, each written `name@version`."""
    command = ["gh", "api", "--paginate", "--slurp", "--method", "GET", "/advisories"]
    fields = (f"ecosystem={ecosystem}", f"affects={','.join(wanted)}", "per_page=100")
    for field in fields:
        command += ["-f", field]
    done = subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True)
    return [advisory for page in json.loads(done.stdout) for advisory in page]


def faults(found: Iterable[Package], ask: Ask) -> dict[str, str]:
    """Each advisory that applies, with one line about it."""
    lines: dict[str, str] = {}
    by_ecosystem: dict[str, list[str]] = {}
    for ecosystem, name, version in sorted(found):
        by_ecosystem.setdefault(ecosystem, []).append(f"{name}@{version}")
    for ecosystem, names in by_ecosystem.items():
        for at in range(0, len(names), AT_ONCE):
            for advisory in ask(ecosystem, names[at : at + AT_ONCE]):
                if not advisory.get("withdrawn_at"):
                    lines[str(advisory["ghsa_id"])] = _line(ecosystem, advisory)
    return lines


def _line(ecosystem: str, advisory: dict[str, object]) -> str:
    touched = advisory.get("vulnerabilities") or []
    assert isinstance(touched, list)
    ours = [v for v in touched if v["package"]["ecosystem"] == ecosystem]
    parts = sorted(
        f"{v['package']['name']} {v['vulnerable_version_range']}, fixed in "
        f"{v['first_patched_version'] or 'no version'}"
        for v in ours
    )
    return f"{advisory['severity']}: {'; '.join(parts)}: {advisory['summary']}"


def main(root: Path = ROOT, ask: Ask = ask_github) -> None:
    found = packages(root)
    applies = faults(found, ask)
    accepts = accepted((root / ACCEPTED).read_text(encoding="utf-8"))
    for advisory, line in sorted(applies.items()):
        print(f"{'accepted' if advisory in accepts else 'FAULT'} {advisory} {line}")
    new = sorted(applies.keys() - accepts.keys())
    gone = sorted(accepts.keys() - applies.keys())
    if gone:
        print(f"ERROR: {ACCEPTED} accepts what no longer applies: {', '.join(gone)}")
    if new or gone:
        sys.exit(f"ERROR: {len(new)} new advisories, {len(gone)} to remove from {ACCEPTED}")
    print(f"ok: {len(found)} names, {len(applies)} accepted advisories. C libraries, CPython")
    print("and the compilers are in no list by version, so they are not checked here.")


if __name__ == "__main__":
    main()
