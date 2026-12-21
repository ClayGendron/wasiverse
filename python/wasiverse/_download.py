"""Download catalog programs into the store, each file checked against its pin."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from wasiverse import _artifacts
from wasiverse._process import process, translate_native_error
from wasiverse._types import DownloadedFile


def _normalize_program_list(programs: str | Iterable[str]) -> list[str]:
    """The names a download takes, each a `str`. A list with none is wasiverse's to
    refuse, with the names it holds."""
    if isinstance(programs, str):
        items = [p.strip() for p in programs.split(",") if p.strip()]
    else:
        items = []
        for item in programs:
            if not isinstance(item, str):
                raise TypeError(f"program name must be str, got {type(item).__name__}")
            stripped = item.strip()
            if stripped:
                items.append(stripped)
    return items


def download(
    programs: str | Iterable[str],
    *,
    from_dir: str | os.PathLike[str] | None = None,
) -> list[DownloadedFile]:
    """Download the named programs (a name, a comma-separated list, a list, or "all") into the
    store and check every file against its pin. A program already in place is checked and left
    alone, with no request. `from_dir` reads the release's files by name from a folder instead,
    and opens no socket. `$WASIVERSE_BASE_URL` names a mirror when it is set. Each file placed
    or checked is one `DownloadedFile`."""
    return downloaded_files(
        fetch({"programs": programs, "from_dir": from_dir, "store": None, "cache_dir": None})
    )


def downloaded_files(rows: Iterable[Mapping[str, Any]]) -> list[DownloadedFile]:
    """Wasiverse's rows of placed and checked files, as Python's `DownloadedFile`."""
    return [
        DownloadedFile(
            program=str(r["program"]),
            role=str(r["role"]),
            path=str(r["path"]),
            sha256=str(r["sha256"]),
            size_bytes=int(r["size_bytes"]),
        )
        for r in rows
    ]


def fetch(
    p: Mapping[str, Any],
    *,
    cpu_profile: str = "portable",
    base_url: str | None = None,
    manifest: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
    """Download into the store `p` names, with the knobs the command line and the tests turn:
    the CPU profile of the precompiled modules, a mirror, and a catalog of the caller's."""
    from_dir = p["from_dir"]
    if from_dir is not None and base_url is not None:
        raise ValueError("from_dir and base_url cannot be combined")
    selected = _normalize_program_list(p["programs"])
    store = p.get("store") or os.environ.get("WASIVERSE_STORE")
    resolved_store = str(Path(store).resolve()) if store else None
    resolved_cache = _artifacts.resolve_cache_dir(p.get("cache_dir"))
    manifest_str = str(Path(os.fspath(manifest)).resolve()) if manifest is not None else None
    from_str = str(Path(os.fspath(from_dir)).resolve()) if from_dir is not None else None
    state = process()
    native = state.load_native()
    try:
        catalog_json = None if manifest_str is not None else _artifacts.catalog_override()
        with state.native_call():
            found = native.native_download_programs(
                selected,
                store_dir=resolved_store,
                cache_dir=resolved_cache,
                disable_cache=bool(p.get("disable_cache")),
                cpu_profile=cpu_profile,
                base_url=base_url,
                manifest_path=manifest_str,
                from_dir=from_str,
                catalog=catalog_json,
            )
    except BaseException as exc:
        raise translate_native_error(exc) from None
    rows: list[dict[str, Any]] = list(found)
    return rows
