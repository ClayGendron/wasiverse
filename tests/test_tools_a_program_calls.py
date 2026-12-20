"""A program calls the tools its caller offers: the calls, the checks before a tool runs, what
the program is told, and the record the caller gets back."""

from __future__ import annotations

import contextvars
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse.tools import Tool, ToolCall, ToolDenied, tool

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

TOOL_PROGRAM = """
from host import tools
import pandas
r = tools.lookup_region("EMEA")
df = pandas.DataFrame(r["months"])
print(r["code"], int(df["sales"].sum()), list(df.columns))
print(tools.reverse(b"abc\\x00"))
"""


def _region_tools() -> list[Tool]:
    @tool(read_only=True)
    def lookup_region(code: str) -> dict[str, Any]:
        """Look up a sales region by its code.

        Args:
            code: The region code, such as "EMEA".
        """
        return {"code": code, "months": [{"month": m, "sales": 10 * m} for m in (1, 2, 3)]}

    @tool
    def reverse(data: bytes) -> bytes:
        """Reverse some bytes."""
        return data[::-1]

    return [lookup_region, reverse]


def _outcomes(done: wasiverse.Completed) -> list[tuple[str | None, str | None, str]]:
    assert done.tools is not None, done
    return [(o.op, o.tool, o.outcome) for o in done.tools.outcomes]


def test_a_program_calls_two_tools_and_the_record_lists_each_call(artifacts_ready: Path) -> None:
    """The program imports the tools, feeds one result to pandas and sends bytes both ways; the
    record lists the discovery and both calls, on an exit and on a stop alike, and a run
    without tools keeps no record."""
    done = wasiverse.run("python", ["-c", TOOL_PROGRAM], tools=_region_tools())
    assert (done.exit_code, done.stdout) == (0, b"EMEA 60 ['month', 'sales']\nb'\\x00cba'\n"), done
    assert _outcomes(done) == [
        ("list", None, "ok"),
        ("call", "lookup_region", "ok"),
        ("call", "reverse", "ok"),
    ]
    assert done.tools is not None
    assert (done.tools.requests, done.tools.unlisted) == (3, 0)
    assert wasiverse.run("python", ["-c", "pass"]).tools is None

    spin = "from host import tools\ntools.reverse(b'x')\nwhile True: pass\n"
    done = wasiverse.run("python", ["-c", spin], tools=_region_tools(), max_fuel=10**9)
    assert (done.exit_code, done.stopped) == (None, "out of fuel"), done
    assert _outcomes(done) == [("list", None, "ok"), ("call", "reverse", "ok")]


FORGED = """
import _host, json
for args in ({"n": "seven"}, {"n": 7, "extra": 1}):
    frame = {"v": 1, "id": 1, "op": "call", "tool": "count", "args": args}
    answer = json.loads(_host.call(json.dumps(frame).encode()))
    print(answer["ok"], answer["error"]["kind"])
"""


def test_a_frame_the_program_writes_itself_is_checked_before_the_gate(
    artifacts_ready: Path,
) -> None:
    """Frames the program writes past its `host` package are checked against the tool's
    schema before the gate or the tool sees them."""
    calls: list[int] = []
    gated: list[ToolCall] = []

    @tool
    def count(n: int) -> int:
        """Count."""
        calls.append(n)
        return n

    done = wasiverse.run("python", ["-c", FORGED], tools=[count], gate=gated.append)
    assert done.exit_code == 0, done
    assert done.stdout.decode().splitlines() == ["False invalid_arguments"] * 2, done
    assert (calls, gated) == ([], [])
    assert [o.outcome for o in _record(done).outcomes] == ["invalid_arguments"] * 2


def _record(done: wasiverse.Completed) -> Any:
    assert done.tools is not None, done
    return done.tools


HUGE_FRAMES = """
import _host, json
frame = bytes(256 * 2**20)
for _ in range(4):
    print(json.loads(_host.call(frame))["error"]["kind"])
"""


def test_a_huge_frame_is_answered_too_large_and_the_program_runs_on(
    artifacts_ready: Path,
) -> None:
    """Four frames of 256 MiB are each answered `too_large` from their length alone; the record
    gives each frame's size, and the program exits 0."""
    done = wasiverse.run("python", ["-c", HUGE_FRAMES], tools=_region_tools())
    assert (done.exit_code, done.stdout) == (0, b"too_large\n" * 4), done
    assert [(o.op, o.outcome, o.request_bytes) for o in _record(done).outcomes] == [
        (None, "too_large", 256 * 2**20)
    ] * 4


GATED = """
from host import tools
try:
    tools.count(n=3)
except PermissionError as e:
    print(type(e).__name__, e)
"""


def test_a_gate_refuses_before_the_tool_runs(artifacts_ready: Path) -> None:
    """The gate refuses: the program catches a `PermissionError` carrying the gate's message,
    the tool never runs, and the record says `denied` with that message."""
    calls: list[int] = []

    @tool
    def count(n: int) -> int:
        """Count."""
        calls.append(n)
        return n

    def gate(call: ToolCall) -> bool:
        raise ToolDenied(f"{call.tool.name} is not allowed today")

    done = wasiverse.run("python", ["-c", GATED], tools=[count], gate=gate)
    assert (done.exit_code, done.stdout) == (0, b"ToolDenied count is not allowed today\n"), done
    assert calls == []
    last = _record(done).outcomes[-1]
    assert (last.outcome, last.message) == ("denied", "count is not allowed today")


FAULTY = """
from host import tools
try:
    tools.open_db()
except Exception as e:
    print(type(e).__name__, e)
tools.open_db()
"""


def test_a_tool_fault_stays_on_the_host(artifacts_ready: Path) -> None:
    """A tool raises a `KeyError` naming a host path. The program is told only that the tool
    failed; the path stays in the caller's record."""
    secret = "/srv/private/customers-4417.db"

    @tool
    def open_db() -> int:
        """Open the database."""
        raise KeyError(secret)

    done = wasiverse.run("python", ["-c", FAULTY], tools=[open_db])
    assert done.exit_code == 1, done
    assert done.stdout == b"ToolError open_db failed (internal error)\n", done
    assert secret.encode() not in done.stdout + done.stderr
    assert b"open_db failed (internal error)" in done.stderr
    faults = [o.fault for o in _record(done).outcomes[1:]]
    assert len(faults) == 2 and all(f is not None and f.startswith("KeyError") for f in faults)
    assert secret in str(faults[-1])


BUDGET = """
from host import tools, ToolBudgetExceeded
seen = []
for i in range(6):
    try:
        seen.append(tools.reverse(b"ab"))
    except ToolBudgetExceeded:
        seen.append("budget")
print(seen)
"""


def test_the_tool_request_limit_counts_every_frame_and_the_program_runs_on(
    artifacts_ready: Path,
) -> None:
    """`max_tool_requests=3` counts every frame, the discovery included: of seven frames, three
    are answered and four refused, and the program runs on."""
    done = wasiverse.run("python", ["-c", BUDGET], tools=_region_tools(), max_tool_requests=3)
    assert done.exit_code == 0, done
    assert done.stdout == b"[b'ba', b'ba', 'budget', 'budget', 'budget', 'budget']\n", done
    assert _record(done).requests == 7
    assert [o.outcome for o in _record(done).outcomes] == ["ok"] * 3 + ["budget_exceeded"] * 4


DISCOVERY_REFUSED = """
try:
    from host import tools
except ImportError as e:
    print("ImportError", e)
else:
    print("found", sorted(tools.__all__))
"""


@pytest.mark.parametrize(
    "limit", [{"max_tool_requests": 0}, {"max_tool_request_bytes": 0}], ids=["requests", "bytes"]
)
def test_a_refused_discovery_frame_is_an_import_error(
    artifacts_ready: Path, limit: dict[str, int]
) -> None:
    """When the program's discovery frame is itself refused, `from host import tools` raises
    `ImportError` naming the refusal, not `ToolBudgetExceeded`; no tool runs and the record holds
    the one refused frame."""
    ran: list[bytes] = []

    @tool
    def store(data: bytes) -> int:
        """Store some bytes."""
        ran.append(data)
        return len(data)

    done = wasiverse.run("python", ["-c", DISCOVERY_REFUSED], tools=[store], **limit)  # type: ignore[arg-type]
    assert done.exit_code == 0, done
    assert done.stdout.startswith(
        b"ImportError the host refused the tool list (budget_exceeded): "
    ), done
    assert [(o.op, o.outcome) for o in _record(done).outcomes] == [(None, "budget_exceeded")]
    assert ran == []


def test_a_tool_runs_off_the_programs_thread_in_a_copy_of_the_callers_context(
    artifacts_ready: Path,
) -> None:
    """A tool runs on a thread of its own, and sees the context variables its caller set."""
    request: contextvars.ContextVar[str] = contextvars.ContextVar("request")
    seen: list[int] = []

    @tool
    def where() -> str:
        """Say what it sees."""
        seen.append(threading.get_ident())
        return request.get("no context")

    def call() -> wasiverse.Completed:
        request.set("from the caller")
        return wasiverse.run(
            "python", ["-c", "from host import tools\nprint(tools.where())"], tools=[where]
        )

    done = contextvars.copy_context().run(call)
    assert done.stdout == b"from the caller\n", done
    assert seen and seen[0] != threading.get_ident()


TWO_CALLS = "from host import tools\nprint(tools.nap(1), tools.nap(2))\n"


def test_fuel_counts_only_the_programs_work_across_tool_calls(artifacts_ready: Path) -> None:
    """One program makes two tool calls, run twice with its tool sleeping different amounts.
    Under a fixed seed, so no clock or entropy moves the count, both runs spend the same fuel:
    the time a tool takes is never counted as the program's work."""
    pause = {"s": 0.0}

    @tool
    def nap(n: int) -> int:
        """Sleep a little: a perturbation, not a measurement."""
        time.sleep(pause["s"])
        return n

    determinism = wasiverse.Determinism.deterministic(bytes(range(32)))
    used = []
    for pause["s"] in (0.05, 0.0):
        done = wasiverse.run("python", ["-c", TWO_CALLS], tools=[nap], determinism=determinism)
        assert (done.exit_code, done.stdout) == (0, b"1 2\n"), done
        assert [o.outcome for o in _record(done).outcomes] == ["ok"] * 3
        used.append(done.fuel_used)
    assert used[0] is not None and used[0] > 0, used
    assert used[0] == used[1], used


LISTS_FIRST = r"""
import _host, json
frame = json.dumps({"v": 1, "id": 1, "op": "list"}).encode()
for _ in range(1000):
    _host.call(frame)
from host import tools
for i in range(4):
    try:
        tools.stall()
    except TimeoutError:
        pass
print("done")
"""


def test_abandoned_calls_are_counted_past_the_listed_outcomes(artifacts_ready: Path) -> None:
    """With no request limit, a program spends the record's 1,000 listed outcomes on `list`
    frames, then leaves four tool calls running. The record's `abandoned` still counts them,
    though none of them is listed."""
    release = threading.Event()

    @tool(timeout_s=0.05)
    def stall() -> int:
        """Wait for the check."""
        release.wait(60)
        return 1

    try:
        done = wasiverse.run("python", ["-c", LISTS_FIRST], tools=[stall], max_tool_requests=None)
    finally:
        release.set()
    assert (done.exit_code, done.stdout) == (0, b"done\n"), done
    record = _record(done)
    assert (record.requests, len(record.outcomes), record.unlisted) == (1005, 1000, 5)
    assert sum(o.abandoned for o in record.outcomes) == 0
    assert record.abandoned == 4
