"""Move the workspace to a new release of Wasmtime.

    uv run --no-project python -I release/wasmtime_update.py <version>

The version is written once, in the root `Cargo.toml`. This changes it there, has cargo resolve the
lock again, and checks that the lock holds that version and no other. A fault puts both files back
as they were, so the workspace is moved whole or not at all. Standard library only.
"""

from __future__ import annotations

import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path

RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
# Wasmtime, and the part of it that is read for its version. Both move together.
PACKAGES = ("wasmtime", "wasmtime-environ")
FILES = ("Cargo.toml", "Cargo.lock")


def current(root: Path) -> str:
    doc = tomllib.loads((root / "Cargo.toml").read_text(encoding="utf-8"))
    return str(doc["workspace"]["dependencies"]["wasmtime"]["version"])


def locked_versions(root: Path) -> dict[str, str]:
    doc = tomllib.loads((root / "Cargo.lock").read_text(encoding="utf-8"))
    return {p["name"]: p["version"] for p in doc["package"] if p["name"] in PACKAGES}


def _order(version: str) -> tuple[int, ...]:
    match = RELEASE.fullmatch(version)
    if not match:
        sys.exit(f"ERROR: '{version}' is not a release of Wasmtime, such as 51.0.2")
    return tuple(int(part) for part in match.groups())


def _cargo(root: Path) -> None:
    command = ["cargo", "metadata", "--format-version", "1"]
    subprocess.run(command, cwd=root, check=True, stdout=subprocess.DEVNULL)


def update(root: Path, version: str, resolve: Callable[[Path], None] = _cargo) -> None:
    old = current(root)
    if _order(version) <= _order(old):
        sys.exit(f"ERROR: the workspace is at Wasmtime {old}, and {version} is not newer")
    before = {name: (root / name).read_bytes() for name in FILES}
    try:
        text = before["Cargo.toml"].decode("utf-8")
        for name in PACKAGES:
            line = f'{name} = {{ version = "{old}"'
            if text.count(line) != 1:
                sys.exit(f"ERROR: the root Cargo.toml does not name {name} {old} once")
            text = text.replace(line, f'{name} = {{ version = "{version}"')
        (root / "Cargo.toml").write_text(text, encoding="utf-8")
        resolve(root)
        locked = locked_versions(root)
        if locked != dict.fromkeys(PACKAGES, version):
            sys.exit(f"ERROR: {version} was asked for, and cargo locked {locked}")
    except BaseException:
        for name, data in before.items():
            (root / name).write_bytes(data)
        raise


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: wasmtime_update.py <version>")
    update(Path(__file__).resolve().parent.parent, sys.argv[1])
    print(f"the workspace is at Wasmtime {sys.argv[1]}")
