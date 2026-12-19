"""Read the release's pinned images and test tools from `guests/SHA256SUMS`, and fetch them.

    python3 -I release/release_pins.py image <name>
    python3 -I release/release_pins.py fetch <name> --out <folder>

The release's test jobs run its files inside container images (Alpine for musl, AlmaLinux 8 for
the glibc floor) and give each container Node, Bun and Python. Each is pinned in
`guests/SHA256SUMS`, beside the toolchains, and read only from there:

    <sha256>  <name>  docker://<registry>/<image>:<tag>     an image, by its index digest
    <sha256>  <name>  https://<host>/<path>                 a file, by the SHA-256 of its bytes

`image` prints the reference `docker run` takes, `<registry>/<image>:<tag>@sha256:<digest>`, so
the tag says what it is and the digest says which bytes; a line whose digest is not 64 hex digits
is refused, and so is a name with no line. `fetch` downloads a file over https alone, checks its
SHA-256 before writing it, and writes `<folder>/<name>`; a file already there with that digest is
kept. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path
from urllib.request import Request, urlopen

REPO = Path(__file__).resolve().parents[1]
PINS = REPO / "guests" / "SHA256SUMS"
DIGEST = re.compile(r"[0-9a-f]{64}")
IMAGE = re.compile(r"docker://([a-z0-9.-]+(?::\d+)?/[a-z0-9._/-]+):([A-Za-z0-9._-]+)")
TIMEOUT = 120


class PinError(Exception):
    """A pin that is absent or not a pin."""


def pin(name: str, text: str) -> tuple[str, str]:
    """(digest, address) of one name."""
    found = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3 and not parts[0].startswith("#") and parts[1] == name:
            found.append((parts[0], parts[2]))
    if len(found) != 1:
        raise PinError(f"{name} has {len(found)} lines in guests/SHA256SUMS, not one")
    digest, address = found[0]
    if not DIGEST.fullmatch(digest):
        raise PinError(f"{name} has no digest in guests/SHA256SUMS: {digest!r}")
    return found[0]


def image(name: str, text: str) -> str:
    digest, address = pin(name, text)
    m = IMAGE.fullmatch(address)
    if not m:
        raise PinError(f"{name} is not an image: {address!r}")
    return f"{m.group(1)}:{m.group(2)}@sha256:{digest}"


def fetch(name: str, text: str, out: Path) -> Path:
    digest, address = pin(name, text)
    if not address.startswith("https://"):
        raise PinError(f"{name} is not fetched over https: {address!r}")
    dest = out / name
    if dest.is_file() and hashlib.sha256(dest.read_bytes()).hexdigest() == digest:
        return dest
    request = Request(address, headers={"User-Agent": "wasiverse-release"})
    with urlopen(request, timeout=TIMEOUT) as response:
        if not str(response.geturl()).startswith("https://"):
            raise PinError(f"{name} was redirected off https: {response.geturl()}")
        data = response.read()
    got = hashlib.sha256(data).hexdigest()
    if got != digest:
        raise PinError(f"{name} has SHA-256 {got}; guests/SHA256SUMS gives {digest}")
    out.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    return dest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("image")
    one.add_argument("name")
    get = sub.add_parser("fetch")
    get.add_argument("name")
    get.add_argument("--out", type=Path, required=True)
    parser.add_argument("--pins", type=Path, default=PINS)
    ns = parser.parse_args(argv)
    text = ns.pins.read_text(encoding="utf-8")
    try:
        if ns.command == "image":
            print(image(ns.name, text))
        else:
            print(fetch(ns.name, text, ns.out))
    except (PinError, OSError) as error:
        print(f"release_pins: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
