"""The command page's examples are commands that run. Each shell block on the page runs as the
page shows it, under `bash -e`, with the command this tree builds first on the path, and what it
prints is the page's output block after it, with a run's measures masked. A block with no output
block must exit 0.

Each block is listed here with a digest of its text, the programs it runs, and whether it needs
a compiled-module cache of its own because its output counts what the run compiled. A changed
block fails the check that reads the page until it is listed again.

Where the switch that pins the catalog to the built programs is on, the command on the path
passes that catalog with `--catalog` to each subcommand that takes one.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from conformance.programs import catalog_for_built

from tests_wasiverse._fixtures import REPO_ROOT, TEST_CACHE_DIR
from tests_wasiverse._install import built_command, clean_env, serving
from tests_wasiverse.first_examples import require_programs
from tests_wasiverse.page_examples import code_with_output, fingerprint, masked, store_of

PAGE = REPO_ROOT / "docs" / "wasiverse" / "cli.md"

EVERY = ("python", "js", "perl", "jq", "awk", "utils", "sqlite3", "rg", "sed")

# Each shell block in order: its digest, the programs it runs, and whether it needs a cache of
# its own.
BLOCKS: list[tuple[str, tuple[str, ...], bool]] = [
    ("cc0a073bc28d", ("jq",), False),
    ("9a60f189fc34", ("python", "sed"), False),
    ("b28df55c42f0", ("jq",), True),
    ("9567d94038dc", EVERY, False),
    ("db60e99a6931", ("python", "jq"), False),
]

# The files the blocks read, under the folder they run in.
GIVEN = {"data/sales.csv": "region,amount\neast,165\n", "work/notes.txt": "a draft\n"}

# The subcommands that take a catalog of the caller's.
TAKE_A_CATALOG = ("run", "download", "catalog", "packages", "verify", "compile")

WRAPPER = """#!/bin/sh
case "$1" in
{cases}) sub="$1"; shift; exec {command} "" --catalog {catalog} "$@" ;;
*) exec {command} "$@" ;;
esac
"""


def shell_blocks() -> list[tuple[str, str | None]]:
    return code_with_output(PAGE.read_text(encoding="utf-8"), "sh")


def test_every_shell_block_on_the_page_is_listed() -> None:
    assert [fingerprint(code) for code, _ in shell_blocks()] == [b[0] for b in BLOCKS]


def test_a_changed_block_is_caught() -> None:
    code, _ = shell_blocks()[0]
    assert fingerprint(code.replace("41", "40")) != BLOCKS[0][0]


def command_folder(tmp_path: Path, catalog: Path | None) -> Path:
    """A folder whose `wasiverse` is this tree's command, given `catalog` when there is one."""
    command = built_command()
    if catalog is None:
        return command.parent
    folder = tmp_path / "bin"
    folder.mkdir()
    wrapper = folder / "wasiverse"
    wrapper.write_text(
        WRAPPER.format(cases="|".join(TAKE_A_CATALOG), command=command, catalog=catalog),
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return folder


@pytest.mark.parametrize("index", range(len(BLOCKS)))
def test_each_block_prints_what_the_page_says(index: int, tmp_path: Path) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not on the path")
    _, programs, own_cache = BLOCKS[index]
    require_programs(programs)
    code, output = shell_blocks()[index]
    catalog = catalog_for_built(tmp_path)
    store = store_of(tmp_path, programs, catalog)
    work = tmp_path / "work"
    for path, body in GIVEN.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(body, encoding="utf-8")
    cache = tmp_path / "cache" if own_cache else TEST_CACHE_DIR
    with serving() as server:
        env = clean_env(
            WASIVERSE_BASE_URL=server.url,
            WASIVERSE_STORE=str(store),
            WASIVERSE_CACHE=str(cache),
        )
        env["PATH"] = f"{command_folder(tmp_path, catalog)}{os.pathsep}{env.get('PATH', '')}"
        done = subprocess.run(
            [bash, "-e", "-c", code],
            env=env,
            capture_output=True,
            cwd=work,
            stdin=subprocess.DEVNULL,
        )
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        assert server.hits == 0, server.paths
    if output is not None:
        assert masked(done.stdout.decode()) == masked(output)
    if "--grant-writable ./work:/work" in code:
        assert (work / "work" / "notes.txt").read_text(encoding="utf-8") == "a final\n"
