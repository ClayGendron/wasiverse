"""The suites' plans, lists, and shards are whole, and a run is judged by them.

These read the plans alone: no Python set, no source tree and no sandbox run, so they belong in
the quick run. The suites themselves run by shard, `python -m tests.suites`, in the
release workflow's shard jobs.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from tests.suites import programs, pytest_suites, shards

REPO = Path(__file__).resolve().parents[1]


def test_every_group_is_in_exactly_one_shard() -> None:
    configs = pytest_suites.load_all()
    groups = {g for c in configs.values() for g in c.groups}
    assert groups
    assert shards.errors(shards.load(), groups | programs.GROUPS.keys()) == []


def test_every_shard_names_the_program_its_groups_test() -> None:
    catalog = tomllib.loads((REPO / "manifests" / "artifacts.toml").read_text(encoding="utf-8"))
    for shard in shards.load().values():
        assert shard.program in {p["name"] for p in catalog["programs"]}
        for group in shard.groups:
            assert programs.PROGRAMS.get(group, "python") == shard.program, group


def test_the_plans_are_well_formed_without_their_sources() -> None:
    """The rules a shard's meta check applies, less what needs the tarballs or the Python set."""
    configs = pytest_suites.load_all()
    systems = {g: {"darwin", "linux"} for c in configs.values() for g in c.groups}
    assert pytest_suites.rule_errors(configs, systems_of=systems) == []


def test_the_shard_list_runs_on_the_standard_library_alone() -> None:
    """The planning step runs the list before any environment is installed."""

    def listed(*wanted: str) -> list[str]:
        script = str(REPO / "tests" / "suites" / "shards.py")
        out = subprocess.run(
            [sys.executable, "-I", script, "--list", *wanted],
            capture_output=True,
            text=True,
            check=True,
        )
        found: list[str] = json.loads(out.stdout)
        return found

    names = listed()
    assert names[0] == shards.META
    assert sorted(names) == sorted(listed("js", "perl") + listed("python"))
    assert listed("perl") == ["upstream-perl"]
    assert names == list(shards.load())
    assert all(n.startswith("upstream-") for n in names)
    with pytest.raises(subprocess.CalledProcessError):
        listed("js", "pearl")


class _Ran:
    """A stand-in for a session: every group 'ran' with the outcome given, and no trap runs."""

    def __init__(self, outcome) -> None:
        self.outcome = outcome
        self.runs: dict = {}

    def group(self, package, group):
        from tests.suites.cpython_suite import GroupRun

        return GroupRun(self.outcome, 0, [])


def test_a_class_or_entry_whose_listed_tests_all_stopped_failing_fails() -> None:
    """A class is its list exactly: a run in which none of its listed tests failed is a change
    to record, not a pass. The same holds for an environment entry's modules."""
    from tests.suites import cpython_suite
    from tests.suites.__main__ import group_checks

    cfg = pytest_suites.load_all()["python"]
    group = "cpython-fs"
    # A class that lists no test, so that an empty list beside an empty run is seen to pass.
    cfg.expected.append(pytest_suites.Klass("none-listed", group, "failed", "x", "y", nodes=()))
    outcome = cpython_suite.GroupOutcome(
        findings=[],
        members={k.id: [] for k in cfg.expected if k.group == group},
        environment={e.id: [] for e in cfg.environment if e.group == group},
        deselected_ran=[],
        passes=0,
        passed_digest="",
        counts={},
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


REASONS = """\
[threads]
# The sandbox has one thread.
shows: Atomics is not defined
language/a.js strict
built-ins/Atomics/ 1
built-ins/ with waitAsync
"""


@pytest.mark.parametrize(
    ("change", "failed"),
    [
        ({}, []),
        ({"built-ins/new.js": ""}, []),
        ({"built-ins/new.js": "TypeError"}, ["group"]),
        # A listed test that passes, alone, in a folder, or by its feature.
        ({"built-ins/wait.js": ""}, ["class"]),
        ({"built-ins/Atomics/b.js": ""}, ["class"]),
        # One that passed under a listed folder and fails, for the listed reason and for another.
        ({"built-ins/Atomics/c.js": "Atomics is not defined"}, ["class"]),
        ({"built-ins/Atomics/c.js": "TypeError"}, ["group", "class"]),
        # A listed test that fails in another way than its reason says.
        ({"built-ins/wait.js": "TypeError"}, ["group"]),
        # One that is stopped after it wrote what its reason says.
        ({"built-ins/wait.js": "stopped: timeout\nAtomics is not defined"}, ["group"]),
        # A listed test, and the whole folder, that is no longer there.
        ({"built-ins/wait.js": None}, ["class"]),
        (dict.fromkeys(["new", "wait", "Atomics/b", "Atomics/c"]), ["group", "class"]),
    ],
)
def test_a_run_of_another_program_is_held_to_its_list(
    tmp_path: Path, change: dict[str, str | None], failed: list[str]
) -> None:
    path = tmp_path / "js.txt"
    path.write_text(REASONS, encoding="utf-8")
    seen: dict[str, str | None] = {
        "built-ins/new.js": "",
        "built-ins/wait.js": "ReferenceError: Atomics is not defined",
        "built-ins/Atomics/b.js": "ReferenceError: Atomics is not defined",
        "built-ins/Atomics/c.js": "",
    }
    seen |= {n if n in seen else f"built-ins/{n}.js": why for n, why in change.items()}
    outcomes = [programs.Outcome(n, w, int(not w)) for n, w in seen.items() if w is not None]
    tests = {o.name: frozenset({"waitAsync"} & {o.name[10:-3] + "Async"}) for o in outcomes}
    checks, counts = programs.judge("js-built-ins", tests, outcomes, programs.read_reasons(path))
    assert [c.kind for c in checks if not c.ok] == failed
    assert counts["tests"] == len(outcomes)


def test_an_entry_can_give_the_least_and_the_most_that_is_right(tmp_path: Path) -> None:
    path = tmp_path / "perl.txt"
    path.write_text("[clock]\n# A slow run sees more of it fail.\nt/time.t 2-3\n", encoding="utf-8")

    def agrees(ok: int) -> bool:
        outcome = programs.Outcome("t/time.t", "not ok 4", ok)
        tests = {"t/time.t": frozenset[str]()}
        return all(
            c.ok
            for c in programs.judge("perl-core", tests, [outcome], programs.read_reasons(path))[0]
        )

    assert [agrees(ok) for ok in range(5)] == [False, False, True, True, False]


@pytest.mark.parametrize(
    ("said", "status", "ok", "passes"),
    [
        ("1..2\nok 1\nok 2 - b\n", 0, 2, True),
        ("ok 1\nnot ok 2 - b # TODO later\n1..2\n", 0, 2, True),
        ("1..2\nok 1\nnot ok 2\n", 0, 1, False),
        ("1..3\nok 1\nok 2\n", 0, 2, False),
        ("1..2\nok 1\nok 2\n", 1, 2, False),
        ("1..0 # skip no fork\n", 0, 0, False),
        ("", 0, 0, False),
        ("1..2 todo 1 2;\nnot ok 1\nnot ok 2\n", 0, 2, True),
        ("1..2 todo 2;\nnot ok 1\nnot ok 2\n", 0, 1, False),
    ],
)
def test_a_perl_test_passes_only_when_its_whole_plan_does(
    said: str, status: int, ok: int, passes: bool
) -> None:
    assert programs.judge_tap(said, status)[0] == ok
    assert (programs.judge_tap(said, status)[1] == "") == passes


@pytest.mark.parametrize(
    ("said", "front", "passes"),
    [
        ("\n@returned\n", "", True),
        ("", "", False),
        ("\n@threw Test262Error: no\n", "", False),
        ("\n@threw SyntaxError: no\n", "negative:\n  phase: parse\n  type: SyntaxError\n", True),
        ("\n@threw TypeError: no\n", "negative:\n  phase: parse\n  type: SyntaxError\n", False),
        ("\n@returned\n", "negative:\n  phase: parse\n  type: SyntaxError\n", False),
        ("\n@returned\nTest262:AsyncTestComplete\n", "flags: [async]\n", True),
        ("\n@returned\nTest262:AsyncTestFailure:x\n", "flags:\n  - async\n", False),
        ("\n@returned\n", "flags: [async]\n", False),
    ],
)
def test_a_test_of_javascript_passes_only_when_it_ends_as_it_says(
    said: str, front: str, passes: bool
) -> None:
    assert (programs.judge_js(said, front) == "") == passes


def test_a_script_of_quickjs_ng_fails_for_an_error_after_its_last_line() -> None:
    assert programs.QuickjsScripts.late and not programs.Test262.late
    assert programs.judge_js("\n@returned\n", "", 1) == "exit 1 after it returned"
    assert programs.judge_js("\n@returned\n", "", 0) == ""
