"""Fuel counts the work of a C++ call that ends in an exception the program catches, as it
counts the work of one that returns.

kiwisolver's solver keeps an equality chain of n + 1 variables. Each of k calls either adds a
required equality the chain contradicts, which the C++ solver throws and the binding catches as
`UnsatisfiableConstraint` ("throw"), or adds and removes one it satisfies ("hold"). Both build a
row whose size grows with the chain, so their work grows with it. An engine that put the fuel
back to what was left before the call on a caught exception's edge would count the failing call
flat across the sizes. Each run is under one determinism seed, so its fuel repeats exactly.

Ten runs of Python with kiwisolver: about ten seconds."""

from __future__ import annotations

from pathlib import Path

import wasiverse

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

KIWI_CHAIN = """
import sys
import kiwisolver as kw
n, k, mode = int(sys.argv[1]), int(sys.argv[2]), sys.argv[3]
solver = kw.Solver()
v = [kw.Variable(f"v{i}") for i in range(n + 1)]
solver.addConstraint(v[0] == 0)
for i in range(n):
    solver.addConstraint(v[i + 1] == v[i] + 1)
caught = 0
for j in range(k):
    if mode == "throw":
        try:
            solver.addConstraint(v[n] == -1 - j)
        except kw.UnsatisfiableConstraint:
            caught += 1
    else:
        c = v[n] == n
        solver.addConstraint(c)
        solver.removeConstraint(c)
print(mode, k, caught)
"""
SIZES = (200, 2000)
CALLS = 50


def _fuel(n: int, k: int, mode: str) -> int:
    done = wasiverse.run(
        "python",
        ["-c", KIWI_CHAIN, str(n), str(k), mode],
        max_fuel=10**12,
        timeout_s=600,
        determinism=wasiverse.Determinism.deterministic(bytes(32)),
    )
    caught = k if mode == "throw" else 0
    assert (done.exit_code, done.stopped) == (0, None), done
    assert done.stdout == f"{mode} {k} {caught}\n".encode(), done
    assert done.fuel_used is not None, done
    return done.fuel_used


def test_a_failing_calls_fuel_grows_with_its_work(artifacts_ready: Path) -> None:
    """At 2,000 variables a failing call costs at least three times what it costs at 200, as a
    call that does not throw does (about ten times)."""
    per_call: dict[str, dict[int, int]] = {"throw": {}, "hold": {}}
    for n in SIZES:
        none = _fuel(n, 0, "hold")
        for mode in per_call:
            per_call[mode][n] = (_fuel(n, CALLS, mode) - none) // CALLS
    small, large = SIZES
    flat = [mode for mode, by in per_call.items() if by[large] < 3 * by[small]]
    assert flat == [], per_call
