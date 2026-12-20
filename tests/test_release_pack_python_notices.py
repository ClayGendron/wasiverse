"""The packer of the Python set's notices, which the release's guests job and CI's set job both
run: the same files give the same zip whatever their order, times and modes on disk and whatever
system packs them, and a zip is held to the catalog's pin when one is named."""

from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

from tests._fixtures import REPO_ROOT

SCRIPT = REPO_ROOT / "release" / "pack_python_notices.py"

# Names whose order by path parts differs from their order as whole strings: `-` sorts before
# `/`, so "cpython-docs.txt" comes before "cpython/LICENSE" as a string and after it by parts.
NOTICES = {
    "zstd.txt": b"BSD\n",
    "cpython/LICENSE": b"PSF\r\nkept as it is\r\n",
    "cpython-docs.txt": b"docs\n",
    "altair.txt": b"BSD-3\n",
    "numpy/vendored/lapack.txt": b"\x00binary\xff",
}


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pack_python_notices", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _folder(root: Path, order: list[str], stamp: int, mode: int) -> Path:
    """The notices written under `root` in `order`, each with time `stamp` and mode `mode`."""
    for name in order:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(NOTICES[name])
        os.utime(path, (stamp, stamp))
        os.chmod(path, mode)
    return root


def _run(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_same_notices_pack_to_the_same_bytes_whatever_their_order_times_and_modes(
    tmp_path: Path,
) -> None:
    names = list(NOTICES)
    first = _folder(tmp_path / "a" / "LICENSES", names, 1_000_000_000, 0o600)
    second = _folder(tmp_path / "b" / "LICENSES", names[::-1], 1_700_000_000, 0o755)
    zips = []
    for folder in (first, second):
        out = folder.parent / "python-notices.zip"
        done = _run(folder, out)
        assert done.returncode == 0, done.stderr
        assert done.stdout == f"Packed {len(NOTICES)} Python licence/source files into {out}\n"
        zips.append(out.read_bytes())
    assert zips[0] == zips[1]
    with zipfile.ZipFile(first.parent / "python-notices.zip") as zf:
        infos = zf.infolist()
        # The order the release has always packed them in: its folder's paths, sorted.
        assert [i.filename for i in infos] == [
            p.relative_to(first).as_posix() for p in sorted(first.rglob("*")) if p.is_file()
        ]
        assert [i.filename for i in infos][:3] == [
            "altair.txt",
            "cpython/LICENSE",
            "cpython-docs.txt",
        ]
        for info in infos:
            assert info.date_time == (2026, 1, 1, 0, 0, 0), info.filename
            assert info.external_attr == 0o644 << 16, info.filename
            assert info.create_system == 3, info.filename
            # Stored, as the release has always shipped them, so no compression library
            # decides the bytes.
            assert info.compress_type == zipfile.ZIP_STORED, info.filename
            assert zf.read(info) == NOTICES[info.filename]


def test_windows_packs_the_same_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """zipfile names Windows as an entry's maker when it runs there; the packer names Unix."""
    folder = _folder(tmp_path / "LICENSES", list(NOTICES), 1_000_000_000, 0o644)
    module = _module()
    module.pack(folder, tmp_path / "here.zip")
    monkeypatch.setattr(sys, "platform", "win32")
    module.pack(folder, tmp_path / "windows.zip")
    assert (tmp_path / "here.zip").read_bytes() == (tmp_path / "windows.zip").read_bytes()


def test_a_missing_or_empty_folder_stops_the_pack(tmp_path: Path) -> None:
    out = tmp_path / "python-notices.zip"
    missing = _run(tmp_path / "LICENSES", out)
    assert missing.returncode == 1
    assert f"ERROR: missing Python LICENSES directory at {tmp_path / 'LICENSES'}" in missing.stderr
    (tmp_path / "LICENSES" / "empty").mkdir(parents=True)
    empty = _run(tmp_path / "LICENSES", out)
    assert empty.returncode == 1
    assert f"ERROR: Python LICENSES directory {tmp_path / 'LICENSES'} is empty" in empty.stderr
    assert not out.exists()


def _catalog(path: Path, sha256: str | None, size: int) -> Path:
    files = '[[programs.files]]\nrole = "plain"\nasset_name = "python.wasm"\n'
    files += f'sha256 = "{"0" * 64}"\nsize_bytes = 4\n\n'
    if sha256 is not None:
        files += '[[programs.files]]\nrole = "notices"\nasset_name = "python-notices.zip"\n'
        files += f'sha256 = "{sha256}"\nsize_bytes = {size}\n'
    path.write_text(f'[[programs]]\nname = "python"\n\n{files}', encoding="utf-8")
    return path


def test_with_a_catalog_the_zip_must_be_the_one_it_pins(tmp_path: Path) -> None:
    folder = _folder(tmp_path / "LICENSES", list(NOTICES), 1_000_000_000, 0o644)
    out = tmp_path / "python-notices.zip"
    assert _run(folder, out).returncode == 0
    data = out.read_bytes()
    sha = hashlib.sha256(data).hexdigest()

    same = _catalog(tmp_path / "same.toml", sha, len(data))
    done = _run(folder, out, "--catalog", same)
    assert done.returncode == 0, done.stderr
    assert done.stdout.endswith(f"{out} is the python-notices.zip {same} pins\n")

    other = _catalog(tmp_path / "other.toml", "1" * 64, len(data))
    refused = _run(folder, out, "--catalog", other)
    assert refused.returncode == 1
    assert (
        f"ERROR: {out} is {sha} ({len(data)} bytes), and {other} pins {'1' * 64} "
        f"({len(data)} bytes)"
    ) in refused.stderr

    longer = _catalog(tmp_path / "longer.toml", sha, len(data) + 1)
    assert _run(folder, out, "--catalog", longer).returncode == 1

    none = _catalog(tmp_path / "none.toml", None, 0)
    unpinned = _run(folder, out, "--catalog", none)
    assert unpinned.returncode == 1
    assert f"ERROR: {none} pins no python-notices.zip for python" in unpinned.stderr
