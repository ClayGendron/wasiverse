"""The Rust page's examples are code that runs. Each Rust block on the page is a file the crate
compiles, its example `rust_page` runs that file by name, and what it prints is the page's
output block. The page shows `Wasiverse::new()`, and the file writes
`Wasiverse::with_options(page_options())`, the same front door with a catalog the caller may
name. That one call is the only difference allowed.

The runs need the programs this tree builds and the staged Python set. Where the switch that
pins the catalog to the built programs is on, the examples run against that catalog.
"""

from __future__ import annotations

import functools
import re
import subprocess
from pathlib import Path

import pytest
from conformance.programs import catalog_for_built

from tests._fixtures import DOCS_DIR, REPO_ROOT, TEST_CACHE_DIR
from tests._install import built_example, clean_env, serving
from tests.first_examples import require_programs
from tests.page_examples import blocks, code_with_output, masked, store_of

PAGE = DOCS_DIR / "rust.md"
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
    "repeatable": ("python",),
    "mounts": ("python",),
    "tools": ("python",),
    "gate": ("python",),
    "sessions": ("python",),
    "many_calls": ("python",),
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


def run_example(example: str, args: list[str], programs: tuple[str, ...], tmp_path: Path) -> Path:
    """Run the crate's example `example` with `args` in a folder of its own, against a store that
    holds `programs`, with no request to any host. Returns the folder it ran in, with what it
    printed in `stdout.txt`."""
    catalog = catalog_for_built(tmp_path)
    store = store_of(tmp_path, programs, catalog)
    work = tmp_path / "work"
    for path, body in GRANTED.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_text(body, encoding="utf-8")
    (work / "out").mkdir()
    # the own-store example keeps its programs in `programs`, here the test's store
    (work / "programs").symlink_to(store, target_is_directory=True)
    exe = built_example(example)
    with serving() as server:
        env = clean_env(
            WASIVERSE_BASE_URL=server.url,
            WASIVERSE_STORE=str(store),
            WASIVERSE_CACHE=str(TEST_CACHE_DIR),
        )
        if catalog is not None:
            env["WASIVERSE_PAGE_CATALOG"] = str(catalog)
        done = subprocess.run(
            [str(exe), *args], env=env, capture_output=True, cwd=work, stdin=subprocess.DEVNULL
        )
        assert done.returncode == 0, done.stderr.decode()
        assert server.hits == 0
    (tmp_path / "stdout.txt").write_bytes(done.stdout)
    return work


@pytest.mark.parametrize("name", list(EXAMPLES))
def test_each_example_prints_what_the_page_says(name: str, tmp_path: Path) -> None:
    programs = EXAMPLES[name]
    require_programs(programs)
    shown = dict(page_examples(PAGE.read_text(encoding="utf-8")))
    output = shown[as_shown(name)]
    work = run_example("rust_page", [name], programs, tmp_path)
    printed = (tmp_path / "stdout.txt").read_text(encoding="utf-8")
    assert masked(printed) == masked(output)
    if name == "grants":
        assert (work / "out" / "total.txt").read_text(encoding="utf-8") == "245"
    if name == "figures":
        assert (work / "sales.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


# The two tutorials, each a page of its own with its examples under `rust_tutorials/`, by file
# name in the page's order. Each step of the first run is a whole program that runs alone. The
# agent loop's blocks are the parts of one program, which runs whole, and what it prints is
# each output block on the page in turn.
TUTORIALS = SOURCES.parent / "rust_tutorials"
FIRST_RUN = DOCS_DIR / "first-run-rust.md"
FIRST_RUN_STEPS = ["first_line", "folders", "refused", "fuel", "check"]
AGENT_LOOP = DOCS_DIR / "agent-loop-rust.md"
AGENT_LOOP_PARTS = [
    "tool_and_gate",
    "tell_the_model",
    "stand_in",
    "new_session",
    "reply",
    "first_turn",
    "turn_that_raises",
    "turn_that_runs_forever",
    "start_over",
    "turn_the_gate_denies",
    "close",
    "run_the_loop",
]
TUTORIAL_PAGES = {
    "first_run": (FIRST_RUN, FIRST_RUN_STEPS),
    "agent_loop": (AGENT_LOOP, AGENT_LOOP_PARTS),
}


def tutorial_part(page: str, name: str) -> str:
    """A tutorial's example file as its page shows it. A file takes the page's options at most
    once, where the page opens its front door."""
    source = (TUTORIALS / page / f"{name}.rs").read_text(encoding="utf-8")
    assert source.count(AS_TESTED) <= 1 and REST_TESTED not in source, name
    return source.replace(AS_TESTED, AS_SHOWN)


@pytest.mark.parametrize("page", list(TUTORIAL_PAGES))
def test_every_rust_block_on_a_tutorial_is_a_tested_file(page: str) -> None:
    path, names = TUTORIAL_PAGES[page]
    shown = [code for lang, code in blocks(path.read_text(encoding="utf-8")) if lang == "rust"]
    files = sorted(p.stem for p in (TUTORIALS / page).glob("*.rs"))
    assert files == sorted(names), f"each file under rust_tutorials/{page}/ is one of its parts"
    assert shown == [tutorial_part(page, name) for name in names]
    opened = sum(tutorial_part(page, name).count(AS_SHOWN) for name in names)
    assert opened == (len(names) if page == "first_run" else 1), "each program opens it once"


def test_each_first_run_step_has_its_output() -> None:
    text = FIRST_RUN.read_text(encoding="utf-8")
    assert len(page_examples(text)) == len(FIRST_RUN_STEPS)


def test_the_tutorial_runner_names_every_part() -> None:
    runner = TUTORIALS.with_suffix(".rs").read_text(encoding="utf-8")
    for page, (_, names) in TUTORIAL_PAGES.items():
        for name in names:
            assert f'include!("rust_tutorials/{page}/{name}.rs");' in runner, name
    for name in FIRST_RUN_STEPS:
        assert f'["first_run", "{name}"] => first_run::{name}::run(),' in runner, name


@pytest.mark.parametrize("name", FIRST_RUN_STEPS)
def test_each_first_run_step_prints_what_the_page_says(name: str, tmp_path: Path) -> None:
    require_programs(("python",))
    shown = dict(page_examples(FIRST_RUN.read_text(encoding="utf-8")))
    output = shown[tutorial_part("first_run", name)]
    work = run_example("rust_tutorials", ["first_run", name], ("python",), tmp_path)
    assert masked((tmp_path / "stdout.txt").read_text(encoding="utf-8")) == masked(output)
    if name == "folders":
        assert (work / "out" / "total.txt").read_text(encoding="utf-8") == "245"
    if name == "refused":
        assert (work / "data" / "sales.csv").read_text(encoding="utf-8") == GRANTED[
            "data/sales.csv"
        ]


def test_the_agent_loop_prints_what_the_page_says(tmp_path: Path) -> None:
    require_programs(("python",))
    outputs = [out for _, out in page_examples(AGENT_LOOP.read_text(encoding="utf-8"))]
    run_example("rust_tutorials", ["agent_loop"], ("python",), tmp_path)
    assert masked((tmp_path / "stdout.txt").read_text(encoding="utf-8")) == masked("".join(outputs))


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


# The crate's public names, read from its source, and the page's reference tables, read from the
# page. Each name the crate offers is in a table, and each name a table gives is the crate's.
LIB = CRATE_SOURCES / "lib.rs"
# The file layer's crate, whose types `lib.rs` names again.
P1_SOURCES = REPO_ROOT / "crates" / "wasiverse-wasi-p1" / "src"
# Attributes and then a public item at the head of a line: a `use` list, a module, or an item.
PUBLIC_ITEM = re.compile(
    r"^((?:#\[[^\n]*\]\n)*)pub (use|mod|struct|enum|trait|type|const|static|fn) ([^;{(<=:]+)",
    re.M,
)
# A comment, or a string or character literal, each found whole from its start.
LITERALS = re.compile(
    r'r(#*)"[\s\S]*?"\1|b?"(?:\\[\s\S]|[^"\\])*"|b?\'(?:\\(?:u\{\w+\}|[\s\S])|[^\'\\])\''
    r"|//[^\n]*|/\*[\s\S]*?\*/"
)
# A heading and the table rows under it, up to the next heading.
SECTION = re.compile(r"^#+ (.*)\n((?:(?!#).*\n?)*)", re.M)
OWN_TABLES = re.compile(r"^(Methods|Fields) of `(\w+)`$")


def _code_lines(source: str) -> str:
    """The source with comments, string and character literals, and blank lines gone, so braces
    balance."""

    def blank(token: re.Match[str]) -> str:
        return {"'": "' '", "/": ""}.get(token[0][0], '""')

    source = LITERALS.sub(blank, source)
    return "".join(line + "\n" for line in source.splitlines() if line.strip())


def _module_names(path: Path) -> tuple[set[str], set[str]]:
    """The public names a module's file offers, not hidden from the docs: every name its `pub use`
    lists give, and every item it declares. Also the modules among them."""
    names: set[str] = set()
    modules: set[str] = set()
    source = _code_lines(path.read_text(encoding="utf-8"))
    for item in PUBLIC_ITEM.finditer(source):
        attrs, kind, rest = item.groups()
        if "doc(hidden)" in attrs:
            continue
        if kind != "use":
            names.add(rest.split()[0])
            if kind == "mod":
                modules.add(rest.split()[0])
            continue
        listed = source[item.start(3) :].split(";", 1)[0]
        listed = listed.split("{", 1)[1].split("}", 1)[0] if "{" in listed else listed
        names |= {part.split("::")[-1].split(" as ")[-1].strip() for part in listed.split(",")}
    return names - {""}, modules


def crate_names() -> set[str]:
    """Every public name of the crate the docs show: each name at its root, and each of its
    public modules' names as `module::Name`, written at the root alone when the root offers it
    too."""
    names, modules = _module_names(LIB)
    found = names - modules
    for module in modules:
        path = CRATE_SOURCES / f"{module}.rs"
        inner, _ = _module_names(path if path.exists() else CRATE_SOURCES / module / "mod.rs")
        found |= {name if name in names else f"{module}::{name}" for name in inner}
    return found


@functools.cache
def _sources() -> tuple[str, ...]:
    """The code of every source file of the crate and its file layer."""
    paths = [*CRATE_SOURCES.rglob("*.rs"), *P1_SOURCES.rglob("*.rs")]
    return tuple(_code_lines(path.read_text(encoding="utf-8")) for path in paths)


def _bodies(type_name: str, heads: str) -> list[str]:
    """The bodies of the `{ ... }` blocks of the crate and its file layer that open with `heads`,
    a pattern that names `type_name`."""
    head = re.compile(rf"^(?:{heads.format(name=type_name)})[^{{;]*\{{", re.M)
    found = []
    for source in _sources():
        for start in head.finditer(source):
            depth, at = 1, start.end()
            while depth:
                depth += {"{": 1, "}": -1}.get(source[at], 0)
                at += 1
            found.append(source[start.end() : at])
    return found


def _shown(body: str, pattern: str) -> set[str]:
    """The names `pattern` finds at the body's first level, not hidden from the docs."""
    found = re.findall(rf"^((?:    #\[[^\n]*\]\n)*)    {pattern}", body, re.M)
    return {name for attrs, name in found if "doc(hidden)" not in attrs}


def public_fields(type_name: str) -> set[str]:
    """The public fields of the struct `type_name`, not hidden from the docs."""
    bodies = _bodies(type_name, r"pub struct {name}\b")
    return {name for body in bodies for name in _shown(body, r"pub (\w+):")}


def public_methods(type_name: str) -> set[str]:
    """The public methods of `type_name`'s own `impl` blocks, not hidden from the docs."""
    bodies = _bodies(type_name, r"impl(?:<[^>]*>)? {name}\b")
    return {name for body in bodies for name in _shown(body, r"pub fn (\w+)")}


def _member_names(type_name: str) -> set[str]:
    """What a path may name under `type_name`: its methods and fields, a trait's methods, and an
    enum's variants."""
    variants = {
        name
        for body in _bodies(type_name, r"pub enum {name}\b")
        for name in _shown(body, r"([A-Z]\w*)\b")
    }
    trait_fns = {
        name
        for body in _bodies(type_name, r"pub trait {name}\b")
        for name in _shown(body, r"fn (\w+)")
    }
    return public_fields(type_name) | public_methods(type_name) | variants | trait_fns


def page_tables(text: str) -> dict[str, list[list[str]]]:
    """The names in the first cell of each table row on the page, by the heading above the
    table. A header row and its rule are left out."""
    found: dict[str, list[list[str]]] = {}
    for heading, body in SECTION.findall(text):
        rows = [line for line in body.splitlines() if line.startswith("|")]
        cells = [row.split("|")[1] for row in rows[2:]]
        if cells:
            found.setdefault(heading.strip(), []).extend(re.findall(r"`([^`]+)`", c) for c in cells)
    return found


def _named(token: str) -> str:
    """The path a table's cell names, without the arguments a method shows."""
    return token.split("(", 1)[0].strip()


def _paths(text: str) -> list[str]:
    """Every path the first cells of the page's tables name, but for the tables of one type's
    own methods or fields, which name the type in their heading."""
    found = []
    for heading, rows in page_tables(text).items():
        own = OWN_TABLES.match(heading)
        found += [own[2]] if own else [_named(token) for row in rows for token in row]
    return found


def unnamed(text: str) -> list[str]:
    """The crate's public names that no table names, as itself or as the head of a path such as
    `Error::Invalid`."""
    named = set()
    for path in _paths(text):
        parts = path.split("::")
        named |= {"::".join(parts[: i + 1]) for i in range(len(parts))}
    return sorted(crate_names() - named)


def unknown(text: str) -> list[str]:
    """The paths the tables name that are not a public name of the crate, or a variant, method,
    or field of one."""
    names = crate_names()
    found = []
    for path in _paths(text):
        parts = path.split("::")
        head = next((i for i in range(len(parts), 0, -1) if "::".join(parts[:i]) in names), 0)
        if head == 0 or len(parts) - head > 1:
            found.append(path)
        elif head < len(parts) and parts[-1] not in _member_names(parts[head - 1]):
            found.append(path)
    return found


def test_the_reference_tables_name_every_public_name_of_the_crate() -> None:
    assert unnamed(PAGE.read_text(encoding="utf-8")) == []


def test_every_name_in_a_reference_table_is_the_crates() -> None:
    assert unknown(PAGE.read_text(encoding="utf-8")) == []


def test_a_wrong_or_missing_name_in_a_table_is_caught() -> None:
    text = PAGE.read_text(encoding="utf-8")
    assert unknown(text.replace("`Error::SessionBusy`", "`Error::SessionTaken`")) == [
        "Error::SessionTaken"
    ]
    assert unknown(text.replace("| `Catalog` |", "| `Catalogue` |")) == ["Catalogue"]
    assert "Catalog" in unnamed(text.replace("| `Catalog` |", "| `Catalogue` |"))


def test_the_methods_table_names_every_public_method_of_wasiverse() -> None:
    rows = page_tables(PAGE.read_text(encoding="utf-8"))["Methods of `Wasiverse`"]
    shown = {re.sub(r"^Wasiverse::", "", _named(token)) for row in rows for token in row}
    assert shown == public_methods("Wasiverse")


@pytest.mark.parametrize("options", ["RunOptions", "SessionOptions", "TurnOptions"])
def test_each_options_table_names_every_public_field(options: str) -> None:
    rows = page_tables(PAGE.read_text(encoding="utf-8")).get(f"Fields of `{options}`", [])
    assert {token for row in rows for token in row} == public_fields(options)
