"""The conformance suite's catalog-program cases never report a pass over nothing. Where CI
requires them, a Python set not staged or an absent surface fails the run, naming it. A program
this tree has not built is skipped by name, and fails instead where `WASIVERSE_REQUIRE_BUILT_GUESTS`
says every guest was just built, as in the release's job that runs them on the guests it built."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

from tests_wasiverse._fixtures import REPO_ROOT, REQUIRE_BUILT_GUESTS

ALL = ["python", "node", "bun", "command", "rust"]


def _programs() -> ModuleType:
    path = REPO_ROOT / "conformance" / "programs.py"
    spec = importlib.util.spec_from_file_location("conformance_programs", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _one_missing_program(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The module with one program, whose file is missing; nothing is built and no surface runs."""
    module = _programs()
    monkeypatch.delenv(module.REQUIRE, raising=False)
    monkeypatch.setattr(module, "expected", lambda: {})
    monkeypatch.setattr(module, "built_command", lambda: Path("wasiverse"))
    monkeypatch.setattr(module, "_surfaces", lambda command, store: {})
    monkeypatch.setattr(module, "programs", lambda: [{"name": "demo"}])
    monkeypatch.setattr(module, "missing_files", lambda name: [f"build/guests/{name}.wasm"])
    monkeypatch.setattr(module, "catalog_for_built", lambda work: None)
    return module


def test_no_program_run_reads_skipped_and_names_why() -> None:
    line = _programs().summary([], ["python", "jq"], ALL)
    assert line.startswith("PROGRAMS SKIPPED"), line
    assert "PASS" not in line
    assert "python" in line and "jq" in line


def test_some_run_and_some_skipped_says_how_many_of_each() -> None:
    line = _programs().summary(["python"], ["jq", "sed"], ALL)
    assert line.startswith("PROGRAMS PASS: 1 programs (python)"), line
    assert "2 skipped (jq, sed)" in line
    whole = _programs().summary(["python", "jq"], [], ALL)
    assert "skipped" not in whole


def test_where_required_python_not_staged_or_a_surface_absent_fails_naming_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    mod = _programs()
    monkeypatch.delenv(mod.REQUIRE, raising=False)
    assert mod.required_missing(["python"], ALL[:1]) is None
    monkeypatch.setenv(mod.REQUIRE, "1")
    why = mod.required_missing(["python", "jq"], ALL)
    assert why is not None and "Python" in why
    why = mod.required_missing(["jq"], ["python", "command", "rust"])
    assert why is not None and "node, bun" in why
    assert mod.required_missing(["jq"], ALL) is None


def test_a_program_not_built_is_skipped_by_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(REQUIRE_BUILT_GUESTS, raising=False)
    assert _one_missing_program(monkeypatch).run_program_cases() == 0
    assert "skip demo: this tree has not built build/guests/demo.wasm" in capsys.readouterr().out


def test_where_the_guests_were_just_built_a_missing_one_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(REQUIRE_BUILT_GUESTS, "1")
    module = _one_missing_program(monkeypatch)
    with pytest.raises(AssertionError, match="program demo: build/guests/demo.wasm is missing"):
        module.run_program_cases()


CATALOG = """release_tag = "v1"

[[programs]]
name = "demo"
release_tag = "v1"

[[programs.files]]
role = "plain"
local_path = "demo/demo.wasm"
asset_name = "demo.wasm.zst"
sha256 = "{raw}"
size_bytes = {raw_size}
compressed_sha256 = "{packed}"
compressed_size_bytes = {packed_size}

[[programs.files]]
role = "cwasm"
local_path = "demo/demo-linux-x86_64.cwasm"
asset_name = "demo-linux-x86_64.cwasm.zst"
sha256 = "{zero}"
size_bytes = 1

[[programs]]
name = "other"
sha256 = "not a file's pin"
"""


def _built(folder: Path) -> dict[str, object]:
    """A built program under `folder`, and the pins of its bytes."""
    import hashlib

    folder.mkdir()
    (folder / "demo.wasm").write_bytes(b"raw bytes")
    (folder / "demo.wasm.zst").write_bytes(b"packed")
    return {
        "raw": hashlib.sha256(b"raw bytes").hexdigest(),
        "raw_size": 9,
        "packed": hashlib.sha256(b"packed").hexdigest(),
        "packed_size": 6,
        "zero": "0" * 64,
    }


def test_a_catalog_whose_pins_are_the_built_bytes_is_left_as_it_is(tmp_path: Path) -> None:
    text = CATALOG.format(**_built(tmp_path / "guests"))
    assert _programs().repinned(text, tmp_path / "guests") == (text, [])


def test_a_program_built_here_differently_is_pinned_to_its_bytes(tmp_path: Path) -> None:
    pins = _built(tmp_path / "guests")
    other = {**pins, "raw": "a" * 64, "raw_size": 1, "packed": "b" * 64, "packed_size": 2}
    text, changed = _programs().repinned(CATALOG.format(**other), tmp_path / "guests")
    assert text == CATALOG.format(**pins)
    assert changed == ["demo/demo.wasm"]


def _with_built_programs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, differ: bool
) -> ModuleType:
    module = _programs()
    pins = _built(tmp_path / "guests")
    if differ:
        pins = {**pins, "raw": "a" * 64}
    catalog = tmp_path / "artifacts.toml"
    catalog.write_text(CATALOG.format(**pins), encoding="utf-8")
    monkeypatch.setattr(module, "MANIFEST", catalog)
    monkeypatch.setattr(module, "GUESTS_DIR", tmp_path / "guests")
    monkeypatch.delenv(module.REQUIRE, raising=False)
    monkeypatch.setenv(module.BUILT, "1")
    (tmp_path / "work").mkdir()
    return module


def test_the_release_where_bytes_equal_pins_keeps_the_built_in_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _with_built_programs(monkeypatch, tmp_path, differ=False)
    assert module.catalog_for_built(tmp_path / "work") is None
    monkeypatch.setenv(module.REQUIRE, "1")
    assert module.catalog_for_built(tmp_path / "work") is None


def test_only_the_built_programs_switch_pins_the_catalog_to_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _with_built_programs(monkeypatch, tmp_path, differ=True)
    written = module.catalog_for_built(tmp_path / "work")
    assert written is not None and written.parent == tmp_path / "work"
    assert written.read_text(encoding="utf-8") == CATALOG.format(**_pins_of(tmp_path))
    monkeypatch.delenv(module.BUILT)
    assert module.catalog_for_built(tmp_path / "work") is None


def _pins_of(tmp_path: Path) -> dict[str, object]:
    import hashlib

    raw = (tmp_path / "guests" / "demo.wasm").read_bytes()
    packed = (tmp_path / "guests" / "demo.wasm.zst").read_bytes()
    return {
        "raw": hashlib.sha256(raw).hexdigest(),
        "raw_size": len(raw),
        "packed": hashlib.sha256(packed).hexdigest(),
        "packed_size": len(packed),
        "zero": "0" * 64,
    }


def test_where_every_surface_is_required_built_bytes_unlike_the_pins_fail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _with_built_programs(monkeypatch, tmp_path, differ=True)
    monkeypatch.setenv(module.REQUIRE, "1")
    with pytest.raises(AssertionError, match="differ from the catalog's pins: demo/demo.wasm"):
        module.catalog_for_built(tmp_path / "work")


def test_each_surface_is_given_the_pinned_catalog_through_its_own_option(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _programs()
    catalog = tmp_path / "catalog.toml"
    example = module.Example("jq.txt", 1, ("jq", "-n", "1"), b"", 0, b"1\n", None)
    surfaces = {
        "python": lambda ex: [sys.executable, "-c", "print(1)", "fixtures", *ex.argv],
        "node": lambda ex: ["node", "driver.mjs", *ex.argv],
        "command": lambda ex: ["wasiverse", "run", "--no-download", "--store", "s", *ex.argv],
        "rust": lambda ex: ["run_program", "--grant", "a:b", *ex.argv],
    }
    pinned = module.pinned_surfaces(surfaces, catalog)
    assert list(pinned) == ["python", "command", "rust"]
    assert "skip node: its driver takes no catalog of the caller's" in capsys.readouterr().out
    command = pinned["command"](example)
    assert command[:4] == ["wasiverse", "run", "--catalog", str(catalog)]
    assert pinned["rust"](example)[:3] == ["run_program", "--manifest", str(catalog)]
    python = pinned["python"](example)
    assert "_artifacts._catalog = " in python[2] and python[2].endswith("print(1)")
    assert python[3:] == ["fixtures", "jq", "-n", "1"]
    stage = module.stage_argv(Path("wasiverse"), tmp_path / "store", "jq", catalog)
    assert stage[:4] == ["wasiverse", "download", "--catalog", str(catalog)]


def test_a_staged_python_set_unlike_its_pins_is_pinned_to_its_files(tmp_path: Path) -> None:
    import hashlib

    staged = tmp_path / "set"
    staged.mkdir()
    (staged / "MANIFEST").write_bytes(b"a set built elsewhere")
    table = (
        '[[programs]]\nname = "python"\n\n[[programs.files]]\nrole = "manifest"\n'
        'local_path = "python/MANIFEST"\nasset_name = "python-MANIFEST"\n'
        'sha256 = "{sha}"\nsize_bytes = {size}\n'
    )
    old = table.format(sha="0" * 64, size=1)
    new = table.format(sha=hashlib.sha256(b"a set built elsewhere").hexdigest(), size=21)
    module = _programs()
    assert module.repinned(old, tmp_path / "guests", staged) == (new, ["python/MANIFEST"])
    assert module.repinned(old, tmp_path / "guests") == (old, [])
