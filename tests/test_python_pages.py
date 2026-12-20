"""The Python examples of the documentation pages are code that runs. Each Python block on these
pages runs as the page shows it, and what it prints is the page's output block after it, with
fuel counts masked.

A page's blocks run in order in one process. A block that starts with its own imports starts a
new script; a block that uses names an earlier one made goes on from it, as a reader would run
them. Each block is listed here with a digest of its text. A changed block fails the check that
reads the page until it is listed again, which is when it is run again.

The runs need the programs this tree builds and the staged Python set. Where the switch that
pins the catalog to the built programs is on, the library is given that catalog before the
first block runs, as the conformance suite gives it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests._fixtures import DOCS_DIR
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
    "index.md": [
        ("3646f3ab4ad9", NEW, None),
    ],
    "first-run.md": [
        ("69e7de4e1a8c", NEW, None),
        ("6aae01def74b", AFTER, None),
        ("051338b30594", AFTER, None),
        ("242e507840f5", AFTER, None),
        ("d8bdb35b53a0", AFTER, None),
    ],
    "python.md": [
        ("17bfc841c656", NEW, None),
        ("d873fbee57a5", AFTER, None),
        ("d706cd3f8aa2", NEW, None),
        ("f5ff185ccc73", NEW, None),
        ("9361f30e5b29", AFTER, None),
        ("05377d9c7294", NEW, None),
        ("0c57392e37ac", NEW, None),
        ("708bb892ebcc", NEW, None),
        ("670accec6d5a", AFTER, "it keeps programs in a folder on the reader's machine"),
    ],
    "python-packages.md": [
        ("7933af5f3d14", NEW, None),
        ("74df38b8d375", AFTER, None),
    ],
    "sandbox.md": [
        ("9cf661938be7", NEW, None),
        ("3f182fa3b807", NEW, None),
        ("4d4efdaef4e2", NEW, None),
        ("200d775309f8", NEW, None),
    ],
    "tools.md": [
        ("983a4f18ee4f", NEW, None),
        ("0368c856d401", AFTER, None),
        ("23974ed76749", AFTER, None),
        ("7aa50bf13b8d", AFTER, None),
    ],
    "sessions.md": [
        ("8f840fa8e15c", NEW, None),
        ("80b8d663fd66", NEW, None),
        ("af544a79712e", NEW, None),
        ("0131c8c91d1d", NEW, None),
        ("e1edc680d9ce", AFTER, None),
        ("22868c3c796d", AFTER, None),
        ("5ec2a704f1c6", NEW, None),
        ("8594d4619c9b", NEW, None),
    ],
}

# The programs each page's blocks run.
PROGRAMS: dict[str, tuple[str, ...]] = {
    "index.md": ("python",),
    "first-run.md": ("python",),
    "python.md": ("python", "jq"),
    "python-packages.md": ("python",),
    "sandbox.md": ("python",),
    "tools.md": ("python",),
    "sessions.md": ("python", "js", "perl"),
}

# The files a page's blocks read that no block of the page writes, under the folder they run in.
GIVEN: dict[str, dict[str, str]] = {
    "python.md": {"data/sales.csv": "region,amount\neast,165\nwest,80\n", "out/.keep": ""},
}


def page_blocks(page: str) -> list[tuple[str, str | None]]:
    return code_with_output((DOCS / page).read_text(encoding="utf-8"), "python")


def test_every_python_block_on_the_pages_is_listed() -> None:
    for page, listed in PAGES.items():
        found = [fingerprint(code) for code, _ in page_blocks(page)]
        assert found == [digest for digest, _, _ in listed], page


def test_a_changed_block_is_caught() -> None:
    code, _ = page_blocks("python.md")[0]
    assert fingerprint(code + "\n") != PAGES["python.md"][0][0]


def test_every_block_not_run_says_why_and_has_no_output() -> None:
    for page, listed in PAGES.items():
        for (_, output), (_, _, why) in zip(page_blocks(page), listed, strict=True):
            if why is not None:
                assert why and output is None, page


def run_page(page: str, tmp_path: Path) -> list[dict[str, str | None]]:
    """Run every block of `page` that is run, in order, and return what each printed."""
    work = tmp_path / "work"
    work.mkdir()
    for path, body in GIVEN.get(page, {}).items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(body, encoding="utf-8")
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
