"""The Rust page's examples are code that runs. Each Rust block on the page is a file the crate
compiles, its example `rust_page` runs that file by name, and what it prints is the page's
output block. The page shows `Wasiverse::new()`, and the file writes
`Wasiverse::with_options(page_options())`, the same front door with a catalog the caller may
name. That one call is the only difference allowed.

The runs need the programs this tree builds and the staged Python set. Where the switch that
pins the catalog to the built programs is on, the examples run against that catalog.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from conformance.programs import catalog_for_built

from tests_wasiverse._fixtures import REPO_ROOT, TEST_CACHE_DIR
from tests_wasiverse._install import built_example, clean_env, serving
from tests_wasiverse.first_examples import missing_files
from tests_wasiverse.page_examples import blocks, code_with_output, masked, store_of

PAGE = REPO_ROOT / "docs" / "wasiverse" / "rust.md"
SOURCES = REPO_ROOT / "crates" / "wasiverse" / "examples" / "rust_page"
AS_SHOWN = "Wasiverse::new()"
AS_TESTED = "Wasiverse::with_options(page_options())"
# An example that fills its own options takes the rest from the page's options in place of the
# default ones.
REST_SHOWN = "..WasiverseOptions::default()"
REST_TESTED = "..page_options()"

# Each example by its file's name, in the page's order, with the programs it runs.
EXAMPLES = {
    "download_then_run": ("jq",),
    "standard_input": ("python",),
    "grants": ("python",),
    "mounts": ("python",),
    "tools": ("python",),
    "gate": ("python",),
    "sessions": ("python",),
    "results": ("python",),
    "figures": ("python",),
    "own_store": ("jq",),
    "error_codes": (),
}

# The files the grants example reads, under the folder it runs in.
GRANTED = {"data/sales.csv": "region,amount\neast,165\nwest,80\n"}


def as_shown(name: str) -> str:
    """The example's file as the page shows it."""
    source = (SOURCES / f"{name}.rs").read_text(encoding="utf-8")
    tested = source.count(AS_TESTED) + source.count(REST_TESTED)
    assert tested == 1, f"{name}.rs takes the page's options once, by {AS_TESTED} or {REST_TESTED}"
    return source.replace(AS_TESTED, AS_SHOWN).replace(REST_TESTED, REST_SHOWN)


def page_examples(text: str) -> list[tuple[str, str]]:
    """(code, output) of each Rust block on the page that an output block follows."""
    return [(code, out) for code, out in code_with_output(text, "rust") if out is not None]


def test_every_rust_block_on_the_page_is_a_tested_file() -> None:
    text = PAGE.read_text(encoding="utf-8")
    shown = [code for lang, code in blocks(text) if lang == "rust"]
    files = sorted(p.stem for p in SOURCES.glob("*.rs"))
    assert files == sorted(EXAMPLES), "each file under rust_page/ is one of EXAMPLES"
    assert shown == [as_shown(name) for name in EXAMPLES]
    assert len(page_examples(text)) == len(EXAMPLES), "each Rust block has its output"


def test_a_changed_block_is_caught() -> None:
    text = PAGE.read_text(encoding="utf-8")
    changed = text.replace("RunOptions::default()", "RunOptions::new()", 1)
    shown = [code for lang, code in blocks(changed) if lang == "rust"]
    assert shown != [as_shown(name) for name in EXAMPLES]


def test_the_example_runner_names_every_example() -> None:
    runner = (SOURCES.parent / "rust_page.rs").read_text(encoding="utf-8")
    for name in EXAMPLES:
        assert f'include!("rust_page/{name}.rs");' in runner, name
        assert f'"{name}" => {name}::run(),' in runner, name


@pytest.mark.parametrize("name", list(EXAMPLES))
def test_each_example_prints_what_the_page_says(name: str, tmp_path: Path) -> None:
    programs = EXAMPLES[name]
    missing = [f for program in programs for f in missing_files(program)]
    if missing:
        pytest.skip(f"not built or staged: {', '.join(missing)}")
    shown = dict(page_examples(PAGE.read_text(encoding="utf-8")))
    output = shown[as_shown(name)]
    catalog = catalog_for_built(tmp_path)
    store = store_of(tmp_path, programs, catalog)
    work = tmp_path / "work"
    for path, body in GRANTED.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(body, encoding="utf-8")
    (work / "out").mkdir()
    # the own-store example keeps its programs in `programs`, here the test's store
    (work / "programs").symlink_to(store, target_is_directory=True)
    exe = built_example("rust_page")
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
        assert masked(done.stdout.decode()) == masked(output)
        assert server.hits == 0
    if name == "grants":
        assert (work / "out" / "total.txt").read_text(encoding="utf-8") == "245"
    if name == "figures":
        assert (work / "sales.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


CRATE_SOURCES = REPO_ROOT / "crates" / "wasiverse" / "src"
# A row of the page's Types table that lists a type's members, and nothing else.
MEMBER_ROW = re.compile(r"^\| `(\w+)` \| ((?:`\w+`, )+and `\w+`) \|$", re.M)


def _without_comments_and_strings(source: str) -> str:
    """The source with comments and the text of string literals blanked, so braces balance."""
    source = re.sub(r"//[^\n]*", "", source)
    return re.sub(r'"(?:\\.|[^"\\])*"', '""', source)


def _members(type_name: str) -> set[str]:
    """The public methods of `type_name`'s own `impl` blocks and the public fields of its
    struct, in the crate's source."""
    found: set[str] = set()
    head = re.compile(
        rf"^(?:impl(?:<[^>]*>)? {type_name}\b[^{{;]*|pub struct {type_name}\b[^{{;]*)\{{", re.M
    )
    for path in CRATE_SOURCES.rglob("*.rs"):
        source = _without_comments_and_strings(path.read_text(encoding="utf-8"))
        for start in head.finditer(source):
            depth, at = 1, start.end()
            while depth:
                depth += {"{": 1, "}": -1}.get(source[at], 0)
                at += 1
            body = source[start.end() : at]
            found |= set(re.findall(r"^    pub fn (\w+)", body, re.M))
            found |= set(re.findall(r"^    pub (\w+):", body, re.M))
    return found


def test_each_member_the_types_table_lists_is_public_on_that_type() -> None:
    """A row of the Types table that lists a type's methods and fields names only ones a caller
    can reach on that type."""
    rows = MEMBER_ROW.findall(PAGE.read_text(encoding="utf-8"))
    assert {name for name, _ in rows} >= {"Session", "Completed", "Grant"}, rows
    missing = {
        name: sorted(set(re.findall(r"`(\w+)`", listed)) - _members(name)) for name, listed in rows
    }
    assert {name: gone for name, gone in missing.items() if gone} == {}
