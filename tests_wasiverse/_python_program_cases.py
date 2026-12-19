"""The built Python program, run as a user runs it, for the checks of what its packages import and
compute.

A check runs one program with `wasiverse.run("python", ...)` and reads what it printed. The golden
jobs under `python_jobs/` are programs whose expected output is native CPython's at the same
package versions: a job takes a data folder and an output folder, and its output is what it
printed, then each file it wrote, in path order, after a `=== <name>` line.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import wasiverse

from tests_wasiverse._fixtures import require_staged_python_set

# Where the program finds its standard library and the pure-Python packages beside it.
STDLIB_ZIP = "/usr/local/lib/python315.zip"
JOBS_DIR = Path(__file__).resolve().parent / "python_jobs"

# A job that imports Matplotlib needs a writable folder for its settings and font cache.
MPL_ENV = {"MPLCONFIGDIR": "/mplconfig"}


def run_python(argv: list[str], **options: Any) -> wasiverse.Completed:
    """Run `python` with `argv`, skipping when no Python program is staged."""
    require_staged_python_set()
    return wasiverse.run("python", argv, **options)


def python(code: str, *args: str, **options: Any) -> wasiverse.Completed:
    """Run `code` with `python -c`."""
    return run_python(["-c", code, *args], **options)


def describe(done: wasiverse.Completed) -> str:
    """One line for a failed assertion: how the run ended and the end of what it wrote to stderr."""
    tail = done.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
    return f"exit {done.exit_code}, stopped {done.stopped!r}: {' | '.join(tail)}"


def printed(done: wasiverse.Completed) -> str:
    """What a run that ended normally printed; a run that failed or was stopped fails the test."""
    assert (done.exit_code, done.stopped) == (0, None), describe(done)
    return done.stdout.decode("utf-8")


def printed_json(done: wasiverse.Completed) -> Any:
    """The JSON value on the last line a run printed."""
    return json.loads(printed(done).strip().splitlines()[-1])


def python_json(code: str, *args: str, **options: Any) -> Any:
    return printed_json(python(code, *args, **options))


def package_versions() -> dict[str, str]:
    """Each package's version as `wasiverse.packages` reads it from the set, by its name there."""
    require_staged_python_set()
    return {p.name: p.version for p in wasiverse.packages("python")}


def job_script(job: str) -> Path:
    return JOBS_DIR / f"{job}.py"


def expected(job: str) -> bytes:
    return (JOBS_DIR / f"{job}.expected").read_bytes()


def place_job(job: str, root: Path, *folders: str) -> Path:
    """Lay out a job's folders under `root`: `jobs/` with its script, `data/` with the files every
    job may read, an empty `out/`, and an empty folder for each of `folders`."""
    (root / "jobs").mkdir(parents=True)
    shutil.copyfile(job_script(job), root / "jobs" / f"{job}.py")
    shutil.copytree(JOBS_DIR / "data", root / "data")
    for name in ("out", *folders):
        (root / name).mkdir()
    return root


def job_argv(job: str, *more: str) -> list[str]:
    return [f"/jobs/{job}.py", "/data", "/out", *more]


def run_job(
    job: str, root: Path, *more: str, writable: bool = True, **options: Any
) -> wasiverse.Completed:
    """Run a job placed under `root`: as the program's own writable `/`, or, with `writable`
    false, each of its folders granted read-only and nothing writable."""
    require_staged_python_set()
    if writable:
        return wasiverse.run("python", job_argv(job, *more), root=root, **options)
    grants = [wasiverse.Grant(str(p), f"/{p.name}") for p in sorted(root.iterdir()) if p.is_dir()]
    return wasiverse.run("python", job_argv(job, *more), grants=grants, **options)


def rendered(done: wasiverse.Completed, out: Path) -> bytes:
    """A job's output: what it printed, then each file it wrote under `out`."""
    assert (done.exit_code, done.stopped) == (0, None), describe(done)
    parts = [done.stdout]
    for f in sorted(p for p in out.rglob("*") if p.is_file()):
        parts.append(f"=== {f.relative_to(out).as_posix()}\n".encode())
        parts.append(f.read_bytes())
    return b"".join(parts)


def difference(want: bytes, got: bytes) -> str | None:
    """None when the two are equal; else one line saying where they first differ. A first line
    of package versions that differs says the expected output was recorded at other versions."""
    if want == got:
        return None
    w = want.decode("utf-8", "replace").split("\n")
    g = got.decode("utf-8", "replace").split("\n")
    if w[0].startswith("versions ") and g[0].startswith("versions ") and w[0] != g[0]:
        return f"the expected output is for {w[0]!r}; the program has {g[0]!r}"
    for n, (a, b) in enumerate(zip(w, g, strict=False), 1):
        if a != b:
            return f"line {n}: expected {a!r}, got {b!r}"
    return f"expected {len(w)} lines, got {len(g)}"
