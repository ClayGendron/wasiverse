"""The Python program's standard-library archive holds what a start needs, in the form the build
promises: bytecode, deflated, in a fixed order with fixed times and modes, and nothing the build
leaves behind.

The rule lives in the build's own checks, `scripts/buildcheck/stdlib_zip.py`. The first tests
hold it on small archives made here; the last holds the built set under `build/artifacts` to it.
That one skips where no set is staged, and fails where the environment says one must be.
"""

from __future__ import annotations

import sys
import zipfile
from pathlib import Path

import pytest

from tests_wasiverse._fixtures import REPO_ROOT, require_staged_python_set

SCRIPTS = REPO_ROOT / "scripts"
# The build runs its checks with scripts/ on PYTHONPATH; the test imports them the same way.
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from buildcheck import stdlib_zip  # noqa: E402

EPOCH = (1980, 1, 1, 0, 0, 0)


def _member(name: str, **changes: object) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=changes.get("date_time", EPOCH))  # type: ignore[arg-type]
    info.compress_type = changes.get("compress_type", zipfile.ZIP_DEFLATED)  # type: ignore[assignment]
    info.external_attr = changes.get("external_attr", 0o100644 << 16)  # type: ignore[assignment]
    return info


def _archive(
    path: Path,
    names: list[str] | None = None,
    comment: bytes = stdlib_zip.FOLDER_TABLE + b"\n",
    **changes: object,
) -> Path:
    """An archive of the required members, the dist-info of one package, and `names`, in that
    order; `changes` apply to the last member."""
    members = [*stdlib_zip.REQUIRED, "demo-1.0.dist-info/METADATA"]
    members += ["demo-1.0.dist-info/top_level.txt", "demo/__init__.pyc"]
    members = sorted(members) + (names or [])
    with zipfile.ZipFile(path, "w") as z:
        for i, name in enumerate(members):
            last = i == len(members) - 1
            z.writestr(_member(name, **(changes if last else {})), b"x")
        z.comment = comment
    return path


def test_an_archive_of_the_promised_shape_passes(tmp_path: Path) -> None:
    assert stdlib_zip.errors(_archive(tmp_path / "a.zip")) == []


def test_a_missing_required_member_is_named(tmp_path: Path) -> None:
    path = tmp_path / "a.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(_member("os.pyc"), b"x")
        z.comment = stdlib_zip.FOLDER_TABLE + b"\n"
    missing = [n for n in stdlib_zip.REQUIRED if n != "os.pyc"]
    assert stdlib_zip.errors(path) == [f"{n} is missing" for n in missing]


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"compress_type": zipfile.ZIP_STORED}, "zz.pyc: stored, not deflated"),
        ({"date_time": (2026, 1, 1, 0, 0, 0)}, "zz.pyc: dated 2026-01-01 00:00:00, not 1980-01-01"),
        ({"external_attr": 0o100755 << 16}, "zz.pyc: mode 0o100755, not 0o100644"),
    ],
)
def test_a_member_not_stored_as_promised_is_named(
    tmp_path: Path, changes: dict[str, object], message: str
) -> None:
    path = _archive(tmp_path / "a.zip", ["zz.pyc"], **changes)
    assert stdlib_zip.errors(path) == [message]


def test_members_out_of_order_or_twice_are_named(tmp_path: Path) -> None:
    assert stdlib_zip.errors(_archive(tmp_path / "a.zip", ["zz.pyc", "aa.pyc"])) == [
        "aa.pyc: out of sorted order"
    ]
    with pytest.warns(UserWarning):
        twice = _archive(tmp_path / "b.zip", ["zz.pyc", "zz.pyc"])
    assert stdlib_zip.errors(twice) == ["zz.pyc: twice"]


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("zz/mod.py", "zz/mod.py: source, not bytecode"),
        ("zz/__pycache__/mod.pyc", "zz/__pycache__/mod.pyc: left by a build"),
        ("zz/tests/test_mod.pyc", "zz/tests/test_mod.pyc: a test folder"),
        ("zz/test/mod.pyc", "zz/test/mod.pyc: a test folder"),
        ("zz/_ext.so", "zz/_ext.so: left by a build"),
        ("zz/mod.pyi", "zz/mod.pyi: left by a build"),
        ("zz/mod.pyx", "zz/mod.pyx: left by a build"),
        ("zz/mod.c", "zz/mod.c: left by a build"),
        ("zz/", "zz/: a folder entry"),
    ],
)
def test_what_a_build_leaves_behind_is_named(tmp_path: Path, name: str, message: str) -> None:
    assert stdlib_zip.errors(_archive(tmp_path / "a.zip", [name])) == [message]


def test_source_rides_only_where_a_licence_asks_and_beside_its_bytecode(tmp_path: Path) -> None:
    kept = ["zzz_fpdf/__init__.py", "zzz_fpdf/__init__.pyc"]
    assert stdlib_zip.errors(_archive(tmp_path / "a.zip", kept), sources=("zzz_fpdf/",)) == []
    alone = ["zzz_fpdf/alone.py"]
    assert stdlib_zip.errors(_archive(tmp_path / "b.zip", alone), sources=("zzz_fpdf/",)) == [
        "zzz_fpdf/alone.py: source with no bytecode beside it"
    ]


def test_a_dist_info_holds_its_metadata_and_import_names_and_nothing_else(tmp_path: Path) -> None:
    extra = ["zz-1.0.dist-info/METADATA", "zz-1.0.dist-info/RECORD"]
    assert stdlib_zip.errors(_archive(tmp_path / "a.zip", extra)) == [
        "zz-1.0.dist-info/RECORD: not a file a dist-info keeps",
        "zz-1.0.dist-info/ has no top_level.txt",
    ]


def test_an_archive_without_its_folder_table_is_named(tmp_path: Path) -> None:
    assert stdlib_zip.errors(_archive(tmp_path / "a.zip", comment=b"")) == [
        "the archive's comment is not its folder table"
    ]


def test_the_built_standard_library_archive_keeps_its_shape() -> None:
    folder = require_staged_python_set()
    found = stdlib_zip.errors(folder / "python-stdlib.zip")
    assert found == [], "\n".join(found)
