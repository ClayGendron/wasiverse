"""Move the workspace to a new release of Wasmtime.

    uv run --no-project python -I release/wasmtime_update.py <version>

The version is written once, in the root `Cargo.toml`. This changes it there, has cargo resolve the
lock again, and checks that the lock holds that version and no other. When the new version needs a
newer Rust than the crates claim to build with, the claim is raised, in `Cargo.toml` and on the
pages that state it. The Rust that every build uses is raised too when it is older still. A fault
puts every file back as it was, so the workspace is moved whole or not at all. Uses the
standard library only.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from pathlib import Path

RELEASE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
# Wasmtime, and the part of it that is read for its version. Both move together.
PACKAGES = ("wasmtime", "wasmtime-environ")
FILES = ("Cargo.toml", "Cargo.lock", "rust-toolchain.toml")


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


def _cargo(root: Path) -> str:
    """Resolve the lock, and give the newest Rust that any package in it needs."""
    command = ["cargo", "metadata", "--format-version", "1"]
    done = subprocess.run(command, cwd=root, check=True, stdout=subprocess.PIPE)
    needs = [p["rust_version"] for p in json.loads(done.stdout)["packages"] if p["source"]]
    return str(max((n for n in needs if n), key=_rust))


def _rust(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _raise_rust(root: Path, needs: str) -> None:
    """Claim no older Rust than the packages need, and build with no older one."""
    needs = ".".join([*needs.split("."), "0", "0"][:3])
    text = (root / "Cargo.toml").read_text(encoding="utf-8")
    claimed = str(tomllib.loads(text)["workspace"]["package"]["rust-version"])
    if _rust(needs) <= _rust(claimed):
        return
    toolchain = (root / "rust-toolchain.toml").read_text(encoding="utf-8")
    ours = str(tomllib.loads(toolchain)["toolchain"]["channel"])
    if _rust(needs) > _rust(ours):
        toolchain = toolchain.replace(f'channel = "{ours}"', f'channel = "{needs}"')
        (root / "rust-toolchain.toml").write_text(toolchain, encoding="utf-8")
    line = f'rust-version = "{claimed}"'
    (root / "Cargo.toml").write_text(
        text.replace(line, f'rust-version = "{needs}"'), encoding="utf-8"
    )
    was, now = (".".join(v.split(".")[:2]) for v in (claimed, needs))
    for page in (root / "docs").glob("*.md"):
        said = page.read_text(encoding="utf-8")
        if f"Rust {was} or later" in said:
            page.write_text(
                said.replace(f"Rust {was} or later", f"Rust {now} or later"), encoding="utf-8"
            )


def update(root: Path, version: str, resolve: Callable[[Path], str] = _cargo) -> None:
    old = current(root)
    if _order(version) <= _order(old):
        sys.exit(f"ERROR: the workspace is at Wasmtime {old}, and {version} is not newer")
    files = [root / name for name in FILES] + sorted((root / "docs").glob("*.md"))
    before = {path: path.read_bytes() for path in files}
    try:
        text = before[root / "Cargo.toml"].decode("utf-8")
        for name in PACKAGES:
            line = f'{name} = {{ version = "{old}"'
            if text.count(line) != 1:
                sys.exit(f"ERROR: the root Cargo.toml does not name {name} {old} once")
            text = text.replace(line, f'{name} = {{ version = "{version}"')
        (root / "Cargo.toml").write_text(text, encoding="utf-8")
        needs = resolve(root)
        locked = locked_versions(root)
        if locked != dict.fromkeys(PACKAGES, version):
            sys.exit(f"ERROR: {version} was asked for, and cargo locked {locked}")
        _raise_rust(root, needs)
    except BaseException:
        for path, data in before.items():
            path.write_bytes(data)
        raise


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: wasmtime_update.py <version>")
    update(Path(__file__).resolve().parent.parent, sys.argv[1])
    print(f"the workspace is at Wasmtime {sys.argv[1]}")
