"""Judge one run of a program by the JSON the command prints, or a library's run made into it.

    python3 -I release/signing/judge_run.py --compiled <n> --loaded <n> [--prints <line>] <file>

The run must have exited 0 and printed the line, `1` (jq's `-n 1`) unless another is named, and
a newline. Its counters must say how the module came to run: `stats.compiled`, the modules
compiled from WebAssembly in this process, and `stats.loaded_from_cache`, the precompiled programs
loaded from the compile cache. A run from an empty cache compiles once and loads nothing; a run
whose cache holds the program's precompiled module compiles nothing and loads it once. A library
counts for its whole process, so a library's run also gives `stats_before`, the counters read
just before the run: they must show nothing compiled or loaded, so that what the run is judged by
is the run's own. The JSON is read as JSON, so its layout and its escapes do not matter. Prints
the judged values; anything else exits 1, naming what it found. Every check of a run's counters
in the release calls this script. Standard library only, and Python 3.9 or later, as a runner's
own Python runs it.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


class Refused(Exception):
    """The run is not the one asked for."""


def judge(text: str, compiled: int, loaded: int, prints: str = "1") -> str:
    try:
        row = json.loads(text)
    except ValueError as error:
        raise Refused(f"the command printed no JSON: {error}: {text[:200]!r}") from error
    if not isinstance(row, dict):
        raise Refused("the command printed JSON that is not an object")
    stats = row.get("stats")
    if not isinstance(stats, dict):
        raise Refused(f"the run reports no stats: {row}")
    found = {
        "exit_code": row.get("exit_code"),
        "stdout": row.get("stdout"),
        "compiled": stats.get("compiled"),
        "loaded": stats.get("loaded_from_cache"),
    }
    want = {"exit_code": 0, "stdout": f"{prints}\n", "compiled": compiled, "loaded": loaded}
    if found != want:
        raise Refused(
            f"the run gave {found}; a good run gives {want} (stderr: {row.get('stderr')!r})"
        )
    if "stats_before" in row:
        before = row["stats_before"]
        nothing = {"compiled": 0, "loaded_from_cache": 0}
        if not isinstance(before, dict) or {k: before.get(k) for k in nothing} != nothing:
            raise Refused(
                f"the process had already compiled or loaded before the run: {before}; "
                f"a good run starts from {nothing}"
            )
    return f"exit 0, printed {prints}, compiled {compiled}, loaded {loaded}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--compiled", type=int, required=True)
    parser.add_argument("--loaded", type=int, required=True)
    parser.add_argument("--prints", default="1")
    parser.add_argument("output", type=Path)
    ns = parser.parse_args(argv)
    try:
        print(judge(ns.output.read_text(encoding="utf-8"), ns.compiled, ns.loaded, ns.prints))
    except (Refused, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
