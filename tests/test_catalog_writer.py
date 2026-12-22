"""The catalog's writer pins every file a release built, and stops where one is absent."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "manifests" / "artifacts.toml"


def _writer() -> Any:
    script = ROOT / "release" / "generate_wasiverse_manifest.py"
    spec = importlib.util.spec_from_file_location("generate_wasiverse_manifest", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GEN = _writer()
PLATFORMS = GEN.REQUIRED_CWASM_PLATFORMS


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _compiled(cwasm: Path, stem: str, program_sha256: str) -> None:
    """Stand-ins for one program's compiled files, each beside what was said of it."""
    for platform in PLATFORMS:
        raw = f"cwasm:{stem}:{platform}".encode()
        base = f"{stem}-{platform}-portable.cwasm"
        (cwasm / f"{base}.zst").write_bytes(b"zst:" + raw)
        said = {"sha256": _sha256(raw), "size_bytes": len(raw), "cpu_profile": "portable"}
        said |= {"engine_compat_hash": "0123456789abcdef", "program_sha256": program_sha256}
        (cwasm / f"{base}.json").write_text(json.dumps(said), encoding="utf-8")


@pytest.fixture
def built(tmp_path: Path) -> tuple[Path, Path]:
    """Stand-ins for every file of every program, as a release builds them."""
    guests, cwasm = tmp_path / "guests", tmp_path / "cwasm"
    guests.mkdir()
    cwasm.mkdir()
    for entries in GEN._PROGRAM_LAYOUT.values():
        for role, _local, name, compressed, _required in entries:
            payload = f"payload:{name}".encode()
            (guests / name).write_bytes(payload)
            if compressed is not None:
                (guests / compressed).write_bytes(b"zst:" + payload)
            if role in GEN._CWASM_ROLES:
                _compiled(cwasm, name.removesuffix(".wasm"), _sha256(payload))
    return guests, cwasm


def _write(guests: Path | None, cwasm: Path, tag: str = "wasiverse-v9.9.9", **more: Any) -> str:
    text: str = GEN.generate_manifest(
        template_path=TEMPLATE,
        guests_dir=guests,
        cwasm_dir=cwasm,
        release_tag=tag,
        repo_root=ROOT,
        **more,
    )
    return text


def _cargo_wasmtime() -> str:
    cargo = tomllib.loads((ROOT / "Cargo.toml").read_text("utf-8"))
    return str(cargo["workspace"]["dependencies"]["wasmtime"]["version"])


def test_a_release_pins_every_program_and_its_compiled_files(
    tmp_path: Path, built: tuple[Path, Path]
) -> None:
    guests, cwasm = built
    out, mirror = tmp_path / "artifacts.toml", tmp_path / "mirror.toml"
    argv = ["--template", str(TEMPLATE), "--guests-dir", str(guests), "--cwasm-dir", str(cwasm)]
    argv += ["--release-tag", "wasiverse-v9.9.9", "--require-all-programs"]
    assert GEN.main([*argv, "--out", str(out), "--mirror", str(mirror)]) == 0
    assert out.read_bytes() == mirror.read_bytes()

    catalog = tomllib.loads(out.read_text("utf-8"))
    template = tomllib.loads(TEMPLATE.read_text("utf-8"))
    assert catalog["release_tag"] == "wasiverse-v9.9.9"
    assert catalog["wasmtime_version"] == _cargo_wasmtime()
    assert [p["name"] for p in catalog["programs"]] == list(GEN._PROGRAM_LAYOUT)
    for old, new in zip(template["programs"], catalog["programs"], strict=True):
        roles = [f["role"] for f in new["files"] if f["role"] != "cwasm"]
        assert roles == [entry[0] for entry in GEN._PROGRAM_LAYOUT[new["name"]]]
        assert roles.count("notices") == 1
        compiled = [(f["guest_role"], f["platform"]) for f in new["files"] if f["role"] == "cwasm"]
        want = [(r, p) for r in roles if r in GEN._CWASM_ROLES for p in PLATFORMS]
        assert sorted(compiled) == sorted(want)
        assert new["release_tag"] == "wasiverse-v9.9.9"
        assert "precompiled_tag" not in new
        assert old["manuals"] and old["manual_sha256"]
        assert (new["manuals"], new["manual_sha256"]) == (old["manuals"], old["manual_sha256"])


def test_new_compiled_files_leave_every_program_as_it_was(tmp_path: Path) -> None:
    before = tomllib.loads(TEMPLATE.read_text("utf-8"))
    for program in before["programs"]:
        pinned = {f["role"]: f["sha256"] for f in program["files"]}
        for role, _local, name, _compressed, _required in GEN._PROGRAM_LAYOUT[program["name"]]:
            if role in GEN._CWASM_ROLES:
                _compiled(tmp_path, name.removesuffix(".wasm"), pinned[role])
    after = tomllib.loads(_write(None, tmp_path, "engine-51.0.9"))
    assert after["wasmtime_version"] == _cargo_wasmtime()
    assert after["release_tag"] == before["release_tag"]
    for old, new in zip(before["programs"], after["programs"], strict=True):
        assert new.pop("precompiled_tag") == "engine-51.0.9"
        old.pop("precompiled_tag", None)
        guests = [f for f in new["files"] if f["role"] in GEN._CWASM_ROLES]
        compiled = [f for f in new["files"] if f["role"] == "cwasm"]
        assert len(compiled) == len(guests) * len(PLATFORMS)
        for entry in (old, new):
            entry["files"] = [f for f in entry["files"] if f["role"] != "cwasm"]
        assert new == old


def test_a_file_compiled_from_another_program_is_refused(built: tuple[Path, Path]) -> None:
    guests, cwasm = built
    _compiled(cwasm, "awk", "f" * 64)
    with pytest.raises(ValueError, match=r"awk-.*was compiled from f{64}"):
        _write(guests, cwasm)


@pytest.mark.parametrize("all_programs", [True, False])
def test_a_missing_platform_stops_the_catalog(built: tuple[Path, Path], all_programs: bool) -> None:
    guests, cwasm = built
    (cwasm / "awk-windows-aarch64-portable.cwasm.zst").unlink()
    with pytest.raises(ValueError, match="windows-aarch64"):
        _write(guests, cwasm, require_all_programs=all_programs)


@pytest.mark.parametrize("missing", ["python-notices.zip", "js-notices.zip"])
def test_a_missing_notices_file_stops_the_catalog(built: tuple[Path, Path], missing: str) -> None:
    guests, cwasm = built
    (guests / missing).unlink()
    with pytest.raises(FileNotFoundError, match=missing):
        _write(guests, cwasm)


def test_no_programs_notices_file_is_optional() -> None:
    for name, entries in GEN._PROGRAM_LAYOUT.items():
        assert [e[4] for e in entries if e[0] == "notices"] == [True], name
