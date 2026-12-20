"""Unit and command-line tests for ``release/check_glibc_floor.py``.

Every ELF file here is built in memory from a few bytes: a header, a string table and a
version-needs section, which is all the check reads. No built artifact is carried, and no outside
tool (readelf, objdump) is needed, so the tests run on every system pytest runs on.
"""

from __future__ import annotations

import importlib.util
import os
import struct
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "release" / "check_glibc_floor.py"
X86_64 = 62
AARCH64 = 183


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_glibc_floor", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


CHECK = _load()


def elf(
    needs: dict[str, list[str]] | None,
    *,
    machine: int = X86_64,
    wide: bool = True,
    order: str = "<",
    libraries: list[str] | None = None,
) -> bytes:
    """An ELF file whose version-needs section names, per library, the versions given.

    ``None`` makes a file with no version-needs section at all. Its dynamic section names the
    libraries given, or else the libraries of ``needs``; a file with neither has no dynamic
    section, as a static file has none.
    """
    strings = bytearray(b"\0")

    def intern(text: str) -> int:
        at = len(strings)
        strings.extend(text.encode() + b"\0")
        return at

    entries = list((needs or {}).items())
    verneed = bytearray()
    for index, (library, versions) in enumerate(entries):
        last = index == len(entries) - 1
        aux_size = 16 * len(versions)
        verneed += struct.pack(
            order + "HHIII", 1, len(versions), intern(library), 16, 0 if last else 16 + aux_size
        )
        for position, version in enumerate(versions):
            step = 0 if position == len(versions) - 1 else 16
            verneed += struct.pack(order + "IHHII", 0, 0, 0, intern(version), step)

    linked = list(needs or {}) if libraries is None else libraries
    dynamic = bytearray()
    for library in linked:
        dynamic += struct.pack(order + ("qQ" if wide else "iI"), 1, intern(library))
    if linked:
        dynamic += struct.pack(order + ("qQ" if wide else "iI"), 0, 0)

    header_size = 64 if wide else 52
    strings_at = header_size
    verneed_at = strings_at + len(strings)
    dynamic_at = verneed_at + len(verneed)
    sections_at = dynamic_at + len(dynamic)
    section_size = 64 if wide else 40
    count = 2 + (needs is not None) + bool(linked)

    def section(kind: int, offset: int, size: int, link: int, info: int) -> bytes:
        if wide:
            return struct.pack(order + "IIQQQQIIQQ", 0, kind, 0, 0, offset, size, link, info, 1, 0)
        return struct.pack(order + "IIIIIIIIII", 0, kind, 0, 0, offset, size, link, info, 1, 0)

    table = section(0, 0, 0, 0, 0) + section(3, strings_at, len(strings), 0, 0)
    if needs is not None:
        table += section(0x6FFFFFFE, verneed_at, len(verneed), 1, len(entries))
    if linked:
        table += section(6, dynamic_at, len(dynamic), 1, 0)
    ident = b"\x7fELF" + bytes([2 if wide else 1, 1 if order == "<" else 2, 1]) + bytes(9)
    if wide:
        rest = struct.pack(
            order + "HHIQQQIHHHHHH",
            3, machine, 1, 0, 0, sections_at, 0, header_size, 56, 0, section_size, count, 0,
        )  # fmt: skip
    else:
        rest = struct.pack(
            order + "HHIIIIIHHHHHH",
            3, machine, 1, 0, 0, sections_at, 0, header_size, 32, 0, section_size, count, 0,
        )  # fmt: skip
    return ident + rest + bytes(strings) + bytes(verneed) + bytes(dynamic) + table


AT_FLOOR = {"libc.so.6": ["GLIBC_2.2.5", "GLIBC_2.17", "GLIBC_2.28"], "libm.so.6": ["GLIBC_2.27"]}
# The runner's own glibc, which an ordinary build on ubuntu-24.04 links against.
ABOVE = {"libc.so.6": ["GLIBC_2.17", "GLIBC_2.39"], "libpthread.so.0": ["GLIBC_2.2.5"]}


def _run(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *map(str, args)],
        capture_output=True,
        text=True,
        check=False,
    )


def _wheel(tmp: Path, name: str, members: dict[str, bytes]) -> Path:
    path = tmp / name
    with zipfile.ZipFile(path, "w") as zf:
        for member, data in members.items():
            zf.writestr(member, data)
    return path


def test_reads_every_glibc_version_and_every_needed_library() -> None:
    needs = CHECK.read_needs(elf(ABOVE))
    assert needs.machine == X86_64
    assert needs.versions == {(2, 2, 5), (2, 17), (2, 39)}
    assert needs.newest == (2, 39)
    assert needs.libraries == ("libc.so.6", "libpthread.so.0")


DT_RELR = {"libc.so.6": ["GLIBC_2.2.5", "GLIBC_ABI_DT_RELR"]}


def test_glibc_abi_dt_relr_counts_as_glibc_2_36_and_is_named(tmp_path: Path) -> None:
    path = tmp_path / "packed"
    path.write_bytes(elf(DT_RELR))
    proc = _run(path)
    assert proc.returncode == 1
    assert proc.stdout == (
        f"FAIL {path}: needs GLIBC_ABI_DT_RELR (glibc 2.36), above the floor 2.28\n"
    )
    proc = _run("--floor", "2.36", path)
    assert proc.returncode == 0, proc.stdout
    assert proc.stdout == f"OK {path}: newest GLIBC_ABI_DT_RELR (glibc 2.36)\n"


@pytest.mark.parametrize("name", ["GLIBC_PRIVATE", "GLIBC_ABI_SOMETHING_NEW"])
def test_a_glibc_version_name_that_is_not_a_number_is_refused(tmp_path: Path, name: str) -> None:
    path = tmp_path / "private"
    path.write_bytes(elf({"libc.so.6": ["GLIBC_2.17", name]}))
    proc = _run(path)
    assert proc.returncode == 1
    assert proc.stdout == f"FAIL {path}: needs {name}, a glibc version this script cannot place\n"


@pytest.mark.parametrize("library", ["libgcc_s.so.1", "libstdc++.so.6", "libz.so.1"])
def test_a_file_linking_a_library_outside_glibc_is_refused(tmp_path: Path, library: str) -> None:
    path = tmp_path / "leaning"
    path.write_bytes(elf(AT_FLOOR, libraries=["libc.so.6", library]))
    proc = _run(path)
    assert proc.returncode == 1
    assert proc.stdout == f"FAIL {path}: links {library}, which is not glibc's own\n"


def test_a_dynamically_linked_musl_file_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "musl-dynamic"
    path.write_bytes(elf(None, libraries=["libc.so"]))
    proc = _run(path)
    assert proc.returncode == 1
    assert proc.stdout == f"FAIL {path}: links libc.so, which is not glibc's own\n"


def test_a_file_linking_glibc_without_naming_a_version_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "unversioned"
    path.write_bytes(elf(None, libraries=["libc.so.6"]))
    proc = _run(path)
    assert proc.returncode == 1
    assert "names no glibc version" in proc.stdout


@pytest.mark.parametrize(
    "loader", ["ld-linux-x86-64.so.2", "ld-linux-aarch64.so.1", "ld64.so.2", "ld-linux.so.2"]
)
def test_every_glibc_library_and_loader_is_allowed(tmp_path: Path, loader: str) -> None:
    own = ["libc.so.6", "libm.so.6", "libpthread.so.0", "libdl.so.2", "librt.so.1"]
    own += ["libutil.so.1", "libresolv.so.2", loader]
    path = tmp_path / "glibc-only"
    path.write_bytes(elf(AT_FLOOR, libraries=own))
    assert _run(path).returncode == 0


def test_an_ordinary_build_fails_for_every_reason_it_has(tmp_path: Path) -> None:
    path = tmp_path / "ordinary"
    path.write_bytes(elf(ABOVE, libraries=["libgcc_s.so.1", "libc.so.6"]))
    proc = _run(path)
    assert proc.returncode == 1
    assert proc.stdout == (
        f"FAIL {path}: links libgcc_s.so.1, which is not glibc's own; "
        "needs GLIBC_2.39, above the floor 2.28\n"
    )


@pytest.mark.parametrize(("wide", "order"), [(True, "<"), (False, ">"), (False, "<")])
def test_reads_32_bit_and_big_endian_files(wide: bool, order: str) -> None:
    needs = CHECK.read_needs(elf(AT_FLOOR, machine=AARCH64, wide=wide, order=order))
    assert needs.machine == AARCH64
    assert needs.newest == (2, 28)
    assert needs.libraries == ("libc.so.6", "libm.so.6")


def test_a_file_at_the_floor_passes(tmp_path: Path) -> None:
    path = tmp_path / "wasiverse-linux-x86_64"
    path.write_bytes(elf(AT_FLOOR))
    proc = _run(path)
    assert proc.returncode == 0, proc.stdout
    assert proc.stdout == f"OK {path}: newest GLIBC_2.28\n"


def test_a_file_linked_against_the_runners_glibc_fails_naming_file_and_version(
    tmp_path: Path,
) -> None:
    path = tmp_path / "wasiverse-linux-x86_64.node"
    path.write_bytes(elf(ABOVE))
    proc = _run(path)
    assert proc.returncode == 1
    assert proc.stdout == f"FAIL {path}: needs GLIBC_2.39, above the floor 2.28\n"


def test_the_floor_is_a_parameter(tmp_path: Path) -> None:
    path = tmp_path / "addon.node"
    path.write_bytes(elf(AT_FLOOR))
    assert _run("--floor", "2.27", path).returncode == 1
    assert _run("--floor", "2.28", path).returncode == 0


def test_a_static_file_needs_no_glibc_and_passes(tmp_path: Path) -> None:
    path = tmp_path / "wasiverse-linux-x86_64-musl"
    path.write_bytes(elf(None))
    proc = _run(path)
    assert proc.returncode == 0
    assert proc.stdout == f"OK {path}: needs no glibc\n"


@pytest.mark.parametrize(
    "data",
    [b"", b"MZ\x90\x00 a Windows file", b"#!/bin/sh\necho hi\n", b"\x7fELF\x02"],
    ids=["empty", "pe", "script", "truncated"],
)
def test_a_file_that_is_not_a_readable_elf_file_is_refused(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "wasiverse.exe"
    path.write_bytes(data)
    proc = _run(path)
    assert proc.returncode == 1
    assert proc.stdout.startswith(f"FAIL {path}: ")


def test_a_file_without_section_headers_is_refused_not_passed(tmp_path: Path) -> None:
    data = bytearray(elf(AT_FLOOR))
    data[40:48] = bytes(8)  # no section header table: the needs cannot be read
    path = tmp_path / "stripped"
    path.write_bytes(bytes(data))
    proc = _run(path)
    assert proc.returncode == 1
    assert "no section headers" in proc.stdout


def test_a_missing_file_is_refused(tmp_path: Path) -> None:
    proc = _run(tmp_path / "absent")
    assert proc.returncode == 1
    assert proc.stdout.startswith("FAIL ")


def test_every_file_is_reported_and_one_failure_fails_the_run(tmp_path: Path) -> None:
    good = tmp_path / "good"
    bad = tmp_path / "bad"
    good.write_bytes(elf(AT_FLOOR))
    bad.write_bytes(elf(ABOVE))
    proc = _run(good, bad)
    assert proc.returncode == 1
    assert proc.stdout.splitlines() == [
        f"OK {good}: newest GLIBC_2.28",
        f"FAIL {bad}: needs GLIBC_2.39, above the floor 2.28",
    ]


WHEEL = "wasiverse-0.1.0-cp311-abi3-{}.whl"
LIBRARY = "wasiverse/_wasiverse.abi3.so"


def test_a_wheel_tagged_at_the_floor_with_its_library_under_it_passes(tmp_path: Path) -> None:
    path = _wheel(tmp_path, WHEEL.format("manylinux_2_28_x86_64"), {LIBRARY: elf(AT_FLOOR)})
    proc = _run(path)
    assert proc.returncode == 0, proc.stdout
    assert proc.stdout == f"OK {path}: tag claims 2.28; {LIBRARY} newest GLIBC_2.28\n"


def test_a_wheel_whose_tag_claims_less_than_its_library_needs_fails(tmp_path: Path) -> None:
    older = {"libc.so.6": ["GLIBC_2.14", "GLIBC_2.17"]}
    tag = "manylinux_2_17_x86_64.manylinux2014_x86_64"
    path = _wheel(tmp_path, WHEEL.format(tag), {LIBRARY: elf(older)})
    assert _run(path).returncode == 0
    path = _wheel(tmp_path, WHEEL.format(tag), {LIBRARY: elf(AT_FLOOR)})
    proc = _run(path)
    assert proc.returncode == 1
    assert proc.stdout == f"FAIL {path}: {LIBRARY} needs GLIBC_2.28 but the tag claims 2.17\n"


def test_a_wheel_tagged_at_the_floor_with_a_library_above_it_fails(tmp_path: Path) -> None:
    path = _wheel(tmp_path, WHEEL.format("manylinux_2_28_x86_64"), {LIBRARY: elf(ABOVE)})
    proc = _run(path)
    assert proc.returncode == 1
    assert "needs GLIBC_2.39 but the tag claims 2.28" in proc.stdout


def test_a_wheel_tagged_above_the_floor_fails_even_when_its_tag_is_honest(tmp_path: Path) -> None:
    path = _wheel(tmp_path, WHEEL.format("manylinux_2_39_x86_64"), {LIBRARY: elf(ABOVE)})
    proc = _run(path)
    assert proc.returncode == 1
    assert "its tag claims glibc 2.39, above the floor 2.28" in proc.stdout


def test_a_wheel_whose_library_is_for_another_machine_fails(tmp_path: Path) -> None:
    library = elf(AT_FLOOR, machine=AARCH64)
    path = _wheel(tmp_path, WHEEL.format("manylinux_2_28_x86_64"), {LIBRARY: library})
    proc = _run(path)
    assert proc.returncode == 1
    assert "is ELF machine 183, not the tag's x86_64" in proc.stdout


@pytest.mark.parametrize(
    "tag", ["linux_x86_64", "musllinux_1_2_x86_64", "macosx_11_0_arm64", "win_amd64"]
)
def test_a_wheel_whose_tag_names_no_glibc_is_refused(tmp_path: Path, tag: str) -> None:
    path = _wheel(tmp_path, WHEEL.format(tag), {LIBRARY: elf(AT_FLOOR)})
    proc = _run(path)
    assert proc.returncode == 1
    assert f"the platform tag {tag} names no glibc" in proc.stdout


def test_a_missing_wheel_or_a_folder_is_one_fail_line_and_later_files_are_checked(
    tmp_path: Path,
) -> None:
    missing = tmp_path / WHEEL.format("manylinux_2_28_x86_64")
    folder = tmp_path / WHEEL.format("manylinux_2_28_aarch64")
    folder.mkdir()
    good = tmp_path / "good"
    good.write_bytes(elf(AT_FLOOR))
    proc = _run(missing, folder, good)
    assert proc.returncode == 1
    assert proc.stderr == ""
    lines = proc.stdout.splitlines()
    assert [line.split(":", 1)[0] for line in lines] == [
        f"FAIL {missing}",
        f"FAIL {folder}",
        f"OK {good}",
    ]
    assert all("cannot be read" in line for line in lines[:2])


def test_a_wheel_whose_library_links_outside_glibc_fails(tmp_path: Path) -> None:
    library = elf(AT_FLOOR, libraries=["libc.so.6", "libstdc++.so.6"])
    path = _wheel(tmp_path, WHEEL.format("manylinux_2_28_x86_64"), {LIBRARY: library})
    proc = _run(path)
    assert proc.returncode == 1
    assert f"{LIBRARY} links libstdc++.so.6, which is not glibc's own" in proc.stdout


def test_a_wheel_without_a_library_or_not_a_zip_is_refused(tmp_path: Path) -> None:
    empty = _wheel(tmp_path, WHEEL.format("manylinux_2_28_x86_64"), {"wasiverse/__init__.py": b""})
    assert "holds no library" in _run(empty).stdout
    broken = tmp_path / WHEEL.format("manylinux_2_28_aarch64")
    broken.write_bytes(b"not a zip")
    proc = _run(broken)
    assert proc.returncode == 1
    assert "not a zip file" in proc.stdout


def test_a_wheel_holding_a_library_that_is_not_elf_is_refused(tmp_path: Path) -> None:
    path = _wheel(tmp_path, WHEEL.format("manylinux_2_28_x86_64"), {LIBRARY: b"MZ"})
    proc = _run(path)
    assert proc.returncode == 1
    assert "not an ELF file" in proc.stdout


@pytest.mark.skipif(
    not (sys.platform.startswith("linux") and os.path.exists("/bin/sh")),
    reason="needs a Linux system's own shell to read",
)
def test_reads_this_systems_own_shell() -> None:
    needs = CHECK.read_needs(Path(os.path.realpath("/bin/sh")).read_bytes())
    libc = os.confstr("CS_GNU_LIBC_VERSION") or ""
    if libc.startswith("glibc "):
        assert needs.newest is not None
        assert needs.newest <= CHECK.parse_version(libc.split()[1])


WORKFLOWS = REPO_ROOT / ".github" / "workflows"


def _matrix_rows(workflow: str) -> list[str]:
    """The text of each row of the host build's matrix, one string per row."""
    rows = workflow.split("  build-runners:", 1)[1].split("    steps:", 1)[0]
    return rows.split("          - platform: ")[1:]


def release_floor_problems(workflow: str) -> list[str]:
    """What keeps the release from building and checking its glibc files at the floor."""
    problems = []
    for row in _matrix_rows(workflow):
        name = row.split("\n", 1)[0]
        glibc = "-unknown-linux-gnu\n" in row
        if glibc != ('glibc_floor: "2.28"' in row):
            problems.append(f"{name}: glibc_floor is set on a row that is not glibc, or missing")
    floor_target = '--target "${RUST_TARGET}.${GLIBC_FLOOR}"'
    for needed in (
        f"cargo zigbuild --release --locked {floor_target} -p wasiverse",
        f"cargo zigbuild -p wasiverse-node --release --locked {floor_target}",
        '--compatibility "manylinux_${GLIBC_FLOOR//./_}" --zig',
        "--require-hashes -r release/linker.txt",
        'release/check_glibc_floor.py --floor "$GLIBC_FLOOR"',
    ):
        if needed not in workflow:
            problems.append(f"missing: {needed}")
    jobs = workflow.split("\n  build-runners:", 1)[1].split("\n  verify-w3-live", 1)[0]
    check = jobs.find("release/check_glibc_floor.py")
    if check < 0 or check > jobs.find("Upload Stage 2 runner artifacts"):
        problems.append("the floor is not checked before the upload")
    return problems


def test_the_release_builds_and_checks_both_glibc_rows_at_the_floor() -> None:
    workflow = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert release_floor_problems(workflow) == []


def test_the_pull_request_wheel_is_built_and_checked_at_the_floor() -> None:
    workflow = (WORKFLOWS / "wasiverse-ci.yml").read_text(encoding="utf-8")
    job = workflow.split("\n  python-binding:", 1)[1].split("\n  node-binding:", 1)[0]
    assert "--require-hashes -r release/linker.txt" in job
    assert "--compatibility manylinux_2_28 --zig" in job
    built, checked, tested = (
        job.find("maturin build"),
        job.find("release/check_glibc_floor.py --floor 2.28 build/wheels/wasiverse-*.whl"),
        job.find("pytest tests_wasiverse/"),
    )
    assert 0 <= built < checked < tested


def _system_libc() -> Path | None:
    for folder in ("/usr/lib/x86_64-linux-gnu", "/usr/lib/aarch64-linux-gnu", "/lib64", "/usr/lib"):
        candidate = Path(folder) / "libc.so.6"
        if candidate.is_file():
            return candidate
    return None


@pytest.mark.skipif(_system_libc() is None, reason="no glibc libc.so.6 on this system")
def test_this_systems_own_libc_does_not_pass_the_floor() -> None:
    proc = _run(_system_libc())
    assert proc.returncode == 1, proc.stdout
    assert not proc.stdout.startswith("OK ")
