"""The package and CPython suites' plans and shard list are whole, and the release lists them.

These read the plans alone: no Python set, no source tree and no sandbox run, so they belong in
the quick run. The suites themselves run by shard, `python -m tests_wasiverse.suites`, in the
release workflow's shard jobs.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from tests_wasiverse.suites import pytest_suites, shards

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "release.yml"


def test_every_group_is_in_exactly_one_shard() -> None:
    configs = pytest_suites.load_all()
    groups = {g for c in configs.values() for g in c.groups}
    assert groups
    assert shards.errors(shards.load(), groups) == []


def test_the_plans_are_well_formed_without_their_sources() -> None:
    """The rules a shard's meta check applies, less what needs the tarballs or the Python set."""
    configs = pytest_suites.load_all()
    systems = {g: {"darwin", "linux"} for c in configs.values() for g in c.groups}
    assert pytest_suites.rule_errors(configs, systems_of=systems) == []


def test_the_shard_list_runs_on_the_standard_library_alone() -> None:
    """The planning step runs the list before any environment is installed."""
    out = subprocess.run(
        [sys.executable, "-I", str(REPO / "tests_wasiverse" / "suites" / "shards.py"), "--list"],
        capture_output=True,
        text=True,
        check=True,
    )
    names = json.loads(out.stdout)
    assert names[0] == shards.META
    assert names == list(shards.load())
    assert all(n.startswith("upstream-") for n in names)


def test_the_release_runs_the_suites_shards_and_keeps_the_adapters_own() -> None:
    """The planning step's list is the suites' shards, then the adapter's legacy and own-guest
    shards; each suites' shard is fetched and run by the suites, the others by the adapter."""
    wf = WORKFLOW.read_text()
    step = re.search(r"UPSTREAM_SHARDS=\"\$\(python3 -I -c '([^']+)'", wf)
    assert step is not None
    suites = ["upstream-meta", "upstream-numpy-a"]
    adapter = ["upstream-meta", "legacy-v14-core", "upstream-numpy-a", "own-guest-a"]
    out = subprocess.run(
        [sys.executable, "-I", "-c", step[1], json.dumps(suites), json.dumps(adapter)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(out.stdout) == [*suites, "legacy-v14-core", "own-guest-a"]
    assert "upstream-*)\n              # The suites' own shard" in wf
    assert "WASI_PYTHON_" not in wf.split("upstream-*)", 1)[1].split(";;", 1)[0]


class _Ran:
    """A stand-in for a session: every group 'ran' with the outcome given, and no trap runs."""

    def __init__(self, outcome) -> None:
        self.outcome = outcome
        self.runs: dict = {}

    def group(self, package, group):
        from tests_wasiverse.suites.cpython_suite import GroupRun

        return GroupRun(self.outcome, 0, [])


def test_a_class_or_entry_whose_listed_tests_all_stopped_failing_fails() -> None:
    """A class is its list exactly: a run in which none of its listed tests failed is a change
    to record, not a pass. The same holds for an environment entry's modules."""
    from tests_wasiverse.suites import cpython_suite
    from tests_wasiverse.suites.__main__ import group_checks

    cfg = pytest_suites.load_all()["python"]
    group = "cpython-fs"
    outcome = cpython_suite.GroupOutcome(
        findings=[],
        members={k.id: [] for k in cfg.expected if k.group == group},
        environment={e.id: [] for e in cfg.environment if e.group == group},
        deselected_ran=[],
        passes=0,
        passed_digest="",
        counts={},
        states={},
        env_altered=[],
        host_seen={},
        finished=True,
    )
    checks = {(c.kind, c.name): c for c in group_checks(_Ran(outcome), cfg, group)}
    listed = [k for k in cfg.expected if k.group == group and pytest_suites.class_list(k)]
    empty = [k for k in cfg.expected if k.group == group and not pytest_suites.class_list(k)]
    assert listed and empty
    assert not any(checks[("class", f"{group}/{k.id}")].ok for k in listed)
    assert all(checks[("class", f"{group}/{k.id}")].ok for k in empty)

    archives = "cpython-archives"
    outcome.environment = {e.id: [] for e in cfg.environment if e.group == archives}
    outcome.members = {k.id: [] for k in cfg.expected if k.group == archives}
    checks = {(c.kind, c.name): c for c in group_checks(_Ran(outcome), cfg, archives)}
    assert not checks[("environment", f"{archives}/zipfile-backslash-leftovers")].ok
