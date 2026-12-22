"""Where a job stages a Python set, a set that is absent or that another tree built is a failure and
not a skip."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._fixtures import (
    PYTHON_START_RECIPES,
    REPO_ROOT,
    REQUIRE_TREE_SET,
    require_python_from_this_tree,
    require_staged_python_set,
)


def _outcome(call, *args) -> BaseException | None:
    """What `call` raised, a skip included, so a skip where a failure is wanted is a red test and
    not a skipped one."""
    try:
        call(*args)
    except BaseException as raised:  # pytest's outcomes are BaseExceptions
        return raised
    return None


def _manifest_with_one_changed_hash(folder: Path) -> Path:
    lines = [
        f"recipe {hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest()} {rel}"
        for rel in PYTHON_START_RECIPES
    ]
    lines[0] = f"recipe {'0' * 64} {PYTHON_START_RECIPES[0]}"
    manifest = folder / "MANIFEST"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest


def test_the_skip_fails_when_ci_requires_the_trees_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _manifest_with_one_changed_hash(tmp_path / "set")
    monkeypatch.setenv(REQUIRE_TREE_SET, "1")
    failed = _outcome(require_python_from_this_tree, manifest)
    assert isinstance(failed, pytest.fail.Exception), failed
    assert str(failed).startswith(
        f"the staged Python set was built from another {PYTHON_START_RECIPES[0]} than this tree's"
    )


def _run_the_skip(tmp_path: Path, manifest: Path, required: bool) -> subprocess.CompletedProcess:
    test = tmp_path / "test_the_skip.py"
    test.write_text(
        "from pathlib import Path\n"
        "from tests._fixtures import require_python_from_this_tree\n\n\n"
        "def test_on_the_staged_set():\n"
        f"    require_python_from_this_tree(Path({str(manifest)!r}))\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k != REQUIRE_TREE_SET}
    env["PYTHONPATH"] = str(REPO_ROOT)
    if required:
        env[REQUIRE_TREE_SET] = "1"
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(test)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )


def test_a_pytest_run_fails_on_the_other_tree_skip_only_when_ci_requires_it(
    tmp_path: Path,
) -> None:
    manifest = _manifest_with_one_changed_hash(tmp_path / "set")
    required = _run_the_skip(tmp_path, manifest, required=True)
    assert required.returncode == 1, required.stdout
    assert "1 failed" in required.stdout
    assert f"another {PYTHON_START_RECIPES[0]}" in required.stdout
    local = _run_the_skip(tmp_path, manifest, required=False)
    assert local.returncode == 0, local.stdout
    assert "1 skipped" in local.stdout


def test_no_staged_set_fails_where_ci_requires_the_trees_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(REQUIRE_TREE_SET, "1")
    failed = _outcome(require_staged_python_set, tmp_path)
    assert isinstance(failed, pytest.fail.Exception), failed
    assert str(failed) == f"{(tmp_path / 'python-snapshot.wasm').as_posix()} not present"


def test_no_staged_set_skips_on_a_developers_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(REQUIRE_TREE_SET, raising=False)
    with pytest.raises(pytest.skip.Exception) as skipped:
        require_staged_python_set(tmp_path)
    assert str(skipped.value) == f"{(tmp_path / 'python-snapshot.wasm').as_posix()} not present"
    (tmp_path / "python-snapshot.wasm").write_bytes(b"")
    assert require_staged_python_set(tmp_path) == tmp_path
