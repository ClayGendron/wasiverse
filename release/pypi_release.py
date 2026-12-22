"""Publish the release's wheels to PyPI and read them back.

    python3 -I release/pypi_release.py publish --dir <assets> --sums <SHA256SUMS>
        --version <version>
    python3 -I release/pypi_release.py readback --sums <SHA256SUMS> --repository <owner>/<repo>
        --version <version> --url-out <file>

The set is every wheel SHA256SUMS names, each with its PEP 740 attestation
(`<wheel>.publish.attestation`) beside it. `publish` asks PyPI which files the version already
holds: a wheel held with the attested SHA-256 is skipped, one held with another stops the run
naming both, a file PyPI lists that the release did not build stops it too, and every other wheel
is uploaded with its attestation by `uv publish` through trusted publishing.

`readback` requires PyPI to list exactly the release's wheels for the version, each with its
SHA-256 at an address on files.pythonhosted.org, and each with provenance from this repository's
release.yml in the pypi environment. It writes the addresses, one per line, for the signature
check that follows. Standard library only.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

# The release runs its scripts with -I, which keeps this folder off the path.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import archives  # noqa: E402
import publish_common as common  # noqa: E402

PYPI = "https://pypi.org"
FILES_HOST = "https://files.pythonhosted.org/packages/"
PROJECT = "wasiverse"
WORKFLOW = "release.yml"
ENVIRONMENT = "pypi"
ATTESTATION = ".publish.attestation"
# PyPI's APIs can lag an upload, so the read-back asks again this many seconds apart.
WAIT = 30


def release_wheels(sums: str) -> dict[str, str]:
    """Every wheel SHA256SUMS names, with its SHA-256."""
    try:
        listed = archives.read_sums(sums)
    except ValueError as error:
        raise common.Wrong(f"SHA256SUMS: {error}") from error
    wheels = {name: digest for name, digest in listed.items() if name.endswith(".whl")}
    if not wheels:
        raise common.Wrong("SHA256SUMS names no wheel")
    return wheels


def _listed(fetch: common.Fetch, index: str, version: str) -> dict[str, dict[str, Any]] | None:
    """The files PyPI lists for the version, by name; None where it lists none."""
    url = f"{index}/pypi/{PROJECT}/{version}/json"
    doc = common.get_json_or_none(fetch, url, f"PyPI, asked for {PROJECT} {version},")
    if doc is None:
        return None
    return {str(f.get("filename")): f for f in doc.get("urls", [])}


def _digest(entry: dict[str, Any]) -> str:
    return str(entry.get("digests", {}).get("sha256", "")).lower()


def _refuse_others(listed: dict[str, Any], wheels: dict[str, str], version: str) -> None:
    others = sorted(set(listed) - set(wheels))
    if others:
        raise common.Wrong(
            f"PyPI lists {', '.join(others)} for {version}, which this release did not build"
        )


def uv_publish(path: Path) -> None:
    """The real upload: uv sends the wheel and its attestation through trusted publishing."""
    command = ["uv", "publish", "--no-config", "--trusted-publishing", "always"]
    done = subprocess.run([*command, str(path), str(path) + ATTESTATION])
    if done.returncode != 0:
        raise common.Wrong(f"uv publish exited {done.returncode}")


def publish(
    folder: Path,
    sums: str,
    version: str,
    *,
    index: str = PYPI,
    upload: Callable[[Path], None] = uv_publish,
    fetch: common.Fetch = common.fetch_url,
    out: common.Out = print,
) -> int:
    try:
        wheels = release_wheels(sums)
        common.attested_files(folder, sums, wheels)
        for wheel in wheels:
            if not (folder / (wheel + ATTESTATION)).is_file():
                raise common.Wrong(f"{wheel} has no {wheel + ATTESTATION} beside it")
        listed = _listed(fetch, index, version) or {}
        _refuse_others(listed, wheels, version)
    except common.Wrong as error:
        out(f"FAIL: {error}")
        return 1
    except common.SHAPE_ERRORS as error:
        out(f"FAIL: PyPI's list of {version}: {common._shape(error)}; nothing was published")
        return 1
    return common.publish_each(
        list(wheels),
        lambda wheel: _digest(listed[wheel]) if wheel in listed else None,
        lambda wheel: wheels[wheel],
        lambda wheel: upload(folder / wheel),
        registry=index,
        out=out,
    )


def _address(entry: dict[str, Any], wheel: str) -> str:
    """The wheel's address on PyPI's file host, as the JSON API gives it, or Wrong. Only PyPI's
    own shape is taken: two, two and sixty hex digits of the file's hash, then its name."""
    url = entry.get("url")
    shape = rf"{re.escape(FILES_HOST)}[0-9a-f]{{2}}/[0-9a-f]{{2}}/[0-9a-f]{{60}}/{re.escape(wheel)}"
    if not isinstance(url, str) or not re.fullmatch(shape, url):
        raise common.Wrong(
            f"PyPI gives {wheel} the address {url!r}, not one on files.pythonhosted.org"
        )
    return url


def _same(a: object, b: str) -> bool:
    return isinstance(a, str) and a.casefold() == b.casefold()


def judge(
    fetch: common.Fetch, index: str, version: str, wheels: dict[str, str], repository: str
) -> Callable[[str], str]:
    def one(wheel: str) -> str:
        listed = _listed(fetch, index, version)
        if listed is None:
            raise common.Missing(f"PyPI lists no file for {PROJECT} {version}")
        _refuse_others(listed, wheels, version)
        if wheel not in listed:
            raise common.Missing(f"PyPI does not list {wheel}")
        served = _digest(listed[wheel])
        if served != wheels[wheel]:
            raise common.Wrong(
                f"PyPI serves {wheel} with SHA-256 {served}, not the release's {wheels[wheel]}"
            )
        _address(listed[wheel], wheel)
        url = f"{index}/integrity/{PROJECT}/{version}/{wheel}/provenance"
        provenance = common.get_json(fetch, url, f"PyPI's provenance for {wheel}")
        for bundle in provenance.get("attestation_bundles") or []:
            publisher = bundle.get("publisher") or {}
            if (
                _same(publisher.get("kind"), "GitHub")
                and _same(publisher.get("repository"), repository)
                and _same(publisher.get("workflow"), WORKFLOW)
                and _same(publisher.get("environment"), ENVIRONMENT)
                and bundle.get("attestations")
            ):
                return f"ok: {wheel} on PyPI has the release's SHA-256 and provenance"
        raise common.Wrong(
            f"{wheel}'s provenance does not name {repository} {WORKFLOW} in "
            f"{ENVIRONMENT} with an attestation"
        )

    return one


def readback(
    sums: str,
    repository: str,
    version: str,
    *,
    index: str = PYPI,
    fetch: common.Fetch = common.fetch_url,
    out: common.Out = print,
    keep: common.Out = lambda _: None,
    wait: float = WAIT,
    sleep: common.Sleep = time.sleep,
) -> int:
    try:
        wheels = release_wheels(sums)
    except common.Wrong as error:
        out(f"FAIL: {error}")
        return 1
    one = judge(fetch, index, version, wheels, repository)
    code = common.read_back(list(wheels), one, wait=wait, sleep=sleep, out=out)
    if code != 0:
        return code
    # Each wheel was confirmed above. Its address is read from one more listing, which can still
    # fail, and then names why rather than ending in a traceback.
    try:
        listed = _listed(fetch, index, version) or {}
        keep("\n".join(_address(listed[w], w) for w in wheels))
    except common.Wrong as error:
        out(f"FAIL: the confirmed wheels' addresses could not be read: {error}")
        return 1
    except common.SHAPE_ERRORS as error:
        out(f"FAIL: the confirmed wheels' addresses could not be read: {common._shape(error)}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    up = sub.add_parser("publish")
    up.add_argument("--dir", type=Path, required=True)
    back = sub.add_parser("readback")
    back.add_argument("--repository", required=True)
    back.add_argument("--url-out", type=Path, required=True)
    for p in (up, back):
        p.add_argument("--sums", type=Path, required=True)
        p.add_argument("--version", required=True)
    ns = parser.parse_args(argv)
    sums = ns.sums.read_text(encoding="utf-8")
    if ns.command == "publish":
        return publish(ns.dir, sums, ns.version)
    return readback(
        sums,
        ns.repository,
        ns.version,
        keep=lambda addresses: ns.url_out.write_text(f"{addresses}\n", encoding="utf-8"),
    )


if __name__ == "__main__":
    sys.exit(main())
