"""A program that sends its host a very large display, and what that costs the host.

With `results=True` a Python program sends each display and its last value to the host as a
frame. A hostile program can make the frame as large as its memory allows, and shape it so that
reading it is costly: thousands of empty objects, or a long string of escapes. The host judges a
frame before it decodes it, so it holds no more than a few times the frame's length.
"""

from __future__ import annotations

import tracemalloc
from collections.abc import Callable
from typing import Any

import pytest
import wasiverse
from wasiverse.tools import tool

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

pytestmark = pytest.mark.usefixtures("artifacts_ready")

MiB = 1 << 20
ROOM = MiB
FRAME = 6 * ROOM

# The program builds a frame `size` bytes long of the shape asked: a display of one long string
# (of plain characters, ending in one of four bytes, or of escapes), or a display or tool call of
# empty objects. It prints the frame's length and the host's answer.
FRAME_PROGRAM = r"""
import _host, sys
shape, size = sys.argv[1], int(sys.argv[2])
if shape in ("string", "astral", "escapes"):
    head = b'{"v":1,"id":1,"op":"display","value":false,"data":{"text/plain":"'
    last = b"x" if shape == "string" else chr(0x1F600).encode()
    unit = b"\\u0041" if shape == "escapes" else b"x"
    frame = head + unit * ((size - len(head) - len(last) - 3) // len(unit)) + last + b'"}}'
else:
    head = b'{"v":1,"id":1,"op":"%s","tool":"total","args":{"xs":[' % shape.encode()
    frame = head + b"{}," * ((size - len(head) - 4) // 3) + b"{}]}}"
answer = _host.call(frame)
print(len(frame), answer.decode()[:300])
"""


@tool
def total(xs: list[int]) -> int:
    """Add the numbers."""
    return sum(xs)


def _host_peak(call: Callable[[], Any]) -> tuple[Any, int]:
    """What `call()` returns and the most bytes the host's Python held at once during it, above
    what it held before. tracemalloc sees every allocation of the host's Python and none of the
    program's memory, which the engine maps apart."""
    started = not tracemalloc.is_tracing()
    if started:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        done = call()
        peak = tracemalloc.get_traced_memory()[1] - before
    finally:
        if started:
            tracemalloc.stop()
    return done, peak


@pytest.mark.parametrize(
    ("shape", "size", "room", "with_tools", "said", "most"),
    [
        ("display", FRAME, ROOM, False, '"kind":"protocol"', 3 * FRAME),
        ("call", FRAME, ROOM, True, '"kind":"too_large"', 3 * FRAME),
        ("astral", FRAME, ROOM, False, '"kind":"too_large"', 3 * FRAME),
        ("escapes", FRAME, ROOM, False, '"kept":true', 40 * ROOM),
        ("string", 3 * MiB, 4 * MiB, False, '"kept":true', 4 * 3 * MiB),
        ("astral", 3 * MiB, 4 * MiB, False, '"kept":true', 10 * 3 * MiB),
    ],
    ids=[
        "a display of empty objects",
        "a tool call of empty objects",
        "one long string past the room, one character of four bytes",
        "escapes that fit the room, one character of four bytes",
        "one long string",
        "one long string, one character of four bytes",
    ],
)
def test_a_display_frame_costs_the_host_about_its_length(
    shape: str, size: int, room: int, with_tools: bool, said: str, most: int
) -> None:
    """A frame of six times the room made of empty objects, as a display or as a tool call, is
    refused before it is parsed; a string past the room is refused before it is decoded. A frame
    that fits is kept and costs a few times its length, up to four bytes a character once one
    needs four. The worst, escapes whose text fits the room with one four-byte character, holds
    under 40 times the room."""
    kwargs: dict[str, Any] = {"results": True, "max_output_bytes": room}
    if with_tools:
        kwargs["tools"] = [total]
    wasiverse.run("python", ["-c", FRAME_PROGRAM, "string", "200"], **kwargs)  # warm, uncounted
    done, peak = _host_peak(
        lambda: wasiverse.run("python", ["-c", FRAME_PROGRAM, shape, str(size)], **kwargs)
    )
    assert (done.exit_code, done.stopped) == (0, None), done.stderr[-1500:]
    length, answer = done.stdout.decode().split(" ", 1)
    assert size - 8 < int(length) <= size and said in answer, answer
    if said == '"kept":true' and shape != "escapes":
        assert done.displays and len(done.displays[0].data["text/plain"]) > size - 100
    assert peak <= most, f"the host held {peak:,} bytes for a frame of {size:,}"


# A value and a display, each two MiB of text: larger than the default limit on a raw host
# request, well under the default output limit, and far under the 4 MiB at which a frame with no
# output limit is known to fail the call.
LARGE_VALUE = "'x' * (2 << 20)"
LARGE_DISPLAY = "display('y' * (2 << 20))\nprint('after')"


@pytest.mark.parametrize("limit", ["default", "none"])
def test_a_large_value_and_display_are_kept_when_output_has_room(limit: str) -> None:
    """A two MiB value and a two MiB display are kept whole, with the default output limit and
    with no output limit at all: a run that lifts the limit loses nothing a run under it keeps,
    and nothing is lost without `displays_truncated` saying so."""
    kwargs: dict[str, Any] = {"results": True}
    if limit == "none":
        kwargs["max_output_bytes"] = None
    value = wasiverse.run("python", ["-c", LARGE_VALUE], **kwargs)
    assert (value.exit_code, value.stderr) == (0, b""), value.stderr[-1500:]
    assert value.value is not None, (limit, value.displays_truncated)
    assert len(value.value.data["text/plain"]) == (2 << 20) + 2
    shown = wasiverse.run("python", ["-c", LARGE_DISPLAY], **kwargs)
    assert (shown.exit_code, shown.stdout) == (0, b"after\n"), shown.stderr[-1500:]
    sizes = [len(d.data["text/plain"]) for d in shown.displays]
    assert sizes == [(2 << 20) + 2], (limit, sizes, shown.displays_truncated)
