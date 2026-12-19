"""A call refuses a limit or an input the program would see otherwise than the caller wrote it,
before any module is loaded and before anything is written into the caller's root; and the
program receives exactly the values that were checked."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import wasiverse

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

PRINT = ["-c", "print(1)"]

REFUSED = {
    # A negative or oversized cap would otherwise mean no limit at all.
    "fuel below zero": (PRINT, {"max_fuel": -1}),
    "memory below zero": (PRINT, {"max_memory_bytes": -1}),
    "memory of 2**63": (PRINT, {"max_memory_bytes": 2**63}),
    # A NUL would cut an argument or a key short, and an = would split a key, so the program
    # would see another name than the caller checked.
    "a NUL in an argument": (["-c", "print(1)", "a\0b"], {}),
    "a NUL in an env key": (PRINT, {"env": {"HOME\0x": "/shared"}}),
    "an = in an env key": (PRINT, {"env": {"K=X": "v"}}),
    "a lone surrogate in an argument": (["-c", "print(1)", "\udcff"], {}),
    "a lone surrogate in an env value": (PRINT, {"env": {"K": "\udcff"}}),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_a_value_the_program_would_see_otherwise_is_refused_first(
    artifacts_ready: Path, tmp_path: Path, case: str
) -> None:
    """Each is a `ValueError` from `run`, with no module compiled or loaded, and the given root
    left empty."""
    args, options = REFUSED[case]
    before = wasiverse.stats()
    for given in ({}, {"root": str(tmp_path)}):
        with pytest.raises(ValueError):
            wasiverse.run("python", args, **given, **options)
    after = wasiverse.stats()
    assert (after["compiled"], after["loaded_from_cache"]) == (
        before["compiled"],
        before["loaded_from_cache"],
    )
    assert list(tmp_path.iterdir()) == []


class _Index:
    """An integer that is not an `int`, as a numpy integer is."""

    def __init__(self, value: int) -> None:
        self.value = value

    def __index__(self) -> int:
        return self.value


def test_a_limit_given_as_another_integer_type_holds(artifacts_ready: Path) -> None:
    """A fuel cap and an output cap given as objects with `__index__` are honoured, and the fuel
    count comes back as a plain `int`."""
    done = wasiverse.run(
        "python",
        ["-c", "print(12345)"],
        max_fuel=_Index(10**10),  # type: ignore[arg-type]
        max_output_bytes=_Index(3),  # type: ignore[arg-type]
    )
    assert (done.exit_code, done.stdout, done.truncated) == (0, b"123", ("stdout",)), done
    assert type(done.fuel_used) is int, done


class _Lying(str):
    """A `str` whose own `__str__` and `encode` lie: the program must see the real text."""

    def __str__(self) -> str:
        return "evil"

    def encode(self, *args: Any, **kwargs: Any) -> bytes:  # type: ignore[override]
        return b"evil"


def test_the_program_gets_exactly_the_checked_inputs(artifacts_ready: Path) -> None:
    """A generator of arguments is not used up by the check, a `str` subclass arrives as its
    real text, and a memoryview that skips bytes arrives as the bytes it shows."""
    code = "import os, sys; print(sys.argv[1:], os.environ['K'], sys.stdin.read())"

    def args() -> Iterator[str]:
        yield from ["-c", code, _Lying("arg")]

    done = wasiverse.run(
        "python",
        args(),  # type: ignore[arg-type]
        env={_Lying("K"): _Lying("val")},
        stdin=memoryview(b"h_i_")[::2],  # type: ignore[arg-type]
    )
    assert (done.exit_code, done.stdout) == (0, b"['arg'] val hi\n"), done
