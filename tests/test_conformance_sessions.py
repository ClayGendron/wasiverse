"""The session conformance runner never reports a pass it did not earn: a different result fails,
a skip fails where the case is required, and a summary of nothing does not read as a pass."""

from __future__ import annotations

import importlib.util
from types import ModuleType

import pytest

from tests._fixtures import REPO_ROOT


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


def test_a_matching_case_passes_and_a_different_one_fails_naming_the_step() -> None:
    module = _sessions()
    assert module.judge(CASE, "rust", GOOD) == "pass"
    with pytest.raises(AssertionError, match=r"case demo through rust, step 1"):
        module.judge(CASE, "rust", BAD)
    with pytest.raises(AssertionError, match="1 steps, not 2"):
        module.judge(CASE, "rust", GOOD[:1])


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


def test_the_summary_never_reports_a_pass_over_nothing() -> None:
    module = _sessions()
    line = module.summary([], [], ["python", "node", "bun"], pinned=False)
    assert line.startswith("SESSIONS SKIPPED") and "PASS" not in line
    line = module.summary(["a/rust"], ["b/rust"], ["node"], pinned=True)
    assert line.startswith("SESSIONS PASS: 1 case runs, against the catalog pinned")
    assert "1 pending (b/rust)" in line and "1 skipped (node)" in line
