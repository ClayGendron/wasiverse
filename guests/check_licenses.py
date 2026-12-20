"""Verify permissive SPDX licences across all Rust guests and notice bundles for all 8 guests.

Parses compound SPDX expressions (`OR`, `AND`, parentheses, and `WITH` exceptions) accurately:
an `OR` expression is accepted if at least one branch is approved; an `AND` expression
requires every branch to be approved. Fails closed on crates that declare only `license-file`
without an SPDX `license` expression, and audits unpacked `rg` and `jq` tarballs whenever pinned
tarballs exist (or when `--require-downloads` is passed).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GUESTS_DIR = REPO_ROOT / "guests"
DOWNLOADS_DIR = REPO_ROOT / "downloads"
# The one list of approved licences, which the host binaries' notices read too.
sys.path.insert(0, str(REPO_ROOT / "scripts"))
from buildcheck.licences import APPROVED  # noqa: E402

UPSTREAM_RUST_TARBALLS: dict[str, str] = {
    "rg": "ripgrep-16.0.0.tar.gz",
    "jq": "jaq-v3.2.0.tar.gz",
}

_TOKEN_RE = re.compile(r"\(|\)|\bAND\b|\bOR\b|\bWITH\b|[A-Za-z0-9.+_-]+")


class _SpdxParser:
    def __init__(self, tokens: list[str]) -> None:
        self._tokens = tokens
        self._pos = 0

    def _peek(self) -> str | None:
        return self._tokens[self._pos] if self._pos < len(self._tokens) else None

    def _take(self) -> str:
        tok = self._tokens[self._pos]
        self._pos += 1
        return tok

    def parse_or(self) -> bool:
        val = self.parse_and()
        while self._peek() == "OR":
            self._take()
            rhs = self.parse_and()
            val = val or rhs
        return val

    def parse_and(self) -> bool:
        val = self.parse_atom()
        while self._peek() == "AND":
            self._take()
            rhs = self.parse_atom()
            val = val and rhs
        return val

    def parse_atom(self) -> bool:
        tok = self._peek()
        if tok is None:
            return False
        if tok == "(":
            self._take()
            val = self.parse_or()
            if self._peek() != ")":
                raise ValueError("unclosed '(' in SPDX expression")
            self._take()
            return val
        ident = self._take()
        if self._peek() == "WITH":
            self._take()
            exc = self._take()
            ident = f"{ident} WITH {exc}"
        return ident in APPROVED


def evaluate_spdx(expr: str) -> bool:
    """Evaluate a compound SPDX expression against the approved list."""
    normalized = expr.replace("/", " OR ").strip()
    if not normalized:
        return False
    tokens = _TOKEN_RE.findall(normalized)
    if not tokens:
        return False
    parser = _SpdxParser(tokens)
    result = parser.parse_or()
    if parser._peek() is not None:
        raise ValueError(f"unexpected trailing SPDX token {parser._peek()!r} in {expr!r}")
    return result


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


def check_upstream_rust_tarball(guest: str, *, require_download: bool) -> list[str]:
    tb_name = UPSTREAM_RUST_TARBALLS[guest]
    tb_path = DOWNLOADS_DIR / tb_name
    if not tb_path.is_file():
        if require_download:
            return [f"{guest}: missing pinned tarball {tb_path}; run guests/download.sh"]
        return []
    with tempfile.TemporaryDirectory(prefix=f"lic-{guest}-") as td:
        src = Path(td) / "src"
        src.mkdir()
        subprocess.run(
            ["tar", "-C", str(src), "--strip-components=1", "-xzf", str(tb_path)], check=True
        )
        patch_dir = GUESTS_DIR / guest / "patches"
        if patch_dir.is_dir():
            for p in sorted(patch_dir.glob("*.patch")):
                subprocess.run(
                    [
                        "patch",
                        "-d",
                        str(src),
                        "--batch",
                        "--forward",
                        "-p1",
                        "--fuzz=0",
                        "-i",
                        str(p),
                    ],
                    check=True,
                    capture_output=True,
                )
        return check_rust_manifest(src / "Cargo.toml")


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
        if not static_only and guest in UPSTREAM_RUST_TARBALLS:
            tb = DOWNLOADS_DIR / UPSTREAM_RUST_TARBALLS[guest]
            if tb.is_file() or require_downloads:
                violations.extend(
                    check_upstream_rust_tarball(guest, require_download=require_downloads)
                )
                audited_manifests.append(guest)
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
