"""The Python examples of the guide pages are code that runs. These pages teach a task from
start to end: an agent loop, a run that fails, the choice of a run or a session, a service in
production, a program's files, its limits, and the values and figures it returns. Each Python block runs as the page shows it, and what it prints is the page's output
block after it, with fuel counts masked.

A page's blocks run in order in one process. A block that starts with its own imports starts a
new script; a block that uses names an earlier one made goes on from it, as a reader would run
them. Each block is listed here with a digest of its text. A changed block fails the check that
reads the page until it is listed again, which is when it is run again.

The runs need the programs this tree builds and the staged Python set, and they are skipped
where those are absent.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests._fixtures import DOCS_DIR, REPO_ROOT
from tests.first_examples import require_programs
from tests.page_examples import (
    BLOCK_DRIVER,
    code_with_output,
    fingerprint,
    masked,
    program_failure,
    run_python,
)

DOCS = DOCS_DIR

NEW, AFTER = "new", "after"

# Each page's Python blocks in order: the digest of the block's text, whether it starts a new
# script or goes on from the one before, and why it is not run, when it is not.
PAGES: dict[str, list[tuple[str, str, str | None]]] = {
    "run-or-session.md": [
        ("d72ab50efbbe", NEW, None),
        ("f524b9167f81", AFTER, None),
        ("da7bbeebcdf2", AFTER, None),
        ("a5575280062f", AFTER, None),
        ("7844c3cb01b9", AFTER, None),
    ],
    "agent-loop.md": [
        ("82a8d3db3f3e", NEW, None),
        ("7ab75a42b99e", AFTER, None),
        ("9413673a197e", AFTER, None),
        ("3c634cd17cc2", AFTER, None),
        ("0524d262b415", AFTER, None),
        ("cf101d8bafaf", AFTER, None),
        ("cf101d8bafaf", AFTER, None),
        ("946160502a12", AFTER, None),
        ("75b000d1f6d9", AFTER, None),
        ("93d239bff780", AFTER, None),
        ("cf101d8bafaf", AFTER, None),
        ("a3c0d9465212", AFTER, None),
        ("3d1b2266c781", AFTER, None),
    ],
    "when-a-run-fails.md": [
        ("74c76d8aa8e4", NEW, None),
        ("284f01319c23", NEW, None),
        ("d2c89d1ee92a", NEW, None),
        ("8d992942d62b", NEW, None),
        ("3f2076af650c", NEW, None),
        ("316b84d0abcd", NEW, None),
    ],
    "files.md": [
        ("1daeefffdf03", NEW, None),
        ("427c399ceab3", NEW, None),
        ("dd8c4c5a8b01", NEW, None),
    ],
    "limits.md": [
        ("bda6d37f2cf7", NEW, None),
        ("1f6576053e8d", NEW, None),
    ],
    "values-and-figures.md": [
        ("6adacb12dd61", NEW, None),
        ("06ef4650bdd2", AFTER, None),
    ],
    "production.md": [
        ("fe026b7f9b7c", NEW, None),
        ("a52a9713028b", NEW, None),
        ("176d3e23eaca", NEW, None),
        ("fa363d92a0d3", AFTER, None),
        ("3db5c17fc2af", AFTER, None),
        ("d07904d038d9", AFTER, None),
        ("2e9337cdc98a", NEW, None),
        ("e9effb73af3d", AFTER, None),
    ],
}

# The programs each page's blocks run.
PROGRAMS: dict[str, tuple[str, ...]] = {
    "run-or-session.md": ("python",),
    "agent-loop.md": ("python",),
    "when-a-run-fails.md": ("python", "js", "perl"),
    "production.md": ("python", "jq"),
    "files.md": ("python",),
    "limits.md": ("python",),
    "values-and-figures.md": ("python",),
}


def page_blocks(page: str) -> list[tuple[str, str | None]]:
    return code_with_output((DOCS / page).read_text(encoding="utf-8"), "python")


def test_every_python_block_on_the_pages_is_listed() -> None:
    for page, listed in PAGES.items():
        found = [fingerprint(code) for code, _ in page_blocks(page)]
        assert found == [digest for digest, _, _ in listed], page


def test_every_block_not_run_says_why_and_has_no_output() -> None:
    for page, listed in PAGES.items():
        for (_, output), (_, _, why) in zip(page_blocks(page), listed, strict=True):
            if why is not None:
                assert why and output is None, page


def test_every_guide_page_is_in_the_nav() -> None:
    nav = (REPO_ROOT / "mkdocs.yml").read_text(encoding="utf-8")
    for page in PAGES:
        assert f": {page}\n" in nav, page


def run_page(page: str, tmp_path: Path) -> list[dict[str, str | None]]:
    """Run every block of `page` that is run, in order, and return what each printed."""
    work = tmp_path / "work"
    work.mkdir()
    plan = [
        {"name": f"{page} block {i + 1}", "code": code, "fresh": mode == NEW}
        for i, ((code, _), (_, mode, why)) in enumerate(
            zip(page_blocks(page), PAGES[page], strict=True)
        )
        if why is None
    ]
    done = run_python(tmp_path, PROGRAMS[page], BLOCK_DRIVER, json.dumps(plan).encode(), work)
    return json.loads(done.stdout)


@pytest.mark.parametrize("page", list(PAGES))
def test_each_block_prints_what_the_page_says(page: str, tmp_path: Path) -> None:
    require_programs(PROGRAMS[page])
    ran = iter(run_page(page, tmp_path))
    for i, ((_, output), (_, _, why)) in enumerate(
        zip(page_blocks(page), PAGES[page], strict=True)
    ):
        if why is not None:
            continue
        got = next(ran)
        assert got["error"] is None, f"{page} block {i + 1}:\n{got['error']}"
        if output is not None:
            assert masked(str(got["stdout"])) == masked(output), f"{page} block {i + 1}"
        else:
            assert program_failure(got) is None, f"{page} block {i + 1}: {program_failure(got)}"
