"""The Python program's `host.tools` after a start from a snapshot, run here on the host's own
Python with a door that answers as a caller's tools would.

A snapshot holds the module as its session left it. The start after it has its own caller's
tools, so the list the snapshot held is dropped and asked for again when the program next
reaches for a tool.
"""

from __future__ import annotations

import importlib
import json
import sys
import types
from collections.abc import Iterator
from pathlib import Path

import pytest

GUEST = Path(__file__).resolve().parents[1] / "recipes" / "guest"


class Door:
    """The door of one start: it lists `names`, or refuses every frame with no tools."""

    def __init__(self, names: tuple[str, ...] | None) -> None:
        self.names = names
        self.lists = 0

    def call(self, data: bytes) -> bytes:
        if self.names is None:
            raise ConnectionRefusedError
        frame = json.loads(data)
        assert frame["op"] == "list", frame
        self.lists += 1
        tools = [
            {"name": n, "description": n, "input_schema": {"type": "object", "properties": {}}}
            for n in self.names
        ]
        return json.dumps({"v": 1, "id": frame["id"], "ok": True, "tools": tools}).encode()


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[types.ModuleType, types.ModuleType]]:
    """`host.tools` as a session imported it with the tools `ping` and `fetch`, and its door."""
    door = types.ModuleType("_host")
    first = Door(("ping", "fetch"))
    door.call = first.call  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "_host", door)
    monkeypatch.syspath_prepend(str(GUEST))
    for name in ("host", "host.tools"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    tools = importlib.import_module("host.tools")
    assert tools.__all__ == ["ping", "fetch"] and first.lists == 1
    yield tools, door
    for name in ("host", "host.tools"):
        sys.modules.pop(name, None)


def start_again(tools: types.ModuleType, door: types.ModuleType, names: tuple[str, ...] | None):
    """What the program's start step does to a loaded `host.tools`, with the new caller's door."""
    new = Door(names)
    door.call = new.call  # type: ignore[attr-defined]
    tools._forget()
    return new


def test_a_start_lists_its_own_callers_tools(
    started: tuple[types.ModuleType, types.ModuleType],
) -> None:
    tools, door = started
    new = start_again(tools, door, ("other",))
    # Nothing is asked of the new caller until the program reaches for a tool.
    assert new.lists == 0
    assert callable(tools.other)
    assert new.lists == 1
    assert tools.__all__ == ["other"]
    with pytest.raises(AttributeError, match="this run offers: other"):
        assert tools.ping is None
    assert new.lists == 1


def test_a_star_import_after_a_start_brings_the_new_tools(
    started: tuple[types.ModuleType, types.ModuleType],
) -> None:
    tools, door = started
    start_again(tools, door, ("other",))
    names: dict[str, object] = {}
    exec("from host.tools import *", names)
    assert "other" in names and "ping" not in names and "fetch" not in names


def test_a_start_with_no_tools_offers_none(
    started: tuple[types.ModuleType, types.ModuleType],
) -> None:
    tools, door = started
    start_again(tools, door, None)
    with pytest.raises(AttributeError, match="this run has no tools"):
        assert tools.ping is None
    assert tools.__all__ == []


def test_a_private_name_asks_the_caller_nothing(
    started: tuple[types.ModuleType, types.ModuleType],
) -> None:
    tools, door = started
    new = start_again(tools, door, ("other",))
    assert not hasattr(tools, "_missing") and not hasattr(tools, "__wrapped__")
    assert new.lists == 0


def test_a_listing_of_the_module_after_a_start_names_the_new_tools(
    started: tuple[types.ModuleType, types.ModuleType],
) -> None:
    tools, door = started
    start_again(tools, door, ("other",))
    listed = dir(tools)
    assert "other" in listed and "ping" not in listed


def test_a_list_that_fails_on_the_way_is_asked_for_again(
    started: tuple[types.ModuleType, types.ModuleType],
) -> None:
    """An error that is not the door's own answer, such as no memory, leaves the module to
    ask again; it does not leave it with no tools for the rest of the start."""
    tools, door = started
    new = start_again(tools, door, ("other",))

    def no_memory(data: bytes) -> bytes:
        raise MemoryError

    door.call = no_memory  # type: ignore[attr-defined]
    with pytest.raises(MemoryError):
        assert tools.other is None
    door.call = new.call  # type: ignore[attr-defined]
    assert callable(tools.other)


def test_the_start_step_drops_a_loaded_tool_list() -> None:
    """The start step is compiled into the program, so its text is read here. It reaches for
    the module only when a session loaded it and never imports it, and it runs at a session's
    first turn and at the outermost run, not at a run the program starts itself."""
    text = (GUEST.parent / "reactor_bootstrap.py").read_text(encoding="utf-8")
    forget = text.split("def _forget_tools():", 1)[1].split("\ndef ", 1)[0]
    assert 'sys.modules.get("host.tools")' in forget
    assert "._forget()" in forget
    assert "import host" not in forget
    run = text.split("def run(argv, environ):", 1)[1].split("\ndef ", 1)[0]
    assert "        if outermost:\n            _forget_tools()\n" in run
    setup = text.split("def _setup(environ):", 1)[1].split("\ndef ", 1)[0]
    assert setup.count("_forget_tools()") == 1
    assert text.count("_forget_tools()") == 3
