"""Print the release of Wasmtime this workspace should move to, or nothing when it is current.

    uv run --no-project python -I release/wasmtime_watch.py

It reads crates.io's index. A fix to the release in use comes first, since the next release can
change more than the fix does. Yanked versions and candidates are passed over. Standard library
only.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from wasmtime_update import RELEASE, current  # noqa: E402

INDEX = "https://index.crates.io/wa/sm/wasmtime"


def newer(index: str, now: str) -> str | None:
    def order(version: str) -> tuple[int, ...]:
        return tuple(int(part) for part in version.split("."))

    listed = [json.loads(line) for line in index.splitlines() if line.strip()]
    open_ = [e["vers"] for e in listed if not e["yanked"] and RELEASE.fullmatch(e["vers"])]
    later = [v for v in open_ if order(v) > order(now)]
    fixes = [v for v in later if order(v)[:2] == order(now)[:2]]
    return max(fixes or later, key=order, default=None)


if __name__ == "__main__":
    request = Request(INDEX, headers={"User-Agent": "wasiverse-wasmtime-watch"})
    with urlopen(request, timeout=30) as answer:
        found = newer(answer.read().decode("utf-8"), current(HERE.parent))
    if found:
        print(found)
