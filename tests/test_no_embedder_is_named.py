"""No code, name, default, test, manual, or example names a program that embeds wasiverse."""

from __future__ import annotations

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIST = "crates/embedders.list"
FOLDERS = (
    ".github",
    "conformance",
    "crates",
    "examples",
    "fuzz",
    "guests",
    "manifests",
    "python",
    "recipes",
    "release",
    "scripts",
    "tests",
)
# The list holds the names, and this file holds the identifiers below, which contain one.
NOT_SCANNED = {LIST, "tests/test_no_embedder_is_named.py"}
# Identifiers of SQLite and of Perl's Configure that contain a listed name by coincidence. Only
# these exact words are dropped, so the rest of their line is still read.
SQLITE = (
    b"SQLITE_DEFAULT_UNIX_VFS",
    b"sqlite3_vfs_find",
    b"sqlite3_vfs_register",
    b"sqlite3_vfs",
)
BORROWED = {
    "guests/sqlite3/": SQLITE,
    "guests/js/": SQLITE,
    "guests/perl/recipes/config.sh": (b"d_fstatvfs", b"d_statvfs", b"i_sysstatvfs", b"i_sysvfs"),
}


def embedders() -> list[bytes]:
    lines = (line.strip() for line in (ROOT / LIST).read_text().splitlines())
    return [line.lower().encode() for line in lines if line and not line.startswith("#")]


def scanned_files(root: Path) -> list[str]:
    """Every file of the scanned folders that git tracks or would add."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *FOLDERS],
        cwd=root,
        check=True,
        capture_output=True,
    ).stdout.decode()
    return sorted(
        rel for rel in listed.split("\0") if rel not in NOT_SCANNED and (root / rel).is_file()
    )


def named(root: Path, names: list[bytes]) -> list[str]:
    """Each place that names one of `names`. Bytes are read, so no encoding can hide a name."""
    found = []
    for rel in scanned_files(root):
        for number, line in enumerate((root / rel).read_bytes().split(b"\n"), 1):
            # A patch is held to the lines it adds, not to the upstream lines around them.
            if rel.endswith(".patch") and (not line.startswith(b"+") or line.startswith(b"+++")):
                continue
            for prefix, words in BORROWED.items():
                if rel.startswith(prefix):
                    for word in words:
                        line = line.replace(word, b"")
            found += [f"{rel}:{number}: {n.decode()}" for n in names if n in line.lower()]
    return found


def test_no_embedder_is_named() -> None:
    names = embedders()
    assert names
    assert "crates/wasiverse-catalog/manuals/jq.txt" in scanned_files(ROOT)
    assert named(ROOT, names) == []


def test_a_planted_name_is_found(tmp_path: Path) -> None:
    names = embedders()
    name = names[0]
    planted = {
        "crates/demo/manuals/demo.txt": b"NAME\n    demo - uses " + name.upper(),
        "crates/demo/manuals/examples/rows.csv": b"a\na," + name,
        "scripts/not_utf8.py": b"\xff\xfe\n# " + name,
        "recipes/demo.patch": b" " + name + b"\n+" + name,
    }
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    for rel, text in planted.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(text + b"\n")
    assert named(tmp_path, names) == [f"{rel}:2: {name.decode()}" for rel in sorted(planted)]
