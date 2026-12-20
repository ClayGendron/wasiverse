"""The public catalog, `installed` as a default run sees it, and every name's manual."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import wasiverse
from wasiverse import _artifacts, _native
from wasiverse._process import process

from tests import manual_examples
from tests._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

REPO_ROOT = Path(__file__).resolve().parents[1]

# What a default run of each program needs, written out here rather than read from the code
# under test, so the check compares the lookup against an independent list.
NEEDED: dict[str, tuple[str, ...]] = {
    "python": ("MANIFEST", "SHA256SUMS", "python-stdlib.zip", "python-snapshot.wasm"),
    "js": ("js.wasm",),
    "perl": ("perl-reactor.wasm", "perl-lib.zip"),
    "jq": ("jq.wasm",),
    "awk": ("awk.wasm",),
    "utils": ("wasiverse-utils.wasm",),
    "sqlite3": ("sqlite3.wasm",),
    "rg": ("rg.wasm",),
    "sed": ("sed.wasm",),
}

_AUDIT: dict[str, Any] = {"on": False, "open": 0, "connect": 0}


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if not _AUDIT["on"]:
        return
    if event == "open":
        _AUDIT["open"] += 1
    elif event == "socket.connect":
        _AUDIT["connect"] += 1


sys.addaudithook(_audit)


def _manifest() -> dict[str, Any]:
    return tomllib.loads((REPO_ROOT / "manifests" / "artifacts.toml").read_text(encoding="utf-8"))


def _cli() -> Path:
    """Build the command line (a no-op when it is fresh) and return its path."""
    subprocess.run(
        ["cargo", "build", "-q", "-p", "wasiverse"],
        cwd=REPO_ROOT,
        check=True,
        env={**os.environ, "CARGO_BUILD_JOBS": "2"},
    )
    name = "wasiverse.exe" if sys.platform == "win32" else "wasiverse"
    return REPO_ROOT / "target" / "debug" / name


@pytest.fixture
def fresh_catalog() -> Iterator[None]:
    process().reset_catalog()
    yield
    process().reset_catalog()


@pytest.fixture
def stub_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the store at an empty folder, the only place a run looks; return it."""
    process().load_native()
    env_root = tmp_path / "env"
    env_root.mkdir()
    monkeypatch.setenv("WASIVERSE_STORE", str(env_root))
    return env_root


def _place(root: Path, names: tuple[str, ...]) -> None:
    """Write each named file where the store keeps it: under the release, at its catalog path."""
    manifest = _manifest()
    where = {
        Path(str(f["local_path"])).name: str(f["local_path"])
        for p in manifest["programs"]
        for f in p["files"]
    }
    for name in names:
        path = root / str(manifest["release_tag"]) / where[name]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"not the pinned bytes of " + name.encode())


def _clear(root: Path) -> None:
    shutil.rmtree(root)
    root.mkdir()


def _installed() -> dict[str, bool]:
    return {p.name: p.downloaded for p in wasiverse.catalog()}


def _run_gets_past_lookup(name: str) -> bool:
    """True unless `run` raises `NotDownloaded` saying the program is not downloaded."""
    argv = ["-c", "pass"] if name == "python" else []
    try:
        wasiverse.run(name, argv)
    except wasiverse.NotDownloaded as exc:
        return "is not downloaded" not in str(exc)
    return True


def test_catalog_returns_the_manifest_programs_in_the_command_line_order(
    stub_roots: Path, fresh_catalog: None
) -> None:
    progs = wasiverse.catalog()
    assert len(progs) == 9 and all(isinstance(p, wasiverse.Program) for p in progs)
    out = subprocess.run(
        [str(_cli()), "catalog", "--json"], capture_output=True, check=True, cwd=REPO_ROOT
    )
    assert [p.name for p in progs] == [p["name"] for p in json.loads(out.stdout)["programs"]]
    by_name = {p["name"]: p for p in _manifest()["programs"]}
    flags = {
        "sessions": "sessions",
        "snapshots": "snapshots",
        "tools": "tools",
    }
    for p in progs:
        want = by_name[p.name]
        assert p.aliases == tuple(want["aliases"])
        for field in ("version", "license", "description"):
            assert getattr(p, field) == want[field], (p.name, field)
        for field, key in flags.items():
            assert getattr(p, field) is bool(want.get(key, False)), (p.name, field)
        assert p.packages is (p.name == "python")
        assert p.downloaded is False
    assert hash(progs[0]) == hash(progs[0])


def test_installed_reads_presence_only(
    monkeypatch: pytest.MonkeyPatch, stub_roots: Path, fresh_catalog: None
) -> None:
    before = wasiverse.stats()
    root = stub_roots
    cases: list[tuple[str, tuple[str, ...], set[str]]] = [
        ("empty", (), set()),
        ("utilities guest", ("wasiverse-utils.wasm",), {"utils"}),
        ("python MANIFEST only", ("MANIFEST",), set()),
        ("full python set", NEEDED["python"], {"python"}),
        ("perl without its library", ("perl.wasm", "perl-reactor.wasm"), set()),
    ]
    _AUDIT.update(open=0, connect=0)
    for label, files, want in cases:
        _clear(root)
        _place(root, files)
        _AUDIT["on"] = True
        try:
            got = {name for name, ok in _installed().items() if ok}
        finally:
            _AUDIT["on"] = False
        assert got == want, label
    assert (_AUDIT["open"], _AUDIT["connect"]) == (0, 0)
    after = wasiverse.stats()
    for count in ("compiled", "loaded_from_cache"):
        assert after[count] == before[count], count


def test_installed_is_true_exactly_when_a_default_run_finds_its_files(
    stub_roots: Path, fresh_catalog: None
) -> None:
    root = stub_roots
    cases: list[tuple[str, dict[str, tuple[str, ...]]]] = [
        ("empty", {}),
        ("every needed file, wrong bytes", NEEDED),
        ("python MANIFEST only", {"python": ("MANIFEST",)}),
        ("perl without its library", {"perl": ("perl-reactor.wasm",)}),
        ("perl library without its guest", {"perl": ("perl-lib.zip",)}),
    ]
    for label, placed in cases:
        _clear(root)
        for names in placed.values():
            _place(root, names)
        installed = _installed()
        assert set(installed) == set(NEEDED)
        for name in NEEDED:
            assert installed[name] is _run_gets_past_lookup(name), (label, name)
            if label == "every needed file, wrong bytes":
                assert installed[name] is True
                with pytest.raises(wasiverse.NotDownloaded):
                    wasiverse.run(name, ["-c", "pass"] if name == "python" else [])


class _NativeSpy:
    """Stands in for the native module and records each native call with its arguments."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    def __getattr__(self, attr: str) -> Any:
        target = getattr(self._real, attr)
        if not callable(target):
            return target

        def recorded(*args: Any, **kwargs: Any) -> Any:
            self.calls.append((attr, args))
            return target(*args, **kwargs)

        return recorded


def test_the_catalog_is_parsed_once_across_runs_catalog_and_manual_calls(
    monkeypatch: pytest.MonkeyPatch, stub_roots: Path, fresh_catalog: None
) -> None:
    parses = {"n": 0}

    def counting_loads(text: str) -> dict[str, Any]:
        parses["n"] += 1
        return tomllib.loads(text)

    monkeypatch.setattr(_artifacts, "tomllib", types.SimpleNamespace(loads=counting_loads))
    spy = _NativeSpy(process().load_native())
    monkeypatch.setattr(process(), "_native_mod", spy)
    names = sorted(n for m in manual_examples.manual_map().values() for n in m)
    for i in range(100):
        wasiverse.manual(names[i % len(names)])
        with pytest.raises(wasiverse.NotDownloaded):
            wasiverse.run("python" if i % 2 else "rev", ["-c", "pass"] if i % 2 else [])
        wasiverse.catalog()
    assert parses["n"] == 1

    # A parse inside the native module is invisible to the Python spy. The front door parses its
    # catalog once, when it is made, and the process keeps it, so a manual lookup must reach
    # the native side through that front door alone: no native function of the module is called,
    # and no front door is made, however many manuals are read.
    file_of = {n: f for f, ns in manual_examples.names_by_file().items() for n in ns}
    spy.calls.clear()
    for name in names:
        wanted = (manual_examples.MANUALS_DIR / file_of[name]).read_bytes().decode("utf-8")
        assert wasiverse.manual(name) == wanted, name
    assert spy.calls == [], "manual() made a front door or called the module directly"
    assert not hasattr(_native, "native_manual")
    assert not hasattr(_native, "native_manual_text")


def test_the_packaged_manifest_crate_carries_every_manual_and_fixture() -> None:
    crate = manual_examples.MANUALS_DIR.parent
    listed = subprocess.run(
        ["cargo", "package", "-p", "wasiverse-catalog", "--list", "--allow-dirty", "--offline"],
        cwd=crate,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    on_disk = {
        p.relative_to(crate).as_posix()
        for p in manual_examples.MANUALS_DIR.rglob("*")
        if p.is_file()
    }
    assert len(on_disk) >= 27 + 2
    assert on_disk - set(listed) == set()


def test_manual_answers_every_name_and_refuses_an_unknown_one(stub_roots: Path) -> None:
    names = sorted(n for m in manual_examples.manual_map().values() for n in m)
    assert len(names) == 31
    for name in names:
        text = wasiverse.manual(name)
        assert text.startswith("NAME\n"), name
    assert wasiverse.manual("jaq") == wasiverse.manual("jq")
    every = sorted({n for p in wasiverse.catalog() for n in (p.name, *p.aliases)})
    assert set(names) <= set(every)
    _AUDIT.update(on=True, open=0, connect=0)
    try:
        with pytest.raises(wasiverse.UnknownProgram) as info:
            wasiverse.manual("nosuch")
    finally:
        _AUDIT["on"] = False
    assert _AUDIT["open"] == 0
    assert str(info.value) == f"unknown name 'nosuch'; known names: {', '.join(every)}"


def test_manual_is_the_front_doors_answer(stub_roots: Path) -> None:
    """The manual of a name, and the refusal of a name the catalog lacks, are the front door's,
    whichever way a caller asks."""
    from wasiverse import _run

    door = _run.front_door(None)
    assert door.manual("jaq") == wasiverse.manual("jaq") == wasiverse.manual("jq")
    with pytest.raises(_native.NativeUnknownProgram) as native:
        door.manual("nosuch")
    with pytest.raises(wasiverse.UnknownProgram) as bound:
        wasiverse.Wasiverse(store=str(stub_roots), cache_dir=False).manual("nosuch")
    assert str(native.value) == str(bound.value)
    assert str(bound.value).startswith("unknown name 'nosuch'; known names: ")


def test_every_manual_has_the_shape_and_its_pinned_digest() -> None:
    by_file = manual_examples.names_by_file()
    assert len(by_file) == 27
    on_disk = {p.name for p in manual_examples.MANUALS_DIR.glob("*.txt")}
    assert on_disk == set(by_file)
    copies = (manual_examples.MANIFEST_PATH, manual_examples.CRATE_MANIFEST_PATH)
    for path in copies:
        assert manual_examples.manual_digests(path).keys() == by_file.keys()
    errors: list[str] = []
    total = 0
    for file, names in sorted(by_file.items()):
        raw = (manual_examples.MANUALS_DIR / file).read_bytes()
        text = raw.decode("utf-8")
        errors.extend(manual_examples.shape_errors(file, text, names))
        total += len(manual_examples.parse_examples(file, text))
        for path in copies:
            assert manual_examples.manual_digests(path)[file] == hashlib.sha256(raw).hexdigest()
        assert wasiverse.manual(sorted(names)[0]) == text
    assert errors == []
    assert total >= 57


def test_every_page_a_manual_names_is_a_page_of_the_site() -> None:
    """A manual sends its reader to the site by the page's path under docs/; each such page
    exists, so a page that moves or another product's page is caught."""
    named = {
        (path.name, page)
        for path in sorted(manual_examples.MANUALS_DIR.glob("*.txt"))
        for page in re.findall(r"\bdocs/[\w./-]*\w", path.read_text(encoding="utf-8"))
    }
    assert named, "no manual names a page: the check would look for nothing"
    missing = sorted(f"{file}: {page}" for file, page in named if not (REPO_ROOT / page).is_file())
    assert missing == []


def test_python_manual_examples_run_against_the_built_set(artifacts_ready: Path) -> None:
    files = manual_examples.files_for(["python"])
    ran, failures = manual_examples.run_manuals(files, None)
    print(f"ran {ran} examples from {len(files)} manuals (python)")
    assert failures == []
    assert ran >= 2


def test_command_line_manual_prints_the_same_bytes_and_refuses_unknown_names() -> None:
    cli = _cli()
    done = subprocess.run([str(cli), "manual", "jq"], capture_output=True, check=True)
    assert done.stdout == wasiverse.manual("jq").encode("utf-8")
    bad = subprocess.run([str(cli), "manual", "nosuch"], capture_output=True)
    assert bad.returncode == 2 and bad.stdout == b""
    names = sorted(n for m in manual_examples.manual_map().values() for n in m)
    listed = bad.stderr.decode().split("known names: ")[1].strip().split(", ")
    assert listed == names


@pytest.mark.parametrize("catalog", ["built in", "standing in"])
def test_a_store_of_the_callers_own_is_the_only_place_a_run_looks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, catalog: str
) -> None:
    """A `Wasiverse` given a store reads that store and nothing else. In a checkout whose
    build folder and staged store hold jq, an empty store of the caller's has no jq: a run of
    it raises NotDownloaded and the catalog says it is not installed, whether the catalog is
    the built-in one or one that stands in for it, as the checks' pinned catalog does."""
    from tests._fixtures import TEST_ARTIFACTS_DIR, require_built_guest

    require_built_guest("jq", ("jq.wasm",))
    assert any(TEST_ARTIFACTS_DIR.glob("*/jq/jq.wasm"))
    if catalog == "standing in":
        cat = _artifacts._catalog()
        stand_in = cat._replace(programs=[dict(p) for p in cat.programs])
        monkeypatch.setattr(_artifacts, "_catalog", lambda: stand_in)
        assert _artifacts.catalog_override() is not None
    empty = tmp_path / "empty-store"
    empty.mkdir()
    wv = wasiverse.Wasiverse(store=str(empty))
    with pytest.raises(wasiverse.NotDownloaded):
        wv.run("jq", ["-n", "1"])
    assert {p.name: p.downloaded for p in wv.catalog()}["jq"] is False
