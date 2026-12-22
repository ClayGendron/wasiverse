"""A release takes its files from a build of the very same source, tested whole, made here."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
TREE = "a" * 40

# A stand-in for gh: it answers each address from a file of answers, and any other with a fault.
GH = """#!{python} -I
import json, sys
answers = json.load(open({answers!r}))
address = sys.argv[-1]
if address not in answers:
    sys.exit("HTTP 404: " + address)
print(json.dumps(answers[address]))
"""


def _artifact(run: int, at: str = "2026-12-21T10:00:00Z", **changed: Any) -> dict[str, Any]:
    made_by = {"id": run, "repository_id": 7, "head_repository_id": changed.pop("head", 7)}
    made = {"name": f"tested-{TREE}", "expired": False, "created_at": at, "workflow_run": made_by}
    return made | changed


def _run(**changed: Any) -> dict[str, Any]:
    return {
        "path": ".github/workflows/build.yml",
        "status": "completed",
        "conclusion": "success",
        "event": "pull_request",
        "head_commit": {"tree_id": TREE},
    } | changed


def _find(
    tmp_path: Path, artifacts: list[dict[str, Any]], runs: dict[int, dict[str, Any]], *more: str
) -> subprocess.CompletedProcess[str]:
    answers: dict[str, Any] = {
        f"repos/o/r/actions/artifacts?name=tested-{TREE}&per_page=100": {"artifacts": artifacts}
    }
    answers |= {f"repos/o/r/actions/runs/{n}": run for n, run in runs.items()}
    (tmp_path / "answers.json").write_text(json.dumps(answers))
    gh = tmp_path / "gh"
    gh.write_text(GH.format(python=sys.executable, answers=str(tmp_path / "answers.json")))
    gh.chmod(0o755)
    argv = [sys.executable, "-I", str(ROOT / "release" / "tested_build.py")]
    argv += ["--repo", "o/r", "--tree", TREE, *more]
    env = {"PATH": f"{tmp_path}:/usr/bin:/bin"}
    return subprocess.run(argv, capture_output=True, text=True, env=env)


pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the stand-in command is a POSIX shell script"
)


def test_the_newest_tested_build_of_the_same_source_is_named(tmp_path: Path) -> None:
    found = [_artifact(1), _artifact(2, "2026-12-21T12:00:00Z"), _artifact(3)]
    done = _find(tmp_path, found, {1: _run(), 2: _run(event="push"), 3: _run()}, "--required")
    assert (done.returncode, done.stdout) == (0, "2\n"), done.stderr


@pytest.mark.parametrize(
    ("artifact", "run"),
    [
        ({"head": 8}, {}),
        ({"head": None}, {}),
        ({"expired": True}, {}),
        ({}, {"path": ".github/workflows/docs.yml"}),
        ({}, {"conclusion": "failure"}),
        ({}, {"status": "in_progress", "conclusion": None}),
        ({}, {"event": "pull_request_target"}),
        ({}, {"head_commit": {"tree_id": "b" * 40}}),
    ],
    ids=[
        "a fork",
        "a deleted fork",
        "expired",
        "another workflow",
        "failed",
        "running",
        "event",
        "a build of another source",
    ],
)
def test_a_build_that_cannot_be_trusted_is_passed_over(
    tmp_path: Path, artifact: dict[str, Any], run: dict[str, Any]
) -> None:
    done = _find(tmp_path, [_artifact(1, **artifact)], {1: _run(**run)})
    assert (done.returncode, done.stdout) == (0, "\n"), done.stderr
    done = _find(tmp_path, [_artifact(1, **artifact)], {1: _run(**run)}, "--required")
    assert (done.returncode, done.stdout) == (1, "")
    assert TREE in done.stderr


def test_a_fault_from_github_is_not_an_answer_of_none(tmp_path: Path) -> None:
    done = _find(tmp_path, [_artifact(1)], {})
    assert done.returncode != 0
    assert "404" in done.stderr
