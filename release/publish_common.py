"""What the wasiverse release's three publish scripts share: reading the attested files, asking a
registry what it holds, publishing only what it lacks, and reading each package back.

Every file a script publishes is one the release attested and listed in `SHA256SUMS`; it is read
from the release's folder and refused, by name, when its bytes are not the listed ones. Before a
package is published, the registry is asked for that version. Absent, it is published. Present
with the attested file's digest, it is skipped, so re-running a failed publish job repeats
nothing. Present with another digest, the script stops and names both: a registry never takes a
version twice, and a second build of it is never the attested one.

Reading back asks each registry until it answers. An answer that says something is not there yet
(a 404, a version or a provenance not listed) is asked again, TRIES times in all, WAIT seconds
apart: a bounded read of the project's own upload, once per release. Anything else fails at
once: an answer that is there and wrong, and a host that is down or will not answer, which is
never asked again on a timer. Every request times out after TIMEOUT seconds, follows a redirect
only to the same scheme and host, and reads at most MAX_BODY bytes; an answer that is not in the
shape the registry documents is wrong, never a traceback. Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent))
from archives import read_sums  # noqa: E402

TRIES = 6
WAIT = 20
TIMEOUT = 30
USER_AGENT = "wasiverse-release-readback"
# The largest answer read from a registry: far above any package document or provenance bundle.
MAX_BODY = 32 * 1024 * 1024
# What a registry's answer in an unexpected shape raises when it is read as the documented one.
SHAPE_ERRORS = (ValueError, TypeError, AttributeError, KeyError, IndexError)

Fetch = Callable[[str], tuple[int, bytes]]
Out = Callable[[str], object]
Sleep = Callable[[float], object]


class Missing(Exception):
    """The registry does not hold it yet; asked again."""


class Wrong(Exception):
    """The registry holds something other than the release's; never asked again."""


class NoAnswer(Wrong):
    """The registry could not be asked. A read-back asks again. Anything else stops, since what the
    registry holds is not known."""


class _SameHost(HTTPRedirectHandler):
    """Follows a redirect only to the scheme and host it was asked of."""

    def redirect_request(  # type: ignore[no-untyped-def]
        self, req, fp, code, msg, headers, newurl
    ):
        old, new = urlsplit(req.full_url), urlsplit(newurl)
        if (new.scheme, new.hostname, new.port) != (old.scheme, old.hostname, old.port):
            raise Wrong(f"{req.full_url} redirected to {newurl}, off its scheme or host")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_url(url: str, accept: str = "application/json") -> tuple[int, bytes]:
    """The status and body of a GET, an HTTP error as its status, a failed connection as 0. A
    redirect off the scheme or host, or a body over MAX_BODY bytes, is Wrong."""
    request = Request(url, headers={"Accept": accept, "User-Agent": USER_AGENT})
    try:
        with build_opener(_SameHost).open(request, timeout=TIMEOUT) as response:
            body = response.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                raise Wrong(f"{url} answered with more than {MAX_BODY} bytes")
            return response.status, body
    except HTTPError as error:
        return error.code, b""
    except (URLError, TimeoutError, OSError):
        return 0, b""


def get_json(fetch: Fetch, url: str, what: str) -> dict[str, Any]:
    """The JSON object at `url`. A 404 is Missing, a lost connection or a busy or broken server is
    NoAnswer, and any other failure is Wrong."""
    status, body = fetch(url)
    if status == 404:
        raise Missing(f"{what} answered 404")
    if status != 200:
        kind = NoAnswer if status in (0, 429) or status >= 500 else Wrong
        raise kind(f"{what} answered {status or 'no connection'}")
    try:
        doc = json.loads(body)
    except ValueError as error:
        raise Wrong(f"{what} answered with no JSON") from error
    if not isinstance(doc, dict):
        raise Wrong(f"{what} answered with JSON that is not an object")
    return doc


def get_json_or_none(fetch: Fetch, url: str, what: str) -> dict[str, Any] | None:
    """The JSON object at `url`, or None where the registry answers 404."""
    try:
        return get_json(fetch, url, what)
    except Missing:
        return None


def _shape(error: BaseException) -> str:
    return f"the registry's answer is not in the shape it documents ({type(error).__name__})"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def attested_files(folder: Path, sums_text: str, names: Iterable[str]) -> dict[str, bytes]:
    """Each named file's bytes, read from the release's folder: refused, naming the file, when it
    is absent, has no line in `SHA256SUMS`, or is not the bytes that line gives."""
    try:
        sums = read_sums(sums_text)
    except ValueError as error:
        raise Wrong(f"SHA256SUMS: {error}") from error
    files: dict[str, bytes] = {}
    for name in names:
        if name not in sums:
            raise Wrong(f"{name} has no line in SHA256SUMS")
        path = folder / name
        if not path.is_file():
            raise Wrong(f"{name} is not in {folder}")
        data = path.read_bytes()
        if sha256(data) != sums[name]:
            raise Wrong(f"{name} has SHA-256 {sha256(data)}; SHA256SUMS gives {sums[name]}")
        files[name] = data
    return files


def publish_each(
    names: list[str],
    held: Callable[[str], str | None],
    ours: Callable[[str], str],
    upload: Callable[[str], None],
    *,
    registry: str,
    out: Out = print,
) -> int:
    """Publish `names` in order: each the registry lacks is uploaded, each it holds with our
    digest skipped, and the first it holds with another digest stops the run, naming both. 0 when
    every name is on the registry with our digest or was uploaded, else 1."""
    for name in names:
        try:
            theirs = held(name)
            if theirs is None:
                upload(name)
                out(f"published {name} to {registry}")
            elif theirs == ours(name):
                out(f"skip: {name} is on {registry} with the attested digest {ours(name)}")
            else:
                out(
                    f"FAIL: {name} is on {registry} with {theirs}; the attested file's is "
                    f"{ours(name)}; nothing after it was published"
                )
                return 1
        except (Missing, Wrong) as error:
            out(f"FAIL: {name}: {error}; nothing after it was published")
            return 1
        except SHAPE_ERRORS as error:
            out(f"FAIL: {name}: {_shape(error)}; nothing after it was published")
            return 1
    return 0


def read_back(
    names: list[str],
    judge: Callable[[str], str],
    *,
    tries: int = TRIES,
    wait: float = WAIT,
    sleep: Sleep = time.sleep,
    out: Out = print,
) -> int:
    """Judge each name until the registry answers: `judge` returns a line saying what holds, or
    raises Missing or NoAnswer (asked again) or Wrong (fails at once). 0 when every name holds, else
    1 with one line naming the first that does not."""
    for name in names:
        for attempt in range(1, tries + 1):
            try:
                out(judge(name))
                break
            except (Missing, NoAnswer) as error:
                if attempt == tries:
                    out(f"FAIL: {name}: after {tries} tries, {error}")
                    return 1
                out(f"try {attempt} of {tries} for {name}: {error}; again in {wait} seconds")
                sleep(wait)
            except Wrong as error:
                out(f"FAIL: {name}: {error}")
                return 1
            except SHAPE_ERRORS as error:
                out(f"FAIL: {name}: {_shape(error)}")
                return 1
    return 0
