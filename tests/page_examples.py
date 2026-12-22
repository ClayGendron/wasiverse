"""What the checks that run a documentation page's examples share: the page's code blocks with
the output block after each, the mask that hides a fuel count, and a store holding this tree's
own build of the programs an example runs.

A fuel count varies a little from run to run. The pages show one, and no check reads it.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from conformance.programs import catalog_for_built, stage_argv

from tests._fixtures import GUESTS_DIR, TEST_CACHE_DIR
from tests._install import built_command, clean_env, serving
from tests.first_examples import command_env, stage

FENCE = re.compile(r"^( *)```(\S*)\s*$")

# A fuel count as the pages print it: a number of instructions, or of millions of them.
FUEL = re.compile(r"[\d.,_]+ (?:million instructions|fuel)")

# A run's measures as the command's JSON prints them, which vary as fuel does.
MEASURES = re.compile(r'"(fuel_used|peak_memory_bytes)": \d+')


def blocks(text: str) -> list[tuple[str, str]]:
    """(language, body) of every fenced block, in order. A block indented under a tab keeps its
    lines without the indent its fence has."""
    found = []
    lines = text.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        m = FENCE.match(lines[i])
        if not m:
            i += 1
            continue
        indent = len(m[1])
        body = []
        i += 1
        while i < len(lines) and lines[i].strip() != "```":
            body.append(lines[i][indent:] if lines[i].strip() else "\n")
            i += 1
        found.append((m[2], "".join(body)))
        i += 1
    return found


def code_with_output(text: str, lang: str) -> list[tuple[str, str | None]]:
    """(code, output) of each `lang` block, where the output is the `text` block right after it,
    or `None` when another block or none follows."""
    found = blocks(text)
    return [
        (code, found[i + 1][1] if i + 1 < len(found) and found[i + 1][0] == "text" else None)
        for i, (kind, code) in enumerate(found)
        if kind == lang
    ]


def masked(text: str) -> str:
    """`text` with each fuel count, and each measure of a run in JSON, replaced by one word."""
    return MEASURES.sub(r'"\1": N', FUEL.sub("FUEL", text))


def store_of(tmp_path: Path, programs: tuple[str, ...], catalog: Path | None) -> Path:
    """A store holding `programs` from this tree's build, pinned as `catalog` says, or as the
    built-in catalog does when it is `None`. Python's set is linked, under either."""
    store = tmp_path / "store"
    command = built_command()
    for program in programs:
        if catalog is None or program == "python":
            stage(command, store, program)
            continue
        argv = stage_argv(command, store, program, catalog)
        done = subprocess.run(
            argv, env=command_env(), capture_output=True, stdin=subprocess.DEVNULL
        )
        assert done.returncode == 0, done.stderr.decode()
    return store


# Gives the library the catalog at `path` in place of its own, for the process, as it reads
# its own and as its downloads check against.
PINNED = r"""
import types
from wasiverse import _artifacts as _a
_text = open({path!r}, encoding="utf-8").read()
_real = _a.process
_a.process = lambda: types.SimpleNamespace(
    load_native=lambda: types.SimpleNamespace(native_catalog_manifest_toml=lambda: _text)
)
_pinned = _a._parse_catalog()
_a.process = _real
_a._catalog = lambda: _pinned
import functools
from wasiverse import _download as _d
_d.fetch = functools.partial(_d.fetch, manifest={path!r})
"""

# Installs the programs other than Python from this tree's build, under the catalog in force.
INSTALL = r"""
import wasiverse as _w
_w.download({programs!r}, from_dir={guests!r})
"""


def run_offline(
    argv: list[str],
    store: Path,
    work: Path,
    *,
    stdin: bytes | None = None,
    cache: Path = TEST_CACHE_DIR,
    **variables: str,
) -> subprocess.CompletedProcess[bytes]:
    """Run `argv` in `work` against `store`, with a server in place of the releases that must get
    no request. It must exit cleanly."""
    with serving() as server:
        env = clean_env(
            WASIVERSE_BASE_URL=server.url,
            WASIVERSE_STORE=str(store),
            WASIVERSE_CACHE=str(cache),
            **variables,
        )
        done = subprocess.run(
            argv,
            env=env,
            capture_output=True,
            cwd=work,
            input=stdin,
            stdin=subprocess.DEVNULL if stdin is None else None,
        )
        assert done.returncode == 0, done.stderr.decode()[-2000:]
        assert server.hits == 0, server.paths
    return done


def run_python(
    tmp_path: Path, programs: tuple[str, ...], script: str, stdin: bytes, work: Path
) -> subprocess.CompletedProcess[bytes]:
    """Run `script` through this interpreter in `work`, with a store of `programs` and the
    catalog they are pinned under, and no download allowed. It must exit cleanly."""
    catalog = catalog_for_built(tmp_path)
    store = store_of(tmp_path, ("python",), catalog)
    prelude = "" if catalog is None else PINNED.format(path=str(catalog))
    others = [p for p in programs if p != "python"]
    if others:
        prelude += INSTALL.format(programs=others, guests=str(GUESTS_DIR))
    return run_offline([sys.executable, "-c", prelude + script], store, work, stdin=stdin)


# Runs a page's blocks in order in one process, each block's code read from standard input as a
# plan, and writes what each printed. A block that binds a new `done`, the name every example
# gives a run's result, also reports that run's exit status and the end of its standard error.
BLOCK_DRIVER = r"""
import contextlib, io, json, sys, traceback
plan = json.loads(sys.stdin.read())
results = []
ns = {}
for step in plan:
    if step["fresh"]:
        ns = {"__name__": "__main__"}
    out = io.StringIO()
    error = None
    before = ns.get("done")
    try:
        with contextlib.redirect_stdout(out):
            exec(compile(step["code"], step["name"], "exec"), ns)
    except BaseException:
        error = traceback.format_exc()
    done = ns.get("done")
    ran = done is not before and hasattr(done, "exit_code")
    results.append({
        "stdout": out.getvalue(),
        "error": error,
        "ran": ran,
        "exit_code": done.exit_code if ran else None,
        "stopped": done.stopped if ran else None,
        "stderr": done.stderr[-400:].decode(errors="replace") if ran else "",
    })
sys.__stdout__.write(json.dumps(results))
"""


def program_failure(got: dict[str, object]) -> str | None:
    """Why the run a block made failed inside the sandbox, or `None` when it exited 0 or the
    block made no run. A block whose page shows no output is held to this, since nothing else
    would see the program fail."""
    if not got.get("ran") or (got["exit_code"] == 0 and got["stopped"] is None):
        return None
    return f"exit {got['exit_code']}, stopped {got['stopped']!r}: {got['stderr']}"
