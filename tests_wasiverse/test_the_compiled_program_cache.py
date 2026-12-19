"""The compiled Python program is kept in the cache folder: a first process compiles it and
writes it there, a later process loads it and compiles nothing, and a program spends the same
fuel either way. A cache folder others can write is neither read nor written, since what it holds
is native code.

Each process starts with an empty cache folder of its own, so the first compile is a cold one:
each test takes about half a minute."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests_wasiverse._fixtures import TEST_ARTIFACTS_DIR, _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

ONE_CALL = r"""
import json, wasiverse
determinism = wasiverse.Determinism.deterministic(bytes(32))
done = wasiverse.run("python", ["-c", "import json; print(json.dumps([1]))"], max_fuel=10**12,
                     timeout_s=None, determinism=determinism)
stats = wasiverse.stats()
print(json.dumps([done.exit_code, done.stdout.decode(), done.fuel_used,
                  {k: stats[k] for k in ("compiled", "loaded_from_cache", "written_to_cache")}]))
"""


def _one_call(cache: Path) -> tuple[list[Any], str]:
    """One call in a fresh process (nothing compiled in memory) with `cache` as its cache."""
    env = {**os.environ, "WASIVERSE_STORE": str(TEST_ARTIFACTS_DIR), "WASIVERSE_CACHE": str(cache)}
    out = subprocess.run(
        [sys.executable, "-c", ONE_CALL], capture_output=True, text=True, env=env, timeout=600
    )
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.splitlines()[-1]), out.stderr


def test_a_later_process_loads_the_compiled_program_and_spends_the_same_fuel(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """The first process compiles and writes once; the second loads and compiles nothing; under
    the same determinism seed the program's fuel is the same in both, so fuel counts the
    program's own work and not how its code was made ready."""
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    (first_exit, first_out, first_fuel, first), _ = _one_call(cache)
    (second_exit, second_out, second_fuel, second), _ = _one_call(cache)
    assert (first_exit, first_out) == (second_exit, second_out) == (0, "[1]\n")
    assert first == {"compiled": 1, "loaded_from_cache": 0, "written_to_cache": 1}, first
    assert second == {"compiled": 0, "loaded_from_cache": 1, "written_to_cache": 0}, second
    assert first_fuel == second_fuel, (first_fuel, second_fuel)
    assert any(cache.iterdir())


@pytest.mark.skipif(os.name != "posix", reason="a folder's mode bits bind on POSIX only")
def test_a_cache_folder_others_can_write_is_neither_read_nor_written(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """With a cache folder every user may write, the program is compiled in memory: nothing is
    loaded from the folder and nothing is written to it."""
    cache = tmp_path / "cache"
    cache.mkdir()
    cache.chmod(0o777)
    (exit_code, out, _, stats), _ = _one_call(cache)
    assert (exit_code, out) == (0, "[1]\n")
    assert stats == {"compiled": 1, "loaded_from_cache": 0, "written_to_cache": 0}, stats
    assert list(cache.iterdir()) == []
