"""The reference pages say what the code has. Each check reads a page's tables and prose and
compares them with the code they describe: the Python package's public record, the command's
help, and the catalog. No page is generated. A name the code gains and a page leaves out fails
here, and so does a name a page keeps after the code drops it.

These read files alone: they import no `wasiverse` and need nothing built.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field

from tests._fixtures import DOCS_DIR, REPO_ROOT

RECORD = REPO_ROOT / "tests" / "public_api.txt"
CLI_SOURCES = REPO_ROOT / "crates" / "wasiverse" / "src" / "cli"
CATALOG = REPO_ROOT / "manifests" / "artifacts.toml"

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
