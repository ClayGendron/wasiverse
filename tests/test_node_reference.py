"""The Node page's reference tables say what the package's types declare. Each check reads the
page's tables and `index.d.ts`, and compares them. No page is generated. A name the package
gains and the page leaves out fails here, and so does a name the page keeps after the package
drops it, or a name the page gets wrong.

These read files alone, and need nothing built.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import pytest

from tests._fixtures import DOCS_DIR, REPO_ROOT

PAGE = DOCS_DIR / "node.md"
TYPES = REPO_ROOT / "crates" / "wasiverse-node" / "index.d.ts"

# Each options table, by the heading above it, with the interface it lists. A table whose
# interface extends the options of a run lists only the keys of its own.
OPTION_TABLES = {
    "Options of a Run": "RunOptions",
    "Options of a WebAssembly File": "WasmRunOptions",
    "Options of a Session": "SessionOptions",
    "Options of a Turn": "TurnOptions",
    "Options of a Store": "WasiverseOptions",
}
RUN_OPTIONS = "RunOptions"

# The columns of the run's table that mark the options a session and a WebAssembly file take.
TAKEN_BY = {"Session": "SessionOptions", "`runWasm`": "WasmRunOptions"}

# Types whose members a row need not list: the options a run and a session share, which the
# session column marks, and the codes, which the errors table lists.
MEMBERS_ELSEWHERE = {"CommonOptions", "ERROR_CODES"}

# Names of the language a row may mention beside the package's own.
LANGUAGE = {
    "null",
    "true",
    "false",
    "undefined",
    "Buffer",
    "BigInt",
    "Error",
    "AbortSignal",
    "Uint8Array",
    "Promise",
}

IDENT = re.compile(r"[A-Za-z_]\w*")
EXPORT = re.compile(r"^export (?:declare )?(const|function|class|interface|type) (\w+)", re.M)


# ---------------------------------------------------------------------------------------------
# Reading the types


@dataclass
class Declared:
    kind: str
    members: list[str] = field(default_factory=list)
    parent: str | None = None
    omitted: set[str] = field(default_factory=set)


def _body(text: str, start: int) -> str:
    """The text inside the brace that opens at or after `start`, up to its match."""
    i = text.index("{", start)
    depth = 0
    for j in range(i, len(text)):
        depth += {"{": 1, "}": -1}.get(text[j], 0)
        if depth == 0:
            return text[i + 1 : j]
    raise ValueError("unbalanced braces")


def _members(body: str) -> list[str]:
    """The name of each top-level member of a body, in order. A constructor is not a member."""
    statements, depth, current = [], 0, []
    for ch in body:
        if ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth -= 1
        if ch == ";" and depth == 0:
            statements.append("".join(current))
            current = []
        else:
            current.append(ch)
    statements.append("".join(current))
    names = []
    for s in statements:
        s = re.sub(r"^\s*(?:(?:readonly|static|private)\s+)*", "", s)
        if not s.strip() or s.startswith("constructor"):
            continue
        if s.startswith("["):
            names.append(s[: s.index("]") + 1])
            continue
        m = IDENT.match(s)
        assert m, s
        names.append(m[0])
    return names


def declared() -> dict[str, Declared]:
    """Every name `index.d.ts` exports, with the members of each interface, class, and
    constant object."""
    text = re.sub(r"/\*.*?\*/", "", TYPES.read_text(encoding="utf-8"), flags=re.S)
    found: dict[str, Declared] = {}
    for m in EXPORT.finditer(text):
        kind, name = m[1], m[2]
        d = Declared(kind)
        line = text[m.end() : text.index("\n", m.end())]
        if kind in ("interface", "class") or (kind == "const" and line.endswith("{")):
            d.members = _members(_body(text, m.end()))
            ext = re.search(r"extends (?:Omit<(\w+), ([^>]+)>|(\w+))", line)
            if ext:
                d.parent = ext[1] or ext[3]
                d.omitted = set(re.findall(r'"(\w+)"', ext[2] or ""))
        found[name] = d
    return found


def keys(name: str, types: dict[str, Declared]) -> set[str]:
    """Every key of an options interface, those it inherits included."""
    d = types[name]
    own = set(d.members)
    if d.parent in types:
        own |= keys(d.parent, types) - d.omitted
    return own


def error_codes() -> set[str]:
    text = TYPES.read_text(encoding="utf-8")
    union = text[
        text.index("export type ErrorCode") : text.index(";", text.index("export type ErrorCode"))
    ]
    return set(re.findall(r'"(ERR_WASIVERSE_\w+)"', union))


# ---------------------------------------------------------------------------------------------
# Reading the page


@dataclass
class Table:
    heading: str
    header: list[str]
    rows: list[list[str]]


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def tables() -> list[Table]:
    """Every table on the page, outside fenced blocks, with the heading it is under."""
    found, heading, fenced = [], "", False
    lines = PAGE.read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced and line.startswith("#"):
            heading = line.lstrip("#").strip()
        elif (
            not fenced
            and line.startswith("|")
            and i + 1 < len(lines)
            and lines[i + 1].startswith("|--")
        ):
            table = Table(heading, _cells(line), [])
            i += 2
            while i < len(lines) and lines[i].startswith("|"):
                table.rows.append(_cells(lines[i]))
                i += 1
            found.append(table)
            continue
        i += 1
    return found


def tables_headed(first: str) -> list[Table]:
    """The tables whose first column is headed `first`."""
    return [t for t in tables() if t.header[0] == first]


def spans(cell: str) -> list[str]:
    return re.findall(r"`([^`]+)`", cell)


def name_of(span: str) -> str | None:
    """The name a code span gives: a bare name, the method or function a call names, or a
    member keyed by a symbol. A value such as `"file"` or `{ code }` names nothing."""
    if re.fullmatch(r"\w*\[Symbol\.\w+\]\(.*\)", span):
        return span[span.index("[") : span.index("]") + 1]
    m = re.fullmatch(r"(?:new )?(?:\w+\.)*([A-Za-z_]\w*)(?:\(.*\))?", span)
    return m[1] if m else None


def first_names(table: Table) -> list[str]:
    """The name each row of a table gives in its first column."""
    names = []
    for row in table.rows:
        named = [name_of(s) for s in spans(row[0])]
        assert len(named) == 1 and named[0], f"{table.heading}: one name per row, {row[0]!r}"
        names.append(named[0])
    return names


def options_table(heading: str) -> Table:
    found = [t for t in tables_headed("Option") if t.heading == heading]
    assert len(found) == 1, f"one options table under the heading {heading!r}, found {len(found)}"
    return found[0]


# ---------------------------------------------------------------------------------------------
# The checks


def test_the_functions_table_lists_every_exported_function() -> None:
    functions = {n for n, d in declared().items() if d.kind == "function"}
    listed = [n for t in tables_headed("Function") for n in first_names(t)]
    assert len(listed) == len(set(listed)), "a function is listed once"
    assert sorted(set(listed)) == sorted(functions)


def test_the_constants_table_lists_every_exported_constant() -> None:
    constants = {n for n, d in declared().items() if d.kind == "const"}
    listed = [n for t in tables_headed("Constant") for n in first_names(t)]
    assert len(listed) == len(set(listed)), "a constant is listed once"
    assert sorted(set(listed)) == sorted(constants)


def test_the_types_tables_list_every_exported_type() -> None:
    """Every class, interface, and type is a row of a types table, apart from the options an
    options table lists under its heading."""
    types = {n for n, d in declared().items() if d.kind in ("class", "interface", "type")}
    listed = [n for t in tables_headed("Type") for n in first_names(t)]
    assert len(listed) == len(set(listed)), "a type is listed once"
    assert sorted(set(listed)) == sorted(types - set(OPTION_TABLES.values()))


@pytest.mark.parametrize("heading", list(OPTION_TABLES))
def test_each_options_table_lists_its_interfaces_keys(heading: str) -> None:
    types = declared()
    interface = OPTION_TABLES[heading]
    expected = keys(interface, types)
    if interface in ("WasmRunOptions", "SessionOptions"):
        expected -= keys(RUN_OPTIONS, types)
    listed = first_names(options_table(heading))
    assert len(listed) == len(set(listed)), "an option is listed once"
    assert sorted(set(listed)) == sorted(expected)


@pytest.mark.parametrize("column", list(TAKEN_BY))
def test_the_run_options_mark_what_a_session_and_a_webassembly_file_take(column: str) -> None:
    types = declared()
    table = options_table("Options of a Run")
    assert column in table.header, f"the run's options have a {column} column"
    at = table.header.index(column)
    marks = {name: row[at] for name, row in zip(first_names(table), table.rows, strict=True)}
    assert set(marks.values()) <= {"yes", "no"}, marks
    taken = keys(TAKEN_BY[column], types) & keys(RUN_OPTIONS, types)
    assert sorted(n for n, mark in marks.items() if mark == "yes") == sorted(taken)


def test_each_type_row_names_its_members_and_no_others() -> None:
    """A row of a types or constants table names every member of its type, and the type it
    extends. Every other name it gives is an export, a member of another type, an error code,
    or the language's."""
    types = declared()
    known = set(types) | LANGUAGE | error_codes()
    known |= {member for d in types.values() for member in d.members}
    wrong = []
    for table in tables_headed("Type") + tables_headed("Constant"):
        for name, row in zip(first_names(table), table.rows, strict=True):
            d = types[name]
            text = " ".join(row[1:])
            given = {n for n in map(name_of, spans(text)) if n}
            if name not in MEMBERS_ELSEWHERE:
                for member in d.members:
                    if member not in given:
                        wrong.append(f"{name}: leaves out {member}")
                if d.parent in types and d.parent not in given:
                    wrong.append(f"{name}: leaves out what it extends, {d.parent}")
            for n in sorted(given - known - set(d.members)):
                wrong.append(f"{name}: names {n}, which the package does not have")
    assert wrong == []


def test_the_errors_table_lists_every_code() -> None:
    listed = [n for t in tables_headed("Code") for n in first_names(t)]
    assert len(listed) == len(set(listed)), "a code is listed once"
    assert sorted(set(listed)) == sorted(error_codes())
