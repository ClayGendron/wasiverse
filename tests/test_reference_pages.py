"""The reference pages say what the code has. Each check reads a page's tables and prose and
compares them with the code they describe: the Python package's public record, the command's
help, the error codes and stop reasons of the three libraries, and the catalog. No page is
generated. A name the code gains and a page leaves out fails here, and so does a name a page
keeps after the code drops it.

These read files alone: they import no `wasiverse` and need nothing built.
"""

from __future__ import annotations

import functools
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from tests._fixtures import DOCS_DIR, REPO_ROOT

RECORD = REPO_ROOT / "tests" / "public_api.txt"
CLI_SOURCES = REPO_ROOT / "crates" / "wasiverse" / "src" / "cli"
NODE_ERRORS = REPO_ROOT / "crates" / "wasiverse-node" / "lib" / "errors.cjs"
RUST_ERRORS = REPO_ROOT / "crates" / "wasiverse" / "src" / "error.rs"
CORE_ERRORS = REPO_ROOT / "crates" / "wasiverse-core" / "src" / "error.rs"
ENDINGS_RS = REPO_ROOT / "crates" / "wasiverse" / "src" / "endings.rs"
WORDS_RS = REPO_ROOT / "crates" / "wasiverse-wasi-p1" / "src" / "words.rs"
CATALOG = REPO_ROOT / "manifests" / "artifacts.toml"
PLATFORM = REPO_ROOT / "crates" / "wasiverse-core" / "src" / "platform"
FRONT_DOOR = REPO_ROOT / "crates" / "wasiverse" / "src" / "front_door.rs"

# Where a variable may be read: the engine and its libraries, and the install scripts.
VARIABLE_SOURCES = (
    *sorted((REPO_ROOT / "crates").glob("*/src/**/*.rs")),
    *sorted((REPO_ROOT / "crates" / "wasiverse-node" / "lib").glob("*.cjs")),
    REPO_ROOT / "crates" / "wasiverse-node" / "index.cjs",
    *sorted((REPO_ROOT / "python" / "wasiverse").glob("*.py")),
    REPO_ROOT / "release" / "install" / "install.sh",
    REPO_ROOT / "release" / "install" / "install.ps1",
)

# Names that look like variables and are not read from a caller's environment: the target the
# build bakes into the command, a warning's code, and a name the Windows install script sets and
# clears at once so that other programs reread the user's path.
NOT_VARIABLES = frozenset(
    {"WASIVERSE_BUILD_TARGET", "WASIVERSE_CACHE_NOT_USED", "WASIVERSE_INSTALL_PATH_CHANGED"}
)

# Python's own exceptions a page may name beside the package's.
BUILTIN_ERRORS = frozenset({"TypeError", "ValueError", "RuntimeError", "OSError"})

# A switch the command keeps for its own tests, which no page names.
UNLISTED_SWITCH = "--allow-unattested-test-manifest"

# Each subcommand, the file that holds its help, and the name of the help's constant.
SUBCOMMANDS = {
    "run": ("run.rs", "USAGE"),
    "download": ("download.rs", "USAGE"),
    "catalog": ("catalog.rs", "CATALOG_USAGE"),
    "manual": ("catalog.rs", "MANUAL_USAGE"),
    "packages": ("packages.rs", "USAGE"),
    "compile": ("compile.rs", "COMPILE_USAGE"),
    "verify": ("verify.rs", "VERIFY_USAGE"),
}

IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
FLAG = re.compile(r"--[a-z][a-z0-9-]*")


# ---------------------------------------------------------------------------------------------
# Reading a page


def page(name: str) -> str:
    return (DOCS_DIR / name).read_text(encoding="utf-8")


def outside_fences(text: str) -> list[str]:
    """The lines of `text` that are not inside a fenced block."""
    out, fenced = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            out.append(line)
    return out


def section(text: str, heading: str) -> list[str]:
    """The lines under the first heading whose words are `heading`, at any level, up to the next
    heading of the same level or higher. Empty when the page has no such heading."""
    lines = outside_fences(text)
    for i, line in enumerate(lines):
        m = re.match(r"^(#+) (.*)$", line)
        if m and m[2].strip() == heading:
            level = len(m[1])
            end = next(
                (
                    j
                    for j in range(i + 1, len(lines))
                    if (n := re.match(r"^(#+) ", lines[j])) and len(n[1]) <= level
                ),
                len(lines),
            )
            return lines[i + 1 : end]
    return []


def spans(text: str) -> list[str]:
    """The text of every code span, written with one backtick or two."""
    found = re.findall(r"``(.+?)``|`([^`\n]+)`", text)
    return [a or b for a, b in found]


def span_words(text: str) -> set[str]:
    """Every identifier inside a code span of `text`."""
    return {w for s in spans(text) for w in IDENT.findall(s)}


def table_rows(lines: list[str]) -> list[list[str]]:
    """The cells of every table row in `lines`, each table's header and rule left out."""
    rows: list[list[str]] = []
    in_table = False
    seen = 0
    for line in lines:
        if line.startswith("|"):
            if not in_table:
                in_table, seen = True, 0
            seen += 1
            if seen > 2:
                rows.append([c.strip() for c in line.strip().strip("|").split("|")])
        else:
            in_table = False
    return rows


def first_cell_names(rows: list[list[str]]) -> list[str]:
    """The leading identifier of each code span in each row's first cell."""
    names = []
    for row in rows:
        for s in spans(row[0]):
            m = IDENT.search(s.removeprefix("wasiverse.tools.").removeprefix("wasiverse."))
            if m:
                names.append(m[0])
    return names


# ---------------------------------------------------------------------------------------------
# The Python package's public record


@dataclass
class Record:
    """What `public_api.txt` says each public name is."""

    functions: dict[str, list[str]] = field(default_factory=dict)
    classes: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    dataclasses: dict[str, list[str]] = field(default_factory=dict)
    exceptions: set[str] = field(default_factory=set)
    enums: set[str] = field(default_factory=set)
    constants: set[str] = field(default_factory=set)
    stats_keys: list[str] = field(default_factory=list)

    def names(self) -> set[str]:
        return (
            set(self.functions)
            | set(self.classes)
            | set(self.dataclasses)
            | self.exceptions
            | self.enums
            | self.constants
        )


def _params(signature: str) -> list[str]:
    """The parameter names of a recorded signature, without `*`, `**`, or `kw:`."""
    inner = signature[signature.index("(") + 1 : signature.rindex(")")]
    names = []
    for part in inner.split(", "):
        part = part.strip().lstrip("*").removeprefix("kw:")
        if part:
            names.append(part.split("=", 1)[0])
    return names


def record() -> Record:
    rec = Record()
    section_name = ""
    current_class = ""
    for raw in RECORD.read_text(encoding="utf-8").splitlines():
        if (
            raw.startswith(("module ", "distribution "))
            or raw.endswith(":")
            and not raw[0].isspace()
        ):
            section_name = raw
            current_class = ""
            continue
        line = raw.strip()
        if section_name == "stats_keys:":
            rec.stats_keys.append(line)
            continue
        if section_name.startswith("distribution"):
            continue
        if raw.startswith("    ") and current_class:
            if line.startswith(("def ", "async def ")):
                sig = line.split("def ", 1)[1]
                rec.classes[current_class][sig.split("(")[0]] = _params(sig)
            elif line.startswith("__init__("):
                rec.classes[current_class]["__init__"] = _params(line)
            continue
        current_class = ""
        if m := re.match(r"dataclass (\w+) \(\w+\): (.*)$", line):
            rec.dataclasses[m[1]] = [f.strip() for f in m[2].split(",")]
        elif m := re.match(r"exception (\w+)\(", line):
            rec.exceptions.add(m[1])
        elif m := re.match(r"enum (\w+)\(", line):
            rec.enums.add(m[1])
        elif m := re.match(r"class (\w+)$", line):
            current_class = m[1]
            rec.classes[m[1]] = {}
        elif m := re.match(r"(?:async )?def (\w+)(\(.*\))$", line):
            rec.functions[m[1]] = _params(m[1] + m[2])
        elif m := re.match(r"const (\w+) =", line):
            rec.constants.add(m[1])
    return rec


# The functions and methods whose keyword options a run, a session, or a turn takes.
OPTION_CARRIERS = (
    "run",
    "run_async",
    "run_wasm",
    "run_wasm_async",
    "open_session",
    "make_snapshot",
)


def python_options(rec: Record) -> set[str]:
    options: set[str] = set()
    for name in OPTION_CARRIERS:
        options.update(rec.functions[name])
    for method in ("run", "run_async"):
        options.update(rec.classes["Session"][method])
    return options - {"program", "args", "wasm", "code"}


def python_page_findings(text: str, rec: Record) -> list[str]:
    """Each way `python.md` and the public record disagree."""
    found: list[str] = []
    words = span_words(text)
    for name in sorted(rec.names()):
        if name not in words:
            found.append(f"public name not on the page: {name}")
    for name in sorted(python_options(rec) | set(rec.functions["tool"])):
        if name not in words:
            found.append(f"option not on the page: {name}")
    for name, params in rec.classes.items():
        for method in params:
            if method != "__init__" and method not in words:
                found.append(f"method not on the page: {name}.{method}")
    for key in rec.stats_keys:
        if key not in words:
            found.append(f"stats() key not on the page: {key}")

    types = table_rows(section(text, "Types")) + table_rows(section(text, "The Tools Module"))
    for name, fields in sorted(rec.dataclasses.items()):
        rows = [r for r in types if name in first_cell_names([r])]
        listed = {w for r in rows for cell in r for w in span_words(cell)}
        for f in fields:
            if f not in listed:
                found.append(f"field not in the Types table: {name}.{f}")

    errors = set(first_cell_names(table_rows(section(text, "Errors"))))
    for name in sorted(rec.exceptions - {"ToolError", "ToolDenied"}):
        if name not in errors:
            found.append(f"exception not in the Errors table: {name}")
    for name in sorted(errors - rec.exceptions - BUILTIN_ERRORS):
        found.append(f"the Errors table names what the package does not have: {name}")

    for name in first_cell_names(table_rows(section(text, "Functions"))):
        if name not in rec.functions:
            found.append(f"the Functions table names no public function: {name}")
    for name in first_cell_names(types):
        if name not in rec.names():
            found.append(f"the Types table names no public type: {name}")
    for name in first_cell_names(table_rows(section(text, "Options of a Run"))):
        if name not in python_options(rec):
            found.append(f"the options table names no option: {name}")
    return found


def test_the_python_page_names_every_public_name_and_no_other() -> None:
    assert python_page_findings(page("python.md"), record()) == []


def test_a_missing_python_name_is_found() -> None:
    rec = record()
    text = page("python.md").replace("`PoolExhausted`", "`Pool`")
    assert "public name not on the page: PoolExhausted" in python_page_findings(text, rec)


# ---------------------------------------------------------------------------------------------
# The command's help


def help_text(sub: str) -> str:
    """The help a subcommand prints, as its source holds it."""
    file, const = SUBCOMMANDS[sub]
    source = (CLI_SOURCES / file).read_text(encoding="utf-8")
    m = re.search(rf'const {const}: &str =\s*"((?:[^"\\]|\\.)*)"', source)
    assert m, f"{file} has no {const}"
    return m[1]


def help_flags(sub: str) -> set[str]:
    return set(FLAG.findall(help_text(sub))) - {UNLISTED_SWITCH}


def cli_section(text: str, sub: str) -> list[str]:
    """The lines of the command page's `##` section named for `sub`."""
    lines = outside_fences(text)
    for i, line in enumerate(lines):
        if line.startswith("## ") and re.search(rf"\b{sub}\b", line, re.I):
            end = next((j for j in range(i + 1, len(lines)) if lines[j].startswith("## ")), None)
            return lines[i + 1 : end]
    return []


def cli_page_findings(text: str) -> list[str]:
    """Each way the command page and the command's help disagree."""
    found: list[str] = []
    for sub in SUBCOMMANDS:
        lines = cli_section(text, sub)
        if not lines:
            found.append(f"no section for {sub}")
            continue
        shown = {f for s in spans("\n".join(lines)) for f in FLAG.findall(s)}
        for flag in sorted(help_flags(sub) - shown):
            found.append(f"{sub} {flag} is not on the page")
        for flag in sorted(shown - help_flags(sub) - {"--help"}):
            found.append(f"{sub} {flag} is on the page and not in the help")
    for flag in ("--help", "--version"):
        if f"`wasiverse {flag}`" not in text:
            found.append(f"wasiverse {flag} is not on the page")
    return found


def test_the_command_page_names_every_option_in_the_help() -> None:
    assert cli_page_findings(page("cli.md")) == []


def test_no_page_names_the_test_switch() -> None:
    named = [
        p.name for p in sorted(DOCS_DIR.glob("*.md")) if UNLISTED_SWITCH in p.read_text("utf-8")
    ]
    assert named == []


def test_the_help_is_read_whole() -> None:
    assert {"--grant", "--json", "--catalog", "--cpu-profile"} <= help_flags("run")
    assert help_flags("manual") == set()
    assert "--programs" in help_flags("verify")


# ---------------------------------------------------------------------------------------------
# Results and errors, in every library


def node_codes() -> dict[str, str]:
    """The Node package's error codes, by their short name."""
    text = NODE_ERRORS.read_text(encoding="utf-8")
    body = text[text.index("const ERROR_CODES") : text.index("});")]
    return dict(re.findall(r'^\s+(\w+): "(ERR_WASIVERSE_\w+)",$', body, re.M))


def rust_codes() -> set[str]:
    text = RUST_ERRORS.read_text(encoding="utf-8")
    body = text[text.index("pub fn code(&self)") :]
    body = body[: body.index("\n    }\n")]
    return set(re.findall(r'"([A-Z_]+)"', body))


def rust_variants() -> set[str]:
    text = RUST_ERRORS.read_text(encoding="utf-8")
    body = text[text.index("pub enum Error {") :]
    body = body[: body.index("\n}\n")]
    return set(re.findall(r"^    (\w+)\b", body, re.M))


def enum_words(path: Path, enum: str) -> set[str]:
    """The words the `words!` list gives an enum's cases, as Python and Node give them."""
    text = path.read_text(encoding="utf-8")
    body = text[text.index(f"words!({enum} {{") :]
    body = body[: body.index("})")]
    return set(re.findall(r'=> "([^"]+)"', body))


def stop_reasons() -> set[str]:
    """The reasons for a stop that are words, not a trap's text."""
    return enum_words(ENDINGS_RS, "StopReason")


def results_page_findings(text: str, rec: Record) -> list[str]:
    """Each way the results page and the three libraries disagree."""
    found: list[str] = []
    codes = node_codes()
    rows = table_rows(section(text, "Errors in Every Library"))
    if not rows:
        return ["no table under Errors in Every Library"]
    by_code: dict[str, list[str]] = {}
    for row in rows:
        names = spans(row[0])
        if len(row) < 5 or not names:
            found.append(f"a row with no code: {row[0]}")
            continue
        by_code[names[0]] = row
    for code in sorted(set(codes) - set(by_code)):
        found.append(f"error code not in the table: {code}")
    for code in sorted(set(by_code) - set(codes)):
        found.append(f"the table names a code no library has: {code}")
    for code in sorted(rust_codes() - set(codes)):
        found.append(f"a Rust code that Node does not have: {code}")
    variants = rust_variants()
    for code, row in sorted(by_code.items()):
        _, python, node, rust, _ = row[:5]
        if code in codes and f"`{codes[code]}`" not in node:
            found.append(f"{code}: the Node cell does not name {codes[code]}")
        for name in IDENT.findall(" ".join(spans(python))):
            if name not in rec.exceptions | BUILTIN_ERRORS:
                found.append(f"{code}: the Python cell names no exception: {name}")
        for name in re.findall(r"Error::(\w+)", rust):
            if name not in variants:
                found.append(f"{code}: the Rust cell names no variant: Error::{name}")

    stops = {
        s.strip('"')
        for r in table_rows(section(text, "Every Value of `stopped`"))
        for s in spans(r[0])[:1]
    }
    for reason in sorted(stop_reasons() - stops):
        found.append(f"a stop reason not in the table: {reason}")
    return found


def test_the_results_page_names_every_error_and_stop_reason() -> None:
    path = DOCS_DIR / "results.md"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    assert results_page_findings(text, record()) == []


def test_the_codes_are_read_whole() -> None:
    assert len(node_codes()) >= 19
    assert {"UNKNOWN_PROGRAM", "RUNTIME", "POOL_EXHAUSTED"} <= rust_codes()
    assert {"UnknownProgram", "Engine", "Io"} <= rust_variants()
    assert {"out of fuel", "timeout", "cancelled", "uncaught exception"} <= stop_reasons()


# ---------------------------------------------------------------------------------------------
# The programs


def catalog_programs() -> list[dict[str, object]]:
    return list(tomllib.loads(CATALOG.read_text(encoding="utf-8"))["programs"])


NUMBER_WORDS = {"nine": 9, "ten": 10, "eleven": 11, "twelve": 12}


def programs_page_findings(text: str) -> list[str]:
    """Each way the programs page and the catalog disagree."""
    found: list[str] = []
    lines = outside_fences(text)
    first = next(i for i, line in enumerate(lines) if line.startswith("## "))
    rows = table_rows(lines[:first])
    programs = catalog_programs()
    shown = [spans(r[0])[0] for r in rows if spans(r[0])]
    if shown != [str(p["name"]) for p in programs]:
        found.append(f"the table's programs are {shown}")
    for row, prog in zip(rows, programs, strict=False):
        aliases = sorted(str(a) for a in prog.get("aliases", []))
        listed = sorted(spans(row[1]))
        counted = re.match(r"(\d+) command names", row[1])
        if counted:
            if int(counted[1]) != len(aliases):
                found.append(f"{prog['name']}: {row[1]}, and the catalog has {len(aliases)}")
        elif listed != aliases:
            found.append(f"{prog['name']}: aliases {listed}, and the catalog has {aliases}")
        if row[3] != prog["version"]:
            found.append(f"{prog['name']}: version {row[3]}, and the catalog has {prog['version']}")
    m = re.search(r"wasiverse ships (\w+) programs", text)
    if not m or NUMBER_WORDS.get(m[1]) != len(programs):
        found.append(f"the count of programs is not {len(programs)}")
    names = sum(1 + len(p.get("aliases", [])) for p in programs)
    manuals = len({(p["name"], f) for p in programs for f in dict(p.get("manuals", {})).values()})
    m = re.search(r"The (\d+) names have (\d+) manuals", text)
    if not m or (int(m[1]), int(m[2])) != (names, manuals):
        found.append(f"the manuals sentence is not: The {names} names have {manuals} manuals")
    return found


def test_the_programs_page_is_the_catalogs() -> None:
    assert programs_page_findings(page("programs.md")) == []


def test_a_wrong_program_row_is_found() -> None:
    text = page("programs.md").replace("| 3.15.2 |", "| 3.15.1 |", 1)
    assert "python: version 3.15.1, and the catalog has 3.15.2" in programs_page_findings(text)


def test_a_missing_code_and_stop_reason_are_found() -> None:
    text = (DOCS_DIR / "results.md").read_text(encoding="utf-8")
    text = text.replace("| `PROTOCOL` |", "| `PROTO` |").replace('`"out of fuel"`', '`"no fuel"`')
    found = results_page_findings(text, record())
    assert "error code not in the table: PROTOCOL" in found
    assert "a stop reason not in the table: out of fuel" in found


# ---------------------------------------------------------------------------------------------
# The store, the cache, and the environment


def variables_read() -> set[str]:
    """Every `WASIVERSE_` name the code quotes or a script expands, error codes left out."""
    found: set[str] = set()
    pattern = re.compile(r"""(?:["'$]|\$\{|\$env:)(WASIVERSE_[A-Z][A-Z_]*)""")
    for path in VARIABLE_SOURCES:
        found.update(pattern.findall(path.read_text(encoding="utf-8")))
    return found - NOT_VARIABLES


def _joined(body: str) -> str:
    """The path a chain of `.join("...")` calls builds."""
    return "/".join(re.findall(r'\.join\("([^"]+)"\)', body))


def default_folders() -> dict[tuple[str, str], str]:
    """Each platform's default store and cache, below its home or its local app data."""
    posix = (PLATFORM / "posix.rs").read_text(encoding="utf-8")
    windows = (PLATFORM / "windows.rs").read_text(encoding="utf-8")
    folders = {}
    for kind, fn in (("store", "default_artifacts_dir"), ("cache", "default_cache_dir")):
        body = posix[posix.index(f"pub fn {fn}()") :]
        body = body[: body.index("\n}\n")]
        mac, linux = body.split('#[cfg(not(target_os = "macos"))]')
        folders[("macOS", kind)] = "~/" + _joined(mac)
        folders[("Linux", kind)] = "~/" + _joined(linux[linux.index("let home") :])
        body = windows[windows.index(f"pub fn {fn}()") :]
        body = body[: body.index("\n}\n")]
        folders[("Windows", kind)] = "%LOCALAPPDATA%/" + _joined(body)
    return folders


def store_page_findings(text: str) -> list[str]:
    """Each way the store page and the code disagree."""
    found: list[str] = []
    rows = table_rows(section(text, "Environment Variables"))
    named = {w for r in rows for s in spans(r[0]) for w in re.findall(r"WASIVERSE_\w+", s)}
    for name in sorted(variables_read() - named):
        found.append(f"a variable the code reads is not on the page: {name}")
    for name in sorted(named - variables_read()):
        found.append(f"the page names a variable no code reads: {name}")
    for (platform, kind), folder in sorted(default_folders().items()):
        lines = section(text, "The Store" if kind == "store" else "The Cache")
        header = next((line for line in lines if line.startswith("| |")), "")
        rows = table_rows(lines)
        columns = [c.strip() for c in header.strip().strip("|").split("|")]
        if platform not in columns or not rows:
            found.append(f"no {platform} column for the {kind}")
            continue
        shown = spans(rows[0][columns.index(platform)])
        if [s.replace("\\", "/") for s in shown] != [folder]:
            found.append(f"the {kind} on {platform} is {shown}, and the code has {folder}")
    rust = FRONT_DOOR.read_text(encoding="utf-8")
    for name in sorted(span_words(text) & {"default_store_folder", "default_cache_folder"}):
        if f"pub fn {name}(" not in rust:
            found.append(f"Rust has no {name}")
    for name in ("default_store_folder", "default_cache_folder", "on_cache_warning"):
        if f"pub fn {name}(" in rust and name not in span_words(text):
            found.append(f"Rust's {name} is not on the page")
    return found


def test_the_store_page_names_every_variable_and_folder() -> None:
    path = DOCS_DIR / "store.md"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    assert store_page_findings(text) == []


def test_the_folders_and_variables_are_read_whole() -> None:
    assert default_folders()[("Linux", "store")] == "~/.local/share/wasiverse/store"
    assert {"WASIVERSE_STORE", "WASIVERSE_CACHE", "WASIVERSE_INSTALL_DIR"} <= variables_read()
    assert not any(name.endswith("_RUNTIME") for name in variables_read())


# ---------------------------------------------------------------------------------------------
# The defaults, and the protocol's numbers

CRATES = REPO_ROOT / "crates"

# Each row of the sandbox page's limits tables, and the constant that holds its default.
SANDBOX_DEFAULTS = {
    "Time": ("wasiverse-core/src/config.rs", "DEFAULT_DEADLINE_S"),
    "Memory": ("wasiverse-core/src/config.rs", "DEFAULT_MEMORY_BYTES"),
    "Output": ("wasiverse-wasi-p1/src/output.rs", "DEFAULT_OUTPUT_BYTES"),
    "File calls": ("wasiverse-wasi-p1/src/types.rs", "DEFAULT_MAX_FILE_CALLS"),
    "Open files": ("wasiverse-wasi-p1/src/types.rs", "DEFAULT_MAX_OPEN_FILES"),
    "Tool requests": ("wasiverse/src/options.rs", "DEFAULT_TOOL_CALLS"),
    "Bytes of all tool requests": ("wasiverse/src/options.rs", "DEFAULT_TOOL_REQUEST_BYTES"),
    "Bytes in one tool request": ("wasiverse/src/tools/host.rs", "REQUEST_BYTES"),
    "Bytes in one tool answer": ("wasiverse/src/tools/host.rs", "RESPONSE_BYTES"),
    "A session's idle time": ("wasiverse-core/src/config.rs", "DEFAULT_SESSION_IDLE_S"),
}

# Each option of the Python page's table that has a default the engine holds.
PYTHON_DEFAULTS = {
    "timeout_s": "Time",
    "max_memory_bytes": "Memory",
    "max_output_bytes": "Output",
    "max_file_calls": "File calls",
    "max_open_files": "Open files",
    "max_tool_requests": "Tool requests",
    "max_tool_request_bytes": "Bytes of all tool requests",
}

# Each number the protocol page states, the constant that holds it, and the words around it.
PROTOCOL_NUMBERS = [
    ("wasiverse/src/tools/host.rs", "REQUEST_BYTES", "At most {}, judged from its length"),
    ("wasiverse/src/tools/host.rs", "RESPONSE_BYTES", "or an answer over {}"),
    ("wasiverse/src/tools/host.rs", "MESSAGE_CHARS", "A message is at most {} characters"),
    (
        "wasiverse/src/tools/host.rs",
        "RECORD_OUTCOMES",
        "`max_output_bytes` decoded bytes and {} records",
    ),
    ("wasiverse/src/tools/json.rs", "ECHO_CHARS", "is cut to {} characters first"),
    ("wasiverse/src/tools/json.rs", "NESTING", "Nested at most {} levels"),
    ("wasiverse/src/tools/schema.rs", "VALIDATION_STEPS", "A limit of {} steps per frame"),
    ("wasiverse/src/tools/schema.rs", "SAME_VALUE_CHAIN", "passes at most {} schema nodes"),
    ("wasiverse/src/tools/mod.rs", "PROTOCOL_VERSION", "The protocol's version is `{}`"),
    ("wasiverse/src/options.rs", "DEFAULT_TOOL_CALLS", "used up ({} by default)"),
]


def constant(path: str, name: str) -> float:
    """The value of a numeric constant, written as Rust writes it."""
    text = (CRATES / path).read_text(encoding="utf-8")
    m = re.search(rf"const {name}: \w+ = ([^;]+);", text)
    assert m, f"{path} has no {name}"
    expr = m[1].replace("_", "")
    assert re.fullmatch(r"[0-9.\s*<()+-]+", expr), expr
    return float(eval(expr))  # noqa: S307 - digits and operators alone, checked above


UNITS = {"GiB": 1 << 30, "MiB": 1 << 20, "KiB": 1 << 10, "seconds": 1, "": 1}


def amount(cell: str) -> float | None:
    """The number a cell states, in bytes or seconds, or `None` for a cell with none."""
    m = re.match(r"`?([0-9][0-9,.]*)`?\s*(GiB|MiB|KiB|seconds)?", cell.strip())
    if not m:
        return None
    return float(m[1].replace(",", "")) * UNITS[m[2] or ""]


def written(value: float) -> str:
    """A number as a page writes it: a size in MiB, or a count with commas."""
    if value >= 1 << 20 and value % (1 << 20) == 0:
        return f"{int(value) >> 20} MiB"
    return f"{int(value):,}"


def defaults_findings(sandbox: str, python: str) -> list[str]:
    """Each way the defaults on the sandbox and Python pages and the code disagree."""
    found: list[str] = []
    rows = {r[0]: r for r in table_rows(section(sandbox, "Limits"))}
    for label, (path, name) in SANDBOX_DEFAULTS.items():
        want = constant(path, name)
        row = rows.get(label)
        if row is None:
            found.append(f"the limits table has no row for {label}")
        elif amount(row[-1]) != want:
            found.append(f"{label}: the page says {row[-1]}, and {name} is {want:g}")
    options = {spans(r[0])[0]: r for r in table_rows(section(python, "Options of a Run"))}
    for option, label in PYTHON_DEFAULTS.items():
        path, name = SANDBOX_DEFAULTS[label]
        row = options.get(option)
        if row is None or amount(row[-1]) != constant(path, name):
            found.append(f"{option}: the Python page's default is not {name}")
    return found


def protocol_findings(text: str) -> list[str]:
    """Each number of the protocol page that its constant does not hold."""
    flat = " ".join(text.split())
    found = []
    for path, name, words in PROTOCOL_NUMBERS:
        if words.format(written(constant(path, name))) not in flat:
            found.append(f"{name} is not stated as: {words.format(written(constant(path, name)))}")
    return found


def test_the_defaults_on_the_pages_are_the_codes() -> None:
    assert defaults_findings(page("sandbox.md"), page("python.md")) == []


def test_the_protocol_page_states_the_codes_numbers() -> None:
    assert protocol_findings(page("tool-protocol.md")) == []


def test_a_wrong_default_and_number_are_found() -> None:
    sandbox = page("sandbox.md").replace("| 10,000 |", "| 20,000 |", 1)
    assert any(f.startswith("File calls:") for f in defaults_findings(sandbox, page("python.md")))
    protocol = page("tool-protocol.md").replace("4,096 characters", "4,000 characters")
    assert any("MESSAGE_CHARS" in f for f in protocol_findings(protocol))


# ---------------------------------------------------------------------------------------------
# The three library pages: defaults, what `None` means, and the values a field can hold

OPTIONS_RS = REPO_ROOT / "crates" / "wasiverse" / "src" / "options.rs"
SNAPSHOT_RS = REPO_ROOT / "crates" / "wasiverse-core" / "src" / "snapshot.rs"

# The rows of the names table whose default a constant holds. The table gives each library's
# name for the row, so each library page's default is held to the same constant.
NAMES_DEFAULTS = {
    "Time": SANDBOX_DEFAULTS["Time"],
    "Memory": SANDBOX_DEFAULTS["Memory"],
    "Output": SANDBOX_DEFAULTS["Output"],
    "File calls": SANDBOX_DEFAULTS["File calls"],
    "Open files": SANDBOX_DEFAULTS["Open files"],
    "Tool requests": SANDBOX_DEFAULTS["Tool requests"],
    "A session's idle limit": SANDBOX_DEFAULTS["A session's idle time"],
}

# Each library's column in the names table, its page, and the tables that list its options.
LIBRARIES = {
    "Python": ("python.md", ("Options of a Run",)),
    "Node and Bun": ("node.md", ("Options of a Run", "Options of a Session")),
    "Rust": ("rust.md", ("Fields of `RunOptions`", "Fields of `SessionOptions`")),
}

TIME_UNITS = {"minutes": 60.0, "seconds": 1.0}


def stated(cell: str, per_second: float = 1.0) -> float | None:
    """The first amount a cell or sentence states, in bytes, seconds, or a count. A time in
    milliseconds is divided by `per_second`. `None` when it states none."""
    m = re.search(r"`?([0-9][0-9,.]*)`?\s*(GiB|MiB|KiB|minutes|seconds)?", cell)
    if not m:
        return None
    value = float(m[1].replace(",", ""))
    unit = m[2] or ""
    if unit in TIME_UNITS:
        return value * TIME_UNITS[unit]
    return value * UNITS.get(unit, 1) / per_second


def names_table(sandbox: str) -> dict[str, dict[str, str]]:
    """Each row of the names table: its label, then each column's cell by the column's title."""
    lines = section(sandbox, "The Same Names in Every Library")
    head = next(line for line in lines if line.startswith("|"))
    titles = [c.strip() for c in head.strip().strip("|").split("|")]
    return {r[0]: dict(zip(titles, r, strict=False)) for r in table_rows(lines)}


def option_rows(text: str, headings: tuple[str, ...]) -> dict[str, dict[str, str]]:
    """The rows of the tables under `headings`, each by every name its first cell gives, as
    its cells by their column's title."""
    rows: dict[str, dict[str, str]] = {}
    for heading in headings:
        titles: list[str] = []
        seen = 0
        for line in section(text, heading):
            if not line.startswith("|"):
                titles, seen = [], 0
                continue
            seen += 1
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if seen == 1:
                titles = cells
            elif seen > 2:
                for name in spans(cells[0]):
                    rows.setdefault(name, dict(zip(titles, cells, strict=False)))
    return rows


def library_defaults_findings(pages: dict[str, str]) -> list[str]:
    """Each default on the names table or a library page that is not the code's."""
    found: list[str] = []
    table = names_table(pages["sandbox.md"])
    for label, (path, name) in NAMES_DEFAULTS.items():
        want = constant(path, name)
        row = table.get(label)
        if row is None:
            found.append(f"the names table has no row for {label}")
            continue
        if stated(row["Default"]) != want:
            found.append(f"names table, {label}: {row['Default']}, and {name} is {want:g}")
        for library, (page_name, headings) in LIBRARIES.items():
            cell = row[library]
            option = spans(cell)[0]
            per_second = 1000.0 if "milliseconds" in cell else 1.0
            options = option_rows(pages[page_name], headings)
            if option in options:
                cell_default = options[option].get("Default", "")
                if stated(cell_default, per_second) != want:
                    found.append(f"{page_name}, {option}: {cell_default}, not {name}")
                continue
            # An option no table lists is stated in a sentence that names it.
            flat = " ".join(outside_fences(pages[page_name]))
            said = [
                s for s in re.split(r"(?<=[.!?])\s+", flat) if f"`{option}`" in s and "default" in s
            ]
            if not any(stated(s[s.index(f"`{option}`") :], per_second) == want for s in said):
                found.append(f"{page_name} states no default of {option} that is {name}")
    return found


def doc_comment(text: str, field_name: str) -> str:
    """The doc comment above the first field `field_name` of a struct in `text`."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.match(rf"\s*pub {field_name}:", line):
            doc = []
            j = i - 1
            while j >= 0 and lines[j].strip().startswith("///"):
                doc.insert(0, lines[j].strip().removeprefix("///").strip())
                j -= 1
            return " ".join(doc)
    raise AssertionError(f"no field {field_name}")


def struct_fields(text: str, struct: str) -> dict[str, str]:
    """Each public field of `struct`, with its type."""
    body = text.split(f"pub struct {struct} {{", 1)[1].split("\n}", 1)[0]
    return dict(re.findall(r"^\s*pub (\w+): ([^\n]+),$", body, re.M))


def none_findings(pages: dict[str, str]) -> list[str]:
    """Each place a page says what `None` means for a limit and the code means another thing."""
    code = OPTIONS_RS.read_text(encoding="utf-8")
    run = struct_fields(code, "RunOptions")
    # A run's limits whose `None` is a default and not "no limit", as each field's doc says.
    not_unbounded = sorted(
        f
        for f, kind in run.items()
        if kind.startswith("Option<") and "is never" in doc_comment(code, f)
    )
    nested = {
        s: sorted(
            f for f, kind in struct_fields(code, s).items() if kind.startswith("Option<Option<")
        )
        for s in ("SessionOptions", "TurnOptions")
    }
    found: list[str] = []
    rust = " ".join(outside_fences(pages["rust.md"]))
    sentence = next(
        (s for s in re.split(r"(?<=\.)\s+", rust) if "set to `None` has no limit" in s), ""
    )
    for f in not_unbounded:
        if f"apart from `{f}`" not in sentence and f"`{f}`" not in sentence:
            found.append(f"rust.md says `None` has no limit and names no exception for {f}")
    session_rows = option_rows(pages["rust.md"], ("Fields of `SessionOptions`",))
    for f in nested["SessionOptions"]:
        cell = " ".join(session_rows.get(f, {}).values())
        if "`None` takes the default" not in cell or "`Some(None)` lifts it" not in cell:
            found.append(f"rust.md does not say what `None` and `Some(None)` mean for {f}")
    turn = " ".join(section(pages["rust.md"], "Fields of `TurnOptions`"))
    if nested["TurnOptions"] and not (
        "Option<Option<_>>" in turn and "`None` takes the session's" in turn
    ):
        found.append("rust.md does not say what `None` means for a turn's limits")
    sandbox = " ".join(outside_fences(pages["sandbox.md"]))
    said = next((s for s in re.split(r"(?<=\.)\s+", sandbox) if "In Rust, a run's limit" in s), "")
    for f in not_unbounded:
        if f"`{f}`" not in said:
            found.append(f"sandbox.md names no exception for {f}")
    # The same exception under each library's name, from the names table.
    table = names_table(pages["sandbox.md"])
    by_rust = {spans(r["Rust"])[0]: r for r in table.values() if spans(r["Rust"])}
    for f in not_unbounded:
        row = by_rust.get(f)
        if row is None:
            found.append(f"the names table has no row for {f}")
            continue
        py, node = spans(row["Python"])[0], spans(row["Node and Bun"])[0]
        py_row = option_rows(pages["python.md"], LIBRARIES["Python"][1]).get(py, {})
        if "`None` gives the default" not in " ".join(py_row.values()):
            found.append(f"python.md does not say `None` gives {py} its default")
        node_text = " ".join(outside_fences(pages["node.md"]))
        if f"`null` means no limit for the limits above, except `{node}`" not in node_text:
            found.append(f"node.md does not name {node} as the limit whose `null` is its default")
    return found


def quoted_values(sentence: str) -> set[str]:
    """Every string a sentence quotes inside a code span, such as `"code"`."""
    return {s.strip('"') for s in spans(sentence) if s.startswith('"') and s.endswith('"')}


def sentence_with(text: str, words: str) -> str:
    flat = " ".join(outside_fences(text))
    return next((s for s in re.split(r"(?<=[.|])\s+", flat) if words in s), "")


def value_set_findings(pages: dict[str, str]) -> list[str]:
    """Each set of values a page gives for a field that is not the set the code writes."""
    found: list[str] = []
    made_from = set(re.findall(r'self\.origin\(image, "(\w+)"', SNAPSHOT_RS.read_text("utf-8")))
    for page_name, name in (("python.md", "`made_from` is"), ("node.md", "`madeFrom` is")):
        got = quoted_values(sentence_with(pages[page_name], name))
        if got != made_from:
            found.append(
                f"{page_name}: {name} {sorted(got)}, and the engine writes {sorted(made_from)}"
            )
    outcomes = enum_words(ENDINGS_RS, "ShutdownOutcome")
    got = quoted_values(sentence_with(pages["node.md"], "`shutdownOutcome` says"))
    if got != outcomes:
        found.append(
            f"node.md: shutdownOutcome {sorted(got)}, and the code gives {sorted(outcomes)}"
        )
    results = {
        s.strip('"')
        for r in table_rows(section(pages["results.md"], "When a Session Ends"))
        if r and r[0].startswith('`"')
        for s in spans(r[0])[:1]
    }
    if results != outcomes:
        found.append(
            f"results.md: shutdown_outcome {sorted(results)}, and the code gives {sorted(outcomes)}"
        )
    got = quoted_values(sentence_with(pages["python.md"], "`shutdown_outcome` says"))
    if got != outcomes:
        found.append(
            f"python.md: shutdown_outcome {sorted(got)}, and the code gives {sorted(outcomes)}"
        )
    for field_name, enum in (("at", "RefusedAt"), ("cause", "RefusedCause")):
        want = enum_words(WORDS_RS, enum)
        # The table on sandbox.md headed by the field's name lists each word in its first column.
        lines = outside_fences(pages["sandbox.md"])
        heads = [i for i, line in enumerate(lines) if line.startswith(f"| `{field_name}` |")]
        got = set()
        for i in heads[:1]:
            for line in lines[i + 2 :]:
                if not line.startswith("|"):
                    break
                got |= quoted_values(line.split("|")[1])
        if len(heads) != 1 or got != want:
            found.append(
                f"sandbox.md: {field_name} {sorted(got)}, and the record holds {sorted(want)}"
            )
        # Any page that names one value, as "refused at `"exit"`", names one the record holds.
        words = r"\bat" if field_name == "at" else r"\bcause"
        for name in sorted(p.name for p in DOCS_DIR.glob("*.md")):
            text = pages.get(name) or page(name)
            for value in re.findall(words + r' `"([a-z-]+)"`', " ".join(outside_fences(text))):
                if value not in want:
                    found.append(
                        f"{name}: {field_name} `{value}`, and the record holds {sorted(want)}"
                    )
    return found


def library_pages() -> dict[str, str]:
    names = ("sandbox.md", "python.md", "node.md", "rust.md", "results.md")
    return {n: page(n) for n in names}


def test_each_library_page_gives_the_codes_defaults() -> None:
    assert library_defaults_findings(library_pages()) == []


def test_each_page_says_what_none_means_as_the_code_does() -> None:
    assert none_findings(library_pages()) == []


def test_each_page_gives_the_values_the_code_writes() -> None:
    assert value_set_findings(library_pages()) == []


def test_a_wrong_default_none_or_value_set_is_found() -> None:
    pages = library_pages()
    node = pages["node.md"].replace("| 10,000 | yes | yes |", "| 20,000 | yes | yes |", 1)
    rust = pages["rust.md"].replace(
        "| `max_open_files` | Limit on files open at once | 1,024 |",
        "| `max_open_files` | Limit on files open at once | 2,048 |",
        1,
    )
    wrong = {**pages, "node.md": node, "rust.md": rust}
    found = library_defaults_findings(wrong)
    assert any("node.md, maxFileCalls" in f for f in found), found
    assert any("rust.md, max_open_files" in f for f in found), found
    rust = pages["rust.md"].replace(
        ", apart from `max_staged_bytes`, where `None` takes the default", ""
    )
    assert any("max_staged_bytes" in f for f in none_findings({**pages, "rust.md": rust}))
    python = pages["python.md"].replace('`made_from` is `"session"`', '`made_from` is `"snapshot"`')
    assert any("made_from" in f for f in value_set_findings({**pages, "python.md": python}))


# ---------------------------------------------------------------------------------------------
# Every default in every options table, held to the code

CONFIG_RS = CRATES / "wasiverse-core" / "src" / "config.rs"

# Each options table on a library page, and the Rust struct whose default its rows lower to.
OPTION_TABLES = {
    "python.md": (("Options of a Run", "RunOptions"),),
    "node.md": (
        ("Options of a Run", "RunOptions"),
        ("Options of a WebAssembly File", "RunOptions"),
        ("Options of a Session", "SessionOptions"),
        ("Options of a Turn", "TurnOptions"),
        ("Options of a Store", "WasiverseOptions"),
    ),
    "rust.md": (
        ("Fields of `RunOptions`", "RunOptions"),
        ("Fields of `SessionOptions`", "SessionOptions"),
        ("Fields of `TurnOptions`", "TurnOptions"),
    ),
}

# Options whose Rust field has another name than the option's own, once the unit is dropped.
RENAMED = {"signal": "cancel", "figures": "results", "disable_cache": "cache", "cache_dir": "cache"}

# Where a library writes a default of the code in words of its own: the field, the code's word,
# and the page's. Python and Node take `root=True` or a path, so no root is `False`. Their
# results and figures are switches, so `Results::Off` is `False`. Their determinism is an
# object left out, so the Rust default that fixes nothing is none. A cwd left unset is the
# sandbox's root, as the core reads it. A cache that is on is not disabled.
WRITTEN_AS = {
    ("root", "none"): {"false"},
    ("results", "off"): {"false"},
    ("determinism", "nothing"): {"none"},
    ("cwd", "none"): {"/"},
    ("cache", "default"): {"false", "default"},
}


def rust_sources() -> str:
    """Every Rust source of the crates, joined, to find a constant or an enum by name."""
    return "\n".join(p.read_text("utf-8") for p in sorted(CRATES.glob("*/src/**/*.rs")))


@functools.cache
def named_constant(name: str) -> float:
    """The value of the constant `name`, wherever in the crates it is defined."""
    for path in sorted(CRATES.glob("*/src/**/*.rs")):
        if re.search(rf"const {name}: ", path.read_text("utf-8")):
            return constant(str(path.relative_to(CRATES)), name)
    raise AssertionError(f"no constant {name}")


def default_variant(enum: str) -> str:
    """The variant an enum marks `#[default]`, as a word."""
    m = re.search(rf"pub enum {enum} \{{[^}}]*?#\[default\]\s*(\w+)", rust_sources())
    assert m, f"{enum} marks no default"
    return m[1].lower()


def default_exprs(code: str, struct: str) -> dict[str, str]:
    """Each field of `struct` with the expression its default gives it: the written `Default`,
    or for a derived one each field's type's own default."""
    m = re.search(rf"impl Default for {struct} \{{.*?Self \{{\n(.*?)\n\s*\}}\n\s*\}}", code, re.S)
    if m:
        # rustfmt wraps a long expression over lines inside its parentheses: rejoin it first.
        body = re.sub(r",?\s+\)", ")", re.sub(r"\(\s+", "(", m[1]))
        return dict(re.findall(r"^\s*(\w+): (.+),$", body, re.M))
    return {f: f"<{kind}>::default()" for f, kind in struct_fields(code, struct).items()}


def code_value(expr: str, core: dict[str, str]) -> tuple[str, object]:
    """What a default expression gives: ("n", a number in bytes, seconds, or a count) or
    ("w", a word). `core` is the engine's `Defaults`, by field."""
    expr = expr.strip()
    if expr == "None" or expr.startswith("<Option<"):
        return ("w", "none")
    if re.fullmatch(r"(Vec|BTreeMap|String)::new\(\)", expr) or expr.startswith("<Vec<"):
        return ("w", "none")
    if expr in ("false", "<bool>::default()"):
        return ("w", "false")
    if m := re.fullmatch(r"(?:Duration::from_secs_f64\()?d\.(\w+)\)?(?:\.map\(\S+\))?", expr):
        return code_value(core[m[1]], core)
    if m := re.fullmatch(r"Some\((?:\w+::)*(\w+)\)", expr):
        return ("n", named_constant(m[1]))
    if re.fullmatch(r"[A-Z][A-Z0-9_]+", expr):
        return ("n", named_constant(expr))
    if expr == "Determinism::default()":
        return ("w", "nothing")
    if m := re.fullmatch(r"<(\w+)>::default\(\)", expr):
        return ("w", default_variant(m[1]))
    if m := re.fullmatch(r"(?:crate::\w+::)?\w+::(\w+)", expr):
        return ("w", m[1].lower())
    raise AssertionError(f"a default this check cannot read: {expr}")


def page_value(cell: str, per_second: float) -> tuple[str, object] | None:
    """What a page's Default cell says, in the same terms as `code_value`, or `None` for a cell
    this check does not read."""
    c = cell.strip()
    word = c.strip("`").lower()
    if word in ("none", "empty"):
        return ("w", "none")
    if word in ("false", "/"):
        return ("w", word)
    if m := re.fullmatch(r'`"(\w+)"`', c):
        return ("w", m[1])
    if c.startswith("the head"):
        return ("w", "head")
    if c == "its command":
        return ("w", "command")
    if m := re.fullmatch(r"`Results::(\w+)`", c):
        return ("w", m[1].lower())
    if c == "changes nothing":
        return ("w", "nothing")
    if c == "the session's":
        return ("w", "session")
    if c == "the default cache":
        return ("w", "default")
    if (n := stated(c, per_second)) is not None:
        return ("n", n)
    return None


def rust_field(option: str) -> str:
    """The Rust field an option of any library lowers to."""
    snake = re.sub(r"(?<!^)([A-Z])", r"_\1", option).lower()
    snake = re.sub(r"_(s|ms)$", "", snake)
    return RENAMED.get(snake, snake)


def option_table(text: str, heading: str) -> list[tuple[list[str], dict[str, str]]]:
    """Each row of the tables under `heading`: the names its first cell gives, and its cells by
    their column's title."""
    out: list[tuple[list[str], dict[str, str]]] = []
    titles: list[str] = []
    seen = 0
    for line in section(text, heading):
        if not line.startswith("|"):
            titles, seen = [], 0
            continue
        seen += 1
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if seen == 1:
            titles = cells
        elif seen > 2:
            out.append((spans(cells[0]), dict(zip(titles, cells, strict=False))))
    return out


def every_default_findings(pages: dict[str, str]) -> list[str]:
    """Each Default cell of an options table on a library page that is not the code's."""
    code = OPTIONS_RS.read_text("utf-8") + FRONT_DOOR.read_text("utf-8")
    core = default_exprs(CONFIG_RS.read_text("utf-8"), "Defaults")
    staged_ceiling = constant("wasiverse/src/options.rs", "STAGED_CEILING")
    snapshot_s = float(
        re.search(r"SNAPSHOT_DEADLINE: Duration = Duration::from_secs\((\d+)\)", code)[1]
    )
    found: list[str] = []
    for page_name, tables in OPTION_TABLES.items():
        for heading, struct in tables:
            exprs = default_exprs(code, struct)
            fields = struct_fields(code, struct)
            rows = option_table(pages[page_name], heading)
            if not rows:
                found.append(f"{page_name} has no table under {heading}")
            for names, cells in rows:
                cell = cells.get("Default", "")
                parts = [p.strip() for p in cell.split(",")] if len(names) > 1 else [cell]
                for i, option in enumerate(names):
                    part = parts[i] if len(parts) == len(names) else cell
                    where = f"{page_name}, {heading}, {option}"
                    field = rust_field(option)
                    if field not in exprs:
                        found.append(f"{where}: {struct} has no field {field}")
                        continue
                    nested = fields.get(field, "").startswith("Option<Option<")
                    if part == "as in `RunOptions`":
                        run = default_exprs(code, "RunOptions")
                        if run.get(field) != exprs[field]:
                            found.append(f"{where}: the default is not RunOptions' own")
                        continue
                    if field == "max_staged_bytes":
                        memory = "maxMemoryBytes" if page_name == "node.md" else "max_memory_bytes"
                        if written(staged_ceiling) not in part or f"`{memory}`" not in part:
                            found.append(
                                f"{where}: {part}, and the code takes "
                                f"{written(staged_ceiling)} or the memory limit"
                            )
                        continue
                    if struct == "SessionOptions" and field == "timeout":
                        want = code_value(core["timeout_s"], core)[1]
                        if (
                            stated(part) != want
                            or f"{snapshot_s:g} seconds for `make_snapshot`" not in part
                        ):
                            found.append(
                                f"{where}: {part}, and the code gives {want:g} a turn "
                                f"and {snapshot_s:g} a snapshot"
                            )
                        continue
                    want = (
                        ("w", "session")
                        if nested and struct == "TurnOptions"
                        else code_value(exprs[field], core)
                    )
                    per_second = 1000.0 if option.endswith("Ms") else 1.0
                    got = page_value(part, per_second)
                    if got == want or (
                        want[0] == "w" and got and got[1] in WRITTEN_AS.get((field, want[1]), set())
                    ):
                        continue
                    if (
                        field == "store"
                        and "`$WASIVERSE_STORE`" in part
                        and "`$WASIVERSE_STORE`" in doc_comment(code, "store")
                    ):
                        continue
                    found.append(f"{where}: the page says {part!r}, and the code gives {want[1]}")
    # Defaults a page states in a sentence: the number after the option, before the next option.
    prose = (
        ("python.md", "idle_timeout_s", "SessionOptions"),
        ("python.md", "shutdown_timeout_s", "SessionOptions"),
    )
    for page_name, option, struct in prose:
        want = code_value(default_exprs(code, struct)[rust_field(option)], core)[1]
        flat = " ".join(outside_fences(pages[page_name]))
        said = []
        for m in re.finditer(rf"`{option}`", flat):
            window = re.split(r"`[a-z_]+`", flat[m.end() : m.end() + 300], maxsplit=1)[0]
            if n := re.search(r"([0-9][0-9,.]*)(?:\s*(seconds|minutes))? by default", window):
                said.append(float(n[1].replace(",", "")) * TIME_UNITS.get(n[2] or "seconds", 1.0))
        if not said or any(s != want for s in said):
            found.append(
                f"{page_name}: {option} is said to default to {said}, and the code gives {want:g}"
            )
    return found


def test_every_default_in_every_options_table_is_the_codes() -> None:
    assert every_default_findings(library_pages()) == []


# ---------------------------------------------------------------------------------------------
# What every sentence says `None` means, field by field

DEFAULT_CLAUSE = re.compile(r"(takes|gives) the default")


def none_clause_findings(pages: dict[str, str]) -> list[str]:
    """Each sentence or table cell that gives `None`, or Node's `null`, no limit for a field
    whose `None` is a default in the code."""
    code = OPTIONS_RS.read_text(encoding="utf-8")
    run = struct_fields(code, "RunOptions")
    not_unbounded = [
        f
        for f, kind in run.items()
        if kind.startswith("Option<") and "is never" in doc_comment(code, f)
    ]
    table = names_table(pages["sandbox.md"])
    by_rust = {spans(r["Rust"])[0]: r for r in table.values() if spans(r["Rust"])}
    names = {
        f: {
            "python.md": spans(by_rust[f]["Python"])[0],
            "node.md": spans(by_rust[f]["Node and Bun"])[0],
            "rust.md": f,
            "sandbox.md": f,
        }
        for f in not_unbounded
    }
    nested = {
        f
        for s in ("SessionOptions", "TurnOptions")
        for f, kind in struct_fields(code, s).items()
        if kind.startswith("Option<Option<")
    }
    found: list[str] = []
    for page_name in ("python.md", "node.md", "rust.md", "sandbox.md"):
        for line in outside_fences(pages[page_name]):
            if line.startswith("|"):
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                text = " ".join(cells[1:])
                if not re.search(r"`(None|null)`", text) or "no limit" not in text.replace(
                    "not no limit", ""
                ):
                    continue
                for option in spans(cells[0]):
                    field = rust_field(option)
                    if field in not_unbounded:
                        found.append(
                            f"{page_name}: the row of {option} gives `None` no limit, "
                            "and the code gives the default"
                        )
                    elif field in nested and page_name == "rust.md" and "Some(None)" not in text:
                        found.append(
                            f"{page_name}: the row of {option} gives `None` no limit, "
                            "and `None` there takes the default"
                        )
                continue
            for sentence in re.split(r"(?<=[.!?])\s+", line):
                if not re.search(r"`(None|null)`", sentence) or "no limit" not in sentence:
                    continue
                for f in not_unbounded:
                    name = names[f][page_name]
                    if f"`{name}`" not in sentence:
                        found.append(
                            f"{page_name}: “{sentence}” gives `None` no limit "
                            f"and names no exception for {name}"
                        )
                        continue
                    clause = re.split(r"[.;]", sentence.split(f"`{name}`", 1)[1])[0]
                    if "no limit" in clause or not DEFAULT_CLAUSE.search(clause):
                        found.append(
                            f"{page_name}: “{sentence}” does not say "
                            f"{name}'s `None` takes the default"
                        )
    return found


def test_every_sentence_on_none_says_what_the_code_does() -> None:
    assert none_clause_findings(library_pages()) == []


def test_the_blind_spots_of_the_first_checks_are_found() -> None:
    """The false sentences a second read found passing every check before these."""
    pages = library_pages()

    def changed(name: str, old: str, new: str) -> dict[str, str]:
        assert pages[name].count(old) == 1, (name, old)
        return {**pages, name: pages[name].replace(old, new)}

    defaults = [
        changed(
            "node.md",
            "take at a close. `null` gives the default | 5,000 |",
            "take at a close. `null` gives the default | 6,000 |",
        ),
        changed(
            "rust.md",
            "| `max_host_call_bytes` | Size limit of one request to `on_host_call` | 1 MiB |",
            "| `max_host_call_bytes` | Size limit of one request to `on_host_call` | 2 MiB |",
        ),
        changed(
            "python.md",
            "| `max_host_call_bytes` | Size limit of one request to `on_host_call` | 1 MiB |",
            "| `max_host_call_bytes` | Size limit of one request to `on_host_call` | 2 MiB |",
        ),
        changed(
            "rust.md",
            "| How long the program's own shutdown may take at a close | 5 seconds |",
            "| How long the program's own shutdown may take at a close | 9 seconds |",
        ),
        changed(
            "python.md", "at a close, 5 seconds by default.", "at a close, 9 seconds by default."
        ),
        changed(
            "node.md",
            "| 64 MiB, or `maxMemoryBytes` if smaller |",
            "| 32 MiB, or `maxMemoryBytes` if smaller |",
        ),
    ]
    for wrong in defaults:
        assert every_default_findings(wrong), "a wrong default passed"
    nones = [
        changed(
            "rust.md",
            "apart from `max_staged_bytes`, where `None` takes the default",
            "apart from `max_staged_bytes`, where `None` has no limit",
        ),
        changed(
            "node.md",
            "except `maxStagedBytes`, where it gives the default",
            "except `maxStagedBytes`, where it also means no limit",
        ),
        changed(
            "rust.md",
            "A limit set to `None` has no limit, apart from",
            "In a session, `None` means no limit. A limit set to `None` has no limit, apart from",
        ),
    ]
    for wrong in nones:
        assert none_clause_findings(wrong), "a wrong sentence on `None` passed"
    outcome = changed(
        "results.md", '| `"skipped"` | It did not run.', '| `"lost"` | It did not run.'
    )
    assert any("results.md" in f for f in value_set_findings(outcome))
    at = changed("results.md", 'refused at `"end"` with cause', 'refused at `"exit"` with cause')
    assert any("results.md: at" in f for f in value_set_findings(at))
