"""The programs a job tests are the ones the catalog pins, byte for byte, or the job stops."""

from __future__ import annotations

import functools
import hashlib
import http.server
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from compression import zstd

ROOT = Path(__file__).resolve().parent.parent
FILES = {
    "python-MANIFEST": (b"recipes", "python", "build/artifacts/MANIFEST"),
    "python.wasm": (b"python itself", "python", "build/artifacts/python.wasm"),
    "awk.wasm.zst": (b"awk itself", "awk", "build/guests/awk.wasm"),
}


def _catalog(address: str) -> str:
    rows = [f'schema_version = 1\nrelease_tag = "whole"\nbase_url = "{address}"\n']
    for program in ("python", "awk"):
        rows.append(f'[[programs]]\nname = "{program}"\nrelease_tag = "{program}-1"\n')
        for asset, (data, owner, place) in FILES.items():
            if owner != program:
                continue
            rows.append(
                f'[[programs.files]]\nrole = "plain"\nasset_name = "{asset}"\n'
                f'local_path = "{program}/{Path(place).name}"\n'
                f'sha256 = "{hashlib.sha256(data).hexdigest()}"\nsize_bytes = {len(data)}\n'
            )
            if asset.endswith(".zst"):
                packed = hashlib.sha256(zstd.compress(data)).hexdigest()
                rows.append(f'compressed_sha256 = "{packed}"\n')
        rows.append(
            '[[programs.files]]\nrole = "cwasm"\nasset_name = "absent.cwasm.zst"\n'
            f'local_path = "{program}/absent.cwasm"\nsha256 = "{"0" * 64}"\nsize_bytes = 1\n'
        )
    return "\n".join(rows)


class _Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def release(tmp_path: Path) -> Iterator[tuple[Path, Path]]:
    """A release's folder, served on this machine, and a catalog that names it."""
    served = tmp_path / "served"
    for asset, (data, program, _place) in FILES.items():
        folder = served / f"{program}-1"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / asset).write_bytes(zstd.compress(data) if asset.endswith(".zst") else data)
    handler = functools.partial(_Quiet, directory=str(served))
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        catalog = tmp_path / "artifacts.toml"
        catalog.write_text(_catalog(f"http://127.0.0.1:{server.server_address[1]}"))
        yield served, catalog
        server.shutdown()


def _stage(catalog: Path, tree: Path, *more: str) -> subprocess.CompletedProcess[str]:
    argv = [sys.executable, "-I", str(ROOT / "release" / "stage_programs.py")]
    argv += ["--catalog", str(catalog), "--tree", str(tree), *more]
    return subprocess.run(argv, capture_output=True, text=True)


def test_every_program_lands_where_the_tests_read_it(
    tmp_path: Path, release: tuple[Path, Path]
) -> None:
    done = _stage(release[1], tmp_path / "tree")
    assert done.returncode == 0, done.stderr
    for data, _program, place in FILES.values():
        assert (tmp_path / "tree" / place).read_bytes() == data
    # The packed file stands beside its program, as a build leaves it.
    packed = tmp_path / "tree" / "build/guests/awk.wasm.zst"
    assert zstd.decompress(packed.read_bytes()) == b"awk itself"


def test_the_files_can_be_kept_as_the_release_names_them(
    tmp_path: Path, release: tuple[Path, Path]
) -> None:
    """The command's own `download --from` reads such a folder."""
    done = _stage(release[1], tmp_path / "tree", "--assets", str(tmp_path / "assets"))
    assert done.returncode == 0, done.stderr
    assert sorted(f.name for f in (tmp_path / "assets").iterdir()) == sorted(FILES)
    packed = (tmp_path / "assets" / "awk.wasm.zst").read_bytes()
    assert zstd.decompress(packed) == b"awk itself"
    assert not (tmp_path / "tree").exists()


@pytest.mark.parametrize("asset", list(FILES))
def test_other_bytes_than_the_pinned_ones_stop_it(
    tmp_path: Path, release: tuple[Path, Path], asset: str
) -> None:
    served, catalog = release
    other = b"other bytes"
    path = served / f"{FILES[asset][1]}-1" / asset
    path.write_bytes(zstd.compress(other) if asset.endswith(".zst") else other)
    done = _stage(catalog, tmp_path / "tree")
    assert done.returncode != 0
    assert asset in done.stderr
    assert not (tmp_path / "tree" / FILES[asset][2]).exists()


def test_a_file_already_staged_is_kept_and_a_wrong_one_replaced(
    tmp_path: Path, release: tuple[Path, Path]
) -> None:
    served, catalog = release
    assert _stage(catalog, tmp_path / "tree").returncode == 0
    awk = tmp_path / "tree" / "build/guests/awk.wasm"
    awk.write_bytes(b"another build")
    (served / "python-1" / "python.wasm").unlink()
    done = _stage(catalog, tmp_path / "tree")
    assert done.returncode == 0, done.stderr
    assert awk.read_bytes() == b"awk itself"
