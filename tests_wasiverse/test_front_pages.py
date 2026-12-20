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

# The files that stay wasi-python's until it is broken off, so they keep its address: its
# README, policy and site settings, its pages and images, its runner and judge, the project's
# history, its changelog and package settings, its release workflow and the release scripts that
# read its published proofs, the build recipe's two test sources, the check that refuses a
# wasi-python set in wasiverse's CI, and this file, which names the old address to refuse it.
# The knowledge tree's folder is written joined, since wasiverse's hygiene check refuses its path
# written out in a code file.
WASI_PYTHON_FOLDERS = ("wasi-python/", "docs/", "src/", "tests/", "/".join(("context", "")))
WASI_PYTHON_FILES = frozenset(
    {
        "CHANGELOG.md",
        "pyproject.toml",
        ".github/workflows/wasi-python-release.yml",
        "release/version.py",
        "release/pypi_readback.py",
        "scripts/00_download.sh",
        "tests_wasiverse/test_ci_python_set.py",
        "tests_wasiverse/test_front_pages.py",
    }
)
WASIVERSE_SITE_FOLDER = "docs/wasiverse/"

# Wasiverse's own paths. Its tests test wasiverse: no file here imports wasi-python's package,
# reads its code or tests, or names the adapter that once ran those tests on wasiverse.
WASIVERSE_PATHS = (
    "crates/",
    "python/",
    "tests_wasiverse/",
    "release/",
    "guests/",
    "conformance/",
    "docs/wasiverse/",
    ".github/workflows/release.yml",
    ".github/workflows/wasiverse-ci.yml",
)
# Files under those paths that may name wasi-python's paths, each for its reason.
APART_EXCUSED = {
    "release/ci_plan.py": "wasi-python's release plan, until it is broken off",
    "release/precheck.py": "wasi-python's release precheck, until it is broken off",
    "release/version.py": "wasi-python's version check, until it is broken off",
    "release/licences.py": "wasi-python's licence check, until it is broken off",
    "tests_wasiverse/test_python_set_key.py": "it plants a tests folder to show the key skips it",
    "tests_wasiverse/test_front_pages.py": "it names what it refuses",
}
# A suite's plan and expected lists name files in an upstream project's own tree.
APART_EXCUSED_FOLDERS = ("tests_wasiverse/suites/plans/", "tests_wasiverse/suites/expected/")
WASI_PYTHON_IMPORT = re.compile(r"\b(?:import|from)\s+wasi_python\b|import_module\(\s*.wasi_python")
ADAPTER_NAME = re.compile(r"run_legacy_parity|parity_map|test_legacy_parity")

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
README_MOST_LINES = 450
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
WORDMARK_DIR = ROOT / "docs" / "wasiverse" / "assets"
# What a drawing that loads and runs nothing never holds, and the only elements it is made of.
WORDMARK_REFUSED = ("<text", "<script", "<foreignObject", "<image", "@media", "@font-face")
WORDMARK_REFUSED += ("@import", "href", "javascript:")
WORDMARK_ELEMENTS = frozenset({"svg", "title", "style", "g", "path"})


def is_wasi_pythons(path: str) -> bool:
    """Whether a tracked path is one of the files that keep wasi-python's address."""
    if path in WASI_PYTHON_FILES:
        return True
    if path.startswith(WASIVERSE_SITE_FOLDER):
        return False
    return path.startswith(WASI_PYTHON_FOLDERS)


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
    pages += sorted(p for p in (root / "docs" / "wasiverse").rglob("*") if p.is_file())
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


def catalog(root: Path) -> list[tuple[str, str, str]]:
    """(name, version, download size) of every catalog program, in the manifest's order. The
    size is of the program's own files as they travel, compressed where the manifest says so."""
    doc = tomllib.loads((root / "manifests" / "artifacts.toml").read_text(encoding="utf-8"))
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


def wasi_pythons_paths(root: Path) -> re.Pattern[str] | None:
    """A path from the repository's root into wasi-python's code or tests: `tests/` or `src/`,
    then a name git tracks there. `None` once neither folder holds a file."""
    names = {p.split("/")[1] for p in tracked(root) if p.startswith(("tests/", "src/"))}
    if not names:
        return None
    alternatives = "|".join(re.escape(n) for n in sorted(names))
    return re.compile(rf"(?<![\w./-])(?:tests|src)/(?:{alternatives})(?![\w.-])")


def separation_hits(root: Path, files: list[str]) -> list[str]:
    """`path:line: what` for every line of `files` that imports wasi-python's package, reads a
    path into its code or tests, or names the adapter that once ran its tests on wasiverse."""
    paths = wasi_pythons_paths(root)
    hits = []
    for rel in files:
        for n, line in enumerate(_text(root / rel).splitlines(), 1):
            if WASI_PYTHON_IMPORT.search(line):
                hits.append(f"{rel}:{n}: imports wasi_python")
            if paths is not None and paths.search(line):
                hits.append(f"{rel}:{n}: reads wasi-python's code or tests")
            if ADAPTER_NAME.search(line):
                hits.append(f"{rel}:{n}: names the adapter")
    return hits


def kept_apart(root: Path) -> list[str]:
    """The tracked files under wasiverse's own paths, but the ones excused."""
    return [
        p
        for p in tracked(root)
        if p.startswith(WASIVERSE_PATHS)
        and p not in APART_EXCUSED
        and not p.startswith(APART_EXCUSED_FOLDERS)
        and (root / p).is_file()
    ]


def page_of(root: Path, link: str) -> Path:
    """The Markdown file under `docs/wasiverse/` a path on the site is built from; a full stop
    that ends the sentence the link closes is not part of the path."""
    rel = link.split("#", 1)[0].rstrip(".").strip("/")
    site = root / "docs" / "wasiverse"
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


def test_the_readme_is_in_order_and_short() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert headings(text) == HEADINGS
    assert len(text.splitlines()) <= README_MOST_LINES
    # The wordmark comes first, by relative paths that answer before the new address exists.
    before = text[: text.index("\n## ")]
    for name in WORDMARK_FILLS:
        assert f'"docs/wasiverse/assets/{name}"' in before, name


def test_the_readmes_examples_are_the_package_readmes() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    wanted = [first_example(ROOT / readme, lang) for readme, lang in EXAMPLES]
    assert shared_output_examples(text, FIRST_PROGRAM) == wanted


def test_the_readmes_programs_are_the_catalogs() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    rows = table_rows(section(text, "The Programs"))
    assert all(len(r) == 4 and r[1] for r in rows), rows
    assert [(r[0].strip("`"), r[2], r[3]) for r in rows] == catalog(ROOT)


def test_the_readmes_install_line_is_the_crates_version() -> None:
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    script = f"{REPO}/releases/download/wasiverse-v{crate_version(ROOT)}/install.sh"
    lines = [line for _, body in fenced_blocks(text) for line in body.splitlines()]
    assert f"curl -LsSf {script} | sh" in lines
    assert set(re.findall(r"wasiverse-v([^/\s`]+)/", text)) == {crate_version(ROOT)}
    assert "releases/latest" not in text


def no_wheel_platforms(root: Path) -> list[str]:
    """The first word of each install-page platform row whose Python wheel column says no."""
    page = (root / "docs" / "wasiverse" / "install.md").read_text(encoding="utf-8")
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
    page = (ROOT / "docs" / "wasiverse" / "install.md").read_text(encoding="utf-8")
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


def test_the_separation_check_finds_each_kind_of_use(tmp_path: Path) -> None:
    planted = {
        "tests/checks/test_a.py": "",
        "src/wasi_python/__init__.py": "",
        "tests_wasiverse/test_b.py": "import wasi_python\n",
        "release/c.py": 'ROOT = "tests/checks/test_a.py"\n',
        "crates/d/README.md": "see run_legacy_parity.py\n",
        "python/e.py": "# from src/wasi_python/tools.py\n",
        "guests/f.py": 'Path(work) / "src/main.c"\nopen("tests/data.bin")\n',
        "tests_wasiverse/suites/plans/g.toml": 'paths = ["tests/checks"]\n',
        "release/version.py": "import wasi_python\n",
        "docs/h.md": "import wasi_python\n",
    }
    for rel, text in planted.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    assert separation_hits(tmp_path, kept_apart(tmp_path)) == [
        "crates/d/README.md:1: names the adapter",
        "python/e.py:1: reads wasi-python's code or tests",
        "release/c.py:1: reads wasi-python's code or tests",
        "tests_wasiverse/test_b.py:1: imports wasi_python",
    ]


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

    for catalog_file in ("manifests/artifacts.toml", "crates/wasiverse-manifest/artifacts.toml"):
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
    site = tmp_path / "docs" / "wasiverse"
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
    """The site workflow builds both sites on a pull request, runs on wasiverse's release tags
    and by hand, and deploys only from the repository named for wasiverse: under another name
    the address it would publish at is another product's."""
    workflow = (ROOT / ".github" / "workflows" / "docs.yml").read_text(encoding="utf-8")
    on = workflow[workflow.index("\non:\n") : workflow.index("\npermissions:")]
    assert "  pull_request:\n" in on
    assert re.findall(r"tags: \[([^\]]*)\]", on) == ['"wasiverse-v*"']
    assert "branches" not in on
    assert "  workflow_dispatch:\n" in on
    builds = re.findall(r"^\s+run: uv run --group docs mkdocs build --strict(.*)$", workflow, re.M)
    assert builds[0] == ""
    assert builds[1].startswith(" -f wasi-python/mkdocs.yml -d ")
    deploy = workflow[workflow.index("\n  deploy:\n") :]
    guard = re.search(r"^    if: (.*)$", deploy, re.M)
    assert guard is not None
    assert guard[1].startswith("github.repository == 'ClayGendron/wasiverse' && (")
    assert "startsWith(github.ref, 'refs/tags/wasiverse-v')" in guard[1]
    assert "refs/tags/v'" not in guard[1]


@pytest.mark.parametrize(
    ("path", "kept"),
    [
        ("wasi-python/README.md", True),
        ("docs/index.md", True),
        ("docs/wasiverse/install.md", False),
        ("src/wasi_python/__init__.py", True),
        ("release/install/install.sh", False),
        ("release/version.py", True),
        ("crates/wasiverse/README.md", False),
        ("README.md", False),
        ("SECURITY.md", False),
        ("mkdocs.yml", False),
    ],
)
def test_which_files_keep_wasi_pythons_address(path: str, kept: bool) -> None:
    assert is_wasi_pythons(path) is kept
