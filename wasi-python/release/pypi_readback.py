"""What PyPI serves for a release's wheel, read back after the upload.

    python3 -I release/pypi_readback.py check --sums release-assets/SHA256SUMS \
        --repository <owner>/<repo> --version <version> --url-out <file>
    python3 -I release/pypi_readback.py rehearse --url-out <file>

`check` finds the one wheel SHA256SUMS names and requires two answers from PyPI: the JSON API lists
that file alone for the version, with that SHA-256, at an address on files.pythonhosted.org, and
the Integrity API holds its provenance with at least one attestation whose publisher is this
repository's wasi-python-release.yml in the pypi environment. A file uploaded without its
attestation has no provenance, and PyPI's page then warns that it was lost. Another file under the
version, beside the wheel or in its place, is never "not there yet": it fails. On success it writes
the wheel's address on PyPI to the --url-out file, and the signature check that follows verifies
the bytes at that address, so it never looks the file up again in a page that can lag the JSON API.
The command-line verifier prints OK for a provenance with no attestation and does not check the
workflow, so this check comes first and the signature check after it.

PyPI's APIs can lag an upload by a few seconds, so an answer that says something is not there
yet (a 404, or no file listed) is asked again, TRIES times in all, WAIT seconds apart: a bounded
read of this project's own upload, once per release. Anything else fails at once: an answer that
is there and wrong (another digest, another file, another publisher), and a host that is down or
will not answer, which is never retried on a timer. Every request times out after TIMEOUT seconds.

`rehearse` runs the same check on a wheel already released with provenance, so a run that never
uploads still proves that the read-back works before a tag needs it. Standard library only; it
exits 0 with one line when everything holds, and 1 with one line naming what does not.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections.abc import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

PROJECT = "wasi-python"
WORKFLOW = "wasi-python-release.yml"
ENVIRONMENT = "pypi"
TRIES = 6
WAIT = 30
TIMEOUT = 30
INTEGRITY_ACCEPT = "application/vnd.pypi.integrity.v1+json, application/json"
FILES_HOST = "https://files.pythonhosted.org/packages/"
# A released wheel whose provenance names this repository, release.yml and the pypi environment.
REHEARSAL_VERSION = "0.1.1"
REHEARSAL_WHEEL = "wasi_python-0.1.1-py3-none-any.whl"
REHEARSAL_SHA256 = "191f22a3320a71e471ad202c7e98d60ed4c647f0ba3866a20d96dc29a1715547"
# The file that signed 0.1.8 and every release before it: its name is in their provenance for good.
REHEARSAL_WORKFLOW = "release.yml"
REHEARSAL_REPOSITORY = "ClayGendron/wasi-python"

Fetch = Callable[[str], tuple[int, bytes]]


class Missing(Exception):
    """PyPI does not hold it yet; asked again."""


class Wrong(Exception):
    """PyPI holds something other than the release's; never asked again."""


def fetch_url(url: str) -> tuple[int, bytes]:
    """The status and body of a GET, an HTTP error as its status, a failed connection as 0."""
    request = Request(
        url,
        headers={
            "Accept": INTEGRITY_ACCEPT,
            "User-Agent": "wasi-python-release-readback",
        },
    )
    try:
        with urlopen(request, timeout=TIMEOUT) as response:
            return response.status, response.read()
    except HTTPError as error:
        return error.code, b""
    except (URLError, TimeoutError, OSError):
        return 0, b""


def one_wheel(sums: str) -> tuple[str, str]:
    """The one wheel SHA256SUMS names, as (file name, SHA-256)."""
    wheels = []
    for line in sums.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].endswith(".whl"):
            wheels.append((parts[1].lstrip("*"), parts[0].lower()))
    if len(wheels) != 1:
        raise Wrong(f"SHA256SUMS names {len(wheels)} wheels, not one")
    return wheels[0]


def _json(status: int, body: bytes, what: str) -> dict:
    # Only a 404 means "not there yet". A host that is down, or answers anything else, fails at
    # once: the read is not retried against an outage, and pypi-verify is re-run alone later.
    if status == 404:
        raise Missing(f"{what} answered 404")
    if status != 200:
        raise Wrong(f"{what} answered {status or 'no connection'}")
    try:
        return json.loads(body)
    except ValueError as error:
        raise Missing(f"{what} answered with no JSON") from error


def _same(a: object, b: str) -> bool:
    return isinstance(a, str) and a.casefold() == b.casefold()


def _address(entry: dict, wheel: str) -> str:
    """The wheel's address on PyPI's file host, as the JSON API gives it, or Wrong. Only PyPI's
    own shape is taken: two, two and sixty hex digits of the file's hash, then its name."""
    url = entry.get("url")
    shape = rf"{re.escape(FILES_HOST)}[0-9a-f]{{2}}/[0-9a-f]{{2}}/[0-9a-f]{{60}}/{re.escape(wheel)}"
    if not isinstance(url, str) or not re.fullmatch(shape, url):
        raise Wrong(f"PyPI gives {wheel} the address {url!r}, not one on files.pythonhosted.org")
    return url


def judge_once(
    fetch: Fetch,
    version: str,
    wheel: str,
    sha256: str,
    repository: str,
    workflow: str = WORKFLOW,
) -> tuple[str, str]:
    """One reading of both APIs: (a line saying what holds, the wheel's address), or Missing, or
    Wrong."""
    files = _json(*fetch(f"https://pypi.org/pypi/{PROJECT}/{version}/json"), "the JSON API")
    names = [str(f.get("filename")) for f in files.get("urls", [])]
    if not names:
        raise Missing(f"PyPI lists no file for {version}")
    others = sorted(n for n in names if n != wheel)
    if others:
        raise Wrong(f"PyPI lists {', '.join(others)} for {version}, beside or in place of {wheel}")
    if len(names) != 1:
        raise Wrong(f"PyPI lists {wheel} {len(names)} times for {version}")
    entry = files["urls"][0]
    served = str(entry.get("digests", {}).get("sha256", "")).lower()
    if served != sha256:
        raise Wrong(f"PyPI serves {wheel} with SHA-256 {served}, not the release's {sha256}")
    address = _address(entry, wheel)
    url = f"https://pypi.org/integrity/{PROJECT}/{version}/{wheel}/provenance"
    provenance = _json(*fetch(url), "the Integrity API")
    bundles = provenance.get("attestation_bundles") or []
    if not bundles:
        raise Missing(f"PyPI holds no provenance for {wheel}")
    for bundle in bundles:
        publisher = bundle.get("publisher") or {}
        if (
            _same(publisher.get("kind"), "GitHub")
            and _same(publisher.get("repository"), repository)
            and _same(publisher.get("workflow"), workflow)
            and _same(publisher.get("environment"), ENVIRONMENT)
            and bundle.get("attestations")
        ):
            line = f"ok: {wheel} on PyPI has the release's SHA-256 and provenance from {repository}"
            return line, address
    publishers = [bundle.get("publisher") for bundle in bundles]
    raise Wrong(
        f"{wheel}'s provenance names {publishers}, not {repository} {workflow} in {ENVIRONMENT} "
        "with an attestation"
    )


def check(
    sums: str,
    repository: str,
    version: str,
    *,
    workflow: str = WORKFLOW,
    fetch: Fetch = fetch_url,
    sleep: Callable[[float], object] = time.sleep,
    out: Callable[[str], object] = print,
    keep: Callable[[str], object] = lambda _: None,
) -> int:
    """0 when PyPI serves the release's wheel alone with its provenance, else 1, with one line.
    On 0, `keep` is given the wheel's address on PyPI's file host."""
    try:
        wheel, sha256 = one_wheel(sums)
    except Wrong as error:
        out(f"FAIL: {error}")
        return 1
    for attempt in range(1, TRIES + 1):
        try:
            line, address = judge_once(fetch, version, wheel, sha256, repository, workflow)
            keep(address)
            out(line)
            return 0
        except Wrong as error:
            out(f"FAIL: {error}")
            return 1
        except Missing as error:
            if attempt == TRIES:
                out(f"FAIL: after {TRIES} tries, {error}")
                return 1
            out(f"try {attempt} of {TRIES}: {error}; again in {WAIT} seconds")
            sleep(WAIT)
    return 1  # not reached: the loop returns on its last try


def rehearse(
    *,
    fetch: Fetch = fetch_url,
    sleep: Callable[[float], object] = time.sleep,
    out: Callable[[str], object] = print,
    keep: Callable[[str], object] = lambda _: None,
) -> int:
    """The check on a released wheel that carries provenance."""
    sums = f"{REHEARSAL_SHA256}  {REHEARSAL_WHEEL}\n"
    return check(
        sums,
        REHEARSAL_REPOSITORY,
        REHEARSAL_VERSION,
        workflow=REHEARSAL_WORKFLOW,
        fetch=fetch,
        sleep=sleep,
        out=out,
        keep=keep,
    )


def _writer(path: str) -> Callable[[str], object]:
    def keep(address: str) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(address + "\n")

    return keep


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("check")
    one.add_argument("--sums", required=True)
    one.add_argument("--repository", required=True)
    one.add_argument("--version", required=True)
    one.add_argument("--url-out", required=True)
    again = sub.add_parser("rehearse")
    again.add_argument("--url-out", required=True)
    args = parser.parse_args(argv)
    keep = _writer(args.url_out)
    if args.command == "rehearse":
        return rehearse(keep=keep)
    with open(args.sums, encoding="utf-8") as handle:
        sums = handle.read()
    return check(sums, args.repository, args.version, keep=keep)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
