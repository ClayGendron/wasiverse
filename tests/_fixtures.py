"""Shared pytest fixtures for wasiverse's own tests."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NoReturn

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TEST_CACHE_DIR = REPO_ROOT / "build" / "wasiverse-test-cache"
TEST_ARTIFACTS_DIR = REPO_ROOT / "build" / "artifacts"
# The documentation site's pages. Every check that reads a page finds it here.
DOCS_DIR = REPO_ROOT / "docs"


@pytest.fixture(autouse=True)
def _wasiverse_test_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Point tests at the pre-warmed local cache and restore the clock after each test."""
    TEST_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(TEST_CACHE_DIR, 0o700)
    except OSError:
        pass
    monkeypatch.setenv("WASIVERSE_CACHE", str(TEST_CACHE_DIR))
    monkeypatch.setenv("WASIVERSE_STORE", str(TEST_ARTIFACTS_DIR))
    stage_store(TEST_ARTIFACTS_DIR)

    from wasiverse._process import process

    saved_clock = process().clock
    try:
        yield
    finally:
        process().clock = saved_clock


def release_tag(program: str) -> str:
    """The release the catalog names for `program`, which is the folder a store keeps its files in.
    A release job puts its own catalog in place of the tree's, so a check reads it, not a tag."""
    import tomllib

    catalog = tomllib.loads((REPO_ROOT / "manifests" / "artifacts.toml").read_text("utf-8"))
    for entry in catalog["programs"]:
        if entry["name"] == program:
            return str(entry.get("release_tag") or catalog["release_tag"])
    raise KeyError(program)


# Where a staged file of each program is found: Python's set under build/artifacts by its name
# there, and every other guest under build/guests by the last part of its store path.
_STAGED_PYTHON_NAMES = {"python-MANIFEST": "MANIFEST", "python-SHA256SUMS": "SHA256SUMS"}


def stage_store(store: Path, guests: Path | None = None) -> None:
    """Put each staged program's files where the store keeps them, `<store>/<tag>/<path>`, so a run
    finds them by name as it finds a download. A file is linked where the file system allows it,
    since a copy of Python's set costs hundreds of megabytes, and copied otherwise. A link already
    in place is left alone and a stale one replaced; a program not built here stays absent. It is
    safe to call from several processes at once."""
    import tomllib

    catalog = tomllib.loads((REPO_ROOT / "manifests" / "artifacts.toml").read_text("utf-8"))
    if not store.is_dir():
        return
    for program in catalog["programs"]:
        tag = str(program.get("release_tag") or catalog["release_tag"])
        for item in program["files"]:
            if item["role"] == "cwasm":
                continue
            local = Path(str(item["local_path"]))
            if program["name"] == "python":
                asset = str(item["asset_name"])
                source = store / _STAGED_PYTHON_NAMES.get(asset, asset)
            else:
                source = (guests or GUESTS_DIR) / local.name
            target = store / tag / local
            if not source.is_file():
                continue
            if target.exists() and os.path.samefile(source, target):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            # Test workers stage the same store at the same moment. Each makes the file under a
            # name of its own and renames it into place, so no worker finds a file half made
            # or taken away, and the last rename leaves the same file as the first.
            mine = target.with_name(f".{target.name}.{os.getpid()}.staging")
            # A worker that was killed may have left this name behind under the same number.
            mine.unlink(missing_ok=True)
            try:
                try:
                    os.link(source, mine)
                except OSError:
                    import shutil

                    shutil.copyfile(source, mine)
                try:
                    os.replace(mine, target)
                except OSError:
                    # Windows refuses to replace a file another worker has open. That worker
                    # put it there a moment ago, so it is kept when it holds the same bytes.
                    import filecmp

                    if not (target.is_file() and filecmp.cmp(source, target, shallow=False)):
                        raise
            finally:
                mine.unlink(missing_ok=True)


# Set to "1" where the staged Python set is built from this tree and is always there, as in the
# pull-request workflow: there a missing set, or one from other start recipes, is a broken
# pipeline, and the skip for either is a failure.
REQUIRE_TREE_SET = "WASIVERSE_REQUIRE_TREE_PYTHON_SET"


class Absent(pytest.skip.Exception):  # type: ignore[misc,valid-type]
    """A skip for something this run was not given: a program's files, a built addon, or a tool a
    job installs. Its switches each say whether a job gives that thing: 1 that it does, 0 that it
    does not. The strict run lets this skip by only where every one of them is 0."""

    switches: tuple[str, ...] = ()


# Every switch a skip for something absent names. Each job that runs the whole suite under the
# strict switch sets each of them, to 1 or to 0, so a new one cannot pass there unseen.
SWITCHES = (
    REQUIRE_TREE_SET,
    "WASIVERSE_REQUIRE_BUILT_GUESTS",
    "WASIVERSE_REQUIRE_JAVASCRIPT",
    "WASIVERSE_REQUIRE_TYPESCRIPT",
    "WASIVERSE_REQUIRE_RELEASE_LINT",
    "WASIVERSE_REQUIRE_POWERSHELL",
)


def absent(reason: str, *switches: str) -> NoReturn:
    """Skip, naming what is missing; where one of `switches` is 1, the job has it, so fail."""
    if not switches:
        raise ValueError("absent needs the switch a job sets to say whether it has this")
    unknown = [switch for switch in switches if switch not in SWITCHES]
    if unknown:
        raise ValueError(f"{', '.join(unknown)} is not in SWITCHES, which the strict jobs set")
    if any(os.environ.get(switch) == "1" for switch in switches):
        pytest.fail(reason, pytrace=False)
    skip = Absent(reason)
    skip.switches = switches
    raise skip


def _skip_or_fail(reason: str) -> None:
    absent(reason, REQUIRE_TREE_SET)


def require_staged_python_set(folder: Path = TEST_ARTIFACTS_DIR) -> Path:
    """Return `folder` when a Python set is staged there; else skip, or fail where the
    environment requires the tree's own set."""
    snapshot = folder / "python-snapshot.wasm"
    if not snapshot.is_file():
        shown = snapshot.relative_to(REPO_ROOT) if snapshot.is_relative_to(REPO_ROOT) else snapshot
        _skip_or_fail(f"{shown.as_posix()} not present")
    return folder


# What the one process run before the workers does. The first run of Python compiles it, and a
# run that makes every NaN the same compiles it a second way.
WARM_UP = """
import wasiverse
wasiverse.run("python", ["-c", "pass"])
wasiverse.run("python", ["-c", "pass"], determinism=wasiverse.Determinism(canonicalize_nans=True))
"""


def warm_test_cache() -> None:
    """Compile the Python program into the tests' cache, in one process, where this tree has the
    set staged and the library installed. Workers that start on an empty cache each compile the
    program at once, which takes them minutes, and a check's child process started in that time
    compiles it again and runs past its limit. A cache that already holds the program costs a
    second. Whatever goes wrong here is left for the tests to report."""
    import importlib.util
    import subprocess
    import sys

    if importlib.util.find_spec("wasiverse") is None:
        return
    needed = ("python-snapshot.wasm", "python-stdlib.zip")
    if not all((TEST_ARTIFACTS_DIR / name).is_file() for name in needed):
        return
    TEST_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(TEST_CACHE_DIR, 0o700)
    except OSError:
        pass
    stage_store(TEST_ARTIFACTS_DIR)
    env = dict(os.environ)
    env["WASIVERSE_CACHE"] = str(TEST_CACHE_DIR)
    env["WASIVERSE_STORE"] = str(TEST_ARTIFACTS_DIR)
    try:
        subprocess.run(
            [sys.executable, "-c", WARM_UP],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=900,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


@pytest.fixture
def artifacts_ready() -> Path:
    return require_staged_python_set()


# The two recipe files whose bytes decide how the Python guest starts a run: its argument
# handling and its entry points. A staged set records the SHA-256 of each in its MANIFEST.
PYTHON_START_RECIPES = ("recipes/reactor_bootstrap.py", "recipes/reactor_main.c")


def python_set_predates_tree(manifest: Path, tree: Path = REPO_ROOT) -> str | None:
    """Say why the Python set beside `manifest` was not built from this tree's start recipes, or
    return `None` when its MANIFEST records the same SHA-256 for both as the files here."""
    import hashlib

    recorded: dict[str, str] = {}
    if manifest.is_file():
        for line in manifest.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 3 and parts[0] == "recipe" and parts[2] in PYTHON_START_RECIPES:
                recorded[parts[2]] = parts[1]
    for rel in PYTHON_START_RECIPES:
        here = hashlib.sha256((tree / rel).read_bytes()).hexdigest()
        if recorded.get(rel) != here:
            return (
                f"the staged Python set was built from another {rel} than this tree's; "
                "a Python set built from this tree, staged in its place, runs this test"
            )
    return None


def require_python_from_this_tree(manifest: Path = TEST_ARTIFACTS_DIR / "MANIFEST") -> None:
    """Skip, with the reason, unless the staged Python set was built from this tree's start
    recipes: a check of how the guest starts means nothing on a set built from other ones. Where
    the environment requires the tree's own set, the same reason fails the test instead."""
    reason = python_set_predates_tree(manifest)
    if reason is not None:
        _skip_or_fail(reason)


@pytest.fixture
def python_from_this_tree(artifacts_ready: Path) -> Path:
    """The staged Python set, when it was built from this tree's start recipes; else a skip."""
    require_python_from_this_tree(artifacts_ready / "MANIFEST")
    return artifacts_ready


# The guests other than Python, as this tree builds them.
GUESTS_DIR = REPO_ROOT / "build" / "guests"

# Set to "1" in the release's guest job, which has just built every guest under build/guests: there
# a guest that is absent is a broken build, and the skip for it is a failure. The catalog then
# takes the digests of the files that job built, because the release writes its manifest from those
# same files and the tree's pins may name another machine's build of them.
REQUIRE_BUILT_GUESTS = "WASIVERSE_REQUIRE_BUILT_GUESTS"


def built_guests_required() -> bool:
    return os.environ.get(REQUIRE_BUILT_GUESTS) == "1"


def require_built_guest(guest: str, names: tuple[str, ...], folder: Path = GUESTS_DIR) -> None:
    """Skip, naming `guest`, unless every file of `names` is under `folder`; where the environment
    says the guests were just built, the same reason fails the test instead."""
    missing = [n for n in names if not (folder / n).is_file()]
    if not missing:
        return
    absent(
        f"the {guest} guest is not built: {', '.join(missing)} absent under build/guests/",
        REQUIRE_BUILT_GUESTS,
    )


# The Node addon as a release or CI job builds it, for Node and Bun to load.
NODE_ADDON = REPO_ROOT / "crates" / "wasiverse-node" / "wasiverse.node"

# Set to "1" where the job has built the addon and has Node, npm, and Bun: there a check that
# would skip for want of one fails instead.
REQUIRE_JAVASCRIPT = "WASIVERSE_REQUIRE_JAVASCRIPT"


def javascript_runtime(name: str) -> str | None:
    """Where `name` is, for `node`, `npm`, or `bun`: Bun at `WASIVERSE_BUN` when it is set."""
    import shutil

    if name == "bun":
        return os.environ.get("WASIVERSE_BUN") or shutil.which("bun")
    return shutil.which(name)


def require_javascript(name: str, addon: bool = True) -> str:
    """The path of `name` (`node`, `npm`, or `bun`), with the addon built unless `addon` is false;
    else skip, naming what is absent, or fail where the job has them."""
    found = javascript_runtime(name)
    if found is None:
        absent(f"{name} is not on PATH", REQUIRE_JAVASCRIPT)
    if addon and not NODE_ADDON.is_file():
        absent(
            "the addon is not built: crates/wasiverse-node/wasiverse.node is absent",
            REQUIRE_JAVASCRIPT,
        )
    return found


def find_built_guests(monkeypatch: pytest.MonkeyPatch, folder: Path = GUESTS_DIR) -> None:
    """Where the guests were just built, make the catalog's digests those of the files in
    `folder`. The store the checks stage (`stage_store`) holds the same files."""
    from wasiverse import _artifacts

    if built_guests_required():
        pinned = _catalog_of(folder, _artifacts._catalog())
        monkeypatch.setattr(_artifacts, "_catalog", lambda: pinned)


def _catalog_of(folder: Path, cat: Any) -> Any:
    """`cat` with each guest file found by name in `folder` pinned to that file's SHA-256."""
    import copy
    import hashlib

    programs = copy.deepcopy(cat.programs)
    by_name: dict[str, dict[str, object]] = {}
    for entry in programs:
        if entry["name"] != "python":
            for item in entry.get("files", []):
                found = folder / Path(str(item.get("local_path", ""))).name
                if found.is_file():
                    item["sha256"] = hashlib.sha256(found.read_bytes()).hexdigest()
        for name in [entry["name"], *entry.get("aliases", [])]:
            by_name[str(name)] = entry
    return cat._replace(by_name=by_name, programs=programs)
