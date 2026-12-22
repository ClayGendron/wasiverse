"""Six calls of a tool that does not end, and a wait for the process's tool threads, for the
checks of tools that are left running."""

from __future__ import annotations

import threading

import wasiverse

SIX_CALLS = """
from host import tools
for i in range(6):
    try:
        tools.stall()
    except TimeoutError as e:
        print(e)
"""


def tool_threads_running() -> int:
    return int(wasiverse.stats()["tool_threads_running"])


def until_tool_threads_are(count: int) -> int:
    """Wait, a bounded number of short rounds, for the process's tool threads to come to
    `count`; give the count seen last."""
    for _ in range(3000):
        if tool_threads_running() == count:
            break
        threading.Event().wait(0.01)
    return tool_threads_running()
