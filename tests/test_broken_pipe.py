"""A command whose reader has gone stops quietly with status 1, as
release/check_broken_pipe.py, which the Windows jobs run too, reads it."""

from __future__ import annotations

from tests._fixtures import REPO_ROOT
from tests._install import built_command
from tests.test_release_archives import load


def test_the_command_ends_quietly_with_1_when_its_reader_has_gone() -> None:
    check = load(REPO_ROOT / "release" / "check_broken_pipe.py", "check_broken_pipe")
    assert check.check(built_command()) == []
