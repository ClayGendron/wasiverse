"""Fetch what one shard of the suites reads: `python -m tests.suites.fetch --shard NAME`.

The program the shard tests goes to the store. A shard of another program than Python then reads
the archives `programs.py` names, by their lines in guests/SHA256SUMS, and nothing below.

The pytest kit (`plans/kit.txt`) goes to build/suites/kit/; each source tarball a shard's
families read goes to downloads/<name>, unpacked into build/ with tarfile's `data` filter and
patched with the patches the build carries (`scripts/steps/apply_patches.sh`, the applier the
build runs); a test-source family's tie wheel goes to downloads/, and its test-only wheels
(`plans/kit-extra.txt`) beside the kit.

Every file is trusted by its SHA-256 alone, never by its host: a tarball's or wheel's pin is the
line of downloads/SHA256SUMS, a kit wheel's its kit line, and a download is renamed into place
only when it matches. A download script line may name a mirror after the file's name: it is
asked first and the line's own URL second. A tree already in build/ is kept only when it is its
tarball with the carried patches applied, file for file; any other is refused by name.

Every tree of each family a shard's groups belong to is fetched, not only the groups' own, since
a family's groups share one stage. numpy and pandas share theirs; CPython's tests are its own.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tarfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import wasiverse
from tests.suites import package_suites, places, programs, shards, sources
from tests.suites import pytest_suites as upstream

DOWNLOAD_SCRIPT = places.REPO / "scripts" / "00_download.sh"
APPLIER = places.REPO / "scripts" / "steps" / "apply_patches.sh"
PATCHES = places.REPO / "recipes" / "patches"
ATTEMPTS, PAUSE = 3, 10  # tries per file, and seconds between them: one bad moment is not a red run
GET_LINE = re.compile(r"^\s*(?:get|tests) (https://\S+) (\S+)(?: (https://\S+))?\s*$", re.M)


def fetch(sha: str, url: str, folder: Path, name: str = "") -> str | None:
    """Download one file into `folder` as `name` (or the URL's last part); None when it is in
    place with its hash, else why it is not."""
    dest = folder / (name or url.rsplit("/", 1)[1])
    if dest.is_file() and places.sha256_file(dest) == sha:
        return None
    part = dest.with_name(dest.name + ".part")
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(url, timeout=120) as r, part.open("wb") as f:
                while chunk := r.read(1 << 20):
                    f.write(chunk)
            break
        except OSError as e:  # URLError and timeouts are OSErrors
            part.unlink(missing_ok=True)
            if attempt == ATTEMPTS:
                return f"{dest.name}: {urlsplit(url).netloc} failed {ATTEMPTS} times: {e}"
            time.sleep(PAUSE)
    got = places.sha256_file(part)
    if got != sha:
        part.unlink()
        return f"{dest.name}: SHA-256 {got}, the pin says {sha}"
    part.replace(dest)
    print(f"fetched {dest.name} from {url}")
    return None


def fetch_first(sha: str, urls: tuple[str, ...], folder: Path, name: str) -> str | None:
    """`fetch` from each URL in turn, a mirror before its origin, until one serves the pinned
    bytes."""
    why = []
    for url in urls:
        e = fetch(sha, url, folder, name)
        if e is None:
            if why:
                print(f"{name}: the mirror failed ({why[0]}); fetched from the origin")
            return None
        why.append(e.split(": ", 1)[1])
    return f"{name}: " + "; ".join(f"{url}: {w}" for url, w in zip(urls, why, strict=True))


def get_urls(script_text: str) -> dict[str, tuple[str, ...]]:
    """{file name: its URLs in the order to try} from the download script's lines."""
    return {m[2]: (m[3], m[1]) if m[3] else (m[1],) for m in GET_LINE.finditer(script_text)}


def fetch_kit() -> list[str]:
    places.KIT_WHEELS.mkdir(parents=True, exist_ok=True)
    errors = []
    for sha, url, _ in upstream.kit_entries(upstream.KIT.read_text()):
        if e := fetch(sha, url, places.KIT_WHEELS):
            errors.append(e)
    return errors


def tarball_names(components: list[str], pinned: dict[str, str]) -> tuple[list[str], list[str]]:
    names, errors = [], []
    for c in components:
        found = sorted(n for n in pinned if sources.SOURCE_PATTERNS[c].fullmatch(n))
        if len(found) == 1:
            names.append(found[0])
        else:
            errors.append(f"{c}: {len(found)} pinned tarballs in downloads/SHA256SUMS, not one")
    return names, errors


def unpack(tarball: Path, build: Path) -> Path | None:
    """Unpack into `build/` with tarfile's `data` filter; None when the tree is already there."""
    with tarfile.open(tarball) as t:
        members = t.getmembers()
        for m in members:  # within its own tree, not only within build/ (the data filter's bound)
            parts = m.name.replace("\\", "/").split("/")
            if m.name.startswith(("/", "\\")) or ".." in parts:
                raise ValueError(f"member {m.name!r} refused (outside its tree)")
        tops = {m.name.split("/", 1)[0] for m in members}
        if len(tops) != 1:
            raise ValueError(f"{tarball.name}: not one top folder: {sorted(tops)[:3]}")
        tree = build / tops.pop()
        if tree.exists():
            # Kept only when it is the tarball with its carried patches, file for file: a tree a
            # failed patch step or a hand left different is refused by name.
            drift = sources.tree_drift(tarball, tree)
            if drift:
                shown = "; ".join(drift[:3]) + (
                    f"; +{len(drift) - 3} more" if len(drift) > 3 else ""
                )
                raise ValueError(
                    f"{tree} differs from its pins ({shown}): remove it to fetch again"
                )
            print(f"the tree {tree.name} is already in {build}, as its pins make it: kept")
            return None
        build.mkdir(parents=True, exist_ok=True)
        t.extractall(build, members=members, filter="data")
    return tree


def fetch_trees(components: list[str]) -> list[str]:
    pinned = places.read_pin_list()
    urls = get_urls(DOWNLOAD_SCRIPT.read_text())
    names, errors = tarball_names(components, pinned)
    errors += [f"{n}: no get line in {DOWNLOAD_SCRIPT.name}" for n in names if n not in urls]
    if errors:
        return errors
    for name in names:
        if e := fetch_first(pinned[name], urls[name], places.DOWNLOADS, name):
            return [e]
    for name in names:
        try:
            tree = unpack(places.DOWNLOADS / name, places.BUILD)
        except (OSError, ValueError, tarfile.TarError) as e:
            return [f"{name}: {e}"]
        if tree is None:
            continue
        r = subprocess.run(["sh", str(APPLIER), str(tree), str(PATCHES / tree.name)], check=False)
        if r.returncode != 0:
            return [f"{tree.name}: the carried patches did not apply (exit {r.returncode})"]
        print(f"the tree {tree.name} is in {places.BUILD}")
    return []


def shard_components(groups: set[str], configs: dict[str, upstream.Config]) -> list[str]:
    """Every source component of each family (one grant) the groups belong to."""
    families = {c.grant for c in configs.values() if groups & set(c.groups)}
    out = [c.component or p for p, c in configs.items() if c.grant in families]
    for c in configs.values():
        if c.grant in families and c.driver == "package":
            out += [s for s in c.keys.extra_sources.values() if s not in out]
    return out


def shard_files(
    groups: set[str], configs: dict[str, upstream.Config]
) -> tuple[list[str], list[str]]:
    """The tie wheels of the groups' test-source families, and the test-only extras they name."""
    wheels, extras = [], []
    for c in configs.values():
        if c.driver != "package" or not groups & set(c.groups) or not c.keys.test_source:
            continue
        if c.keys.wheel and c.keys.wheel not in wheels:
            wheels.append(c.keys.wheel)
        extras += [e for e in c.keys.kit_extra if e not in extras]
    return wheels, extras


def fetch_files(wheels: list[str], extras: list[str]) -> list[str]:
    pinned = places.read_pin_list()
    urls = get_urls(DOWNLOAD_SCRIPT.read_text())
    errors = []
    for w in wheels:
        if w not in urls or w not in pinned:
            errors.append(f"{w}: no get line or no pin")
        elif e := fetch_first(pinned[w], urls[w], places.DOWNLOADS, w):
            errors.append(e)
    entries = {
        package_suites.extra_name(f): (sha, url)
        for sha, url, f in package_suites.extra_entries(package_suites.KIT_EXTRA.read_text())
    }
    places.KIT_WHEELS.mkdir(parents=True, exist_ok=True)
    for x in extras:
        if x not in entries:
            errors.append(f"{x}: not in kit-extra.txt")
        elif e := fetch(*entries[x], places.KIT_WHEELS):
            errors.append(e)
    return errors


def fetch_archives(groups: set[str]) -> list[str]:
    """The archives the groups of JavaScript and Perl read."""
    found = {programs.pinned(programs.GROUPS[group][0].source) for group in groups}
    return [e for sha, name, url in found if (e := fetch(sha, url, places.DOWNLOADS, name))]


def fetch_for_python(groups: set[str]) -> list[str]:
    configs = upstream.load_all()
    components = shard_components(groups, configs)
    errors: list[str] = []
    if any(c != "cpython" for c in components):  # CPython's runner is in its own Lib/test
        errors = fetch_kit()
    if not errors:
        errors = fetch_trees(components)
    if not errors:
        errors = fetch_files(*shard_files(groups, configs))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.suites.fetch")
    parser.add_argument("--shard", required=True, help="a shard of shards.toml")
    args = parser.parse_args(argv)
    plan = shards.load()
    if args.shard not in plan:
        print(f"error: no shard {args.shard} in shards.toml", file=sys.stderr)
        return 2
    groups = set(plan[args.shard].groups)
    program = plan[args.shard].program
    wasiverse.download(program)
    if not groups:
        print(f"nothing more to fetch: shard {args.shard} runs no group")
        return 0
    errors = fetch_for_python(groups) if program == "python" else fetch_archives(groups)
    for e in errors:
        print(e, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
