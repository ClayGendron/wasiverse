"""A keyword a tool binds with `functools.partial` (a user id, an API key) is fixed: the program
neither sees it nor sets it, however the binding is reached. A given schema that names one is
refused when the tool is made; a frame that names one under an open schema is refused before
the gate or the tool sees it."""

from __future__ import annotations

import functools
import json
import sys
import typing
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse.tools import Tool, ToolCall, stubs, tool

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

SECRET = "sk-live-SECRET"

# The program writes the call frames itself, past its `host` package, so it can name a keyword
# the package would refuse to send.
FRAMES = r"""
import _host, json, sys
for args in json.loads(sys.argv[2]):
    frame = {"v": 1, "id": 1, "op": "call", "tool": sys.argv[1], "args": args}
    a = json.loads(_host.call(json.dumps(frame).encode()))
    error = a.get("error") or {}
    print(json.dumps([a["ok"], error.get("kind"), error.get("message")]))
"""


def _frames(
    made: Tool,
    name: str,
    frames: list[dict[str, Any]],
    gate: Callable[[ToolCall], Any] | None = None,
) -> list[list[Any]]:
    """Send each frame's arguments to `made` from a program; give each answer's ok, kind and
    message."""
    done = wasiverse.run(
        "python", ["-c", FRAMES, name, json.dumps(frames)], tools=[made], gate=gate
    )
    assert (done.exit_code, done.stderr) == (0, b""), done
    return [json.loads(line) for line in done.stdout.decode().splitlines()]


PARTIAL_PROBE = r"""
import _host, inspect, json
from host import tools
print(inspect.signature(tools.my_orders))
print(sorted(tools.my_orders.descriptor["inputSchema"]["properties"]))
print(tools.my_orders())
try:
    tools.my_orders(user_id=7)
except TypeError as e:
    print(type(e).__name__)
for args in ({"user_id": 7}, {"api_key": "mine"}):
    frame = {"v": 1, "id": 1, "op": "call", "tool": "my_orders", "args": args}
    answer = json.loads(_host.call(json.dumps(frame).encode()))
    print(answer["ok"], answer["error"]["kind"], answer["error"]["message"])
"""


def _orders_log() -> tuple[list[tuple[Any, ...]], Callable[..., list[str]]]:
    calls: list[tuple[Any, ...]] = []

    def orders(user_id: int, api_key: str) -> list[str]:
        """This user's orders."""
        calls.append((user_id, api_key))
        return [f"orders of user {user_id}"]

    return calls, orders


def test_a_partials_bound_keywords_are_fixed(artifacts_ready: Path) -> None:
    """`tool(partial(orders, user_id=42, api_key=...))`: the program's descriptor, signature and
    stubs name neither keyword and hold no bound value; the program's own call with `user_id=7`
    is refused before a frame; frames naming either keyword are answered `invalid_arguments`,
    as an unknown argument is; the tool runs once, as bound."""
    calls, orders = _orders_log()
    mine = tool(functools.partial(orders, user_id=42, api_key=SECRET), name="my_orders")
    assert mine.input_schema["properties"] == {}, mine.input_schema
    assert SECRET not in json.dumps(mine.descriptor())
    assert SECRET not in stubs([mine]) and "user_id" not in stubs([mine])
    done = wasiverse.run("python", ["-c", PARTIAL_PROBE], tools=[mine])
    assert done.exit_code == 0, done
    assert done.stdout.decode().splitlines() == [
        "() -> list[str]",
        "[]",
        "['orders of user 42']",
        "ToolArgumentError",
        "False invalid_arguments my_orders: the arguments: unknown argument 'user_id'",
        "False invalid_arguments my_orders: the arguments: unknown argument 'api_key'",
    ], done
    assert SECRET.encode() not in done.stdout + done.stderr
    assert calls == [(42, SECRET)]
    assert done.tools is not None
    assert [o.outcome for o in done.tools.outcomes] == ["ok", "ok"] + ["invalid_arguments"] * 2


def test_bound_keywords_are_fixed_however_the_partial_is_reached(artifacts_ready: Path) -> None:
    """The same holds where the partial is reached through another object (nested partials, a
    `__wrapped__` chain, a bound `partialmethod`); a given schema naming a bound keyword is
    refused; under an open schema a frame naming one is refused and the tool does not run; an
    unbound `partialmethod` is refused; a plain function's own defaults are still published."""
    calls, orders = _orders_log()

    def wrapper(**kw: Any) -> list[str]:
        return inner(**kw)

    inner = functools.partial(orders, user_id=42, api_key=SECRET)
    functools.update_wrapper(wrapper, inner)
    wrapper.__annotations__ = dict(orders.__annotations__)

    class Shop:
        def orders(self, user_id: int, api_key: str, limit: int = 10) -> list[str]:
            """This user's orders."""
            calls.append((user_id, api_key, limit))
            return []

        mine = functools.partialmethod(orders, api_key=SECRET)

    nested = functools.partial(functools.partial(orders, user_id=42), api_key=SECRET)
    method_left = {"user_id": {"type": "integer"}, "limit": {"type": "integer", "default": 10}}
    for fn, left in [(nested, {}), (wrapper, {}), (Shop().mine, method_left)]:
        made = tool(fn, name="mine")
        assert made.input_schema["properties"] == left, (fn, made.input_schema)
        assert SECRET not in json.dumps(made.descriptor())

    bound = functools.partial(orders, api_key=SECRET)
    given = {"type": "object", "properties": {"user_id": {"type": "integer"}, "api_key": {}}}
    with pytest.raises(ValueError, match="api_key"):
        tool(bound, name="mine", input_schema=given)
    with pytest.raises(TypeError, match="partialmethod"):
        tool(Shop.mine, name="mine")

    calls.clear()
    open_schema = tool(bound, name="mine", input_schema={"type": "object"}, validates_input=True)
    answers = _frames(open_schema, "mine", [{"user_id": 7, "api_key": "x"}])
    assert [a[:2] for a in answers] == [[False, "invalid_arguments"]], answers
    assert calls == []

    def plain(user_id: int, limit: int = 10) -> list[str]:
        return []

    assert tool(plain).input_schema["properties"]["limit"] == {"type": "integer", "default": 10}


def _class_tool(shape: str, made: list[tuple[str, str]]) -> Any:
    """A class tool that binds `role="viewer"` on its construction path in one of the shapes,
    its constructor noting the role it ran with. The instance is a dict, so it crosses as
    JSON."""

    def init(self: dict[str, str], q: str, role: str = "user") -> None:
        made.append((q, role))
        dict.__init__(self, q=q, role=role)

    def new(cls: type, q: str, role: str = "user") -> dict[str, str]:
        made.append((q, role))
        return {"q": q, "role": role}

    class ByPartialmethod(dict):  # type: ignore[type-arg]
        __init__ = functools.partialmethod(init, role="viewer")  # type: ignore[assignment]

    class ByPartial(dict):  # type: ignore[type-arg]
        __init__ = functools.partial(init, role="viewer")  # type: ignore[assignment]

    class ByNew:
        __new__ = staticmethod(functools.partial(new, role="viewer"))  # type: ignore[assignment]

    class Inherited(ByPartialmethod):
        pass

    bound_init = functools.partial(init, role="viewer")

    class ByWraps(dict):  # type: ignore[type-arg]
        @functools.wraps(bound_init)
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            bound_init(self, *args, **kwargs)

    class Meta(type):
        def __call__(cls, *args: Any, **kwargs: Any) -> Any:
            return super().__call__(*args, **kwargs)

    class ByMetaclass(dict, metaclass=Meta):  # type: ignore[type-arg]
        __init__ = functools.partialmethod(init, role="viewer")  # type: ignore[assignment]

    item = typing.TypeVar("item")

    class Generic(dict, typing.Generic[item]):  # type: ignore[type-arg]
        __init__ = functools.partialmethod(init, role="viewer")  # type: ignore[assignment]

    return {
        "a partialmethod __init__": ByPartialmethod,
        "a partial __init__": ByPartial,
        "a staticmethod over a partial as __new__": ByNew,
        "an inherited partialmethod __init__": Inherited,
        "a functools.wraps __init__ over a partial": ByWraps,
        "a partial over the class": functools.partial(ByPartialmethod),
        "a delegating metaclass": ByMetaclass,
        "a typing.Generic class's alias": Generic[int],
        "a builtin generic alias": ByPartialmethod[int],  # type: ignore[misc]
        "an Annotated alias": typing.Annotated[ByPartialmethod, "x"],
        "a partial over a generic alias": functools.partial(Generic[int]),
    }[shape]


CLASS_SHAPES = [
    "a partialmethod __init__",
    # A partial set on a class binds `self` from Python 3.14 on. Before that the class cannot
    # be constructed at all, so there is no tool to offer.
    *(["a partial __init__"] if sys.version_info >= (3, 14) else []),
    "a staticmethod over a partial as __new__",
    "an inherited partialmethod __init__",
    "a functools.wraps __init__ over a partial",
    "a partial over the class",
    # A Python metaclass whose `__call__` delegates to `type.__call__` still runs `__init__`.
    "a delegating metaclass",
    # A generic alias is not itself a class, but calling it constructs its origin class with
    # the program's keywords, so a keyword bound on that class's construction path is fixed.
    "a typing.Generic class's alias",
    "a builtin generic alias",
    "an Annotated alias",
    "a partial over a generic alias",
]


@pytest.mark.parametrize("shape", CLASS_SHAPES)
def test_a_class_tools_construction_keywords_are_fixed(artifacts_ready: Path, shape: str) -> None:
    """A class offered as a tool whose construction binds `role` with a partial, however the
    binding is reached: a given schema naming `role` is refused when the tool is made; under an
    open schema a frame naming it is refused with neither the gate nor the constructor called;
    a frame without it reaches the gate with no bound keyword and the constructor with the bound
    value."""
    made: list[tuple[str, str]] = []
    gated: list[dict[str, Any]] = []
    cls = _class_tool(shape, made)
    naming = {
        "type": "object",
        "properties": {"q": {"type": "string"}, "role": {"type": "string"}},
        "required": ["q"],
    }
    with pytest.raises(ValueError, match="'role', which the partial binds"):
        tool(cls, name="account", input_schema=naming)

    made_tool = tool(cls, name="account", input_schema={"type": "object"})
    refused, served = _frames(
        made_tool,
        "account",
        [{"q": "x", "role": "admin"}, {"q": "x"}],
        gate=lambda call: gated.append(dict(call.arguments)),
    )
    assert refused[:2] == [False, "invalid_arguments"], refused
    assert "unknown argument 'role'" in refused[2], refused
    assert served[0] is True, served
    assert (gated, made) == ([{"q": "x"}], [("x", "viewer")]), (gated, made)


def test_a_class_tools_published_schema_is_the_one_given() -> None:
    """A class tool's published input schema is the schema given, which leaves the fixed
    keyword out; a class tool with no schema given is refused for lack of type hints."""
    given = {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}
    made = tool(_class_tool("a partialmethod __init__", []), name="account", input_schema=given)
    assert made.input_schema == given, made.input_schema
    assert "role" not in json.dumps(made.descriptor())
    with pytest.raises(TypeError, match="type hint"):
        tool(_class_tool("a partialmethod __init__", []), name="account")


def _search_log() -> tuple[list[tuple[Any, ...]], Any]:
    calls: list[tuple[Any, ...]] = []

    def search(q: str = "", filter: dict[str, Any] | None = None, user_id: int = 0) -> list[str]:
        calls.append((q, filter, user_id))
        return []

    return calls, functools.partial(search, user_id=42)


_USER_ID = {"type": "object", "properties": {"user_id": {"type": "integer"}}}
_Q = {"type": "object", "properties": {"q": {"type": "string"}}}
TOP_LEVEL_NAMINGS = {
    "a root anyOf branch": {"type": "object", "anyOf": [_USER_ID, _Q]},
    "a root oneOf branch": {"type": "object", "oneOf": [_Q, _USER_ID]},
    "a $defs target a root anyOf branch points to": {
        "type": "object",
        "anyOf": [_Q, {"$ref": "#/$defs/User"}],
        "$defs": {"User": _USER_ID},
    },
}


@pytest.mark.parametrize("where", sorted(TOP_LEVEL_NAMINGS))
def test_a_bound_keyword_named_in_a_root_branch_is_refused(where: str) -> None:
    """A given schema that names a bound keyword among the names a frame could send at the
    arguments' top level, in a root `anyOf` or `oneOf` branch or a `$defs` target such a branch
    points to, is refused when the tool is made, as one naming it in `properties` is."""
    _, bound = _search_log()
    with pytest.raises(ValueError, match="which the partial binds"):
        tool(bound, name="search", input_schema=TOP_LEVEL_NAMINGS[where])


NESTED_NAMINGS = {
    "inline": {"type": "object", "properties": {"filter": _USER_ID}},
    "through $defs": {
        "type": "object",
        "properties": {"filter": {"$ref": "#/$defs/Filter"}},
        "$defs": {"Filter": _USER_ID},
    },
}


@pytest.mark.parametrize("where", sorted(NESTED_NAMINGS))
def test_a_nested_property_named_like_a_bound_keyword_is_accepted(
    artifacts_ready: Path, where: str
) -> None:
    """A key of the bound keyword's name inside a property's own object belongs to that object,
    not to the arguments: the schema is accepted, and a frame setting it there is served with
    the bound value intact."""
    calls, bound = _search_log()
    made = tool(bound, name="search", input_schema=NESTED_NAMINGS[where])
    answers = _frames(made, "search", [{"filter": {"user_id": 7}}])
    assert answers == [[True, None, None]], answers
    assert calls == [("", {"user_id": 7}, 42)], calls


def _orders_by_limit() -> tuple[list[tuple[Any, ...]], Callable[..., list[str]]]:
    calls: list[tuple[Any, ...]] = []

    def orders(user_id: int, api_key: str, limit: int = 10) -> list[str]:
        """This user's orders."""
        calls.append((user_id, api_key, limit))
        return []

    return calls, orders


def _call_chain(depth: int, orders: Callable[..., list[str]]) -> object:
    """A chain of `depth` objects, each one's class's `__call__` the next object, the last
    class's `__call__` a partial (as a staticmethod), with the annotations copied onto every
    object so the hints read."""

    class Last:
        __call__ = staticmethod(functools.partial(orders, user_id=42, api_key=SECRET))

    obj: Any = Last()
    obj.__annotations__ = dict(orders.__annotations__)
    for _ in range(depth - 1):
        obj = type("Hop", (), {"__call__": obj})()
        obj.__annotations__ = dict(orders.__annotations__)
    return obj


def test_a_call_chain_of_any_depth_hides_bound_keywords(artifacts_ready: Path) -> None:
    """A partial's bound keywords are fixed through a `__call__` chain of any depth and
    through a metaclass's `__call__`; an ordinary callable object still publishes its own
    parameters; a `__call__` cycle is refused with `TypeError`."""
    calls, orders = _orders_by_limit()
    bound = functools.partial(orders, user_id=42, api_key=SECRET)
    bound.__annotations__ = dict(orders.__annotations__)  # type: ignore[attr-defined]

    class Meta(type):
        __call__ = staticmethod(bound)  # type: ignore[assignment]

    class Orders(metaclass=Meta):
        pass

    for label, fn in (
        ("depth 2", _call_chain(2, orders)),
        ("depth 3", _call_chain(3, orders)),
        ("metaclass", Orders),
    ):
        made = tool(fn, name="orders")  # type: ignore[arg-type]
        assert list(made.input_schema["properties"]) == ["limit"], (label, made.input_schema)
        assert SECRET not in json.dumps(made.descriptor()), label
        assert SECRET not in stubs([made]) and "user_id" not in stubs([made]), label
        calls.clear()
        refused, served = _frames(made, "orders", [{"user_id": 7}, {"limit": 3}])
        assert refused[:2] == [False, "invalid_arguments"], (label, refused)
        assert "unknown argument 'user_id'" in refused[2], (label, refused)
        assert served[0] is True, (label, served)
        assert calls == [(42, SECRET, 3)], (label, calls)

    class Box:
        def __call__(self, a: int) -> int:
            """Give back a."""
            return a

    assert tool(Box(), name="box").input_schema["properties"] == {"a": {"type": "integer"}}

    class Loop:
        pass

    loop = Loop()
    Loop.__call__ = loop  # type: ignore[attr-defined]
    with pytest.raises(TypeError, match="nest deeper"):
        tool(loop, name="loop")  # type: ignore[arg-type]
