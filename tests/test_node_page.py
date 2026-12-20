"""The Node page's examples are code that runs. Each JavaScript block on the page is a file
under the package's tests, which runs as the page shows it, under Node and under Bun, and what
it prints is the page's output block. The file and the block are the same text.

The runs need the addon, the programs this tree builds, and the staged Python set. Where the
switch that pins the catalog to the built programs is on, the examples run against that
catalog, which the runner gives every front door the example makes.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from conformance.programs import catalog_for_built

from tests._fixtures import DOCS_DIR, REPO_ROOT, TEST_CACHE_DIR, require_javascript
from tests._install import clean_env, serving
from tests.first_examples import require_programs
from tests.page_examples import blocks, code_with_output, masked, store_of

PAGE = DOCS_DIR / "node.md"
PACKAGE = REPO_ROOT / "crates" / "wasiverse-node"
SOURCES = PACKAGE / "test" / "node_page"
RUNNER = PACKAGE / "test" / "node_page_run.mjs"
ADDON = PACKAGE / "wasiverse.node"

# Each example by its file's name, in the page's order, with the programs it runs.
EXAMPLES = {
    "download_then_run": ("jq",),
    "standard_input": ("python",),
    "grants_and_limits": ("python",),
    "mounts": ("python",),
    "tools": ("python",),
    "results": ("python",),
    "sessions": ("js",),
    "make_snapshot": ("js",),
    "missing_folder": ("js",),
    "many_calls": ("python",),
    "run_wasm": (),
    "own_store": ("jq",),
    "errors": (),
}

# Each tutorial page, with the folder of its examples, each example by its file's name in the
# page's order, and the programs they run. A tutorial's examples build on each other, so they
# run one after another in one module, as a reader's script holds them.
LESSONS = {
    "first-run-node.md": (
        "first_run_node",
        ("first_line", "folders", "refused", "fuel", "check"),
        ("python",),
    ),
    "agent-loop-node.md": (
        "agent_loop_node",
        (
            "tool",
            "prompt",
            "model",
            "session",
            "reply",
            "first_turn",
            "raise",
            "limit",
            "ended",
            "restart",
            "denied",
            "record",
            "close",
        ),
        ("python",),
    ),
}

# The line the lesson's module prints after each example, so that each example's output is
# read apart from the next one's.
LESSON_MARK = "--- the end of one example ---"

# The files the grants example reads, under the folder it runs in.
GRANTED = {"data/sales.csv": "region,amount\neast,165\nwest,80\n"}

# The module the entry-point example starts at its export `greet`.
GREET_WAT = """
(module
  (import "wasi_snapshot_preview1" "fd_write"
    (func $fd_write (param i32 i32 i32 i32) (result i32)))
  (memory (export "memory") 1)
  (data (i32.const 16) "hello from greet\\n")
  (func (export "_start"))
  (func (export "greet")
    (i32.store (i32.const 0) (i32.const 16))
    (i32.store (i32.const 4) (i32.const 17))
    (drop (call $fd_write (i32.const 1) (i32.const 0) (i32.const 1) (i32.const 8)))))
"""


def source(name: str) -> str:
    return (SOURCES / f"{name}.mjs").read_text(encoding="utf-8")


def page_examples(text: str) -> list[tuple[str, str]]:
    """(code, output) of each JavaScript block on the page that an output block follows."""
    return [(code, out) for code, out in code_with_output(text, "js") if out is not None]


def runtime(name: str) -> str:
    """The path of Node, or of Bun, which `WASIVERSE_BUN` may name, with the addon built."""
    return require_javascript(name)


def test_every_javascript_block_on_the_page_is_a_tested_file() -> None:
    text = PAGE.read_text(encoding="utf-8")
    shown = [code for lang, code in blocks(text) if lang == "js"]
    files = sorted(p.stem for p in SOURCES.glob("*.mjs"))
    assert files == sorted(EXAMPLES), "each file under node_page/ is one of EXAMPLES"
    assert shown == [source(name) for name in EXAMPLES]
    assert len(page_examples(text)) == len(EXAMPLES), "each JavaScript block has its output"


def _exports() -> set[str]:
    """The names the package's types declare at the top level."""
    types = (PACKAGE / "index.d.ts").read_text(encoding="utf-8")
    declared = r"^export declare (?:const|function|class|enum) (\w+)"
    return set(re.findall(declared, types, re.M))


def test_the_names_in_the_constants_and_functions_tables_are_the_packages_exports() -> None:
    """The Constants and Functions tables name constants and functions of the package. Each
    row there begins with one of its exports."""
    text = PAGE.read_text(encoding="utf-8")
    named = []
    for header in ("| Constant | What it holds |", "| Function | What it does |"):
        table = text[text.index(header) :].split("\n\n", 1)[0]
        named += re.findall(r"^\| `(\w+)", table, re.M)
    assert len(named) >= 4, named
    assert sorted(set(named) - _exports()) == []


def test_a_changed_block_is_caught() -> None:
    text = PAGE.read_text(encoding="utf-8")
    changed = text.replace('runAsync("jq"', 'run("jq"', 1)
    shown = [code for lang, code in blocks(changed) if lang == "js"]
    assert shown != [source(name) for name in EXAMPLES]


def test_each_example_keeps_the_pages_voice() -> None:
    for i, name in enumerate(EXAMPLES):
        lines = source(name).splitlines()
        comments = [line.strip() for line in lines if line.strip().startswith("//")]
        assert all(len(line) < 90 for line in lines), name
        if i > 0:
            assert len(comments) <= 2, name
            for c in comments:
                assert c[3:4].islower() and not c.endswith("."), (name, c)


def _work(tmp_path: Path, store: Path) -> Path:
    """The folder an example runs in: the package as `wasiverse`, the granted files, the module
    of the entry-point example, and the store of the own-store example."""
    import wasmtime

    work = tmp_path / "work"
    (work / "node_modules").mkdir(parents=True)
    (work / "node_modules" / "wasiverse").symlink_to(PACKAGE, target_is_directory=True)
    for path, body in GRANTED.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(body, encoding="utf-8")
    (work / "out").mkdir()
    (work / "greet.wasm").write_bytes(wasmtime.wat2wasm(GREET_WAT))
    if store.is_dir():
        (work / "programs").symlink_to(store, target_is_directory=True)
    return work


@pytest.mark.parametrize("surface", ["node", "bun"])
@pytest.mark.parametrize("name", list(EXAMPLES))
def test_each_example_prints_what_the_page_says(name: str, surface: str, tmp_path: Path) -> None:
    exe = runtime(surface)
    programs = EXAMPLES[name]
    require_programs(programs)
    output = dict(page_examples(PAGE.read_text(encoding="utf-8")))[source(name)]
    catalog = catalog_for_built(tmp_path)
    store = store_of(tmp_path, programs, catalog)
    work = _work(tmp_path, store)
    shutil.copy(SOURCES / f"{name}.mjs", work / "example.mjs")
    argv = [exe, str(RUNNER), str(work / "example.mjs")]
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
        assert masked(done.stdout.decode()) == masked(output)
        assert server.hits == 0
    if name == "grants_and_limits":
        assert (work / "out" / "total.txt").read_text(encoding="utf-8") == "245"


def lesson_source(page: str, name: str) -> str:
    folder = LESSONS[page][0]
    return (PACKAGE / "test" / folder / f"{name}.mjs").read_text(encoding="utf-8")


def lesson_outputs(page: str) -> list[str]:
    """The output each JavaScript block on a tutorial page shows, or the empty text for a block
    that no output block follows, which must print nothing."""
    text = (DOCS_DIR / page).read_text(encoding="utf-8")
    return [out or "" for _, out in code_with_output(text, "js")]


@pytest.mark.parametrize("page", list(LESSONS))
def test_every_javascript_block_on_a_tutorial_is_a_tested_file(page: str) -> None:
    folder, names, _ = LESSONS[page]
    text = (DOCS_DIR / page).read_text(encoding="utf-8")
    shown = [code for lang, code in blocks(text) if lang == "js"]
    files = sorted(p.stem for p in (PACKAGE / "test" / folder).glob("*.mjs"))
    assert files == sorted(names), f"each file under {folder}/ is one of the lesson's"
    assert shown == [lesson_source(page, name) for name in names]


@pytest.mark.parametrize("page", list(LESSONS))
def test_each_tutorial_example_keeps_the_pages_voice(page: str) -> None:
    for name in LESSONS[page][1]:
        lines = lesson_source(page, name).splitlines()
        comments = [line.strip() for line in lines if line.strip().startswith("//")]
        assert all(len(line) < 90 for line in lines), name
        assert len(comments) <= 2, name
        for c in comments:
            assert c[3:4].islower() and not c.endswith("."), (name, c)


@pytest.mark.parametrize("surface", ["node", "bun"])
@pytest.mark.parametrize("page", list(LESSONS))
def test_each_tutorial_prints_what_its_page_says(page: str, surface: str, tmp_path: Path) -> None:
    """The lesson's examples run in order as one module, in an empty folder, and each prints
    the output its page shows after it."""
    exe = runtime(surface)
    _, names, programs = LESSONS[page]
    require_programs(programs)
    catalog = catalog_for_built(tmp_path)
    store = store_of(tmp_path, programs, catalog)
    work = tmp_path / "work"
    (work / "node_modules").mkdir(parents=True)
    (work / "node_modules" / "wasiverse").symlink_to(PACKAGE, target_is_directory=True)
    mark = f"console.log({LESSON_MARK!r});\n"
    (work / "lesson.mjs").write_text(
        "".join(lesson_source(page, name) + mark for name in names), encoding="utf-8"
    )
    argv = [exe, str(RUNNER), str(work / "lesson.mjs")]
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
        printed = done.stdout.decode().split(LESSON_MARK + "\n")
        assert printed[-1] == "", "the module prints nothing after its last example"
        assert len(printed[:-1]) == len(names)
        for name, got, shown in zip(names, printed[:-1], lesson_outputs(page), strict=True):
            assert masked(got) == masked(shown), name
        assert server.hits == 0
