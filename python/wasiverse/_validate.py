"""Pure argument validation helpers for `wasiverse` runs, sessions, and snapshots."""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, Literal

from wasiverse._mounts import _HANDLE_READ_METHODS, _HANDLE_WRITE_METHODS
from wasiverse._mounts import _READ_METHODS as _MOUNT_READ_METHODS
from wasiverse._mounts import _WRITE_METHODS as _MOUNT_WRITE_METHODS
from wasiverse._types import (
    _UNSET,
    Determinism,
    Grant,
    Mount,
    OutputChunk,
    OutputFeed,
    _check_count,
    _check_seconds,
    _check_text,
    _is_async_callable,
)

if TYPE_CHECKING:
    from wasiverse.tools import Tool, ToolCall


def _check_guest_path(where: str, value: Any) -> str:
    """A sandbox path is a `str`. Its shape, and where it may be, are wasiverse's."""
    if not isinstance(value, str):
        raise TypeError(f"{where}: sandbox path must be a str, not {type(value).__name__}")
    return _check_text(f"{where}: sandbox path", value)


def _check_host_path(where: str, value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        raise TypeError(f"{where} must be a str or os.PathLike[str], not bytes")
    try:
        path = os.fspath(value)
    except TypeError:
        raise TypeError(
            f"{where} must be a str or os.PathLike[str], not {type(value).__name__}"
        ) from None
    if not isinstance(path, str):
        raise TypeError(f"{where} must be a str or os.PathLike[str], not bytes")
    return _check_text(where, path)


def _check_root(root: Any) -> str | bool | None:
    if root is None or root is False:
        return False
    if root is True:
        return None
    return _check_host_path("root", root)


def _check_grants(grants: Any) -> tuple[Grant, ...]:
    if isinstance(grants, (str, bytes, bytearray, Grant)) or not isinstance(grants, Iterable):
        raise TypeError(f"grants must be an iterable of Grant, not {type(grants).__name__}")
    out: list[Grant] = []
    for i, g in enumerate(grants):
        if not isinstance(g, Grant):
            raise TypeError(f"grants[{i}] must be a Grant, not {type(g).__name__}")
        guest = _check_guest_path(f"grants[{i}]", g.sandbox_path)
        if type(g.writable) is not bool:
            raise TypeError(f"grants[{i}]: writable must be bool")
        out.append(
            Grant(
                _check_host_path(f"grants[{i}].host_path", g.host_path), guest, writable=g.writable
            )
        )
    return tuple(out)


def _check_mounts(mounts: Any) -> tuple[Mount, ...]:
    if isinstance(mounts, (str, bytes, bytearray, Mount)) or not isinstance(mounts, Iterable):
        raise TypeError(f"mounts must be an iterable of Mount, not {type(mounts).__name__}")
    out: list[Mount] = []
    for i, m in enumerate(mounts):
        if not isinstance(m, Mount):
            raise TypeError(f"mounts[{i}] must be a Mount, not {type(m).__name__}")
        _check_guest_path(f"mounts[{i}]", m.sandbox_path)
        if type(m.writable) is not bool:
            raise TypeError(f"mounts[{i}]: writable must be bool")
        if m._held_in_memory:
            pass
        elif not m._serves_handles:
            for req in _MOUNT_READ_METHODS:
                if not callable(getattr(m.source, req, None)):
                    raise TypeError(f"mounts[{i}].source is missing method {req!r}")
            if m.writable:
                for req in _MOUNT_WRITE_METHODS:
                    if not callable(getattr(m.source, req, None)):
                        raise TypeError(f"writable mounts[{i}].source is missing method {req!r}")
        out.append(m)
    return tuple(out)


def _check_sync_providers(mounts: tuple[Mount, ...], *, async_entry: str) -> None:
    """Refuse a provider method that a synchronous run can reach but can never await.

    Every call of such a method would fail, so the run is refused before any work, naming the
    entry that awaits it. A method that is optional, or one the mount cannot reach, is not read.
    """
    for i, m in enumerate(mounts):
        if m._held_in_memory:
            continue
        if m._serves_handles:
            names = _HANDLE_READ_METHODS + (_HANDLE_WRITE_METHODS if m.writable else ())
        else:
            names = _MOUNT_READ_METHODS + (_MOUNT_WRITE_METHODS if m.writable else ())
        for name in names:
            fn = getattr(m.source, name, None)
            if callable(fn) and _is_async_callable(fn):
                raise TypeError(
                    f"mounts[{i}] at {m.sandbox_path!r}: provider method {name!r} is async, and a "
                    f"synchronous call cannot await it; use {async_entry}"
                )


def _check_import_path(import_path: Any) -> tuple[str, ...]:
    """An iterable of `str`. Which folders may be on it is wasiverse's to say."""
    if isinstance(import_path, (str, bytes, bytearray)) or not isinstance(import_path, Iterable):
        raise TypeError(f"import_path must be an iterable of str, not {type(import_path).__name__}")
    return tuple(_check_guest_path(f"import_path[{i}]", raw) for i, raw in enumerate(import_path))


def _check_env(env: Any) -> dict[str, str]:
    """A mapping of `str` to `str`. Which keys and values a program may be given is the front
    door's to say."""
    if env is None:
        return {}
    if not isinstance(env, Mapping):
        raise TypeError(f"env must be a Mapping[str, str] or None, not {type(env).__name__}")
    out: dict[str, str] = {}
    for k, v in env.items():
        ks = _check_text("env key", k, refuse_nul=False)
        out[ks] = _check_text(f"env[{ks!r}]", v, refuse_nul=False)
    return out


def _check_cwd(cwd: Any) -> str | None:
    """The call's working directory is a `str` or None. Its spelling, `PWD` in `env`, and
    whether the call's root, a grant or a mount serves it are wasiverse's to say, before
    any module is compiled or loaded."""
    if cwd is not None and not isinstance(cwd, str):
        raise TypeError(f"cwd must be a str or None, not {type(cwd).__name__}")
    return None if cwd is None else _check_text("cwd", cwd, refuse_nul=False)


def _check_stdin(stdin: Any) -> bytes:
    if stdin is None:
        return b""
    if not isinstance(stdin, (bytes, bytearray, memoryview)):
        raise TypeError(f"stdin must be bytes-like or None, not {type(stdin).__name__}")
    return bytes(stdin)


def _check_program(program: Any, *, entry: str) -> str:
    """The program's name, the first argument of `run`, `run_async` and `Session`. A list in its
    place is an argv given without the name, so the message shows the order the call takes."""
    if isinstance(program, str) and program:
        return program
    got = "an empty str" if isinstance(program, str) else type(program).__name__
    if entry == "Session":
        raise TypeError(
            f'open_session() takes the program name first, as in open_session("python"); got {got}'
        )
    if entry == "make_snapshot":
        raise TypeError(
            "make_snapshot() takes the program name first, as in "
            f'make_snapshot("python", "import json"); got {got}'
        )
    shown = 'run("python", ["-c", "pass"])'
    if entry == "run_async":
        shown = 'await run_async("python", ["-c", "pass"])'
    raise TypeError(
        f"{entry}() takes the program name first and its arguments second, as in {shown}; got {got}"
    )


def _check_argv(argv: Any) -> tuple[str, ...]:
    if isinstance(argv, (str, bytes, bytearray)) or not isinstance(argv, Iterable):
        raise TypeError(f"args must be an iterable of str, not {type(argv).__name__}")
    return tuple(_check_text(f"args[{i}]", a, refuse_nul=False) for i, a in enumerate(argv))


def _check_local_imports(value: Any) -> bool:
    """`local_imports` is a bool. Which program takes it, and Python's own flag for it among
    the arguments, are wasiverse's to say."""
    if type(value) is not bool:
        raise TypeError(f"local_imports must be True or False; got {type(value).__name__}")
    return value


def _check_entrypoint(value: Any) -> str:
    return _check_text("entrypoint", value)


def _check_wasm_source(wasm: Any) -> bytes | str:
    """A WebAssembly file given as bytes, as a private copy, or a path to read it from."""
    if isinstance(wasm, (bytes, bytearray, memoryview)):
        return bytes(wasm)
    try:
        path = os.fspath(wasm)
    except TypeError:
        raise TypeError(
            f"wasm must be bytes-like or a str or os.PathLike[str], not {type(wasm).__name__}"
        ) from None
    if not isinstance(path, str):
        raise TypeError("wasm path must be a str or os.PathLike[str], not bytes")
    return path


def _check_on_output(value: Any, *, asynchronous: bool) -> Callable[[OutputChunk], object] | None:
    if value is None:
        return None
    if not callable(value):
        raise TypeError(f"on_output must be callable or None; got {type(value).__name__}")
    if _is_async_callable(value):
        raise TypeError("on_output must be synchronous")
    if isinstance(value, OutputFeed) and not asynchronous:
        raise TypeError("OutputFeed requires run_async or Session.run_async")
    fn: Callable[[OutputChunk], object] = value
    return fn


def _claim_output_feed(on_output: Callable[[OutputChunk], object] | None) -> OutputFeed | None:
    """Claim an `OutputFeed` for this call, refusing one that has served a call already.

    It runs on the calling thread after every check Python makes, so a reused feed is refused
    before any folder is made or any work is scheduled, and a call that a check of Python's
    refuses leaves the feed unused. A call that wasiverse then refuses has used the feed,
    as a call that fails as it starts has.
    """
    if not isinstance(on_output, OutputFeed):
        return None
    on_output._claim()
    return on_output


def _check_output_keep(value: Any) -> Literal["head", "tail"]:
    if value == "head":
        return "head"
    if value == "tail":
        return "tail"
    raise ValueError(f"output_keep must be 'head' or 'tail'; got {value!r}")


def _check_tools(
    tools: Any, gate: Any
) -> tuple[tuple[Tool, ...] | None, Callable[[ToolCall], Any] | None]:
    """The tools are an iterable of `Tool` or callables, each made a `Tool`, and the gate is
    callable. Which may be passed together, and whether two share a name, are wasiverse's
    to say."""
    if gate is not None and not callable(gate):
        raise TypeError(f"gate must be callable or None; got {type(gate).__name__}")
    if tools is None:
        return None, gate
    if isinstance(tools, (str, bytes, bytearray)) or not isinstance(tools, Iterable):
        raise TypeError(
            f"tools must be an iterable of Tool or callables, not {type(tools).__name__}"
        )
    from wasiverse.tools import Tool, tool

    return tuple(item if isinstance(item, Tool) else tool(item) for item in tools), gate


# Each limit a call may name that is a count or a size.
_COUNTED_LIMITS = (
    "max_output_bytes",
    "max_file_calls",
    "max_tool_requests",
    "max_host_call_bytes",
    "max_tool_request_bytes",
    "max_open_files",
    "max_wasm_bytes",
    "max_wasm_function_cost",
)


# The counted limits that take no zero, so a negative value is told what they take.
_POSITIVE_LIMITS = frozenset(("max_wasm_bytes", "max_wasm_function_cost"))


def _check_limits(p: Mapping[str, Any]) -> dict[str, Any]:
    """The limits the call names, each a number of the kind its limit takes, under the names
    wasiverse reads them by. A limit the call omits is not here: wasiverse fills it
    in, and says which values a limit may take. `None` lifts a limit."""
    named: dict[str, Any] = {}
    memory = p.get("max_memory_bytes", _UNSET)
    if memory is not _UNSET:
        named["max_memory_bytes"] = _check_count("max_memory_bytes", memory)
    det = p.get("determinism")
    if det is not None and not isinstance(det, Determinism):
        raise TypeError(f"determinism must be Determinism or None, not {type(det).__name__}")
    # No limit is what a call that omits `max_fuel` gets, so `None` is sent as an omission.
    fuel = _check_count("max_fuel", p.get("max_fuel"))
    if fuel is not None:
        named["max_fuel"] = fuel
    # Unlike the other limits, `None` here is the default bound, never no bound, so it is sent
    # as an omission. The memory mounts are held to it by the engine, and the mounts the
    # caller's code serves by path in Python.
    staged = _check_count("max_staged_bytes", p.get("max_staged_bytes"))
    if staged is not None:
        named["max_staged_bytes"] = staged
    deadline = p.get("timeout_s", _UNSET)
    if deadline is not _UNSET:
        named["timeout_s"] = _check_seconds("timeout_s", deadline)
    for key in _COUNTED_LIMITS:
        value = p.get(key, _UNSET)
        if value is not _UNSET:
            named[key] = _check_count(key, value, positive=key in _POSITIVE_LIMITS)
    return named


def _check_sync_host(host: Any) -> Callable[[bytes], bytes | bytearray | memoryview] | None:
    if host is None:
        return None
    if not callable(host):
        raise TypeError(f"on_host_call must be callable or None, not {type(host).__name__}")
    if _is_async_callable(host):
        raise TypeError("on_host_call= must be synchronous; use tools= for async handlers")
    fn: Callable[[bytes], bytes | bytearray | memoryview] = host
    return fn


def _check_results(results: Any, figures: Any) -> str | None:
    """`results` and `figures` are bools, and figures need results: wasiverse has no way
    to say figures alone. Which program takes them, what they may be passed beside, and Python's
    own flag for them among the arguments are wasiverse's to say."""
    for name, flag in (("results", results), ("figures", figures)):
        if type(flag) is not bool:
            raise TypeError(f"{name} must be True or False; got {type(flag).__name__}")
    if figures and not results:
        raise TypeError("figures= without results= sends nothing: pass results=True too")
    if not results:
        return None
    return "figures" if figures else "results"
