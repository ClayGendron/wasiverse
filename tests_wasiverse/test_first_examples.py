"""The command's output for the first example of each catalog program's manual: exit status,
standard output and standard error, byte for byte as recorded in `expected/first_examples.json`.
The record was taken from the command before its run path moved into the library, so a change to
how the command prepares or drives a run that alters a byte fails here."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests_wasiverse import first_examples as fe
from tests_wasiverse._fixtures import REQUIRE_BUILT_GUESTS, REQUIRE_TREE_SET, absent
from tests_wasiverse._install import built_command

PROGRAMS = [str(p["name"]) for p in fe.programs()]


def test_every_catalog_program_has_a_recorded_first_example() -> None:
    recorded = fe.expected()
    assert sorted(recorded) == sorted(PROGRAMS)
    for name in PROGRAMS:
        assert recorded[name]["argv"] == list(fe.first_example(name).argv), name


@pytest.mark.parametrize("program", PROGRAMS)
def test_the_commands_first_example_output_is_the_recorded_one(
    program: str, tmp_path: Path
) -> None:
    missing = fe.missing_files(program)
    if missing:
        switch = REQUIRE_TREE_SET if program == "python" else REQUIRE_BUILT_GUESTS
        absent(f"the {program} guest is not staged: {', '.join(missing)} absent", switch)
    cmd = built_command()
    store = tmp_path / "store"
    fe.stage(cmd, store, program)
    ex = fe.first_example(program)
    done = subprocess.run(
        fe.command_argv(cmd, store, ex),
        env=fe.command_env(),
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    got = fe.as_record(ex, done.returncode, done.stdout, done.stderr)
    assert got == fe.expected()[program]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no owner-only folder mode")
def test_the_commands_cache_folder_is_made_for_its_owner_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The command and the bindings refuse a cache folder others can read and then compile every
    # module again, in memory; a folder this helper makes must be one they will use.
    monkeypatch.setattr(fe, "TEST_CACHE_DIR", tmp_path / "cache")
    old = os.umask(0o022)
    try:
        env = fe.command_env()
    finally:
        os.umask(old)
    assert Path(env["WASIVERSE_CACHE"]).stat().st_mode & 0o777 == 0o700
