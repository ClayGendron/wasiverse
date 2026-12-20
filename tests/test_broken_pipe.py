"""release/check_broken_pipe.py, which the Windows jobs run on the command: its module prints a
line and exits 7, a command that stops quietly with status 1 on a pipe whose reader has gone
passes, and one that complains or ends with another status fails, named."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tests_wasiverse._fixtures import REPO_ROOT
from tests_wasiverse._install import built_command


def _check() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_broken_pipe", REPO_ROOT / "release" / "check_broken_pipe.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_command_ends_quietly_with_1_when_its_reader_has_gone() -> None:
    assert _check().check(built_command()) == []


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in command is a POSIX shell script")
def test_a_command_that_complains_on_a_broken_pipe_fails(tmp_path: Path) -> None:
    loud = tmp_path / "loud"
    loud.write_text("#!/bin/sh\necho hello\nexit 7\n", encoding="utf-8")
    loud.chmod(0o755)
    problems = _check().check(loud)
    assert len(problems) == 1
    # The shell either dies of SIGPIPE or says its write failed; neither is a quiet exit 1.
    assert problems[0].startswith("to a pipe with no reader: exit ")
    assert problems[0].endswith(", not exit 1 and nothing")
    quiet = tmp_path / "quiet"
    quiet.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    quiet.chmod(0o755)
    assert _check().check(quiet)[0].startswith("to a file: exit 0 and b''")
