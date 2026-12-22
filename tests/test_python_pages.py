"""The Python examples of the documentation pages are code that runs. Each Python block on these
pages runs as the page shows it, and what it prints is the page's output block after it, with
fuel counts masked.

A page's blocks run in order in one process, as a reader would run them. A block with its own
imports starts a new script, and any other goes on from the one before.

The runs need the programs this tree builds and the staged Python set. Where the switch that
pins the catalog to the built programs is on, the library is given that catalog before the
first block runs, as the conformance suite gives it.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from tests._fixtures import DOCS_DIR
from tests.first_examples import require_programs
from tests.page_examples import (
    BLOCK_DRIVER,
    code_with_output,
    masked,
    program_failure,
    run_python,
)

# Each page, with the programs its blocks run.
PAGES: dict[str, tuple[str, ...]] = {
    "index.md": ("python",),
    "first-run.md": ("python",),
    "python.md": ("python", "jq"),
    "python-packages.md": ("python",),
    "sandbox.md": ("python",),
    "tools.md": ("python",),
    "sessions.md": ("python", "js", "perl"),
    "run-or-session.md": ("python",),
    "agent-loop.md": ("python",),
    "when-a-run-fails.md": ("python", "js", "perl"),
    "production.md": ("python", "jq"),
    "files.md": ("python",),
    "limits.md": ("python",),
    "values-and-figures.md": ("python",),
}

# A block that holds this is not run: it keeps programs in a folder on the reader's machine.
NOT_RUN = "/srv/agent/programs"

# The files a page's blocks read that no block of the page writes, under the folder they run in.
GIVEN: dict[str, dict[str, str]] = {
    "python.md": {"data/sales.csv": "region,amount\neast,165\nwest,80\n", "out/.keep": ""},
}


def starts_a_script(code: str) -> bool:
    """Whether a block stands alone: it begins with an import, and imports `wasiverse` itself if
    it calls it by that name."""
    if not code.startswith(("import ", "from ")):
        return False
    return "wasiverse." not in code or re.search(r"^import wasiverse\b", code, re.M) is not None


@pytest.mark.parametrize("page", list(PAGES))
def test_each_block_prints_what_the_page_says(page: str, tmp_path: Path) -> None:
    require_programs(PAGES[page])
    text = (DOCS_DIR / page).read_text(encoding="utf-8")
    shown = [
        (i, code, output)
        for i, (code, output) in enumerate(code_with_output(text, "python"), 1)
        if NOT_RUN not in code
    ]
    assert shown, f"{page} has no Python block"
    work = tmp_path / "work"
    work.mkdir()
    for path, body in GIVEN.get(page, {}).items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(body, encoding="utf-8")
    plan = [
        {"name": f"{page} block {i}", "code": code, "fresh": starts_a_script(code)}
        for i, code, _ in shown
    ]
    done = run_python(tmp_path, PAGES[page], BLOCK_DRIVER, json.dumps(plan).encode(), work)
    for (i, _, output), got in zip(shown, json.loads(done.stdout), strict=True):
        assert got["error"] is None, f"{page} block {i}:\n{got['error']}"
        if output is not None:
            assert masked(str(got["stdout"])) == masked(output), f"{page} block {i}"
        else:
            assert program_failure(got) is None, f"{page} block {i}: {program_failure(got)}"
