"""Hold every Rust crate a program links to the approved licences, and every program to a
notice bundle.

`OR` needs one approved choice, and `AND` needs both, as `release/third_party_notices.py` reads an
expression. A crate that names only a `license-file` fails. The pinned `rg` and `jq` sources are
checked too, when their tarballs are here or `--require-downloads` is passed.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GUESTS_DIR = REPO_ROOT / "guests"
DOWNLOADS_DIR = REPO_ROOT / "downloads"
# The host binaries' notices read a licence expression against the one approved list, and a
# build's own check of its source unpacks and patches it. Both are used as they are.
sys.path[:0] = [str(REPO_ROOT / "release"), str(GUESTS_DIR)]
import verify_patches  # noqa: E402

from third_party_notices import approved_choice  # noqa: E402

# The programs built from another project's Rust workspace.
UPSTREAM_RUST = ("rg", "jq")


def evaluate_spdx(expr: str) -> bool:
    """Whether an SPDX expression offers a choice of approved licences."""
    return approved_choice(expr) is not None


def check_rust_manifest(manifest_path: Path) -> list[str]:
    """Run `cargo metadata --filter-platform wasm32-wasip1 --locked` and audit every crate."""
    proc = subprocess.run(
        [
            "cargo",
            "metadata",
            "--manifest-path",
            str(manifest_path),
            "--filter-platform",
            "wasm32-wasip1",
            "--format-version",
            "1",
            "--locked",
        ],
        cwd=manifest_path.parent,
        capture_output=True,
        text=True,
        check=True,
    )
    meta = json.loads(proc.stdout)
    violations: list[str] = []
    for pkg in meta.get("packages", []):
        name = pkg["name"]
        ver = pkg["version"]
        lic = pkg.get("license")
        lic_file = pkg.get("license_file")
        if lic:
            if not evaluate_spdx(lic):
                violations.append(f"{manifest_path}: {name} {ver} has disallowed licence {lic!r}")
        elif lic_file:
            violations.append(
                f"{manifest_path}: {name} {ver} uses unreviewed license_file {lic_file!r}"
            )
        else:
            violations.append(f"{manifest_path}: {name} {ver} declares neither license nor file")
    return violations


def check_upstream_rust_source(guest: str) -> list[str]:
    with tempfile.TemporaryDirectory(prefix=f"lic-{guest}-") as td:
        return check_rust_manifest(verify_patches.patched_source(guest, Path(td)) / "Cargo.toml")


def check_notice_bundles(guests: list[str]) -> list[str]:
    """Verify every guest directory carries a populated LICENSES/ notice bundle."""
    errors: list[str] = []
    common_dir = GUESTS_DIR / "common" / "LICENSES"
    if not common_dir.is_dir() or not list(common_dir.iterdir()):
        errors.append("guests/common/LICENSES is missing runtime notices")
    for guest in guests:
        lic_dir = GUESTS_DIR / guest / "LICENSES"
        if not lic_dir.is_dir():
            errors.append(f"guests/{guest}/LICENSES directory missing")
            continue
        files = [p for p in lic_dir.iterdir() if p.is_file() and p.stat().st_size > 0]
        if not files:
            errors.append(f"guests/{guest}/LICENSES has no non-empty notice files")
    return errors


def main() -> int:
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    require_downloads = "--require-downloads" in flags
    static_only = "--static-only" in flags
    selected = [a for a in sys.argv[1:] if not a.startswith("--")] or [
        "awk",
        "sed",
        "utils",
        "sqlite3",
        "rg",
        "jq",
        "perl",
        "js",
    ]
    violations: list[str] = []
    audited_manifests: list[str] = []
    for guest in selected:
        for manifest in sorted((GUESTS_DIR / guest).glob("**/Cargo.toml")):
            if "target" in manifest.parts:
                continue
            violations.extend(check_rust_manifest(manifest))
            audited_manifests.append(guest)
        if guest not in UPSTREAM_RUST or static_only:
            continue
        names = verify_patches.source_names(guest)
        missing = [n for n in names if not (DOWNLOADS_DIR / n).is_file()]
        if not missing:
            violations.extend(check_upstream_rust_source(guest))
            audited_manifests.append(guest)
        elif require_downloads:
            violations.append(
                f"{guest}: missing pinned tarball {missing[0]}; run guests/download.sh"
            )
    violations.extend(check_notice_bundles(selected))
    if violations:
        for v in violations:
            print(f"LICENSE VIOLATION: {v}", file=sys.stderr)
        return 1
    rust_summary = ", ".join(audited_manifests) if audited_manifests else "none"
    print(
        f"LICENSE CHECK PASS: audited {', '.join(selected)} "
        f"(Rust manifests: {rust_summary}) against the approved list."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
