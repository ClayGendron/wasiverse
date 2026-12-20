"""The notices packer gives every Rust crate a program ships a notice, even one whose package
carries no licence file.

`guests/common/pack_notices.py` asks cargo for the crates a program resolves. These tests hand it
made-up crates instead, each a folder under a temporary directory, and read the zip it writes. The
zip is then held to the build's own check, `scripts/buildcheck/notices.py`.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from tests_wasiverse._fixtures import REPO_ROOT

PACKER = REPO_ROOT / "guests" / "common" / "pack_notices.py"
TEXTS = REPO_ROOT / "guests" / "common" / "licence-texts"
SCRIPTS = REPO_ROOT / "scripts"
# The build runs its checks with scripts/ on PYTHONPATH; the test imports them the same way.
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from buildcheck import notices  # noqa: E402


def _packer() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pack_notices", PACKER)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _crate(
    root: Path,
    name: str,
    *,
    license: str | None = "MIT",
    license_file: str | None = None,
    authors: tuple[str, ...] = (),
    repository: str | None = None,
    files: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A crate folder under `root`, and the record cargo gives for it."""
    folder = root / f"{name}-1.0.0"
    folder.mkdir(parents=True)
    (folder / "Cargo.toml").write_text(f'[package]\nname = "{name}"\n', encoding="utf-8")
    for rel, text in (files or {}).items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text(text, encoding="utf-8")
    return {
        "name": name,
        "version": "1.0.0",
        "license": license,
        "license_file": license_file,
        "authors": list(authors),
        "repository": repository,
        "manifest_path": str(folder / "Cargo.toml"),
    }


def _pack(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, crates: list[dict[str, Any]]
) -> dict[str, bytes]:
    """Pack the `js` program's notices as if cargo resolved `crates`, and read the zip back."""
    mod = _packer()
    answer = json.dumps({"packages": crates})

    def fake_run(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(stdout=answer, returncode=0)

    monkeypatch.setattr(mod, "subprocess", SimpleNamespace(run=fake_run))
    out = tmp_path / "out" / "js-notices.zip"
    mod.pack_notices("js", out, include_rust=True, cargo_manifest=tmp_path / "Cargo.toml")
    with zipfile.ZipFile(out) as z:
        return {n: z.read(n) for n in z.namelist()}


def _crate_files(found: dict[str, bytes], name: str) -> dict[str, str]:
    folder = f"crates/{name}-1.0.0/"
    return {
        n.removeprefix(folder): data.decode("utf-8")
        for n, data in found.items()
        if n.startswith(folder)
    }


def _text(name: str) -> str:
    return (TEXTS / f"{name}.txt").read_text(encoding="utf-8")


def _body(name: str) -> str:
    """A licence's text from the first line after its copyright line."""
    text = _text(name)
    return text.split("<copyright holders>\n", 1)[-1]


def _checker_errors(found: dict[str, bytes]) -> list[str]:
    common = sorted(p.name for p in (REPO_ROOT / "guests" / "common" / "LICENSES").iterdir())
    own = sorted(p.name for p in (REPO_ROOT / "guests" / "js" / "LICENSES").iterdir())
    return notices.program_notice_errors(
        "js",
        found,
        own=own,
        runtime=[n for n in common if not n.startswith("rust-std-")],
        rust_runtime=[n for n in common if n.startswith("rust-std-")],
    )


def test_a_crate_without_a_licence_file_gets_one_written_from_its_cargo_toml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    crate = _crate(
        tmp_path / "reg",
        "demo",
        authors=("Ada <ada@example.org>", "Demo contributors"),
        repository="https://example.org/demo",
    )
    found = _pack(monkeypatch, tmp_path, [crate])
    written = _crate_files(found, "demo")
    assert list(written) == ["LICENSE.txt"]
    notice = written["LICENSE.txt"]
    assert "demo 1.0.0" in notice
    assert "Ada <ada@example.org>, Demo contributors" in notice
    assert "https://example.org/demo" in notice
    assert "Copyright (c) Ada <ada@example.org>, Demo contributors\n" in notice
    assert _body("MIT") in notice
    assert "<copyright holders>" not in notice
    assert _checker_errors(found) == []


def test_a_crate_without_authors_is_credited_to_its_authors_by_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    found = _pack(monkeypatch, tmp_path, [_crate(tmp_path / "reg", "demo")])
    notice = _crate_files(found, "demo")["LICENSE.txt"]
    assert "Copyright (c) the demo authors\n" in notice


@pytest.mark.parametrize(
    ("expression", "texts"),
    [
        ("MIT OR Apache-2.0", ["MIT", "Apache-2.0"]),
        ("MIT/Apache-2.0", ["MIT", "Apache-2.0"]),
        ("(MIT OR Apache-2.0) AND Unicode-3.0", ["MIT", "Apache-2.0", "Unicode-3.0"]),
        ("Apache-2.0 WITH LLVM-exception OR MIT", ["Apache-2.0", "LLVM-exception", "MIT"]),
        ("0BSD OR MIT OR Apache-2.0", ["0BSD", "MIT", "Apache-2.0"]),
        ("BSD-2-Clause", ["BSD-2-Clause"]),
        ("BSD-3-Clause", ["BSD-3-Clause"]),
        ("ISC", ["ISC"]),
        ("Zlib", ["Zlib"]),
        ("MPL-2.0", ["MPL-2.0"]),
        ("Apache-2.0 OR BSL-1.0", ["Apache-2.0", "BSL-1.0"]),
        ("Unlicense OR MIT", ["Unlicense", "MIT"]),
    ],
)
def test_a_written_notice_carries_the_text_of_each_licence_its_expression_names(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, expression: str, texts: list[str]
) -> None:
    found = _pack(monkeypatch, tmp_path, [_crate(tmp_path / "reg", "demo", license=expression)])
    notice = _crate_files(found, "demo")["LICENSE.txt"]
    for name in texts:
        assert f"==== {name} ====" in notice
        assert _body(name) in notice
    assert notice.count("==== ") == len(texts)


def test_a_gpl_choice_beside_a_permissive_one_is_not_taken(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    crate = _crate(tmp_path / "reg", "demo", license="Apache-2.0 OR GPL-2.0-only")
    notice = _crate_files(_pack(monkeypatch, tmp_path, [crate]), "demo")["LICENSE.txt"]
    assert "==== Apache-2.0 ====" in notice
    assert "GPL-2.0-only ====" not in notice


def test_a_crate_with_its_own_licence_file_ships_that_file_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    crate = _crate(tmp_path / "reg", "demo", files={"LICENSE-MIT": "the crate's own terms"})
    found = _pack(monkeypatch, tmp_path, [crate])
    assert _crate_files(found, "demo") == {"LICENSE-MIT": "the crate's own terms"}


def test_a_crate_whose_cargo_toml_names_a_licence_file_ships_that_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    crate = _crate(
        tmp_path / "reg",
        "demo",
        license=None,
        license_file="docs/TERMS.md",
        files={"docs/TERMS.md": "the named terms"},
    )
    found = _pack(monkeypatch, tmp_path, [crate])
    assert _crate_files(found, "demo") == {"TERMS.md": "the named terms"}
    assert _checker_errors(found) == []


def test_a_named_licence_file_that_is_absent_fails_the_build_with_the_crates_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    crate = _crate(tmp_path / "reg", "demo", license=None, license_file="TERMS")
    with pytest.raises(SystemExit, match=r"demo 1\.0\.0.*TERMS"):
        _pack(monkeypatch, tmp_path, [crate])


def test_a_crate_with_no_licence_and_no_file_fails_the_build_with_its_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    crates = [_crate(tmp_path / "reg", "fine"), _crate(tmp_path / "reg", "demo", license=None)]
    with pytest.raises(SystemExit, match=r"demo 1\.0\.0: names no licence") as stop:
        _pack(monkeypatch, tmp_path, crates)
    assert "fine" not in str(stop.value)


@pytest.mark.parametrize("expression", ["Made-Up-1.0", "MIT AND Made-Up-1.0", "MIT OR Made-Up-1.0"])
def test_a_licence_the_packer_has_no_text_for_fails_the_build_with_its_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, expression: str
) -> None:
    crate = _crate(tmp_path / "reg", "demo", license=expression)
    with pytest.raises(SystemExit, match=r"demo 1\.0\.0.*Made-Up-1\.0"):
        _pack(monkeypatch, tmp_path, [crate])


def test_a_crate_of_this_project_needs_no_written_notice(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    crate = _crate(tmp_path / "reg", "wasiverse-demo", license="Apache-2.0")
    found = _pack(monkeypatch, tmp_path, [crate])
    assert _crate_files(found, "wasiverse-demo") == {}
    assert _checker_errors(found) == []


# Every licence the crates of the four programs built from Rust (js, jq, rg, and utils) name, and
# the common ones the packer must know besides.
KNOWN = (
    "0BSD",
    "Apache-2.0",
    "BSD-2-Clause",
    "BSD-3-Clause",
    "BSL-1.0",
    "ISC",
    "LLVM-exception",
    "MIT",
    "MPL-2.0",
    "Unicode-3.0",
    "Unlicense",
    "Zlib",
)


def test_the_packer_keeps_a_text_for_every_licence_the_programs_crates_name() -> None:
    assert sorted(p.stem for p in TEXTS.glob("*.txt")) == sorted(KNOWN)


def test_a_text_that_takes_a_copyright_line_has_exactly_one() -> None:
    for name in KNOWN:
        assert _text(name).count("<copyright holders>") <= 1, name


def test_the_packer_runs_as_the_build_runs_it(tmp_path: Path) -> None:
    out = tmp_path / "awk-notices.zip"
    subprocess.run([sys.executable, "-I", str(PACKER), "awk", str(out)], check=True)
    assert zipfile.ZipFile(out).namelist()
