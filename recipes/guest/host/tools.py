"""The caller's tools, one function each.

Importing this module sends one `list` frame through the door; each tool then has a function
here with its signature, its description as the docstring, and its descriptor as `.descriptor`.
A start from a snapshot that holds this module lists the tools again, its own caller's, when
the program next reaches for one.
A call checks its arguments against the signature, sends only the ones given, by keyword, and
returns the tool's value or raises the class for the kind of failure (see `host`). Nothing else
here is public, so `from host.tools import *` brings the tools alone.
"""

import keyword as _keyword

from ._calls import _NAME, _exchange, _failure, _function, _NotProtocol, _ToolError


def _discover():
    try:
        ok, answer = _exchange({"op": "list"})
    except ConnectionRefusedError:
        raise ImportError("this run has no tools: the embedder passed none") from None
    except (_NotProtocol, _ToolError) as e:
        raise ImportError(f"the host's answer is not protocol 1: {e}") from None
    if not ok:
        e = _failure(answer)
        raise ImportError(f"the host refused the tool list ({e.kind}): {e}")
    found = answer.get("tools")
    if not isinstance(found, list):
        raise ImportError("the host's answer is not protocol 1: it lists no tools")
    functions = {}
    for i, d in enumerate(found):
        name = d.get("name") if isinstance(d, dict) else None
        if not isinstance(name, str) or not _NAME.fullmatch(name) or _keyword.iskeyword(name):
            raise ImportError(f"the host's answer is not protocol 1: tool {i} has no valid name")
        if name in functions:
            raise ImportError(f"the host's answer is not protocol 1: two tools named {name!r}")
        functions[name] = _function(d)
    return functions


_functions = _discover()
globals().update(_functions)
__all__ = list(_functions)
_stale = False  # a start from a snapshot dropped the list; it is asked for again when needed
_none = None  # why the list asked for again came back with no tools


def _forget():
    """Drop the tools a snapshot held. The start after a snapshot has its own caller's tools,
    and the program's start step calls this for it. Nothing is asked of the caller here: the
    list is asked for again when the program next reaches for a tool."""
    global _functions, _stale, _none
    for name in _functions:
        globals().pop(name, None)
    globals().pop("__all__", None)
    _functions, _stale, _none = {}, True, None


def _list_again():
    global _functions, __all__, _stale, _none
    try:
        found = _discover()
    except ImportError as e:
        found, _none = {}, str(e)
    # The list is in hand before the module says it is fresh, so an error on the way leaves it
    # to be asked for again.
    _functions = found
    globals().update(found)
    __all__ = list(found)
    _stale = False


def __dir__():
    if _stale:
        _list_again()
    return sorted(globals())


def __getattr__(name):
    if _stale and (name == "__all__" or not name.startswith("_")):
        _list_again()
        if name == "__all__":
            return __all__
        if name in _functions:
            return _functions[name]
    if _none is not None:
        raise AttributeError(f"module {__name__!r} has no tool {name!r}; {_none}")
    offered = ", ".join(globals().get("__all__", ())) or "none"
    raise AttributeError(f"module {__name__!r} has no tool {name!r}; this run offers: {offered}")
