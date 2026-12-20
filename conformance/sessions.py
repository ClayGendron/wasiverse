"""Sessions of the catalog's programs, step by step, through each library: open, turns, a
snapshot, sessions opened from it, tools, and the close. Each case in `sessions.json` names its
program and its steps, and each step its expected result; every surface must give that result,
byte for byte. The Rust library's front door is the reference.

A surface prints one JSON row per case: for each step, `{"opened": true}`, a turn's `status`,
`stdout`, `stderr` (and `ended` once the session has ended), `{"snapshot": true}`, a close's
`ended`, or `{"error": <kind>, "message": <words>}` when the library refuses the step. Fuel,
times, and random values are never in a row.

The catalog is chosen as the program part chooses it (`programs.py`): the built-in one where
the built programs equal its pins, the catalog pinned to them where `WASIVERSE_BUILT_PROGRAMS` is
`1`, and otherwise each case of a program that differs is skipped, by name. A surface that has
no session driver yet is skipped by name. Where `WASIVERSE_REQUIRE_PROGRAM_CASES` is `1`, as in
CI, a skip fails the run instead, save one: a program other than Python that this tree has not
built, since CI builds Python alone. Where `WASIVERSE_REQUIRE_BUILT_GUESTS` is `1` too, as in the
release, every program was just built there, and that skip fails as well.

A case may name a surface as pending, with the reason: its result is printed, the run goes on,
and the run fails once the surface gives the expected result, so the mark cannot outlive it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
for folder in (REPO_ROOT, HERE):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import programs  # noqa: E402
from tests._install import cargo_target_dir  # noqa: E402
from tests.first_examples import MANIFEST, missing_files  # noqa: E402

SUITE = HERE / "sessions.json"
REQUIRE = programs.REQUIRE
REQUIRE_BUILT = programs.REQUIRE_BUILT_GUESTS
SURFACES = ("rust", "python", "node", "bun")
NODE_DRIVER = HERE / "session_driver.mjs"
ADDON = REPO_ROOT / "crates" / "wasiverse-node" / "wasiverse.node"
NO_OPEN_SESSION = "the Python library has no open_session yet"

Rows = dict[str, list[dict[str, Any]]]


def load_suite(path: Path = SUITE) -> list[dict[str, Any]]:
    cases = json.loads(path.read_text(encoding="utf-8"))["cases"]
    assert isinstance(cases, list)
    return cases


def expected(case: dict[str, Any]) -> list[dict[str, Any]]:
    return [step.get("expect", {}) for step in case["steps"]]


def differing_programs(text: str, guests: Path) -> set[str]:
    """The programs whose built files differ from the catalog's pins, by their folder name."""
    _, changed = programs.repinned(text, guests, programs.TEST_ARTIFACTS_DIR)
    return {local.split("/", 1)[0] for local in changed}


def why_not_run(program: str, differ: set[str], pinned: bool) -> str | None:
    """Why the cases of `program` cannot run here; `None` when they can."""
    missing = missing_files(program)
    if missing:
        return f"this tree has not built {', '.join(missing)}"
    if program in differ and not pinned:
        return (
            "the built program differs from the catalog's pins; "
            f"{programs.BUILT}=1 pins the catalog to it"
        )
    return None


def skip(what: str, reason: str, *, unbuilt: str | None = None) -> str:
    """Say a skip; where every case is required, fail instead.

    `unbuilt` names the program when the reason is that this tree has not built it. Where only
    Python is built, that is no failure for another program.
    """
    spared = unbuilt not in (None, "python") and os.environ.get(REQUIRE_BUILT) != "1"
    if os.environ.get(REQUIRE) == "1" and not spared:
        raise AssertionError(f"{REQUIRE}=1 and {what} cannot run: {reason}")
    print(f"skip {what}: {reason}")
    return what


def surface_driver(surface: str) -> str | None:
    """Why `surface` has no session driver here; `None` when it has one."""
    if surface in ("node", "bun"):
        if shutil.which(runtime(surface)) is None or not ADDON.is_file():
            return f"{surface} or the addon (wasiverse.node) is absent"
    if surface == "python":
        import wasiverse

        if not hasattr(wasiverse, "open_session"):
            return NO_OPEN_SESSION
    return None


def case_on_surface(
    case: dict[str, Any], surface: str, differ: set[str], pinned: bool
) -> str | None:
    """Why one case cannot run through one surface here; `None` when it can. The Python
    library's catalog is pinned through the seam its own tests use, which pins the guests
    under build/guests and leaves the Python set's pins as they are."""
    if surface == "python" and pinned and case["program"] == "python" and "python" in differ:
        return "the Python library's pinned catalog keeps the Python set's own pins"
    return None


def judge(case: dict[str, Any], surface: str, got: list[dict[str, Any]]) -> str:
    """`pass`, `pending` (printed), or a failure raised, for one case through one surface."""
    want = expected(case)
    pending = (case.get("pending") or {}).get(surface)
    if pending is not None:
        if got == want:
            raise AssertionError(
                f"case {case['id']} through {surface} now gives the expected result; "
                f"drop its pending mark ({pending})"
            )
        print(f"pending {case['id']} through {surface}: {pending}")
        return "pending"
    for i, (g, w) in enumerate(zip(got, want, strict=False)):
        if g != w:
            raise AssertionError(
                f"case {case['id']} through {surface}, step {i} {case['steps'][i]!r}: "
                f"{g!r} != expected {w!r}"
            )
    if len(got) != len(want):
        raise AssertionError(
            f"case {case['id']} through {surface}: {len(got)} steps, not {len(want)}"
        )
    return "pass"


def rust_rows(ids: list[str], catalog: Path | None, env: dict[str, str]) -> Rows:
    subprocess.run(
        ["cargo", "build", "-q", "-p", "wasiverse-tools", "--bin", "session_driver"],
        cwd=REPO_ROOT,
        check=True,
    )
    exe = cargo_target_dir() / "debug" / f"session_driver{'.exe' if os.name == 'nt' else ''}"
    argv = [str(exe), "--suite", str(SUITE)]
    if catalog is not None:
        argv += ["--catalog", str(catalog)]
    for case_id in ids:
        argv += ["--case", case_id]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, cwd=REPO_ROOT)
    assert done.returncode == 0, done.stderr
    return {row["id"]: row["steps"] for row in json.loads(done.stdout)["results"]}


# The Python driver, run in its own process with the run's store and cache. It reads the suite
# and the ids from its arguments and prints the same rows as the Rust driver.
PYTHON_DRIVER = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[1] + "/conformance")
import wasiverse
from run_conformance import _python_gate, _python_tools

from wasiverse.tools import tool

INVOICES = [
    {"region": "EMEA", "amount": 1200, "overdue": True},
    {"region": "EMEA", "amount": 800, "overdue": False},
    {"region": "APAC", "amount": 450, "overdue": True},
    {"region": "EMEA", "amount": 300, "overdue": True},
]


# the README's tool, as the README defines it
@tool
def list_invoices(region: str) -> list[dict]:
    '''List the invoices of a region.

    Args:
        region: The region's name, such as "EMEA".
    '''
    return [row for row in INVOICES if row["region"] == region]


def answer(topic: str):  # no return hint, so no output schema
    return f"help on {topic}"


HELP_SCHEMA = {
    "type": "object",
    "properties": {"topic": {"type": "string"}},
    "required": ["topic"],
    "additionalProperties": False,
}
README_TOOLS = [
    list_invoices,
    tool(answer, name="help", description="Answer a question about a topic.",
         input_schema=HELP_SCHEMA),
]

suite_path, ids = sys.argv[2], set(sys.argv[3:])
root = suite_path.rsplit("/", 1)[0]
cases = json.load(open(suite_path, encoding="utf-8"))["cases"]


def error_row(exc):
    return {"error": type(exc).__name__, "message": str(exc)}


def run_case(case):
    grants = [wasiverse.Grant(f"{root}/{g['host']}", g["guest"]) for g in case.get("grants", [])]
    tools = (_python_tools() if case.get("tools") else []) + (
        README_TOOLS if case.get("readme_tools") else []
    )
    gate = _python_gate(case.get("gate"))
    sessions, images, rows = {}, {}, []
    for step in case["steps"]:
        name = step.get("session", "main")
        try:
            if "open" in step:
                program = step["open"] or case["program"]
                extra = {"snapshot": images[step["from"]]} if step.get("from") else {}
                if case.get("results"):
                    extra |= {"results": True, "max_output_bytes": case.get("max_output_bytes")}
                sessions[name] = wasiverse.open_session(
                    program, grants=grants, cwd=case.get("cwd"), tools=tools, gate=gate, **extra
                )
                rows.append({"opened": True})
            elif "turn" in step:
                s = sessions[name]
                done = s.run(step["turn"], stdin=(step.get("stdin") or "").encode())
                row = {
                    "status": done.exit_code,
                    "stdout": done.stdout.decode(errors="replace"),
                    "stderr": done.stderr.decode(errors="replace"),
                }
                if done.stopped:
                    row["stopped"] = done.stopped
                if case.get("results"):
                    row["value"] = None if done.value is None else done.value.data["text/plain"]
                    row["displays"] = [d.data["text/plain"] for d in done.displays]
                    row["cut"] = done.displays_truncated
                if s.ended_reason is not None:
                    row["ended"] = s.ended_reason
                rows.append(row)
            elif "snapshot" in step:
                images[step["snapshot"]] = sessions[name].snapshot()
                rows.append({"snapshot": True})
            elif step.get("close"):
                sessions[name].close()
                rows.append({"ended": sessions[name].ended_reason})
        except Exception as exc:
            rows.append(error_row(exc))
    for s in sessions.values():
        s.close()
    return rows


out = [{"id": c["id"], "steps": run_case(c)} for c in cases if not ids or c["id"] in ids]
print(json.dumps({"results": out}))
"""


def python_rows(ids: list[str], catalog: Path | None, env: dict[str, str]) -> Rows:
    script = PYTHON_DRIVER
    if catalog is not None:
        script = programs.PYTHON_PINNED.format(repo=str(REPO_ROOT)) + script
    argv = [sys.executable, "-c", script, str(REPO_ROOT), str(SUITE), *ids]
    done = subprocess.run(argv, env=env, capture_output=True, text=True, cwd=REPO_ROOT)
    assert done.returncode == 0, done.stderr
    return {row["id"]: row["steps"] for row in json.loads(done.stdout)["results"]}


def runtime(surface: str) -> str:
    """The program that runs the Node package's driver: Node, or Bun, which `WASIVERSE_BUN`
    may name."""
    if surface == "bun":
        return os.environ.get("WASIVERSE_BUN") or "bun"
    return "node"


def node_rows(surface: str) -> Any:
    """The rows of the Node package's driver under Node or Bun."""

    def rows(ids: list[str], catalog: Path | None, env: dict[str, str]) -> Rows:
        argv = [str(shutil.which(runtime(surface))), str(NODE_DRIVER), "--suite", str(SUITE)]
        if catalog is not None:
            argv += ["--manifest", str(catalog)]
        for case_id in ids:
            argv += ["--case", case_id]
        done = subprocess.run(argv, env=env, capture_output=True, text=True, cwd=REPO_ROOT)
        assert done.returncode == 0, done.stderr
        return {row["id"]: row["steps"] for row in json.loads(done.stdout)["results"]}

    return rows


DRIVERS = {
    "rust": rust_rows,
    "python": python_rows,
    "node": node_rows("node"),
    "bun": node_rows("bun"),
}


def summary(passed: list[str], pending: list[str], skipped: list[str], pinned: bool) -> str:
    """The last line: never a pass over nothing."""
    against = ", against the catalog pinned to build/guests" if pinned else ""
    if not passed:
        return f"SESSIONS SKIPPED: no case passed through any surface{against}."
    line = f"SESSIONS PASS: {len(passed)} case runs{against}"
    if pending:
        line += f"; {len(pending)} pending ({', '.join(pending)})"
    if skipped:
        line += f"; {len(skipped)} skipped ({', '.join(skipped)})"
    return line + "."


def run_session_cases() -> int:
    """Run every case through every surface that can run it; return the passes."""
    cases = load_suite()
    passed: list[str] = []
    pending: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    with tempfile.TemporaryDirectory(prefix="wasiverse-sessions-") as tmp:
        work = Path(tmp)
        store = work / "store"
        env = programs.command_env()
        env["WASIVERSE_STORE"] = str(store)
        catalog = programs.catalog_for_built(work)
        differ = differing_programs(MANIFEST.read_text(encoding="utf-8"), programs.GUESTS_DIR)
        command = programs.built_command()
        runnable: list[str] = []
        for program in dict.fromkeys(c["program"] for c in cases):
            reason = why_not_run(program, differ, catalog is not None)
            if reason is not None:
                unbuilt = program if missing_files(program) else None
                ids = [c["id"] for c in cases if c["program"] == program]
                skipped += [skip(i, reason, unbuilt=unbuilt) for i in ids]
                continue
            programs._stage(command, store, program, catalog)
            runnable.append(program)
        ids = [c["id"] for c in cases if c["program"] in runnable]
        for surface in SURFACES:
            reason = surface_driver(surface)
            if reason is not None:
                skipped.append(skip(surface, reason))
                continue
            mine = []
            for case in (c for c in cases if c["id"] in ids):
                reason = case_on_surface(case, surface, differ, catalog is not None)
                if reason is None:
                    mine.append(case["id"])
                else:
                    skipped.append(skip(f"{case['id']}/{surface}", reason))
            if not mine:
                continue
            rows = DRIVERS[surface](mine, catalog, env)
            for case in cases:
                if case["id"] not in mine:
                    continue
                try:
                    said = judge(case, surface, rows[case["id"]])
                except AssertionError as fault:
                    print(f"FAIL {fault}")
                    failed.append(f"{case['id']}/{surface}")
                    continue
                (passed if said == "pass" else pending).append(f"{case['id']}/{surface}")
        print(summary(passed, pending, skipped, catalog is not None))
        if failed:
            raise AssertionError(f"{len(failed)} case runs failed: {', '.join(failed)}")
    return len(passed)


if __name__ == "__main__":
    run_session_cases()
