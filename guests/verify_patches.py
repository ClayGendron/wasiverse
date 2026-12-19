"""Verify every carried guest patch has an upstream PR draft and applies cleanly to pinned source.

Checks every `guests/<name>/patches/*.patch` file:
1. Requires a matching upstream PR draft in the upstream patch drafts folder.
2. Unpacks the guest's pinned upstream source into a temporary tree, applies the recorded patches
   in lexicographical order, and confirms zero unrecorded modifications or fuzz failures.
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
DRAFTS_DIR = GUESTS_DIR / "upstream-drafts"

# Map each guest directory to its pinned tarball (or list of pinned raw files) under downloads/.
GUEST_SOURCES: dict[str, tuple[str, list[str]]] = {
    "awk": ("tar", ["onetrueawk-20261106.tar.gz"]),
    "sed": (
        "files",
        [
            "freebsd-sed-14.2.0-compile.c",
            "freebsd-sed-14.2.0-defs.h",
            "freebsd-sed-14.2.0-extern.h",
            "freebsd-sed-14.2.0-main.c",
            "freebsd-sed-14.2.0-misc.c",
            "freebsd-sed-14.2.0-process.c",
            "freebsd-sed-14.2.0-POSIX",
        ],
    ),
    "sqlite3": ("tar", ["sqlite-autoconf-3540100.tar.gz"]),
    "rg": ("tar", ["ripgrep-16.0.0.tar.gz"]),
    "jq": ("tar", ["jaq-v3.2.0.tar.gz"]),
    "perl": ("tar", ["perl-5.42.3.tar.xz"]),
    "js": ("tar", ["quickjs-ng-v0.18.0.tar.gz"]),
}


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in (GUESTS_DIR / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        pins[parts[1]] = parts[0]
    return pins


def _unpack_guest(guest: str, dest: Path, pins: dict[str, str]) -> Path:
    kind, names = GUEST_SOURCES[guest]
    for name in names:
        src = DOWNLOADS_DIR / name
        if not src.is_file():
            raise FileNotFoundError(f"missing pinned input {src}; run guests/download.sh")
        got = _sha256_file(src)
        want = pins[name]
        if got != want:
            raise AssertionError(f"SHA-256 mismatch for {name}: {got} != {want}")
    if kind == "tar":
        src_dir = dest / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "tar",
                "-C",
                str(src_dir),
                "--strip-components=1",
                "-xf",
                str(DOWNLOADS_DIR / names[0]),
            ],
            check=True,
        )
        return src_dir
    src_dir = dest / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"freebsd-{guest}-14.2.0-"
    for name in names:
        short = name.removeprefix(prefix)
        (src_dir / short).write_bytes((DOWNLOADS_DIR / name).read_bytes())
    return src_dir


def verify_guest(guest: str, pins: dict[str, str], *, drafts_only: bool = False) -> list[str]:
    errors: list[str] = []
    patch_dir = GUESTS_DIR / guest / "patches"
    patches = sorted(patch_dir.glob("*.patch")) if patch_dir.is_dir() else []
    for p in patches:
        draft = DRAFTS_DIR / f"{guest}-{p.stem}.md"
        if not draft.is_file():
            errors.append(f"missing upstream PR draft {draft.relative_to(REPO_ROOT)} for {p.name}")
    if not patches or drafts_only:
        return errors
    with tempfile.TemporaryDirectory(prefix=f"verify-patch-{guest}-") as tmp:
        src_dir = _unpack_guest(guest, Path(tmp), pins)
        for p in patches:
            proc = subprocess.run(
                ["patch", "--batch", "--forward", "-p1", "--fuzz=0", "-i", str(p)],
                cwd=src_dir,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                errors.append(
                    f"patch {p.name} failed cleanly on {guest}: {proc.stderr or proc.stdout}"
                )
    return errors


def _tree_digest_map(root: Path, ignore_prefixes: tuple[str, ...] = ()) -> dict[str, str]:
    digests: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if any(rel == pref or rel.startswith(pref + "/") for pref in ignore_prefixes):
            continue
        if p.is_symlink():
            digests[rel] = f"symlink:{p.readlink()}"
        elif p.is_file():
            digests[rel] = _sha256_file(p)
    return digests


def verify_tree(guest: str, actual_dir: Path, pins: dict[str, str]) -> list[str]:
    """Compare an unpacked build tree byte-for-byte against pinned source + recorded patches."""
    errors: list[str] = []
    if guest not in GUEST_SOURCES:
        return [f"unknown guest '{guest}' for --tree verification"]
    if not actual_dir.is_dir():
        return [f"tree directory '{actual_dir}' does not exist"]
    patch_dir = GUESTS_DIR / guest / "patches"
    patches = sorted(patch_dir.glob("*.patch")) if patch_dir.is_dir() else []
    with tempfile.TemporaryDirectory(prefix=f"verify-tree-{guest}-") as tmp:
        ref_dir = _unpack_guest(guest, Path(tmp), pins)
        for p in patches:
            proc = subprocess.run(
                ["patch", "--batch", "--forward", "-p1", "--fuzz=0", "-i", str(p)],
                cwd=ref_dir,
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                return [f"patch {p.name} failed cleanly on {guest}: {proc.stderr or proc.stdout}"]
        ref_map = _tree_digest_map(ref_dir)
        actual_map = _tree_digest_map(actual_dir)
        missing = sorted(set(ref_map) - set(actual_map))
        extra = sorted(set(actual_map) - set(ref_map))
        changed = sorted(k for k in (set(ref_map) & set(actual_map)) if ref_map[k] != actual_map[k])
        for rel in missing[:20]:
            errors.append(f"{guest} tree missing expected file: {rel}")
        for rel in extra[:20]:
            errors.append(f"{guest} tree has unrecorded extra file: {rel}")
        for rel in changed[:20]:
            errors.append(f"{guest} tree differs from pinned source + patches: {rel}")
    return errors


def main() -> int:
    pins = _load_pins()
    argv = sys.argv[1:]
    if len(argv) >= 1 and argv[0] == "--tree":
        if len(argv) != 3:
            print("Usage: verify_patches.py --tree <guest> <dir>", file=sys.stderr)
            return 2
        guest, target = argv[1], Path(argv[2])
        errs = verify_tree(guest, target, pins)
        if errs:
            for e in errs:
                print(f"TREE VERIFY ERROR: {e}", file=sys.stderr)
            return 1
        print(f"TREE VERIFY PASS: {guest} ({target}) matches pinned source + recorded patches.")
        return 0

    args = [a for a in argv if a != "--drafts-only"]
    drafts_only = "--drafts-only" in argv
    selected = args or list(GUEST_SOURCES.keys())
    errors: list[str] = []
    patch_count = 0
    for guest in selected:
        if guest not in GUEST_SOURCES:
            continue
        pdir = GUESTS_DIR / guest / "patches"
        if pdir.is_dir():
            patch_count += len(list(pdir.glob("*.patch")))
        errors.extend(verify_guest(guest, pins, drafts_only=drafts_only))
    # Verify every carried patch is recorded with exact SHA-256 in manifests/artifacts.toml.
    import tomllib

    manifest_doc = tomllib.loads((REPO_ROOT / "manifests" / "artifacts.toml").read_text("utf-8"))
    recorded_patches: dict[str, str] = {}
    for prog in manifest_doc.get("programs", []):
        for rec in prog.get("patches", []):
            recorded_patches[rec["path"]] = rec["sha256"]
    for guest in selected:
        pdir = GUESTS_DIR / guest / "patches"
        if not pdir.is_dir():
            continue
        for p in sorted(pdir.glob("*.patch")):
            rel = p.relative_to(REPO_ROOT).as_posix()
            want_sha = recorded_patches.get(rel)
            if want_sha is None:
                errors.append(f"carried patch {rel} missing from manifests/artifacts.toml")
            elif _sha256_file(p) != want_sha:
                errors.append(f"SHA-256 mismatch in manifests/artifacts.toml for {rel}")
    # Also ensure no orphan PR drafts exist without matching guest patch files.
    if DRAFTS_DIR.is_dir():
        for draft in sorted(DRAFTS_DIR.glob("*.md")):
            guest_name, _, stem = draft.stem.partition("-")
            expected_patch = GUESTS_DIR / guest_name / "patches" / f"{stem}.patch"
            if not expected_patch.is_file():
                errors.append(f"orphan upstream PR draft {draft.relative_to(REPO_ROOT)}")
    if errors:
        for e in errors:
            print(f"PATCH VERIFY ERROR: {e}", file=sys.stderr)
        return 1
    mode = "drafts" if drafts_only else "clean --fuzz=0 apply"
    joined = ", ".join(selected)
    print(f"PATCH VERIFY PASS ({mode}): {patch_count} carried patch(es) verified across {joined}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
