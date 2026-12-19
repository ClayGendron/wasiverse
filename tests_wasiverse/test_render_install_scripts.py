"""The renderer writes a release's version and archive digests into the two install scripts and
changes nothing else; it refuses sums that lack an archive a script installs."""

from __future__ import annotations

import hashlib
from pathlib import Path
from types import ModuleType

import pytest

from tests_wasiverse._fixtures import REPO_ROOT
from tests_wasiverse.test_release_archives import load

TEMPLATES = REPO_ROOT / "release" / "install"
VERSION = "1.2.3"


def archives() -> ModuleType:
    return load(REPO_ROOT / "release" / "archives.py", "archives")


def renderer() -> ModuleType:
    return load(REPO_ROOT / "release" / "render_install_scripts.py", "render_install_scripts")


def made_up_sums(version: str = VERSION, leave_out: str = "") -> str:
    """ARCHIVE_SHA256SUMS of a made-up release: every archive and bare binary, real digests of
    made-up bytes."""
    a = archives()
    names = [a.archive_name(version, t) for t in a.TARGETS]
    names += [a.binary_name(version, t) for t in a.TARGETS]
    lines = [
        f"{hashlib.sha256(f'made-up {n}'.encode()).hexdigest()}  {n}\n"
        for n in sorted(names)
        if n != leave_out
    ]
    return "".join(lines)


def outside_block(text: str) -> list[str]:
    r = renderer()
    begin, end = r.data_block(text, "")
    lines = text.split("\n")
    return lines[: begin + 1] + lines[end:]


def inside_block(text: str) -> list[str]:
    begin, end = renderer().data_block(text, "")
    return text.split("\n")[begin + 1 : end]


@pytest.mark.parametrize(
    ("script", "windows"), [("install.sh", False), ("install.ps1", True)], ids=["sh", "ps1"]
)
def test_rendering_writes_the_release_and_changes_nothing_else(
    tmp_path: Path, script: str, windows: bool
) -> None:
    a = archives()
    sums_file = tmp_path / "ARCHIVE_SHA256SUMS"
    sums_file.write_text(made_up_sums())
    assert renderer().main([VERSION, str(sums_file), str(tmp_path / "out")]) == 0
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == ["install.ps1", "install.sh"]
    template = (TEMPLATES / script).read_text(encoding="utf-8")
    rendered = (tmp_path / "out" / script).read_text(encoding="utf-8")

    # Outside the release-data block, the rendered script is the template, line for line.
    assert outside_block(rendered) == outside_block(template)
    # Inside it, the template names no release, and the rendered script names this one and
    # each archive it installs with its digest, in the order the archive names are listed.
    sums = a.read_sums(made_up_sums())
    names = [a.archive_name(VERSION, t) for t in a.TARGETS if a.is_windows(t) == windows]
    assert len(names) == (2 if windows else 6)
    listing = [f"{sums[n]}  {n}" for n in names]
    if windows:
        assert [line.strip() for line in inside_block(template)] == [
            "$OwnVersion = ''",
            "$OwnSums = ''",
        ]
        assert inside_block(rendered) == [
            f"    $OwnVersion = '{VERSION}'",
            "    $OwnSums = '",
            *listing,
            "'",
        ]
    else:
        assert [line.strip() for line in inside_block(template)] == [
            "own_version=''",
            "own_sums=''",
        ]
        assert inside_block(rendered) == [
            f"    own_version='{VERSION}'",
            "    own_sums='",
            *listing,
            "'",
        ]


def test_sums_missing_an_archive_are_refused(tmp_path: Path) -> None:
    a = archives()
    for target in ("aarch64-unknown-linux-musl", "aarch64-pc-windows-msvc"):
        name = a.archive_name(VERSION, target)
        sums_file = tmp_path / "ARCHIVE_SHA256SUMS"
        sums_file.write_text(made_up_sums(leave_out=name))
        out = tmp_path / "out"
        assert renderer().main([VERSION, str(sums_file), str(out)]) == 1
        assert not out.exists()


def test_a_rendered_script_is_not_rendered_again(tmp_path: Path) -> None:
    r = renderer()
    once = r.render((TEMPLATES / "install.sh").read_text(), "install.sh", VERSION, [])
    with pytest.raises(r.RenderError):
        r.render(once, "install.sh", VERSION, [])


def test_the_scripts_name_the_archives_as_the_release_does() -> None:
    a = archives()
    ps1 = (TEMPLATES / "install.ps1").read_text(encoding="utf-8")
    sh = (TEMPLATES / "install.sh").read_text(encoding="utf-8")
    # Each script spells an archive's name in one place, from the version and the target.
    assert '$archive = "wasiverse-$Version-$target.zip"' in ps1
    assert 'archive="wasiverse-$version-$target.tar.gz"' in sh
    windows = [t for t in a.TARGETS if a.is_windows(t)]
    for target in windows:
        assert f"$target = '{target}'" in ps1
    assert a.archive_name("1.0", windows[0]) == f"wasiverse-1.0-{windows[0]}.zip"


@pytest.mark.parametrize(
    ("version", "sums"),
    [
        ("1'; id; '", []),
        ("1.2.3\nid", []),
        (VERSION, [("wasiverse-1.2.3-x'.tar.gz", "0" * 64)]),
        (VERSION, [("wasiverse-1.2.3-x\n.tar.gz", "0" * 64)]),
        (VERSION, [("wasiverse-1.2.3-x.tar.gz", "0" * 63 + "'")]),
    ],
)
def test_render_refuses_a_value_that_would_leave_its_quotes(
    version: str, sums: list[tuple[str, str]]
) -> None:
    r = renderer()
    for script in ("install.sh", "install.ps1"):
        with pytest.raises(r.RenderError):
            r.render((TEMPLATES / script).read_text(), script, version, sums)
