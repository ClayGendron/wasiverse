"""The words that tell a caller how a run, a session, its shutdown, and a write ended are typed:
Python's results name each set as a `Literal`, and Node's declarations as a union. Each holds
the words the library's enums give, no more and no fewer. A set whose values may also be a
trap's text, or a line of the program's, takes any other string as well.

The engine's lists of words come from a function only a build for tests has, so these checks need
a wheel built with the `test-switches` feature; the wheels a release ships are built without it.
"""

from __future__ import annotations

import re
import typing
from pathlib import Path
from typing import Any

import pytest
from wasiverse import (
    Completed,
    RefusedAt,
    RefusedCause,
    RefusedWrite,
    Session,
    SessionEnd,
    SessionEnded,
    ShutdownOutcome,
    StopReason,
)
from wasiverse._process import process

NODE_TYPES = Path(__file__).resolve().parents[1] / "crates" / "wasiverse-node" / "index.d.ts"


FEATURE = "test-switches"


def _native_words() -> dict[str, set[str]]:
    """The engine's words of each set; a skip on a build without the feature. A strict run builds
    its wheel with the feature, so there the skip fails."""
    found = getattr(process().load_native(), "native_ending_words", None)
    if found is None:
        pytest.skip(f"the wheel was built without the {FEATURE} feature")
    return {name: set(words) for name, words in found()}


def _python_words(alias: Any) -> tuple[set[str], bool]:
    """The words of `alias`, and whether it takes any other string too."""
    if typing.get_origin(alias) is typing.Literal:
        return set(typing.get_args(alias)), False
    words: set[str] = set()
    free = False
    for arg in typing.get_args(alias):
        if arg is str:
            free = True
        else:
            more, more_free = _python_words(arg)
            words |= more
            free |= more_free
    return words, free


def _node_words(name: str) -> tuple[set[str], bool]:
    """The words of Node's union `name`, and whether it takes any other string too."""
    text = NODE_TYPES.read_text(encoding="utf-8")
    found = re.search(rf"^export type {name} =([^;]*);", text, re.MULTILINE)
    assert found, f"index.d.ts declares no type {name}"
    body = found.group(1)
    words = set(re.findall(r'"([^"]*)"', body))
    free = "(string & {})" in body
    for other in re.findall(r"\b([A-Z]\w+)\b", body):
        more, more_free = _node_words(other)
        words |= more
        free |= more_free
    return words, free


# Each set: its name in the native list, its Python alias and Node union, the sets its words
# take in as well, and whether it takes a trap's text or the program's line.
SETS = [
    ("stopped", StopReason, "StopReason", (), True),
    ("ended_reason", SessionEnd, "SessionEnd", ("stopped",), True),
    ("shutdown_outcome", ShutdownOutcome, "ShutdownOutcome", (), False),
    ("at", RefusedAt, "RefusedAt", (), False),
    ("cause", RefusedCause, "RefusedCause", (), False),
]


@pytest.mark.parametrize(("name", "alias", "node", "also", "free"), SETS, ids=[s[0] for s in SETS])
def test_each_set_is_typed_with_the_words_the_library_gives(
    name: str, alias: Any, node: str, also: tuple[str, ...], free: bool
) -> None:
    native = _native_words()
    expected = set(native[name])
    for other in also:
        expected |= native[other]
    assert _python_words(alias) == (expected, free)
    assert _node_words(node) == (expected, free)


def test_the_results_carry_the_typed_words() -> None:
    assert typing.get_type_hints(Completed)["stopped"] == (StopReason | None)
    assert typing.get_type_hints(SessionEnded.__init__)["reason"] == SessionEnd
    hints = typing.get_type_hints(RefusedWrite)
    assert (hints["at"], hints["cause"]) == (RefusedAt, RefusedCause)
    for prop, alias in (("ended_reason", SessionEnd), ("shutdown_outcome", ShutdownOutcome)):
        getter = getattr(Session, prop).fget
        assert typing.get_type_hints(getter)["return"] == (alias | None), prop
    node = NODE_TYPES.read_text(encoding="utf-8")
    for line in (
        "readonly stopped: StopReason | null;",
        "stopped: StopReason | null;",
        "readonly endedReason: SessionEnd | null;",
        "readonly shutdownOutcome: ShutdownOutcome | null;",
        "at: RefusedAt;",
        "cause: RefusedCause;",
    ):
        assert line in node, line
