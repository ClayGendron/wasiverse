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

from tests._fixtures import (
    GUESTS_DIR,
    REPO_ROOT,
    REQUIRE_BUILT_GUESTS,
    TEST_ARTIFACTS_DIR,
    absent,
    require_built_guest,
    require_staged_python_set,
)

SCRIPTS = REPO_ROOT / "scripts"
# The build runs its checks with scripts/ on PYTHONPATH; the test imports them the same way.
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from buildcheck import notices  # noqa: E402

# A MANIFEST of four packages, two of them named as their pins name them, and the one crate
# the set links into Rust's own notice. Every set links Rust, so every MANIFEST lists a crate.
MANIFEST = (
    "python 3.15.2\npackage numpy 2.5.4\npackage sqlite-autoconf 3540100\npackage tqdm 4.70.1\n"
    "package rust-std 1.100.0\nx-rust 1.100.0 panic=unwind\nx-rust-crate cfg-if 1.0.4 rust\n"
)


def _part(label: str, text: str) -> bytes:
    return f"==== {label} ====\n{text}\n\n".encode()


def _wheel() -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("tqdm/__init__.py", "")
    return out.getvalue()


# Each package's notice opens with a part naming the package and the version the set ships.
VERSIONS = {"numpy": "2.5.4", "sqlite": "3540100", "tqdm": "4.70.1", "rust": "1.100.0"}


def _python_notices() -> dict[str, bytes]:
    found = {
        f"{name}.txt": _part(f"{name} LICENSE", "Permission is granted.")
        for name in ("cpython", "numpy", "sqlite", "tqdm", "rust", "wasi-libc", "llvm-runtimes")
    }
    found["rust.txt"] += _part("cfg-if 1.0.4 LICENSE-MIT", "MIT")
    for name, version in VERSIONS.items():
        found[f"{name}.txt"] = _part(f"{name} {version}", "Its notices.") + found[f"{name}.txt"]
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


def test_a_notice_for_another_version_than_the_set_ships_is_named() -> None:
    found = _python_notices()
    found["numpy.txt"] = found["numpy.txt"].replace(
        b"==== numpy 2.5.4 ====", b"==== numpy 2.4.0 ===="
    )
    del found["sqlite.txt"]
    found["sqlite.txt"] = _part("sqlite LICENSE", "Permission is granted.")
    assert notices.python_notice_errors(found, MANIFEST) == [
        "numpy.txt is not numpy 2.5.4's notice: its first part is 'numpy 2.4.0'",
        "sqlite.txt is not sqlite 3540100's notice: its first part is 'sqlite LICENSE'",
    ]


@pytest.mark.parametrize(
    ("manifest", "error"),
    [
        ("python 3.15.2\n", "the MANIFEST lists no package"),
        (
            MANIFEST + "package scipy 1.18.1 extra\n",
            "MANIFEST line 8 is no package line: 'package scipy 1.18.1 extra'",
        ),
        (MANIFEST + "package scipy\n", "MANIFEST line 8 is no package line: 'package scipy'"),
    ],
)
def test_a_package_list_that_is_empty_or_unread_is_named(manifest: str, error: str) -> None:
    assert error in notices.python_notice_errors(_python_notices(), manifest)


# A set with a package of Rust, which links a crate into that package's notice.
RUST_MANIFEST = MANIFEST + "package pydantic-core 2.50.4\nx-rust-crate ahash 0.8.12 pydantic-core\n"


def _rust_notices() -> dict[str, bytes]:
    found = _python_notices()
    found["pydantic-core.txt"] = (
        _part("pydantic-core 2.50.4", "Its notices.")
        + _part("pydantic-core LICENSE", "MIT")
        + _part("ahash 0.8.12 LICENSE-MIT", "MIT")
    )
    return found


def test_each_crate_a_python_package_links_has_its_part_in_that_packages_notice() -> None:
    found = _rust_notices()
    assert notices.python_notice_errors(found, RUST_MANIFEST) == []
    found["pydantic-core.txt"] = found["pydantic-core.txt"].replace(
        b"==== ahash 0.8.12 LICENSE-MIT ====", b"==== ahash 0.8.11 LICENSE-MIT ===="
    )
    assert notices.python_notice_errors(found, RUST_MANIFEST) == [
        "pydantic-core.txt has no part for ahash 0.8.12, a crate it links"
    ]


@pytest.mark.parametrize("dropped", [("x-rust-crate",), ("x-rust-crate", "x-rust ")])
def test_a_set_that_lists_no_crate_is_named(dropped: tuple[str, ...]) -> None:
    """Every set links Rust's standard library, so a MANIFEST that lists no crate was written
    by a build that left the crates out, whether or not it kept its `x-rust` line."""
    manifest = "".join(
        line + "\n" for line in RUST_MANIFEST.splitlines() if not line.startswith(dropped)
    )
    assert notices.python_notice_errors(_rust_notices(), manifest) == [
        "the MANIFEST lists no crate, though every set links Rust"
    ]
    bad = RUST_MANIFEST + "x-rust-crate ahash 0.8.12\n"
    assert notices.python_notice_errors(_rust_notices(), bad) == [
        "MANIFEST line 10 is no crate line: 'x-rust-crate ahash 0.8.12'"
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


def _program_errors(found: dict[str, bytes], own: tuple[str, ...] = ("demo-LICENSE",)) -> list[str]:
    return notices.program_notice_errors(
        "demo", found, own=own, runtime=RUNTIME, rust_runtime=RUST_RUNTIME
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


def test_a_crate_of_this_project_needs_no_notice_and_every_other_crate_needs_its_own() -> None:
    found = _program(crates="wasiverse-demo 0.1.0: Apache-2.0\njaq-core 3.1.2: MIT\n")
    found["demo/jaq-LICENSE-MIT"] = b"terms"
    assert _program_errors(found) == ["crates/jaq-core-3.1.2/ holds no notice for jaq-core 3.1.2"]
    found["crates/jaq-core-3.1.2/LICENSE.txt"] = b"terms"
    assert _program_errors(found) == []


@pytest.mark.parametrize(
    "name",
    ["LICENSE-MIT", "MIT-LICENSE", "LICENCE.md", "COPYING", "UNLICENSE", "NOTICE", "COPYRIGHT"],
)
def test_a_crate_folder_needs_a_file_named_as_a_licence_or_a_notice(name: str) -> None:
    """A crate's README may say nothing of its licence, so it is no notice."""
    found = _program(crates="memchr 2.7.4: MIT\n")
    found["crates/memchr-2.7.4/README.md"] = b"about memchr"
    assert _program_errors(found) == ["crates/memchr-2.7.4/ holds no notice for memchr 2.7.4"]
    found[f"crates/memchr-2.7.4/{name}"] = b"terms"
    assert _program_errors(found) == []


def test_a_crate_that_names_its_licence_file_is_held_to_that_file() -> None:
    """A crate whose Cargo.toml names a licence file in place of an expression is listed with
    that file's path, and the file may take any name."""
    found = _program(crates="demo-terms 1.0.0: docs/TERMS.md\n")
    found["crates/demo-terms-1.0.0/README.md"] = b"about"
    assert _program_errors(found) == [
        "crates/demo-terms-1.0.0/ holds no notice for demo-terms 1.0.0"
    ]
    found["crates/demo-terms-1.0.0/TERMS.md"] = b"terms"
    assert _program_errors(found) == []


@pytest.mark.parametrize("listing", ["THIRD-PARTY-CRATES.txt", "CPAN-LICENSES.txt"])
def test_a_program_without_the_list_of_what_it_bundles_is_named(listing: str) -> None:
    found = _program()
    assert notices.program_notice_errors(
        "demo", found, own=("demo-LICENSE",), runtime=RUNTIME, rust_runtime=(), lists=(listing,)
    ) == [f"{listing} is missing: demo bundles what it lists"]
    found[listing] = b"# nothing listed\n"
    rust_runtime = RUST_RUNTIME if listing.startswith("THIRD") else ()
    found.update({f"runtime/{n}": b"terms" for n in rust_runtime})
    assert notices.program_notice_errors(
        "demo",
        found,
        own=("demo-LICENSE",),
        runtime=RUNTIME,
        rust_runtime=rust_runtime,
        lists=(listing,),
    ) == [f"{listing} lists nothing"]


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
# lists of what it bundles that it must carry: Rust's crates, or Perl's CPAN distributions. The
# release holds each program it built to the rule through the same table.
PROGRAMS = notices.PROGRAMS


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
        absent(
            "manifests/artifacts.toml names no notices file for python; "
            "the catalog the next release writes does",
            REQUIRE_BUILT_GUESTS,
        )
    assert shipped["python"] == "python-notices.zip"


@pytest.mark.parametrize("program", list(PROGRAMS))
def test_each_built_program_carries_a_notice_for_every_component(program: str) -> None:
    file, _ = PROGRAMS[program]
    require_built_guest(program, (file,))
    errors = notices.built_program_errors(program, GUESTS_DIR / file, REPO_ROOT / "guests")
    assert errors == [], "\n".join(errors)


def _packed(program: str, crates: dict[str, bytes], listed: str) -> bytes:
    """A notices zip laid out as the build packs one for `program`, with `crates` beside."""
    guests = REPO_ROOT / "guests"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for path in sorted((guests / "common" / "LICENSES").iterdir()):
            z.writestr(f"runtime/{path.name}", path.read_bytes())
        for path in sorted((guests / program / "LICENSES").iterdir()):
            z.writestr(f"{program}/{path.name}", path.read_bytes())
        for name, data in crates.items():
            z.writestr(name, data)
        z.writestr("THIRD-PARTY-CRATES.txt", "# crates\n" + listed)
    return out.getvalue()


def test_the_release_holds_each_program_it_built_to_the_rule(tmp_path: Path) -> None:
    """The release's own check of the programs it built, `guests/_verify_oracles.py`, runs the
    rule above. A notices zip that has each file its older check asked for, and still lacks a
    crate's notice, stops the release."""
    sys.path.insert(0, str(REPO_ROOT / "guests"))
    import _verify_oracles as oracles

    listed = "self_cell 1.3.0: Apache-2.0 (elected from Apache-2.0 OR GPL-2.0-only; zero GPL)\n"
    crates = {}
    for n in range(10):
        listed += f"demo{n} 1.0.0: MIT\n"
        crates[f"crates/demo{n}-1.0.0/LICENSE-MIT"] = b"terms"
    crates["crates/self_cell-1.3.0/README.md"] = b"about"
    zip_path = tmp_path / "jq-notices.zip"
    zip_path.write_bytes(_packed("jq", crates, listed))
    with pytest.raises(AssertionError, match=r"crates/self_cell-1\.3\.0/ holds no notice"):
        oracles.verify_notices_zip("jq", zip_path)
    crates["crates/self_cell-1.3.0/LICENSE-APACHE"] = b"terms"
    zip_path.write_bytes(_packed("jq", crates, listed))
    assert oracles.verify_notices_zip("jq", zip_path) == len(notices.read_notices(zip_path))


# What the build writes for the rules above: scripts/assemble_artifacts.py, read as the build
# runs it, with scripts/ on the path.


def _assembler():  # type: ignore[no-untyped-def]
    import assemble_artifacts

    return assemble_artifacts


def test_the_build_opens_each_package_notice_with_the_version_it_ships() -> None:
    build = _assembler()
    parts = [("numpy LICENSE.txt", b"terms")]
    opened = build.version_parts("numpy", parts)
    assert opened[0][0] == f"numpy {build.PACKAGES['numpy']}"
    assert opened[1:] == parts
    assert build.version_parts("rust", parts)[0][0] == f"rust {build.PACKAGES['rust-std']}"
    # A library no package line names keeps its notice as it is.
    assert build.version_parts("cpython", parts) == parts
    manifest = "".join(f"package {n} {v}\n" for n, v in build.PACKAGES.items())
    found = {
        f"{name}.txt": build.notice(build.version_parts(name, parts))
        for name, _ in notices.components(manifest)
    }
    assert not [e for e in notices.python_notice_errors(found, manifest) if "first part" in e]


def test_the_build_lists_each_crate_it_links_in_the_manifest() -> None:
    build = _assembler()
    lines = build.crate_lines()
    tables = {
        "pyo3": build.PYO3_CRATES,
        "pydantic-core": build.PYDANTIC_CORE_CRATES,
        "rpds-py": build.RPDS_PY_CRATES,
        "python-calamine": build.CALAMINE_CRATES,
        "rust": build.STD_CRATES,
    }
    # One line per crate, though a crate may have several licence files in its table.
    assert len(lines) == len(set(lines))
    assert set(lines) == {
        f"x-rust-crate {name} {version} {component}"
        for component, table in tables.items()
        for name, version, _ in table
    }
