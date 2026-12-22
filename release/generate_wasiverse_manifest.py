"""Generate a pinned wasiverse catalog manifest from Stage 1 guest and .cwasm outputs.

Reads the canonical catalog metadata from a template `manifests/artifacts.toml`, hashes every
staged guest binary, stdlib/notice archive, and 6-platform precompiled `.cwasm.zst` + `.cwasm.json`
record produced by Stage 1, and writes identical pinned TOML to `manifests/artifacts.toml` and any
requested mirror paths (such as `crates/wasiverse-catalog/artifacts.toml`).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import tomllib
from pathlib import Path
from typing import Any


def _platforms() -> tuple[str, ...]:
    spec = importlib.util.spec_from_file_location(
        "platforms", Path(__file__).resolve().parent / "platforms.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module.NAMES)


# Every platform the release is made for, as release/platforms.py lists them.
REQUIRED_CWASM_PLATFORMS: tuple[str, ...] = _platforms()

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX16_RE = re.compile(r"^[0-9a-f]{16}$")

# (role, local_path, unpacked_stage_name, compressed_asset_name_or_none, required)
_PROGRAM_LAYOUT: dict[str, list[tuple[str, str, str, str | None, bool]]] = {
    "python": [
        ("snapshot", "python/python-snapshot.wasm", "python-snapshot.wasm", None, True),
        ("plain", "python/python.wasm", "python.wasm", None, True),
        ("stdlib", "python/python-stdlib.zip", "python-stdlib.zip", None, True),
        ("manifest", "python/MANIFEST", "python-MANIFEST", None, True),
        ("checksums", "python/SHA256SUMS", "python-SHA256SUMS", None, True),
        ("notices", "python/python-notices.zip", "python-notices.zip", None, True),
    ],
    "js": [
        ("plain", "js/js.wasm", "js.wasm", "js.wasm.zst", True),
        ("reactor", "js/js-reactor.wasm", "js-reactor.wasm", "js-reactor.wasm.zst", True),
        ("notices", "js/js-notices.zip", "js-notices.zip", None, True),
    ],
    "perl": [
        ("plain", "perl/perl.wasm", "perl.wasm", "perl.wasm.zst", True),
        ("reactor", "perl/perl-reactor.wasm", "perl-reactor.wasm", "perl-reactor.wasm.zst", True),
        ("stdlib", "perl/perl-lib.zip", "perl-lib.zip", None, True),
        ("notices", "perl/perl-notices.zip", "perl-notices.zip", None, True),
    ],
    "jq": [
        ("plain", "jq/jq.wasm", "jq.wasm", "jq.wasm.zst", True),
        ("notices", "jq/jq-notices.zip", "jq-notices.zip", None, True),
    ],
    "awk": [
        ("plain", "awk/awk.wasm", "awk.wasm", "awk.wasm.zst", True),
        ("notices", "awk/awk-notices.zip", "awk-notices.zip", None, True),
    ],
    "utils": [
        (
            "plain",
            "utils/wasiverse-utils.wasm",
            "wasiverse-utils.wasm",
            "wasiverse-utils.wasm.zst",
            True,
        ),
        ("notices", "utils/wasiverse-utils-notices.zip", "wasiverse-utils-notices.zip", None, True),
    ],
    "sqlite3": [
        ("plain", "sqlite3/sqlite3.wasm", "sqlite3.wasm", "sqlite3.wasm.zst", True),
        ("notices", "sqlite3/sqlite3-notices.zip", "sqlite3-notices.zip", None, True),
    ],
    "rg": [
        ("plain", "rg/rg.wasm", "rg.wasm", "rg.wasm.zst", True),
        ("notices", "rg/rg-notices.zip", "rg-notices.zip", None, True),
    ],
    "sed": [
        ("plain", "sed/sed.wasm", "sed.wasm", "sed.wasm.zst", True),
        ("notices", "sed/sed-notices.zip", "sed-notices.zip", None, True),
    ],
}

_CWASM_ROLES = frozenset({"snapshot", "plain", "reactor"})


def _sha256_file(path: Path) -> tuple[str, int]:
    h = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def _toml_str(val: str) -> str:
    return json.dumps(val, ensure_ascii=False)


def _toml_bool(val: bool) -> str:
    return "true" if val else "false"


def _collect_cwasm_entries(
    program_name: str,
    guest_role: str,
    wasm_stem: str,
    program_sha256: str,
    cwasm_dir: Path,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    seen_portable: set[str] = set()
    valid_platforms = set(REQUIRED_CWASM_PLATFORMS)
    pattern = f"{wasm_stem}-*.cwasm.zst"
    for zst_path in sorted(cwasm_dir.glob(pattern)):
        base = zst_path.name.removesuffix(".zst")
        suffix = base.removeprefix(f"{wasm_stem}-").removesuffix(".cwasm")
        # suffix format: <platform>-<cpu_profile>, e.g. linux-x86_64-portable
        plat, sep, profile = suffix.rpartition("-")
        if not sep or plat not in valid_platforms or profile not in ("portable", "native"):
            # Skip sibling stems sharing this prefix (e.g. `python-snapshot-*` vs `python`).
            continue
        meta_path = cwasm_dir / f"{base}.json"
        if not meta_path.is_file():
            raise ValueError(f"missing metadata sidecar '{meta_path.name}' for '{zst_path.name}'")
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        unpacked_sha = str(meta.get("sha256", "")).lower()
        unpacked_size = int(meta.get("size_bytes", 0))
        compat = str(meta.get("engine_compat_hash", "")).lower()
        meta_profile = str(meta.get("cpu_profile", ""))
        if not _HEX64_RE.fullmatch(unpacked_sha):
            raise ValueError(f"invalid sha256 in '{meta_path.name}': {unpacked_sha!r}")
        if unpacked_size <= 0:
            raise ValueError(f"invalid size_bytes in '{meta_path.name}': {unpacked_size!r}")
        if not _HEX16_RE.fullmatch(compat):
            raise ValueError(f"invalid engine_compat_hash in '{meta_path.name}': {compat!r}")
        if meta_profile != profile:
            raise ValueError(
                f"cpu_profile mismatch in '{meta_path.name}': {meta_profile!r} != {profile!r}"
            )
        compiled_from = str(meta.get("program_sha256", ""))
        if compiled_from != program_sha256:
            raise ValueError(
                f"'{zst_path.name}' was compiled from {compiled_from or 'an unnamed program'}, "
                f"and the catalog pins {program_sha256}"
            )
        comp_sha, comp_size = _sha256_file(zst_path)
        entries.append(
            {
                "role": "cwasm",
                "local_path": f"{program_name}/{base}",
                "asset_name": zst_path.name,
                "sha256": unpacked_sha,
                "size_bytes": unpacked_size,
                "compressed_sha256": comp_sha,
                "compressed_size_bytes": comp_size,
                "platform": plat,
                "cpu_profile": profile,
                "engine_compat_hash": compat,
                "guest_role": guest_role,
            }
        )
        if profile == "portable":
            seen_portable.add(plat)
    missing = [p for p in REQUIRED_CWASM_PLATFORMS if p not in seen_portable]
    if missing:
        raise ValueError(
            f"program '{program_name}' ({wasm_stem}) missing portable .cwasm for: "
            + ", ".join(missing)
        )
    return entries


def _collect_patch_entries(program_name: str, repo_root: Path) -> list[dict[str, str]]:
    patch_dir = repo_root / "guests" / program_name / "patches"
    if not patch_dir.is_dir():
        return []
    out: list[dict[str, str]] = []
    for patch_file in sorted(patch_dir.glob("*.patch")):
        digest, _ = _sha256_file(patch_file)
        out.append({"path": patch_file.relative_to(repo_root).as_posix(), "sha256": digest})
    return out


def _compiled_rows(
    program_name: str, files: list[dict[str, Any]], cwasm_dir: Path
) -> list[dict[str, Any]]:
    """A row for each compiled file of the programs that `files` pins."""
    stems = {e[0]: e[2].removesuffix(".wasm") for e in _PROGRAM_LAYOUT[program_name]}
    return [
        row
        for f in files
        if f["role"] in _CWASM_ROLES
        for row in _collect_cwasm_entries(
            program_name, f["role"], stems[f["role"]], f["sha256"], cwasm_dir
        )
    ]


def _build_program_files(program_name: str, guests_dir: Path) -> list[dict[str, Any]]:
    layout = _PROGRAM_LAYOUT.get(program_name)
    if layout is None:
        raise ValueError(f"unsupported catalog program '{program_name}'")
    files: list[dict[str, Any]] = []
    for role, local_path, unpacked_name, compressed_name, required in layout:
        unpacked_path = guests_dir / unpacked_name
        if not unpacked_path.is_file():
            if required:
                raise FileNotFoundError(
                    f"missing required Stage 1 file '{unpacked_name}' for '{program_name}' "
                    f"in {guests_dir}"
                )
            continue
        sha, size = _sha256_file(unpacked_path)
        rec: dict[str, Any] = {
            "role": role,
            "local_path": local_path,
            "asset_name": compressed_name or unpacked_name,
            "sha256": sha,
            "size_bytes": size,
        }
        if compressed_name is not None:
            comp_path = guests_dir / compressed_name
            if not comp_path.is_file():
                raise FileNotFoundError(
                    f"missing compressed Stage 1 asset '{compressed_name}' for '{program_name}'"
                )
            c_sha, c_size = _sha256_file(comp_path)
            rec["compressed_sha256"] = c_sha
            rec["compressed_size_bytes"] = c_size
        files.append(rec)
    return files


def render_manifest_toml(doc: dict[str, Any]) -> str:
    """Serialize a catalog manifest dict into deterministic, canonical TOML."""
    lines: list[str] = [
        f"schema_version = {int(doc['schema_version'])}",
        f"release_tag = {_toml_str(str(doc['release_tag']))}",
        f"wasmtime_version = {_toml_str(str(doc['wasmtime_version']))}",
        f"base_url = {_toml_str(str(doc['base_url']))}",
        "",
    ]
    for prog in doc["programs"]:
        aliases = ", ".join(_toml_str(str(a)) for a in prog.get("aliases", []))
        lines.extend(
            [
                "[[programs]]",
                f"name = {_toml_str(str(prog['name']))}",
                f"aliases = [{aliases}]",
                f"tier = {int(prog['tier'])}",
                f"version = {_toml_str(str(prog['version']))}",
                f"license = {_toml_str(str(prog['license']))}",
                f"exec_model = {_toml_str(str(prog['exec_model']))}",
                f"tools = {_toml_bool(bool(prog.get('tools', False)))}",
                f"sessions = {_toml_bool(bool(prog.get('sessions', False)))}",
                f"snapshots = {_toml_bool(bool(prog.get('snapshots', False)))}",
            ]
        )
        for tag_key in ("release_tag", "precompiled_tag"):
            if prog.get(tag_key):
                lines.append(f"{tag_key} = {_toml_str(str(prog[tag_key]))}")
        lines.append(f"description = {_toml_str(str(prog['description']))}")
        for table_key in ("manuals", "manual_sha256"):
            table = prog.get(table_key)
            if table:
                cells = ", ".join(
                    f"{_toml_str(str(k))} = {_toml_str(str(v))}" for k, v in table.items()
                )
                lines.append(f"{table_key} = {{ {cells} }}")
        lines.append("")
        for f in prog.get("files", []):
            lines.append("[[programs.files]]")
            lines.append(f"role = {_toml_str(str(f['role']))}")
            lines.append(f"local_path = {_toml_str(str(f['local_path']))}")
            lines.append(f"asset_name = {_toml_str(str(f['asset_name']))}")
            lines.append(f"sha256 = {_toml_str(str(f['sha256']))}")
            lines.append(f"size_bytes = {int(f['size_bytes'])}")
            for opt_str in ("compressed_sha256",):
                if f.get(opt_str) is not None:
                    lines.append(f"{opt_str} = {_toml_str(str(f[opt_str]))}")
            if f.get("compressed_size_bytes") is not None:
                lines.append(f"compressed_size_bytes = {int(f['compressed_size_bytes'])}")
            for opt_key in ("platform", "cpu_profile", "engine_compat_hash", "guest_role"):
                if f.get(opt_key) is not None:
                    lines.append(f"{opt_key} = {_toml_str(str(f[opt_key]))}")
            lines.append("")
        for p in prog.get("patches", []):
            lines.append("[[programs.patches]]")
            lines.append(f"path = {_toml_str(str(p['path']))}")
            lines.append(f"sha256 = {_toml_str(str(p['sha256']))}")
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def generate_manifest(
    *,
    template_path: Path,
    guests_dir: Path | None,
    cwasm_dir: Path | None,
    release_tag: str,
    repo_root: Path,
    selected_programs: list[str] | None = None,
    require_all_programs: bool = False,
    base_url: str | None = None,
) -> str:
    """The catalog with the programs of `guests_dir` and the compiled files of `cwasm_dir` pinned.

    With no `guests_dir`, every program stays as the template pins it, and the compiled files
    alone come from `release_tag`.
    """
    if guests_dir is None and cwasm_dir is None:
        raise ValueError("neither programs nor compiled files were given")
    doc = tomllib.loads(template_path.read_text(encoding="utf-8"))
    if doc.get("schema_version") != 1:
        raise ValueError(f"unsupported schema_version {doc.get('schema_version')!r}")
    if base_url is not None:
        doc["base_url"] = base_url
    if cwasm_dir is not None:
        cargo = tomllib.loads((repo_root / "Cargo.toml").read_text(encoding="utf-8"))
        doc["wasmtime_version"] = cargo["workspace"]["dependencies"]["wasmtime"]["version"]
    if selected_programs is None:
        if guests_dir is not None:
            doc["release_tag"] = release_tag
        target_set = {str(p["name"]) for p in doc["programs"]}
    else:
        target_set = set(selected_programs)
        known = {str(p["name"]) for p in doc["programs"]}
        unknown = sorted(target_set - known)
        if unknown:
            raise ValueError(f"unknown program(s): {', '.join(unknown)}")

    updated_programs: list[dict[str, Any]] = []
    for prog in doc["programs"]:
        name = str(prog["name"])
        if name not in target_set:
            updated_programs.append(prog)
            continue
        new_prog = dict(prog)
        if guests_dir is None:
            files = [f for f in prog["files"] if f["role"] != "cwasm"]
            new_prog["precompiled_tag"] = release_tag
        else:
            files = _build_program_files(name, guests_dir)
            new_prog["release_tag"] = release_tag
            for stale in ("precompiled_tag", "patches"):
                new_prog.pop(stale, None)
            if patches := _collect_patch_entries(name, repo_root):
                new_prog["patches"] = patches
        if cwasm_dir is not None:
            files += _compiled_rows(name, files, cwasm_dir)
        updated_programs.append(new_prog | {"files": files})
    doc["programs"] = updated_programs

    if require_all_programs:
        names = {str(p["name"]) for p in doc["programs"]}
        missing_progs = sorted(set(_PROGRAM_LAYOUT) - names)
        if missing_progs:
            raise ValueError(f"manifest missing catalog programs: {', '.join(missing_progs)}")

    rendered = render_manifest_toml(doc)
    # Round-trip parse verification before returning.
    reparsed = tomllib.loads(rendered)
    assert len(reparsed["programs"]) == len(doc["programs"])
    return rendered


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate pinned Stage 1 wasiverse artifacts.toml")
    parser.add_argument("--template", type=Path, default=Path("manifests/artifacts.toml"))
    parser.add_argument("--guests-dir", type=Path, default=None)
    parser.add_argument("--cwasm-dir", type=Path, default=None)
    parser.add_argument("--release-tag", required=True)
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--programs", default=None, help="Comma-separated subset of programs")
    parser.add_argument("--require-all-programs", action="store_true")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--mirror", type=Path, action="append", default=[])
    ns = parser.parse_args(argv)

    selected = (
        [p.strip() for p in ns.programs.split(",") if p.strip()]
        if ns.programs is not None
        else None
    )
    rendered = generate_manifest(
        template_path=ns.template,
        guests_dir=ns.guests_dir,
        cwasm_dir=ns.cwasm_dir,
        release_tag=ns.release_tag,
        repo_root=ns.repo_root,
        selected_programs=selected,
        require_all_programs=ns.require_all_programs,
        base_url=ns.base_url,
    )
    for target in (ns.out, *ns.mirror):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(rendered, encoding="utf-8")
    digest = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    print(f"Generated pinned manifest ({len(rendered)} bytes, sha256={digest}) -> {ns.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
