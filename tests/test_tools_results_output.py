"""Tests for raw host door, wasiverse.tools, on_output/OutputFeed, and results/figures."""

from __future__ import annotations

import asyncio
import functools
import threading
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse.tools import PROTOCOL_VERSION, ToolCall, ToolDenied, ToolError, stubs, tool

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]


def test_raw_host_door_and_pre_copy_cap(artifacts_ready: Path) -> None:
    seen: list[bytes] = []

    def _echo(req: bytes) -> bytes:
        seen.append(req)
        return req.upper()

    done = wasiverse.run(
        "python",
        [
            "-c",
            "import _host\n"
            "assert _host.call(b'hello') == b'HELLO'\n"
            "try:\n"
            "    _host.call(b'x' * 2048)\n"
            "    raise AssertionError('expected oversize failure')\n"
            "except OSError:\n"
            "    pass\n"
            "print('door-ok')\n",
        ],
        on_host_call=_echo,
        max_host_call_bytes=128,
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout.strip() == b"door-ok"
    assert seen == [b"hello"]


def test_each_entry_limits_raw_host_requests_given_on_the_call(artifacts_ready: Path) -> None:
    """`max_host_call_bytes` given on the call, or on the session for its turns, refuses a
    longer request before the host sees it, whether it is an int or has `__index__`."""

    class Index:
        def __index__(self) -> int:
            return 3

    code = (
        "import _host\n"
        "try:\n    _host.call(b'abcd')\nexcept OSError:\n    print('refused')\n"
        "print(_host.call(b'abc').decode())"
    )
    seen: list[bytes] = []

    def echo(frame: bytes) -> bytes:
        seen.append(frame)
        return frame

    once = wasiverse.run("python", ["-c", code], on_host_call=echo, max_host_call_bytes=Index())  # type: ignore[arg-type]
    awaited = asyncio.run(
        wasiverse.run_async("python", ["-c", code], on_host_call=echo, max_host_call_bytes=3)
    )
    with wasiverse.open_session(
        "python", on_host_call=echo, max_host_call_bytes=Index()
    ) as session:  # type: ignore[arg-type]
        turn = session.run(code)
        next_turn = asyncio.run(session.run_async(code))
    for done in (once, awaited, turn, next_turn):
        assert (done.exit_code, done.stdout, done.stopped) == (0, b"refused\nabc\n", None), done
    assert seen == [b"abc"] * 4


def test_tools_protocol_gate_stubs_budget_and_async_tools(artifacts_ready: Path) -> None:
    assert PROTOCOL_VERSION == 1

    @tool(read_only=True)
    def add(a: int, b: int = 1) -> int:
        """Add two integers."""
        if a < 0:
            raise ToolError("a must be non-negative")
        return a + b

    stub_text = stubs([add])
    assert "def add(" in stub_text

    def _gate(call: ToolCall) -> bool:
        if call.arguments.get("a") == 999:
            raise ToolDenied("999 is blocked")
        return True

    done = wasiverse.run(
        "python",
        [
            "-c",
            "from host import tools\n"
            "print('sum', tools.add(a=40, b=2))\n"
            "for kwargs, want in [({'a': -1}, 'tool_error'), ({'a': 999}, 'denied')]:\n"
            "    try:\n"
            "        tools.add(**kwargs)\n"
            "    except Exception as e:\n"
            "        print(want, type(e).__name__, str(e))\n",
        ],
        tools=[add],
        gate=_gate,
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    out_lines = done.stdout.decode("utf-8").splitlines()
    assert out_lines[0] == "sum 42"
    assert any("tool_error" in ln and "non-negative" in ln for ln in out_lines)
    assert any("denied" in ln and "999 is blocked" in ln for ln in out_lines)
    assert done.tools is not None
    assert done.tools.requests >= 4
    kinds = [o.outcome for o in done.tools.outcomes]
    assert "ok" in kinds and "tool_error" in kinds and "denied" in kinds

    # Async tool + async gate executed on caller's event loop under run_async.
    async def _run_async_tools() -> None:
        @tool
        async def greet_async(who: str) -> str:
            """Return an async greeting."""
            await asyncio.sleep(0)
            return f"hi {who}"

        async def _async_gate(call: ToolCall) -> bool:
            await asyncio.sleep(0)
            return call.arguments["who"] != "forbidden"

        res = await wasiverse.run_async(
            "python",
            ["-c", "from host import tools; print(tools.greet_async(who='wasiverse'))"],
            tools=[greet_async],
            gate=_async_gate,
        )
        assert res.exit_code == 0, res.stderr.decode("utf-8", "replace")
        assert res.stdout.strip() == b"hi wasiverse"
        assert res.tools is not None and res.tools.abandoned == 0

    asyncio.run(_run_async_tools())


def test_sync_tool_timeout_tracks_abandoned_in_stats(artifacts_ready: Path) -> None:
    from wasiverse._process import process

    fake_now = [100.0]
    release = threading.Event()
    entered = threading.Event()

    def _clock() -> float:
        if entered.is_set():
            fake_now[0] += 15.0
        return fake_now[0]

    process().clock = _clock

    @tool(timeout_s=10.0)
    def slow_tool() -> str:
        """Signal entry so injectable clock advances past timeout_s, then block until released."""
        entered.set()
        release.wait(5.0)
        return "late"

    try:
        done = wasiverse.run(
            "python",
            [
                "-c",
                "from host import tools\n"
                "try:\n"
                "    tools.slow_tool()\n"
                "except Exception as e:\n"
                "    print('caught', str(e))\n",
            ],
            tools=[slow_tool],
            timeout_s=None,
        )
        assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
        assert b"timed out" in done.stdout
        assert entered.is_set()
        assert done.tools is not None
        assert done.tools.abandoned == 1
        assert wasiverse.stats()["tool_threads_running"] >= 1
    finally:
        release.set()


def test_the_process_counts_the_tool_calls_it_left_running(artifacts_ready: Path) -> None:
    """A call answered as timed out is counted as left running across the process until its
    function returns, beside the per-run count."""
    from wasiverse._process import process

    fake_now = [100.0]
    release = threading.Event()
    entered = threading.Event()

    def _clock() -> float:
        if entered.is_set():
            fake_now[0] += 15.0
        return fake_now[0]

    process().clock = _clock

    @tool(timeout_s=10.0)
    def held() -> str:
        """Signal entry so the clock passes the limit, then wait until released."""
        entered.set()
        release.wait(30.0)
        return "late"

    # A call an earlier test left running takes itself off the count as its thread ends, so
    # the count is read once no tool thread is running.
    for _ in range(3000):
        if wasiverse.stats()["tool_threads_running"] == 0:
            break
        threading.Event().wait(0.01)
    # A wait that gave up fails here, by name, rather than as a wrong count further on.
    assert wasiverse.stats()["tool_threads_running"] == 0
    before = wasiverse.stats()["tool_calls_left_running"]
    try:
        done = wasiverse.run(
            "python",
            ["-c", "from host import tools\ntry:\n    tools.held()\nexcept Exception:\n    pass\n"],
            tools=[held],
            timeout_s=None,
        )
        assert done.tools is not None and done.tools.abandoned == 1
        assert wasiverse.stats()["tool_calls_left_running"] == before + 1
    finally:
        release.set()
    # The call's thread says the call ended as the thread ends, just after the function.
    for _ in range(3000):
        if wasiverse.stats()["tool_calls_left_running"] == before:
            break
        threading.Event().wait(0.01)
    assert wasiverse.stats()["tool_calls_left_running"] == before


def test_the_gate_never_sees_a_call_that_names_a_bound_keyword(artifacts_ready: Path) -> None:
    """A keyword a tool binds is not the program's to set. A call that names one is refused
    as the arguments are checked, before the gate is asked, so no gate judges or records a
    value the tool would never be given."""
    seen: list[dict[str, object]] = []
    ran: list[str] = []

    def transfer(to: str, amount: int, account: str) -> str:
        ran.append(account)
        return "sent"

    bound = tool(
        functools.partial(transfer, account="ops"),
        name="transfer",
        input_schema={"type": "object"},
    )

    def _gate(call: ToolCall) -> bool:
        seen.append(dict(call.arguments))
        return True

    done = wasiverse.run(
        "python",
        [
            "-c",
            "import _host, json\n"
            "def call(args):\n"
            "    frame = {'v': 1, 'id': 1, 'op': 'call', 'tool': 'transfer', 'args': args}\n"
            "    return json.loads(_host.call(json.dumps(frame).encode()))\n"
            "print(json.dumps(call({'to': 'x', 'amount': 5, 'account': 'mine'})))\n"
            "print(json.dumps(call({'to': 'x', 'amount': 5})))\n",
        ],
        tools=[bound],
        gate=_gate,
    )
    assert done.exit_code == 0, done.stderr
    refused, sent = done.stdout.decode().splitlines()
    assert "invalid_arguments" in refused and "unknown argument" in refused, refused
    assert "sent" in sent and "invalid_arguments" not in sent, sent
    assert seen == [{"to": "x", "amount": 5}]
    assert ran == ["ops"]


def test_async_gate_with_sync_tool_runs_sync_tool_off_event_loop(artifacts_ready: Path) -> None:
    async def _run() -> None:
        loop_tid = threading.get_ident()
        seen_tids: list[int] = []

        @tool
        def sync_worker(val: int) -> int:
            """Record worker thread id and double val."""
            seen_tids.append(threading.get_ident())
            return val * 2

        async def _async_gate(call: ToolCall) -> bool:
            await asyncio.sleep(0)
            return call.arguments["val"] > 0

        res = await wasiverse.run_async(
            "python",
            ["-c", "from host import tools; print(tools.sync_worker(val=21))"],
            tools=[sync_worker],
            gate=_async_gate,
        )
        assert res.exit_code == 0, res.stderr.decode("utf-8", "replace")
        assert res.stdout.strip() == b"42"
        assert len(seen_tids) == 1
        assert seen_tids[0] != loop_tid

    asyncio.run(_run())


def test_on_output_streaming_cut_and_output_feed(artifacts_ready: Path) -> None:
    chunks: list[wasiverse.OutputChunk] = []
    done = wasiverse.run(
        "python",
        [
            "-c",
            "import sys\n"
            "sys.stdout.write('hello ')\n"
            "sys.stdout.flush()\n"
            "sys.stdout.write('A' * 100)\n",
        ],
        max_output_bytes=20,
        on_output=chunks.append,
    )
    assert done.exit_code == 0
    assert any(c.truncated for c in chunks)
    delivered = b"".join(c.data for c in chunks if c.stream == "stdout")
    assert len(delivered) == 20
    assert delivered.startswith(b"hello ")

    # OutputFeed with run_async + reuse refusal.
    async def _feed_test() -> None:
        feed = wasiverse.OutputFeed()
        task = asyncio.create_task(
            wasiverse.run_async("python", ["-c", "print('line1'); print('line2')"], on_output=feed)
        )
        got = [chunk async for chunk in feed.follow(task)]
        res = await task
        assert res.exit_code == 0
        assert b"".join(c.data for c in got) == b"line1\nline2\n"
        with pytest.raises(TypeError, match="one call"):
            await wasiverse.run_async("python", ["-c", "print(1)"], on_output=feed)

    asyncio.run(_feed_test())


def test_results_and_figures_capture_with_live_stream_offsets(artifacts_ready: Path) -> None:
    done = wasiverse.run(
        "python",
        [
            "-c",
            "import sys\nprint('before')\ndisplay({'k': 1})\nprint('after')\n40 + 2\n",
        ],
        results=True,
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.value is not None
    assert done.value.data["text/plain"] == "42"
    assert len(done.displays) == 1
    assert done.displays[0].stdout_at == len(b"before\n")
    assert done.value.stdout_at == len(b"before\nafter\n")

    # Figures mode captures matplotlib plots as image/png bytes (matplotlib needs writable root).
    fig_done = wasiverse.run(
        "python",
        [
            "-c",
            "import matplotlib.pyplot as plt\n"
            "plt.figure(figsize=(2, 1))\n"
            "plt.plot([0, 1], [0, 1])\n",
        ],
        root=True,
        results=True,
        figures=True,
    )
    assert fig_done.exit_code == 0, fig_done.stderr.decode("utf-8", "replace")
    assert len(fig_done.displays) == 1
    png = fig_done.displays[0].data.get("image/png")
    assert isinstance(png, bytes) and png.startswith(b"\x89PNG\r\n\x1a\n")


BYTES_BUDGET = """
from host import tools, ToolBudgetExceeded
seen = []
for data in (b"x" * 300_000, b"x" * 300_000, b"x" * 300_000, b"ab"):
    try:
        seen.append(tools.store(data))
    except ToolBudgetExceeded:
        seen.append("budget")
print(seen)
"""


def test_the_tool_request_byte_budget_holds_as_the_record_shows(artifacts_ready: Path) -> None:
    """Under `max_tool_request_bytes=1_000_000` the third 300,000-byte call (a frame of about
    400,000 bytes, since bytes cross as base64) would pass the budget: it is refused unread, its
    tool never runs, and a small call after it fits. The record lists each frame with its size,
    and the frames served stay within the budget. With the default budget every call is served."""
    ran: list[int] = []

    @tool
    def store(data: bytes) -> int:
        """Store some bytes."""
        ran.append(len(data))
        return len(data)

    done = wasiverse.run(
        "python", ["-c", BYTES_BUDGET], tools=[store], max_tool_request_bytes=1_000_000
    )
    assert done.exit_code == 0, done
    assert done.stdout == b"[300000, 300000, 'budget', 2]\n", done
    assert ran == [300_000, 300_000, 2]
    assert done.tools is not None
    outcomes = done.tools.outcomes
    assert [(o.op, o.outcome) for o in outcomes] == [
        ("list", "ok"),
        ("call", "ok"),
        ("call", "ok"),
        (None, "budget_exceeded"),
        ("call", "ok"),
    ], outcomes
    refused = outcomes[3]
    assert refused.message is not None and "bytes" in refused.message
    served = [o.request_bytes for o in outcomes if o.outcome == "ok"]
    assert all(o.request_bytes > 0 and o.response_bytes > 0 for o in outcomes)
    assert sum(served) <= 1_000_000 < sum(served) + refused.request_bytes
    assert done.tools.requests == 5 and done.tools.unlisted == 0

    ran.clear()
    done = wasiverse.run("python", ["-c", BYTES_BUDGET], tools=[store])
    assert done.exit_code == 0, done
    assert done.stdout == b"[300000, 300000, 300000, 2]\n", done
    assert done.tools is not None
    assert [o.outcome for o in done.tools.outcomes] == ["ok"] * 5


NO_TOOLS = """
try:
    from host import tools
except ImportError as e:
    print("ImportError", e)
else:
    print("imported", sorted(tools.__all__))
"""


@pytest.mark.parametrize("given", [None, []], ids=["absent", "empty"])
def test_no_tools_means_no_tool_protocol(artifacts_ready: Path, given: list[Any] | None) -> None:
    """An absent and an empty tools list are the same: the program finds no tool protocol, and
    the call keeps no tool record."""
    done = wasiverse.run("python", ["-c", NO_TOOLS], tools=given)
    assert done.exit_code == 0, done
    assert done.stdout.startswith(b"ImportError"), done
    assert done.tools is None


def test_a_tool_that_returns_bytes_hands_the_program_bytes(artifacts_ready: Path) -> None:
    """Bytes a tool returns reach the program as bytes, inside a list and a dict as well."""

    @tool
    def flip(data: bytes) -> Any:
        """Reverse the bytes."""
        return {"flipped": data[::-1], "parts": [data[:1], b""]}

    code = "from host import tools\nprint(tools.flip(b'\\x00\\xffab'))\n"
    done = wasiverse.run("python", ["-c", code], tools=[flip])
    assert done.exit_code == 0, done
    assert done.stdout == b"{'flipped': b'ba\\xff\\x00', 'parts': [b'\\x00', b'']}\n", done


@tool
def measure(text: str) -> int:
    """Say how long the text is."""
    return len(text)


_SEND = (
    "from host import tools\n"
    "try:\n"
    "    tools.measure(text='x' * SIZE)\n"
    "    print('served')\n"
    "except Exception as e:\n"
    "    print(type(e).__name__, getattr(e, 'kind', None))\n"
)


@pytest.mark.parametrize(
    ("size", "options", "kind"),
    [
        # Past the larger of the two caps: refused from its length, before it is copied.
        (1_500_000, {"max_output_bytes": 1000}, "too_large"),
        # Under that cap, for a display's room is larger, but over the tool request's own.
        (1_500_000, {"max_output_bytes": 1 << 20}, "too_large"),
        # Under both caps, and past the run's budget of tool request bytes.
        (3000, {"max_output_bytes": 1 << 20, "max_tool_request_bytes": 2000}, "budget_exceeded"),
    ],
    ids=["past-both-caps", "past-the-tool-cap", "past-the-byte-budget"],
)
def test_a_tool_frame_is_the_tool_hosts_while_results_are_on(
    artifacts_ready: Path, size: int, options: dict[str, Any], kind: str
) -> None:
    """With results on, a tool request too large for the protocol or past its budget is answered
    with the tool protocol's own kind and counted in the tool record, as with results off."""
    done = wasiverse.run(
        "python",
        ["-c", _SEND.replace("SIZE", str(size))],
        tools=[measure],
        results=True,
        **options,
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert done.stdout.decode().split()[-1] == kind, done.stdout
    assert done.tools is not None
    # The program lists the tools first, then sends the call.
    assert [o.outcome for o in done.tools.outcomes] == ["ok", kind]
    assert done.tools.requests == 2


def test_a_display_past_the_copy_cap_with_tools_on_arrives_cut_and_says_so(
    artifacts_ready: Path,
) -> None:
    """With tools and results on, a display of two megabytes is past every cap the engine
    copies to. The answer names the room left, the program sends it again cut to fit, and the
    run says its displays were cut."""
    done = wasiverse.run(
        "python",
        ["-c", "display('a' * 2_000_000)\nprint('after')\n"],
        tools=[measure],
        results=True,
        max_output_bytes=4096,
    )
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert b"after" in done.stdout
    assert len(done.displays) == 1, done
    shown = done.displays[0].data["text/plain"]
    assert 0 < len(shown) <= 4096
    assert done.displays_truncated


def test_a_turn_with_no_output_limit_keeps_no_copy_cap_from_the_turn_before(
    artifacts_ready: Path,
) -> None:
    """Each turn sets the engine's copy cap afresh: a turn with no output limit after one with
    a small limit still receives a display of five thousand bytes whole."""
    with wasiverse.open_session("python", results=True) as sess:
        sess.run("1", max_output_bytes=10)
        done = sess.run("display('a' * 5000)", max_output_bytes=None)
    assert done.exit_code == 0, done.stderr.decode("utf-8", "replace")
    assert len(done.displays) == 1, done
    assert done.displays[0].data["text/plain"] == repr("a" * 5000)
    assert not done.displays_truncated
