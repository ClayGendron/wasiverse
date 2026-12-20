"""Where things are, and what the harness reads from the artifact directory.

The artifact directory is `$WASI_PYTHON_ARTIFACTS` when it is set, and nothing else; otherwise
build/artifacts/ when it holds a MANIFEST (what scripts/build.sh writes);
otherwise the wheel's `wasi_python._artifacts._ARTIFACT_DIR` when it holds one; otherwise there is
none.
"""

from __future__ import annotations

import fnmatch
import hashlib
import io
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

# wasi-python's own folder (its package, tests, pages and project file), and the repository it
# sits in, whose build (scripts/, recipes/, downloads/) makes the artifact set into build/.
PROJECT = Path(__file__).resolve().parents[2]
REPO = PROJECT.parent
BUILD = REPO / "build"
DOWNLOADS = REPO / "downloads"
PIN_LIST = DOWNLOADS / "SHA256SUMS"
DIST = PROJECT / "dist"
CONTEXT = PROJECT / "context"
PRIOR_ART = CONTEXT / "prior_art"
PROGRESS = CONTEXT / "progress"
ACCEPTED = PROGRESS / "accepted.json"
HISTORY = PROGRESS / "history.jsonl"
# The judge's own working files stay in the project's build folder, so a run that names them
# finds the project's settings above them, not the repository's.
LATEST = PROJECT / "build" / "progress" / "latest.json"
HARNESS_TMP = PROJECT / "build" / "harness"


def _guest_tmp_for(repo: Path, temp: str, platform: str) -> Path:
    """Where the judge's guest folders go. On darwin, outside the home
    folder, where macOS's folder-size cache writes `.DS_Store` into every folder it sizes: the
    per-user temporary folder by its real path (no link anywhere: the runner refuses a link in a
    folder the user can write), in a folder keyed by the checkout, so two worktrees never share
    one, and never named `wasi-python-…` (the runner's own folders there). Elsewhere, the
    checkout's `build/harness`, as before."""
    if platform != "darwin":
        return repo / "build" / "harness"
    key = hashlib.sha256(str(repo).encode()).hexdigest()[:12]
    return Path(os.path.realpath(temp)) / f"judge-wasi_python-{key}"


# Every folder the judge's driver grants a guest unsealed lives under GUEST_TMP: the
# `guest_workdir` fixture's folder, and so each run's root, io, stdlib folder and matplotlib's
# data. The sealed stages, the zips and every unpacked tarball stay under HARNESS_TMP
# (downloads unpack only under `build/`).
GUEST_TMP = (
    HARNESS_TMP
    if sys.platform != "darwin"
    else _guest_tmp_for(REPO, tempfile.gettempdir(), sys.platform)
)


def _make_guest_tmp(path: Path) -> Path:
    """Make `path` (mode 0700) if it is not there, then use it only if it is a real folder of
    this user's that no one else can enter; anything else is refused by name."""
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise AssertionError(
            f"{path}: the judge's guest folder must be a real folder of this user's with no"
            f" group or other bits (mode {stat.filemode(st.st_mode)}, owner {st.st_uid}); remove"
            " it, or set TMPDIR to another folder outside the home folder"
        )
    return path


def guest_tmp() -> Path:
    """`GUEST_TMP`, made if needed: checked on darwin; elsewhere it is HARNESS_TMP, made as
    before."""
    if GUEST_TMP == HARNESS_TMP:
        HARNESS_TMP.mkdir(parents=True, exist_ok=True)
        return HARNESS_TMP
    return _make_guest_tmp(GUEST_TMP)


REFERENCE_BUILD = BUILD / "brett-3.14.7"
EMBEDDERS = CONTEXT / "embedders.txt"
KNOWN_GAPS = PROJECT / "tests" / "known_gaps.toml"
# wasi-python's release workflows and its pull-request template, taken out of the repository when
# wasi-python moved under its own folder. The checks of their text need them, and skip until
# wasi-python has them again.
RELEASE_WORKFLOW_FILE = REPO / ".github" / "workflows" / "wasi-python-release.yml"
ACCEPT_WORKFLOW_FILE = REPO / ".github" / "workflows" / "accept-release.yml"
PR_TEMPLATE_FILE = REPO / ".github" / "PULL_REQUEST_TEMPLATE.md"
README = PROJECT / "README.md"

ARTIFACTS_ENV = "WASI_PYTHON_ARTIFACTS"
ARTIFACT_FILES = (
    "python.wasm",
    "python-snapshot.wasm",
    "python-stdlib.zip",
    "MANIFEST",
    "SHA256SUMS",
)
LICENCE_COMPONENTS = (
    "cpython",
    "numpy",
    "pandas",
    "zlib",
    "bzip2",
    "xz",
    "sqlite",  # public domain: its tarball has no licence file, so its blessing is checked
    "zstd",  # BSD-3-Clause, the side of its dual licence the set takes (TOP_LICENCE)
    "python-dateutil",
    "tzdata",
    "six",
    "wasi-libc",
    "llvm-runtimes",
    "regex",  # Apache-2.0 headed by its CNRI derivation
    # matplotlib
    "matplotlib",
    "pillow",
    "kiwisolver",
    "freetype",
    "harfbuzz",
    "sheenbidi",
    "libraqm",
    "pybind11",
    "cppy",
    "cycler",
    "pyparsing",
    "packaging",
    "fonttools",
    # matplotlib's second milestone: contourpy, whose notice carries
    # LICENSE_YORICK for its GIST-derived code, and qhull, now linked
    "contourpy",
    "qhull",
    # Pillow's JPEG codec: libjpeg-turbo's LICENSE.md and the IJG terms of its README.ijg
    "libjpeg-turbo",
    # lxml
    "libxml2",
    "libxslt",
    "lxml",
    # tier A
    "openpyxl",
    "et-xmlfile",
    "xlsxwriter",
    "xlrd",
    "pypdf",
    "beautifulsoup4",
    "soupsieve",
    "html5lib",
    "webencodings",
    "defusedxml",
    "xmltodict",
    "pyyaml",
    "tomli-w",
    "jinja2",
    "markupsafe",
    "tabulate",
    "charset-normalizer",
    "networkx",
    "patsy",
    "sympy",
    "mpmath",
    "attrs",
    "more-itertools",
    "toolz",
    "tqdm",
    "typing-extensions",
    "joblib",
    "cloudpickle",
    "threadpoolctl",
    "narwhals",
    # scipy
    "scipy",
    "openblas",
    # scikit-learn
    "scikit-learn",
    # seaborn and reportlab: seaborn's notice carries its five vendored
    # licences, reportlab's its three third-party parts (their own checks hold both)
    "seaborn",
    "reportlab",
    # statsmodels and its formula engine (Decision 13)
    "statsmodels",
    "formulaic",
    "interface-meta",
    "wrapt",
    # python-docx and python-pptx, each its sdist's MIT licence
    "python-docx",
    "python-pptx",
    # pdfplumber, its wheel's MIT licence; pdfminer.six, its MIT licence and the notices in its
    # code; xarray, its Apache-2.0 licence and its sdist's licenses folder
    "pdfplumber",
    "pdfminer-six",
    "xarray",
    # drawsvg, its wheel's MIT licence
    "drawsvg",
    # SVG to PNG through cairo: cairo under MPL-1.1 with the MIT-style notices of eight files,
    # pixman with each compiled file's notice, libpng, cffi, cairocffi, CairoSVG's LGPL-3.0 with
    # GPL-3.0's text, and the three wheels' licences
    "cairo",
    "pixman",
    "libpng",
    "cffi",
    "cairocffi",
    "cairosvg",
    "tinycss2",
    "cssselect2",
    "imageio",
    # plotly, its MIT licence, the notices of its colour scales, pypng and plotly.js's bundled
    # libraries, and its datasets' sources
    "plotly",
    # pytz, rich, markdown-it-py, mdurl, Pygments, Faker and xyzservices, each its wheel's licence
    # and the notices of the code and data it carries; folium and branca, each its sdist's MIT
    # licence and the same
    "pytz",
    "rich",
    "markdown-it-py",
    "mdurl",
    "pygments",
    "faker",
    "folium",
    "branca",
    "xyzservices",
    # Rust's standard library with its own crates; PyO3 with libc, once_cell and pyo3-ffi;
    # pydantic-core with each crate it links beyond PyO3's and the standard library's; pydantic
    # and the two packages beside it, each its wheel's licence
    "rust",
    "pyo3",
    "pydantic-core",
    "annotated-types",
    "typing-inspection",
    "pydantic",
    # rpds-py with what its patches change and each crate it links beyond pydantic-core's and
    # PyO3's; referencing, jsonschema-specifications (with the metaschemas' BSD-3-Clause) and
    # jsonschema, each its wheel's licence
    "rpds-py",
    "referencing",
    "jsonschema-specifications",
    "jsonschema",
    # segno, qrcode-artistic and python-barcode, each its wheel's licence; icalendar, with its
    # CLDR table's terms; holidays, from its sdist's tree
    "segno",
    "qrcode-artistic",
    "python-barcode",
    "icalendar",
    "holidays",
    # altair, with Vega-Lite's schema and the two snippets it adapts; fpdf2 under LGPL-3.0, with
    # the GPL-3.0 text, its colour profile's and its RC4 code's terms, and its source's facts
    "altair",
    "fpdf2",
    # python-calamine with what its carried patch changes and each crate it links beyond the others'
    "python-calamine",
)
# SQLite's package line is named as its pin names it (sqlite-autoconf 3540100 is SQLite 3.54.1).
PACKAGES = (
    "numpy",
    "pandas",
    "zlib",
    "bzip2",
    "xz",
    "sqlite-autoconf",
    "zstd",
    "python-dateutil",
    "tzdata",
    "six",
    "regex",
    "matplotlib",
    "pillow",
    "kiwisolver",
    "freetype",
    "harfbuzz",
    "sheenbidi",
    "libraqm",
    "pybind11",
    "cppy",
    "cycler",
    "pyparsing",
    "packaging",
    "fonttools",
    "contourpy",
    "qhull",
    "libjpeg-turbo",
    "libxml2",
    "libxslt",
    "lxml",
    "openpyxl",
    "et-xmlfile",
    "xlsxwriter",
    "xlrd",
    "pypdf",
    "beautifulsoup4",
    "soupsieve",
    "html5lib",
    "webencodings",
    "defusedxml",
    "xmltodict",
    "pyyaml",
    "tomli-w",
    "jinja2",
    "markupsafe",
    "tabulate",
    "charset-normalizer",
    "networkx",
    "patsy",
    "sympy",
    "mpmath",
    "attrs",
    "more-itertools",
    "toolz",
    "tqdm",
    "typing-extensions",
    "joblib",
    "cloudpickle",
    "threadpoolctl",
    "narwhals",
    "scipy",
    "openblas",
    "scikit-learn",
    "seaborn",
    "reportlab",
    "statsmodels",
    "formulaic",
    "interface-meta",
    "wrapt",
    "python-docx",
    "python-pptx",
    "pdfplumber",
    "pdfminer-six",
    "xarray",
    "drawsvg",
    "pixman",
    "libpng",
    "cairo",
    "cffi",
    "cairocffi",
    "cairosvg",
    "tinycss2",
    "cssselect2",
    "imageio",
    "plotly",
    "pytz",
    "rich",
    "markdown-it-py",
    "mdurl",
    "pygments",
    "faker",
    "folium",
    "branca",
    "xyzservices",
    "rust-std",
    "pyo3",
    "pydantic-core",
    "annotated-types",
    "typing-inspection",
    "pydantic",
    "rpds-py",
    "referencing",
    "jsonschema-specifications",
    "jsonschema",
    "segno",
    "qrcode-artistic",
    "python-barcode",
    "icalendar",
    "holidays",
    "altair",
    "fpdf2",
    "python-calamine",
)

# What the snapshot pre-imports (recipes/reactor_main.c, PREIMPORT): the stdlib's bootstrap, no
# package, for every package now and later (decision 34). Changing it is a judge change.
PREIMPORT = ("encodings", "io", "os", "sys", "json", "csv", "re", "_colorize")
# The reactor's own top-level modules: the frozen recipe modules, the door, and the program.
REACTOR_MODULES = ("__main__", "_reactor", "_zip_directory", "_zip_resources", "_host")
# CPython's own modules outside sys.stdlib_module_names: three names (its frozen test modules,
# and traceback's reasons for the modules a platform lacks, which CPython's build generates beside
# _sysconfigdata) and one prefix (its generated build data, _sysconfigdata_<abi>_<platform>).
# Counted as stdlib.
CPYTHON_UNLISTED_NAMES = ("__hello__", "__phello__", "_missing_stdlib_info")
CPYTHON_UNLISTED_PREFIXES = ("_sysconfigdata_",)


def is_stdlib_or_reactor(name: str, stdlib: frozenset[str] | set[str]) -> bool:
    """A top-level module name is the stdlib's (in the guest's `sys.stdlib_module_names`, or one
    CPython ships outside it) or the reactor's own."""
    return (
        name in stdlib
        or name in REACTOR_MODULES
        or name in CPYTHON_UNLISTED_NAMES
        or name.startswith(CPYTHON_UNLISTED_PREFIXES)
    )


# The judge: every file that decides a check's outcome or steers pytest.
JUDGE_PATHS = (
    "tests",
    "context/embedders.txt",
    "context/release-claims",
    "pyproject.toml",
    "uv.lock",
    "pytest.ini",
    "tox.ini",
    "setup.cfg",
    "conftest.py",
    ".gitattributes",
)
# The judge's files whose change moves a verdict by itself: the known gaps, the upstream suites'
# allowances, their expected failures and CPython's plan, the shard plan, the public API's list
# and the release's claims. An acceptance needs `--accept-judge` with a reason when one of
# them changed since the last acceptance, and refuses it as unnecessary when none did: every
# other judge change is recorded by the judge's hash in the history, unflagged. `*` stays within
# one folder; a trailing `/**` takes everything below its folder.
VERDICT_BEARING = (
    "tests/known_gaps.toml",
    "tests/upstream/*.toml",
    "tests/upstream/expected/**",
    "tests/upstream/stand-ins/**",
    "tests/upstream/python/**",
    "tests/release_shards.toml",
    "tests/public_api.txt",
    "context/release-claims/**",
)


def is_verdict_bearing(rel: str, patterns: tuple[str, ...] = VERDICT_BEARING) -> bool:
    """Whether a repository-relative `/` path is one of the verdict-bearing judge files."""
    for pattern in patterns:
        if pattern.endswith("/**"):
            if rel.startswith(pattern[:-2]):
                return True
        elif rel.count("/") == pattern.count("/") and fnmatch.fnmatchcase(rel, pattern):
            return True
    return False


# Directories never searched for a stray conftest.py: build output, downloads, clones, venvs.
NOT_SOURCE = {"build", "downloads", "prior_art", ".venv", ".venv-build", ".git", "__pycache__"}
# Files an operating system writes into any folder a person opens: never part of the judge, or a
# hash taken on a desktop could not be reproduced by CI.
# The build keeps the same set and rules in scripts/litter.py; a unit check holds the two equal.
OS_LITTER = frozenset(
    {
        ".DS_Store",
        "Thumbs.db",
        "desktop.ini",
        "ehthumbs.db",
        "Icon\r",  # a folder's custom icon
        ".Spotlight-V100",  # the rest are a volume's root folders
        ".fseventsd",
        ".Trashes",
        ".TemporaryItems",
        ".DocumentRevisions-V100",
        ".apdisk",
    }
)


def is_litter(name: str) -> bool:
    """True for a name only an operating system leaves; AppleDouble `._x` files by their prefix."""
    return name in OS_LITTER or name.startswith("._")


def has_litter(rel: str) -> bool:
    """True when any part of a `/`-separated path is litter (a file inside a litter folder too)."""
    return any(is_litter(part) for part in rel.replace("\\", "/").split("/"))


def artifact_dir() -> Path | None:
    env = os.environ.get(ARTIFACTS_ENV)
    if env:  # set and not empty, as the runner reads it
        return Path(env).resolve()
    if (BUILD / "artifacts" / "MANIFEST").is_file():
        return (BUILD / "artifacts").resolve()
    from wasi_python import _artifacts

    d = _artifacts._ARTIFACT_DIR
    return d if (d / "MANIFEST").is_file() else None


def wasmtime_cli(name: str | None = None, tools: Path | None = None) -> Path | None:
    """The pinned wasmtime CLI step 10 unpacked under build/tools: the folder this build host's
    `WASMTIME_DIR` names in scripts/line.conf, by its exact name. A tree may still hold an older
    pin's folder beside it, which sorts first, so no other folder is ever taken. None when that
    folder holds no `wasmtime`, or when this machine is not a build host."""
    if name is None:
        name = build_line().get("WASMTIME_DIR")
        if name is None:
            return None
    exe = (BUILD / "tools" if tools is None else tools) / name / "wasmtime"
    return exe if exe.is_file() else None


def build_line() -> dict[str, str]:
    """scripts/line.conf as the build reads it, through its own parser (scripts/line.py): on a
    build host, its own inputs are under the plain names."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("wasi_python_line", REPO / "scripts" / "line.py")
    assert spec is not None and spec.loader is not None
    line = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(line)
    return line.read(REPO / "scripts" / "line.conf")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def tracked_files(*roots: str) -> list[str]:
    """Repository-relative paths git tracks under `roots`; the files on disk when git is absent."""
    return _tracked(REPO, roots)


def project_files(*roots: str) -> list[str]:
    """Project-relative paths git tracks under `roots` in this project's folder; the files on
    disk when git is absent."""
    return _tracked(PROJECT, roots)


def _tracked(base: Path, roots: tuple[str, ...]) -> list[str]:
    try:
        r = subprocess.run(
            ["git", "-C", str(base), "ls-files", "-z", "--", *roots],
            capture_output=True,
            check=True,
        )
        return sorted(p for p in r.stdout.decode().split("\0") if p)
    except (OSError, subprocess.CalledProcessError):
        out = []
        for root in roots:
            out += [p.relative_to(base).as_posix() for p in (base / root).rglob("*") if p.is_file()]
        return sorted(out)


def judge_files() -> dict[str, str]:
    """Every judging file (Decision 14) with its SHA-256, by its path in this project."""
    found: set[Path] = set()
    for rel in JUDGE_PATHS:
        p = PROJECT / rel
        found.update([p] if p.is_file() else p.rglob("*") if p.is_dir() else [])
    for dirpath, dirnames, filenames in os.walk(PROJECT):  # a stray conftest steers pytest too
        # Not into another checkout: a worktree or a repository below the root.
        # Only this walk; one under JUDGE_PATHS stays in the hash.
        dirnames[:] = [
            d
            for d in dirnames
            if d not in NOT_SOURCE and not os.path.lexists(os.path.join(dirpath, d, ".git"))
        ]
        if "conftest.py" in filenames:
            found.add(Path(dirpath) / "conftest.py")
    return {
        f.relative_to(PROJECT).as_posix(): sha256_file(f)
        for f in sorted(found)
        if f.is_file()
        and not has_litter(f.relative_to(PROJECT).as_posix())
        and not NOT_SOURCE & set(f.relative_to(PROJECT).parts)
    }


def judge_hash(files: dict[str, str]) -> str:
    return sha256_bytes("".join(f"{k}\0{v}\n" for k, v in sorted(files.items())).encode())


# ---------------------------------------------------------------------------------------------
# Git: what the landing lane's rules read

# An untracked file makes the tree dirty when the judge could see it: under the judge's inputs, a
# judging file, a stray conftest.py anywhere, or a document
# whose presence can turn a rules check green that the commit fails: a specification, a review,
# a patch's pull request draft.
DIRTY_UNTRACKED = (
    "src",
    "tests",
    "scripts",
    "recipes",
    "pyproject.toml",
    "uv.lock",
    "context/specifications",
    "context/reviews",
    "context/upstream",
    *JUDGE_PATHS,
)
WORKTREE_NOTE = (
    "note: a worktree inside the repository: {} (a worktree belongs outside the repository)"
)


def git(*args: str, repo: Path | None = None) -> str | None:
    """git's stdout, run in `repo` (this repository by default); None where git fails or is
    absent."""
    try:
        r = subprocess.run(
            ["git", "-C", str(repo or REPO), *args], capture_output=True, text=True, check=False
        )
    except OSError:
        return None
    return r.stdout if r.returncode == 0 else None


def linked_worktree(repo: Path | None = None) -> bool:
    """Whether `repo` is checked out in a linked worktree: its git directory is not the common
    one. A main tree, a plain clone and a submodule are not."""
    own = (git("rev-parse", "--absolute-git-dir", repo=repo) or "").strip()
    common = (
        git("rev-parse", "--path-format=absolute", "--git-common-dir", repo=repo) or ""
    ).strip()
    if not own or not common:
        return False
    try:
        return not os.path.samefile(own, common)
    except OSError:
        return own != common


def worktrees(repo: Path | None = None) -> list[Path]:
    """Every worktree of `repo`'s repository, the main tree's first, as `git worktree list`
    names them."""
    out = git("worktree", "list", "--porcelain", repo=repo) or ""
    return [
        Path(line[len("worktree ") :]) for line in out.splitlines() if line.startswith("worktree ")
    ]


def worktrees_inside(repo: Path | None = None) -> list[str]:
    """The worktrees below `repo`'s root, relative to it."""
    root = (repo or REPO).resolve()
    inside = []
    for w in worktrees(repo):
        w = w.resolve()
        if w != root and w.is_relative_to(root):
            inside.append(w.relative_to(root).as_posix())
    return sorted(inside)


def _judge_could_see(rel: str) -> bool:
    rel = rel.rstrip("/")
    return Path(rel).name == "conftest.py" or any(
        rel == p or rel.startswith(p + "/") for p in DIRTY_UNTRACKED
    )


def dirty_path(repo: Path | None = None) -> str | None:
    """The first change the judge could see, or None for a clean tree: any tracked change outside
    the progress history, or an untracked file it could see; an untracked .idea/ or a research
    draft is clean."""
    root = repo or PROJECT
    out = git("status", "--porcelain", "-z", "--untracked-files=all", repo=root)
    entries = (out or "").split("\0")
    # git names a file from the repository's root; the project may sit in a folder of it.
    prefix = (git("rev-parse", "--show-prefix", repo=root) or "").strip()
    i = 0
    while i < len(entries):
        entry, i = entries[i], i + 1
        if len(entry) < 4:
            continue
        code, names = entry[:2], [entry[3:]]
        if "R" in code or "C" in code:  # a rename or copy: its source follows
            names.append(entries[i])
            i += 1
        for name in (n.removeprefix(prefix) for n in names):
            if code == "??":
                if _judge_could_see(name):
                    return name
            elif not name.startswith("context/progress/"):
                return name
    return None


# ---------------------------------------------------------------------------------------------
# The pin list


def read_pin_list(path: Path = PIN_LIST) -> dict[str, str]:
    """`downloads/SHA256SUMS` as {file name: sha256}. Malformed lines raise ValueError."""
    pins: dict[str, str] = {}
    for n, line in enumerate(path.read_text().splitlines(), 1):
        m = re.fullmatch(r"([0-9a-f]{64})  (\S+)", line)
        if not m:
            raise ValueError(f"{path.name}:{n}: not '<64 hex>  <name>': {line!r}")
        if m[2] in pins:
            raise ValueError(f"{path.name}:{n}: {m[2]} is pinned twice")
        pins[m[2]] = m[1]
    return pins


def norm(name: str) -> str:
    return name.lower().replace("_", "-")


# ---------------------------------------------------------------------------------------------
# MANIFEST


@dataclass
class Manifest:
    python: str | None = None
    packages: dict[str, str] = field(default_factory=dict)
    pins: dict[str, str] = field(default_factory=dict)  # file -> sha256
    recipes: dict[str, str] = field(default_factory=dict)  # path -> sha256
    errors: list[str] = field(default_factory=list)


def parse_manifest(text: str) -> Manifest:
    m = Manifest()
    pythons = 0
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("x-"):
            continue
        word, *rest = line.split()
        where = f"MANIFEST:{n}"
        if word == "python" and len(rest) == 1 and re.fullmatch(r"3\.\d+\.\d+", rest[0]):
            pythons += 1
            m.python = rest[0]
        elif word == "package" and len(rest) == 2:
            if rest[0] in m.packages:
                m.errors.append(f"{where}: package {rest[0]} listed twice")
            m.packages[rest[0]] = rest[1]
        elif word == "pin" and len(rest) == 2 and re.fullmatch(r"[0-9a-f]{64}", rest[0]):
            m.pins[rest[1]] = rest[0]
        elif word == "recipe" and len(rest) == 2 and re.fullmatch(r"[0-9a-f]{64}", rest[0]):
            m.recipes[rest[1]] = rest[0]
        else:
            m.errors.append(f"{where}: not a python, package, pin or recipe line: {line!r}")
    if pythons != 1:
        m.errors.append(f"MANIFEST: {pythons} python lines; exactly one is required")
    for pkg in PACKAGES:
        if pkg not in m.packages:
            m.errors.append(f"MANIFEST: no package line for {pkg}")
    return m


def cpython_pin_name(version: str) -> str:
    return f"Python-{version}.tar.xz"


def is_version_of(file: str, pkg: str, version: str) -> bool:
    """Whether a pinned file name is exactly this package at this version (2.5.2 is not 2.5.20)."""
    prefix = norm(f"{pkg}-{version}")
    name = norm(file)
    if not name.startswith(prefix):
        return False
    rest = name[len(prefix) :]
    return rest == "" or rest.startswith(("-", ".tar", ".tgz", ".zip", ".whl", ".crate"))


# The package lines pinned by a Rust crate. A crate may share a Python package's name (the Rust
# library links the crate regex, and the zip holds the package regex), so every other package's
# pin is its sdist, wheel or archive, never a `.crate`, and these are pinned by their crate alone.
CRATE_PACKAGES = frozenset({"pyo3"})


def _pin_for(pkg: str, pins: dict[str, str]) -> str | None:
    """The pin a package line names: of its own kind, crate or not, and the package's name then a
    dash and its version's first digit, so pydantic-core's file is never pydantic's."""
    crate = norm(pkg) in CRATE_PACKAGES
    prefix = norm(pkg) + "-"
    for f in sorted(pins):
        name = norm(f)
        if f.endswith(".crate") != crate or not name.startswith(prefix):
            continue
        if name[len(prefix) : len(prefix) + 1].isdigit():
            return f
    return None


def manifest_pin_errors(m: Manifest, pin_list: dict[str, str]) -> list[str]:
    errors = []
    for f, sha in sorted(m.pins.items()):
        if pin_list.get(f) != sha:
            errors.append(f"pin {f} is not the line in downloads/SHA256SUMS")
    if m.python and cpython_pin_name(m.python) not in m.pins:
        errors.append(f"no pin named {cpython_pin_name(m.python)} for python {m.python}")
    for pkg, version in sorted(m.packages.items()):
        f = _pin_for(pkg, m.pins)
        if f is None:
            errors.append(f"no pin for package {pkg}")
        elif not is_version_of(f, pkg, version):
            errors.append(f"package {pkg} {version} does not match its pin {f}")
    for tool in ("wasi-sdk", "wasmtime"):
        if not any(norm(f).startswith(tool + "-") for f in m.pins):
            errors.append(f"no pin for {tool}")
    return errors


def recipe_files() -> dict[str, str]:
    """The files `recipe` lines must cover: tracked under recipes/ and scripts/, not benchmarks."""
    return {
        f: sha256_file(REPO / f)
        for f in tracked_files("recipes", "scripts")
        if not Path(f).name.startswith("bench_") and (REPO / f).is_file()
    }


def manifest_recipe_errors(m: Manifest, tree: dict[str, str]) -> list[str]:
    errors = []
    for f in sorted(set(tree) - set(m.recipes)):
        errors.append(f"stale artifact: {f} is not in MANIFEST")
    for f in sorted(set(m.recipes) - set(tree)):
        errors.append(f"stale artifact: MANIFEST names {f}, which the tree does not have")
    for f in sorted(set(tree) & set(m.recipes)):
        if tree[f] != m.recipes[f]:
            errors.append(f"stale artifact: {f} changed since the build")
    return errors


# ---------------------------------------------------------------------------------------------
# Licences


# A component whose tarball holds more than one top-level licence file, each a licence the user
# may choose, names the one the set takes; the first match in the tarball's order is read
# otherwise. zstd is BSD-3-Clause or GPLv2 at the user's choice, and its tarball lists COPYING
# (GPLv2) before LICENSE (BSD-3-Clause). The set takes BSD-3-Clause and does not ship GPLv2's
# text, which would suggest the set is under GPLv2.
# Rust's standard library and PyO3 are MIT or Apache-2.0, and the set takes MIT (constitution 4.12).
TOP_LICENCE = {
    "zstd": "LICENSE",
    "rust": "LICENSE-MIT",
    "pyo3": "LICENSE-MIT",
}


def _top_level_licence(archive: Path, component: str | None = None) -> bytes | None:
    """The top-level LICENSE / LICENSE.txt / COPYING of a source tarball or wheel, or the file
    TOP_LICENCE names for the component."""
    names = re.compile(r"(LICEN[CS]E(\.txt|\.rst|\.md)?|COPYING)", re.I)
    if component in TOP_LICENCE:
        names = re.compile(re.escape(TOP_LICENCE[component]))
    if archive.suffix == ".whl" or archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as z:
            for n in sorted(z.namelist()):
                parts = n.split("/")
                if ".dist-info" in parts[0] and names.fullmatch(parts[-1]):
                    return z.read(n)
        return None
    with tarfile.open(archive) as t:
        for member in t:
            parts = member.name.split("/")
            if len(parts) == 2 and member.isfile() and names.fullmatch(parts[1]):
                f = t.extractfile(member)
                return f.read() if f else None
    return None


# Licence text a notice must hold besides the top-level file, read from the same pinned archive:
# xz's library is under 0BSD, and SQLite's notice is the
# blessing at the head of sqlite3.h. libxml2's and libxslt's terms are in a top-level file named
# `Copyright`, which the top-level search does not match; qhull's in
# `COPYING.txt`. libjpeg-turbo's top-level LICENSE.md sends the library itself to the IJG License,
# which is its README.ijg.
BLESSING = b"The author disclaims copyright to this source code."
MORE_LICENCE = {
    "xz": "COPYING.0BSD",
    "sqlite": "sqlite3.h",
    "libxml2": "Copyright",
    "libxslt": "Copyright",
    "qhull": "COPYING.txt",
    "libjpeg-turbo": "README.ijg",
    "rust": "COPYRIGHT",
}
# A notice a component's file must hold that ships in another component's pinned archive, named
# here so it stays if that component's own list changes: contourpy's
# mpl2005 code came from GIST's gcntr.c, whose notice, the Regents of the University of
# California's, matplotlib ships as LICENSE/LICENSE_YORICK.
BORROWED_LICENCE = {"contourpy": ("matplotlib", "LICENSE/LICENSE_YORICK")}


def _more_licence(component: str, archive: Path) -> list[bytes]:
    if component not in MORE_LICENCE or archive.suffix in (".whl", ".zip"):
        return []
    want = MORE_LICENCE[component]
    with tarfile.open(archive) as t:
        for member in t:
            parts = member.name.split("/")
            if len(parts) == 2 and member.isfile() and parts[1] == want:
                f = t.extractfile(member)
                data = f.read() if f else b""
                if component != "sqlite":
                    return [data]
                return [BLESSING] if BLESSING in data else []
    return []


def _borrowed_licence(component: str, m: Manifest | None) -> list[bytes]:
    """The notice BORROWED_LICENCE names for a component, read from the other component's pinned
    archive; nothing when there is none, or when that archive is not here (presence only)."""
    if component not in BORROWED_LICENCE:
        return []
    other, member = BORROWED_LICENCE[component]
    archive = licence_source(other, m)
    if archive is None:
        return []
    with tarfile.open(archive) as t:
        for info in t:
            parts = info.name.split("/", 1)
            if len(parts) == 2 and parts[1] == member and info.isfile():
                f = t.extractfile(info)
                return [f.read() if f else b""]
    raise ValueError(f"{archive.name} holds no {member}")


def licence_source(component: str, m: Manifest | None) -> Path | None:
    """The pinned archive whose licence a component's notice must contain: the exact file the
    MANIFEST names, present in downloads/ and matching its pin. None means presence only."""
    if m is None or component in ("wasi-libc", "llvm-runtimes"):
        return None
    try:
        pinned = read_pin_list(DOWNLOADS / "SHA256SUMS")
    except (OSError, ValueError):
        return None
    from harness import needs, pins

    # a test source (an sdist or a release tag's archive the judge stages for a package's own
    # tests) is never what the product ships, so it never stands for a component's notice
    tests = [pins.SOURCE_PATTERNS[c] for c in needs.TEST_SOURCES]
    pinned = {f: h for f, h in pinned.items() if not any(t.fullmatch(f) for t in tests)}
    if component == "cpython":
        names = [cpython_pin_name(m.python)] if m.python else []
    else:
        # as its pin names it; Rust's notice is its standard library's, whose package line is
        # rust-std
        package = {"sqlite": "sqlite-autoconf", "rust": "rust-std"}.get(component, component)
        version = m.packages.get(package)
        # A source tarball before a wheel of the same version: numpy's host wheel (f2py's)
        # is a build tool, and numpy's notices are its sdist's.
        names = sorted(
            (f for f in pinned if version and is_version_of(f, package, version)),
            key=lambda f: (".tar." not in f, f),
        )
    for name in names:
        f = DOWNLOADS / name
        if name in pinned and f.is_file():
            if sha256_file(f) != pinned[name]:
                raise ValueError(f"downloads/{name} does not match its pin")
            return f
    return None


def licence_errors(directory: Path, m: Manifest | None) -> tuple[list[str], list[str], list[str]]:
    """(errors, components checked for content, components checked for presence only)."""
    errors, content, presence = [], [], []
    for c in LICENCE_COMPONENTS:
        f = directory / "LICENSES" / f"{c}.txt"
        if not f.is_file() or f.stat().st_size == 0:
            errors.append(f"LICENSES/{c}.txt is missing or empty")
            continue
        try:
            src = licence_source(c, m)
        except ValueError as e:
            errors.append(f"LICENSES/{c}.txt: {e}")
            continue
        text = _top_level_licence(src, c) if src else None
        wanted = ([text] if text is not None else []) + (_more_licence(c, src) if src else [])
        try:
            borrowed = _borrowed_licence(c, m) if src else []
        except ValueError as e:
            errors.append(f"LICENSES/{c}.txt: {e}")
            continue
        if not wanted:
            presence.append(c)
            continue
        content.append(c)
        body = f.read_bytes()
        if not all(w in body for w in wanted):
            errors.append(f"LICENSES/{c}.txt does not contain the licence of {src.name}")
        if not all(w in body for w in borrowed):
            other, member = BORROWED_LICENCE[c]
            errors.append(f"LICENSES/{c}.txt does not contain {other}'s {member}")
    return errors, content, presence


def read_member(archive: Path, name: str) -> bytes:
    with zipfile.ZipFile(archive) as z:
        return z.read(name)


def zip_members(archive: Path) -> list[zipfile.ZipInfo]:
    with zipfile.ZipFile(io.BytesIO(archive.read_bytes())) as z:
        return z.infolist()
