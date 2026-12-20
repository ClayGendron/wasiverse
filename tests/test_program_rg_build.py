"""ripgrep's own build step asks git for the commit of the folder it is built in and writes it
into `rg --version`. Its source is unpacked under this repository's `build/` folder, so without a
guard git answers with this repository's commit, and rg's bytes change with every commit made
here. The build hides the repository from git with `GIT_CEILING_DIRECTORIES`, set to the folder
the build unpacks into, so rg's bytes depend on its pinned source alone and its version line
names no commit."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests_wasiverse._fixtures import REPO_ROOT

BUILD = REPO_ROOT / "guests" / "rg" / "build.sh"


def cargo_build_command() -> str:
    """The shell command that runs cargo for rg: the cargo line and the continued lines before it,
    which set its environment."""
    lines = BUILD.read_text().splitlines()
    end = next(i for i, line in enumerate(lines) if "cargo build --target" in line)
    start = end
    while start > 0 and lines[start - 1].rstrip().endswith("\\"):
        start -= 1
    return "\n".join(lines[start : end + 1])


def test_the_cargo_build_hides_the_repository_from_git() -> None:
    command = cargo_build_command()
    assert re.search(r'\bGIT_CEILING_DIRECTORIES="\$workdir"', command), (
        "rg's cargo build must run with GIT_CEILING_DIRECTORIES set to its work folder"
    )


def test_the_cargo_build_drops_a_named_git_folder() -> None:
    """An exported GIT_DIR or GIT_WORK_TREE names the repository outright and overrides the
    ceiling, so the build drops both."""
    command = cargo_build_command()
    for name in ("GIT_DIR", "GIT_WORK_TREE"):
        assert re.search(rf"(?:env|unset)\b[^\n]*-u {name}\b|\bunset {name}\b", command), (
            f"rg's cargo build must run without {name}"
        )


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_a_ceiling_at_the_work_folder_hides_the_enclosing_commit(tmp_path: Path) -> None:
    """What ripgrep's build step runs, from where cargo runs it: the package's own folder, inside
    a work folder inside a repository with a commit."""
    repo = tmp_path / "repo"
    workdir = repo / "build" / "guests" / "rg-a"
    package = workdir / "src"
    package.mkdir(parents=True)
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "builder",
        "GIT_AUTHOR_EMAIL": "builder@example.invalid",
        "GIT_COMMITTER_NAME": "builder",
        "GIT_COMMITTER_EMAIL": "builder@example.invalid",
    }
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    (repo / "file").write_text("x\n")
    subprocess.run(["git", "-C", str(repo), "add", "file"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "one"], check=True, env=env)

    ask = ["git", "rev-parse", "--short=10", "HEAD"]
    seen = subprocess.run(ask, cwd=package, env=env, capture_output=True, text=True)
    assert seen.returncode == 0 and seen.stdout.strip(), "without a ceiling git finds the commit"

    hidden = subprocess.run(
        ask,
        cwd=package,
        env={**env, "GIT_CEILING_DIRECTORIES": str(workdir)},
        capture_output=True,
        text=True,
    )
    assert hidden.stdout.strip() == ""
