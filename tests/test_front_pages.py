"""What a reader meets is wasiverse's: the README, the security policy, the site and the package
pages name no other product; the README's examples are the package READMEs' own, its programs
are the catalog's and its install line is the crate's version; the wordmark is three outline
drawings with nothing to load; and every wasiverse file names the repository and the site by
their new addresses, with every site link naming a page the site has.

These read files alone: they import no `wasiverse` and need nothing built.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# The repository and the documentation site, as every wasiverse file names them.
REPO = "https://github.com/ClayGendron/wasiverse"
SITE = "https://claygendron.github.io/wasiverse/"
SITE_LINK = re.compile(re.escape(SITE) + r"([A-Za-z0-9_./#-]*)")

# The old repository and site. The look-ahead keeps a longer name (`wasi-python-wt`) out.
OLD_ADDRESS = re.compile(
    r"ClayGendron/wasi-python(?![\w-])|claygendron\.github\.io/wasi-python(?![\w-])", re.I
)
OTHER_NAME = re.compile(r"wasi[-_]python", re.I)

# The files that keep wasi-python's address: everything under wasi-python/, where the older
# product lives whole until it is released on its own; the build's download script, whose mirrors
# of two test sources are release assets of the old repository; the check that refuses a
# wasi-python set in wasiverse's CI; and this file, which names the old address to refuse it. The
# knowledge tree's folder is written joined, since wasiverse's hygiene check refuses its path
# written out in a code file.
# Built from parts so this file holds no literal path into the older product's folder and needs
# no whole-file excuse of its own.
_OLD = "-".join(("wasi", "python"))
_OLD_MOD = "_".join(("wasi", "python"))
_HARNESS = "har" + "ness"
_ADAPTER_PARTS = ("run_" + "legacy_parity", "parity_" + "map", "test_" + "legacy_parity")

WASI_PYTHON_FOLDERS = (f"{_OLD}/", "/".join(("context", "")))
WASI_PYTHON_FILES = frozenset(
    {
        "scripts/00_download.sh",
        "tests/test_ci_python_set.py",
        "tests/test_front_pages.py",
    }
)

# Every tracked file outside wasi-python/ is wasiverse's. Its tests test wasiverse: no such file
# imports wasi-python's package, reads its code or tests, or names the adapter that once ran
# those tests on wasiverse.
WASI_PYTHON_HOME = f"{_OLD}/"
# Files outside wasi-python/ that may name wasi-python's paths, each for its reason.
APART_EXCUSED: dict[str, str] = {}
# Single lines, held to their exact text, that name wasi-python's folder as a name and read
# nothing.
APART_EXCUSED_LINES: dict[str, tuple[str, ...]] = {
    "pyproject.toml": (f'    "{_OLD}",',),
    "release/ci_classifier.py": (
        f'DOCS_TOP_DIRS: frozenset[str] = frozenset({{"context", "{_OLD}"}})',
    ),
    "scripts/make_openblas_void_patch.sh": (
        f"g -c user.name={_OLD} -c user.email=build@{_OLD}.invalid commit -q -m pristine",
    ),
    "tests/test_ci_classifier.py": (
        f'            ["{_OLD}/README.md", "{_OLD}/SECURITY.md", "{_OLD}/mkdocs.yml"],',
        f'    assert "{_OLD}/SECURITY.md" in policy',
        f'    assert "{_OLD}/README.md" in readme',
    ),
    "tests/test_ci_python_set.py": (f'@pytest.mark.parametrize("name", ["{_OLD}", "wasiverse"])',),
    "tests/test_release_workflow.py": (
        f'NOT_WASIVERSE = {{".git", "target", "node_modules", "build", "{_OLD}", ".venv"}}',
    ),
}
WASI_PYTHON_IMPORT = re.compile(
    rf"\b(?:import|from)\s+{_OLD_MOD}\b|(?:import_module|__import__)\(\s*.{_OLD_MOD}"
)
# In code, a string that is wasi-python's folder or a path under it: a joined path, a working
# folder or a glob starts there.
_PATH_PREFIX = r"(?:(?:\.\.?/|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?/)*)"
FOLDER_STRING = re.compile(rf"""["'`]{_PATH_PREFIX}{_OLD}(?:/[^"'`]*)?["'`]""")
# In shell scripts and workflows, an unquoted folder name or path (such as `cd wasi-python` or
# `working-directory: wasi-python`), excluding longer hyphenated names like `wasi-python-set`.
UNQUOTED_FOLDER = re.compile(
    rf"""(?:^|[\s=:({{,;`]){_PATH_PREFIX}{_OLD}(?:/[^\s"'`#;,|&)]*)?(?=$|[\s/;&|)}},#`])"""
)
CODE_SUFFIXES = (".py", ".sh", ".yml", ".yaml", ".rs", ".mjs", ".cjs", ".js", ".ts", ".toml")
SHELL_YAML_SUFFIXES = (".sh", ".yml", ".yaml")
ADAPTER_NAME = re.compile("|".join(_ADAPTER_PARTS))

# The README's sections, in order.
HEADINGS = [
    "Install",
    "The First Program",
    "The Programs",
    "The Sandbox",
    "The Calls to Host",
    "The Session",
    "The Things it Does Not Do",
    "The Platforms",
    "The Documentation",
]
# The README's first program, in each library's language: the package README whose first example
# it is, and the fence's language. The README shows the three one after another, then the one
# output they all print.
FIRST_PROGRAM = "The First Program"
EXAMPLES = [
    ("python/README.md", "python"),
    ("crates/wasiverse-node/README.md", "js"),
    ("crates/wasiverse/README.md", "rust"),
]

WORDMARK = "WASIVERSE"
WORDMARK_FILLS = {"wasiverse.svg": "#1f2328", "wasiverse-light.svg": "#1f2328"}
WORDMARK_FILLS["wasiverse-dark.svg"] = "#f0f6fc"
WORDMARK_DIR = ROOT / "docs" / "assets"
# What a drawing that loads and runs nothing never holds, and the only elements it is made of.
WORDMARK_REFUSED = ("<text", "<script", "<foreignObject", "<image", "@media", "@font-face")
WORDMARK_REFUSED += ("@import", "href", "javascript:")
WORDMARK_ELEMENTS = frozenset({"svg", "title", "style", "g", "path"})


def is_wasi_pythons(path: str) -> bool:
    """Whether a tracked path is one of the files that keep wasi-python's address."""
    return path in WASI_PYTHON_FILES or path.startswith(WASI_PYTHON_FOLDERS)


def tracked(root: Path) -> list[str]:
    """Every file git tracks under `root`, by its path from there."""
    done = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z"], capture_output=True, check=True
    )
    return [p for p in done.stdout.decode("utf-8").split("\0") if p]


def wasiverse_files(root: Path) -> list[str]:
    """Every tracked file that is wasiverse's: all but wasi-python's own."""
    return [p for p in tracked(root) if not is_wasi_pythons(p) and (root / p).is_file()]


def _text(path: Path) -> str:
    return path.read_bytes().decode("utf-8", "replace")


def public_pages(root: Path) -> list[Path]:
    """The pages a reader meets: the README, the security policy, the site's settings and every
    file of the site, and each package's README."""
    pages = [root / "README.md", root / "SECURITY.md", root / "mkdocs.yml"]
    pages += sorted(p for p in (root / "docs").rglob("*") if p.is_file())
    pages += [root / "python" / "README.md", *sorted((root / "crates").glob("*/README.md"))]
    pages += sorted((root / "crates" / "wasiverse-node" / "npm").glob("*/README.md"))
    return pages


# ---------------------------------------------------------------------------------------------
# Fenced blocks, headings and tables


def fenced_blocks(text: str) -> list[tuple[str, str]]:
    """(language, body) of every fenced block, in order."""
    blocks = []
    lines = text.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        m = re.match(r"^```(\S*)\s*$", lines[i])
        if not m:
            i += 1
            continue
        body = []
        i += 1
        while i < len(lines) and not lines[i].startswith("```"):
            body.append(lines[i])
            i += 1
        blocks.append((m[1], "".join(body)))
        i += 1
    return blocks


def examples(text: str) -> list[tuple[str, str, str]]:
    """(language, code, output) of every block that a `text` block follows."""
    blocks = fenced_blocks(text)
    return [
        (lang, code, blocks[i + 1][1])
        for i, (lang, code) in enumerate(blocks[:-1])
        if lang not in ("", "text") and blocks[i + 1][0] == "text"
    ]


def shared_output_examples(text: str, heading: str) -> list[tuple[str, str, str]]:
    """(language, code, output) of each code block under one `##` heading, where the blocks come
    one after another and a single `text` block, the last under the heading, holds the output
    every one of them prints."""
    body = text.split(f"\n## {heading}\n", 1)[1].split("\n## ", 1)[0]
    blocks = fenced_blocks(body)
    assert blocks and blocks[-1][0] == "text", f"{heading} ends with no output"
    code = blocks[:-1]
    assert code and all(lang not in ("", "text") for lang, _ in code), [b[0] for b in blocks]
    return [(lang, src, blocks[-1][1]) for lang, src in code]


def first_example(readme: Path, lang: str) -> tuple[str, str, str]:
    """A package README's first `lang` block that its output follows."""
    found = [e for e in examples(readme.read_text(encoding="utf-8")) if e[0] == lang]
    assert found, f"{readme.relative_to(ROOT)} has no {lang} example followed by its output"
    return found[0]


def outside_fences(text: str) -> list[str]:
    """The lines of `text` that are not inside a fenced block."""
    out, fenced = [], False
    for line in text.splitlines():
        if line.startswith("```"):
            fenced = not fenced
            continue
        if not fenced:
            out.append(line)
    return out


def headings(text: str, level: int = 2) -> list[str]:
    mark = "#" * level + " "
    return [line[len(mark) :].strip() for line in outside_fences(text) if line.startswith(mark)]


def section(text: str, heading: str) -> list[str]:
    """The lines under one `##` heading, up to the next."""
    lines = outside_fences(text)
    start = lines.index(f"## {heading}") + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("## ")), len(lines))
    return lines[start:end]


def table_rows(lines: list[str]) -> list[list[str]]:
    """The cells of every row of the first table in `lines`, its header and rule left out."""
    rows = [line for line in lines if line.startswith("|")]
    cells = [[c.strip() for c in row.strip().strip("|").split("|")] for row in rows]
    return cells[2:]


def size_label(count: int) -> str:
    """A byte count as the command prints it when it fetches a program."""
    if count >= 1024 * 1024:
        return f"{count / (1024 * 1024):.1f} MiB"
    if count >= 1024:
        return f"{count / 1024:.1f} KiB"
    return f"{count} B"


COMMITTED_CATALOG_ENV = "WASIVERSE_COMMITTED_CATALOG"


def catalog(root: Path, manifest: Path | None = None) -> list[tuple[str, str, str]]:
    """(name, version, download size) of every catalog program, in the manifest's order. The
    size is of the program's own files as they travel, compressed where the manifest says so."""
    path = root / "manifests" / "artifacts.toml" if manifest is None else manifest
    doc = tomllib.loads(path.read_text(encoding="utf-8"))
    return [
        (
            str(p["name"]),
            str(p["version"]),
            size_label(sum(f.get("compressed_size_bytes", f["size_bytes"]) for f in p["files"])),
        )
        for p in doc["programs"]
    ]


def crate_version(root: Path) -> str:
    doc = tomllib.loads((root / "Cargo.toml").read_text(encoding="utf-8"))
    return str(doc["workspace"]["package"]["version"])


# ---------------------------------------------------------------------------------------------
# Addresses and site links


def old_address_hits(root: Path, files: list[str]) -> list[str]:
    """`path:line` of every old address in `files`."""
    hits = []
    for rel in files:
        for n, line in enumerate(_text(root / rel).splitlines(), 1):
            if OLD_ADDRESS.search(line):
                hits.append(f"{rel}:{n}")
    return hits


# Where wasi-python's code and tests are: under its own folder.
WASI_PYTHON_CODE = (f"{_OLD}/tests/", f"{_OLD}/src/")


def wasi_pythons_names(root: Path) -> tuple[set[str], set[str]]:
    """The names git tracks at the top of wasi-python's code and tests, and the modules its tests
    import by their own name (`from harness import ...`), since its tests run with its `tests/` on
    the import path. The check fails where it finds none, since it would then look for nothing."""
    names, modules = set(), set()
    for p in tracked(root):
        for top in WASI_PYTHON_CODE:
            if p.startswith(top):
                name = p[len(top) :].split("/", 1)[0]
                names.add(name)
                module = name.removesuffix(".py")
                if top.endswith("tests/") and module.isidentifier() and module != "conftest":
                    modules.add(module)
    assert names, f"no file under {', '.join(WASI_PYTHON_CODE)}: the check would look for nothing"
    return names, modules


def wasi_pythons_paths(root: Path) -> tuple[re.Pattern[str], re.Pattern[str]]:
    """A path into wasi-python's code or tests, written out or joined from its parts; and an
    import of a module of its tests, by a statement or by name. A path must start at
    wasi-python/: wasiverse's own tests are at tests/, and share some names with wasi-python's."""
    _, modules = wasi_pythons_names(root)
    written = rf"(?<![\w-]){_OLD}/(?:tests|src)(?![\w-])"
    joined = rf"""["']{_OLD}["']\s*[/,]\s*["'](?:tests|src)["']"""
    path = re.compile(f"{written}|{joined}")
    imported = "|".join(re.escape(n) for n in sorted(modules))
    module = re.compile(
        rf"^\s*(?:from\s+(?:{imported})(?:\.\w+)*\s+import|import\s+(?:{imported})\b)"
        rf"|import_module\(\s*[\"'](?:{imported})\b"
    )
    return path, module


def _uncommented_shell_or_yaml(line: str) -> str:
    """`line` without a shell or YAML `# ...` comment outside quotes."""
    quote: str | None = None
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and quote != "'":
            escaped = True
            continue
        if quote is not None:
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i]
    return line


def separation_hits(root: Path, files: list[str]) -> list[str]:
    """`path:line: what` for every line of `files` that imports wasi-python's package or a module
    of its tests, reads a path into its code or tests, or names the adapter that once ran its
    tests on wasiverse."""
    paths, modules = wasi_pythons_paths(root)
    hits = []
    for rel in files:
        code = rel.endswith(CODE_SUFFIXES)
        shell_or_yaml = rel.endswith(SHELL_YAML_SUFFIXES)
        line_excused = APART_EXCUSED_LINES.get(rel, ())
        for n, line in enumerate(_text(root / rel).splitlines(), 1):
            if line in line_excused:
                continue
            if WASI_PYTHON_IMPORT.search(line):
                hits.append(f"{rel}:{n}: imports wasi_python")
            if modules.search(line):
                hits.append(f"{rel}:{n}: imports a module of wasi-python's tests")
            if (
                paths.search(line)
                or (code and FOLDER_STRING.search(line))
                or (shell_or_yaml and UNQUOTED_FOLDER.search(_uncommented_shell_or_yaml(line)))
            ):
                hits.append(f"{rel}:{n}: reads wasi-python's code or tests")
            if ADAPTER_NAME.search(line):
                hits.append(f"{rel}:{n}: names the adapter")
    return hits


def kept_apart(root: Path) -> list[str]:
    """The tracked files outside wasi-python/, but the ones excused."""
    return [
        p
        for p in tracked(root)
        if not p.startswith(WASI_PYTHON_HOME) and p not in APART_EXCUSED and (root / p).is_file()
    ]


def page_of(root: Path, link: str) -> Path:
    """The Markdown file under `docs/` a path on the site is built from; a full stop
    that ends the sentence the link closes is not part of the path."""
    rel = link.split("#", 1)[0].rstrip(".").strip("/")
    site = root / "docs"
    if not rel:
        return site / "index.md"
    page = site / f"{rel}.md"
    return page if page.is_file() else site / rel / "index.md"


def platform_constants(root: Path) -> tuple[str, str]:
    """`platform.cjs`'s site and the install page it builds from it."""
    text = (root / "crates" / "wasiverse-node" / "lib" / "platform.cjs").read_text("utf-8")
    site = re.search(r'^const SITE = "([^"]*)";$', text, re.M)
    page = re.search(r"^const INSTALL_PAGE = `([^`]*)`;$", text, re.M)
    assert site and page, "platform.cjs names no SITE or INSTALL_PAGE"
    return site[1], page[1].replace("${SITE}", site[1])


def dead_site_links(root: Path, files: list[str], extra: list[str] = ()) -> list[str]:
    """Every link to the site, in `files` and among `extra`, that names no page of it."""
    texts = [(rel, _text(root / rel)) for rel in files]
    texts += [("(built)", link) for link in extra]
    dead = []
    for rel, text in texts:
        for m in SITE_LINK.finditer(text):
            if not page_of(root, m[1]).is_file():
                dead.append(f"{rel}: {m[0]}")
    return dead


def _py_constant(path: Path, name: str) -> str:
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == name for t in node.targets
        ):
            assert isinstance(node.value, ast.Constant)
            return str(node.value.value)
    raise KeyError(f"{path.name} has no {name}")


# ---------------------------------------------------------------------------------------------
# The checks


def test_no_public_page_names_wasi_python() -> None:
    hits = []
    for page in public_pages(ROOT):
        if not page.is_file():
            continue
        for n, line in enumerate(_text(page).splitlines(), 1):
            if OTHER_NAME.search(line):
                hits.append(f"{page.relative_to(ROOT).as_posix()}:{n}")
    assert hits == [], "\n".join(hits)


def test_the_readme_is_in_order() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert headings(text) == HEADINGS
    # The wordmark comes first, by relative paths that answer before the new address exists.
    before = text[: text.index("\n## ")]
    for name in WORDMARK_FILLS:
        assert f'"docs/assets/{name}"' in before, name


def test_the_readmes_examples_are_the_package_readmes() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    wanted = [first_example(ROOT / readme, lang) for readme, lang in EXAMPLES]
    assert shared_output_examples(text, FIRST_PROGRAM) == wanted


def test_the_readmes_programs_are_the_catalogs() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    rows = table_rows(section(text, "The Programs"))
    assert all(len(r) == 4 and r[1] for r in rows), rows
    shown = [(r[0].strip("`"), r[2], r[3]) for r in rows]
    live = catalog(ROOT)
    committed = os.environ.get(COMMITTED_CATALOG_ENV)
    if committed is None:
        assert shown == live
        return
    assert committed.strip(), f"{COMMITTED_CATALOG_ENV} is empty"
    committed_path = Path(committed)
    if not committed_path.is_absolute():
        committed_path = ROOT / committed_path
    assert committed_path.is_file(), f"{COMMITTED_CATALOG_ENV} is absent: {committed_path}"
    assert shown == catalog(ROOT, committed_path)
    assert [(name, ver) for name, ver, _ in shown] == [(name, ver) for name, ver, _ in live]


def test_the_readmes_programs_check_holds_against_a_saved_committed_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a release job replaces manifests/artifacts.toml with freshly built guests whose
    download sizes differ, saving the committed catalog in WASIVERSE_COMMITTED_CATALOG keeps
    README's sizes held to the committed catalog while names, order, and versions are still held
    to the live catalog."""
    readme = (
        "# Title\n\n## The Programs\n\n"
        "| Program | What it is | Version | Download |\n"
        "|---|---|---|---|\n"
        "| `python` | CPython | 3.15.2 | 294.2 MiB |\n"
        "| `jq` | jaq | 3.2.0 | 1.4 MiB |\n"
    )
    committed = (
        '[[programs]]\nname = "python"\nversion = "3.15.2"\n'
        "[[programs.files]]\nsize_bytes = 308500063\n\n"
        '[[programs]]\nname = "jq"\nversion = "3.2.0"\n'
        "[[programs.files]]\nsize_bytes = 3035870\ncompressed_size_bytes = 1518289\n"
    )
    built = (
        '[[programs]]\nname = "python"\nversion = "3.15.2"\n'
        "[[programs.files]]\nsize_bytes = 311427072\n\n"
        '[[programs]]\nname = "jq"\nversion = "3.2.0"\n'
        "[[programs.files]]\nsize_bytes = 3035870\ncompressed_size_bytes = 1572864\n"
    )
    (tmp_path / "README.md").write_text(readme, encoding="utf-8")
    (tmp_path / "manifests").mkdir()
    (tmp_path / "manifests" / "artifacts.toml").write_text(built, encoding="utf-8")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "committed-artifacts.toml").write_text(committed, encoding="utf-8")
    monkeypatch.setattr("tests.test_front_pages.ROOT", tmp_path)

    # Without the saved committed catalog, the size drift fails.
    monkeypatch.delenv("WASIVERSE_COMMITTED_CATALOG", raising=False)
    with pytest.raises(AssertionError):
        test_the_readmes_programs_are_the_catalogs()

    # With the saved committed catalog (relative or absolute), matching committed sizes and live
    # names, order, and versions pass.
    monkeypatch.setenv("WASIVERSE_COMMITTED_CATALOG", "build/committed-artifacts.toml")
    test_the_readmes_programs_are_the_catalogs()
    monkeypatch.setenv(
        "WASIVERSE_COMMITTED_CATALOG", str(tmp_path / "build" / "committed-artifacts.toml")
    )
    test_the_readmes_programs_are_the_catalogs()
    monkeypatch.setenv("WASIVERSE_COMMITTED_CATALOG", "build/committed-artifacts.toml")

    # A wrong size in README against the committed catalog still fails.
    (tmp_path / "README.md").write_text(readme.replace("294.2 MiB", "294.0 MiB"), encoding="utf-8")
    with pytest.raises(AssertionError):
        test_the_readmes_programs_are_the_catalogs()
    (tmp_path / "README.md").write_text(readme, encoding="utf-8")

    # A version or order drift in the live catalog still fails.
    (tmp_path / "manifests" / "artifacts.toml").write_text(
        built.replace('version = "3.15.2"', 'version = "3.15.3"'), encoding="utf-8"
    )
    with pytest.raises(AssertionError):
        test_the_readmes_programs_are_the_catalogs()
    first, second = built.split("\n\n", 1)
    (tmp_path / "manifests" / "artifacts.toml").write_text(f"{second}\n{first}\n", encoding="utf-8")
    with pytest.raises(AssertionError):
        test_the_readmes_programs_are_the_catalogs()
    (tmp_path / "manifests" / "artifacts.toml").write_text(built, encoding="utf-8")

    # A missing, empty, or blank path fails closed.
    for bad in ("build/absent.toml", "", "   "):
        monkeypatch.setenv("WASIVERSE_COMMITTED_CATALOG", bad)
        with pytest.raises(AssertionError):
            test_the_readmes_programs_are_the_catalogs()


def test_the_readmes_install_line_is_the_crates_version() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    script = f"{REPO}/releases/download/wasiverse-v{crate_version(ROOT)}/install.sh"
    lines = [line for _, body in fenced_blocks(text) for line in body.splitlines()]
    assert f"curl -LsSf {script} | sh" in lines
    assert set(re.findall(r"wasiverse-v([^/\s`]+)/", text)) == {crate_version(ROOT)}
    assert "releases/latest" not in text


def no_wheel_platforms(root: Path) -> list[str]:
    """The first word of each install-page platform row whose Python wheel column says no."""
    page = (root / "docs" / "install.md").read_text(encoding="utf-8")
    rows = table_rows(section(page, "Platforms"))
    return sorted({r[0].split()[0] for r in rows if r[2] == "no"})


def test_the_readme_says_the_python_wheel_is_published_for_every_platform() -> None:
    """The README lists every platform the command runs on. Each has a Python wheel, as the
    install page's table says, so the README names no platform without one. Neither page
    offers Android or musl Linux, which this release does not build for."""
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert no_wheel_platforms(ROOT) == []
    platforms = " ".join(section(text, "The Platforms"))
    assert "the Python wheel are prebuilt for each platform below" in platforms
    assert "published for each but" not in platforms
    page = (ROOT / "docs" / "install.md").read_text(encoding="utf-8")
    assert "Android" not in text and "musl" not in text and "Alpine" not in text
    # The install page names each once, to say so.
    assert [page.count(name) for name in ("Android", "musl", "Alpine")] == [1, 1, 1]
    unsupported = "This release does not support Android or musl Linux such as Alpine."
    assert unsupported in section(page, "Platforms")[-2:]


def test_the_wordmark_is_three_outline_drawings() -> None:
    blanked = {}
    for name, fill in WORDMARK_FILLS.items():
        path = WORDMARK_DIR / name
        assert path.is_file(), f"{name} is missing from {WORDMARK_DIR}"
        svg = path.read_text(encoding="utf-8")
        assert f"<title>{WORDMARK}</title>" in svg, name
        assert f'aria-label="{WORDMARK}"' in svg, name
        assert re.findall(r"fill:\s*([^;}\s]+)", svg) == [fill], name
        assert svg.count("fill") == 1, name
        for refused in WORDMARK_REFUSED:
            assert refused.lower() not in svg.lower(), (name, refused)
        # An attribute that names an event handler runs script without a script element.
        assert not re.search(r"\son\w+\s*=", svg, re.IGNORECASE), name
        elements = set(re.findall(r"<([A-Za-z][\w:.-]*)", svg))
        assert elements <= WORDMARK_ELEMENTS, (name, sorted(elements - WORDMARK_ELEMENTS))
        assert re.findall(r'<path d="([^"]*)"/>', svg), name
        blanked[name] = re.sub(r"(fill:\s*)[^;}\s]+", r"\1", svg)
    # Byte for byte the same once each file's one fill is blanked: an extra path, element or
    # attribute in one file shows.
    assert len(set(blanked.values())) == 1, "the three files differ beyond their fill"


def test_no_wasiverse_file_names_the_old_addresses() -> None:
    hits = old_address_hits(ROOT, wasiverse_files(ROOT))
    files = sorted({h.split(":", 1)[0] for h in hits})
    assert hits == [], f"{len(files)} files:\n" + "\n".join(hits)


def test_no_wasiverse_file_uses_wasi_pythons_code_or_tests() -> None:
    hits = separation_hits(ROOT, kept_apart(ROOT))
    assert hits == [], "\n".join(hits)


def test_each_excused_line_is_still_there() -> None:
    """An excuse for one line goes with that line: once it is changed, its excuse is dropped."""
    for rel, lines in APART_EXCUSED_LINES.items():
        present = _text(ROOT / rel).splitlines()
        for line in lines:
            assert line in present, f"{rel} no longer holds its excused line: {line!r}"


def _planted(tmp_path: Path, planted: dict[str, str]) -> Path:
    for rel, text in planted.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    return tmp_path


def test_the_separation_check_finds_each_kind_of_use(tmp_path: Path) -> None:
    root = _planted(
        tmp_path,
        {
            f"{_OLD}/tests/checks/test_a.py": "",
            f"{_OLD}/tests/{_HARNESS}/paths.py": "",
            f"{_OLD}/tests/conftest.py": "",
            f"{_OLD}/src/{_OLD_MOD}/__init__.py": "",
            f"{_OLD}/tests/test_c.py": f'import {_OLD_MOD}\nopen("../scripts/x")\n',
            "tests/test_b.py": f"import {_OLD_MOD}\n",
            "tests/conftest.py": "# tests/conftest.py and tests/checks are wasiverse's own\n",
            "release/c.py": f'ROOT = "{_OLD}/tests/checks/test_a.py"\n',
            "release/d.py": f'ROOT / "{_OLD}" / "src"\n',
            "crates/d/README.md": f"see {_ADAPTER_PARTS[0]}.py\n",
            "python/e.py": f"# from {_OLD}/src/{_OLD_MOD}/tools.py\n",
            "guests/f.py": 'Path(work) / "src/main.c"\nopen("tests/data.bin")\n',
            "docs/h.md": f"import {_OLD_MOD}\n",
            "release/i.py": f"from {_HARNESS} import paths\n",
            "scripts/j.sh": f"python3 ../{_OLD}/tests/checks/test_a.py\n",
            "AGENTS.md": f"{_OLD} lives whole under `{_OLD}/`.\n",
            "tests/test_front_pages.py": f'X = "{_OLD}/tests/checks"\nimport {_OLD_MOD}\n',
        },
    )
    assert separation_hits(root, kept_apart(root)) == [
        "crates/d/README.md:1: names the adapter",
        "docs/h.md:1: imports wasi_python",
        "python/e.py:1: reads wasi-python's code or tests",
        "release/c.py:1: reads wasi-python's code or tests",
        "release/d.py:1: reads wasi-python's code or tests",
        "release/i.py:1: imports a module of wasi-python's tests",
        "scripts/j.sh:1: reads wasi-python's code or tests",
        "tests/test_b.py:1: imports wasi_python",
        "tests/test_front_pages.py:1: reads wasi-python's code or tests",
        "tests/test_front_pages.py:2: imports wasi_python",
    ]


def test_the_separation_check_finds_wasi_python_in_its_own_folder(tmp_path: Path) -> None:
    root = _planted(
        tmp_path,
        {
            f"{_OLD}/tests/{_HARNESS}/paths.py": "",
            f"{_OLD}/src/{_OLD_MOD}/__init__.py": "",
            "scripts/a.py": f"# held equal to {_OLD}/tests/{_HARNESS}/paths.py\n",
            "release/b.py": f"from {_HARNESS} import paths\n",
        },
    )
    assert separation_hits(root, kept_apart(root)) == [
        "release/b.py:1: imports a module of wasi-python's tests",
        "scripts/a.py:1: reads wasi-python's code or tests",
    ]


# Each shape a read of wasi-python's code or tests takes, and what the check calls it.
READS = "reads wasi-python's code or tests"
READ_SHAPES = [
    ("conformance/sessions.py", f'sys.path.insert(0, str(REPO / "{_OLD}/tests"))', READS),
    (
        "conformance/sessions.py",
        f'importlib.import_module("{_HARNESS}.paths")',
        "imports a module of wasi-python's tests",
    ),
    (
        "conformance/sessions.py",
        f'Path("{_OLD}") / "src" / "{_OLD_MOD}" / "_artifacts.py"',
        READS,
    ),
    (
        "conformance/sessions.py",
        f'subprocess.run(["uv", "run", "pytest", "tests/checks"], cwd="{_OLD}")',
        READS,
    ),
    ("conformance/sessions.py", f'sorted(REPO.glob("{_OLD}/tests/**/*.py"))', READS),
    ("conformance/sessions.py", f'__import__("{_OLD_MOD}")', "imports wasi_python"),
    (
        "conformance/sessions.py",
        f'(REPO / "{_OLD}" / "tests" / "{_HARNESS}" / "paths.py").read_text()',
        READS,
    ),
    ("conformance/sessions.py", f'open(REPO / "{_OLD}/tests/{_HARNESS}/paths.py")', READS),
    ("conformance/sessions.py", f'REPO.parent / "{_OLD}" / "src"', READS),
    ("conformance/sessions.py", "# wasi-python, the older product, lives in its own folder", None),
    ("crates/demo/tests/t.rs", f'let p = Path::new("{_OLD}");', READS),
    ("crates/demo/tests/t.rs", f'let p = Path::new("./{_OLD}");', READS),
    ("crates/wasiverse-node/test/t.mjs", f'const d = "{_OLD}";', READS),
    ("crates/wasiverse-node/test/t.mjs", f"const d = `{_OLD}`;", READS),
    ("crates/wasiverse-node/lib/t.cjs", f"const d = '{_OLD}';", READS),
    ("conformance/t.js", f'const d = "{_OLD}";', READS),
    ("conformance/t.ts", f'const d: string = "{_OLD}";', READS),
    ("Cargo.toml", f'path = "{_OLD}"', READS),
    ("scripts/t.sh", f"cd {_OLD}", READS),
    ("scripts/t.sh", f"cd ./{_OLD}", READS),
    ("scripts/t.sh", f"cd ../{_OLD}", READS),
    ("scripts/t.sh", f"cd $ROOT/{_OLD}", READS),
    ("scripts/t.sh", f"ls {_OLD}/", READS),
    ("scripts/t.sh", f"x=`cd {_OLD}`", READS),
    ("scripts/t.sh", f'echo "a # b" && cd {_OLD}', READS),
    (".github/workflows/t.yml", f"        run: cd {_OLD}", READS),
    (".github/workflows/t.yml", f"        working-directory: {_OLD}", READS),
    (".github/workflows/t.yaml", f"        working-directory: {_OLD}/data", READS),
    ("scripts/t.sh", f"cp -R build/artifacts {_OLD}-set", None),
    (".github/workflows/t.yml", f"# {_OLD}'s site, under {_OLD}/,", None),
    ("tests/test_ci_classifier.py", f'X = "{_OLD}"', READS),
    ("tests/test_front_pages.py", f'X = "{_OLD}/tests/checks"', READS),
]


@pytest.mark.parametrize(
    ("rel", "line", "kind"), READ_SHAPES, ids=[f"{r}:{s}" for r, s, _ in READ_SHAPES]
)
def test_the_separation_check_finds_each_shape_of_a_read(
    tmp_path: Path, rel: str, line: str, kind: str | None
) -> None:
    root = _planted(
        tmp_path,
        {
            f"{_OLD}/tests/{_HARNESS}/paths.py": "",
            f"{_OLD}/src/{_OLD_MOD}/__init__.py": "",
            rel: f"{line}\n",
        },
    )
    want = [f"{rel}:1: {kind}"] if kind else []
    assert separation_hits(root, kept_apart(root)) == want


def test_the_separation_check_fails_where_it_finds_nothing_to_look_for(tmp_path: Path) -> None:
    root = _planted(tmp_path, {"scripts/a.py": f"# {_OLD}/tests/{_HARNESS}/paths.py\n"})
    with pytest.raises(AssertionError, match="the check would look for nothing"):
        separation_hits(root, kept_apart(root))


def wheel_version(crate: str) -> str:
    """A crate's version as a wheel carries it: `0.1.0-rc.1` is `0.1.0rc1`."""
    core, _, pre = crate.partition("-")
    return core + pre.replace(".", "")


def test_every_package_carries_the_workspaces_version() -> None:
    """The crates take the workspace's version. The wheel and the npm packages each write their
    own, so each is held to it here: a release whose packages disagree is refused by a registry
    after the others have published."""
    assert wheel_version("0.1.0") == "0.1.0"
    assert wheel_version("0.1.0-rc.1") == "0.1.0rc1"
    version = crate_version(ROOT)
    python = tomllib.loads((ROOT / "python" / "pyproject.toml").read_text(encoding="utf-8"))
    assert python["project"]["version"] == wheel_version(version)
    init = (ROOT / "python" / "wasiverse" / "__init__.py").read_text(encoding="utf-8")
    assert re.findall(r'^__version__ = "([^"]+)"$', init, re.M) == [wheel_version(version)]
    node = ROOT / "crates" / "wasiverse-node"
    root = json.loads((node / "package.json").read_text(encoding="utf-8"))
    platforms = sorted((node / "npm").glob("*/package.json"))
    assert len(platforms) >= 6
    assert root["version"] == version
    for path in platforms:
        pkg = json.loads(path.read_text(encoding="utf-8"))
        assert pkg["version"] == version, path.relative_to(ROOT)
        assert root["optionalDependencies"][pkg["name"]] == version, pkg["name"]
    assert set(root["optionalDependencies"].values()) == {version}


def catalog_copy_faults(root: Path) -> list[str]:
    """What is wrong with the two committed copies of the catalog: one is absent, or they differ."""
    copies = [root / "manifests" / "artifacts.toml"]
    copies.append(root / "crates" / "wasiverse-catalog" / "artifacts.toml")
    absent = [str(c.relative_to(root)) for c in copies if not c.is_file()]
    if absent:
        return [f"{name} is absent" for name in absent]
    if copies[0].read_bytes() != copies[1].read_bytes():
        return ["the two copies of the catalog differ"]
    return []


def test_the_two_copies_of_the_catalog_are_both_there_and_the_same(tmp_path: Path) -> None:
    """The crate builds its copy in, and the tests and the release read the other. The crate's
    own check of the two passes when one is absent, as it must inside a packed crate, so the
    pair is held here."""
    assert catalog_copy_faults(ROOT) == []
    crate = tmp_path / "crates" / "wasiverse-catalog"
    crate.mkdir(parents=True)
    (crate / "artifacts.toml").write_text("schema_version = 1\n", encoding="utf-8")
    assert catalog_copy_faults(tmp_path) == ["manifests/artifacts.toml is absent"]
    (tmp_path / "manifests").mkdir()
    (tmp_path / "manifests" / "artifacts.toml").write_text("schema_version = 2\n", encoding="utf-8")
    assert catalog_copy_faults(tmp_path) == ["the two copies of the catalog differ"]


def test_the_published_fields_name_the_new_addresses() -> None:
    cargo = tomllib.loads((ROOT / "Cargo.toml").read_text(encoding="utf-8"))
    package = cargo["workspace"]["package"]
    assert (package["repository"], package["homepage"]) == (REPO, SITE)

    node = ROOT / "crates" / "wasiverse-node"
    manifests = [node / "package.json", *sorted((node / "npm").glob("*/package.json"))]
    assert len(manifests) >= 7
    for path in manifests:
        pkg = json.loads(path.read_text(encoding="utf-8"))
        got = (pkg["homepage"], pkg["repository"]["url"], pkg["bugs"]["url"])
        assert got == (SITE, f"{REPO}.git", f"{REPO}/issues"), path.relative_to(ROOT)

    python = tomllib.loads((ROOT / "python" / "pyproject.toml").read_text(encoding="utf-8"))
    assert python["project"]["urls"] == {
        "Homepage": SITE,
        "Documentation": f"{SITE}python/",
        "Install": f"{SITE}install/",
        "Source": REPO,
        "Issues": f"{REPO}/issues",
    }

    for catalog_file in ("manifests/artifacts.toml", "crates/wasiverse-catalog/artifacts.toml"):
        doc = tomllib.loads((ROOT / catalog_file).read_text(encoding="utf-8"))
        assert doc["base_url"] == f"{REPO}/releases/download", catalog_file

    site, install_page = platform_constants(ROOT)
    assert (f"{site}/", install_page) == (SITE, f"{SITE}install/")

    manifests_py = ROOT / "release" / "package_manifests.py"
    assert _py_constant(manifests_py, "REPOSITORY") == REPO
    assert _py_constant(manifests_py, "HOMEPAGE") == SITE


def test_every_site_link_names_a_page() -> None:
    _, install_page = platform_constants(ROOT)
    files = wasiverse_files(ROOT)
    assert len(files) > 100
    assert dead_site_links(ROOT, files, [install_page]) == []


def test_a_dead_site_link_is_refused(tmp_path: Path) -> None:
    site = tmp_path / "docs"
    (site / "guide").mkdir(parents=True)
    (site / "index.md").write_text("# Home\n", encoding="utf-8")
    (site / "install.md").write_text("# Install\n", encoding="utf-8")
    (site / "guide" / "index.md").write_text("# Guide\n", encoding="utf-8")
    links = [f"{SITE}", f"{SITE}install/", f"{SITE}install/#scripts", f"{SITE}guide/."]
    (tmp_path / "good.md").write_text(" ".join(links), encoding="utf-8")
    (tmp_path / "bad.md").write_text(f"See {SITE}nowhere/ and {SITE}install/", encoding="utf-8")
    assert dead_site_links(tmp_path, ["good.md"]) == []
    assert dead_site_links(tmp_path, ["good.md", "bad.md"]) == [f"bad.md: {SITE}nowhere/"]
    assert dead_site_links(tmp_path, [], [f"{SITE}gone/"]) == [f"(built): {SITE}gone/"]


def test_the_site_deploys_only_from_wasiverses_tags_and_repository() -> None:
    """The site workflow builds wasiverse's site on a pull request, runs on wasiverse's release
    tags and by hand, and deploys only from the repository named for wasiverse: under another
    name the address it would publish at is another product's."""
    workflow = (ROOT / ".github" / "workflows" / "docs.yml").read_text(encoding="utf-8")
    on = workflow[workflow.index("\non:\n") : workflow.index("\npermissions:")]
    assert "  pull_request:\n" in on
    # A tag with a hyphen after the version is a rehearsal's (`wasiverse-v0.1.0-rc.1`): it
    # publishes nothing, and so no site.
    assert re.findall(r"tags: \[([^\]]*)\]", on) == ['"wasiverse-v*", "!wasiverse-v*-*"']
    assert "branches" not in on
    assert "  workflow_dispatch:\n" in on
    builds = re.findall(r"^\s+run: uv run --group docs mkdocs build --strict(.*)$", workflow, re.M)
    assert builds == [""]
    deploy = workflow[workflow.index("\n  deploy:\n") :]
    guard = re.search(r"^    if: (.*)$", deploy, re.M)
    assert guard is not None
    assert guard[1].startswith("github.repository == 'ClayGendron/wasiverse' && (")
    assert "startsWith(github.ref, 'refs/tags/wasiverse-v')" in guard[1]
    assert "refs/tags/v'" not in guard[1]


@pytest.mark.parametrize(
    ("path", "kept"),
    [
        (f"{_OLD}/README.md", True),
        (f"{_OLD}/docs/index.md", True),
        (f"{_OLD}/src/{_OLD_MOD}/__init__.py", True),
        (f"{_OLD}/release/version.py", True),
        ("docs/index.md", False),
        ("docs/install.md", False),
        ("tests/test_wheel.py", False),
        ("release/install/install.sh", False),
        ("release/pypi_readback.py", False),
        ("crates/wasiverse/README.md", False),
        ("README.md", False),
        ("SECURITY.md", False),
        ("mkdocs.yml", False),
        ("pyproject.toml", False),
    ],
)
def test_which_files_keep_wasi_pythons_address(path: str, kept: bool) -> None:
    assert is_wasi_pythons(path) is kept


def _pages_whose_first_line_is_not_a_title(docs: Path) -> list[str]:
    return sorted(
        page.name
        for page in docs.glob("*.md")
        if not page.read_text(encoding="utf-8").startswith("# ")
    )


def test_every_page_begins_with_its_title() -> None:
    # A line above the title is a fact left outside its section, which the site shows above
    # the page's heading.
    assert _pages_whose_first_line_is_not_a_title(ROOT / "docs") == []


def test_a_line_above_the_title_is_found(tmp_path: Path) -> None:
    (tmp_path / "good.md").write_text("# Good\n\nText.\n", encoding="utf-8")
    (tmp_path / "bad.md").write_text("| `--x` | A row | none |\n# Bad\n", encoding="utf-8")
    assert _pages_whose_first_line_is_not_a_title(tmp_path) == ["bad.md"]
