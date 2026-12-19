"""The `python` program's built-in regex answers as native regex: its group getters and capture
methods, a compiled pattern that pickles under its import name, and a timeout longer than a
32-bit count of the program's clock ticks can hold.
"""

from __future__ import annotations

from pathlib import Path

import wasiverse

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready
from tests_wasiverse._python_program_cases import python_json

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

GETTERS = """
import json, regex
p = regex.compile(r"(?P<a>\\w)(?P<b>\\d)+")
m = p.match("x12")
print(json.dumps({
    "groupindex": dict(p.groupindex),
    "pickled_data": type(p._pickled_data).__name__,
    "capturesdict": m.capturesdict(),
    "allcaptures": m.allcaptures(),
    "allspans": m.allspans(),
    "named sub": regex.sub(r"(?P<y>\\d{4})-(?P<m>\\d\\d)", r"\\g<m>/\\g<y>", "2026-10"),
}))
"""


def test_regex_group_getters_and_capture_methods_answer(artifacts_ready: Path) -> None:
    """Two getters and three methods called with no argument, which WebAssembly's strict
    function types once stopped, return native's values, and so does `regex.sub` with a
    named-group template, which reads `groupindex`."""
    assert python_json(GETTERS) == {
        "groupindex": {"a": 1, "b": 2},
        "pickled_data": "tuple",
        "capturesdict": {"a": ["x"], "b": ["1", "2"]},
        "allcaptures": [["x12"], ["x"], ["1", "2"]],
        "allspans": [[[0, 3]], [[0, 1]], [[1, 2], [2, 3]]],
        "named sub": "10/2026",
    }


PICKLE = """
import json, pickle, regex
p = regex.compile(r"(?P<word>\\w+)\\s(?P<num>\\d+)", regex.I | regex.V1)
data = pickle.dumps(p, protocol=5)
back = pickle.loads(data)
print(json.dumps({
    "names": b"regex._regex" in data,
    "pattern": back.pattern == p.pattern,
    "flags": back.flags == p.flags,
    "groupindex": dict(back.groupindex) == dict(p.groupindex),
    "match": back.match("Abc 12").groupdict(),
    "module": [regex._regex.__name__, regex._regex.compile.__module__],
}))
"""


def test_a_pickled_pattern_loads_back_equal(artifacts_ready: Path) -> None:
    """A compiled pattern pickles and loads back with its pattern, flags and groupindex. Its
    pickle names the module `regex._regex`, the name a built-in module keeps only when it is set
    up inside its package; under a top-level `_regex` the pickle could not be made."""
    assert python_json(PICKLE) == {
        "names": True,
        "pattern": True,
        "flags": True,
        "groupindex": True,
        "match": {"word": "Abc", "num": "12"},
        "module": ["regex._regex", "regex._regex"],
    }


TIMEOUTS = """
import json, time, regex
now = lambda: time.clock_gettime_ns(time.CLOCK_MONOTONIC)
p = regex.compile(r"(a|aa)+$")
s = "a" * 20 + "!"
out = {}
for t in (0, 2.0, 3, 1e9, 1e13, float("inf")):
    t0 = now()
    try:
        out[repr(t)] = ["completed", repr(p.search(s, timeout=t))]
    except TimeoutError:
        out[repr(t)] = ["TimeoutError"]
    out[repr(t)].append(now() - t0)
print(json.dumps(out))
"""


def test_a_timeout_past_2_147_seconds_fires(artifacts_ready: Path) -> None:
    """`timeout=3` raises TimeoutError after 3 seconds of the program's clock. At 10**9 ticks a
    second, a count in 32 bits saturates at 2.147 seconds, past which a timeout would never fire.
    The program's clock is virtual and steps 2 ms per read, so nothing is timed on the host: the
    search would take about 4.7 seconds of that clock to fail. `timeout=inf` and timeouts too
    large for the count mean no timeout."""
    clock = wasiverse.Determinism(monotonic_start_ns=0, tick_per_call_ns=2_000_000)
    out = python_json(TIMEOUTS, determinism=clock, max_fuel=5 * 10**9)
    assert out["3"][0] == "TimeoutError" and 3.0e9 <= out["3"][1] <= 3.1e9, out["3"]
    assert out["2.0"][0] == "TimeoutError", out["2.0"]
    assert out["0"][0] == "TimeoutError", out["0"]
    for t in ("1000000000.0", "10000000000000.0", "inf"):
        assert out[t][:2] == ["completed", "None"], (t, out[t])
