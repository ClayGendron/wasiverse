"""Where `WASIVERSE_STRICT_SKIPS` is 1, a skip for something missing fails, and a skip for what the
host cannot do, or for what the job says it lacks, still skips."""

from __future__ import annotations

import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests_wasiverse import _skips
from tests_wasiverse._fixtures import REPO_ROOT, SWITCHES, absent

GIVES = "WASIVERSE_REQUIRE_JAVASCRIPT"
CHECKS = """\
import pytest

from tests_wasiverse._fixtures import absent


def test_a_file_not_built():
    pytest.skip("build/guests/js.wasm is not built")


def test_a_host_without_fifos():
    pytest.skip("this host has no FIFO to make")


@pytest.mark.skipif(True, reason="no named pipes on this system")
def test_a_host_without_named_pipes():
    pass


def test_a_guest_the_job_may_lack():
    absent("the js guest is not built", "WASIVERSE_REQUIRE_JAVASCRIPT")


def test_a_pending_example():
    pytest.xfail("pending")
"""
SKIPPED_MODULE = """\
import pytest

pytest.skip("the perl guest is not built", allow_module_level=True)
"""


def outcomes(tmp_path: Path, **env: str) -> dict[str, str]:
    """Each check's outcome in a run of the planted checks with the strict plugin loaded."""
    folder = tmp_path / ("-".join(f"{k}={v}" for k, v in env.items()).lower() or "plain")
    folder.mkdir()
    (folder / "test_checks.py").write_text(CHECKS, encoding="utf-8")
    (folder / "test_skipped_module.py").write_text(SKIPPED_MODULE, encoding="utf-8")
    report = folder / "report.xml"
    clean = {k: v for k, v in os.environ.items() if k not in (_skips.STRICT, *SWITCHES)}
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
        + ["-p", "tests_wasiverse._skips", "--continue-on-collection-errors"]
        + [f"--junitxml={report}", str(folder)],
        cwd=folder,
        env={**clean, "PYTHONPATH": str(REPO_ROOT), **env},
        capture_output=True,
        check=False,
    )
    found = {}
    for case in ET.parse(report).iter("testcase"):
        kinds = [child.tag for child in case if child.tag in ("failure", "error", "skipped")]
        name = case.get("name") or case.get("classname", "")
        found[name] = kinds[0] if kinds else "passed"
        if kinds == ["skipped"] and case[0].get("type") == "pytest.xfail":
            found[name] = "xfailed"
    return found


def test_without_the_switch_every_skip_skips(tmp_path: Path) -> None:
    assert outcomes(tmp_path) == {
        "test_a_file_not_built": "skipped",
        "test_a_host_without_fifos": "skipped",
        "test_a_host_without_named_pipes": "skipped",
        "test_a_guest_the_job_may_lack": "skipped",
        "test_a_pending_example": "xfailed",
        "test_skipped_module": "skipped",
    }


def test_the_strict_run_fails_a_missing_file_and_keeps_a_hosts_skip(tmp_path: Path) -> None:
    assert outcomes(tmp_path, WASIVERSE_STRICT_SKIPS="1") == {
        "test_a_file_not_built": "failure",
        "test_a_host_without_fifos": "skipped",
        "test_a_host_without_named_pipes": "skipped",
        "test_a_guest_the_job_may_lack": "failure",
        "test_a_pending_example": "xfailed",
        "test_skipped_module": "error",
    }


def test_the_strict_run_keeps_a_skip_for_what_the_job_says_it_lacks(tmp_path: Path) -> None:
    lacking = outcomes(tmp_path, WASIVERSE_STRICT_SKIPS="1", WASIVERSE_REQUIRE_JAVASCRIPT="0")
    assert lacking["test_a_guest_the_job_may_lack"] == "skipped"
    assert lacking["test_a_file_not_built"] == "failure"
    given = outcomes(tmp_path, WASIVERSE_STRICT_SKIPS="1", WASIVERSE_REQUIRE_JAVASCRIPT="1")
    assert given["test_a_guest_the_job_may_lack"] == "failure"


def test_the_strict_run_says_what_to_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(GIVES, raising=False)
    with pytest.raises(pytest.skip.Exception) as skipped:
        absent("the js guest is not built", GIVES)
    assert _skips.refusal(skipped.value, "the js guest is not built") == (
        "skipped: the js guest is not built; WASIVERSE_STRICT_SKIPS is 1 and no switch says this "
        f"job lacks it: set {GIVES} to 1 where the job gives it, or to 0 where it does not"
    )


def test_a_missing_runtime_or_addon_fails_where_the_job_has_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from tests_wasiverse import _fixtures

    monkeypatch.setattr(_fixtures, "javascript_runtime", lambda name: None)
    monkeypatch.setenv(GIVES, "1")
    with pytest.raises(pytest.fail.Exception, match="^node is not on PATH$"):
        _fixtures.require_javascript("node")
    monkeypatch.setattr(_fixtures, "javascript_runtime", lambda name: f"/bin/{name}")
    monkeypatch.setattr(_fixtures, "NODE_ADDON", tmp_path / "wasiverse.node")
    with pytest.raises(pytest.fail.Exception, match="the addon is not built"):
        _fixtures.require_javascript("bun")
    assert _fixtures.require_javascript("npm", addon=False) == "/bin/npm"
    monkeypatch.setenv(GIVES, "0")
    with pytest.raises(_fixtures.Absent, match="the addon is not built"):
        _fixtures.require_javascript("node")


def test_a_switch_the_strict_jobs_do_not_set_is_refused() -> None:
    with pytest.raises(ValueError, match="WASIVERSE_REQUIRE_NOTHING is not in SWITCHES"):
        absent("nothing is here", "WASIVERSE_REQUIRE_NOTHING")


def test_every_run_of_the_suite_loads_the_strict_plugin() -> None:
    from tests_wasiverse import conftest

    assert conftest.pytest_runtest_makereport is _skips.pytest_runtest_makereport
    assert conftest.pytest_make_collect_report is _skips.pytest_make_collect_report


def test_the_strict_run_names_a_skip_by_its_own_message(tmp_path: Path) -> None:
    (tmp_path / "test_checks.py").write_text(CHECKS, encoding="utf-8")
    clean = {k: v for k, v in os.environ.items() if k not in (_skips.STRICT, *SWITCHES)}
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
        + ["-p", "tests_wasiverse._skips", "-k", "guest_the_job_may_lack", str(tmp_path)],
        cwd=tmp_path,
        env={**clean, "PYTHONPATH": str(REPO_ROOT), _skips.STRICT: "1"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert "skipped: the js guest is not built; WASIVERSE_STRICT_SKIPS is 1" in done.stdout
