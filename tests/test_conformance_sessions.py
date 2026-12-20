"""The session conformance runner's own logic: which catalog it uses, the skip that becomes a
failure where every case is required, a pending mark that cannot outlive its cause, and a summary
that never reports a pass over nothing."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from tests_wasiverse._fixtures import REPO_ROOT


def _sessions() -> ModuleType:
    path = REPO_ROOT / "conformance" / "sessions.py"
    spec = importlib.util.spec_from_file_location("conformance_sessions", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CASE = {
    "id": "demo",
    "program": "js",
    "steps": [
        {"open": "", "expect": {"opened": True}},
        {"turn": "1", "expect": {"status": 0, "stdout": "1\n", "stderr": ""}},
    ],
}
GOOD = [{"opened": True}, {"status": 0, "stdout": "1\n", "stderr": ""}]
BAD = [{"opened": True}, {"status": 1, "stdout": "", "stderr": "no\n"}]


def test_every_case_names_a_program_and_each_step_one_action_and_its_result() -> None:
    module = _sessions()
    cases = module.load_suite()
    assert len({c["id"] for c in cases}) == len(cases)
    actions = {"open", "turn", "snapshot", "close"}
    for case in cases:
        for step in case["steps"]:
            assert len(actions & set(step)) == 1, (case["id"], step)
            assert "expect" in step, (case["id"], step)
        assert set(case.get("pending") or {}) <= set(module.SURFACES), case["id"]


def test_no_step_expects_a_clock_reading_or_fuel() -> None:
    text = json.dumps(_sessions().load_suite())
    for word in ("fuel", "Math.random", "rand()", "Date.now", "time()"):
        assert word not in text, word


def test_a_matching_case_passes_and_a_different_one_fails_naming_the_step() -> None:
    module = _sessions()
    assert module.judge(CASE, "rust", GOOD) == "pass"
    with pytest.raises(AssertionError, match=r"case demo through rust, step 1"):
        module.judge(CASE, "rust", BAD)
    with pytest.raises(AssertionError, match="1 steps, not 2"):
        module.judge(CASE, "rust", GOOD[:1])


def test_a_pending_surface_goes_on_until_it_passes_and_then_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = _sessions()
    case = {**CASE, "pending": {"rust": "waits on the front door"}}
    assert module.judge(case, "rust", BAD) == "pending"
    assert "pending demo through rust: waits on the front door" in capsys.readouterr().out
    with pytest.raises(AssertionError, match="drop its pending mark"):
        module.judge(case, "rust", GOOD)
    assert module.judge(case, "python", GOOD) == "pass"


def test_a_skip_is_said_by_name_and_fails_where_every_case_is_required(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _sessions()
    monkeypatch.delenv(module.REQUIRE, raising=False)
    assert module.skip("python", module.NO_OPEN_SESSION) == "python"
    assert "skip python: the Python library has no open_session yet" in capsys.readouterr().out
    monkeypatch.setenv(module.REQUIRE, "1")
    with pytest.raises(AssertionError, match="python cannot run: the Python library has no"):
        module.skip("python", module.NO_OPEN_SESSION)


def test_a_program_this_tree_did_not_build_is_required_only_where_every_one_is_built(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _sessions()
    monkeypatch.setenv(module.REQUIRE, "1")
    monkeypatch.delenv(module.REQUIRE_BUILT, raising=False)
    # only Python is built in CI, so another program's cases are skipped there by name
    assert module.skip("js-case", "not built", unbuilt="js") == "js-case"
    assert "skip js-case: not built" in capsys.readouterr().out
    with pytest.raises(AssertionError, match="python-case cannot run: not built"):
        module.skip("python-case", "not built", unbuilt="python")
    monkeypatch.setenv(module.REQUIRE_BUILT, "1")
    with pytest.raises(AssertionError, match="js-case cannot run: not built"):
        module.skip("js-case", "not built", unbuilt="js")


def test_node_and_bun_run_the_node_packages_driver_or_say_what_is_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _sessions()
    assert module.NODE_DRIVER.is_file()
    assert set(module.DRIVERS) == set(module.SURFACES)
    monkeypatch.setattr(module, "ADDON", tmp_path / "wasiverse.node")
    for surface in ("node", "bun"):
        assert module.surface_driver(surface) == (
            f"{surface} or the addon (wasiverse.node) is absent"
        )
    (tmp_path / "wasiverse.node").write_bytes(b"")
    monkeypatch.setattr(module.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setenv("WASIVERSE_BUN", "/opt/bun")
    assert module.runtime("bun") == "/opt/bun"
    for surface in ("node", "bun"):
        assert module.surface_driver(surface) is None


def test_a_program_unlike_its_pins_runs_only_with_the_catalog_pinned_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _sessions()
    monkeypatch.setattr(module, "missing_files", lambda program: [])
    assert module.why_not_run("js", set(), pinned=False) is None
    reason = module.why_not_run("js", {"js"}, pinned=False)
    assert reason is not None and "WASIVERSE_BUILT_PROGRAMS=1" in reason
    assert module.why_not_run("js", {"js"}, pinned=True) is None
    monkeypatch.setattr(module, "missing_files", lambda program: ["build/guests/js.wasm"])
    assert (
        module.why_not_run("js", set(), pinned=True)
        == "this tree has not built build/guests/js.wasm"
    )


def test_the_programs_unlike_their_pins_are_named_by_folder(tmp_path: Path) -> None:
    import hashlib

    (tmp_path / "demo.wasm").write_bytes(b"built here")
    pinned = hashlib.sha256(b"built here").hexdigest()
    table = (
        '[[programs]]\nname = "demo"\n\n[[programs.files]]\nrole = "plain"\n'
        'local_path = "demo/demo.wasm"\nasset_name = "demo.wasm"\nsha256 = "{sha}"\n'
        "size_bytes = 10\n"
    )
    module = _sessions()
    assert module.differing_programs(table.format(sha=pinned), tmp_path) == set()
    assert module.differing_programs(table.format(sha="0" * 64), tmp_path) == {"demo"}


def test_the_summary_never_reports_a_pass_over_nothing() -> None:
    module = _sessions()
    line = module.summary([], [], ["python", "node", "bun"], pinned=False)
    assert line.startswith("SESSIONS SKIPPED") and "PASS" not in line
    line = module.summary(["a/rust"], ["b/rust"], ["node"], pinned=True)
    assert line.startswith("SESSIONS PASS: 1 case runs, against the catalog pinned")
    assert "1 pending (b/rust)" in line and "1 skipped (node)" in line


def test_a_python_set_unlike_its_pins_skips_its_cases_on_the_python_surface_alone() -> None:
    module = _sessions()
    case = {"id": "p", "program": "python", "steps": []}
    assert module.case_on_surface(case, "python", {"python"}, pinned=True) is not None
    assert module.case_on_surface(case, "rust", {"python"}, pinned=True) is None
    assert module.case_on_surface(case, "python", set(), pinned=True) is None
    assert module.case_on_surface({**case, "program": "js"}, "python", {"python"}, True) is None
