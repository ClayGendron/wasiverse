"""The README's examples run through every library. The README shows its first program in
Python, Node, and Rust, and says the examples after it, written in Python, work in Node, Bun,
and Rust too. Each of those examples is a Python block on the README, a file under the Node
package's tests, and a file of the crate's example `readme_examples`. The Node and Rust files
are what a reader writes from the library's page with the README beside them, with public
names only. Each runs here, and what it prints is the README's output block.

The counts of instructions differ from run to run and each language pads and groups a number
its own way, so a count with its padding is one word in the comparison. A line's trailing
spaces are not shown on a page, so they are not compared. An example with no output block
builds a prompt, and the check prints that prompt and holds it to the Python library's. The
check adds the line that prints it to the Python and Node versions, and the Rust file, whose
prompt is local to its function, prints it itself.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from conformance.programs import catalog_for_built

from tests._fixtures import REPO_ROOT, TEST_CACHE_DIR, require_javascript
from tests._install import built_example, clean_env, serving
from tests.first_examples import require_programs
from tests.page_examples import code_with_output, masked, run_python, store_of

README = REPO_ROOT / "README.md"
PACKAGE = REPO_ROOT / "crates" / "wasiverse-node"
NODE_SOURCES = PACKAGE / "test" / "readme_examples"
NODE_RUNNER = PACKAGE / "test" / "node_page_run.mjs"
ADDON = PACKAGE / "wasiverse.node"
RUST_SOURCES = REPO_ROOT / "crates" / "wasiverse" / "examples" / "readme_examples"

# Each example by its file's name, in the README's order after the first program.
EXAMPLES = (
    "scientific_stack",
    "packages",
    "files_and_network",
    "limits",
    "tools",
    "sessions",
    "fork",
)
# The example whose block builds a prompt and prints nothing, by the name of that prompt.
PROMPTS = {"packages": "prompt"}
FILES_AFTER = {
    "files_and_network": {
        "out/report.txt": "done",
        "data/sales.csv": "region,amount\neast,120\n",
    }
}
COUNT = re.compile(r" *FUEL")


def readme_examples() -> list[tuple[str, str | None]]:
    """(code, output) of each Python block on the README after the first program."""
    return code_with_output(README.read_text(encoding="utf-8"), "python")[1:]


def expected_output(name: str) -> str | None:
    return dict(zip(EXAMPLES, (out for _, out in readme_examples()), strict=True))[name]


def compared(text: str) -> str:
    """`text` with each count of instructions, padding and all, as one word, and no line's
    trailing spaces."""
    lines = COUNT.sub("FUEL", masked(text)).splitlines()
    return "\n".join(line.rstrip() for line in lines)


def runtime(name: str) -> str:
    """The path of Node, or of Bun, which `WASIVERSE_BUN` may name, with the addon built."""
    return require_javascript(name)


def python_script(name: str) -> str:
    """The README's block for `name`, made whole: a block that goes on from an earlier one gets
    its import, and a prompt is printed."""
    code = dict(zip(EXAMPLES, (code for code, _ in readme_examples()), strict=True))[name]
    if "import wasiverse" not in code and "from wasiverse" not in code:
        code = "import wasiverse\n" + code
    if name in PROMPTS:
        code += f"\nprint({PROMPTS[name]})\n"
    return code


def _skip_unbuilt() -> None:
    require_programs(("python",))


def _want(name: str, tmp_path: Path) -> str:
    """What `name` must print: the README's output, or the Python library's prompt."""
    output = expected_output(name)
    if output is not None:
        return output
    work = tmp_path / "prompt" / "work"
    work.mkdir(parents=True)
    return run_python(
        tmp_path / "prompt", ("python",), python_script(name), b"", work
    ).stdout.decode()


def _judge(name: str, work: Path, got: str, want: str) -> None:
    assert compared(got) == compared(want)
    for path, body in FILES_AFTER.get(name, {}).items():
        assert (work / path).read_text(encoding="utf-8") == body, path


@pytest.mark.parametrize("name", EXAMPLES)
def test_python(name: str, tmp_path: Path) -> None:
    _skip_unbuilt()
    work = tmp_path / "work"
    work.mkdir()
    done = run_python(tmp_path, ("python",), python_script(name), b"", work)
    _judge(name, work, done.stdout.decode(), _want(name, tmp_path))


@pytest.mark.parametrize("surface", ["node", "bun"])
@pytest.mark.parametrize("name", EXAMPLES)
def test_node_and_bun(name: str, surface: str, tmp_path: Path) -> None:
    exe = runtime(surface)
    _skip_unbuilt()
    want = _want(name, tmp_path)
    catalog = catalog_for_built(tmp_path)
    store = store_of(tmp_path, ("python",), catalog)
    work = tmp_path / "work"
    (work / "node_modules").mkdir(parents=True)
    (work / "node_modules" / "wasiverse").symlink_to(PACKAGE, target_is_directory=True)
    source = (NODE_SOURCES / f"{name}.mjs").read_text(encoding="utf-8")
    if name in PROMPTS:
        source += f"console.log({PROMPTS[name]});\n"
    (work / "example.mjs").write_text(source, encoding="utf-8")
    argv = [exe, str(NODE_RUNNER), str(work / "example.mjs")]
    if catalog is not None:
        argv.append(str(catalog))
    with serving() as server:
        env = clean_env(
            WASIVERSE_BASE_URL=server.url,
            WASIVERSE_STORE=str(store),
            WASIVERSE_CACHE=str(TEST_CACHE_DIR),
        )
        done = subprocess.run(
            argv, env=env, capture_output=True, cwd=work, stdin=subprocess.DEVNULL
        )
        assert done.returncode == 0, done.stderr.decode()
        assert server.hits == 0
    _judge(name, work, done.stdout.decode(), want)


@pytest.mark.parametrize("name", EXAMPLES)
def test_rust(name: str, tmp_path: Path) -> None:
    _skip_unbuilt()
    catalog = catalog_for_built(tmp_path)
    store = store_of(tmp_path, ("python",), catalog)
    work = tmp_path / "work"
    work.mkdir()
    exe = built_example("readme_examples")
    with serving() as server:
        env = clean_env(
            WASIVERSE_BASE_URL=server.url,
            WASIVERSE_STORE=str(store),
            WASIVERSE_CACHE=str(TEST_CACHE_DIR),
        )
        if catalog is not None:
            env["WASIVERSE_PAGE_CATALOG"] = str(catalog)
        done = subprocess.run(
            [str(exe), name], env=env, capture_output=True, cwd=work, stdin=subprocess.DEVNULL
        )
        assert done.returncode == 0, done.stderr.decode()
        assert server.hits == 0
    _judge(name, work, done.stdout.decode(), _want(name, tmp_path))
