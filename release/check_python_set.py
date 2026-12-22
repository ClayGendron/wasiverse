"""Check that a built Python set is whole, and that this checkout built it.

    uv run --no-project python -I release/check_python_set.py <folder>

Every file must have the digest the set's own SHA256SUMS gives, with no file more or less. The `pin`
and `recipe` lines of its MANIFEST must be the ones this checkout gives, which
`scripts/assemble_artifacts.py` makes and this script imports. Prints one line for each fault and
exits 1. Standard library only.
"""

from __future__ import annotations

import hashlib
import importlib.util
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SUMS = "SHA256SUMS"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def tracked(repo: Path, *paths: str) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z", "--", *paths],
        capture_output=True,
        check=True,
    ).stdout
    return sorted(p for p in out.decode().split("\0") if p)


def _assemble(repo: Path):
    """scripts/assemble_artifacts.py, imported, so verify makes MANIFEST's lines its way."""
    sys.path.insert(0, str(repo / "scripts"))
    try:
        spec = importlib.util.spec_from_file_location(
            "assemble_artifacts", repo / "scripts" / "assemble_artifacts.py"
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(repo / "scripts"))


def manifest_lines(repo: Path = REPO) -> tuple[list[str], list[str]]:
    """The `pin` and `recipe` lines this checkout gives, as assemble_artifacts.main makes them."""
    a = _assemble(repo)
    pins = [
        line.split()
        for line in (repo / "downloads" / "SHA256SUMS").read_text().splitlines()
        if line.strip() and line.split()[1] not in a.RESEARCH_PINS
    ]
    recipes = sorted(
        f for f in tracked(repo, "recipes", "scripts") if not Path(f).name.startswith("bench_")
    )
    return (
        [f"pin {sha} {name}" for sha, name in pins],
        [f"recipe {a.sha256(repo / f)} {f}" for f in recipes],
    )


def verify(folder: Path, repo: Path = REPO) -> list[str]:
    """Why `folder` is not a whole set of this checkout's inputs: one line per reason."""
    errors: list[str] = []
    sums = folder / SUMS
    if not sums.is_file():
        return [f"{folder}: no {SUMS}"]
    listed: dict[str, str] = {}
    for n, line in enumerate(sums.read_text().splitlines(), 1):
        sha, sep, rel = line.partition("  ")
        if not sep or len(sha) != 64 or not rel:
            errors.append(f"{SUMS}:{n}: not '<sha256>  <path>'")
            continue
        listed[rel] = sha
    present = sorted(
        p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file() or p.is_symlink()
    )
    for rel in present:
        p = folder / rel
        if rel == SUMS:
            continue
        if rel not in listed:
            errors.append(f"{rel}: a file {SUMS} does not list")
        elif p.is_symlink() or sha256(p) != listed[rel]:
            errors.append(f"{rel}: not the bytes {SUMS} lists")
    errors += [f"{rel}: listed in {SUMS}, absent" for rel in sorted(set(listed) - set(present))]
    manifest = folder / "MANIFEST"
    if not manifest.is_file():
        errors.append("MANIFEST: absent")
    else:
        have = manifest.read_text().splitlines()
        pins, recipes = manifest_lines(repo)
        if [x for x in have if x.startswith("pin ")] != pins:
            errors.append("MANIFEST: its pin lines are not this checkout's downloads/SHA256SUMS")
        got = [x for x in have if x.startswith("recipe ")]
        if got != recipes:
            off = sorted(set(got) ^ set(recipes))
            errors.append(
                f"MANIFEST: its recipe lines are not this checkout's ({len(off)} differ, first: "
                f"{off[0] if off else 'the order'})"
            )
    return errors


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print((__doc__ or "").split("\n\n")[1], file=sys.stderr)
        return 2
    errors = verify(Path(argv[0]))
    for line in errors:
        print(f"ERROR set: {line}")
    if not errors:
        print(f"set: {argv[0]} is whole and this commit's")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
