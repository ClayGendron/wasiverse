"""A session names its program first, and any catalog program whose manifest entry says it has
sessions is driven the same way: one live instance, its `turn` export called once a turn.

Python, JavaScript, and Perl have sessions in the shipped catalog. The checks here drive any
program through a small one, `toy`, put into the catalog: a reactor written here in the
WebAssembly text format whose `turn` keeps the code of every turn and echoes it, so state across
turns is visible.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import re
import shutil
import tomllib
from pathlib import Path
from typing import Any

import pytest
import wasiverse
import wasmtime
from wasiverse import _artifacts
from wasiverse._process import process

from tests._fixtures import (
    REPO_ROOT,
    TEST_ARTIFACTS_DIR,
    _wasiverse_test_env,
    artifacts_ready,
    release_tag,
)

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

# The reactor of a program with sessions, shared with the Node and Rust checks; its comment says
# what each turn does.
TOY_REACTOR_WAT = (
    REPO_ROOT / "crates" / "wasiverse-node" / "test" / "fixtures" / "session_program.wat"
).read_text(encoding="utf-8")

# The same program's command module, which a run takes and a session never does.
TOY_COMMAND_WAT = """
(module
  (memory (export "memory") 1)
  (func (export "_start"))
)
"""


def _toy_entry(reactor_sha: str, command_sha: str, *, snapshots: bool = False) -> dict[str, Any]:
    return {
        "name": "toy",
        "aliases": ["toy-alias"],
        "tier": 3,
        "version": "1.0",
        "license": "MIT",
        "description": "a reactor written for these checks",
        "exec_model": "command",
        "tools": True,
        "sessions": True,
        "snapshots": snapshots,
        "files": [
            {"role": "plain", "local_path": "toy.wasm", "sha256": command_sha},
            {"role": "reactor", "local_path": "toy-reactor.wasm", "sha256": reactor_sha},
        ],
    }


def _with_program(monkeypatch: pytest.MonkeyPatch, entry: dict[str, Any]) -> None:
    """Answer catalog questions from the shipped catalog with `entry` added to it."""
    cat = _artifacts._catalog()
    programs = [*copy.deepcopy(cat.programs), entry]
    by_name = dict(cat.by_name)
    for name in [entry["name"], *entry["aliases"]]:
        by_name[name] = entry
    added = cat._replace(programs=programs, by_name=by_name)
    monkeypatch.setattr(_artifacts, "_catalog", lambda: added)


def _install_toy(
    monkeypatch: pytest.MonkeyPatch, folder: Path, *, snapshots: bool, beside_python: bool = False
) -> Path:
    """Make `folder` the store, with the toy's files where it keeps them, and put the toy's
    entry in the catalog. Beside Python, the store also holds the Python set the checks
    stage, linked."""
    tag = _artifacts._catalog().default_tag
    reactor = bytes(wasmtime.wat2wasm(TOY_REACTOR_WAT))
    command = bytes(wasmtime.wat2wasm(TOY_COMMAND_WAT))
    (folder / tag).mkdir(parents=True, exist_ok=True)
    (folder / tag / "toy-reactor.wasm").write_bytes(reactor)
    (folder / tag / "toy.wasm").write_bytes(command)
    if beside_python:
        kept = Path(release_tag("python"), "python")
        (folder / kept).mkdir(parents=True)
        for f in (TEST_ARTIFACTS_DIR / kept).iterdir():
            try:
                os.link(f, folder / kept / f.name)
            except OSError:
                shutil.copyfile(f, folder / kept / f.name)
    monkeypatch.setenv("WASIVERSE_STORE", str(folder))
    shas = (hashlib.sha256(reactor).hexdigest(), hashlib.sha256(command).hexdigest())
    _with_program(monkeypatch, _toy_entry(*shas, snapshots=snapshots))
    return folder / tag


@pytest.fixture
def toy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The `toy` program in the catalog, its files in a folder of their own."""
    return _install_toy(monkeypatch, tmp_path, snapshots=False)


@pytest.fixture
def toy_with_snapshots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The `toy` program, its catalog entry saying it has snapshots."""
    return _install_toy(monkeypatch, tmp_path, snapshots=True)


@pytest.fixture
def toy_without_snapshots_beside_python(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, artifacts_ready: Path
) -> Path:
    """The `toy` program without snapshots, and the staged Python set, both found."""
    return _install_toy(monkeypatch, tmp_path, snapshots=False, beside_python=True)


@pytest.fixture
def toy_beside_python(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, artifacts_ready: Path
) -> Path:
    """The `toy` program with snapshots, and the staged Python set, both found."""
    return _install_toy(monkeypatch, tmp_path, snapshots=True, beside_python=True)


def _open_count() -> tuple[int, int, int]:
    """Sessions open, modules compiled and modules loaded: a refusal moves none of them."""
    stats = wasiverse.stats()
    return stats["sessions_open"], stats["compiled"], stats["loaded_from_cache"]


def test_a_session_takes_the_program_first(artifacts_ready: Path) -> None:
    with wasiverse.open_session("python") as s:
        assert s.run("x = 40").exit_code == 0
        assert s.run("print(x + 2)").stdout == b"42\n"
    with wasiverse.open_session(program="python3") as s:
        assert s.run("print('alias')").stdout == b"alias\n"


def test_a_python_checkpoint_starts_forks_that_name_the_program_first(
    artifacts_ready: Path,
) -> None:
    with wasiverse.open_session("python") as base:
        base.run("import json\nseen = [1]")
        image = base.snapshot()
        base.run("seen.append('base')")
    with (
        wasiverse.open_session("python", snapshot=image) as a,
        wasiverse.open_session("python", snapshot=image) as b,
    ):
        a.run("seen.append('a')")
        assert b.run("print(json.dumps(seen))").stdout == b"[1]\n"
        assert a.run("print(json.dumps(seen))").stdout == b'[1, "a"]\n'
    out = wasiverse.run("python", ["-c", "print(seen)"], snapshot=image)
    assert (out.exit_code, out.stdout) == (0, b"[1]\n")


@pytest.mark.parametrize("program", [["-c", "pass"], b"python", None, 3, ""])
def test_a_session_program_that_is_not_a_name_is_refused_before_any_work(
    program: object,
) -> None:
    before = _open_count()
    with pytest.raises(TypeError) as error:
        wasiverse.open_session(program)  # type: ignore[arg-type]
    got = "an empty str" if program == "" else type(program).__name__
    assert str(error.value) == (
        f'open_session() takes the program name first, as in open_session("python"); got {got}'
    )
    assert _open_count() == before


def test_a_session_with_no_program_is_refused() -> None:
    with pytest.raises(TypeError, match="program"):
        wasiverse.open_session()  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="program"):
        wasiverse.open_session(root=True)  # type: ignore[call-arg]


def test_a_program_without_sessions_is_refused_by_name_before_anything_starts() -> None:
    before = _open_count()
    with pytest.raises(ValueError) as error:
        wasiverse.open_session("jq")
    assert str(error.value) == "'jq' has no sessions; programs with sessions: js, perl, python"
    with pytest.raises(ValueError) as alias_error:
        wasiverse.open_session("jaq")
    assert (
        str(alias_error.value) == "'jaq' has no sessions; programs with sessions: js, perl, python"
    )
    # The program is the first thing checked, so a bad value after it is not what is reported.
    # A value of the wrong kind is Python's to refuse, before the program is asked about.
    with pytest.raises(wasiverse.NotSupported) as first:
        wasiverse.open_session("sqlite3", max_memory_bytes=0)
    assert str(first.value) == (
        "'sqlite3' has no sessions; programs with sessions: js, perl, python"
    )
    with pytest.raises(ValueError) as unknown:
        wasiverse.open_session("nope")
    assert str(unknown.value).startswith("unknown program 'nope'; the catalog holds ")
    assert _open_count() == before


def test_the_programs_with_sessions_are_read_from_the_manifest(toy: Path) -> None:
    with pytest.raises(ValueError) as error:
        wasiverse.open_session("jq")
    assert str(error.value) == "'jq' has no sessions; programs with sessions: js, perl, python, toy"


def test_a_session_drives_another_program_through_its_turn(toy: Path) -> None:
    before = wasiverse.stats()["sessions_open"]
    s = wasiverse.open_session("toy")
    assert wasiverse.stats()["sessions_open"] == before + 1
    first = s.run("one;")
    assert (first.exit_code, first.stdout) == (0, b"one;")
    second = s.run("two;", stdin=b"<in>")
    assert (second.exit_code, second.stdout) == (0, b"<in>one;two;")
    failed = s.run("x")
    assert failed.exit_code == 3 and s.ended_reason is None
    third = asyncio.run(s.run_async("three;"))
    assert third.stdout == b"one;two;three;"
    last = s.run("q")
    assert last.exit_code == 7 and s.ended_reason == "quit"
    with pytest.raises(wasiverse.SessionEnded):
        s.run("four;")
    s.close()
    assert wasiverse.stats()["sessions_open"] == before


def test_another_programs_session_gets_its_own_argv_and_environment(toy: Path) -> None:
    with wasiverse.open_session("toy-alias", env={"K": "v"}) as s:
        assert s.run("a").stdout == b"toy-alias\0"
        assert s.run("e").stdout == b"K=v\0"


def test_a_session_ends_cleanly_through_the_programs_shutdown(toy: Path) -> None:
    s = wasiverse.open_session("toy")
    s.run("one;")
    s.close()
    assert (s.ended_reason, s.shutdown_outcome) == ("closed", "finished")


def test_a_session_has_no_lifetime_unless_one_is_given(toy: Path) -> None:
    with (
        wasiverse.open_session("toy", idle_timeout_s=None) as kept,
        wasiverse.open_session("toy", idle_timeout_s=None, lifetime_s=0.001) as bounded,
    ):
        # Only the session given a lifetime ends, on its own and with no call.
        assert process().wait_session_ended(bounded, 60.0) == "lifetime"
        assert kept.ended_reason is None
        assert kept.run("k;").exit_code == 0
        with pytest.raises(wasiverse.SessionEnded):
            bounded.run("k;")


def test_a_program_without_its_session_file_is_refused(toy: Path) -> None:
    (toy / "toy-reactor.wasm").unlink()
    before = _open_count()
    with pytest.raises(wasiverse.NotDownloaded) as error:
        wasiverse.open_session("toy")
    assert re.search(r"missing file '[^']*[/\\]toy-reactor\.wasm': ", str(error.value))
    assert str(error.value).endswith("run 'wasiverse download toy' to fetch it again")
    assert _open_count() == before


def test_a_session_file_that_does_not_match_its_pin_is_refused(toy: Path) -> None:
    (toy / "toy-reactor.wasm").write_bytes(bytes(wasmtime.wat2wasm(TOY_COMMAND_WAT)))
    named = r"SHA-256 mismatch for '[^']*[/\\]toy-reactor\.wasm': expected "
    with pytest.raises(wasiverse.NotDownloaded, match=named):
        wasiverse.open_session("toy")


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"import_path": ["/lib"]}, "import_path= is for the Python program alone, not 'toy'"),
        ({"results": True}, "results= is for the Python program alone, not 'toy'"),
        (
            {"local_imports": True},
            "local_imports= is for the Python program alone: "
            "other programs reach the files beside them by their own rules",
        ),
    ],
)
def test_what_only_python_has_is_refused_for_another_program(
    toy: Path, options: dict[str, Any], message: str
) -> None:
    before = _open_count()
    with pytest.raises(ValueError) as error:
        wasiverse.open_session("toy", grants=[wasiverse.Grant(str(toy), "/lib")], **options)
    assert str(error.value) == message
    assert _open_count() == before


def _python_image() -> wasiverse.Snapshot:
    """A real snapshot, of Python: the front door reads a snapshot it is given, so a call that
    starts another program from one is refused there."""
    return wasiverse.make_snapshot("python", "x = 1")


def test_a_snapshot_is_refused_for_another_program(
    toy_without_snapshots_beside_python: Path,
) -> None:
    image = _python_image()
    before = _open_count()
    with pytest.raises(ValueError) as snap_error:
        wasiverse.open_session("toy", snapshot=image)
    assert str(snap_error.value) == (
        "'toy' has no snapshots, so a session of it cannot start from one; "
        "programs with snapshots: js, perl, python"
    )
    assert _open_count() == before


def test_a_run_of_another_program_refuses_a_snapshot_before_anything_starts(
    toy_without_snapshots_beside_python: Path,
) -> None:
    image = _python_image()
    before = wasiverse.stats()
    with pytest.raises(ValueError) as error:
        wasiverse.run("toy", [], snapshot=image)
    assert str(error.value) == (
        "'toy' has no snapshots, so a run of it cannot start from one; "
        "programs with snapshots: js, perl, python"
    )
    after = wasiverse.stats()
    assert (after["loaded_from_cache"], after["snapshot_starts"]) == (
        before["loaded_from_cache"],
        before["snapshot_starts"],
    )


@pytest.mark.parametrize("name", ["js", "node", "perl"])
def test_a_js_or_perl_run_from_a_snapshot_is_refused_before_any_work(
    toy_with_snapshots: Path, name: str
) -> None:
    image = wasiverse.make_snapshot("toy", "one;")
    before = wasiverse.stats()
    with pytest.raises(ValueError) as error:
        wasiverse.run(name, ["-e", "1"], snapshot=image)
    assert str(error.value) == (
        f"a run of '{name}' cannot start from a snapshot; open a session from it instead"
    )
    assert wasiverse.stats() == before


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"import_path": ["/lib"]}, "import_path= is for the Python program alone, not 'toy'"),
        ({"results": True}, "results= is for the Python program alone, not 'toy'"),
    ],
)
def test_a_run_refuses_what_only_python_has_for_another_program(
    toy: Path, options: dict[str, Any], message: str
) -> None:
    before = wasiverse.stats()
    with pytest.raises(ValueError) as error:
        wasiverse.run("toy", [], grants=[wasiverse.Grant(str(toy), "/lib")], **options)
    assert str(error.value) == message
    assert wasiverse.stats()["loaded_from_cache"] == before["loaded_from_cache"]


def test_a_program_with_snapshots_forks_from_its_checkpoint(
    toy_with_snapshots: Path, tmp_path: Path
) -> None:
    with wasiverse.open_session("toy") as base:
        base.run("one;")
        image = base.snapshot()
        base.run("base;")
    assert (image.origin.program, image.origin.made_from) == ("toy", "session")
    with (
        wasiverse.open_session("toy", snapshot=image) as a,
        wasiverse.open_session("toy", snapshot=image) as b,
    ):
        assert a.run("two;").stdout == b"one;two;"
        assert b.run("three;").stdout == b"one;three;"
    saved = tmp_path / "toy.wpsnap"
    image.save(saved)
    loaded = wasiverse.Snapshot.load(saved)
    loaded.check()
    assert loaded.origin == image.origin
    with wasiverse.open_session("toy-alias", snapshot=loaded) as c:
        assert c.run("four;").stdout == b"one;four;"
    out = wasiverse.run("toy", [], snapshot=loaded)
    assert (out.exit_code, out.stdout) == (0, b"one;")


def test_a_snapshots_origin_names_its_size_and_its_sandbox_paths(
    toy_with_snapshots: Path, tmp_path: Path
) -> None:
    with wasiverse.open_session("toy") as s:
        s.run("one;")
        image = s.snapshot()
    origin = image.origin
    assert origin.memory_bytes > 0 and origin.memory_bytes % 65536 == 0
    assert all(p.startswith("/") for p in origin.sandbox_paths)
    for old in ("image_bytes", "guest_paths"):
        assert not hasattr(origin, old), old
    saved = tmp_path / "toy.wpsnap"
    image.save(saved)
    _, header, _ = saved.read_bytes().split(b"\n", 2)
    written = json.loads(header)["origin"]
    assert written["memory_bytes"] == origin.memory_bytes
    assert written["sandbox_paths"] == list(origin.sandbox_paths)
    assert wasiverse.Snapshot.load(saved).origin == origin


def test_a_save_into_a_folder_a_live_session_may_write_is_refused_by_the_reason_alone(
    toy_with_snapshots: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    with wasiverse.open_session("toy") as s:
        s.run("one;")
        image = s.snapshot()
    # Beside the store, which a writable grant may not cover.
    writable = tmp_path_factory.mktemp("out")
    grant = wasiverse.Grant(str(writable), "/out", writable=True)
    with wasiverse.open_session("toy", grants=[grant]), pytest.raises(ValueError) as refused:
        image.save(writable / "toy.wpsnap")
    assert type(refused.value) is ValueError
    assert str(refused.value) == (f"snapshot folder '{writable}' overlaps a writable grant in use")


def test_one_programs_image_is_refused_by_name_for_another(toy_beside_python: Path) -> None:
    with wasiverse.open_session("toy") as toy_session:
        toy_session.run("one;")
        toy_image = toy_session.snapshot()
    with wasiverse.open_session("python") as py_session:
        py_session.run("x = 1")
        python_image = py_session.snapshot()
    assert python_image.origin.program == "python"
    made_by_toy = "this snapshot was made by 'toy', so 'python' cannot start from it"
    made_by_python = "this snapshot was made by 'python', so 'toy' cannot start from it"
    with pytest.raises(wasiverse.SnapshotMismatch, match=made_by_toy):
        wasiverse.open_session("python", snapshot=toy_image)
    with pytest.raises(wasiverse.SnapshotMismatch, match=made_by_toy):
        wasiverse.run("python", ["-c", "pass"], snapshot=toy_image)
    with pytest.raises(wasiverse.SnapshotMismatch, match=made_by_python):
        wasiverse.open_session("toy", snapshot=python_image)
    with pytest.raises(wasiverse.SnapshotMismatch, match=made_by_python):
        wasiverse.run("toy", [], snapshot=python_image)


def test_a_python_image_whose_header_names_no_program_is_refused(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    with wasiverse.open_session("python") as s:
        s.run("x = 41")
        image = s.snapshot()
    saved = tmp_path / "old.wpsnap"
    image.save(saved)
    magic, header, rest = saved.read_bytes().split(b"\n", 2)
    fields = json.loads(header)
    del fields["origin"]["program"]
    saved.write_bytes(magic + b"\n" + json.dumps(fields).encode() + b"\n" + rest)
    with pytest.raises(wasiverse.SnapshotMismatch) as refused:
        wasiverse.Snapshot.load(saved)
    assert str(refused.value).startswith("corrupt snapshot header JSON: missing field `program`")


def test_a_checkpoint_is_refused_for_a_program_without_snapshots(toy: Path) -> None:
    with wasiverse.open_session("toy") as s:
        s.run("one;")
        with pytest.raises(ValueError) as error:
            s.snapshot()
        assert str(error.value) == (
            "'toy' has no snapshots, so its session cannot be snapshotted; "
            "programs with snapshots: js, perl, python"
        )
        assert s.run("two;").stdout == b"one;two;"


def test_every_program_with_sessions_names_the_file_a_session_opens() -> None:
    manifest = tomllib.loads((REPO_ROOT / "manifests" / "artifacts.toml").read_text("utf-8"))
    with_sessions = [p for p in manifest["programs"] if p.get("sessions")]
    assert with_sessions
    for p in with_sessions:
        roles = {f["role"] for f in p.get("files", [])}
        if p["name"] == "python":
            assert {"snapshot", "plain", "stdlib"} <= roles
        else:
            assert "reactor" in roles, p["name"]
    # A snapshot is a session's checkpoint, its header names the program and its files, so any
    # program that says it has snapshots has sessions too.
    for p in manifest["programs"]:
        if p.get("snapshots"):
            assert p.get("sessions"), p["name"]
