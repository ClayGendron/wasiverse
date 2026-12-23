"""What the nightly look for published faults asks about, and when it fails."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "release"))

import advisories  # noqa: E402

FAULT = {
    "ghsa_id": "GHSA-aaaa-bbbb-cccc",
    "severity": "high",
    "summary": "A read past the end",
    "vulnerabilities": [
        {
            "package": {"ecosystem": "rust", "name": "zip"},
            "vulnerable_version_range": "< 9.0.5",
            "first_patched_version": "9.0.5",
        }
    ],
}


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A tree that locks one crate, and names one crate and three Python packages elsewhere."""
    lock = (
        '[[package]]\nname = "ours"\nversion = "1.0.0"\n'
        '[[package]]\nname = "zip"\nversion = "2.6.1"\nsource = "registry+index"\n'
    )
    files = {name: "package = []\n" for name in advisories.CARGO_LOCKS}
    files["Cargo.lock"] = lock
    files["uv.lock"] = (
        '[[package]]\nname = "wasiverse"\nversion = "1.0.0"\nsource = { editable = "python" }\n'
        '[[package]]\nname = "ruff"\nversion = "0.14.1"\nsource = { registry = "pypi" }\n'
    )
    files["release/maturin.txt"] = "maturin==1.9.4 \\\n    --hash=sha256:00\n"
    files["release/linker.txt"] = (
        "ziglang==0.15.2 ; python_version > '3' \\\n    --hash=sha256:00\n"
    )
    files[advisories.SUMS] = (
        "00  serde_core-1.0.229.crate\n00  wasi-0.14.2+wasi-0.2.4.crate\n"
        "00  markdown_it_py-4.3.0-py3-none-any.whl\n00  pillow-13.0.0.tar.gz\n"
        "00  Python-3.15.2.tar.xz\n00  spdx-31ba1a50-MIT.txt\n"
    )
    files[advisories.ACCEPTED] = "# none\n"
    for name, text in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return tmp_path


def test_every_package_a_file_names_is_asked_about_and_none_of_our_own(tree: Path) -> None:
    asked: dict[str, list[str]] = {}

    def ask(ecosystem: str, wanted: list[str]) -> list[dict[str, object]]:
        asked.setdefault(ecosystem, []).extend(wanted)
        return []

    advisories.main(tree, ask)
    assert asked["rust"] == ["serde_core@1.0.229", "wasi@0.14.2+wasi-0.2.4", "zip@2.6.1"]
    assert asked["pip"] == [
        "markdown-it-py@4.3.0",
        "markdown.it.py@4.3.0",
        "markdown_it_py@4.3.0",
        "maturin@1.9.4",
        "pillow@13.0.0",
        "python@3.15.2",
        "ruff@0.14.1",
        "ziglang@0.15.2",
    ]


def test_no_question_holds_more_packages_than_its_address_can(tree: Path) -> None:
    many = [("rust", f"crate{n}", "1.0.0") for n in range(250)]
    sizes: list[int] = []

    def ask(ecosystem: str, wanted: list[str]) -> list[dict[str, object]]:
        sizes.append(len(wanted))
        return []

    assert advisories.faults(many, ask) == {}
    assert sizes == [100, 100, 50]


def _ask(ecosystem: str, wanted: list[str]) -> list[dict[str, object]]:
    return [dict(FAULT)] if ecosystem == "rust" else []


def test_a_new_fault_fails_and_is_named(tree: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit, match="1 new advisories, 0 to remove"):
        advisories.main(tree, _ask)
    assert (
        "FAULT GHSA-aaaa-bbbb-cccc high: zip < 9.0.5, fixed in 9.0.5: A read past the end"
        in capsys.readouterr().out
    )


def test_an_accepted_fault_passes_until_it_no_longer_applies(tree: Path) -> None:
    line = "GHSA-aaaa-bbbb-cccc The function it is in is not called.\n"
    (tree / advisories.ACCEPTED).write_text(line, encoding="utf-8")
    advisories.main(tree, _ask)
    with pytest.raises(SystemExit, match="0 new advisories, 1 to remove"):
        advisories.main(tree, lambda ecosystem, wanted: [])


def test_a_withdrawn_advisory_is_no_fault(tree: Path) -> None:
    withdrawn = {**FAULT, "withdrawn_at": "2026-01-01T00:00:00Z"}
    advisories.main(tree, lambda ecosystem, wanted: [withdrawn])


def test_an_accepted_fault_needs_a_reason(tree: Path) -> None:
    (tree / advisories.ACCEPTED).write_text("GHSA-aaaa-bbbb-cccc\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="an advisory and a reason"):
        advisories.main(tree, _ask)


def test_the_tree_names_what_its_programs_hold() -> None:
    """The real files are read, so a lock that moves or changes its form is noticed."""
    names = {(ecosystem, name) for ecosystem, name, _ in advisories.packages(advisories.ROOT)}
    assert {("rust", "wasmtime"), ("rust", "pyo3"), ("pip", "pillow"), ("pip", "lxml")} <= names
    assert {("pip", "maturin"), ("pip", "ziglang"), ("pip", "hatchling")} <= names
    assert ("rust", "wasiverse-core") not in names and ("pip", "wasiverse") not in names
