"""The command page's examples are commands that run. Each shell block on the page runs as the
page shows it, under `bash -e`, with the command this tree builds first on the path, and what it
prints is the page's output block after it, with a run's measures masked. A block with no output
block must exit 0.

Each block is listed here, in the page's order, with the programs it runs and whether it needs a
compiled-module cache of its own because its output counts what the run compiled.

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

from tests._fixtures import DOCS_DIR, TEST_CACHE_DIR
from tests._install import built_command, clean_env, serving
from tests.first_examples import require_programs
from tests.page_examples import code_with_output, masked, store_of

PAGE = DOCS_DIR / "cli.md"

EVERY = ("python", "js", "perl", "jq", "awk", "utils", "sqlite3", "rg", "sed")

# Each shell block in order: the programs it runs, and whether it needs a cache of its own.
BLOCKS: list[tuple[tuple[str, ...], bool]] = [
    (("jq",), False),
    (("python", "sed"), False),
    (("jq",), True),
    (EVERY, False),
    (("python", "jq"), False),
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
    assert len(shell_blocks()) == len(BLOCKS)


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
    programs, own_cache = BLOCKS[index]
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
