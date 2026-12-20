"""The strict run: where `WASIVERSE_STRICT_SKIPS` is 1, a skip fails unless this host cannot run
its check, or the job has said it lacks what the check needs.

A job that runs the whole suite as a gate sets the switch. There a skip passes in two cases.

- Its reason is on `HOST_REASONS`. That is another system than the check is for; a system call,
  file kind, or tool of the host's own system that this host does not have; or a check too slow
  for the main binding run, which the release's built-guests job runs under `WASIVERSE_SLOW=1`.
- It was raised by `_fixtures.absent`, and the job sets every one of its switches to 0. So the
  job says it builds or installs none of what the check needs.

Any other skip fails. A program's file or a built thing that goes missing cannot turn a check
into a quiet skip. An expected failure is not a skip and passes as it is.
"""

from __future__ import annotations

import os
import re
from collections.abc import Generator
from typing import Any

import pytest

from tests._fixtures import Absent

STRICT = "WASIVERSE_STRICT_SKIPS"

# The reasons a check may skip where the host cannot run it. Each is matched whole.
HOST_REASONS = tuple(
    re.compile(pattern)
    for pattern in (
        # Another system than the one the check is for.
        r"Windows has no owner-only folder mode",
        r"the npm install checks stage a Linux platform package",
        r".+ reads /proc and runs sh, which this check needs Linux for",
        r"needs a Linux system's own shell to read",
        r"install\.sh is for POSIX shells",
        r"install\.sh has no archive for this machine: .*",
        r"this host has a musl loader, which install\.sh reads before ldd",
        r"no glibc libc\.so\.6 on this system",
        r"the (stand-in command|check) is a POSIX shell script",
        r"the program builds run in bash",
        r"these steps run on Linux and macOS runners' bash here",
        r"a grant's answers are the host's: POSIX's here",
        r"a folder's mode bits bind on POSIX only",
        r"makes a symbolic link",
        r"needs a mode that binds",
        r"a link needs a privilege on Windows",
        r"the stand-in (command is a script|node and npm are scripts) with a #! line",
        r"platform \S+ skipped for inline cwasm test",
        # A system call or file kind this host does not have.
        r"os\.fork not available on this platform",
        r"os\.fork is not available on this system",
        r"this system has no fork",
        r"needs fork",
        r"no named pipes on this system",
        r"this host has no FIFO to make",
        r"this host has no descriptor limit to (lower|raise)",
        r"this host stops a copy of a system program",
        # A tool of the host's own system.
        r"needs bash, as the action's steps do",
        r"bash is not on (PATH|the path)",
        r"(bash|dash) is absent",
        r"sha256sum is not on PATH",
        r"git is not installed",
        # A check too slow for the main binding run; the release's built-guests job runs it under
        # WASIVERSE_SLOW=1.
        r"set WASIVERSE_SLOW=1 to run",
    )
)


def strict() -> bool:
    return os.environ.get(STRICT) == "1"


def refusal(skip: BaseException | None, reason: str) -> str | None:
    """Why the strict run fails this skip, or `None` where it may pass."""
    if isinstance(skip, Absent):
        lacking = [s for s in skip.switches if os.environ.get(s) != "0"]
        if not lacking:
            return None
        return (
            f"skipped: {reason}; {STRICT} is 1 and no switch says this job lacks it: set "
            f"{' and '.join(lacking)} to 1 where the job gives it, or to 0 where it does not"
        )
    if any(pattern.fullmatch(reason) for pattern in HOST_REASONS):
        return None
    return f"skipped: {reason}; {STRICT} is 1 and this reason is not one a host may give"


def _reason(longrepr: Any) -> str:
    if isinstance(longrepr, tuple) and len(longrepr) == 3:
        return str(longrepr[2]).removeprefix("Skipped: ")
    return str(longrepr)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if strict() and report.skipped and not hasattr(report, "wasxfail"):
        skip = call.excinfo.value if call.excinfo is not None else None
        # A skip's own message, since the report puts a subclass's name before it.
        why = refusal(skip, getattr(skip, "msg", None) or _reason(report.longrepr))
        if why is not None:
            report.outcome = "failed"
            report.longrepr = why
    return report


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_make_collect_report(
    collector: pytest.Collector,
) -> Generator[None, pytest.CollectReport, pytest.CollectReport]:
    report = yield
    if strict() and report.skipped:
        why = refusal(None, _reason(report.longrepr))
        if why is not None:
            report.outcome = "failed"
            report.longrepr = why
    return report
