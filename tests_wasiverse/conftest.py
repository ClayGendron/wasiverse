"""Loaded by every run of wasiverse's tests: the strict run's hooks, which fail a skip that is
not a host's where `WASIVERSE_STRICT_SKIPS` is 1."""

from tests_wasiverse._skips import pytest_make_collect_report, pytest_runtest_makereport

__all__ = ["pytest_make_collect_report", "pytest_runtest_makereport"]
