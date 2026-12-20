"""A Python set says what its start step takes from the host, and a host refuses what it lacks.

The set's MANIFEST carries one line, `x-host-features <words>`, written by the build from the
start step's own tuple of words. A run asked for `local_imports=True` reads it and refuses, before
any module is loaded and before any file is read, a set built before the start step could take
the switch: an older start step skips the host's flag and runs the program without the rule.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import os
import shutil
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import Mount, NotDownloaded

from tests._fixtures import (
    REPO_ROOT,
    _wasiverse_test_env,
    artifacts_ready,
    python_from_this_tree,
    require_staged_python_set,
)
from tests._stored_modules import SyncProvider

__all__ = ["_wasiverse_test_env", "artifacts_ready", "python_from_this_tree"]

BOOTSTRAP = REPO_ROOT / "recipes" / "reactor_bootstrap.py"
LARGE = ("python-snapshot.wasm", "python.wasm", "python-stdlib.zip")
FILES = {"/work/data.txt": b"abc\n"}


def _bootstrap_words(source: str) -> tuple[str, ...]:
    """The start step's tuple of host features, read from its source without running it."""
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and [getattr(t, "id", None) for t in node.targets] == [
            "HOST_FEATURES"
        ]:
            return tuple(ast.literal_eval(node.value))
    raise AssertionError("the start step names no HOST_FEATURES tuple")


def _manifest_words(manifest: Path) -> tuple[str, ...] | None:
    lines = [
        line.split()[1:]
        for line in manifest.read_text(encoding="utf-8").splitlines()
        if line.split()[:1] == ["x-host-features"]
    ]
    assert len(lines) <= 1, lines
    return tuple(lines[0]) if lines else None


def _link_or_copy(src: Path, dst: Path) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)


@pytest.fixture(scope="module")
def set_without_local_imports(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A store whose Python set is a copy of the staged one with a MANIFEST that no longer names
    `local-imports`, its SHA256SUMS made again, so the lookup accepts it. The set sits where the
    store keeps it, under the release; the large files are hard links where the disk allows."""
    staged = require_staged_python_set()
    store = tmp_path_factory.mktemp("set-without-local-imports")
    release = tomllib.loads((REPO_ROOT / "manifests" / "artifacts.toml").read_text())["release_tag"]
    doctored = store / release / "python"
    doctored.mkdir(parents=True)
    for name in LARGE:
        _link_or_copy(staged / name, doctored / name)
    lines = []
    for line in (staged / "MANIFEST").read_text(encoding="utf-8").splitlines(keepends=True):
        if line.split()[:1] == ["x-host-features"]:
            kept = [w for w in line.split()[1:] if w != "local-imports"]
            line = " ".join(["x-host-features", *kept]) + "\n"
        lines.append(line)
    manifest = "".join(lines).encode()
    (doctored / "MANIFEST").write_bytes(manifest)
    sums = []
    for line in (staged / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, name = line.split()
        if name == "MANIFEST":
            digest = hashlib.sha256(manifest).hexdigest()
        if name in (*LARGE, "MANIFEST"):
            sums.append(f"{digest}  {name}\n")
    (doctored / "SHA256SUMS").write_text("".join(sums), encoding="utf-8")
    assert "local-imports" not in (_manifest_words(doctored / "MANIFEST") or ())
    return store


@pytest.fixture
def store_without_local_imports(
    set_without_local_imports: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """The store above, in force, with a catalog of the test's own that pins its MANIFEST and
    SHA256SUMS as they now are. A run checks every file it reads against its pin, so the set
    passes that check as a set built without `local-imports` would, and only what it names is
    left to refuse."""
    import copy

    from wasiverse import _artifacts

    release = tomllib.loads((REPO_ROOT / "manifests" / "artifacts.toml").read_text())["release_tag"]
    folder = set_without_local_imports / release / "python"
    cat = _artifacts._catalog()
    programs = copy.deepcopy(cat.programs)
    by_name: dict[str, dict[str, object]] = {}
    for entry in programs:
        if entry["name"] == "python":
            for item in entry["files"]:
                if item["role"] in ("manifest", "checksums"):
                    held = (folder / Path(str(item["local_path"])).name).read_bytes()
                    item["sha256"] = hashlib.sha256(held).hexdigest()
                    item["size_bytes"] = len(held)
        for name in [entry["name"], *entry.get("aliases", [])]:
            by_name[str(name)] = entry
    pinned = cat._replace(by_name=by_name, programs=programs)
    monkeypatch.setattr(_artifacts, "_catalog", lambda: pinned)
    monkeypatch.setenv("WASIVERSE_STORE", str(set_without_local_imports))
    return set_without_local_imports


@pytest.fixture
def loads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record each module the process loads for a run, and let the load go on. A run through
    the front door has loaded its module once it has started, and a session once it is open; a
    refusal starts nothing."""
    from wasiverse import _run

    real_start = _run.start
    seen: list[str] = []

    def started(call: Any) -> Any:
        run = real_start(call)
        seen.append("front door start")
        return run

    real_open = _run.open_session

    def opened(*args: Any) -> Any:
        session = real_open(*args)
        seen.append("front door session")
        return session

    monkeypatch.setattr(_run, "start", started)
    monkeypatch.setattr(_run, "open_session", opened)
    return seen


def _entries(provider: SyncProvider) -> dict[str, Callable[..., Any]]:
    mounts = [Mount(provider, "/")]
    code = "print(open('/work/data.txt').read().strip())"

    def session(**kw: Any) -> Any:
        with wasiverse.open_session("python", mounts=mounts, **kw) as s:
            return s.run(code)

    return {
        "run": lambda **kw: wasiverse.run("python", ["-c", code], mounts=mounts, **kw),
        "run_async": lambda **kw: asyncio.run(
            wasiverse.run_async("python", ["-c", code], mounts=mounts, **kw)
        ),
        "Session": session,
    }


ENTRIES = ["run", "run_async", "Session"]


@pytest.mark.parametrize("entry", ENTRIES)
def test_local_imports_on_a_set_that_does_not_name_it_is_refused_before_any_work(
    entry: str,
    store_without_local_imports: Path,
    loads: list[str],
) -> None:
    provider = SyncProvider(FILES)
    before = wasiverse.stats()
    with pytest.raises(NotDownloaded, match=r"MANIFEST does not name local-imports"):
        _entries(provider)[entry](local_imports=True)
    after = wasiverse.stats()
    assert loads == []
    assert provider.calls == []
    assert (after["compiled"], after["loaded_from_cache"]) == (
        before["compiled"],
        before["loaded_from_cache"],
    )


@pytest.mark.parametrize("entry", ENTRIES)
def test_the_same_set_runs_with_the_switch_off(
    entry: str,
    store_without_local_imports: Path,
    loads: list[str],
) -> None:
    provider = SyncProvider(FILES)
    done = _entries(provider)[entry]()
    assert (done.exit_code, done.stdout) == (0, b"abc\n"), done.stderr
    assert len(loads) == 1, loads
    assert provider.calls != []


def test_the_staged_set_names_the_words_of_this_trees_start_step(
    python_from_this_tree: Path,
) -> None:
    words = _bootstrap_words(BOOTSTRAP.read_text(encoding="utf-8"))
    assert "local-imports" in words
    assert _manifest_words(python_from_this_tree / "MANIFEST") == words
