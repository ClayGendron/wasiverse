"""The Homebrew, winget and Scoop manifests of a made-up release equal the committed expected
files; each names every archive its platforms need with its digest, under the release's own tag;
sums that lack one are refused; and the version checks keep wasiverse's tags apart from the
repository's other tags."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import ModuleType

import pytest

from tests_wasiverse._fixtures import REPO_ROOT
from tests_wasiverse.test_release_archives import load
from tests_wasiverse.test_render_install_scripts import VERSION, archives, made_up_sums

EXPECTED = Path(__file__).resolve().parent / "expected_manifests"
FILES = [
    "wasiverse.json",
    "wasiverse.rb",
    "winget/ClayGendron.Wasiverse.installer.yaml",
    "winget/ClayGendron.Wasiverse.locale.en-US.yaml",
    "winget/ClayGendron.Wasiverse.yaml",
]
TAGS = ["v0.2.1", "wasiverse-v0.3.0-rc1", "wasiverse-v0.2.0", "v0.2.0"]


def generator() -> ModuleType:
    return load(REPO_ROOT / "release" / "package_manifests.py", "package_manifests")


def generate(tmp_path: Path, sums: str) -> tuple[int, Path]:
    sums_file = tmp_path / "ARCHIVE_SHA256SUMS"
    sums_file.write_text(sums)
    out = tmp_path / "out"
    return generator().main([VERSION, str(sums_file), str(out)]), out


def written(out: Path) -> list[str]:
    return sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())


def test_the_five_files_equal_the_expected_ones(tmp_path: Path) -> None:
    code, out = generate(tmp_path, made_up_sums())
    assert code == 0
    assert written(out) == FILES
    assert written(EXPECTED) == FILES
    for rel in FILES:
        assert (out / rel).read_bytes() == (EXPECTED / rel).read_bytes(), rel


def test_each_file_names_every_archive_its_platforms_need(tmp_path: Path) -> None:
    a = archives()
    sums = a.read_sums(made_up_sums())
    _, out = generate(tmp_path, made_up_sums())
    brew = (out / "wasiverse.rb").read_text()
    winget = (out / "winget" / "ClayGendron.Wasiverse.installer.yaml").read_text()
    scoop = json.loads((out / "wasiverse.json").read_text())
    base = f"https://github.com/ClayGendron/wasiverse/releases/download/wasiverse-v{VERSION}/"
    for target in ("aarch64-apple-darwin", "x86_64-apple-darwin"):
        name = a.archive_name(VERSION, target)
        assert f'url "{base}{name}"\n      sha256 "{sums[name]}"' in brew
    for target in ("aarch64-unknown-linux-gnu", "x86_64-unknown-linux-gnu"):
        name = a.archive_name(VERSION, target)
        assert f'url "{base}{name}"\n      sha256 "{sums[name]}"' in brew
    assert brew.count('url "') == 5  # four archives and the repository livecheck reads
    for arch, scoop_arch, target in (
        ("x64", "64bit", "x86_64-pc-windows-msvc"),
        ("arm64", "arm64", "aarch64-pc-windows-msvc"),
    ):
        name = a.archive_name(VERSION, target)
        assert (
            f"  - Architecture: {arch}\n    InstallerUrl: {base}{name}\n"
            f"    InstallerSha256: {sums[name].upper()}\n"
        ) in winget
        assert scoop["architecture"][scoop_arch] == {"url": base + name, "hash": sums[name]}
        auto = scoop["autoupdate"]["architecture"][scoop_arch]["url"]
        assert auto.replace("$version", VERSION) == base + name
    assert scoop["bin"] == "wasiverse.exe"
    assert "NestedInstallerType: portable" in winget
    assert "  - RelativeFilePath: wasiverse.exe\n    PortableCommandAlias: wasiverse\n" in winget


def test_sums_missing_an_archive_make_it_fail(tmp_path: Path) -> None:
    a = archives()
    for target in ("x86_64-apple-darwin", "aarch64-unknown-linux-gnu", "aarch64-pc-windows-msvc"):
        name = a.archive_name(VERSION, target)
        code, out = generate(tmp_path, made_up_sums(leave_out=name))
        assert code == 1, target
        assert not out.exists()


def test_the_version_checks_pick_wasiverses_tags_only(tmp_path: Path) -> None:
    _, out = generate(tmp_path, made_up_sums())
    brew = (out / "wasiverse.rb").read_text()
    found = re.search(r"regex\(/(.*)/\)", brew)
    assert found
    # Homebrew's git strategy matches the regex against each tag.
    brew_regex = re.compile(found.group(1))
    picked = [m.group(1) for tag in TAGS if (m := brew_regex.search(tag))]
    assert picked == ["0.2.0"]

    # Scoop matches its regex against the tags page and takes the first match; the pre-release
    # listed first is not read as 0.3.0.
    scoop = json.loads((out / "wasiverse.json").read_text())
    assert scoop["checkver"]["url"] == "https://github.com/ClayGendron/wasiverse/tags"
    page = "\n".join(f'<a href="/ClayGendron/wasiverse/releases/tag/{t}">{t}</a>' for t in TAGS)
    first = re.search(scoop["checkver"]["regex"], page)
    assert first and first.group(1) == "0.2.0"


@pytest.mark.parametrize(
    ("version", "name", "digest"),
    [
        ('1.2.3"', "wasiverse-1.2.3-x.zip", "0" * 64),
        ("1.2.3\nx", "wasiverse-1.2.3-x.zip", "0" * 64),
        ("1.2.3", 'wasiverse-1.2.3-x".zip', "0" * 64),
        ("1.2.3", "wasiverse-1.2.3-x\n.zip", "0" * 64),
        ("1.2.3", "wasiverse-1.2.3-x.zip", "0" * 63 + '"'),
    ],
)
def test_each_writer_refuses_a_value_that_would_leave_its_quotes(
    version: str, name: str, digest: str
) -> None:
    g = generator()
    targets = [t for _, _, t in g.BREW] + [t for _, _, t in g.WINDOWS]
    digests = {t: (name, digest) for t in targets}
    for writer in (g.homebrew, g.winget, g.scoop):
        with pytest.raises(ValueError):
            writer(version, digests)
