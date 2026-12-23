"""The compiled Python program is kept in the cache folder: a first process compiles it and
writes it there, a later process loads it and compiles nothing, and a program spends the same
fuel either way. A cache folder others can write is neither read nor written, since what it holds
is native code. A cache copied from another folder or host is used only when the caller says
`trust_copied_cache=True`.

Each process starts with an empty cache folder of its own, so the first compile is a cold one:
each test takes about half a minute."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests._fixtures import TEST_ARTIFACTS_DIR, _wasiverse_test_env, artifacts_ready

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

TRUSTING_CALL = r"""
import json, sys, wasiverse
wv = wasiverse.Wasiverse(cache_dir=sys.argv[1], trust_copied_cache=sys.argv[2] == "yes")
for _ in range(2):
    done = wv.run("python", ["-c", "print(1)"], timeout_s=None)
stats = wasiverse.stats()
print(json.dumps([done.exit_code, done.stdout.decode(),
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


@pytest.mark.skipif(os.name != "posix", reason="a folder's mode bits bind on POSIX only")
def test_a_link_to_the_cache_in_a_folder_others_can_write_is_refused(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """Whoever can change a link on the way to the cache chooses the cache. So the link is judged
    where it is, by `cache_dir=` and `$WASIVERSE_CACHE` alike, and nothing is written past it."""
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o775)
    (shared / "link").symlink_to(cache)
    (exit_code, out, _, stats), said = _one_call(shared / "link")
    assert (exit_code, out) == (0, "[1]\n")
    assert stats == {"compiled": 1, "loaded_from_cache": 0, "written_to_cache": 0}, stats
    assert "is writable by group or others" in said, said[-2000:]
    (exit_code, out, stats), said = _trusting_call(shared / "link", False)
    assert (exit_code, out) == (0, "1\n")
    assert stats["written_to_cache"] == 0, stats
    assert "is writable by group or others" in said, said[-2000:]
    assert list(cache.iterdir()) == []


def _trusting_call(cache: Path, trust: bool) -> tuple[list[Any], str]:
    """Two calls through one `Wasiverse(cache_dir=cache, trust_copied_cache=trust)`, in a new
    process that prints every warning it is given, not only the first from each line."""
    env = {**os.environ, "WASIVERSE_STORE": str(TEST_ARTIFACTS_DIR)}
    env.pop("WASIVERSE_CACHE", None)
    args = [
        sys.executable,
        "-W",
        "always",
        "-c",
        TRUSTING_CALL,
        str(cache),
        "yes" if trust else "no",
    ]
    out = subprocess.run(args, capture_output=True, text=True, env=env, timeout=900)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.splitlines()[-1]), out.stderr


def _copy_cache(made: Path, to: Path) -> Path:
    """A private copy of the cache folder `made`, each file keeping its mode, as `cp -p` does."""
    to.mkdir(mode=0o700)
    for entry in made.iterdir():
        shutil.copy2(entry, to / entry.name)
    return to


def test_a_copied_cache_is_used_only_when_the_caller_trusts_it(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """A compiled program is native code, and a copied cache's record came with the copy. So by
    default a copy is not loaded: Python is compiled again, a warning says why, and the entry is
    written anew. The warning is given once, though the process runs Python twice. With
    `trust_copied_cache=True` the copy is loaded and nothing is compiled."""
    made = tmp_path / "made"
    made.mkdir(mode=0o700)
    (exit_code, out, stats), _ = _trusting_call(made, False)
    assert (exit_code, out) == (0, "1\n")
    assert stats["compiled"] == 1, stats

    trusted = _copy_cache(made, tmp_path / "trusted")
    (exit_code, out, stats), said = _trusting_call(trusted, True)
    assert (exit_code, out) == (0, "1\n")
    assert stats == {"compiled": 0, "loaded_from_cache": 1, "written_to_cache": 0}, (stats, said)

    plain = _copy_cache(made, tmp_path / "plain")
    (exit_code, out, stats), said = _trusting_call(plain, False)
    assert (exit_code, out) == (0, "1\n")
    assert stats == {"compiled": 1, "loaded_from_cache": 0, "written_to_cache": 1}, stats
    assert said.count("a copied cache is used only when the caller trusts it") == 1, said[-2000:]
    (_, _, stats), _ = _trusting_call(plain, False)
    assert stats == {"compiled": 0, "loaded_from_cache": 1, "written_to_cache": 0}, stats


def test_trust_copied_cache_is_named_and_true_or_false() -> None:
    """The switch is a keyword alone, so a caller types its name, and it takes True or False."""
    import wasiverse

    with pytest.raises(TypeError, match="trust_copied_cache must be True or False, not int"):
        wasiverse.Wasiverse(trust_copied_cache=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="positional argument"):
        wasiverse.Wasiverse(None, True)  # type: ignore[misc, arg-type]
    shown = repr(wasiverse.Wasiverse(trust_copied_cache=True))
    assert shown.endswith("trust_copied_cache=True)"), shown


def test_the_cache_is_turned_off_one_way_and_each_switch_is_named() -> None:
    """`disable_cache=True` alone turns the cache off. `cache_dir` takes a path or None, so
    True and False are refused, and every option after the store is a keyword alone."""
    import wasiverse

    for flag in (False, True):
        with pytest.raises(TypeError, match="^cache_dir must be a path or None, not bool$"):
            wasiverse.Wasiverse(cache_dir=flag)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="positional argument"):
        wasiverse.Wasiverse(None, None)  # type: ignore[misc]
