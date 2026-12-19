"""One run of the Python set in wasiverse's sandbox, as every suite runs it.

A run is `wasiverse.run("python", argv, ...)` through the public library, with a fresh writable
root of its own, the suite's stage granted read-only, and the settings below. The settings are
chosen for repeatable results, and the expected outcomes under `expected/` and in the plans were
measured with them, so a change to any of them is a change to every suite's expectations:

- The clock is virtual. Wall time starts at 2026-01-01T00:00:00Z and both clocks advance a fixed
  step (a microsecond) at each read, so a test that times something sees the same times on every
  run, on every machine, however busy the machine is.
- Randomness is seeded with zero bytes, so a test that draws a random value draws the same one.
- A folder lists in sorted order, so a test that lists a folder sees one order on every system.
- A file's details are not normalized: a file's times, device and link count show as the host
  gives them, so a time a test sets with utime reads back and a second hard link counts. (A file
  time the test does not set is then the host's, not the virtual clock's.)
- No memory cap is passed unless a caller asks, so a test meets wasm32's own 4 GiB bound, as the
  expected outcomes were measured; no deadline and no output cap either, so a slow or chatty test
  ends only by its own end or by its fuel cap. Fuel (the count of instructions run) is the bound
  every run carries.
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import wasiverse
from tests_wasiverse.suites import host_litter

DEFAULT_FUEL = 2 * 10**11
REALTIME_START_NS = 1_767_225_600_000_000_000  # 2026-01-01T00:00:00Z
CLOCK_STEP_NS = 1_000
# A run's other bounds, as the expected outcomes were measured: the host call's largest message
# (no suite calls the host) and the open files a test may hold at once.
HOST_CALL_BYTES = 16 * 1024 * 1024
OPEN_FILES = 4096
OUT_OF_FUEL = "out of fuel"

_run_ids = itertools.count()


@dataclass(frozen=True)
class Result:
    exit_code: int | None  # None when the run ran out of fuel
    stdout: bytes
    stderr: bytes
    stopped: str | None  # None, "out of fuel", or how wasiverse says the run was stopped
    fuel: int
    root: Path  # the run's writable root, which the caller reads and then removes

    @property
    def text(self) -> str:
        return self.stdout.decode(errors="replace")

    def stderr_tail(self) -> str:
        """The last line of stderr, cut to 200 characters: enough to say how a run ended."""
        return (self.stderr.decode(errors="replace").strip().splitlines()[-1:] or [""])[0][:200]


def determinism(clock_step_ns: int = CLOCK_STEP_NS) -> wasiverse.Determinism:
    """The repeatable settings the module's docstring gives, with the clock's step per read."""
    return wasiverse.Determinism(
        seed=b"\x00" * 32,
        realtime_start_ns=REALTIME_START_NS,
        monotonic_start_ns=0,
        tick_per_call_ns=clock_step_ns,
        sort_readdir=True,
        normalize_filestat=False,
    )


def run(
    argv: list[str],
    *,
    workdir: Path,
    grants: list[tuple[str, Path, bool]] = (),  # type: ignore[assignment]
    files: Mapping[str, bytes] | None = None,
    env: Mapping[str, str] | None = None,
    fuel: int = DEFAULT_FUEL,
    clock_step_ns: int = CLOCK_STEP_NS,
    memory_limit: int | None = None,
) -> Result:
    """Run `python argv` once. `grants` are (sandbox path, host folder, writable); `files` are
    written into the run's own root before it starts, at their sandbox paths."""
    base = workdir / f"run-{next(_run_ids)}"
    root = base / "root"
    root.mkdir(parents=True)
    for sandbox_path, content in (files or {}).items():
        dest = root / sandbox_path.lstrip("/")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
    watched = [(str(host), path, writable) for path, host, writable in grants]
    watch = host_litter.Watch([*watched, (str(root), "/", True)])
    done = wasiverse.run(
        "python",
        argv,
        root=str(root),
        grants=[wasiverse.Grant(str(host), path, writable=w) for path, host, w in grants],
        env=dict(sorted((env or {}).items())),
        max_fuel=fuel,
        timeout_s=None,
        max_memory_bytes=memory_limit,
        max_output_bytes=None,
        max_file_calls=None,
        max_host_call_bytes=HOST_CALL_BYTES,
        max_open_files=OPEN_FILES,
        determinism=determinism(clock_step_ns),
    )
    watch.after()
    stopped = done.stopped
    return Result(
        exit_code=None if stopped == OUT_OF_FUEL else done.exit_code,
        stdout=bytes(done.stdout),
        stderr=bytes(done.stderr),
        stopped=stopped,
        fuel=int(done.fuel_used or 0),
        root=root,
    )
