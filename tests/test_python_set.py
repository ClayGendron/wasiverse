"""The check that a built Python set is whole and is this commit's: each way a set folder can differ
from this checkout's inputs."""

from __future__ import annotations

import hashlib
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "scripts"


def _load() -> ModuleType:
    path = REPO_ROOT / "release" / "check_python_set.py"
    spec = importlib.util.spec_from_file_location("check_python_set", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


check = _load()

# A repository with the shape the key reads: a step, a recipe, the pins, the build's checks, and
# a tests folder with a package of the same checks, which the build never reads.
FAKE = {
    "scripts/build.sh": "echo build\n",
    "scripts/assemble_artifacts.py": (
        "import hashlib\nRESEARCH_PINS = {'research.zip'}\n"
        "def sha256(p):\n    return hashlib.sha256(p.read_bytes()).hexdigest()\n"
    ),
    "scripts/bench_x.py": "print(1)\n",
    "scripts/buildcheck/__init__.py": "",
    "scripts/buildcheck/constructors.py": "from buildcheck import wasm\n",
    "scripts/buildcheck/wasm.py": "import json\n",
    "recipes/a.patch": "--- a\n",
    "downloads/SHA256SUMS": f"{'1' * 64}  zlib.tar.gz\n{'2' * 64}  research.zip\n",
    "tests/harness/__init__.py": "",
    "tests/harness/constructors.py": "from harness import wasm\n",
    "tests/harness/wasm.py": "import json\n",
    "tests/checks/test_x.py": "def test_x(): pass\n",
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    for rel, text in FAKE.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    return tmp_path


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _set(repo: Path, folder: Path) -> Path:
    """A whole set of this repository's inputs: two files, MANIFEST as assemble makes it, sums."""
    folder.mkdir()
    (folder / "python.wasm").write_bytes(b"\0asm")
    (folder / "LICENSES").mkdir()
    (folder / "LICENSES" / "a.txt").write_text("licence\n")
    pins, recipes = check.manifest_lines(repo)
    (folder / "MANIFEST").write_text("\n".join(["python 3.15.0", *pins, *recipes]) + "\n")
    files = sorted(p for p in folder.rglob("*") if p.is_file())
    (folder / "SHA256SUMS").write_text(
        "".join(f"{_sha(p.read_bytes())}  {p.relative_to(folder).as_posix()}\n" for p in files)
    )
    return folder


def test_nothing_under_scripts_is_imported_ahead_of_the_stdlib() -> None:
    """The steps put scripts/ first on PYTHONPATH, so a file there named as a standard module, or
    sitecustomize, would be what the build's checks import in its place."""
    names = {p.name.removesuffix(".py") for p in SCRIPTS.iterdir()}
    bad = set(sys.stdlib_module_names) | {"sitecustomize", "usercustomize"}
    assert sorted(names & bad) == []


# The set is this commit's


CASES = {
    "a changed byte": (lambda r, s: (s / "python.wasm").write_bytes(b"\0asn"), "not the bytes"),
    "an extra file": (lambda r, s: (s / "extra").write_text("x"), "does not list"),
    "a missing file": (lambda r, s: (s / "LICENSES" / "a.txt").unlink(), "absent"),
    "a recipe changed after the build": (
        lambda r, s: (r / "recipes" / "a.patch").write_text("--- b\n"),
        "recipe lines",
    ),
    "a pin changed after the build": (
        lambda r, s: (r / "downloads" / "SHA256SUMS").write_text(f"{'3' * 64}  zlib.tar.gz\n"),
        "pin lines",
    ),
    "no MANIFEST": (lambda r, s: None, None),
}


@pytest.mark.parametrize("case", CASES)
def test_the_set_check_refuses_other_bytes(case: str, repo: Path, tmp_path: Path) -> None:
    folder = _set(repo, tmp_path / "set")
    assert check.verify(folder, repo) == []
    change, want = CASES[case]
    if want is None:  # MANIFEST removed and SHA256SUMS rewritten to match: still refused
        (folder / "MANIFEST").unlink()
        files = sorted(p for p in folder.rglob("*") if p.is_file() and p.name != "SHA256SUMS")
        (folder / "SHA256SUMS").write_text(
            "".join(f"{_sha(p.read_bytes())}  {p.relative_to(folder).as_posix()}\n" for p in files)
        )
        want = "MANIFEST: absent"
    else:
        change(repo, folder)
    assert any(want in e for e in check.verify(folder, repo)), check.verify(folder, repo)
