"""No retired name is left in wasiverse's own files, and no retired word in what a user reads.

The glossary renamed wasiverse's public words once, in every library at the same time, and kept
no alias. The names it retired are listed one per line in `glossary_retired_names.txt`, beside
this file. This check reads every file git tracks in the crates, the Python package, the
conformance cases and drivers, and the pages, and the Python package's public surface, and
counts each retired name found there as a whole word. A whole word means a letter, a digit, an
underscore or a hyphen does not touch it on either side, so `memory_bytes` is not found inside
`peak_memory_bytes`, nor `--fuel` inside `--fuel-used`.

A few files speak a retired name on purpose, each for the reason the allow-list gives.
"""

from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RETIRED_FILE = Path(__file__).resolve().parent / "glossary_retired_names.txt"

# The folders whose tracked files are read whole, and single files read beside them.
FOLDERS = ("crates/", "python/", "conformance/", "docs/")
FILES = ("tests/public_api.txt",)

# Files that speak a retired name on purpose.
ALLOWED = {
    # The list of retired names holds every one of them.
    "tests/glossary_retired_names.txt": "it lists the retired names",
    # The command's and the Node library's tests check that the retired compile limits are
    # refused as unknown.
    "crates/wasiverse/tests/command.rs": "it checks the retired flags are refused",
    "crates/wasiverse-node/test/node_bun.test.mjs": "it checks the retired keys are refused",
}


def retired_names() -> list[str]:
    """The retired names, in the order the file lists them."""
    names: list[str] = []
    for line in RETIRED_FILE.read_text(encoding="utf-8").splitlines():
        word = line.strip()
        if word and not word.startswith("#"):
            names.append(word)
    return names


def scanned_files() -> list[str]:
    """The tracked files the check reads, by their path from the repository's root."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", *FOLDERS, *FILES],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    return sorted(p for p in listed.split("\0") if p and p not in ALLOWED)


def whole_word(name: str) -> re.Pattern[str]:
    """`name` where no letter, digit, underscore or hyphen touches it."""
    return re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(name)}(?![A-Za-z0-9_-])")


def test_the_retired_names_file_lists_each_name_once() -> None:
    names = retired_names()
    assert names, "the list of retired names is empty"
    assert len(names) == len(set(names)), sorted({n for n in names if names.count(n) > 1})


def test_the_allow_list_names_files_that_exist() -> None:
    missing = [p for p in ALLOWED if not (REPO_ROOT / p).is_file()]
    assert not missing, missing


def test_no_retired_name_is_left_in_wasiverses_own_files() -> None:
    patterns = [(name, whole_word(name)) for name in retired_names()]
    files = scanned_files()
    assert files, "git lists no file to read"
    found: list[str] = []
    for rel in files:
        path = REPO_ROOT / rel
        if not path.is_file():
            continue
        text = path.read_bytes().decode("utf-8", errors="replace")
        for name, pattern in patterns:
            count = len(pattern.findall(text))
            if count:
                found.append(f"{rel}: {name} x{count}")
    assert not found, "retired names are still in use:\n" + "\n".join(found)


# The second table: retired WORDS in the text a user reads. A word that also has a sense the
# glossary keeps is searched for in its retired sense alone; a word whose kept sense a pattern
# cannot tell apart is not in this table.
#
# Each row: the word as the report names it, its pattern, and the files, by path from the
# repository's root, that may say it, each with its reason.
RETIRED_WORDS: tuple[tuple[str, str, dict[str, str]], ...] = (
    ("catalogue", r"(?i)\bcatalogues?\b", {}),
    ("licence", r"(?i)\blicences?\b", {}),
    ("embedder", r"(?i)\bembedders?\b", {}),
    ("front door", r"(?i)\bfront doors?\b", {}),
    ("virtual mount", r"(?i)\bvirtual mounts?\b", {}),
    ("host door", r"(?i)\b(?:host|raw) doors?\b", {}),
    ("checkpoint", r"(?i)\bcheckpoints?\b", {}),
    ("prelude", r"(?i)\bpreludes?\b", {}),
    ("guest", r"(?i)(?<![\w`-])guests?(?![\w`-])", {}),
    # `budget_exceeded` and `ToolBudgetExceeded` are the tool protocol's own; the word alone is
    # a limit.
    ("budget", r"(?i)(?<![\w-])budgets?(?![\w-])", {}),
    ("deadline", r"(?<![\w-])deadlines?(?![\w-])", {}),
    (".wpsnap", r"\.wpsnap\b", {}),
    ("wasi_python", r"\bwasi_python\b", {}),
)

# The Rust crate whose public items' doc comments a user reads.
RUST_DOCS = "crates/wasiverse/src/"
NODE_TYPES = "crates/wasiverse-node/index.d.ts"
PAGES = "docs/"
PYTHON_PACKAGE = "python/wasiverse/"
# The package a Python program imports inside the sandbox to call tools and show results. Its
# author reads its docstrings through `help()`, so they are a user's text too.
PROGRAM_PACKAGE = "recipes/guest/host/"


def _python_docstrings(source: str) -> str:
    """Every docstring of a Python file, the module's, each class's and each function's."""
    tree = ast.parse(source)
    found = [ast.get_docstring(tree, clean=False) or ""]
    for node in ast.walk(tree):
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            found.append(ast.get_docstring(node, clean=False) or "")
    return "\n".join(found)


def _rust_doc_comments(source: str) -> str:
    """Every `///` and `//!` line of a Rust file."""
    lines = (line.strip() for line in source.splitlines())
    return "\n".join(line for line in lines if line.startswith(("///", "//!")))


def _type_comments(source: str) -> str:
    """Every comment line of a TypeScript declaration file."""
    lines = (line.strip() for line in source.splitlines())
    return "\n".join(line for line in lines if line.startswith(("//", "/*", "*")))


def user_text() -> dict[str, str]:
    """The text a user reads, by file: the Python package's docstrings, the docstrings of the
    package a program imports, the doc comments of the Rust crate, the comments of the Node types,
    and the pages."""
    listed = subprocess.run(
        [
            "git",
            "ls-files",
            "-z",
            "--",
            PYTHON_PACKAGE,
            PROGRAM_PACKAGE,
            RUST_DOCS,
            NODE_TYPES,
            PAGES,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    texts: dict[str, str] = {}
    for rel in sorted(p for p in listed.split("\0") if p):
        path = REPO_ROOT / rel
        if not path.is_file():
            continue
        source = path.read_bytes().decode("utf-8", errors="replace")
        if rel.endswith(".py"):
            texts[rel] = _python_docstrings(source)
        elif rel.endswith(".rs"):
            texts[rel] = _rust_doc_comments(source)
        elif rel == NODE_TYPES:
            texts[rel] = _type_comments(source)
        elif rel.startswith(PAGES) and rel.endswith(".md"):
            texts[rel] = source
    return texts


def test_each_retired_word_is_listed_once() -> None:
    words = [word for word, _, _ in RETIRED_WORDS]
    assert len(words) == len(set(words)), words
    for word, pattern, _ in RETIRED_WORDS:
        assert re.compile(pattern).search(word), f"{word}: the pattern does not find its own word"


def test_the_word_exceptions_name_files_that_exist() -> None:
    missing = [
        f"{word}: {rel}"
        for word, _, allowed in RETIRED_WORDS
        for rel in allowed
        if not (REPO_ROOT / rel).is_file()
    ]
    assert not missing, missing


def test_no_retired_word_is_left_in_what_a_user_reads() -> None:
    texts = user_text()
    assert texts, "git lists no file to read"
    found: list[str] = []
    for word, pattern, allowed in RETIRED_WORDS:
        compiled = re.compile(pattern)
        for rel, text in texts.items():
            if rel in allowed:
                continue
            count = len(compiled.findall(text))
            if count:
                found.append(f"{rel}: {word} x{count}")
    assert not found, "retired words are still in what a user reads:\n" + "\n".join(found)


# The third table: retired words in the messages a user reads. A message is a string literal in
# the code that makes errors and warnings: the non-test Rust source of the crates, the Python
# package outside its docstrings (which the table above reads) and outside the older command,
# and Node's JavaScript. A literal is read as a sentence only when it holds a space, since a
# literal of one token is a name (a key, an export, a role, a flag, a MIME type); the one-token
# text of a Rust `#[error("...")]` is read all the same, because it is what the error prints.
# Inside a sentence, a span in backticks, a span in quotes with no space in it, and a `{...}`
# placeholder are names too, and so is a command-line flag; none of them is read.
#
# Each row: the word as the report names it, its pattern for the retired sense, the phrases
# that keep the word (a pattern each, with its reason), and the files or folders that may say
# it, each with its reason.
MESSAGE_WORDS: tuple[tuple[str, str, dict[str, str], dict[str, str]], ...] = (
    ("guest", r"(?i)\bguests?\b", {}, {}),
    (
        "embedder",
        r"(?i)\bembedders?\b",
        {r"\bthe embedder passed none\b": "the older product's checks pin these words"},
        {},
    ),
    ("deadline", r"(?i)\bdeadlines?\b", {}, {}),
    ("ceiling", r"(?i)\bceilings?\b", {}, {}),
    (
        "cap",
        r"(?i)\bcaps?\b",
        {},
        {
            "crates/wasiverse/src/tools/host.rs": "the tool protocol's answers to the program, in "
            "the words the older product's tool host says too",
        },
    ),
    ("budget", r"(?i)\bbudgets?\b", {}, {}),
    (
        "bound",
        r"(?i)\bbounds?\b",
        {
            r"\ba bound keyword\b": "a keyword a partial binds, not a limit",
            r"(?i)\bout of bounds\b": "WebAssembly's own words for a bad memory access",
        },
        {},
    ),
    ("wall-clock limit", r"(?i)\bwall-clock limits?\b", {}, {}),
    ("image", r"(?i)\bimages?\b", {}, {}),
    ("manifest", r"\bmanifests?\b", {}, {}),
    ("module", r"(?i)\bmodules?\b", {r"\bNo module named\b": "Python's own words"}, {}),
    ("binary", r"(?i)\bbinar(?:y|ies)\b", {}, {}),
    (
        "directory",
        r"(?i)\bdirector(?:y|ies)\b",
        {
            r"(?i)\bworking directory\b": "the glossary's one fixed phrase",
            r"(?i)\bnot a directory\b": "the platform's own words for ENOTDIR",
            r"(?i)\bis a directory\b": "the platform's own words for EISDIR",
            r"(?i)\bzip directory entry\b": "a zip file's own term",
        },
        {},
    ),
    ("door", r"(?i)\bdoors?\b", {}, {}),
    (
        "frame",
        r"(?i)\bframes?\b",
        {},
        {
            "crates/wasiverse/src/tools/host.rs": "the tool protocol's own words, which the "
            "programs and the older product say",
            "crates/wasiverse/src/tools/json.rs": "the tool protocol's own words, which the "
            "programs and the older product say",
            "crates/wasiverse/src/results.rs": "the results protocol's own words",
        },
    ),
    (
        "a step",
        r"(?i)(?:\b(?:a|another) |\bmid-)steps?\b",
        {},
        {
            "crates/wasiverse/src/session.rs": "it names `Session::step`, the call a caller makes "
            "on a turn it drives itself",
        },
    ),
    ("prelude", r"(?i)\bpreludes?\b", {}, {}),
    ("checkpoint", r"(?i)\bcheckpoints?\b", {}, {}),
    ("catalogue", r"(?i)\bcatalogues?\b", {}, {}),
    ("licence", r"(?i)\blicences?\b", {}, {}),
    ("provenance", r"(?i)\bprovenance\b", {}, {}),
    ("front door", r"(?i)\bfront doors?\b", {}, {}),
    ("virtual mount", r"(?i)\bvirtual mounts?\b", {}, {}),
    (".wpsnap", r"\.wpsnap\b", {}, {}),
    ("wasi_python", r"\bwasi_python\b", {}, {}),
)

# The test suites' own drivers live in this crate; no user of wasiverse reads their text.
MESSAGE_SKIP = ("crates/wasiverse-tools/",)
NODE_SCRIPTS = ("crates/wasiverse-node/index.cjs", "crates/wasiverse-node/lib/")

_NAME_SPANS = re.compile(
    r"(?<![\w-])--[\w-]+"  # a flag
    r"|`[^`]*`"  # a span in backticks
    r"|\{[^{}]*\}"  # a placeholder
    r"|'[^'\s]*'|\"[^\"\s]*\"|\\\"[^\"\s\\]*\\\""  # one token in quotes
)


def _rust_literals(source: str) -> list[tuple[str, bool]]:
    """Every string literal of a Rust file outside comments and `#[cfg(test)]` modules, each with
    whether it is the text of an `#[error(...)]`."""
    found: list[tuple[int, str, bool]] = []
    masked = list(source)
    i, n = 0, len(source)
    raw = re.compile(r'b?r(#*)"')
    char = re.compile(r"'(?:\\u\{[0-9a-fA-F]+\}|\\.|[^'\\])'")

    def blank(start: int, end: int) -> None:
        for k in range(start, end):
            if masked[k] != "\n":
                masked[k] = " "

    while i < n:
        if source.startswith("//", i):
            end = source.find("\n", i)
            end = n if end < 0 else end
            blank(i, end)
            i = end
        elif source.startswith("/*", i):
            end = source.find("*/", i + 2)
            end = n if end < 0 else end + 2
            blank(i, end)
            i = end
        elif (m := raw.match(source, i)) and (i == 0 or not source[i - 1].isalnum()):
            close = '"' + m.group(1)
            end = source.find(close, m.end())
            error = source[max(0, i - 8) : i] == "#[error("
            found.append((i, source[m.end() : end], error))
            blank(i, end + len(close))
            i = end + len(close)
        elif source[i] == "'":
            m = char.match(source, i)
            if m:
                blank(i, m.end())
                i = m.end()
            else:
                i += 1
        elif source[i] == '"':
            j, text = i + 1, []
            while j < n and source[j] != '"':
                if source[j] == "\\" and source[j + 1] == "\n":
                    j += 2
                    while j < n and source[j] in " \t\n":
                        j += 1
                elif source[j] == "\\":
                    text.append(source[j : j + 2])
                    j += 2
                else:
                    text.append(source[j])
                    j += 1
            error = source[max(0, i - 8) : i] == "#[error("
            found.append((i, "".join(text), error))
            blank(i, j + 1)
            i = j + 1
        else:
            i += 1
    code = "".join(masked)
    tests: list[tuple[int, int]] = []
    head = r"#\[cfg\(test\)\]\s*(?:#\[[^\]]*\]\s*)*(?:pub(?:\([^)]*\))?\s+)?mod\s+\w+\s*\{"
    for m in re.finditer(head, code):
        depth, k = 1, m.end()
        while depth and k < len(code):
            depth += {"{": 1, "}": -1}.get(code[k], 0)
            k += 1
        tests.append((m.start(), k))
    return [(text, err) for at, text, err in found if not any(a <= at < b for a, b in tests)]


def _python_literals(source: str) -> list[tuple[str, bool]]:
    """Every string constant of a Python file but its docstrings."""
    tree = ast.parse(source)
    docstrings: set[int] = set()
    for node in [tree, *ast.walk(tree)]:
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    return [
        (node.value, False)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def _js_literals(source: str) -> list[tuple[str, bool]]:
    """Every string and template literal of a JavaScript file outside comments and regular
    expressions."""
    found: list[tuple[str, bool]] = []
    i, n, before = 0, len(source), ""
    while i < n:
        c = source[i]
        if source.startswith("//", i):
            end = source.find("\n", i)
            i = n if end < 0 else end
        elif source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif c in "'\"`":
            j, text = i + 1, []
            while j < n and source[j] != c:
                step = 2 if source[j] == "\\" else 1
                text.append(source[j : j + step])
                j += step
            found.append(("".join(text), False))
            i, before = j + 1, c
        elif c == "/" and (before == "" or before in "=(,:!&|?;[{}"):
            j, in_class = i + 1, False
            while j < n and (in_class or source[j] != "/"):
                if source[j] == "\\":
                    j += 1
                elif source[j] in "[]":
                    in_class = source[j] == "["
                j += 1
            i, before = j + 1, "/"
        else:
            if not c.isspace():
                before = c
            i += 1
    return found


def message_literals() -> dict[str, list[str]]:
    """The sentences of the messages, by file: each literal read as the module comment above
    says, with its names taken out."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", "crates/", PYTHON_PACKAGE],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    texts: dict[str, list[str]] = {}
    for rel in sorted(p for p in listed.split("\0") if p):
        path = REPO_ROOT / rel
        if rel.startswith(MESSAGE_SKIP) or not path.is_file():
            continue
        if re.fullmatch(r"crates/[^/]+/src/.+\.rs", rel):
            read = _rust_literals
        elif rel.startswith(PYTHON_PACKAGE) and rel.endswith(".py"):
            read = _python_literals
        elif rel.startswith(NODE_SCRIPTS) and rel.endswith(".cjs"):
            read = _js_literals
        else:
            continue
        source = path.read_bytes().decode("utf-8", errors="replace")
        sentences = [
            _NAME_SPANS.sub(" ", text)
            for text, error in read(source)
            if error or re.search(r"\s", text.strip())
        ]
        if sentences:
            texts[rel] = sentences
    return texts


def test_each_message_word_is_listed_once() -> None:
    words = [word for word, *_ in MESSAGE_WORDS]
    assert len(words) == len(set(words)), words
    for word, pattern, _, _ in MESSAGE_WORDS:
        assert re.compile(pattern).search(word), f"{word}: the pattern does not find its own word"


def test_the_message_exceptions_name_paths_that_exist() -> None:
    missing = [
        f"{word}: {rel}"
        for word, _, _, files in MESSAGE_WORDS
        for rel in files
        if not (REPO_ROOT / rel).exists()
    ]
    assert not missing, missing


def test_the_message_reader_finds_what_it_must() -> None:
    rust = 'fn f() { let _ = "a guest path"; } // "a comment guest"\n'
    rust += '#[derive(Error)] enum E { #[error("deadline")] D }\n'
    rust += '#[cfg(test)]\nmod tests { fn t() { let _ = "a test guest"; } }\n'
    assert _rust_literals(rust) == [("a guest path", False), ("deadline", True)]
    python = '"""A docstring guest."""\nX = "a guest message"\n'
    assert _python_literals(python) == [("a guest message", False)]
    js = 'const re = /"guest"/; // "no"\nthrow new Error(`a ${x} guest`);\n'
    assert _js_literals(js) == [("a ${x} guest", False)]


def test_no_retired_word_is_left_in_a_message() -> None:
    texts = message_literals()
    assert texts, "git lists no file to read"
    found: list[str] = []
    for word, pattern, phrases, files in MESSAGE_WORDS:
        compiled = re.compile(pattern)
        kept = [re.compile(p) for p in phrases]
        for rel, sentences in texts.items():
            if rel.startswith(tuple(files)):
                continue
            for sentence in sentences:
                for phrase in kept:
                    sentence = phrase.sub(" ", sentence)
                if compiled.search(sentence):
                    found.append(f"{rel}: {word}: {sentence.strip()[:100]}")
    assert not found, f"{len(found)} retired words in messages:\n" + "\n".join(found)
