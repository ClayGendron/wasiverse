"""The catalog of programs, the cache folder a call names, and what the catalog answers.

Wasiverse finds a program's files in its store, checks them against their pins and runs
them, and answers every question of the catalog: a name it holds, a program's manual, and
whether a program takes an option. Python reads the catalog only to hand one of its own, when
one stands in, to wasiverse.
"""

from __future__ import annotations

import functools
import json
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple

from wasiverse._process import process, translate_native_error
from wasiverse._types import Program

_WASIVERSE_CACHE_ENV = "WASIVERSE_CACHE"


def resolve_cache_dir(cache_dir: str | os.PathLike[str] | None) -> str | None:
    """The cache folder `cache_dir=` names, else `$WASIVERSE_CACHE`, made absolute; None for the
    platform's default folder. A link in it is not followed here, since wasiverse judges each
    link where it is."""
    named = os.environ.get(_WASIVERSE_CACHE_ENV) if cache_dir is None else os.fspath(cache_dir)
    if named is None or (cache_dir is None and not named):
        return None
    return _absolute(named, None if os.path.isabs(named) else os.getcwd())


@functools.lru_cache(maxsize=64)
def _absolute(path: str, working_folder: str | None) -> str:
    """`path` made absolute. Every call names its cache folder, and most name the same one."""
    return str(Path(path) if working_folder is None else Path(working_folder, path))


class _Catalog(NamedTuple):
    default_tag: str
    by_name: dict[str, dict[str, object]]
    programs: list[dict[str, object]]
    head: dict[str, object]


def _parse_catalog() -> _Catalog:
    raw = tomllib.loads(process().load_native().native_catalog_manifest_toml())
    default_tag = str(raw.get("release_tag", ""))
    index: dict[str, dict[str, object]] = {}
    programs: list[dict[str, object]] = []
    items = raw.get("programs", [])
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not name:
            continue
        programs.append(item)
        index[name] = item
        aliases = item.get("aliases", [])
        if isinstance(aliases, list):
            for alias in aliases:
                if isinstance(alias, str) and alias:
                    index[alias] = item
    head = {k: v for k, v in raw.items() if k != "programs"}
    return _Catalog(default_tag, index, programs, head)


def _catalog() -> _Catalog:
    """Return the compiled-in catalog, parsed once in a process and held on the process object."""
    cat: _Catalog = process().catalog(_parse_catalog)
    return cat


def _files_of(entry: dict[str, object]) -> list[dict[str, object]]:
    items = entry.get("files", [])
    return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []


def catalog_override() -> str | None:
    """The catalog in force as JSON, when it is not the one built in, else None. The store
    reads each file at its own path under the store folder, as it reads the built-in one's."""
    cat = _catalog()
    if cat is process().catalog(_parse_catalog):
        return None
    programs = [
        {
            **entry,
            "files": [
                {"asset_name": Path(str(item.get("local_path", ""))).name, "size_bytes": 0, **item}
                for item in _files_of(entry)
            ],
        }
        for entry in cat.programs
    ]
    return json.dumps({**cat.head, "programs": programs}, sort_keys=True, default=str)


def catalog() -> tuple[Program, ...]:
    """Every catalog program, by tier and then name, as the command line lists them.

    `downloaded` is true when the store holds the files a run of the program reads. Finding them
    takes no network, opens and hashes no file, and compiles nothing; the first run in a process
    still checks them against their pins.
    """
    return _catalog_of(None)


def _catalog_of(p: Mapping[str, Any] | None) -> tuple[Program, ...]:
    from wasiverse import _run

    door = _run.front_door(p)
    return tuple(
        Program(
            name=str(p["name"]),
            aliases=tuple(str(a) for a in p["aliases"]),
            version=str(p["version"]),
            license=str(p["license"]),
            description=str(p["description"]),
            downloaded=bool(p["downloaded"]),
            sessions=bool(p["sessions"]),
            snapshots=bool(p["snapshots"]),
            tools=bool(p["tools"]),
            packages=bool(p["packages"]),
        )
        for p in door.catalog()
    )


def manual(name: str) -> str:
    """Return the manual of any name the catalog answers to, whether or not it is downloaded.

    Raises `UnknownProgram` listing every name, programs and aliases alike, for an unknown name.
    """
    return _manual({"name": name, "store": None, "cache_dir": None})


def _manual(p: Mapping[str, Any]) -> str:
    from wasiverse import _run

    name = p["name"]
    if not isinstance(name, str):
        raise TypeError(f"name must be a str, not {type(name).__name__}")
    door = _run.front_door(p)
    try:
        text: str = door.manual(name)
    except BaseException as exc:
        raise translate_native_error(exc) from None
    return text
