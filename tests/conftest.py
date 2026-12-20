"""Loaded by every run of wasiverse's tests: the strict run's hooks, which fail a skip that is
not a host's where `WASIVERSE_STRICT_SKIPS` is 1, and the one compile of Python that a run with
workers makes before they start."""

import pytest

from tests._fixtures import warm_test_cache
from tests._skips import pytest_make_collect_report, pytest_runtest_makereport

__all__ = ["pytest_make_collect_report", "pytest_runtest_makereport", "pytest_sessionstart"]


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session: pytest.Session) -> None:
    """Where the run has workers, the process that leads them fills the tests' cache first, so
    no worker and no check's child process meets an empty one."""
    config = session.config
    if hasattr(config, "workerinput") or not config.getoption("numprocesses", None):
        return
    warm_test_cache()
