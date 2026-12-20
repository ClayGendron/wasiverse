"""Every program the build ships carries the license notices of everything inside it.

The rule lives in the build's own checks, `scripts/buildcheck/notices.py`. The first tests hold
the rule on small notices made here. The last ones hold the built programs to it: the Python
program's set under `build/artifacts`, and every other program under `build/guests`. Each of
those skips where nothing is built, and fails where the environment says the build is there.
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
    TEST_ARTIFACTS_DIR,
    built_guests_required,
    require_built_guest,
    require_staged_python_set,
)

SCRIPTS = REPO_ROOT / "scripts"
# The build runs its checks with scripts/ on PYTHONPATH; the test imports them the same way.
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from buildcheck import notices  # noqa: E402

# A MANIFEST of three packages, one of them named as its pin names it.
MANIFEST = (
    "python 3.15.2\npackage numpy 2.5.4\npackage sqlite-autoconf 3540100\npackage tqdm 4.70.1\n"
)


def _part(label: str, text: str) -> bytes:
    return f"==== {label} ====\n{text}\n\n".encode()


def _wheel() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("tqdm/__init__.py", "")
    return out.getvalue()


def _python_notices() -> dict[str, bytes]:
    found = {
        f"{name}.txt": _part(f"{name} LICENSE", "Permission is granted.")
        for name in ("cpython", "numpy", "sqlite", "tqdm", "wasi-libc", "llvm-runtimes")
    }
    for name, words in notices.VENDORED.items():
        if f"{name}.txt" in found:
            found[f"{name}.txt"] += b"".join(_part(w, w) for w in words)
    found["tqdm-4.70.1-source.whl"] = _wheel()
    return found


def test_notices_for_every_listed_package_and_linked_library_pass() -> None:
    assert notices.python_notice_errors(_python_notices(), MANIFEST) == []


def test_a_package_the_manifest_lists_without_its_notice_is_named() -> None:
    found = _python_notices()
    del found["numpy.txt"]
    assert notices.python_notice_errors(found, MANIFEST) == ["numpy.txt is missing"]


def test_a_package_is_found_under_the_name_its_notice_takes() -> None:
    found = _python_notices()
    found["sqlite-autoconf.txt"] = found.pop("sqlite.txt")
    assert notices.python_notice_errors(found, MANIFEST) == ["sqlite.txt is missing"]


@pytest.mark.parametrize("name", ["cpython", "wasi-libc", "llvm-runtimes"])
def test_a_linked_library_no_package_line_names_still_needs_its_notice(name: str) -> None:
    found = _python_notices()
    del found[f"{name}.txt"]
    assert notices.python_notice_errors(found, MANIFEST) == [f"{name}.txt is missing"]


def test_an_empty_notice_or_one_without_its_part_headers_is_named() -> None:
    found = _python_notices()
    found["numpy.txt"] = b""
    found["sqlite.txt"] = b"Permission is granted.\n"
    assert notices.python_notice_errors(found, MANIFEST) == [
        "numpy.txt is empty",
        "sqlite.txt has no part header",
    ]


def test_a_vendored_licence_left_out_of_its_packages_notice_is_named() -> None:
    found = _python_notices()
    found["cpython.txt"] = found["cpython.txt"].replace(b"HACL* Contributors", b"")
    assert notices.python_notice_errors(found, MANIFEST) == [
        "cpython.txt lacks 'HACL* Contributors'"
    ]


def test_tqdm_ships_its_source_beside_its_notice() -> None:
    found = _python_notices()
    del found["tqdm-4.70.1-source.whl"]
    assert notices.python_notice_errors(found, MANIFEST) == [
        "tqdm-4.70.1-source.whl is missing: tqdm's licence asks for its source"
    ]
    found["tqdm-4.70.1-source.whl"] = b"not a wheel"
    assert notices.python_notice_errors(found, MANIFEST) == [
        "tqdm-4.70.1-source.whl holds no tqdm/__init__.py"
    ]


def test_notices_are_read_from_a_folder_or_an_archive(tmp_path: Path) -> None:
    folder = tmp_path / "LICENSES"
    folder.mkdir()
    (folder / "a.txt").write_bytes(b"A")
    archive = tmp_path / "n.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("a.txt", b"A")
    assert notices.read_notices(folder) == notices.read_notices(archive) == {"a.txt": b"A"}


RUNTIME = ("wasi-libc-LICENSE", "llvm-compiler-rt-LICENSE.TXT")
RUST_RUNTIME = ("rust-std-LICENSE-MIT.txt",)


def _program(crates: str = "", cpan: str = "") -> dict[str, bytes]:
    found = {f"runtime/{n}": b"terms" for n in RUNTIME}
    found["demo/demo-LICENSE"] = b"terms"
    if crates:
        found.update({f"runtime/{n}": b"terms" for n in RUST_RUNTIME})
        found["THIRD-PARTY-CRATES.txt"] = ("# crates\n" + crates).encode()
    if cpan:
        found["CPAN-LICENSES.txt"] = ("# dists\n" + cpan).encode()
    return found


def _program_errors(
    found: dict[str, bytes],
    own: tuple[str, ...] = ("demo-LICENSE",),
    elsewhere: dict[str, str] | None = None,
) -> list[str]:
    return notices.program_notice_errors(
        "demo", found, own=own, runtime=RUNTIME, rust_runtime=RUST_RUNTIME, elsewhere=elsewhere
    )


def test_a_program_with_its_runtime_and_own_notices_passes() -> None:
    assert _program_errors(_program()) == []


def test_a_program_missing_a_runtime_or_its_own_notice_is_named() -> None:
    found = _program()
    del found["runtime/wasi-libc-LICENSE"]
    del found["demo/demo-LICENSE"]
    assert _program_errors(found) == [
        "runtime/wasi-libc-LICENSE is missing",
        "demo/demo-LICENSE is missing",
    ]


def test_each_crate_a_rust_program_lists_needs_its_notice() -> None:
    found = _program(crates="memchr 2.7.4: MIT OR Unlicense\nbstr 1.12.0: MIT OR Apache-2.0\n")
    found["crates/memchr-2.7.4/LICENSE-MIT"] = b"terms"
    assert _program_errors(found) == ["crates/bstr-1.12.0/ holds no notice for bstr 1.12.0"]


def test_a_rust_program_needs_rusts_own_notices() -> None:
    found = _program(crates="memchr 2.7.4: MIT\n")
    found["crates/memchr-2.7.4/LICENSE-MIT"] = b"terms"
    del found["runtime/rust-std-LICENSE-MIT.txt"]
    assert _program_errors(found) == ["runtime/rust-std-LICENSE-MIT.txt is missing"]


def test_a_crate_of_this_project_or_one_whose_licence_ships_elsewhere_needs_no_crate_notice() -> (
    None
):
    found = _program(crates="wasiverse-demo 0.1.0: Apache-2.0\njaq-core 3.1.2: MIT\n")
    assert _program_errors(found, elsewhere={"jaq": "demo/demo-LICENSE"}) == []
    del found["demo/demo-LICENSE"]
    assert _program_errors(found, own=(), elsewhere={"jaq": "demo/jaq-LICENSE"}) == [
        "demo/jaq-LICENSE is missing: jaq-core 3.1.2's licence is meant to be there"
    ]


def test_each_cpan_distribution_a_program_bundles_needs_its_notice() -> None:
    found = _program(cpan="Text-CSV-2.06.tar.gz: Artistic\nText-CSV_XS-1.65.tgz: Artistic\n")
    found["cpan/Text-CSV-2.06/LICENSE"] = b"terms"
    assert _program_errors(found) == ["cpan/Text-CSV_XS-1.65/ holds no notice"]


# The built programs.


def _notices_of_the_python_set() -> dict[str, bytes]:
    folder = require_staged_python_set()
    for where in (folder / "LICENSES", folder / "python-notices.zip"):
        if where.exists():
            return notices.read_notices(where)
    pytest.fail(f"{folder}: the Python set has neither LICENSES/ nor python-notices.zip")


def test_the_python_set_carries_a_notice_for_every_component() -> None:
    found = _notices_of_the_python_set()
    manifest = (TEST_ARTIFACTS_DIR / "MANIFEST").read_text(encoding="utf-8")
    assert notices.python_notice_errors(found, manifest) == []


# Each program other than Python, by its folder under guests/, with its notices file and the
# crates whose licence ships in the program's own folder instead of under crates/.
PROGRAMS = {
    "awk": ("awk-notices.zip", {}),
    "jq": ("jq-notices.zip", {"jaq": "jq/jaq-LICENSE-MIT"}),
    "js": ("js-notices.zip", {}),
    "perl": ("perl-notices.zip", {}),
    "rg": ("rg-notices.zip", {}),
    "sed": ("sed-notices.zip", {}),
    "sqlite3": ("sqlite3-notices.zip", {}),
    "utils": ("wasiverse-utils-notices.zip", {}),
}
COMMON = REPO_ROOT / "guests" / "common" / "LICENSES"


def _common(rust: bool) -> tuple[str, ...]:
    names = sorted(p.name for p in COMMON.iterdir() if p.is_file())
    return tuple(n for n in names if n.startswith("rust-std-") == rust)


def _catalog_notices() -> dict[str, str]:
    """Each program's notices file, as the catalog names it."""
    import tomllib

    catalog = tomllib.loads((REPO_ROOT / "manifests" / "artifacts.toml").read_text("utf-8"))
    return {
        p["name"]: Path(f["local_path"]).name
        for p in catalog["programs"]
        for f in p["files"]
        if f["role"] == "notices"
    }


def test_the_programs_are_the_catalogs() -> None:
    shipped = _catalog_notices()
    # Python's is held by the test below.
    shipped.pop("python", None)
    assert shipped == {name: file for name, (file, _) in PROGRAMS.items()}


def test_the_catalog_names_the_python_sets_notices() -> None:
    """An install fetches a program's notices only when the catalog names them. A release writes
    the catalog from the files it built, and the committed one dates from such a run. One written
    before the release packed Python's notices lacks their row: it skips here, naming that, and
    fails where `WASIVERSE_REQUIRE_BUILT_GUESTS` says the release's own catalog is in place."""
    shipped = _catalog_notices()
    if "python" not in shipped:
        reason = (
            "manifests/artifacts.toml names no notices file for python; "
            "the catalog the next release writes does"
        )
        if built_guests_required():
            pytest.fail(reason, pytrace=False)
        pytest.skip(reason)
    assert shipped["python"] == "python-notices.zip"


@pytest.mark.parametrize("program", list(PROGRAMS))
def test_each_built_program_carries_a_notice_for_every_component(program: str) -> None:
    file, elsewhere = PROGRAMS[program]
    require_built_guest(program, (file,))
    own = sorted(p.name for p in (REPO_ROOT / "guests" / program / "LICENSES").iterdir())
    found = notices.read_notices(GUESTS_DIR / file)
    errors = notices.program_notice_errors(
        program,
        found,
        own=tuple(own),
        runtime=_common(rust=False),
        rust_runtime=_common(rust=True),
        elsewhere=elsewhere,
    )
    assert errors == [], "\n".join(errors)
