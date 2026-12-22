"""A release's folder is held to its own catalog before anything is published."""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FILES = {"awk.wasm.zst": b"packed", "awk-notices.zip": b"plain"}
CATALOG = """
[[programs]]
name = "awk"
release_tag = "programs-1"

[[programs.files]]
role = "wasm"
asset_name = "awk.wasm.zst"
sha256 = "{unpacked}"
compressed_sha256 = "{packed}"

[[programs.files]]
role = "notices"
asset_name = "awk-notices.zip"
sha256 = "{plain}"
"""


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("fault", ["", "absent", "changed"])
def test_each_pinned_file_is_there_with_its_digest(tmp_path: Path, fault: str) -> None:
    catalog = tmp_path / "artifacts.toml"
    catalog.write_text(
        CATALOG.format(
            unpacked=_digest(b"unpacked"), packed=_digest(b"packed"), plain=_digest(b"plain")
        )
    )
    for name, data in FILES.items():
        (tmp_path / name).write_bytes(data)
    if fault == "absent":
        (tmp_path / "awk-notices.zip").unlink()
    elif fault == "changed":
        (tmp_path / "awk.wasm.zst").write_bytes(b"other")
    argv = [sys.executable, "-I", str(ROOT / "release" / "check_catalog_files.py")]
    argv += ["--catalog", str(catalog), "--files", str(tmp_path)]
    done = subprocess.run(argv, capture_output=True, text=True)
    assert done.returncode == (1 if fault else 0), done
    if fault:
        name = "awk-notices.zip" if fault == "absent" else "awk.wasm.zst"
        assert name in done.stderr
    else:
        assert "2 files" in done.stdout
