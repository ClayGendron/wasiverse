"""No file a program ships names a folder of the machine that built it.

A path compiled into a binary or a module (a configure prefix, an assertion's file name, a
compiled module's own file name) would publish the builder's home folder and tie the bytes to
where the repository was cloned. The rule lives in the build's own checks,
`scripts/buildcheck/build_paths.py`, which reads each file whole and each member of an archive,
inner archives included, since an archive's members are compressed. The first tests hold the
rule on small files made here. The last ones hold the built programs to it: the Python set under
`build/artifacts` and every other program under `build/guests`. Each skips where nothing is
built, and fails where the environment says the build is there.
"""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

import pytest

from tests_wasiverse._fixtures import (
    GUESTS_DIR,
    REPO_ROOT,
    built_guests_required,
    require_staged_python_set,
)

SCRIPTS = REPO_ROOT / "scripts"
# The build runs its checks with scripts/ on PYTHONPATH; the test imports them the same way.
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from buildcheck import build_paths  # noqa: E402

CHECKOUT = "/home/builder/src/repo"


def _zip(members: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return out.getvalue()


def test_the_folders_are_the_checkout_and_a_home_deep_enough_to_be_distinctive() -> None:
    assert build_paths.folders(Path(CHECKOUT), Path("/home/builder")) == [
        CHECKOUT,
        "/home/builder",
    ]
    # A container's /root is too short: it is part of common strings.
    assert build_paths.folders(Path(CHECKOUT), Path("/root")) == [CHECKOUT]


def test_a_file_without_a_build_folder_passes(tmp_path: Path) -> None:
    (tmp_path / "prog.wasm").write_bytes(b"\0asm /usr/local/lib/python315.zip/os.py")
    assert build_paths.errors(tmp_path / "prog.wasm", [CHECKOUT]) == []


def test_a_file_holding_a_build_folder_is_named_with_its_count(tmp_path: Path) -> None:
    (tmp_path / "prog.wasm").write_bytes(f"{CHECKOUT}/a.c {CHECKOUT}/b.c".encode())
    assert build_paths.errors(tmp_path / "prog.wasm", [CHECKOUT]) == [
        f"prog.wasm holds {CHECKOUT!r} 2 times"
    ]


def test_an_archives_members_are_read_inflated_inner_archives_too(tmp_path: Path) -> None:
    inner = _zip({"fonts/readme.txt": f"built in {CHECKOUT}/x".encode()})
    outer = _zip({"os.pyc": b"clean", "mod.pyc": CHECKOUT.encode() * 50, "data.zip": inner})
    assert CHECKOUT.encode() not in outer
    (tmp_path / "lib.zip").write_bytes(outer)
    assert build_paths.errors(tmp_path / "lib.zip", [CHECKOUT]) == [
        f"lib.zip:mod.pyc holds {CHECKOUT!r} 50 times",
        f"lib.zip:data.zip:fonts/readme.txt holds {CHECKOUT!r} 1 times",
    ]


def test_a_wheel_is_read_as_an_archive(tmp_path: Path) -> None:
    (tmp_path / "x-source.whl").write_bytes(_zip({"x/__init__.py": CHECKOUT.encode()}))
    assert build_paths.errors(tmp_path / "x-source.whl", [CHECKOUT]) == [
        f"x-source.whl:x/__init__.py holds {CHECKOUT!r} 1 times"
    ]


def _folders() -> list[str]:
    return build_paths.folders(REPO_ROOT, Path.home())


def test_no_file_of_the_python_set_names_a_build_folder() -> None:
    folder = require_staged_python_set()
    files = sorted(p for p in folder.rglob("*") if p.is_file() and not _in_the_store(p, folder))
    assert files, f"{folder} holds no file"
    found = [e for p in files for e in build_paths.errors(p, _folders())]
    assert found == [], "\n".join(found)


def _in_the_store(path: Path, folder: Path) -> bool:
    """A file the tests' store keeps under a release folder: a link to a file checked as itself."""
    return path.relative_to(folder).parts[0].startswith("wasiverse-v")


def test_no_file_of_a_built_program_names_a_build_folder() -> None:
    files = sorted(p for p in GUESTS_DIR.glob("*") if p.is_file()) if GUESTS_DIR.is_dir() else []
    if not files:
        reason = "no program is built under build/guests/"
        if built_guests_required():
            pytest.fail(reason, pytrace=False)
        pytest.skip(reason)
    found = [e for p in files for e in build_paths.errors(p, _folders())]
    assert found == [], "\n".join(found)
