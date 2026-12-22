"""Check the patches the programs carry, and the source a build is about to compile.

    python3 -I guests/verify_patches.py [--recorded]
    python3 -I guests/verify_patches.py --tree <guest> <dir>

The first holds every patch under `guests/<name>/patches/` to the SHA-256 the catalog records for
it, which needs no source. `--recorded` says the same. `--tree` holds a build's own tree to the
pinned source and those patches, byte for byte.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GUESTS_DIR = REPO_ROOT / "guests"
DOWNLOADS_DIR = REPO_ROOT / "downloads"

# How the names of each guest's pinned sources begin, under downloads/ and in SHA256SUMS.
SOURCES = {
    "awk": "onetrueawk-",
    "sed": "freebsd-sed-14.2.0-",
    "sqlite3": "sqlite-autoconf-",
    "rg": "ripgrep-",
    "jq": "jaq-",
    "perl": "perl-",
    "js": "quickjs-ng-",
}


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in (GUESTS_DIR / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if parts and not line.startswith("#"):
            pins[parts[1]] = parts[0]
    return pins


def source_names(guest: str) -> list[str]:
    """The pinned files a guest is built from: one tarball, or sed's loose files. The pinned
    tests of a source are not part of it."""
    prefix = SOURCES[guest]
    names = [n for n in _load_pins() if n.startswith(prefix) and not n.startswith(f"{prefix}test-")]
    assert names, f"{guest}: no pinned source named {prefix}* in SHA256SUMS"
    return names


def patched_source(guest: str, dest: Path) -> Path:
    """Unpack a guest's pinned source under `dest`, each file checked against its pin, and apply
    its patches in the order of their names, with no fuzz."""
    pins = _load_pins()
    names = source_names(guest)
    for name in names:
        src = DOWNLOADS_DIR / name
        if not src.is_file():
            raise FileNotFoundError(f"missing pinned input {src}; run guests/download.sh")
        got = _sha256_file(src)
        if got != pins[name]:
            raise AssertionError(f"SHA-256 mismatch for {name}: {got} != {pins[name]}")
    tree = dest / "src"
    tree.mkdir(parents=True)
    if ".tar." in names[0]:
        subprocess.run(
            ["tar", "-C", str(tree), "--strip-components=1", "-xf", str(DOWNLOADS_DIR / names[0])],
            check=True,
        )
    else:
        for name in names:
            short = name.removeprefix(SOURCES[guest])
            (tree / short).write_bytes((DOWNLOADS_DIR / name).read_bytes())
    for patch in sorted((GUESTS_DIR / guest / "patches").glob("*.patch")):
        proc = subprocess.run(
            ["patch", "--batch", "--forward", "-p1", "--fuzz=0", "-i", str(patch)],
            cwd=tree,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise AssertionError(
                f"patch {patch.name} failed cleanly on {guest}: {proc.stderr or proc.stdout}"
            )
    return tree


def _tree_digests(root: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            digests[rel] = f"symlink:{p.readlink()}"
        elif p.is_file():
            digests[rel] = _sha256_file(p)
    return digests


def verify_tree(guest: str, actual_dir: Path) -> list[str]:
    """Compare an unpacked build tree byte-for-byte against pinned source + recorded patches."""
    if guest not in SOURCES:
        return [f"unknown guest '{guest}' for --tree verification"]
    if not actual_dir.is_dir():
        return [f"tree directory '{actual_dir}' does not exist"]
    with tempfile.TemporaryDirectory(prefix=f"verify-tree-{guest}-") as tmp:
        want = _tree_digests(patched_source(guest, Path(tmp)))
        got = _tree_digests(actual_dir)
    changed = sorted(k for k in set(want) & set(got) if want[k] != got[k])
    return [
        f"{guest} tree {what}: {rel}"
        for what, found in (
            ("missing expected file", sorted(set(want) - set(got))),
            ("has unrecorded extra file", sorted(set(got) - set(want))),
            ("differs from pinned source + patches", changed),
        )
        for rel in found[:20]
    ]


def verify_recorded() -> tuple[int, list[str]]:
    """Each carried patch is recorded in manifests/artifacts.toml with its SHA-256."""
    # Imported here, because a build runs `--tree` under the host's python3, which may lack it.
    import tomllib

    manifest = tomllib.loads((REPO_ROOT / "manifests" / "artifacts.toml").read_text("utf-8"))
    recorded = {
        rec["path"]: rec["sha256"]
        for program in manifest.get("programs", [])
        for rec in program.get("patches", [])
    }
    patches = sorted(GUESTS_DIR.glob("*/patches/*.patch"))
    errors = []
    for patch in patches:
        rel = patch.relative_to(REPO_ROOT).as_posix()
        if rel not in recorded:
            errors.append(f"carried patch {rel} missing from manifests/artifacts.toml")
        elif _sha256_file(patch) != recorded[rel]:
            errors.append(f"SHA-256 mismatch in manifests/artifacts.toml for {rel}")
    return len(patches), errors


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] == ["--tree"] and len(argv) == 3:
        guest, target = argv[1], Path(argv[2])
        errors = verify_tree(guest, target)
        passed = f"TREE VERIFY PASS: {guest} ({target}) matches pinned source + recorded patches."
    elif argv in ([], ["--recorded"]):
        count, errors = verify_recorded()
        passed = f"PATCH VERIFY PASS: {count} carried patch(es) match the catalog's record."
    else:
        print("usage: verify_patches.py [--recorded | --tree <guest> <dir>]", file=sys.stderr)
        return 2
    for error in errors:
        print(f"PATCH VERIFY ERROR: {error}", file=sys.stderr)
    if errors:
        return 1
    print(passed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
