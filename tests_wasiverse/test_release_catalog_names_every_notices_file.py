"""The release's catalog names a notices file for every program, so an install fetches each
program's licence notices beside it. `release/generate_wasiverse_manifest.py` writes the catalog
from the files the release built, and stops where a program's notices file is absent.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from tests_wasiverse._fixtures import REPO_ROOT


def _generator() -> ModuleType:
    script = REPO_ROOT / "release" / "generate_wasiverse_manifest.py"
    spec = importlib.util.spec_from_file_location("generate_wasiverse_manifest", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stage_every_file(gen: ModuleType, guests: Path, cwasm: Path) -> None:
    """Made-up files for every program the catalog lists: each guest file, and each platform's
    precompiled module with its record."""
    guests.mkdir()
    cwasm.mkdir()
    for entries in gen._PROGRAM_LAYOUT.values():
        for role, _local, name, compressed, _required in entries:
            payload = f"payload:{name}".encode()
            (guests / name).write_bytes(payload)
            if compressed is not None:
                (guests / compressed).write_bytes(b"zst:" + payload)
            if role not in ("snapshot", "plain", "reactor"):
                continue
            stem = name.removesuffix(".wasm")
            for platform in gen.REQUIRED_CWASM_PLATFORMS:
                raw = f"cwasm:{stem}:{platform}".encode()
                base = f"{stem}-{platform}-portable.cwasm"
                (cwasm / f"{base}.zst").write_bytes(b"zst:" + raw)
                record = {
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "size_bytes": len(raw),
                    "cpu_profile": "portable",
                    "engine_compat_hash": "0123456789abcdef",
                }
                (cwasm / f"{base}.json").write_text(json.dumps(record), encoding="utf-8")


def _generate(gen: ModuleType, guests: Path, cwasm: Path) -> str:
    rendered: str = gen.generate_manifest(
        template_path=REPO_ROOT / "manifests" / "artifacts.toml",
        guests_dir=guests,
        cwasm_dir=cwasm,
        release_tag="wasiverse-v0.1.0",
        repo_root=REPO_ROOT,
        require_all_programs=True,
    )
    return rendered


def test_every_program_ships_a_notices_file_none_of_them_optional() -> None:
    gen = _generator()
    for name, entries in gen._PROGRAM_LAYOUT.items():
        notices = [e for e in entries if e[0] == "notices"]
        assert len(notices) == 1, name
        assert notices[0][4] is True, f"{name}'s notices file is optional"


def test_the_catalog_names_each_programs_notices_file(tmp_path: Path) -> None:
    import tomllib

    gen = _generator()
    _stage_every_file(gen, tmp_path / "guests", tmp_path / "cwasm")
    catalog = tomllib.loads(_generate(gen, tmp_path / "guests", tmp_path / "cwasm"))
    named = {
        p["name"]: [f["asset_name"] for f in p["files"] if f["role"] == "notices"]
        for p in catalog["programs"]
    }
    assert named["python"] == ["python-notices.zip"]
    assert [p for p, files in named.items() if len(files) != 1] == []


@pytest.mark.parametrize("missing", ["python-notices.zip", "js-notices.zip"])
def test_a_program_built_without_its_notices_file_stops_the_catalog(
    tmp_path: Path, missing: str
) -> None:
    gen = _generator()
    _stage_every_file(gen, tmp_path / "guests", tmp_path / "cwasm")
    (tmp_path / "guests" / missing).unlink()
    with pytest.raises(FileNotFoundError, match=missing):
        _generate(gen, tmp_path / "guests", tmp_path / "cwasm")
