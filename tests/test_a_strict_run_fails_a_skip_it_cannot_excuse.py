"""Where `WASIVERSE_STRICT_SKIPS` is 1, a skip for something missing fails, and a skip for what the
host cannot do, or for what the job says it lacks, still skips."""

from __future__ import annotations

import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from tests import _skips
from tests._fixtures import REPO_ROOT, SWITCHES

CHECKS = """\
import pytest

from tests._fixtures import absent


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
        + ["-p", "tests._skips", "--continue-on-collection-errors"]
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


def test_every_run_of_the_suite_loads_the_strict_plugin() -> None:
    from tests import conftest

    assert conftest.pytest_runtest_makereport is _skips.pytest_runtest_makereport
    assert conftest.pytest_make_collect_report is _skips.pytest_make_collect_report
