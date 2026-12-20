"""Refuse a committed manifest's program pins that the releases it names did not publish.

    python3 -I release/committed_pins.py tags --manifest <artifacts.toml> [--manifest ...]
    python3 -I release/committed_pins.py check --manifest <artifacts.toml> [--manifest ...]
        --release <tag>=<folder> [--release ...]
    python3 -I release/committed_pins.py precompiled --manifest <artifacts.toml> [--manifest ...]

A release lane that builds no guests publishes the manifest as it is committed. Each program file
there must then be pinned as the release it names published it, because the command downloads that
file from that release and checks it against the pin. `tags` prints each release the manifests'
programs name, once, in order, and refuses a name that is not a plain release tag. `check` reads,
for each of them, a folder holding that release's `SHA256SUMS` and `artifacts.toml`, which the
caller has downloaded and whose attestations it has verified. It fails when the folder's
`artifacts.toml` is not the one its `SHA256SUMS` lists; when a program file's pins (role, asset
name, SHA-256 and size, compressed or not) differ from that release's `artifacts.toml`; or when
that release's `SHA256SUMS` does not list the file's asset at the digest pinned for it. Compiled
files (`role = "cwasm"`) are left out there: they are compiled per platform and checked by
`precompiled`, which fails when a program lacks a precompiled module for any platform in
`release/platforms.py`. Each fault is one line on stderr naming the program and its file, or the
program and its missing platforms. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import re
import sys
import tomllib
from pathlib import Path
from typing import Any

TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
PIN_FIELDS = (
    "role",
    "asset_name",
    "sha256",
    "size_bytes",
    "compressed_sha256",
    "compressed_size_bytes",
)
COMPILED = "cwasm"


def _platforms() -> tuple[str, ...]:
    spec = importlib.util.spec_from_file_location(
        "platforms", Path(__file__).resolve().parent / "platforms.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module.NAMES)


class PinFault(Exception):
    """A committed manifest that cannot be checked at all."""


def _load(path: Path) -> dict[str, Any]:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _tag_of(doc: dict[str, Any], program: dict[str, Any]) -> str:
    tag = program.get("release_tag") or doc.get("release_tag")
    if not isinstance(tag, str) or not TAG.fullmatch(tag):
        raise PinFault(f"program {program.get('name')!r} names {tag!r}, not a release tag")
    return tag


def release_tags(manifests: list[Path]) -> list[str]:
    """Each release tag the manifests' programs name, once, in the order first named."""
    tags: list[str] = []
    for path in manifests:
        doc = _load(path)
        for program in doc.get("programs") or []:
            tag = _tag_of(doc, program)
            if tag not in tags:
                tags.append(tag)
    return tags


def _sums(text: str) -> dict[str, str]:
    listed: dict[str, str] = {}
    for line in text.splitlines():
        digest, _, name = line.partition(" ")
        name = name.strip().lstrip("*")
        if digest and name:
            listed[name] = digest
    return listed


def _published(tag: str, folder: Path) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """The programs of a release's attested artifacts.toml by name, and its SHA256SUMS."""
    sums = _sums((folder / "SHA256SUMS").read_text(encoding="utf-8"))
    manifest = (folder / "artifacts.toml").read_bytes()
    if sums.get("artifacts.toml") != hashlib.sha256(manifest).hexdigest():
        raise PinFault(f"{tag}: its artifacts.toml is not the one its SHA256SUMS lists")
    doc = tomllib.loads(manifest.decode("utf-8"))
    return {p.get("name"): p for p in doc.get("programs") or []}, sums


def _file_faults(
    name: str, f: dict[str, Any], published: dict[str, Any] | None, tag: str, sums: dict[str, str]
) -> list[str]:
    where = f"{name} {f.get('local_path')}"
    if published is None:
        return [f"{where}: not in {tag}'s artifacts.toml"]
    faults = [
        f"{where}: {field} is {f.get(field)!r} here, {published.get(field)!r} in {tag}"
        for field in PIN_FIELDS
        if f.get(field) != published.get(field)
    ]
    asset = f.get("asset_name")
    want = f.get("compressed_sha256") or f.get("sha256")
    if asset not in sums:
        faults.append(f"{where}: {asset} is not in {tag}'s SHA256SUMS")
    elif sums[asset] != want:
        faults.append(f"{where}: {asset} is {sums[asset]} in {tag}'s SHA256SUMS, pinned {want}")
    return faults


def check(manifests: list[Path], releases: dict[str, Path]) -> tuple[list[str], int]:
    """Every fault in the manifests' uncompiled program pins, and the count of files compared."""
    faults: list[str] = []
    seen: dict[str, tuple[dict[str, dict[str, Any]], dict[str, str]]] = {}
    compared = 0
    for path in manifests:
        doc = _load(path)
        for program in doc.get("programs") or []:
            name = program.get("name")
            tag = _tag_of(doc, program)
            if tag not in releases:
                raise PinFault(f"no release folder for {tag}, which {name!r} names")
            if tag not in seen:
                seen[tag] = _published(tag, releases[tag])
            programs, sums = seen[tag]
            theirs = programs.get(name)
            by_path = {f.get("local_path"): f for f in (theirs or {}).get("files") or []}
            for f in program.get("files") or []:
                if f.get("role") == COMPILED:
                    continue
                compared += 1
                if theirs is None:
                    faults.append(f"{name} {f.get('local_path')}: {tag} publishes no {name!r}")
                    continue
                faults += _file_faults(name, f, by_path.get(f.get("local_path")), tag, sums)
    return faults, compared


def missing_precompiled(doc: dict[str, Any]) -> list[str]:
    """One fault for each program that lacks a precompiled module for a platform the release is
    made for; a module of any CPU profile counts."""
    want = set(_platforms())
    faults = []
    for program in doc.get("programs") or []:
        have = {f.get("platform") for f in program.get("files") or [] if f.get("role") == COMPILED}
        missing = sorted(want - have)
        if missing:
            name = program.get("name")
            faults.append(f"program {name!r} lacks a precompiled module for {', '.join(missing)}")
    return faults


def _release_arg(value: str) -> tuple[str, Path]:
    tag, sep, folder = value.partition("=")
    if not sep or not TAG.fullmatch(tag) or not folder:
        raise argparse.ArgumentTypeError(f"{value!r} is not <tag>=<folder>")
    return tag, Path(folder)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("action", choices=("tags", "check", "precompiled"))
    parser.add_argument("--manifest", type=Path, action="append", required=True)
    parser.add_argument("--release", type=_release_arg, action="append", default=[])
    args = parser.parse_args(argv)
    try:
        if args.action == "tags":
            for tag in release_tags(args.manifest):
                print(tag)
            return 0
        if args.action == "precompiled":
            faults = [
                f"{path}: {fault}"
                for path in args.manifest
                for fault in missing_precompiled(_load(path))
            ]
            for fault in faults:
                print(f"ERROR: {fault}", file=sys.stderr)
            if faults:
                return 1
            programs = len(_load(args.manifest[0]).get("programs") or [])
            print(f"precompiled: {programs} programs, each for {', '.join(_platforms())}")
            return 0
        faults, compared = check(args.manifest, dict(args.release))
    except (PinFault, OSError, tomllib.TOMLDecodeError) as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 1
    for fault in faults:
        print(f"ERROR: {fault}", file=sys.stderr)
    if faults:
        return 1
    tags = ", ".join(sorted({tag for tag, _ in args.release}))
    print(f"committed pins: {compared} program files match the releases they name ({tags})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
