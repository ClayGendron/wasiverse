"""The reference pages say what the code has. Each check reads a page's tables and prose and
compares them with what they describe: the Python package's public record, the command's help,
the error codes, the catalog, and the engine's defaults. A name the code gains and a page leaves
out fails here, and so does a name or a default a page keeps after the code changes it.

These read files alone: they import no `wasiverse` and need nothing built.
"""

from __future__ import annotations

import ast
import functools
import re
import tomllib
from dataclasses import dataclass, field

import pytest

from tests._fixtures import DOCS_DIR, REPO_ROOT

RECORD = REPO_ROOT / "tests" / "public_api.txt"
CLI_SOURCES = REPO_ROOT / "crates" / "wasiverse" / "src" / "cli"
NODE_ERRORS = REPO_ROOT / "crates" / "wasiverse-node" / "lib" / "errors.cjs"
RUST_ERRORS = REPO_ROOT / "crates" / "wasiverse" / "src" / "error.rs"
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
    # Each `Literal` type, with its words.
    words: dict[str, set[str]] = field(default_factory=dict)
    stats_keys: list[str] = field(default_factory=list)

    def names(self) -> set[str]:
        return (
            set(self.functions)
            | set(self.classes)
            | set(self.dataclasses)
            | self.exceptions
            | self.enums
            | self.constants
            | set(self.words)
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
        elif m := re.match(r"type (\w+) = Literal\[(.*?)\]", line):
            rec.words[m[1]] = set(re.findall(r"'([^']+)'", m[2]))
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
    for code in sorted((set(codes) | rust_codes()) - set(by_code)):
        found.append(f"error code not in the table: {code}")
    for code in sorted(set(by_code) - set(codes)):
        found.append(f"the table names a code no library has: {code}")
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

    # A row whose first cell is not one word alone stands for a case that carries text, or for
    # every value of `stopped`.
    stops = rec.words["StopReason"]
    for heading, want in (
        ("Every Value of `stopped`", stops),
        ("Why a Session Ends", rec.words["SessionEnd"] - stops),
    ):
        cells = [r[0].strip() for r in table_rows(section(text, heading)) if r]
        listed = {c.strip("`").strip('"') for c in cells if re.fullmatch(r"`[^`]+`", c)}
        for word in sorted(want - listed):
            found.append(f"{heading}: not in the table: {word}")
        if want is not stops:
            # The section holds the shutdown's own table too, which is checked with its pages.
            for word in sorted(listed - want - rec.words["ShutdownOutcome"]):
                found.append(f"{heading}: not in the code: {word}")
    return found


def test_the_results_page_names_every_error_and_stop_reason() -> None:
    path = DOCS_DIR / "results.md"
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    assert results_page_findings(text, record()) == []


# ---------------------------------------------------------------------------------------------
# The programs


def catalog_programs() -> list[dict[str, object]]:
    return list(tomllib.loads(CATALOG.read_text(encoding="utf-8"))["programs"])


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
    return found


def test_the_programs_page_is_the_catalogs() -> None:
    assert programs_page_findings(page("programs.md")) == []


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


def defaults_findings(sandbox: str) -> list[str]:
    """Each way the defaults in the sandbox page's limits tables and the code disagree."""
    found: list[str] = []
    rows = {r[0]: r for r in table_rows(section(sandbox, "Limits"))}
    for label, (path, name) in SANDBOX_DEFAULTS.items():
        want = constant(path, name)
        row = rows.get(label)
        if row is None:
            found.append(f"the limits table has no row for {label}")
        elif amount(row[-1]) != want:
            found.append(f"{label}: the page says {row[-1]}, and {name} is {want:g}")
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
    assert defaults_findings(page("sandbox.md")) == []


def test_the_protocol_page_states_the_codes_numbers() -> None:
    assert protocol_findings(page("tool-protocol.md")) == []


# ---------------------------------------------------------------------------------------------
# The three library pages: defaults, what `None` means, and the values a field can hold

OPTIONS_RS = REPO_ROOT / "crates" / "wasiverse" / "src" / "options.rs"
SNAPSHOT_RS = REPO_ROOT / "crates" / "wasiverse-core" / "src" / "snapshot.rs"

# The rows of the names table whose default a constant holds. A session's idle limit has a
# shorter name in the sandbox page's limits tables.
NAMES_DEFAULTS = {
    label: SANDBOX_DEFAULTS["A session's idle time" if "idle" in label else label]
    for label in (
        "Time",
        "Memory",
        "Output",
        "File calls",
        "Open files",
        "Tool requests",
        "A session's idle limit",
    )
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


def names_table_findings(sandbox: str) -> list[str]:
    """Each default or option name of the names table that is not the code's. The options
    tables of the library pages are held to the code on their own."""
    found: list[str] = []
    table = names_table(sandbox)
    for label, (path, name) in NAMES_DEFAULTS.items():
        row = table.get(label)
        if row is None:
            found.append(f"the names table has no row for {label}")
            continue
        if stated(row["Default"]) != constant(path, name):
            found.append(f"names table, {label}: {row['Default']}, and {name} differs")
        names = [rust_field(spans(row[c])[0]) for c in ("Python", "Node and Bun", "Rust")]
        if len(set(names)) != 1:
            found.append(f"names table, {label}: the libraries' names are {names}")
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


def quoted_values(sentence: str) -> set[str]:
    """Every string a sentence quotes inside a code span, such as `"code"`."""
    return {s.strip('"') for s in spans(sentence) if s.startswith('"') and s.endswith('"')}


def sentence_with(text: str, words: str) -> str:
    flat = " ".join(outside_fences(text))
    return next((s for s in re.split(r"(?<=[.|])\s+", flat) if words in s), "")


def value_set_findings(pages: dict[str, str], rec: Record) -> list[str]:
    """Each set of values a page gives for a field that is not the set the code writes."""
    found: list[str] = []
    made_from = set(re.findall(r'self\.origin\(image, "(\w+)"', SNAPSHOT_RS.read_text("utf-8")))
    outcomes = rec.words["ShutdownOutcome"]
    for page_name, words, want in (
        ("python.md", "`made_from` is", made_from),
        ("node.md", "`madeFrom` is", made_from),
        ("python.md", "`shutdown_outcome` says", outcomes),
        ("node.md", "`shutdownOutcome` says", outcomes),
    ):
        got = quoted_values(sentence_with(pages[page_name], words))
        if got != want:
            found.append(f"{page_name}: {words} {sorted(got)}, and the code gives {sorted(want)}")
    results = {
        s.strip('"')
        for r in table_rows(section(pages["results.md"], "When a Session Ends"))
        if r and r[0].startswith('`"')
        for s in spans(r[0])[:1]
    }
    if results != outcomes:
        found.append(f"results.md: shutdown_outcome {sorted(results)}, not {sorted(outcomes)}")
    for field_name, alias in (("at", "RefusedAt"), ("cause", "RefusedCause")):
        want = rec.words[alias]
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
            found.append(f"sandbox.md: {field_name} {sorted(got)}, not {sorted(want)}")
        # Any page that names one value, as "refused at `"exit"`", names one the record holds.
        for name in sorted(p.name for p in DOCS_DIR.glob("*.md")):
            text = pages.get(name) or page(name)
            said = rf'\b{field_name} `"([a-z-]+)"`'
            for value in re.findall(said, " ".join(outside_fences(text))):
                if value not in want:
                    found.append(f"{name}: {field_name} `{value}`, not {sorted(want)}")
    return found


def library_pages() -> dict[str, str]:
    names = ("sandbox.md", "python.md", "node.md", "rust.md", "results.md")
    return {n: page(n) for n in names}


def test_the_names_table_gives_the_codes_defaults() -> None:
    assert names_table_findings(page("sandbox.md")) == []


def test_each_page_gives_the_values_the_code_writes() -> None:
    assert value_set_findings(library_pages(), record()) == []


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
                    if struct == "SessionOptions" and field == "snapshot_timeout":
                        if stated(part) != snapshot_s:
                            found.append(f"{where}: {part}, and the code gives {snapshot_s:g}")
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
    # The limits whose `None` is a default and not "no limit", as each field's doc says, under
    # each page's name for them.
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


# ---------------------------------------------------------------------------------------------
# A mount served by handle: every request, its fields, and its answers

FILE_LAYER = CRATES / "wasiverse-wasi-p1" / "src"
NODE_TYPES = CRATES / "wasiverse-node" / "index.d.ts"
NODE_MOUNTS = CRATES / "wasiverse-node" / "lib" / "mounts.cjs"
PYTHON_TYPES = REPO_ROOT / "python" / "wasiverse" / "_types.py"
PYTHON_REQUESTS = CRATES / "wasiverse-py" / "src" / "convert.rs"

# How Node's types write each Rust type a request holds, and the names Python's methods are given
# for the fields whose values it spreads out. `dsync`, `rsync`, and `sync` reach no Python method.
NODE_SPELLINGS = {
    "MountId": "number",
    "FsHandle": "number",
    "u64": "number",
    "usize": "number",
    "bool": "boolean",
    "String": "string",
    "Vec<u8>": "Buffer",
    "Option<String>": "string | null",
    "Option<FsHandle>": "number | null",
    "OpenFlags": "OpenFlags",
    "FdFlags": "FdFlags",
    "TimeSpec": "TimeSpec",
    "AccessMode": '"ReadOnly" | "WriteOnly" | "ReadWrite"',
    "WriteTarget": '"Append" | { At: number }',
}
PYTHON_SPREAD = {
    ("Open", "open_flags"): ["create", "exclusive", "truncate"],
    ("Open", "fd_flags"): ["append"],
    ("SetFlags", "fd_flags"): ["append", "nonblock"],
    ("Write", "target"): ["append", "offset"],
}


def rust_body(source: str, name: str) -> str:
    """The body of the Rust struct or enum `name`, without its comments and attributes."""
    m = re.search(rf"^pub (?:struct|enum) {name} \{{\n(.*?)^\}}", source, re.M | re.S)
    assert m, f"the file layer has no {name}"
    return re.sub(r"^\s*(//|#\[).*\n", "", m[1], flags=re.M)


def rust_requests() -> dict[str, dict[str, str]]:
    """Each variant of `FsRequest`: its fields, each with its type."""
    body = rust_body((FILE_LAYER / "fs.rs").read_text(encoding="utf-8"), "FsRequest")
    return {
        m[1]: dict(re.findall(r"(\w+): ([^,{}\n]+?)\s*(?:,|$)", m[2], re.M))
        for m in re.finditer(r"^    (\w+) \{(.*?)\}", body, re.M | re.S)
    }


def node_requests() -> dict[str, dict[str, str]]:
    """Each member of Node's `FileRequest`: its fields, each with its type."""
    text = NODE_TYPES.read_text(encoding="utf-8")
    union = text[text.index("export type FileRequest =") :]
    union = " ".join(union[: union.index("/**")].split())
    found = {}
    for m in re.finditer(r"\{ (\w+): \{ (mount_id.*?);? \};? \}(?= \||;)", union):
        found[m[1]] = {
            field: kind.strip()
            for field, _, kind in (part.strip().partition(":") for part in m[2].split(";"))
        }
    return found


def python_methods() -> dict[str, list[str]]:
    """Each method of Python's `HandleFileProvider` and the parameters it is given."""
    tree = ast.parse(PYTHON_TYPES.read_text(encoding="utf-8"))
    protocol = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "HandleFileProvider"
    )
    return {
        f.name: [a.arg for a in f.args.args[1:]] + [a.arg for a in f.args.kwonlyargs]
        for f in protocol.body
        if isinstance(f, ast.FunctionDef)
    }


def python_name(request: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", request).lower()


def answers_by_request() -> dict[str, str]:
    """The variant of `FsReply` each request takes, as the Node library checks it."""
    text = NODE_MOUNTS.read_text(encoding="utf-8")
    unit = text[text.index("const UNIT_REPLIES") :]
    found = dict.fromkeys(re.findall(r'"(\w+)"', unit[: unit.index("]")]), "Unit")
    values = text[text.index("const VALUE_REPLIES") :]
    found.update(re.findall(r'(\w+): \["(\w+)"', values[: values.index("};")]))
    return {**found, "Write": "Written"}


def request_library_findings() -> list[str]:
    """Each way Node's types or Python's methods and dictionaries part from Rust's requests."""
    rust, node, methods = rust_requests(), node_requests(), python_methods()
    dictionaries = PYTHON_REQUESTS.read_text(encoding="utf-8")
    found = [
        f"Node's FileRequest and Rust's FsRequest differ in {name}"
        for name in sorted(set(rust) ^ set(node))
    ]
    for name, fields in rust.items():
        want = {field: NODE_SPELLINGS.get(kind, kind) for field, kind in fields.items()}
        if name in node and node[name] != want:
            found.append(f"Node's {name} is {node[name]}, not {want}")
        given = [f for f in fields if f != "mount_id"]
        spread = [n for f in given for n in PYTHON_SPREAD.get((name, f), [f])]
        method = python_name(name)
        if method in methods and sorted(methods[method]) != sorted(spread):
            found.append(f"Python's {method} takes {methods[method]}, not {spread}")
        found += [
            f"Python's dictionary has no {key}"
            for key in spread
            if f'd.set_item("{key}"' not in dictionaries
            and f'd.set_item(\n                "{key}"' not in dictionaries
        ]
    found += [
        f"Python's {method} answers no request"
        for method in sorted(set(methods) - {python_name(n) for n in rust})
    ]
    return found


def request_page_findings(text: str) -> list[str]:
    """Each way the requests page parts from the requests, methods, answers, and types."""
    rust, methods, answers = rust_requests(), python_methods(), answers_by_request()
    found = []
    rows = {r[0].strip("`"): r for r in table_rows(section(text, "Every Request"))}
    if list(rows) != list(rust):
        found.append(f"the page lists {list(rows)}, not {list(rust)}")
    for name, fields in rust.items():
        if (row := rows.get(name)) is None:
            continue
        want = [f for f in fields if f != "mount_id"]
        if re.findall(r"`(\w+)`", row[1]) != want:
            found.append(f"{name}: the page gives {row[1]}, not {want}")
        method = python_name(name)
        params = methods.get(method, ["request"])
        call = re.match(r"`(\w+)\((.*)\)`(, optional)?$", row[3])
        if (
            call is None
            or call[1] != method
            or [p for p in call[2].split(", ") if p != "*"] != params
            or (call[3] is None) != (method in methods)
        ):
            found.append(f"{name}: the page calls it {row[3]}, not {method}{params}")
        if row[4] != f"`{answers.get(name)}`":
            found.append(f"{name}: the page answers {row[4]}, not {answers.get(name)}")
    replies = re.findall(
        r"^    (\w+)", rust_body((FILE_LAYER / "fs.rs").read_text("utf-8"), "FsReply"), re.M
    )
    listed = [r[0].strip("`") for r in table_rows(section(text, "Every Answer"))]
    if listed != replies:
        found.append(f"the page lists the answers {listed}, not {replies}")
    source = "".join((FILE_LAYER / f).read_text("utf-8") for f in ("fs.rs", "types.rs"))
    types = {r[0].strip("`"): r[1] for r in table_rows(section(text, "The Values in Them"))}
    held = {k for fields in rust.values() for k in fields.values() if k not in {"MountId", "u64"}}
    for name in sorted(held & set(re.findall(r"pub (?:struct|enum) (\w+)", source)) - set(types)):
        found.append(f"the page has no row for {name}")
    for name, cell in types.items():
        want = re.findall(r"^    (?:pub )?(\w+)", rust_body(source, name), re.M)
        if re.findall(r"`(\w+)`", cell) != want:
            found.append(f"{name}: the page gives {cell}, not {want}")
    return found


def test_every_library_asks_a_provider_the_same_requests() -> None:
    assert len(rust_requests()) == 18
    assert request_library_findings() == []


def test_the_requests_page_lists_every_request_field_and_answer() -> None:
    assert request_page_findings(page("provider-requests.md")) == []


# ---------------------------------------------------------------------------------------------
# Each check still sees a wrong page


def _changed(name: str, old: str, new: str) -> str:
    text = page(name)
    assert old in text, (name, old)
    return text.replace(old, new)


def _with(name: str, old: str, new: str) -> dict[str, str]:
    return {**library_pages(), name: _changed(name, old, new)}


PLANTED = {
    "requests": lambda: request_page_findings(
        _changed(
            "provider-requests.md", "`handle`, `offset`, `max_bytes` |", "`handle`, `offset` |"
        )
    ),
    "answers": lambda: request_page_findings(
        _changed(
            "provider-requests.md",
            "`stat_handle(handle)` | `Stat`",
            "`stat_handle(handle)` | `Unit`",
        )
    ),
    "request-types": lambda: request_page_findings(
        _changed("provider-requests.md", "`Omit`, `Now`, `TimestampNs`", "`Omit`, `TimestampNs`")
    ),
    "python-names": lambda: python_page_findings(
        _changed("python.md", "`PoolExhausted`", "`Pool`"), record()
    ),
    "command-help": lambda: cli_page_findings(_changed("cli.md", "--max-fuel", "--fuel")),
    "results": lambda: results_page_findings(
        _changed("results.md", "| `PROTOCOL` |", "| `PROTO` |"), record()
    ),
    "programs": lambda: programs_page_findings(_changed("programs.md", "| 3.15.2 |", "| 3.15.1 |")),
    "store": lambda: store_page_findings(_changed("store.md", "WASIVERSE_STORE", "WASIVERSE_SHOP")),
    "limits": lambda: defaults_findings(_changed("sandbox.md", "| 10,000 |", "| 20,000 |")),
    "protocol": lambda: protocol_findings(
        _changed("tool-protocol.md", "4,096 characters", "4,000 characters")
    ),
    "names-table": lambda: names_table_findings(
        _changed("sandbox.md", "`max_open_files`", "`max_files`")
    ),
    "options-tables": lambda: every_default_findings(
        _with(
            "rust.md",
            "| `max_open_files` | Limit on files open at once | 1,024 |",
            "| `max_open_files` | Limit on files open at once | 2,048 |",
        )
    ),
    "none": lambda: none_clause_findings(
        _with(
            "node.md",
            "except `maxStagedBytes`, where it gives the default",
            "except `maxStagedBytes`, where it also means no limit",
        )
    ),
    "values": lambda: value_set_findings(
        _with("python.md", '`made_from` is `"session"`', '`made_from` is `"snapshot"`'), record()
    ),
}


@pytest.mark.parametrize("check", sorted(PLANTED))
def test_a_wrong_page_is_found(check: str) -> None:
    assert PLANTED[check]()
