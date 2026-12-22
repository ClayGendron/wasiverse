"""Where the suites' inputs and scratch folders are, and the small readers they share.

The Python set the suites test is the one wasiverse runs: the store `WASIVERSE_STORE` names holds
it at `<store>/<release tag>/python`, with its MANIFEST, its snapshot and its library zip. The
suites read the MANIFEST (the pins the tests must be tied to) and the library zip (which packages
and modules the product carries); every run goes through `wasiverse.run("python", ...)`, which
reads the same store.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SUITES = Path(__file__).resolve().parent
PLANS = SUITES / "plans"
EXPECTED = SUITES / "expected"
IN_SANDBOX = SUITES / "in_sandbox"
SHARD_LIST = SUITES / "shards.toml"
BUILD = REPO / "build"
DOWNLOADS = REPO / "downloads"
PIN_LIST = DOWNLOADS / "SHA256SUMS"
# The pytest kit each stage carries, fetched by `tests.suites.fetch`.
KIT_WHEELS = BUILD / "suites" / "kit"
# The sealed stages and every unpacked archive: under the build folder, which git ignores.
STAGES = BUILD / "suites" / "stages"
STORE_ENV = "WASIVERSE_STORE"


class SetMissing(AssertionError):
    """The store holds no Python set the suites can read: a group cannot run, so it fails."""


def python_set() -> Path:
    """The Python set's folder in the store `WASIVERSE_STORE` names. The store is required by
    name, so a run never tests a set it did not mean to; exactly one set must be in it."""
    store = os.environ.get(STORE_ENV)
    if not store:
        raise SetMissing(f"{STORE_ENV} is not set: it names the store that holds the Python set")
    found = sorted(Path(store).resolve().glob("*/python/MANIFEST"))
    if len(found) != 1:
        shown = ", ".join(str(f.parent) for f in found) or "none"
        raise SetMissing(f"{store}: {len(found)} Python sets in the store, not one ({shown})")
    return found[0].parent


def program_file(program: str, name: str) -> Path:
    """One file of another program, in the store `WASIVERSE_STORE` names."""
    (found,) = Path(os.environ[STORE_ENV]).resolve().glob(f"*/{program}/{name}")
    return found


def set_file(name: str) -> Path:
    """One file of the Python set (`MANIFEST`, `python-stdlib.zip`)."""
    return python_set() / name


def _scratch_for(temp: str, platform: str) -> Path:
    """Where each sandbox run's own folders go. On macOS, outside the home folder, where the
    folder-size cache writes `.DS_Store` into folders it sizes, by its real path (wasiverse
    refuses a link in a folder the user can write) and keyed by the checkout, so two checkouts
    never share one. Elsewhere, under the build folder."""
    if platform != "darwin":
        return BUILD / "suites" / "runs"
    key = hashlib.sha256(str(REPO).encode()).hexdigest()[:12]
    return Path(os.path.realpath(temp)) / f"wasiverse-suites-{key}"


RUNS = _scratch_for(tempfile.gettempdir(), sys.platform)


def runs_dir() -> Path:
    """`RUNS`, made if needed, and used only when it is a real folder of this user's that no one
    else can enter: anything else is refused by name."""
    if RUNS.parent == BUILD / "suites":
        RUNS.mkdir(parents=True, exist_ok=True)
        return RUNS
    try:
        RUNS.mkdir(mode=0o700)
    except FileExistsError:
        pass
    st = os.lstat(RUNS)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise AssertionError(
            f"{RUNS}: the runs folder must be a real folder of this user's with no group or other"
            f" bits (mode {stat.filemode(st.st_mode)}); remove it, or set TMPDIR elsewhere"
        )
    return RUNS


# Files an operating system writes into any folder a person opens: never an input.
OS_LITTER = frozenset(
    {
        ".DS_Store",
        "Thumbs.db",
        "desktop.ini",
        "ehthumbs.db",
        "Icon\r",  # a folder's custom icon
        ".Spotlight-V100",  # the rest are a volume's root folders
        ".fseventsd",
        ".Trashes",
        ".TemporaryItems",
        ".DocumentRevisions-V100",
        ".apdisk",
    }
)


def is_litter(name: str) -> bool:
    """True for a name only an operating system leaves; AppleDouble `._x` files by their prefix."""
    return name in OS_LITTER or name.startswith("._")


def has_litter(rel: str) -> bool:
    """True when any part of a `/`-separated path is litter (a file inside a litter folder too)."""
    return any(is_litter(part) for part in rel.replace("\\", "/").split("/"))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_pin_list(path: Path = PIN_LIST) -> dict[str, str]:
    """`downloads/SHA256SUMS` as {file name: sha256}. Malformed lines raise ValueError."""
    pins: dict[str, str] = {}
    for n, line in enumerate(path.read_text().splitlines(), 1):
        m = re.fullmatch(r"([0-9a-f]{64})  (\S+)", line)
        if not m:
            raise ValueError(f"{path.name}:{n}: not '<64 hex>  <name>': {line!r}")
        if m[2] in pins:
            raise ValueError(f"{path.name}:{n}: {m[2]} is pinned twice")
        pins[m[2]] = m[1]
    return pins


@dataclass
class Manifest:
    """The Python set's MANIFEST: its Python version, the pinned files it was built from, and the
    recipe files (the carried patches among them) with their hashes."""

    python: str | None = None
    packages: dict[str, str] = field(default_factory=dict)
    pins: dict[str, str] = field(default_factory=dict)  # file -> sha256
    recipes: dict[str, str] = field(default_factory=dict)  # path -> sha256


def parse_manifest(text: str) -> Manifest:
    m = Manifest()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("x-"):
            continue
        word, *rest = line.split()
        if word == "python" and len(rest) == 1:
            m.python = rest[0]
        elif word == "package" and len(rest) == 2:
            m.packages[rest[0]] = rest[1]
        elif word == "pin" and len(rest) == 2:
            m.pins[rest[1]] = rest[0]
        elif word == "recipe" and len(rest) == 2:
            m.recipes[rest[1]] = rest[0]
    return m


def manifest() -> Manifest:
    """The Python set's own MANIFEST."""
    return parse_manifest(set_file("MANIFEST").read_text())
