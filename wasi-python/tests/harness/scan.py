"""Repository scanners behind the `rules` and `v1.5` checks. Each returns a list of findings,
one line each; an empty list means the rule holds."""

from __future__ import annotations

import ast
import bisect
import fnmatch
import io
import json
import posixpath
import re
import shlex
import subprocess
import tempfile
import tokenize
import tomllib
import warnings
from collections.abc import Callable, Iterable
from pathlib import Path

from harness import history, news, paths

SKIP_PARTS = {"__pycache__", ".venv", ".pytest_cache", ".ruff_cache"}


def files_under(root: Path, *subdirs: str) -> list[Path]:
    out = []
    for sub in subdirs:
        base = root / sub
        if base.is_file():
            out.append(base)
        elif base.is_dir():
            out += [
                p for p in sorted(base.rglob("*")) if p.is_file() and not SKIP_PARTS & set(p.parts)
            ]
    return out


def _text(p: Path) -> str | None:
    try:
        return p.read_text()
    except (UnicodeDecodeError, OSError):
        return None


def rel(p: Path, root: Path) -> str:
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return str(p)


# ---------------------------------------------------------------------------------------------
# No embedder names in code


def read_names(path: Path) -> list[str]:
    return [
        line.strip().lower()
        for line in path.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def embedder_hits(root: Path, subdirs: Iterable[str], names: list[str]) -> list[str]:
    hits = []
    for p in files_under(root, *subdirs):
        r = rel(p, root)
        for name in names:
            if name in r.lower():
                hits.append(f"{r}: in the file's path")
        text = _text(p)
        if text is None:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if p.suffix == ".patch" and not _our_patch_line(line):
                continue  # a patch's context and removed lines are upstream's text
            low = line.lower()
            if any(name in low for name in names):
                hits.append(f"{r}:{n}")
    return hits


def _our_patch_line(line: str) -> bool:
    """A patch line this project wrote: an added line, or one naming a file."""
    if line.startswith(("+++", "---")):
        return True
    return line.startswith(("+", "diff --git "))


# ---------------------------------------------------------------------------------------------
# No test reads a clock

CLOCK = re.compile(
    r"\btime\.(time|perf_counter|monotonic|process_time|thread_time)(_ns)?\b"
    r"|\bdatetime\.(now|utcnow|today)\b|\bdate\.today\b|\btimeit\b"
    r"|\bfrom\s+time\s+import\b"
)


def clock_hits(files: Iterable[Path], root: Path) -> list[str]:
    hits = []
    for p in files:
        if p.suffix != ".py":
            continue
        for n, line in enumerate((_text(p) or "").splitlines(), 1):
            if CLOCK.search(line.split("#", 1)[0]):
                hits.append(f"{rel(p, root)}:{n}: {line.strip()}")
    return hits


# ---------------------------------------------------------------------------------------------
# Build scripts


def is_shell(p: Path) -> bool:
    if p.suffix == ".sh":
        return True
    first = (_text(p) or "").split("\n", 1)[0]
    return first.startswith("#!") and ("sh" in first.split("/")[-1])


def _code_lines(p: Path) -> list[tuple[int, str]]:
    """Lines of a shell script with full-line comments dropped."""
    return [
        (n, line)
        for n, line in enumerate((_text(p) or "").splitlines(), 1)
        if not line.lstrip().startswith("#")
    ]


FETCH = re.compile(r"\b(curl|wget|git\s+clone|uv\s+pip|uv\s+add|pip3?\s+install)\b")


def offline_install(line: str) -> bool:
    """An install that cannot fetch: from local, hash-checked files only.
    It exempts a line only when `uv pip` is the line's one fetch word."""
    words = [m.group(1) for m in FETCH.finditer(line)]
    return (
        len(words) == 1
        and re.fullmatch(r"uv\s+pip", words[0]) is not None
        and re.search(r"\buv\s+pip\s+install\b", line) is not None
        and all(flag in line.split() for flag in ("--offline", "--no-index", "--require-hashes"))
        and "://" not in line
    )


def every_file(base: Path) -> list[Path]:
    """Every file under a directory, at any depth, bytecode caches left out."""
    return [p for p in sorted(base.rglob("*")) if p.is_file() and "__pycache__" not in p.parts]


def fetch_hits(scripts: list[Path], allowed: str, root: Path) -> list[str]:
    hits = []
    for p in scripts:
        if p.name == allowed:
            continue
        lines = _code_lines(p) if is_shell(p) else enumerate((_text(p) or "").splitlines(), 1)
        for n, line in lines:
            if FETCH.search(line) and not offline_install(line):
                hits.append(f"{rel(p, root)}:{n}: {line.strip()[:100]}")
    return hits


BARE_PY = re.compile(r"(?:^|[;&|(`]|\$\(|\bthen\b|\bdo\b)\s*(python3?|pip3?)(?=\s|$)")


def bare_python_hits(scripts: list[Path], root: Path) -> list[str]:
    hits = []
    for p in scripts:
        if not is_shell(p):
            continue
        for n, line in _code_lines(p):
            if BARE_PY.search(line):
                hits.append(f"{rel(p, root)}:{n}: {line.strip()[:100]}")
    return hits


URL = re.compile(r"https?://[^\s\"')]+")
GET = re.compile(r"^\s*(?:get|research|tests)\s+(https?://\S+)(?:\s+(\S+))?", re.M)


# `rm` as a word anywhere (after `if`, `!`, `xargs`, `command`, an assignment...), or `\rm`,
# `/bin/rm`, `/usr/bin/rm`; a string or a trailing comment can match too, which fails closed.
RM = re.compile(r"(?<![\w./-])(?:\\|/(?:usr/)?bin/)?rm((?:\s+-[-A-Za-z]+)+)")
REMOVE_SH = "scripts/steps/remove.sh"


def _recursive_force(flags: str) -> bool:
    short = "".join(t[1:] for t in flags.split() if not t.startswith("--"))
    long = {t for t in flags.split() if t.startswith("--")}
    recursive = bool(set(short) & {"r", "R"}) or "--recursive" in long
    return recursive and ("f" in short or "--force" in long)


def bare_rm_hits(scripts: list[Path], root: Path) -> list[str]:
    """A recursive, forced `rm` in a build script outside remove.sh, in any spelling (`-rf`,
    `-fr`, `-Rf`, `-r -f`, `--recursive --force`): Finder can make it fail, so every removal goes
    through `remove`, which retries."""
    hits = []
    for p in scripts:
        if not is_shell(p) or rel(p, root) == REMOVE_SH:
            continue
        joined: list[tuple[int, str]] = []  # a line ending in `\` continues on the next
        for n, line in _code_lines(p):
            if joined and joined[-1][1].endswith("\\"):
                joined[-1] = (joined[-1][0], joined[-1][1][:-1] + " " + line)
            else:
                joined.append((n, line.rstrip()))
        for n, line in joined:
            if any(_recursive_force(m.group(1)) for m in RM.finditer(line)):
                hits.append(f"{rel(p, root)}:{n}: {line.strip()[:100]}")
    return hits


def url_errors(download_script: Path, pinned: Iterable[str]) -> list[str]:
    """Every pin is named on a `get <url> <name>` line (or is a literal URL's basename)."""
    text = _text(download_script) or ""
    basenames = {u.rstrip("/").rsplit("/", 1)[-1] for u in URL.findall(text)}
    basenames |= {name for _, name in GET.findall(text) if name}
    return [
        f"{name}: no literal URL ends in it in {download_script.name}"
        for name in sorted(pinned)
        if name not in basenames
    ]


def download_script_errors(download_script: Path) -> list[str]:
    text = "\n".join(line for _, line in _code_lines(download_script))
    errors = []
    if not re.search(r"(shasum\s+-a\s*256|sha256sum)\b[^\n]*\s-c\b[^\n]*SHA256SUMS", text):
        errors.append("it never checks the downloads against SHA256SUMS (`shasum -a 256 -c`)")
    if re.search(r"(>{1,2}\s*\S*SHA256SUMS|\btee\b[^\n]*SHA256SUMS)", text):
        errors.append("it writes SHA256SUMS instead of only reading it")
    return errors


PATH_TOKEN = re.compile(r"(?:\$HERE|\$\{HERE\}|@S12@|@ROOT@)/([A-Za-z0-9_.][\w./-]*)")
GENERATED_ROOTS = {"build", "downloads", ".venv-build"}


def recipe_path_errors(files: Iterable[Path], root: Path) -> list[str]:
    errors = []
    for p in files:
        for n, line in enumerate((_text(p) or "").splitlines(), 1):
            for token in PATH_TOKEN.findall(line):
                token = token.rstrip(".")
                if token.split("/")[0] in GENERATED_ROOTS:
                    continue
                if not (root / token).exists():
                    errors.append(f"{rel(p, root)}:{n}: names {token}, which does not exist")
    return errors


def toolchain_errors(pinned: Iterable[str]) -> list[str]:
    names = [n.lower() for n in pinned]
    errors = []
    for tool in ("wasi-sdk", "wasmtime"):
        mine = [n for n in names if n.startswith(tool + "-")]
        if not any("x86_64-linux" in n or "linux-x86_64" in n for n in mine):
            errors.append(f"{tool}: no Linux x86_64 pin")
        if not any("arm64-macos" in n or "aarch64-macos" in n for n in mine):
            errors.append(f"{tool}: no macOS arm64 pin")
    return errors


CPP_EH_FLAGS = ("'-fwasm-exceptions'", "'-wasm-use-legacy-eh=false'")
CPP_CROSS_FILES = (
    "recipes/wasi-numpy.cross",
    "recipes/wasi-pandas.cross",
    "recipes/wasi-plot-libs.cross",
    "recipes/wasi-matplotlib.cross",
    "recipes/wasi-scipy.cross",  # added for scipy
    "recipes/wasi-sklearn.cross",  # added for scikit-learn
)
# kiwisolver's C++ is compiled by step 55 itself: its flags variable, and the compile that uses it.
CPP_DIRECT = "scripts/steps/55_matplotlib.sh"
CPP_EH_AGAINST = ("'-fno-exceptions'", "'-wasm-use-legacy-eh=true'", "'-fno-wasm-exceptions'")
CPP_SETUP_CROSS = '--cross-file "$B/wasi-matplotlib.cross"'


def cpp_exception_errors(root: Path) -> list[str]:
    """Every C++ object is compiled, and the binary linked, for standard-form exceptions:
    a cross file without the flags compiles C++ whose `throw` is never caught. Every
    C++ build is judged: numpy's and pandas' cross files, HarfBuzz's (step 37),
    matplotlib's, kiwisolver's compile line in step 55, and contourpy's configure there, with
    matplotlib's cross file."""
    errors = []
    for cross in CPP_CROSS_FILES:
        lines = [t for t in (root / cross).read_text().splitlines() if t.startswith("cpp_args")]
        if len(lines) != 1:
            errors.append(f"{cross}: {len(lines)} cpp_args lines, not 1")
            continue
        errors += [f"{cross}: cpp_args lacks {f}" for f in CPP_EH_FLAGS if f not in lines[0]]
        errors += [f"{cross}: cpp_args has {f}" for f in CPP_EH_AGAINST if f in lines[0]]
    direct = (root / CPP_DIRECT).read_text().splitlines()
    flags = [t for t in direct if t.startswith("CXX_EH=")]
    if len(flags) != 1:
        errors.append(f"{CPP_DIRECT}: {len(flags)} CXX_EH= lines, not 1")
    else:
        errors += [
            f"{CPP_DIRECT}: CXX_EH lacks {f}" for f in CPP_EH_FLAGS if f[1:-1] not in flags[0]
        ]
        errors += [f"{CPP_DIRECT}: CXX_EH has {f}" for f in CPP_EH_AGAINST if f[1:-1] in flags[0]]
    compiles = [t for t in direct if t.lstrip().startswith("$CXX ")]
    if not compiles or not all("$CXX_EH" in t for t in compiles):
        errors.append(f"{CPP_DIRECT}: a $CXX compile without $CXX_EH")
    # contourpy's C++ is configured by step 55 with matplotlib's cross file:
    # every meson setup there names it, and one of them is contourpy's.
    setups = [t for t in direct if t.lstrip().startswith("meson setup ")]
    if not all(CPP_SETUP_CROSS in t for t in setups):
        errors.append(f"{CPP_DIRECT}: a meson setup without {CPP_SETUP_CROSS}")
    if not any('"$B/contourpy-build"' in t for t in setups):
        errors.append(f"{CPP_DIRECT}: no meson setup of contourpy-build")
    link = (root / "scripts/steps/60_link.sh").read_text().splitlines()
    if not any("-lunwind" in t and t.lstrip().startswith("echo") for t in link):
        errors.append("scripts/steps/60_link.sh: Setup.local does not link -lunwind")
    flag = 'LDFLAGS_NODIST="-fwasm-exceptions"'
    for target in ("make -j8 all", "make -n python.wasm"):
        calls = [t for t in link if t.lstrip().startswith(target)]
        if not calls or not all(flag in t for t in calls):
            errors.append(f"scripts/steps/60_link.sh: `{target}` without {flag}")
    return errors


def pure_python_errors(pinned: Iterable[str]) -> list[str]:
    names = [paths.norm(n) for n in pinned]
    return [
        f"{pkg}: not pinned"
        for pkg in ("python-dateutil", "tzdata", "six")
        if not any(n.startswith(pkg + "-") for n in names)
    ]


# ---------------------------------------------------------------------------------------------
# Context documents

SPEC_HEADER = ("Status", "Owner", "Kind", "Depends on", "Research it stands on")
SPEC_SECTIONS = ("Decisions", "Intent", "Design", "Scope", "Acceptance criteria", "Landing notes")


def spec_shape_errors(path: Path) -> list[str]:
    text = path.read_text()
    errors = []
    for field in SPEC_HEADER:
        if not re.search(rf"^- \*\*{re.escape(field)}:\*\*", text, re.M):
            errors.append(f"{path.name}: no '{field}' header line")
    for section in SPEC_SECTIONS:
        if not re.search(rf"^## {re.escape(section)}\s*$", text, re.M):
            errors.append(f"{path.name}: no '## {section}' section")
    return errors


def strip_code(text: str) -> str:
    text = re.sub(r"^```.*?^```", "", text, flags=re.M | re.S)
    return re.sub(r"`[^`\n]*`", "", text)


OPEN = re.compile(r"\bTBD\b|\bTODO\b|open question", re.I)


def open_question_hits(path: Path) -> list[str]:
    hits = []
    for line in strip_code(path.read_text()).splitlines():
        if line.startswith("#") and "question" in line.lower():
            hits.append(f"{path.name}: a questions heading: {line.strip()}")
        elif OPEN.search(line):
            hits.append(f"{path.name}: {line.strip()[:100]}")
    return hits


def status_line(text: str) -> str:
    m = re.search(r"^- \*\*Status:\*\*(.*)$", text, re.M)
    return m[1].strip().lower() if m else ""


def landed_review_errors(path: Path, reviews: Path) -> list[str]:
    text = path.read_text()
    if not status_line(text).startswith("landed"):
        return []
    notes = text.split("## Landing notes", 1)[-1]
    cited = re.findall(r"reviews/([\w.-]+\.md)", notes)
    if not cited:
        return [f"{path.name}: landed, but its landing notes cite no review"]
    return [
        f"{path.name}: cites reviews/{c}, which does not exist"
        for c in cited
        if not (reviews / c).is_file()
    ]


STRUCTURAL_ROWS = (
    ("R1", "Contract"),
    ("R2", "Safety"),
    ("R3", "Layering"),
    ("R4", "Process state"),
    ("R5", "Portability"),
    ("R6", "Testability"),
    ("R7", "Evolvability"),
    ("R8", "Operability"),
)
RELEASE_VERSION = re.compile(r"^\d+\.\d+\.\d+$")  # X.Y.Z with no aN, bN or rcN (release/version.py)


def structural_review_errors(version: str, reviews: Path) -> list[str]:
    """A released version has its structural review of src/ under reviews/, named
    `<version>-structural-review-YYYY-MM-DD.md`, and the review scores every row of the rubric
    (AGENTS.md, "Structure is reviewed"). A prerelease needs none from the judge: its string is
    what the tree carries all cycle."""
    if not RELEASE_VERSION.match(version):
        return []
    name = re.compile(rf"^{re.escape(version)}-structural-review-\d{{4}}-\d{{2}}-\d{{2}}\.md$")
    found = sorted(p for p in reviews.glob("*.md") if name.match(p.name))
    if not found:
        return [f"{version} is a release; reviews/ has no {version}-structural-review-<date>.md"]
    errors = []
    for p in found:
        text = p.read_text()
        for tag, row in STRUCTURAL_ROWS:
            if not re.search(rf"\b{tag}\b", text) or row.lower() not in text.lower():
                errors.append(f"{p.name}: does not score {tag} ({row})")
    return errors


# The last release whose notes were read in a review file of their own; from the next one, the
# read is a section of the release's review against its threat model, so the preparation
# carries two files.
LAST_SEPARATE_NOTES_READ = (0, 1, 2)
NOTES_SECTION = re.compile(r"^## Release notes[ \t]*\n(.*?)(?=^## |\Z)", re.M | re.S)


def _dated_reviews(reviews: Path, version: str, kind: str) -> list[Path]:
    """The review files `<version>-<kind>-YYYY-MM-DD.md`, oldest first."""
    name = re.compile(rf"^{re.escape(version)}-{kind}-\d{{4}}-\d{{2}}-\d{{2}}\.md$")
    return sorted(p for p in reviews.glob("*.md") if name.match(p.name))


def release_notes_read_errors(version: str, reviews: Path) -> list[str]:
    """A released version whose notes are written for the reader has those notes read by someone
    who wrote none of them, in a `## Release notes` section, with text under it, of its review
    against the threat model, `<version>-security-review-YYYY-MM-DD.md`. A release up to 0.1.2
    may instead have had the read in a file of its own,
    `<version>-release-notes-review-YYYY-MM-DD.md`, ending with its verdict, as 0.1.2's was. A
    prerelease needs none from the judge: its string is what the tree carries all cycle; nor
    does a version whose notes were published in the older shape."""
    if not RELEASE_VERSION.match(version) or not news.is_reader_version(version):
        return []
    for p in _dated_reviews(reviews, version, "security-review"):
        m = NOTES_SECTION.search(p.read_text(encoding="utf-8"))
        if m and m[1].strip():
            return []
    separate = _dated_reviews(reviews, version, "release-notes-review")
    if separate and tuple(int(x) for x in version.split(".")) <= LAST_SEPARATE_NOTES_READ:
        return [
            f"{p.name}: has no ## Verdict section"
            for p in separate
            if not re.search(r"^## Verdict\s*$", p.read_text(encoding="utf-8"), re.M)
        ]
    return [
        f"{version} is a release; reviews/ has no {version}-security-review-<date>.md with a "
        "## Release notes section"
    ]


KIND_LINE = re.compile(r"^- \*\*Kind:\*\*(.*?)(?=^- \*\*|^## )", re.M | re.S)
STRUCTURAL_TOKEN = "**structural**"


def structural_spec_review_errors(path: Path, reviews: Path) -> list[str]:
    """A specification whose Kind line carries the bold token **structural** cites, once its
    Status begins with built or landed, its own review before build, a file named
    `NNN-<slug>-spec-YYYY-MM-DD.md` among the reviews, and the file exists: the mirror of
    landed_review_errors for the review before build."""
    text = path.read_text()
    kind = KIND_LINE.search(text)
    if kind is None or STRUCTURAL_TOKEN not in kind[1]:
        return []
    status = status_line(text).replace("*", "")
    if not re.match(r"(built|landed)\b", status):
        return []
    number = path.name.split("-", 1)[0]
    cited = [
        c
        for c in re.findall(r"reviews/([\w.-]+\.md)", text)
        if c.startswith(f"{number}-") and "-spec-" in c
    ]
    if not cited:
        missing = f"reviews/{number}-<slug>-spec-<date>.md"
        return [f"{path.name}: structural and built, but cites no {missing}"]
    return [
        f"{path.name}: cites reviews/{c}, which does not exist"
        for c in cited
        if not (reviews / c).is_file()
    ]


def memo_label_errors(path: Path) -> list[str]:
    text = path.read_text()
    if "placeholder" in status_line(text):
        return []
    if re.search(r"\b(EXECUTED|READ|INFERRED)\b", text):
        return []
    return [f"{path.name}: no EXECUTED, READ or INFERRED label"]


def prior_art_errors(prior_art: Path) -> list[str]:
    index = (prior_art / "README.md").read_text()
    rows = {}
    for line in index.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        m = re.fullmatch(r"`([^`]+)`.*", cells[0]) if cells else None
        if m and len(cells) >= 3:
            rows[m[1]] = cells[2]
    errors = []
    for d in sorted(p for p in prior_art.iterdir() if p.is_dir()):
        if d.name not in rows or not rows[d.name]:
            errors.append(f"{d.name}: no row with a licence in context/prior_art/README.md")
        if not any(re.match(r"(licen[cs]e|copying)", f.name, re.I) for f in d.iterdir()):
            errors.append(f"{d.name}: no licence file in the clone")
    return errors


# ---------------------------------------------------------------------------------------------
# How a check reports its findings


LINE_REF = re.compile(r":\d+(?=[:\s]|$)")


def digest(findings: list[str]) -> str:
    """A short hash of the exact set of findings. A gap matches it, so a gap admits exactly
    the findings it was written for: one more, or one fewer, is a different failure. Line
    numbers are left out, so an edit that only moves a finding does not disturb its gap."""
    return paths.sha256_bytes("\n".join(sorted(LINE_REF.sub("", f) for f in findings)).encode())[
        :12
    ]


def report(findings: list[str], what: str = "findings") -> str:
    shown = "; ".join(findings[:5]) + (f"; +{len(findings) - 5} more" if len(findings) > 5 else "")
    return f"{what}: {len(findings)} finding(s), digest {digest(findings)}: {shown}"


# The prefix of a class check's second line: every member its list gained and lost.
MOVED = "moved: "


def moved(findings: list[str]) -> str:
    """Every `+id` and `-id` of a class's findings, none cut, or "" when there are none. The
    report's first line shows five findings, and the members come first, so without this line a
    job log would name none of the tests a re-pin needs."""
    moves = [f for f in findings if f.startswith(("+", "-"))]
    return MOVED + "; ".join(moves) if moves else ""


def moved_line(message: str) -> str:
    """A failure message's moved line, whole, or "" when it has none. pytest indents an assertion
    message's later lines, so the line is found by its prefix once stripped."""
    lines = (line.strip() for line in message.splitlines())
    return next((line for line in lines if line.startswith(MOVED)), "")


# ---------------------------------------------------------------------------------------------
# A workflow's text


def without_comments(text: str) -> str:
    """The workflow with its comments removed, so a commented-out step or name counts for nothing:
    whole-line comments, and trailing ` # …` comments."""
    out = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        out.append(re.sub(r"\s+#\s.*$", "", line))
    return "\n".join(out) + "\n"


def without_expressions(text: str) -> str:
    """The text with every `${{ … }}` expression removed: an expression's `||` picks a value and
    is no shell's way to carry on past a failure."""
    return re.sub(r"\$\{\{.*?\}\}", "", text)


def workflow_jobs(text: str) -> dict[str, list[str]]:
    """The workflow's jobs, each as its lines, read as text (the judge has no YAML library): a job
    starts at a two-space-indented `name:` line under `jobs:`."""
    jobs: dict[str, list[str]] = {}
    current: list[str] | None = None
    in_jobs = False
    for line in text.splitlines():
        if line.startswith("jobs:"):
            in_jobs = True
            continue
        if not in_jobs:
            continue
        m = re.fullmatch(r"  ([A-Za-z0-9_-]+):\s*", line)
        if m:
            current = jobs.setdefault(m[1], [])
        elif line and not line.startswith(" "):
            in_jobs, current = False, None
        elif current is not None:
            current.append(line)
    return jobs


# ---------------------------------------------------------------------------------------------
# The build hosts

HOST_NAMES = (
    "WASI_SDK_DIR",
    "WASMTIME_DIR",
    "HOST_PYTHON_ARCHIVE",
    "CYTHON_WHEEL",
    "NINJA_WHEEL",
    "RUSTC_ARCHIVE",
    "CARGO_ARCHIVE",
    "RUST_STD_ARCHIVE",
)
# The file in downloads/ each host name stands for: a directory name is its tarball's stem.
HOST_FILE = {"WASI_SDK_DIR": "{}.tar.gz", "WASMTIME_DIR": "{}.tar.xz"}
CONF_HOST_LINE = re.compile(rf"^([A-Z][A-Z0-9_]*?)_({'|'.join(HOST_NAMES)})=(\S+)$", re.M)
SH_HOST_KEY = re.compile(r"\bHOST_KEY=([A-Z][A-Z0-9_]*)")


def host_case_branches(text: str) -> dict[str, list[str]]:
    """The file names the `get` lines fetch in each branch of the download script's
    `case "$HOST_KEY" in … esac`."""
    branches: dict[str, list[str]] = {}
    current: list[str] | None = None
    inside = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            continue
        if re.fullmatch(r'case\s+"?\$\{?HOST_KEY\}?"?\s+in', s):
            inside = True
        elif inside and s == "esac":
            break
        elif inside and (m := re.fullmatch(r"([A-Z][A-Z0-9_]*)\)", s)):
            current = branches.setdefault(m[1], [])
        elif inside and s == ";;":
            current = None
        elif inside and current is not None and (g := GET.match(line)):
            current.append(g[2] or g[1].rstrip("/").rsplit("/", 1)[-1])
    return branches


def host_table_errors(
    conf: str, sh_keys: Iterable[str], py_keys: Iterable[str], download: str, pinned: Iterable[str]
) -> list[str]:
    """Every build host has all its host names in `line.conf`; each names a pinned file that the
    download script fetches in that host's own `case` branch; and `line.conf`, `line.sh`,
    `line.py` and `00_download.sh` know the same hosts."""
    pinned = set(pinned)
    table: dict[str, dict[str, str]] = {}
    for key, name, value in CONF_HOST_LINE.findall(conf):
        table.setdefault(key, {})[name] = value
    errors = [
        f"line.conf: {name} is set for every host, not per host key"
        for name in HOST_NAMES
        if re.search(rf"^{name}=", conf, re.M)
    ]
    if not table:
        errors.append("line.conf: no host key names a host's inputs")
    branches = host_case_branches(download)
    for where, keys in (
        ("line.sh", set(sh_keys)),
        ("line.py", set(py_keys)),
        ("00_download.sh", set(branches)),
    ):
        if keys != set(table):
            errors.append(f"{where}: hosts {sorted(keys)}, but line.conf has {sorted(table)}")
    for key in sorted(table):
        for name in HOST_NAMES:
            value = table[key].get(name)
            if value is None:
                errors.append(f"line.conf: no {key}_{name}")
                continue
            file = HOST_FILE.get(name, "{}").format(value)
            if file not in pinned:
                errors.append(f"{key}_{name}: {file} is not pinned")
            if file not in branches.get(key, []):
                errors.append(f"{key}_{name}: {file} is not fetched in the {key} branch")
    return errors


# ---------------------------------------------------------------------------------------------
# The compiler each host runs: each host's own
# pinned clang, natively. One host key carries the five emulation names: the fallback, switched off,
# runnable by one line (COMPILER_SDK_DIR naming another host's SDK).

COMPILER_NAME = "COMPILER_SDK_DIR"
EMULATION_NAMES = (
    "EMULATOR_DEB",
    "AARCH64_LIBC_DEB",
    "AARCH64_LIBSTDCXX_DEB",
    "AARCH64_LIBGCC_DEB",
    "AARCH64_LIBTINFO_DEB",
)
CONF_COMPILER_LINE = re.compile(
    rf"^([A-Z][A-Z0-9_]*?)_({'|'.join((COMPILER_NAME, *EMULATION_NAMES))})=(\S+)$", re.M
)
# What step 10's code must name: the launcher, the guest's root and its empty loader cache, and
# the gate's probes (the InstalledDir, the cpp mode, the loader-cache trace).
STEP_10_WORDS = ("clang-emulated", "aarch64-root", "ld.so.cache", "InstalledDir", "clang-cpp")
STEP_10_STRACE = re.compile(r"qemu-aarch64\S*\s+-strace\b")
LAUNCHER_FLAGS = ("-U LD_PRELOAD", "-U LD_LIBRARY_PATH", "-U LD_AUDIT")
# The name the launcher was called by -> the driver mode it must add (None: no mode).
LAUNCHER_MODES = {"clang": None, "clang++": "--driver-mode=g++", "clang-cpp": "--driver-mode=cpp"}


def code_text(p: Path) -> str | None:
    """A shell script's text with its full-line comments dropped, or None if it is missing."""
    return "\n".join(line for _, line in _code_lines(p)) if p.is_file() else None


def _maps(launcher: str, name: str, mode: str | None) -> bool:
    """The launcher has a `case` arm for the name, adding exactly its mode (or none)."""
    arm = re.search(rf"^\s*{re.escape(name)}\)(.*)$", launcher, re.M)
    if arm is None:
        return False
    return mode in arm[1] if mode else "--driver-mode" not in arm[1]


def compiler_table_errors(
    conf: str, download: str, pinned: Iterable[str], step_10: str, launcher: str | None
) -> list[str]:
    """Every rule of the build hosts' compiler table, one line
    per breach. Each host's COMPILER_SDK_DIR is its own SDK, or another host's own SDK while the
    key carries all five emulation names (the fallback's switch thrown). Exactly one key carries
    the five names, each pinned and fetched in its branch, and that branch fetches another host's
    SDK for the fallback's compiler. `step_10` and `launcher` are scripts/steps/10_tools.sh and
    scripts/clang-emulated without their comment lines (None: the launcher is missing), so a
    comment satisfies nothing."""
    pinned = set(pinned)
    own = {k: v for k, name, v in CONF_HOST_LINE.findall(conf) if name == "WASI_SDK_DIR"}
    table: dict[str, dict[str, str]] = {}
    for key, name, value in CONF_COMPILER_LINE.findall(conf):
        table.setdefault(key, {})[name] = value
    branches = host_case_branches(download)
    errors = [
        f"line.conf: {name} is set for every host, not per host key"
        for name in (COMPILER_NAME, *EMULATION_NAMES)
        if re.search(rf"^{name}=", conf, re.M)
    ]
    carriers = [k for k in sorted(table) if any(n in table[k] for n in EMULATION_NAMES)]
    if not carriers:
        errors.append("no host key carries the emulation names (the fallback is gone)")
    elif len(carriers) > 1:
        errors.append(f"{' and '.join(carriers)} both carry the emulation names")
    for key in sorted(own):
        names = table.get(key, {})
        compiler = names.get(COMPILER_NAME)
        if compiler is None:
            errors.append(f"line.conf: no {key}_{COMPILER_NAME}")
            continue
        have = [n for n in EMULATION_NAMES if n in names]
        if 0 < len(have) < len(EMULATION_NAMES):
            errors.append(f"{key} has {len(have)} of the five emulation names")
        files: dict[str, str] = {}
        if compiler != own[key]:
            if compiler not in own.values():
                errors.append(f"{key}_{COMPILER_NAME}: {compiler} is no host's own WASI_SDK_DIR")
            if not have:
                errors.append(
                    f"{key} compiles with another host's SDK but lacks the five emulation names"
                )
            files[COMPILER_NAME] = f"{compiler}.tar.gz"
        if len(have) == len(EMULATION_NAMES):
            files.update({n: names[n] for n in have})
            foreign = [f"{v}.tar.gz" for k, v in own.items() if k != key]
            if not any(f in branches.get(key, []) for f in foreign):
                errors.append(
                    f"{key}'s branch fetches no other host's SDK (the fallback's compiler)"
                )
        for name, file in files.items():
            if file not in pinned:
                errors.append(f"{key}_{name}: {file} is not pinned")
            if file not in branches.get(key, []):
                errors.append(f"{key}_{name}: {file} is not fetched in the {key} branch")
    errors += [f"10_tools.sh does not name {w}" for w in STEP_10_WORDS if w not in step_10]
    if not STEP_10_STRACE.search(step_10):
        errors.append("10_tools.sh does not trace the guest's loader (qemu-aarch64 -strace)")
    if launcher is None:
        return [*errors, "scripts/clang-emulated is missing"]
    errors += [
        f"scripts/clang-emulated does not pass {f}" for f in LAUNCHER_FLAGS if f not in launcher
    ]
    if not (re.search(r"\bQEMU_", launcher) and re.search(r"\bunset\b", launcher)):
        errors.append("scripts/clang-emulated does not unset the QEMU_ variables")
    errors += [
        f"scripts/clang-emulated does not map {name} to {mode or 'no mode'}"
        for name, mode in LAUNCHER_MODES.items()
        if not _maps(launcher, name, mode)
    ]
    return errors


# ---------------------------------------------------------------------------------------------
# Every compile contracts nothing: -ffp-contract=off lives in the
# toolchain's own clang.cfg and clang++.cfg, written by step 10, and nothing on any compiler's
# command line may override it.

# The options that override or drop the configuration file, as whole
# tokens; any -ffp-contract= value but off is one too (fp_override).
FP_CONTRACT_OVERRIDES = (
    "-ffp-model=",
    "-ffast-math",
    "-Ofast",
    "-funsafe-math-optimizations",
    "--no-default-config",
    "--config",
)
FP_FLAG = "-ffp-contract=off"
# The meson builds, by their folder under build/: every one's compile_commands.json is a compile
# record the judge reads; a specification that adds a meson build extends this.
MESON_BUILDS = (
    "numpy-build",
    "pandas-build",
    "freetype-build",
    "harfbuzz-build",
    "sheenbidi-build",
    "libraqm-build",
    "matplotlib-build",
    "contourpy-build",  # added for matplotlib's contours
    "scipy-build",  # added for scipy
    "sklearn-build",  # added for scikit-learn
    "statsmodels-build",  # added for statsmodels
    "pixman-build",  # added for cairo
    "cairo-build",
)
# The Makefiles autoconf generates for the C libraries (libxml2's and libxslt's), and
# step 60's two command files.
AUTOCONF_MAKEFILES = (
    "zlib-build/Makefile",
    "xz-build/Makefile",
    "xz-build/src/liblzma/Makefile",
    "libxml2-build/Makefile",
    "libxslt-build/Makefile",
    "libxslt-build/libxslt/Makefile",
    "libxslt-build/libexslt/Makefile",
)
LINK_RECORDS = ("link/make-n.txt", "link/reactor-commands.txt")
CPYTHON_MAKEFILE = "Python-*/cross-build/wasm32-wasip1/Makefile"
# What step 10's code must name: the two files, the flag, and the -### probe, matched on its -cc1
# line.
STEP_10_FP_WORDS = ("clang.cfg", "clang++.cfg", FP_FLAG, "-###", "-cc1")
# A source pragma that turns contraction back on inside a block.
FP_PRAGMA = re.compile(r"FP_CONTRACT\s+ON\b|\bfp\s+contract\s*\(\s*(?:on|fast)\s*\)")
SOURCE_SUFFIXES = {".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".pyx", ".pxd", ".pxi"}
_MAKE_ASSIGNMENT = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*[:?+]?=(.*)$")
_FLAG_VARIABLE = re.compile(r"^(CC|CXX|CPP)$|CFLAGS|CXXFLAGS|CPPFLAGS|CCSHARED|OPT")
_COMPILER_TOKEN = re.compile(r"^(\$\((?:CC|CXX|CPP)\)|\S*clang(?:\+\+)?)$")


def fp_override(token: str) -> str | None:
    """The banned option a whole token is, or None."""
    if token.startswith("-ffp-contract="):
        return None if token == FP_FLAG else token
    for option in FP_CONTRACT_OVERRIDES:
        if option.endswith("="):
            if token.startswith(option):
                return token
        elif token == option or token.startswith(option + "="):
            return token
    return None


def _tokens(text: str) -> list[str]:
    try:
        return shlex.split(text, posix=True)
    except ValueError:
        return text.split()


_ASSIGNED = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=(.*)$")


def fp_hits(text: str) -> list[str]:
    """The banned options among the whole tokens of one command line or variable value. A token is
    read without the brackets, commas and quotes a meson list or a Makefile puts around it; a
    quoted multi-flag string (`CXX_EH="-fwasm-exceptions … -ffp-model=precise"`) is split again on
    whitespace, and a leading `NAME=` is dropped (`CFLAGS=-ffast-math`), so a flag inside a shell
    variable's value is a hit too."""
    hits = []
    for tok in _tokens(text):
        for piece in tok.strip("[](),;'\"").split():
            if not piece.startswith("-") and (m := _ASSIGNED.match(piece)):
                piece = m[1]
            if hit := fp_override(piece.strip("'\"")):
                hits.append(hit)
    return hits


def _logical_lines(text: str) -> list[str]:
    """A Makefile's lines with backslash continuations joined."""
    out: list[str] = []
    pending = ""
    for line in text.splitlines():
        if line.endswith("\\"):
            pending += line[:-1] + " "
            continue
        out.append(pending + line)
        pending = ""
    if pending:
        out.append(pending)
    return out


def is_compiler_line(line: str) -> bool:
    """A command line that runs a compiler: `$(CC)`, `$(CXX)`, `$(CPP)` or a word ending in clang
    or clang++ among its whole tokens (wasmtime's `--config` on a line that runs
    no compiler is not a hit)."""
    return any(_COMPILER_TOKEN.match(tok) for tok in _tokens(line))


def fp_makefile_hits(text: str) -> tuple[list[str], int]:
    """(hits, lines read) over a Makefile: compile-flag variables (CC, CXX, CPP, and any name
    holding CFLAGS, CXXFLAGS, CPPFLAGS, CCSHARED or OPT, or whose value runs a compiler, as
    automake's COMPILE does) and recipe lines that run a compiler."""
    hits: list[str] = []
    read = 0
    for line in _logical_lines(text):
        if m := _MAKE_ASSIGNMENT.match(line):
            # By name, or by value: automake's `COMPILE = $(CC) $(DEFS) …` runs the compiler.
            if _FLAG_VARIABLE.search(m[1]) or is_compiler_line(m[2]):
                read += 1
                hits += [f"{m[1]}: {h}" for h in fp_hits(m[2])]
        elif line.startswith("\t") and is_compiler_line(line):
            read += 1
            hits += [f"recipe line: {h}" for h in fp_hits(line)]
    return hits, read


def fp_command_file_hits(text: str) -> tuple[list[str], int]:
    """(hits, compiler lines read) over a file of shell commands (step 60's make -n output)."""
    hits: list[str] = []
    read = 0
    for line in _logical_lines(text):
        if is_compiler_line(line):
            read += 1
            hits += fp_hits(line)
    return hits, read


def fp_record_errors(root: Path) -> tuple[list[str], list[str]]:
    """The compile records a build leaves under build/: every listed meson record exists once any
    does, every record under build/*/ is listed, and no compiler command or compile-flag variable
    in any record holds a banned option. Returns (errors, what was read, one line each)."""
    build = root / "build"
    errors: list[str] = []
    read: list[str] = []
    listed = {name: build / name / "compile_commands.json" for name in MESON_BUILDS}
    present = {n for n, p in listed.items() if p.is_file()}
    if not present:
        return ["no compile record under build/ (build first)"], read
    errors += [
        f"{n}/compile_commands.json is missing (listed in MESON_BUILDS)"
        for n in sorted(set(listed) - present)
    ]
    for p in sorted(build.glob("*/compile_commands.json")):
        if p.parent.name not in listed:
            errors.append(f"{p.parent.name}/compile_commands.json is not listed in MESON_BUILDS")
    for name in sorted(present):
        entries = json.loads(listed[name].read_text())
        read.append(f"{name}/compile_commands.json: {len(entries)} commands")
        for e in entries:
            command = e.get("command") or " ".join(e.get("arguments", []))
            errors += [f"{name}: {e.get('file')}: {h}" for h in fp_hits(command)]
    for rel in (
        *AUTOCONF_MAKEFILES,
        *sorted(str(p.relative_to(build)) for p in build.glob(CPYTHON_MAKEFILE)),
    ):
        p = build / rel
        if not p.is_file():
            errors.append(f"build/{rel} is missing")
            continue
        hits, lines = fp_makefile_hits(p.read_text(errors="replace"))
        read.append(f"{rel}: {lines} compile-flag variables and compiler lines")
        errors += [f"{rel}: {h}" for h in hits]
    if not list(build.glob(CPYTHON_MAKEFILE)):
        errors.append(f"build/{CPYTHON_MAKEFILE} is missing")
    for rel in LINK_RECORDS:
        p = build / rel
        if not p.is_file():
            errors.append(f"build/{rel} is missing")
            continue
        hits, lines = fp_command_file_hits(p.read_text(errors="replace"))
        read.append(f"{rel}: {lines} compiler lines")
        errors += [f"{rel}: {h}" for h in hits]
    return errors, read


def fp_pragma_hits(trees: Iterable[Path]) -> list[str]:
    """Source files under the given trees that turn contraction on by pragma."""
    hits = []
    for tree in trees:
        for p in sorted(tree.rglob("*")):
            if p.suffix not in SOURCE_SUFFIXES or not p.is_file():
                continue
            try:
                text = p.read_text(errors="replace")
            except OSError:
                continue
            if FP_PRAGMA.search(text):
                hits.append(f"{p.relative_to(tree.parent)}: a pragma turns contraction on")
    return hits


def fp_cc1_errors(name: str, output: str) -> list[str]:
    """The -### output of one driver: its -cc1 line carries -ffp-contract=off once and no other
    -ffp-contract= value."""
    lines = [line for line in output.splitlines() if '"-cc1"' in line]
    if not lines:
        return [f"{name} -###: no -cc1 line"]
    values = re.findall(r'"(-ffp-contract=[^"]*)"', lines[0])
    if values != [FP_FLAG]:
        return [
            f"{name} -###: the -cc1 line carries {values or 'no -ffp-contract'}, not {FP_FLAG} once"
        ]
    return []


def fp_compiler_errors(bindir: Path) -> list[str]:
    """Run the two -### probes through an SDK's clang and clang++ (what step 10's gate does)."""
    errors = []
    with tempfile.TemporaryDirectory() as tmp:
        probe = Path(tmp) / "probe.c"
        probe.write_text("int main(void) { return 0; }\n")
        for name, extra in (("clang", []), ("clang++", ["-x", "c++"])):
            r = subprocess.run(
                [
                    str(bindir / name),
                    "--target=wasm32-wasip1",
                    "-###",
                    "-c",
                    *extra,
                    str(probe),
                    "-o",
                    str(Path(tmp) / "probe.o"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if r.returncode != 0:
                errors.append(
                    f"{name} -### failed: {r.stderr.strip().splitlines()[-1:] or r.returncode}"
                )
                continue
            errors += fp_cc1_errors(name, r.stderr + r.stdout)
    return errors


def fp_recipe_errors(step_10: str | None, files: dict[str, str]) -> list[str]:
    """Step 10's code writes the flag into both configuration files and probes it, and no other
    recipe file (`files`: tracked path -> text) carries a banned option or any -ffp-contract=
    form."""
    if step_10 is None:
        return ["scripts/steps/10_tools.sh is missing"]
    errors = [f"10_tools.sh does not name {w}" for w in STEP_10_FP_WORDS if w not in step_10]
    for rel in sorted(files):
        for n, line in enumerate(files[rel].splitlines(), 1):
            if line.lstrip().startswith("#"):
                continue  # a comment sets nothing; a comment satisfies nothing either
            if "-ffp-contract=" in line:
                errors.append(f"{rel}:{n}: sets -ffp-contract outside step 10")
            errors += [f"{rel}:{n}: {h}" for h in fp_hits(line)]
    return errors


# What a workflow and the download script fetch, held to its pin


def action_pin_errors(text: str) -> list[str]:
    """Every `uses:` is a local action or `owner/repo[/path]@<40 hex>`."""
    errors = []
    for m in re.finditer(r"^\s*(?:- )?uses:\s*(\S+)", without_comments(text), re.M):
        ref = m[1]
        if not (ref.startswith("./") or re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", ref)):
            errors.append(f"{ref}: not pinned by a full commit")
    return errors


def unpinned_fetch_errors(download_script: Path, pinned: Iterable[str]) -> list[str]:
    """Every file a `get` or `research` line fetches is pinned in SHA256SUMS:
    the name given, or else the URL's last part."""
    pinned = set(pinned)
    text = "\n".join(line for _, line in _code_lines(download_script))
    names = [name or url.rstrip("/").rsplit("/", 1)[-1] for url, name in GET.findall(text)]
    return [
        f"{name}: fetched, but not pinned in downloads/SHA256SUMS"
        for name in names
        if name not in pinned
    ]


TESTS_LINE = re.compile(r"^\s*tests\s+(https?://\S+)\s+(\S+)", re.M)


def test_source_errors(download_script: Path, pinned: Iterable[str]) -> list[str]:
    """Every `tests` line (a test source, never built) has its pin, and every pinned test source
    its `tests` line; each name is one source pattern's, so no pin is two sources; a forge's
    archive (a release tag's, or a commit's) is named `-tag.tar.gz`, so no pattern meets an sdist
    by mistake."""
    from harness import needs, pins

    pinned = set(pinned)
    text = "\n".join(line for _, line in _code_lines(download_script))
    lines = TESTS_LINE.findall(text)
    named = {name for _, name in lines}
    errors = [
        f"{n}: a tests line, but not pinned in downloads/SHA256SUMS" for n in sorted(named - pinned)
    ]
    test_patterns = {c: pins.SOURCE_PATTERNS[c] for c in needs.TEST_SOURCES}
    for name in sorted(pinned):
        if any(p.fullmatch(name) for p in test_patterns.values()) and name not in named:
            errors.append(f"{name}: a pinned test source with no tests line")
    for url, name in lines:
        hits = [c for c, p in pins.SOURCE_PATTERNS.items() if p.fullmatch(name)]
        if len(hits) != 1:
            errors.append(f"{name}: matches {len(hits)} source patterns, not one")
        if "/archive/" in url and not name.endswith("-tag.tar.gz"):
            errors.append(f"{name}: a forge's archive, not named -tag.tar.gz")
    return errors


PIN_LINE = re.compile(r"^\s*(get|research|tests)\s+(https?://\S+)\s+(.*)$", re.M)
MIRROR_TAG = re.compile(r"test-sources-\d{4}-\d{2}-\d{2}")


def mirror_errors(download_script: Path, repository: str) -> list[str]:
    """A pin's line is `<verb> <url> <name> [<mirror>]`. Its mirror, a copy of the pinned bytes
    tried before the origin, is `<repository>/releases/download/test-sources-YYYY-MM-DD/<name>`:
    an asset of this repository's dated release of test sources, never of a product release,
    under the pin's own name; so a mistyped mirror is named here rather than leaving every run to
    fall back to the origin unseen."""
    text = "\n".join(line for _, line in _code_lines(download_script))
    prefix = repository.rstrip("/") + "/releases/download/"
    errors = []
    for verb, _, rest in PIN_LINE.findall(text):
        fields = rest.split()
        if len(fields) < 2:
            continue
        name, mirror = fields[0], fields[1]
        if len(fields) > 2:
            errors.append(
                f"{name}: {len(fields) + 1} fields after {verb}; a pin's line is "
                "<url> <name> [<mirror>]"
            )
        elif URL.fullmatch(name):
            errors.append(f"{name}: a URL where the file's name goes")
        elif not mirror.startswith(prefix):
            errors.append(f"{name}: its mirror {mirror} is not a release asset of {repository}")
        else:
            tag, _, last = mirror[len(prefix) :].partition("/")
            if not MIRROR_TAG.fullmatch(tag):
                errors.append(f"{name}: its mirror's tag {tag} is not test-sources-YYYY-MM-DD")
            elif last != name:
                errors.append(f"{name}: its mirror ends in {last}, not the pinned name")
    return errors


# ---------------------------------------------------------------------------------------------
# A module-level name bound twice: the second silently replaces the first, so checks that used
# the first run the second's code (a rebase once redefined `CTRL_C` and lost two checks).


def _bound(node: ast.stmt) -> list[str]:
    """The names a module-level statement binds: definitions, imports and assignment targets
    (tuples and starred ones included). Names bound inside `if`, `try`, `for` or `with` are not
    counted: their branches are often real alternatives (a `TYPE_CHECKING` import, a fallback)."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        decorators = [ast.unparse(d) for d in node.decorator_list]
        if any(d.endswith("overload") or d.endswith(".register") for d in decorators):
            return []  # typing's overloads and singledispatch's registrations repeat by design
        return [node.name]
    if isinstance(node, ast.ClassDef):
        return [node.name]
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        return [(a.asname or a.name).split(".")[0] for a in node.names if a.name != "*"]
    targets: list[ast.expr] = []
    if isinstance(node, ast.Assign):
        targets = list(node.targets)
    elif isinstance(node, ast.AnnAssign) and node.value is not None:
        targets = [node.target]
    names = []
    while targets:
        t = targets.pop(0)
        if isinstance(t, ast.Name):
            names.append(t.id)
        elif isinstance(t, (ast.Tuple, ast.List)):
            targets[:0] = t.elts
        elif isinstance(t, ast.Starred):
            targets.insert(0, t.value)
    return names


def duplicate_name_hits(files: Iterable[Path], root: Path) -> list[str]:
    hits = []
    for p in files:
        if p.suffix != ".py":
            continue
        try:
            tree = ast.parse(p.read_text(), str(p))
        except (SyntaxError, UnicodeDecodeError):
            continue
        # A guest program under tests/jobs/ rebinds its working names on purpose; there only a
        # constant (an upper-case name), a function or a class bound twice is the hazard.
        guest = rel(p, root).startswith("tests/jobs/")
        seen: dict[str, int] = {}
        defined: set[str] = set()
        for node in tree.body:
            names = _bound(node)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defined.update(names)
            for name in names:
                hazard = not guest or name.isupper() or name in defined
                if name in seen and hazard:
                    hits.append(
                        f"{rel(p, root)}:{node.lineno}: {name} (first bound at {seen[name]})"
                    )
                seen.setdefault(name, node.lineno)
    return hits


# ---------------------------------------------------------------------------------------------
# Seams are injected, not patched. A check or a unit test that replaces a private name of a
# runner module, by a fixture's `setattr` or by assignment, reaches into the runner from
# outside; the one way to set a seam is a field on the process object. The judge's child
# programs are string constants, so every string that parses as Python is walked the same way
# with its own imports, and one that does not is read by a regular expression. `tools`, `cli`
# and the package itself are outside the rule; a class attribute or an attribute of a call's
# result is never a module.
#
# The tool protocol's two private modules stand outside it with `tools`, in both forms: the
# names the judge patches there are bounds it lowers to reach a limit and functions it wraps to
# count their calls, not the process's state, which is what the rule is about. They are named
# one by one, so a later module of the protocol joins them by hand, with its reason.
NOT_TOOL_MODULE = r"(?!(?:_tool_schema|_tool_host)\b)"
RUNNER_MODULE = re.compile(rf"^wasi_python\.(runner|mounts|{NOT_TOOL_MODULE}_\w+)$")
SEAM_IN_TEXT = re.compile(
    r"""\b\w+\.setattr\(\s*([\w.]+)\s*,\s*["'](_\w+)["']|\b([\w.]+)\.(_\w+)\s*=[^=]"""
)
SEAM_BY_PATH = re.compile(rf"^(wasi_python\.(?:runner|mounts|{NOT_TOOL_MODULE}_\w+))\.(_\w+)$")


def _runner_names(tree: ast.AST) -> dict[str, str]:
    """Local name -> the runner module the tree's imports bind it to."""
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if RUNNER_MODULE.match(a.name):
                    names[a.asname or a.name] = a.name
        elif isinstance(node, ast.ImportFrom) and (node.module or "").startswith("wasi_python"):
            for a in node.names:
                full = f"{node.module}.{a.name}"
                if RUNNER_MODULE.match(full):
                    names[a.asname or a.name] = full
    return names


def _dotted(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value)
        return None if base is None else f"{base}.{node.attr}"
    return None  # a call, a subscript, a literal: never a module


def _runner_module(text: str | None, names: dict[str, str]) -> str | None:
    """The short name of the runner module `text` names, through the imports or by its path."""
    if text is None:
        return None
    full = names.get(text) or (text if RUNNER_MODULE.match(text) else None)
    return full.rsplit(".", 1)[-1] if full else None


def _assigned(node: ast.Assign) -> list[ast.expr]:
    """Every target of an assignment, tuples and starred ones flattened."""
    out: list[ast.expr] = []
    todo = list(node.targets)
    while todo:
        t = todo.pop(0)
        if isinstance(t, (ast.Tuple, ast.List)):
            todo[:0] = t.elts
        elif isinstance(t, ast.Starred):
            todo.insert(0, t.value)
        else:
            out.append(t)
    return out


def _seam_sites(tree: ast.AST, names: dict[str, str], base: int) -> list[tuple[int, str, str]]:
    """(line, module, name) for every patch of a private runner name under `tree`, in code and
    inside its string constants; `base` is the file line of a tree parsed from a string."""
    sites: list[tuple[int, str, str]] = []
    todo: list[ast.AST] = [tree]
    while todo:
        node = todo.pop()
        line = base + getattr(node, "lineno", 1) - 1
        if isinstance(node, ast.JoinedStr):  # an f-string: its pieces read as one text
            text = "".join(v.value if isinstance(v, ast.Constant) else "0" for v in node.values)
            sites += _seam_sites_in_text(text, names, line)
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "_" in node.value:
            sites += _seam_sites_in_text(node.value, names, line)
        elif isinstance(node, ast.Call) and len(node.args) >= 2:
            func, target, name = node.func, node.args[0], node.args[1]
            if isinstance(func, ast.Attribute) and func.attr == "setattr":
                if isinstance(target, ast.Constant) and isinstance(target.value, str):
                    by_path = SEAM_BY_PATH.match(target.value)  # setattr("pkg.mod._name", …)
                    if by_path:
                        sites.append((line, by_path[1].rsplit(".", 1)[-1], by_path[2]))
                elif isinstance(name, ast.Constant) and isinstance(name.value, str):
                    module = _runner_module(_dotted(target), names)
                    if module and name.value.startswith("_"):
                        sites.append((line, module, name.value))
        elif isinstance(node, ast.Assign):
            for t in _assigned(node):
                if isinstance(t, ast.Attribute) and t.attr.startswith("_"):
                    module = _runner_module(_dotted(t.value), names)
                    if module:
                        sites.append((line, module, t.attr))
        todo.extend(ast.iter_child_nodes(node))
    return sites


def _seam_sites_in_text(text: str, names: dict[str, str], base: int) -> list[tuple[int, str, str]]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # a string that is not a program: whatever it holds
            inner = ast.parse(text)
    except (SyntaxError, ValueError):
        sites = []
        for m in SEAM_IN_TEXT.finditer(text):
            target, name = (m[1], m[2]) if m[2] else (m[3], m[4])
            module = _runner_module(target, names)
            if module:
                sites.append((base + text.count("\n", 0, m.start()), module, name))
        return sites
    return _seam_sites(inner, {**names, **_runner_names(inner)}, base)


def seam_hits(files: Iterable[Path], root: Path, allowed: Iterable[str]) -> list[str]:
    """Every `<fixture>.setattr(<runner module>, "_name", …)` and `<runner module>._name = …` in
    the judge, in code and in the programs it runs as subprocesses, whose _name is not allowed;
    and every allowed name no file patches (a stale allowance)."""
    allowed = tuple(allowed)
    hits = []
    seen: set[str] = set()
    for p in sorted(files):
        tree = _parsed(p)
        if tree is None:
            continue
        for line, module, name in sorted(_seam_sites(tree, _runner_names(tree), 1)):
            seen.add(name)
            if name not in allowed:
                hits.append(f"{rel(p, root)}:{line}: {module}.{name}")
    return hits + [f"stale allowance: {name}" for name in allowed if name not in seen]


# ---------------------------------------------------------------------------------------------
# A function a person can read whole. Lines are what a reader scrolls, so the measure is lines,
# def to last line, and a method or a nested function counts on its own under its qualified
# name (`Class.method`, `outer.inner`). A function allowed past the ceiling is held at its
# allowed length: longer is a hit, and shorter is a stale allowance until the length is lowered,
# so the allowance only shrinks.

FUNCTION_CEILING = 80


def long_function_hits(files: Iterable[Path], root: Path, allowed: dict[str, int]) -> list[str]:
    """Every function or method (nested ones too) longer than FUNCTION_CEILING lines whose
    `<file>:<qualname>` is not allowed, as `file:line: qualname (n lines)`; every allowed one
    longer than its allowed length, as `file:line: qualname (n lines, listed m)`; every allowed
    key whose function is shorter than its allowed length but past the ceiling, as
    `stale allowance: key (n lines, listed m)`; and every allowed key whose function is at or
    under the ceiling, or gone, as `stale allowance: key (n lines)` or `(gone)`."""
    hits = []
    lengths: dict[str, int] = {}
    for p in sorted(files):
        tree = _parsed(p)
        if tree is None:
            continue
        todo: list[tuple[ast.AST, list[str]]] = [(tree, [])]
        while todo:
            node, scope = todo.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                scope = [*scope, node.name]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                n = (node.end_lineno or node.lineno) - node.lineno + 1
                key = f"{p.name}:{'.'.join(scope)}"
                # A name defined twice (an overload, or one def per branch) is held at its
                # longest definition, so one listed length fits it whatever the order.
                lengths[key] = max(n, lengths.get(key, 0))
                where = f"{rel(p, root)}:{node.lineno}: {'.'.join(scope)}"
                if n > FUNCTION_CEILING and key not in allowed:
                    hits.append(f"{where} ({n} lines)")
                elif n > FUNCTION_CEILING and n > allowed[key]:
                    hits.append(f"{where} ({n} lines, listed {allowed[key]})")
            todo.extend((child, scope) for child in ast.iter_child_nodes(node))
    hits.sort()
    for key in allowed:
        n = lengths.get(key)
        if n is None:
            hits.append(f"stale allowance: {key} (gone)")
        elif n <= FUNCTION_CEILING:
            hits.append(f"stale allowance: {key} ({n} lines)")
        elif n < allowed[key]:
            hits.append(f"stale allowance: {key} ({n} lines, listed {allowed[key]})")
    return hits


# ---------------------------------------------------------------------------------------------
# The type checker's escapes. Every comment that holds `type: ignore`, bare or coded, any
# spacing, after other comment text or not, is counted; strings and docstrings are not comments.
# One that stays reads `# type: ignore[<code>, ...]  # <reason>`: its codes, so no other error
# on the line hides behind it, and a second comment saying why the checker is wrong there.

TYPE_IGNORE = re.compile(r"type:\s*ignore")
TYPE_IGNORE_SHAPE = re.compile(r"type:\s*ignore\[[a-z-]+(?:,\s*[a-z-]+)*\]\s*#\s*\w")


def _type_ignore_comments(files: Iterable[Path], root: Path) -> list[tuple[str, int, str]]:
    """(the file, the line, the comment) for every comment token holding `type: ignore`."""
    found = []
    for p in sorted(files):
        text = p.read_text(encoding="utf-8")
        for t in tokenize.generate_tokens(io.StringIO(text).readline):
            if t.type == tokenize.COMMENT and TYPE_IGNORE.search(t.string):
                found.append((rel(p, root), t.start[0], t.string.strip()))
    return found


def type_ignores(files: Iterable[Path], root: Path) -> list[str]:
    """Every escape from the type checker in `files`, as `file:line: comment`."""
    return [f"{where}:{line}: {text}" for where, line, text in _type_ignore_comments(files, root)]


def type_ignore_shape_errors(files: Iterable[Path], root: Path) -> list[str]:
    """Every escape that lacks its error code or the reason on its own line after it."""
    return [
        f"{where}:{line}: {text} (wants `# type: ignore[<code>]  # <reason>`)"
        for where, line, text in _type_ignore_comments(files, root)
        if not TYPE_IGNORE_SHAPE.search(text)
    ]


# ---------------------------------------------------------------------------------------------
# One owner for a table's state. A handler module receives the table as a parameter of one
# name and changes it only by calling the table's methods, so every invariant of the state (a
# count that is the sum of the rows, a set that holds only the engine's numbers) is kept in the
# table's own file. A write is any of five forms rooted at that name: a plain, annotated or
# augmented assignment, a subscript store, a `del`, or a mutator method of one of its fields.
# A read is not a write, and neither is a call of the table's own method.

TABLE_MUTATORS = frozenset(
    {"add", "discard", "pop", "clear", "append", "update", "remove", "extend", "setdefault"}
)


def _rooted_field(node: ast.expr, root: str) -> str | None:
    """The table's field a target chain stores into (`files.held`, `files.table[n]`,
    `files.table[n].held`), or None when the chain is not rooted at the name `root`."""
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        inner = node.value
        if isinstance(node, ast.Attribute) and isinstance(inner, ast.Name) and inner.id == root:
            return node.attr
        node = inner
    return None


def table_write_hits(files: Iterable[Path], root: Path, name: str = "files") -> list[str]:
    """Every write to the table a handler module makes by hand, as `file:line: <name>.<field>
    <form>`: an assignment, annotated or augmented assignment or `del` whose target chain is
    rooted at the name `name`, or a call of `<name>.<field>.<mutator>(…)`."""
    hits: list[tuple[str, int, str]] = []
    for p in sorted(files):
        tree = _parsed(p)
        if tree is None:
            continue
        for node in ast.walk(tree):
            found: list[tuple[str, str]] = []
            if isinstance(node, ast.Assign):
                targets = [e for t in node.targets for e in _unpacked(t)]
                found = [(f, "assigned") for t in targets if (f := _rooted_field(t, name))]
            elif isinstance(node, ast.AnnAssign) and (f := _rooted_field(node.target, name)):
                found = [(f, "assigned")]
            elif isinstance(node, ast.AugAssign) and (f := _rooted_field(node.target, name)):
                found = [(f, "augmented")]
            elif isinstance(node, ast.Delete):
                found = [(f, "deleted") for t in node.targets if (f := _rooted_field(t, name))]
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in TABLE_MUTATORS
                and isinstance(node.func.value, ast.Attribute)
                and isinstance(node.func.value.value, ast.Name)
                and node.func.value.value.id == name
            ):
                found = [(node.func.value.attr, f"mutated by {node.func.attr}")]
            for field_name, form in found:
                hits.append((rel(p, root), node.lineno, f"{name}.{field_name} {form}"))
    return [f"{path}:{line}: {what}" for path, line, what in sorted(hits)]


def sibling_imports(path: Path) -> list[tuple[int, str, bool]]:
    """Every import of a package module in `path`, at any depth, as (line, module, typing_only):
    a relative import (`from . import x`, `from .x import y`) or an absolute one of this package;
    typing_only says it sits under `if TYPE_CHECKING:`."""
    package = path.parent.name

    def named(node: ast.AST) -> list[str]:
        if isinstance(node, ast.ImportFrom):
            if node.level:
                return [node.module.split(".")[0]] if node.module else [a.name for a in node.names]
            if node.module and node.module.split(".")[0] == package:
                return node.module.split(".")[1:2] or [a.name for a in node.names]
        elif isinstance(node, ast.Import):
            return [
                a.name.split(".")[1]
                for a in node.names
                if a.name.split(".")[0] == package and "." in a.name
            ]
        return []

    found: list[tuple[int, str, bool]] = []
    todo: list[tuple[ast.AST, bool]] = [(ast.parse(path.read_text(encoding="utf-8")), False)]
    while todo:
        node, typing_only = todo.pop()
        found += [(getattr(node, "lineno", 0), module, typing_only) for module in named(node)]
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
        ):
            # Only the body is for a type checker; the `else:` branch runs.
            todo += [(child, True) for child in node.body]
            todo += [(child, typing_only) for child in node.orelse]
        else:
            todo += [(child, typing_only) for child in ast.iter_child_nodes(node)]
    return sorted(found)


def _unpacked(target: ast.expr) -> list[ast.expr]:
    """A target and, for a tuple or list target, each of its elements, at any depth."""
    if isinstance(target, (ast.Tuple, ast.List)):
        return [e for elt in target.elts for e in _unpacked(elt)]
    if isinstance(target, ast.Starred):
        return _unpacked(target.value)
    return [target]


# ---------------------------------------------------------------------------------------------
# The process's state has one owner: no lock and no mutable container is bound at module or
# class level in a runner module. A lock made at module level is inherited across a fork, held
# by a thread the child does not have; a cache or registry at module level is one more list the
# fork reset and the exit release must remember. Both scanners read `Assign` and `AnnAssign`
# targets in the module body and in the body of every class defined there.

LOCK_CALLS = frozenset({"Lock", "RLock", "Condition"})
MUTABLE_CALLS = frozenset(
    {
        "dict",
        "list",
        "set",
        "bytearray",
        "deque",
        "defaultdict",
        "OrderedDict",
        "WeakSet",
        "WeakValueDictionary",
        "WeakKeyDictionary",
        "SimpleQueue",
        "Queue",
        "count",
        "local",
    }
)
MUTABLE_DISPLAYS = (ast.Dict, ast.List, ast.Set, ast.DictComp, ast.ListComp, ast.SetComp)
READ_ONLY_DISPLAYS = (ast.Dict, ast.List, ast.Set)  # an upper-case table that is only read


def _callee(node: ast.expr) -> str | None:
    """The last name of a call's callee: `threading.Lock(...)` and `Lock(...)` both give `Lock`."""
    if not isinstance(node, ast.Call):
        return None
    f = node.func
    if isinstance(f, ast.Attribute):
        return f.attr
    if isinstance(f, ast.Name):
        return f.id
    return None


def _level_bindings(tree: ast.Module) -> Iterable[tuple[str, int, str, ast.expr]]:
    """Every binding in the module body and in each module-level class body: (the class's name or
    empty, the line, the name, the value)."""
    bodies: list[tuple[str, list[ast.stmt]]] = [("", tree.body)]
    bodies += [(n.name, n.body) for n in tree.body if isinstance(n, ast.ClassDef)]
    for owner, body in bodies:
        for node in body:
            pairs: list[tuple[str, ast.expr]] = []
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    pairs += _paired(target, node.value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.value is not None:
                    pairs.append((node.target.id, node.value))
            for name, value in pairs:
                yield owner, node.lineno, name, value


def _paired(target: ast.expr, value: ast.expr) -> list[tuple[str, ast.expr]]:
    """A name with its value; a tuple target over a tuple value of the same length, element by
    element (`a, b = {}, []` binds two displays); any other tuple target with the whole value."""
    if isinstance(target, ast.Name):
        return [(target.id, value)]
    if isinstance(target, ast.Tuple):
        if isinstance(value, ast.Tuple) and len(value.elts) == len(target.elts):
            return [p for t, v in zip(target.elts, value.elts, strict=True) for p in _paired(t, v)]
        return [(e.id, value) for e in target.elts if isinstance(e, ast.Name)]
    return []


def _parsed(p: Path) -> ast.Module | None:
    if p.suffix != ".py":
        return None
    try:
        return ast.parse(p.read_text(encoding="utf-8"), str(p))
    except (SyntaxError, UnicodeDecodeError, OSError):
        return None


def module_lock_hits(files: Iterable[Path], root: Path) -> list[str]:
    """Every `Lock()`, `RLock()` or `Condition()` bound at module or class level, with or without
    its `threading.` prefix. No exceptions."""
    hits = []
    for p in files:
        tree = _parsed(p)
        if tree is None:
            continue
        for owner, line, name, value in _level_bindings(tree):
            kind = _callee(value)
            if kind in LOCK_CALLS:
                shown = f"{owner}.{name}" if owner else name
                hits.append(f"{rel(p, root)}:{line}: {shown} ({kind})")
    return hits


def module_mutable_hits(files: Iterable[Path], root: Path) -> list[str]:
    """Every dict, list or set display or comprehension, and every call to a mutable container
    or a stateful object (MUTABLE_CALLS), bound at module or class level. Three kinds are not
    hits: `__all__`; an upper-case name bound to a dict, set or list display, a table that is
    only read; and `_fields_` in a class body, a ctypes declaration read once."""
    hits = []
    for p in files:
        tree = _parsed(p)
        if tree is None:
            continue
        for owner, line, name, value in _level_bindings(tree):
            if name == "__all__" or (owner and name == "_fields_"):
                continue
            if isinstance(value, MUTABLE_DISPLAYS):
                if name.isupper() and isinstance(value, READ_ONLY_DISPLAYS):
                    continue
                kind = type(value).__name__
            else:
                kind = _callee(value)
                if kind not in MUTABLE_CALLS:
                    continue
            shown = f"{owner}.{name}" if owner else name
            hits.append(f"{rel(p, root)}:{line}: {shown} ({kind})")
    return hits


# Carried patches, recorded and temporary

PATCH_NAME = re.compile(r"(\d{4})-[A-Za-z0-9][A-Za-z0-9._-]*\.patch")
DRAFT_FIELDS = ("Project", "Against", "Status", "Title", "Files", "Why we carry it")
STATUS = re.compile(r"drafted|sent \S+|merged \S+|released (\S+)")
AUTOTOOLS_INPUTS = {"configure.ac", "configure.in", "Makefile.am"}
PATCH_SHAPES = {  # the line's start -> why it is refused
    "new file mode 120000": "adds a link",
    "new mode 120000": "makes a link",
    "old mode": "changes a mode",
    "new mode": "changes a mode",
    "GIT binary patch": "has a binary hunk",
    "Binary files": "has a binary hunk",
    "rename from": "renames a file",
    "copy from": "copies a file",
}
CARRIED_ROW = re.compile(r"upstream patches carried: (\d+)")
# The README that says how many patches are carried: wasi-python's own, in its folder, since the
# root's README is wasiverse's.
CARRIED_README = "wasi-python/README.md"


def _version(text: str) -> tuple[int, ...] | None:
    try:
        return tuple(int(x) for x in text.split("."))
    except ValueError:
        return None


def _git_reads(text: str) -> tuple[list[str], str, str]:
    """What git itself would apply: the paths (`--numstat -z`), the summary (modes, creations,
    deletions) and any error; outside any repository, with the caller's configuration cleared."""
    import os
    import shutil
    import subprocess
    import tempfile

    git = shutil.which("git")
    if git is None:
        return [], "", "git is not on PATH, so the patch cannot be read as git reads it"
    with tempfile.TemporaryDirectory() as home:
        env = {"PATH": os.environ.get("PATH", ""), "HOME": home, "XDG_CONFIG_HOME": home}
        env.update(
            GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_CEILING_DIRECTORIES=home
        )
        work = Path(home) / "w"  # below the ceiling, so git never finds an enclosing repository
        work.mkdir()
        out = {}
        for flag in ("--numstat", "--summary"):
            cmd = [git, "-c", "core.quotePath=false", "apply", flag]
            cmd += ["-z", "-"] if flag == "--numstat" else ["-"]
            r = subprocess.run(cmd, input=text.encode(), capture_output=True, cwd=work, env=env)
            if r.returncode != 0:
                return [], "", r.stderr.decode(errors="replace").strip().splitlines()[0]
            out[flag] = r.stdout.decode(errors="replace")
    paths = [rec.split("\t", 2)[2] for rec in out["--numstat"].split("\0") if rec.count("\t") >= 2]
    return paths, out["--summary"], ""


def patch_shape_errors(text: str, where: str) -> tuple[list[str], set[str]]:
    """What a patch may not contain, and the paths it touches, as git reads
    it: a plain `---`/`+++` section after a hunk, or names that differ from `diff --git`, are
    applied by git and so are judged here too."""
    errors: list[str] = []
    for n, line in enumerate(text.splitlines(), 1):
        for start, why in PATCH_SHAPES.items():
            if line.startswith(start):
                errors.append(f"{where}:{n}: {why}")
        if line.startswith("new file mode ") and line.split()[-1] != "100644":
            errors.append(f"{where}:{n}: adds a file with mode {line.split()[-1]}")
    paths, summary, failed = _git_reads(text)
    if failed:
        return [*errors, f"{where}: git cannot read it: {failed}"], set()
    for line in summary.splitlines():
        words = line.split()
        if words[:1] in (["create"], ["delete"]) and words[2] not in ("100644",):
            errors.append(f"{where}: {line.strip()}: only plain files (mode 100644)")
        elif words[:2] == ["mode", "change"] or words[:1] in (["rename"], ["copy"]):
            errors.append(f"{where}: {line.strip()}")
    touched = set()
    for path in paths:
        parts = path.split("/")
        if path.startswith("/") or any(part in ("", ".", "..") for part in parts):
            errors.append(f"{where}: {path!r} is outside the tree")
            continue
        touched.add(path)
        if _has_litter(path):
            errors.append(f"{where}: touches {path}, a name Finder or Explorer writes")
        if parts[-1] in AUTOTOOLS_INPUTS or parts[-1].endswith(".m4"):
            errors.append(f"{where}: changes the autotools input {path}; patch its output")
    if not touched:
        errors.append(f"{where}: changes no file")
    return errors, touched


def _draft_errors(draft: Path, top: str, touched: set[str], where: str) -> list[str]:
    lines = draft.read_text().splitlines()
    errors, fields = [], {}
    for i, field in enumerate(DRAFT_FIELDS):
        m = re.fullmatch(rf"- \*\*{re.escape(field)}:\*\* (.+)", lines[i] if i < len(lines) else "")
        if m is None:
            errors.append(f"{where}: line {i + 1} must be '- **{field}:** …'")
        else:
            fields[field] = m[1].strip()
    if not "".join(lines[len(DRAFT_FIELDS) :]).strip():
        errors.append(f"{where}: no pull request text after the header")
    status = STATUS.fullmatch(fields.get("Status", "drafted"))
    if status is None:
        errors.append(
            f"{where}: status {fields['Status']!r} is not drafted, sent, merged or released"
        )
    elif status[1] is not None:
        pinned = top.rsplit("-", 1)[-1]
        have, fixed = _version(pinned), _version(status[1])
        if have is None or fixed is None or len(have) != len(fixed):
            errors.append(
                f"{where}: write the released version as the pinned file name does ({pinned})"
            )
        elif have >= fixed:
            errors.append(f"{where}: released in {status[1]}, which {top} has: delete the patch")
    if "Files" in fields:
        listed = {f.strip() for f in fields["Files"].split(",") if f.strip()}
        if listed != touched:
            errors.append(
                f"{where}: Files lists {sorted(listed)}, the patch touches {sorted(touched)}"
            )
    return errors


def patch_errors(root: Path, tops: Iterable[str]) -> list[str]:
    """Every rule of a carried patch, on `recipes/patches/` and its drafts. `tops` are
    the pinned source tarballs' top folders."""
    tops = set(tops)
    patches, drafts = root / "recipes" / "patches", root / "context" / "upstream" / "patches"
    changelog = (root / "CHANGELOG.md").read_text() if (root / "CHANGELOG.md").is_file() else ""
    # A pull request that carries a patch names it in its news file, which reaches the changelog
    # only at the release; the news files' entries count as the changelog's own.
    changelog += "".join("\n" + text for _, _, text in news_changelogs(root))
    errors, count, made = [], 0, set()
    folders = sorted(p for p in patches.iterdir()) if patches.is_dir() else []
    for d in folders:
        if _is_litter(d.name):
            continue  # Finder's or Explorer's, not ours
        if not d.is_dir():
            if d.name != "README.md":
                errors.append(f"recipes/patches/{d.name}: only folders and README.md belong here")
            continue
        if d.name not in tops:
            errors.append(f"recipes/patches/{d.name}: no pinned source tarball has this top folder")
        numbers = set()
        for f in sorted(d.iterdir()):
            if _is_litter(f.name):
                continue
            where = f"recipes/patches/{d.name}/{f.name}"
            m = PATCH_NAME.fullmatch(f.name)
            if m is None:
                errors.append(f"{where}: not named NNNN-<slug>.patch, so it would never be applied")
                continue
            if m[1] in numbers:
                errors.append(f"{where}: another patch has the number {m[1]}")
            numbers.add(m[1])
            count += 1
            made.add((d.name, f.stem))
            if where not in changelog:
                errors.append(f"{where}: not named in CHANGELOG.md or in a news file")
            shape, touched = patch_shape_errors(f.read_text(errors="replace"), where)
            errors += shape
            draft = drafts / d.name / f"{f.stem}.md"
            if not draft.is_file():
                errors.append(f"{where}: no pull request draft at {rel(draft, root)}")
            else:
                errors += _draft_errors(draft, d.name, touched, rel(draft, root))
    if drafts.is_dir():
        for draft in sorted(
            p for p in drafts.rglob("*.md") if not _has_litter(p.relative_to(drafts).as_posix())
        ):
            if (draft.parent.name, draft.stem) not in made:
                errors.append(f"{rel(draft, root)}: a draft with no patch")
    page = root / CARRIED_README
    readme = page.read_text() if page.is_file() else ""
    m = CARRIED_ROW.search(readme)
    if m is None or int(m[1]) != count:
        errors.append(f"{CARRIED_README}: must say 'upstream patches carried: {count}'")
    return errors


# `paths` is a local name in patch_shape_errors, so the judge's litter rules are reached through
# these two.
def _is_litter(name: str) -> bool:
    from harness import paths

    return paths.is_litter(name)


def _has_litter(rel: str) -> bool:
    from harness import paths

    return paths.has_litter(rel)


# ---------------------------------------------------------------------------------------------
# The landing lane

ACCEPTED_FILE = "context/progress/accepted.json"
PROGRESS_DIR = "context/progress"
VOLUMES_GLOB = ":(glob)context/progress/history*.jsonl"  # every history volume
# Rule 1 requires `dirty: false` of an acceptance whose judge holds this file: the guarded lane's
# own and every later one. Older lines are not re-judged (they all say true: Decision 2).
FIRST_CLEAN_JUDGE = "tests/unit/test_landing_lane.py"


def _committed_json(repo: Path, rev: str, path: str) -> object:
    text = paths.git("show", f"{rev}:{path}", repo=repo)
    try:
        return json.loads(text) if text else None
    except json.JSONDecodeError:
        return None


def acceptance_errors(repo: Path) -> list[str]:
    """Rule 1, read from committed history
    only: the newest commit that changed a history volume sits on (first parent) the commit the
    newest line of its newest volume names, changes nothing but accepted.json and that volume,
    and, from the guarded lane's judge on, says `dirty: false`."""
    found = paths.git("rev-list", "-1", "HEAD", "--", VOLUMES_GLOB, repo=repo)
    if found is None:
        return [f"git rev-list -1 HEAD -- {VOLUMES_GLOB} failed"]
    c = found.strip()
    if not c:
        return []  # nothing accepted yet
    listed = paths.git("ls-tree", "--name-only", c, "--", f"{PROGRESS_DIR}/", repo=repo) or ""
    vols = sorted(
        (history.first_line_of(p.rsplit("/", 1)[-1]), p)
        for p in listed.split("\n")
        if p and history.first_line_of(p.rsplit("/", 1)[-1]) is not None
    )
    if not vols:
        return [f"the newest acceptance {c[:12]} leaves no history volume in its tree"]
    newest = vols[-1][1]
    text = paths.git("show", f"{c}:{newest}", repo=repo) or ""
    lines = [x for x in text.splitlines() if x.strip()]
    try:
        line = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        line = None
    if not isinstance(line, dict):
        return [f"the newest acceptance {c[:12]}: its newest history line is not a JSON object"]
    n, named = line.get("n"), str(line.get("commit"))
    errors = []
    parent = (paths.git("rev-parse", "--verify", "-q", f"{c}^1", repo=repo) or "").strip()
    if not parent:
        errors.append(
            f"the newest acceptance {c[:12]} has no parent; its line {n} judged {named[:12]}"
        )
        changed = (
            paths.git(
                "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z", c, repo=repo
            )
            or ""
        )
    else:
        if named != parent:
            errors.append(
                f"the newest acceptance {c[:12]} sits on {parent[:12]}, but its history line {n} "
                f"judged {named[:12]} (carried across a rebase or an amend)"
            )
        changed = (
            paths.git(
                "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", parent, c, repo=repo
            )
            or ""
        )
    extra = sorted(set(changed.split("\0")) - {ACCEPTED_FILE, newest, ""})
    if extra:
        more = f" and {len(extra) - 3} more" if len(extra) > 3 else ""
        errors.append(
            f"the newest acceptance {c[:12]} also changes {', '.join(extra[:3])}{more}; an "
            "acceptance commit carries only accepted.json and its newest history volume"
        )
    accepted = _committed_json(repo, c, ACCEPTED_FILE)
    judge = accepted.get("judge") if isinstance(accepted, dict) else None
    files = judge.get("files", {}) if isinstance(judge, dict) else {}
    if FIRST_CLEAN_JUDGE in files and line.get("dirty") is not False:
        errors.append(
            f"the newest acceptance's history line {n} says dirty: {line.get('dirty')}; "
            "an acceptance is made on a clean tree"
        )
    return errors


def merge_commit_errors(repo: Path) -> list[str]:
    """Rule 3: no merge commit is reachable from HEAD."""
    out = paths.git("rev-list", "--merges", "HEAD", repo=repo)
    if out is None:
        return ["git rev-list --merges HEAD failed"]
    return [f"{h[:12]} is a merge commit; main moves only by fast-forward" for h in out.split()]


# Every Python a build step runs is the pinned host Python, or one built from pins. Step
# 10's shim (build/tools/host-python/) comes first on every step's PATH; scripts/build.sh puts a
# refusing stand-in for every other Python name behind it; this part reads the recipe and what the
# meson builds and configure recorded.

PYTHON_GLOBS = ("python*", "pypy*", "pip*", "pydoc*", "idle*")
SHIM_DIR = "build/tools/host-python"
STAND_IN_DIR = "build/no-host-python"
REFUSER = "scripts/refuse-python"
UNPINNED_LOG = "build/logs/unpinned-python.log"
SHELLS = {"sh", "bash", "dash", "zsh"}
# env's options (macOS and GNU): these consume the next word; these clear or replace the PATH a
# program is searched on, so a program behind them does not meet the shim.
ENV_ARG_OPTIONS = {"-u", "-C", "-P", "-S"}
ENV_BREACHES = {"-i", "-", "-P", "-S", "--ignore-environment", "--unset=PATH"}
# Direct children of build/ the harness and the lane keep, never a step's records.
CONFIG_LOG_SKIPS = ("uv-cache", "reviews-evidence", "harness", "harness-tmp")
GATE_LINE = re.compile(
    r"^host python: python3 is (\S+), Python (\S+), prefix (\S+); behind it python2 is (.*)$", re.M
)
# The words each recipe file must hold (code, not comments).
STEP_10_HOST_PYTHON_WORDS = (
    "host-python",
    "command -v",
    "/usr/bin/env python3",
    "sys.prefix",
    "host python: python3 is",
    "behind it python2 is",
)
BUILD_SH_HOST_PYTHON_WORDS = (
    STAND_IN_DIR,
    REFUSER,
    "ln -s",
    "unpinned-python.log",
    'export PATH="$P_NOPY:',
    "python2.7",
    *(f'"$p_dir"/{g}' for g in PYTHON_GLOBS),
)
_SHELL_VAR = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*|[0-9*@#?$!-])")
_ASSIGNMENT_WORD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def is_python_name(name: str) -> bool:
    """A basename one of the five globs matches."""
    return any(fnmatch.fnmatchcase(name, g) for g in PYTHON_GLOBS)


def shim_names(python_version: str) -> tuple[str, ...]:
    """The three names step 10's shim holds: python, python3 and python<major>.<minor>."""
    major, minor = python_version.split(".")[:2]
    return ("python", "python3", f"python{major}.{minor}")


def allowed_interpreter(path: str, root: Path, shims: tuple[str, ...]) -> bool:
    """Decision 1's interpreters, by absolute path: the shim's files, the pinned host Python, the
    target-Python launcher, and the build-Python step 20 makes."""
    p = posixpath.normpath(path)
    r = str(root)
    return (
        any(p == f"{r}/{SHIM_DIR}/{n}" for n in shims)
        or fnmatch.fnmatchcase(p, f"{r}/build/tools/python/bin/python3*")
        or p == f"{r}/scripts/python-wasi-cross"
        or fnmatch.fnmatchcase(p, f"{r}/build/Python-*/cross-build/*/python.exe")
        or fnmatch.fnmatchcase(p, f"{r}/build/Python-*/cross-build/*/python")
    )


def env_program(words: list[str]) -> tuple[int | None, str | None]:
    """(index of the program word, problem) for a command, read past any `env` by its grammar.
    The index is None when there is no program word."""
    i = 0
    while i < len(words) and posixpath.basename(words[i]) == "env":
        i += 1
        while i < len(words):
            w = words[i]
            if w in ENV_BREACHES or w.startswith("--split-string") or w.startswith("PATH="):
                return None, f"`env {w}` does not search the step's PATH"
            if w == "-u":
                if i + 1 < len(words) and words[i + 1] == "PATH":
                    return None, "`env -u PATH` does not search the step's PATH"
                i += 2
            elif w in ENV_ARG_OPTIONS:
                i += 2
            elif w.startswith("-"):
                return None, f"`env {w}` is an option the judge does not read"
            elif _ASSIGNMENT_WORD.match(w):
                i += 1
            else:
                break
    return (i if i < len(words) else None), None


def _shebang(path: Path) -> list[str] | None:
    try:
        with path.open("rb") as f:
            first = f.readline(512)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    return first[2:].decode(errors="replace").split()


def program_problem(
    words: list[str], root: Path, shims: tuple[str, ...], cwd: Path, depth: int = 0
) -> str | None:
    """Why a command's program would be a Python Decision 1 does not allow, or None. The program
    word is found past `env` and meson's `--internal exe`; a shell with -c is not read; a bare
    Python name must be a shim name; a path with a Python name must be an allowed interpreter; a
    script is read by its shebang the same way."""
    i, problem = env_program(words)
    if problem or i is None:
        return problem
    word, rest = words[i], words[i + 1 :]
    base = posixpath.basename(word)
    if base == "meson" and rest[:2] == ["--internal", "exe"]:
        if "--unpickle" in rest:
            return "`meson --internal exe --unpickle` hides its command in a file"
        if "--" not in rest:
            return "`meson --internal exe` with no program after --"
        return program_problem(rest[rest.index("--") + 1 :], root, shims, cwd, depth)
    if base in SHELLS and "-c" in rest:
        return f"`{base} -c` runs a string the judge does not read"
    if "/" not in word:
        if is_python_name(word) and word not in shims:
            return f"`{word}` is no shim name, so it reaches the stand-in or the host"
        return None
    path = (cwd / word) if not word.startswith("/") else Path(word)
    if is_python_name(base):
        if allowed_interpreter(str(path), root, shims):
            return None
        return f"{posixpath.normpath(str(path))} is not a pinned interpreter"
    if depth == 0 and path.is_file():
        shebang = _shebang(path)
        if shebang:
            problem = program_problem(shebang, root, shims, cwd, depth + 1)
            if problem:
                return f"{word}'s shebang: {problem}"
    return None


_PROGRAM_FOUND = re.compile(r"^Program (.+?) found: YES \((.*)\)\s*$")
_RUNNING = re.compile(r"^Running command: (.*)$")
_NINJA_COMMAND = re.compile(r"^ (?:COMMAND|command) = (.*)$")
_CONFIGURE_FOUND = re.compile(r"^configure:\d+: found (\S.*)$")


def meson_log_hits(text: str, root: Path, shims: tuple[str, ...], cwd: Path) -> list[str]:
    """`Running command:` and `Program … found: YES (…)` lines of one meson log; for the second,
    a requested Python name must also have found an allowed interpreter."""
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        if m := _PROGRAM_FOUND.match(line):
            words = _tokens(m[2])
            if problem := program_problem(words, root, shims, cwd):
                hits.append(f"{n}: Program {m[1]}: {problem}")
            elif is_python_name(posixpath.basename(m[1])):
                i, _ = env_program(words)
                found = words[i] if i is not None else ""
                if not allowed_interpreter(found, root, shims):
                    hits.append(f"{n}: Program {m[1]} found {found}, not a pinned interpreter")
        elif m := _RUNNING.match(line):
            if problem := program_problem(_tokens(m[1]), root, shims, cwd):
                hits.append(f"{n}: {problem}")
    return hits


def ninja_hits(text: str, root: Path, shims: tuple[str, ...], cwd: Path) -> tuple[list[str], int]:
    """(hits, commands read) over one build.ninja's COMMAND and command lines. `$COMMAND` is
    meson's rule indirection and is skipped; any other leading ninja variable is a hit."""
    hits, read = [], 0
    for n, line in enumerate(text.splitlines(), 1):
        if not (m := _NINJA_COMMAND.match(line)):
            continue
        if m[1].strip() in ("$COMMAND", "${COMMAND}"):
            continue  # meson's rule indirection: each COMMAND = line it stands for is read
        read += 1
        if m[1].startswith("$"):
            hits.append(f"{n}: {m[1].split()[0]} is a ninja variable the judge does not read")
            continue
        if problem := program_problem(_tokens(m[1]), root, shims, cwd):
            hits.append(f"{n}: {problem}")
    return hits, read


def config_log_hits(text: str, root: Path, shims: tuple[str, ...]) -> list[str]:
    """Every `configure:NNN: found <path>` with a Python name names an allowed interpreter."""
    hits = []
    for n, line in enumerate(text.splitlines(), 1):
        if (m := _CONFIGURE_FOUND.match(line)) and is_python_name(posixpath.basename(m[1])):
            if not allowed_interpreter(m[1], root, shims):
                hits.append(f"{n}: found {m[1]}, not a pinned interpreter")
    return hits


def config_logs(build: Path) -> list[Path]:
    """Every config.log under build/, except under the direct children the harness and lane keep."""
    logs = []
    for child in sorted(build.iterdir()) if build.is_dir() else ():
        if not child.is_dir() or child.name in CONFIG_LOG_SKIPS or child.name.startswith("lane-"):
            continue
        logs += sorted(p for p in child.rglob("config.log") if p.is_file())
    return logs


_PATH_ASSIGN = re.compile(r"""^\s*(?:export\s+)?PATH=["']?(.*?):\$\{?PATH\}?["']?\s*(?:#.*)?$""")
_SIMPLE_ASSIGN = re.compile(
    r"""^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=["']?([^"'`$(]*(?:\$\{?[A-Za-z_][A-Za-z0-9_]*\}?[^"'`$(]*)*)["']?\s*(?:#.*)?$"""
)


def _resolve(expr: str, values: dict[str, str]) -> str | None:
    """A shell word's variables replaced from `values`; None if one is unknown, or if the word
    holds a command substitution (`$(` or a backtick), which is never resolved."""
    if "$(" in expr or "`" in expr:
        return None
    missing = []

    def sub(m: re.Match[str]) -> str:
        if m[1] in values:
            return values[m[1]]
        missing.append(m[1])
        return ""

    out = _SHELL_VAR.sub(sub, expr)
    return None if missing else out


def step_path_folders(
    steps: dict[str, str], root: Path, line: dict[str, str]
) -> tuple[list[tuple[str, str]], list[str]]:
    """((step, folder), unresolved) for every folder a step script puts on PATH ahead of the rest:
    variables are read from common.sh's and the step's own simple assignments and from line.conf;
    a folder that cannot be resolved is returned as unresolved."""
    base = {"HERE": str(root), **line}
    common = steps.get("common.sh", "")
    folders: list[tuple[str, str]] = []
    unresolved: list[str] = []
    for name, text in sorted(steps.items()):
        values = dict(base)
        lines = (common.splitlines() if name != "common.sh" else []) + text.splitlines()
        for raw in lines:
            if raw.lstrip().startswith("#"):
                continue
            if m := _PATH_ASSIGN.match(raw):
                for part in m[1].split(":"):
                    folder = _resolve(part, values)
                    if folder is None:
                        unresolved.append(f"{name}: PATH folder {part} cannot be resolved")
                    else:
                        folders.append((name, posixpath.normpath(folder)))
            elif m := _SIMPLE_ASSIGN.match(raw):
                if (v := _resolve(m[2], values)) is not None:
                    values[m[1]] = v
    return folders, unresolved


def host_python_recipe_errors(root: Path) -> list[str]:
    """The recipe holds Decisions 3 to 5: the shim first on common.sh's PATH, step 10 writes and
    gates it, build.sh shadows the host's Python names with the stand-in and fails a step that ran
    one, and the stand-in finds its log from its own location."""
    errors = []
    common = code_text(root / "scripts/steps/common.sh") or ""
    if not re.search(r'^\s*export PATH="\$T/host-python:', common, re.M):
        errors.append("common.sh does not put $T/host-python first on PATH")
    step_10 = code_text(root / "scripts/steps/10_tools.sh") or ""
    errors += [
        f"10_tools.sh does not name {w}" for w in STEP_10_HOST_PYTHON_WORDS if w not in step_10
    ]
    build = code_text(root / "scripts/build.sh") or ""
    errors += [f"build.sh does not name {w}" for w in BUILD_SH_HOST_PYTHON_WORDS if w not in build]
    refuser = code_text(root / REFUSER)
    if refuser is None:
        return [*errors, f"{REFUSER} is missing"]
    for w in ('dirname "$0"', "no-host-python", "unpinned-python.log", "exit 1"):
        if w not in refuser:
            errors.append(f"{REFUSER} does not name {w}")
    own = {"0", "*", "name", "dir"}
    if foreign := sorted({m[1] for m in _SHELL_VAR.finditer(refuser)} - own):
        errors.append(f"{REFUSER} reads {', '.join(foreign)}: its log comes from its own location")
    return errors


def host_python_record_errors(
    root: Path, line: dict[str, str], steps: dict[str, str]
) -> tuple[list[str], list[str]]:
    """(errors, what was read) over a build's records: the meson logs and build.ninja files of
    MESON_BUILDS, every config.log under build/, the folders steps put on PATH, step 10's gate line
    and the stand-in's log."""
    build = root / "build"
    shims = shim_names(line["PYTHON_VERSION"])
    errors: list[str] = []
    read: list[str] = []
    for name in MESON_BUILDS:
        folder = build / name
        log = folder / "meson-logs" / "meson-log.txt"
        if log.is_file():
            hits = meson_log_hits(log.read_text(errors="replace"), root, shims, folder)
            errors += [f"{name}/meson-logs/meson-log.txt:{h}" for h in hits]
            read.append(f"{name}/meson-logs/meson-log.txt")
        ninja = folder / "build.ninja"
        if ninja.is_file():
            hits, n = ninja_hits(ninja.read_text(errors="replace"), root, shims, folder)
            errors += [f"{name}/build.ninja:{h}" for h in hits]
            read.append(f"{name}/build.ninja: {n} commands")
    for log in config_logs(build):
        rel_log = log.relative_to(build)
        errors += [
            f"{rel_log}:{h}" for h in config_log_hits(log.read_text(errors="replace"), root, shims)
        ]
        read.append(f"{rel_log}")
    folders, unresolved = step_path_folders(steps, root, line)
    errors += unresolved
    for step, folder in folders:
        if folder == f"{root}/{SHIM_DIR}" or not Path(folder).is_dir():
            continue
        named = sorted(p.name for p in Path(folder).iterdir() if is_python_name(p.name))
        if named:
            errors.append(
                f"{step}: {folder} sits ahead of the stand-in and holds {', '.join(named)}"
            )
        read.append(f"{step}: PATH folder {rel(Path(folder), root)}")
    gate = build / "logs" / "10_tools.log"
    m = GATE_LINE.search(gate.read_text(errors="replace")) if gate.is_file() else None
    if m is None:
        errors.append("build/logs/10_tools.log holds no `host python:` gate line")
    else:
        if (
            m[1] != f"{SHIM_DIR}/python3"
            or m[2] != line["PYTHON_VERSION"]
            or m[3] != "build/tools/python"
        ):
            errors.append(f"10_tools.log's gate line names {m[1]}, {m[2]}, {m[3]}")
        if m[4] != f"{STAND_IN_DIR}/python2":
            errors.append(f"10_tools.log: behind the shim python2 is {m[4]}, not the stand-in")
        read.append("build/logs/10_tools.log: the gate line")
    if (root / UNPINNED_LOG).exists():
        errors.append(f"{UNPINNED_LOG} exists: a step ran an unpinned Python")
    return errors, read


# numpy's own floating-point signals, kept in software: a recipe header force-included
# into every numpy C and C++ compile gives FE_INVALID and its siblings bits and sends numpy's three
# fe* calls to one weak flag word, since wasm has no floating-point status flags.
NPY_FENV_HEADER = "recipes/npy_fenv_flags.h"
NPY_FENV_CROSS = "recipes/wasi-numpy.cross"
NPY_FENV_INCLUDE = "'-include', '@ROOT@/recipes/npy_fenv_flags.h'"
NPY_FENV_COMPILERS = ("scripts/wasi-cc", "scripts/wasi-cxx")
NPY_FENV_RECORDS = "build/numpy-build/compile_commands.json"
NPY_FENV_HEADER_NEEDS = (
    ("the #error guard", re.compile(r"^#if defined\(FE_INVALID\).*\n#error ", re.M)),
    ("FE_INVALID's bit", re.compile(r"^#define FE_INVALID 0x01$", re.M)),
    ("FE_DIVBYZERO's bit", re.compile(r"^#define FE_DIVBYZERO 0x04$", re.M)),
    ("FE_OVERFLOW's bit", re.compile(r"^#define FE_OVERFLOW 0x08$", re.M)),
    ("FE_UNDERFLOW's bit", re.compile(r"^#define FE_UNDERFLOW 0x10$", re.M)),
    ("FE_INEXACT's bit", re.compile(r"^#define FE_INEXACT 0x20$", re.M)),
    (
        "the weak flag word",
        re.compile(r"^__attribute__\(\(weak\)\) int wasi_python_fe_flags;$", re.M),
    ),
    (
        "the feraiseexcept rename",
        re.compile(r"^#define feraiseexcept wasi_python_feraiseexcept$", re.M),
    ),
    (
        "the fetestexcept rename",
        re.compile(r"^#define fetestexcept wasi_python_fetestexcept$", re.M),
    ),
    (
        "the feclearexcept rename",
        re.compile(r"^#define feclearexcept wasi_python_feclearexcept$", re.M),
    ),
)


def npy_fenv_recipe_errors(cross: str, header: str | None) -> list[str]:
    """The recipe as written: the numpy cross file's one `c_args`
    and one `cpp_args` line each force-include the header once, and the header holds its guard,
    its five bits, its weak word and its three renames."""
    errors = []
    for key in ("c_args", "cpp_args"):
        lines = [t for t in cross.splitlines() if t.startswith(f"{key} ")]
        if len(lines) != 1:
            errors.append(f"{NPY_FENV_CROSS}: {len(lines)} {key} lines, not 1")
            continue
        n = lines[0].count(NPY_FENV_INCLUDE)
        if n != 1:
            errors.append(
                f"{NPY_FENV_CROSS}: {key} force-includes {NPY_FENV_HEADER} {n} times, not once"
            )
    if header is None:
        return [*errors, f"{NPY_FENV_HEADER} is missing"]
    errors += [
        f"{NPY_FENV_HEADER} lacks {what}"
        for what, rx in NPY_FENV_HEADER_NEEDS
        if not rx.search(header)
    ]
    return errors


def _record_argv(entry: dict) -> list[str]:
    """One compile record's command as an argument list: meson writes `command`, a shell string;
    the compile-database format allows `arguments`, a list."""
    if isinstance(entry.get("arguments"), list):
        return [str(a) for a in entry["arguments"]]
    return shlex.split(str(entry.get("command", "")))


def _is_cross_compile(argv: list[str]) -> bool:
    """A compile by the cross file's compilers: the first argument's path ends in scripts/wasi-cc or
    scripts/wasi-cxx (a whole path ending, never a name found anywhere in the
    command), and the command compiles (`-c`)."""
    if not argv or "-c" not in argv:
        return False
    first = argv[0].replace("\\", "/")
    return any(first == c or first.endswith("/" + c) for c in NPY_FENV_COMPILERS)


def npy_fenv_record_errors(records: list[dict]) -> tuple[list[str], dict[str, int]]:
    """Every numpy compile carries the header exactly once. An
    entry is read by its compiler, not its file's extension, so a `.S` or a generated source cannot
    escape; `cython` runs and links are not compiles. Returns (errors, counts)."""
    counts = {"compiles": 0, "c": 0, "c++": 0, "not compiles": 0}
    if not records:
        return [f"{NPY_FENV_RECORDS} lists no entry (a build that compiled nothing)"], counts
    errors = []
    for e in records:
        argv = _record_argv(e)
        if not _is_cross_compile(argv):
            counts["not compiles"] += 1
            continue
        counts["compiles"] += 1
        counts["c++" if argv[0].endswith("wasi-cxx") else "c"] += 1
        n = sum(
            1
            for flag, value in zip(argv, argv[1:], strict=False)
            if flag == "-include" and value.replace("\\", "/").endswith("/" + NPY_FENV_HEADER)
        )
        if n != 1:
            errors.append(f"{e.get('file')}: force-includes {NPY_FENV_HEADER} {n} times, not once")
    if not counts["compiles"]:
        errors.append(f"{NPY_FENV_RECORDS} lists no wasi-cc or wasi-cxx compile")
    return errors, counts


def npy_fenv_records_file_errors(root: Path) -> tuple[list[str], dict[str, int]]:
    """numpy's own compile records, read from the file itself: once the `compile records` need is
    met (any meson build left its records), numpy's file missing is a failure, never a skip."""
    p = root / NPY_FENV_RECORDS
    if not p.is_file():
        return [f"{NPY_FENV_RECORDS} is missing (numpy's compile records)"], {}
    return npy_fenv_record_errors(json.loads(p.read_text()))


# ---------------------------------------------------------------------------------------------
# One module, the engine seam, touches wasmtime-py's private API. The rule reads raw
# text, comments and docstrings included. Its last three alternations (the raw function handle,
# the from-pointer constructors, the pointer method) are assembled from two literals each, so
# that this file is not a hit of its own rule (U17 holds that it is not).

PRIVATE_ENGINE = re.compile(
    r"from wasmtime import [^\n]*\b_(?:ffi|bindings|func|wasi)\b"
    r"|\bwasmtime\._(?:ffi|bindings|func|wasi)\b"
    r"|(?<!self)\._context\(\)"
    r"|\._"
    r"func\b"
    r"|\b_from"
    r"_ptr\b"
    r"|\.p"
    r"tr\(\)"
)
ENGINE_SEAM = "src/wasi_python/_wasmtime_ffi.py"
ENGINE_SEAM_UNIT = "tests/unit/test_wasmtime_ffi.py"


def private_engine_hits(root: Path, subdirs: Iterable[str], exempt: Iterable[str]) -> list[str]:
    """Every line of a `.py` file under `subdirs` that reaches wasmtime-py's private API, as
    `path:line: text`, the files named in `exempt` (paths relative to `root`) left out."""
    skip = set(exempt)
    hits = []
    for p in files_under(root, *subdirs):
        if p.suffix != ".py" or rel(p, root) in skip:
            continue
        text = _text(p)
        if text is None:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if PRIVATE_ENGINE.search(line):
                hits.append(f"{rel(p, root)}:{n}: {line.strip()}")
    return hits


BINDINGS_HEADING = "## The bindings"
_BINDING_ROW = re.compile(r"^\| `([^`]*)`")


def _tuple_literal(tree: ast.Module, name: str) -> tuple | None:
    for node in tree.body:
        targets: list[ast.expr] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets = [node.target]
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            try:
                value = ast.literal_eval(node.value)  # type: ignore[union-attr]
            except ValueError:
                return None
            return value if isinstance(value, tuple) else None
    return None


def sheet_bindings(text: str) -> list[str]:
    """The first cell's backticked text of every row of the sheet's "The bindings" table: a
    line starting with ``| ` `` under that heading, up to the next heading. A tag after the
    backticks, such as `(optional)`, is not part of the name."""
    rows = []
    inside = False
    for line in text.splitlines():
        if line.startswith("## "):
            inside = line.strip() == BINDINGS_HEADING
            continue
        m = _BINDING_ROW.match(line) if inside else None
        if m:
            rows.append(m[1])
    return rows


def private_api_debt_errors(adapter: Path, sheet: Path) -> list[str]:
    """The debt sheet holds one row per entry of the adapter's `NEEDED` and `OPTIONAL` tuples,
    each a `(holder, name)` pair read as `holder.name`, and the adapter's module docstring names
    every one; read statically, with `ast`, so no wasmtime-py is imported."""
    if not adapter.is_file():
        return [f"{adapter.name} does not exist"]
    if not sheet.is_file():
        return [f"{sheet} does not exist"]
    tree = ast.parse(adapter.read_text(encoding="utf-8"), str(adapter))
    errors = []
    names: list[str] = []
    for which in ("NEEDED", "OPTIONAL"):
        pairs = _tuple_literal(tree, which)
        if pairs is None:
            errors.append(f"{adapter.name}: {which} is not a tuple literal")
            continue
        for pair in pairs:
            if not (
                isinstance(pair, tuple) and len(pair) == 2 and all(isinstance(s, str) for s in pair)
            ):
                errors.append(f"{adapter.name}: {which} holds {pair!r}, not a (holder, name) pair")
                continue
            names.append(pair[0] + "." + pair[1])
    rows = sheet_bindings(sheet.read_text(encoding="utf-8"))
    errors += [f"{name}: no row of the sheet's table" for name in names if name not in rows]
    errors += [
        f"{row}: a row naming no entry of NEEDED or OPTIONAL" for row in rows if row not in names
    ]
    doc = ast.get_docstring(tree) or ""
    errors += [f"{name}: not named in the adapter's docstring" for name in names if name not in doc]
    return errors


# ---------------------------------------------------------------------------------------------
# Code speaks for itself: a comment or a docstring gives its reason in words and points at no
# project document. The judge may read those documents as data; only what a reader is told is
# held here.

CITATION_RULES = (
    ("specification", re.compile(r"\bspec(?:ification)?s?\s+\d{3}\b", re.I)),
    # A specification by its bare number as a possessive: three digits, the first a zero.
    ("specification", re.compile(r"(?<![\w.$/-])0\d{2}'s\b")),
    # The constitution's sections are numbered like 4.15; a licence's (Apache-2.0's 4(b)) are not.
    ("constitution", re.compile(r"\bconstitution\s*§|§\s*\d+\.\d+", re.I)),
    ("memo", re.compile(r"\bmemo\b", re.I)),
    (
        "review",
        re.compile(r"\breviews?\b[\s,:(`'\"]*(?:\d{4}-\d{2}-\d{2}|[\w.-]*/(?=[\w.-]))", re.I),
    ),
    # A review named by its kind: the one of a build, the one before it, a security one, a
    # second one.
    (
        "review",
        re.compile(
            r"\b(?:pre-build|build|delta|follow-up|security|integration)\s+review\b"
            r"|\bre-review\b|\bconfirmation's",
            re.I,
        ),
    ),
    ("question", re.compile(r"\bquestion\s+\d+\b", re.I)),
    ("context path", re.compile(r"\bcontext/[a-z_]+")),
    ("finding", re.compile(r"(?<![A-Za-z0-9_])[CDFLNS]\d{1,2}(?:\.\d+)?(?![A-Za-z0-9_])")),
    # The other letters a finding takes (High, Medium, a mutation), only where a review names it,
    # since alone they are also a milestone's or a chip's name.
    (
        "named finding",
        re.compile(
            r"(?i:\b(?:re-review|review|confirmation)(?:'s)?),?\s+(?i:(?:finding|mutation)\s+)?"
            r"[ABEGHIJKMOPQRTUVWXYZ]\d{1,2}\b"
        ),
    ),
)
CITATION_SUFFIXES = {".py", ".sh", ".toml", ".yml", ".yaml"}
TRAILING_COMMENT = re.compile(r"\s#\s.*$")


def _comment_blocks(lines: Iterable[tuple[int, str, bool]]) -> list[tuple[int, str]]:
    """Join comments into blocks: each `(line, text, whole_line)` comment that fills its line and
    follows a whole-line comment on the line before joins that block, its `#`s dropped, so a
    citation broken across two comment lines is read whole. A trailing comment stands alone."""
    out: list[tuple[int, str]] = []
    last = -1
    for n, text, whole in lines:
        body = text.lstrip().lstrip("#")
        if whole and n == last + 1 and out:
            out[-1] = (out[-1][0], out[-1][1] + "\n" + body)
        else:
            out.append((n, body))
        last = n if whole else -1
    return out


def _python_prose(text: str) -> list[tuple[int, str]]:
    """(first line, text) of every comment block and every docstring of a Python source:
    comments from `tokenize`, docstrings as the string tokens `ast` places first in a module, a
    class or a function. Code and every other string literal are left out."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
        tree = ast.parse(text)
    except (tokenize.TokenError, SyntaxError, ValueError):
        return []
    starts = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                starts.add((first.lineno, first.col_offset))
    lines = text.splitlines()
    comments = [
        (t.start[0], t.string, not lines[t.start[0] - 1][: t.start[1]].strip())
        for t in tokens
        if t.type == tokenize.COMMENT
    ]
    docs = [
        (t.start[0], t.string) for t in tokens if t.type == tokenize.STRING and t.start in starts
    ]
    return _comment_blocks(comments) + docs


def _hash_comments(text: str) -> list[tuple[int, str]]:
    """(first line, text) of every `#` comment block of a shell, TOML or YAML file, or any other
    text file: lines that start with `#`, joined while they run on, or the part of a line after a
    ` # `."""
    found = []
    for n, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            found.append((n, line.strip(), True))
        elif m := TRAILING_COMMENT.search(line):
            found.append((n, m[0].strip(), False))
    return _comment_blocks(found)


def context_citation_hits(path: Path) -> list[tuple[int, str, str]]:
    """(line, rule, phrase) for each citation of a project document in the comments and the
    docstrings of one file: a specification's number, the constitution's sections, the word for
    a research write-up, a review named by its kind or followed by a date or a path, a numbered
    question of the owner's, a path under the knowledge tree, or a review finding's identifier.
    A Python file is read through its tokens; a Markdown page whole, since all of it is prose a
    reader sees; any other file through its `#` comments. A citation broken across lines is found
    whole, on the line it starts, its spaces made one."""
    text = _text(path)
    if text is None:
        return []
    if path.suffix == ".py":
        prose = _python_prose(text)
    elif path.suffix == ".md":
        prose = [(1, text)]
    else:
        prose = _hash_comments(text)
    return sorted(
        (n + block[: m.start()].count("\n"), rule, " ".join(m[0].split()))
        for n, block in prose
        for rule, pattern in CITATION_RULES
        for m in pattern.finditer(block)
    )


def context_citation_files(root: Path) -> list[Path]:
    """The files the citation rule reads: every Python, shell, TOML and YAML file under `tests/`
    and `.github/workflows/`, every text file under `scripts/` and `release/`, and the public
    pages: the README, the security policy and every Markdown page under `docs/`."""
    picked = [
        p for p in files_under(root, "tests", ".github/workflows") if p.suffix in CITATION_SUFFIXES
    ]
    picked += [p for p in files_under(root, "scripts", "release") if _text(p) is not None]
    return picked + public_pages(root)


def news_changelogs(root: Path) -> list[tuple[Path, int, str]]:
    """(file, first line, text) of every news file's `## Changelog` section, read as text so a
    broken news file is still read; its shape is the news files' own check."""
    folder = root / news.CHANGES
    out = []
    for p in sorted(folder.glob("*.md")) if folder.is_dir() else []:
        if not news.NAME.fullmatch(p.name):
            continue
        lines = p.read_text(encoding="utf-8").splitlines()
        start = next((i for i, line in enumerate(lines) if line.strip() == "## Changelog"), None)
        if start is None:
            continue
        end = next(
            (i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines)
        )
        out.append((p, start + 2, "\n".join(lines[start + 1 : end])))
    return out


def release_note_hits(root: Path) -> list[str]:
    """Each citation of a project document, by the public pages' rules, and each reserved
    embedder name in the release's notes: every news file's entries, and the changelog's header
    and its sections written for the reader. The sections published before are not read."""
    names_file = root / "context" / "embedders.txt"
    names = read_names(names_file) if names_file.is_file() else []
    blocks = [(rel(p, root), line, text) for p, line, text in news_changelogs(root)]
    changelog = root / "CHANGELOG.md"
    if changelog.is_file():
        blocks += [
            ("CHANGELOG.md", s.line, s.body)
            for s in news.reader_sections(changelog.read_text(encoding="utf-8"))
        ]
    hits = set()
    for where, first, text in blocks:
        for rule, pattern in CITATION_RULES:
            for m in pattern.finditer(text):
                line = first + text[: m.start()].count("\n")
                hits.add((where, line, rule, " ".join(m[0].split())))
        for n, line_text in enumerate(text.splitlines()):
            hits.update((where, first + n, "embedder", x) for x in names if x in line_text.lower())
    return [f"{w}:{n}: {rule}: {phrase}" for w, n, rule, phrase in sorted(hits)]


# The pages a user reads outside the site: the root's README and security policy, which GitHub
# shows to every visitor and every reporter, and wasi-python's own two in its folder, its README
# being its wheel's description.
PUBLIC_FILES = ("README.md", "SECURITY.md")


def public_pages(root: Path) -> list[Path]:
    """The pages a user reads: the root's public files and the documentation site's Markdown
    pages."""
    return files_under(root, *PUBLIC_FILES) + [
        p for p in files_under(root, "docs") if p.suffix == ".md"
    ]


# ---------------------------------------------------------------------------------------------
# Strings speak for themselves too: a message, a help text, a title or a program a check holds
# gives its reason in words. The forms are the comment rule's but two. In a string a path is
# what the code opens or the file a message asks a person to fix, and a letter with a digit is
# a label (a case, a test id, a placeholder), so neither is refused; a finding a review names is,
# whatever its letter.

_SAME_IN_STRINGS = {"specification", "constitution", "memo", "question"}
STRING_CITATION_RULES = (
    *((rule, pattern) for rule, pattern in CITATION_RULES if rule in _SAME_IN_STRINGS),
    ("review", re.compile(r"\breviews?\b[\s,:(`'\"]*\d{4}-\d{2}-\d{2}", re.I)),
    # A review by the number of the specification it reviewed.
    ("review", re.compile(r"\breviews?\s+0\d{2}\b", re.I)),
    *(
        (rule, pattern)
        for rule, pattern in CITATION_RULES
        if rule == "review" and "pre-build" in pattern.pattern
    ),
    (
        "named finding",
        re.compile(
            r"(?i:\b(?:re-review|review|confirmation)(?:'s)?),?\s+(?i:(?:finding|mutation)\s+)?"
            r"[A-Z]\d{1,2}(?:\.\d+)?\b"
        ),
    ),
)
# The functions of `re` whose first argument is a pattern, the rule's own vocabulary.
PATTERN_FUNCTIONS = {
    "compile",
    "search",
    "match",
    "fullmatch",
    "findall",
    "finditer",
    "sub",
    "subn",
    "split",
}
# The literal text inside an f-string or a t-string, between its replacement fields.
_MIDDLE_TOKENS = {
    getattr(tokenize, name)
    for name in ("FSTRING_MIDDLE", "TSTRING_MIDDLE")
    if hasattr(tokenize, name)
}


def _pattern_nodes(node: ast.AST) -> Iterable[ast.AST]:
    """The nodes of a pattern argument, stopping at a call: what a call is given (the text of
    `re.escape`, say) is text, not the pattern."""
    yield node
    if not isinstance(node, ast.Call):
        for child in ast.iter_child_nodes(node):
            yield from _pattern_nodes(child)


def _not_read(tree: ast.AST) -> tuple[set[tuple[int, int]], set[int]]:
    """What the string rule leaves to others: the start of every token the comment rule reads as
    a docstring (the first token of a plain string constant that opens a module, a class or a
    function), and the nodes that are a pattern given to a function of `re` or the phrase of an
    allowance row (the second item of a three-item row assigned to a name ending in
    `_ALLOWED`)."""
    docs: set[tuple[int, int]] = set()
    nodes: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                # Keyed by the statement, as the comment rule keys it: a parenthesized string
                # starts after its parenthesis, so it is no docstring to either rule.
                docs.add((first.lineno, first.col_offset))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "re"
            and node.func.attr in PATTERN_FUNCTIONS
        ):
            given = node.args[:1] + [k.value for k in node.keywords if k.arg == "pattern"]
            nodes.update(id(sub) for arg in given for sub in _pattern_nodes(arg))
        elif isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id.endswith("_ALLOWED") for t in targets):
                rows = node.value.elts if isinstance(node.value, ast.Tuple | ast.List) else []
                nodes.update(
                    id(row.elts[1])
                    for row in rows
                    if isinstance(row, ast.Tuple) and len(row.elts) == 3
                )
    return docs, nodes


def _literal_pieces(
    tokens: list[tokenize.TokenInfo], skip: set[tuple[int, int]]
) -> list[tuple[int, str, bool]]:
    """(line, text, spans lines) for each literal part of one string literal's tokens, in order:
    a plain string token's value, an f-string's (or a t-string's) literal parts, and `{…}` for
    each replacement field; the strings inside a field are their own literals."""
    pieces: list[tuple[int, str, bool]] = []
    depth = 0
    for tok in tokens:
        if tok.type == tokenize.OP and tok.string == "{":
            depth += 1
        elif tok.type == tokenize.OP and tok.string == "}":
            depth -= 1
            if depth == 0:
                pieces.append((tok.start[0], "{…}", False))
        elif depth == 0 and tok.type == tokenize.STRING and tok.start not in skip:
            value = ast.literal_eval(tok.string)
            text = value.decode("latin-1") if isinstance(value, bytes) else str(value)
            pieces.append((tok.start[0], text, tok.end[0] > tok.start[0]))
        elif depth == 0 and tok.type in _MIDDLE_TOKENS:
            pieces.append((tok.start[0], tok.string, tok.end[0] > tok.start[0]))
    return pieces


def _python_strings(text: str) -> list[list[tuple[int, str, bool]]]:
    """The literal parts of every string literal of a Python source that the string rule reads:
    each `str` or `bytes` constant (its implicitly concatenated tokens together) and each
    f-string or t-string, less what `_not_read` leaves to others. A source that does not parse
    gives none."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
        tree = ast.parse(text)
    except (tokenize.TokenError, SyntaxError, ValueError):
        return []
    docs, skipped = _not_read(tree)
    joined = (ast.JoinedStr, getattr(ast, "TemplateStr", ast.JoinedStr))
    parts: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, joined):
            parts.update(id(v) for v in node.values)
        spec = getattr(node, "format_spec", None)  # a field's format spec is part of its field
        if isinstance(spec, ast.AST):
            parts.add(id(spec))
    starts = [t.start for t in tokens]
    literals = []
    for node in ast.walk(tree):
        is_text = isinstance(node, ast.Constant) and isinstance(node.value, str | bytes)
        if not (is_text or isinstance(node, joined)) or id(node) in parts or id(node) in skipped:
            continue
        begin = (node.lineno, node.col_offset)
        end = (node.end_lineno or node.lineno, node.end_col_offset or 0)
        i = bisect.bisect_left(starts, begin)
        span = []
        while i < len(tokens) and tokens[i].start < end:
            span.append(tokens[i])
            i += 1
        literals.append(_literal_pieces(span, docs))
    return literals


def _uncommented_lines(text: str) -> list[list[tuple[int, str, bool]]]:
    """Every line of a shell, TOML or YAML file, or any other text file, that is not a `#`
    comment, without its trailing ` # ` comment: the complement of the comment rule's reading,
    so a command's words, a step's name and a value are read."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("#"):
            continue
        m = TRAILING_COMMENT.search(line)
        out.append([(n, line[: m.start()] if m else line, False)])
    return out


def string_citation_hits(path: Path) -> list[tuple[int, str, str]]:
    """(line, rule, phrase) for each citation of a project document in the string literals of
    one file: a specification's number, the constitution's sections, the word for a research
    write-up, a review dated, numbered or named by its kind, a numbered question of the owner's,
    or a finding a review names. A Python file is read through `ast` and its tokens; any other
    file through its lines that are not comments. Each part of a literal keeps its own line, and
    a part that spans lines adds the newlines before the phrase."""
    text = _text(path)
    if text is None:
        return []
    literals = _python_strings(text) if path.suffix == ".py" else _uncommented_lines(text)
    hits = []
    for pieces in literals:
        joined = "".join(t for _, t, _ in pieces)
        bounds = []
        at = 0
        for line, part, spans in pieces:
            bounds.append((at, line, part, spans))
            at += len(part)
        for rule, pattern in STRING_CITATION_RULES:
            for m in pattern.finditer(joined):
                offset, line, part, spans = next(b for b in reversed(bounds) if b[0] <= m.start())
                if spans:
                    line += part[: m.start() - offset].count("\n")
                hits.append((line, rule, " ".join(m[0].split())))
    return sorted(hits)


def string_citation_files(root: Path, later: Iterable[str] = ()) -> list[Path]:
    """The files the string rule reads: the comment rule's code files (a public page is read
    whole by that rule already), every `.py` under `src/`, and `pyproject.toml`, less those
    whose path from the root matches a pattern of `later`."""
    pages = set(public_pages(root))
    files = [p for p in context_citation_files(root) if p not in pages]
    files += [p for p in files_under(root, "src") if p.suffix == ".py"]
    files += files_under(root, "pyproject.toml")
    return [p for p in files if not any(fnmatch.fnmatch(rel(p, root), g) for g in later)]


# numpy on the set's OpenBLAS: numpy's meson finds step 38's OpenBLAS, a per-file header
# sends numpy's int-declared LAPACK calls to 35 shims of ours, and one OpenBLAS, with no
# lapack_lite, is linked. The rules, pure over text and name sets, need no build.
ONE_LAPACK_CROSS = "recipes/wasi-numpy.cross"
ONE_LAPACK_HEADER = "recipes/numpy_lapack_abi.h"
ONE_LAPACK_MAP = "recipes/numpy_file_includes.txt"
ONE_LAPACK_STEP = "scripts/steps/40_numpy.sh"
ONE_LAPACK_PKGCONF = "pkg-config = '@ROOT@/build/tools/pylib/pkgconf/.bin/pkgconf'"
ONE_LAPACK_MESON = "-Dblas=openblas -Dlapack=openblas -Dallow-noblas=false"
ONE_LAPACK_PREFIX = "#define BLAS_SYMBOL_PREFIX wasi_numpy_"
ONE_LAPACK_ENTRIES = (
    ("linalg/umath_linalg.cpp", "@ROOT@/recipes/numpy_lapack_abi.h", 1),
    ("linalg/lapack_litemodule.c", "@ROOT@/recipes/numpy_lapack_abi.h", 1),
    ("lapack_lite/python_xerbla.c", "@ROOT@/recipes/numpy_lapack_abi.h", 2),
    ("common/python_xerbla.c", "@ROOT@/recipes/numpy_lapack_abi.h", 1),
)
ONE_LAPACK_ARCHIVE = "libopenblas.a"
ONE_LAPACK_SHIMS = "libnumpy_lapack_shims.a"
ONE_LAPACK_XERBLA = "wasi_numpy_xerbla_"
ONE_LAPACK_REQUIRED = ("dgesv_", "dgesdd_", "cblas_dgemm", "xerbla_", "wasi_numpy_dgesv_")
LINK_MAP_SYMBOL = re.compile(r"^\s+-\s+[0-9a-f]+\s+[0-9a-f]+\s+(\S+?)\((.+)\):\(([^)]+)\)$")


def include_map_entries(text: str) -> list[tuple[str, str, int]]:
    """A per-file include map's entries (wasi-cc's format): suffix, header, count (1 if absent)."""
    entries = []
    for line in text.splitlines():
        words = line.split()
        if not words or words[0].startswith("#"):
            continue
        entries.append((words[0], words[1], int(words[2]) if len(words) > 2 else 1))
    return entries


def one_lapack_recipe_errors(
    cross: str, header: str | None, include_map: str, step: str
) -> list[str]:
    """The recipe as written: the numpy cross file names step 10's pkgconf and no
    BLAS_SYMBOL_PREFIX; the header sets numpy's prefix; the per-file map has exactly its four
    entries and counts; step 40 asks meson for OpenBLAS and refuses a fallback."""
    errors = []
    if "BLAS_SYMBOL_PREFIX" in cross:
        errors.append(f"{ONE_LAPACK_CROSS} still names BLAS_SYMBOL_PREFIX")
    if ONE_LAPACK_PKGCONF not in cross:
        errors.append(f"{ONE_LAPACK_CROSS} does not name step 10's pkgconf")
    if header is None:
        errors.append(f"{ONE_LAPACK_HEADER} is missing")
    elif ONE_LAPACK_PREFIX not in header.splitlines():
        errors.append(f"{ONE_LAPACK_HEADER} does not say {ONE_LAPACK_PREFIX!r}")
    got = include_map_entries(include_map)
    if got != list(ONE_LAPACK_ENTRIES):
        errors.append(f"{ONE_LAPACK_MAP} has {got}, not {list(ONE_LAPACK_ENTRIES)}")
    if ONE_LAPACK_MESON not in step:
        errors.append(f"{ONE_LAPACK_STEP} does not pass {ONE_LAPACK_MESON}")
    return errors


def include_log_errors(entries: list[tuple[str, str, int]], log: str | None) -> list[str]:
    """Each per-file entry matched exactly its count of compiles in wasi-cc's log (its first field
    is the matched suffix). A missing log, once a build exists, is a failure."""
    if log is None:
        return ["build/numpy-build/file-includes.log is missing (step 40's per-file include log)"]
    seen = [line.split("\t", 1)[0] for line in log.splitlines() if line.strip()]
    return [
        f"per-file include {suffix} matched {seen.count(suffix)} compiles, not {count}"
        for suffix, _, count in entries
        if seen.count(suffix) != count
    ]


def numpy_blas_record_errors(records: list[dict], objects: list[str]) -> list[str]:
    """numpy's records name no lapack_lite f2c compile, object or BLAS_SYMBOL_PREFIX."""
    errors = []
    for e in records:
        argv = _record_argv(e)
        if re.search(r"lapack_lite/f2c[^/]*\.c$", str(e.get("file", ""))):
            errors.append(f"numpy compiles {e.get('file')}: lapack_lite's f2c LAPACK")
        if any(a.startswith("-DBLAS_SYMBOL_PREFIX") for a in argv):
            errors.append(f"{e.get('file')}: carries -DBLAS_SYMBOL_PREFIX")
    errors += [f"build/numpy-build holds {o}" for o in objects if "lapack_lite_f2c" in o]
    return errors


def numpy_deps_errors(deps: dict[str, list[str]], archive: Path) -> list[str]:
    """Each numpy module's .deps names OpenBLAS, and only as `archive` by path or as -lopenblas
    with -L its folder: one OpenBLAS, scipy's."""
    errors = []
    for name, tokens in deps.items():
        named = [t for t in tokens if "openblas" in t]
        if not named:
            errors.append(f"{name} names no OpenBLAS")
        for t in named:
            if t == "-lopenblas":
                continue
            p = t[2:] if t.startswith("-L") else t
            want = archive.parent if t.startswith("-L") else archive
            if Path(p).resolve() != want.resolve():
                errors.append(f"{name} names {t}, not {want}")
    return errors


def one_lapack_errors(
    map_lines: Iterable[str],
    openblas_defined: set[str],
    shims_defined: set[str],
    called: set[str],
    is_global: Callable[[str, str, str], bool] = lambda archive, member, symbol: True,
) -> list[str]:
    """One OpenBLAS and no lapack_lite in python.wasm's link map: every symbol libopenblas.a defines
    that the link takes comes from that archive, once; no lapack_lite f2c object and no
    numpy_lapack_lite_ symbol; every wasi_numpy_ shim once, from numpy's shims archive, and
    wasi_numpy_xerbla_ once, from numpy's python_xerbla; and the shims defined are exactly the
    wasi_numpy_ names numpy's two linear-algebra objects call, less xerbla. Only global definitions
    count: `is_global(archive, member, symbol)` says whether that member defines the name globally.
    f2c's LAPACK files, OpenBLAS's own among them, and scipy's PROPACK and ARPACK each carry a file-
    local `static` complex dot wrapper named cdotc_ or zdotu_, which the map lists like any function
    but which no other object can call (build phase 2)."""
    errors = []
    sources: dict[str, list[tuple[str, str]]] = {}
    for line in map_lines:
        m = LINK_MAP_SYMBOL.match(line.rstrip("\n"))
        if not m:
            continue
        archive, member, symbol = m[1], m[2], m[3]
        if member.startswith("lapack_lite_f2c"):
            errors.append(f"the link takes {member} from {Path(archive).name}")
        if symbol.startswith("numpy_lapack_lite_"):
            errors.append(f"the link takes {symbol}")
        if symbol in openblas_defined or symbol.startswith("wasi_numpy_"):
            if is_global(archive, member, symbol):
                sources.setdefault(symbol, []).append((archive, member))
    for symbol, where in sorted(sources.items()):
        if len(where) != 1:
            errors.append(f"{symbol} is linked {len(where)} times")
        archive, member = where[0]
        name = archive.replace("\\", "/").rsplit("/", 1)[-1]
        if symbol == ONE_LAPACK_XERBLA:
            if "python_xerbla" not in member:
                errors.append(f"{symbol} comes from {name}({member}), not numpy's python_xerbla")
        elif symbol.startswith("wasi_numpy_"):
            if name != ONE_LAPACK_SHIMS:
                errors.append(f"{symbol} comes from {name}, not {ONE_LAPACK_SHIMS}")
        elif name != ONE_LAPACK_ARCHIVE:
            errors.append(f"{symbol} comes from {name}, not {ONE_LAPACK_ARCHIVE}")
    if not any(s in openblas_defined for s in sources):
        errors.append(f"the link takes no symbol from {ONE_LAPACK_ARCHIVE}")
    errors += [f"the link takes no {s}" for s in ONE_LAPACK_REQUIRED if s not in sources]
    wanted = called - {ONE_LAPACK_XERBLA}
    errors += [f"shim {s} is called by no numpy object" for s in sorted(shims_defined - wanted)]
    errors += [f"numpy calls {s}, which no shim defines" for s in sorted(wanted - shims_defined)]
    return errors


# ---------------------------------------------------------------------------------------------
# A uv project's lock, read as uv reads it

_REQUIREMENT = re.compile(
    r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*(?:@\s*([^;\s]+))?([^;]*)"
)
_SOURCE_TREE = ("directory", "editable", "virtual")


def _dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _requirement_pins(pyproject: dict) -> set[tuple[str, str]]:
    """The project's requirements as (name, url or specifier), its uv sources applied, the
    specifier without spaces as uv writes it."""
    sources = pyproject.get("tool", {}).get("uv", {}).get("sources", {})
    urls = {_dist_name(k): v["url"] for k, v in sources.items() if "url" in v}
    pins = set()
    for text in pyproject.get("project", {}).get("dependencies", []):
        m = _REQUIREMENT.match(text)
        name = _dist_name(m[1]) if m else text
        pins.add((name, (m[2] or urls.get(name) or re.sub(r"\s+", "", m[3])) if m else "?"))
    return pins


def _dependency_entries(package: dict) -> list[dict]:
    entries = list(package.get("dependencies", []))
    for table in ("optional-dependencies", "dev-dependencies"):
        for group in package.get(table, {}).values():
            entries += group
    return entries


def lock_errors(lock_text: str, pyproject_text: str) -> list[str]:
    """What keeps uv from taking a lock as its project's: the lock does not parse; a dependency
    entry for a name that several packages share does not name its source, and its version too
    unless the source is a source tree; an entry matches no package, or several; or the root
    package's requirements (names and pins; markers and extras are left out) or Python bound
    differ from the project's. It reads the files only, so it needs no network, cache or
    interpreter."""
    try:
        lock = tomllib.loads(lock_text)
    except tomllib.TOMLDecodeError as e:
        return [f"the lock does not parse: {e}"]
    pyproject = tomllib.loads(pyproject_text)
    packages = lock.get("package", [])
    by_name: dict[str, list[dict]] = {}
    for p in packages:
        by_name.setdefault(_dist_name(p["name"]), []).append(p)
    errors = []
    for p in packages:
        for dep in _dependency_entries(p):
            same = by_name.get(_dist_name(dep["name"]), [])
            tree = any(k in dep.get("source", {}) for k in _SOURCE_TREE)
            if len(same) > 1 and ("source" not in dep or ("version" not in dep and not tree)):
                missing = "source" if "source" not in dep else "version"
                errors.append(
                    f"{p['name']} {p.get('version', '')}: its {dep['name']} entry has no {missing},"
                    f" and {len(same)} packages are named {dep['name']}"
                )
                continue
            found = [
                q
                for q in same
                if dep.get("version", q.get("version")) == q.get("version")
                and dep.get("source", q.get("source")) == q.get("source")
            ]
            if len(found) != 1:
                by = "+".join(k for k in ("version", "source") if k in dep)
                entry = f"{dep['name']} entry by {by}" if by else f"bare {dep['name']} entry"
                errors.append(
                    f"{p['name']} {p.get('version', '')}: its {entry} matches {len(found)} packages"
                )
    project = pyproject.get("project", {})
    root = [p for p in packages if _dist_name(p["name"]) == _dist_name(project.get("name", ""))]
    if len(root) != 1:
        return errors + [f"the lock holds {len(root)} packages named {project.get('name')}"]
    locked = {
        (_dist_name(r["name"]), r.get("url") or re.sub(r"\s+", "", r.get("specifier", "")))
        for r in root[0].get("metadata", {}).get("requires-dist", [])
    }
    wanted = _requirement_pins(pyproject)
    errors += [
        f"the project requires {n} {pin}, the lock does not" for n, pin in sorted(wanted - locked)
    ]
    errors += [
        f"the lock requires {n} {pin}, the project does not" for n, pin in sorted(locked - wanted)
    ]
    if lock.get("requires-python") != project.get("requires-python"):
        errors.append(
            f"the lock's requires-python {lock.get('requires-python')!r} is not the project's"
            f" {project.get('requires-python')!r}"
        )
    return errors


# ---------------------------------------------------------------------------------------------
# The build's inputs, read by their pins

# A pin looked up by a pattern: `grep "  <name>$" …SHA256SUMS`, where a `.` in the name matches any
# character, so an unpinned name can pass on another name's line. Pins are selected by their exact
# name field instead (scripts/steps/common.sh's pin_line).
PIN_GREP = re.compile(r"""\bgrep\b[^|;]*["'] +\$""")
# The same in awk: the name field matched as a regular expression, not compared as text.
PIN_AWK_MATCH = re.compile(r"\$2\s*~")


def pin_lookup_hits(files: Iterable[Path], root: Path) -> list[str]:
    """Every shell line that selects a line of SHA256SUMS by a pattern: `grep " $…"` (any number of
    spaces) on a line naming SHA256SUMS, or an awk `$2 ~` match in a script that reads it (an awk
    program spans lines, so the file is the unit there)."""
    hits = []
    for p in files:
        if not is_shell(p):
            continue
        reads_pins = "SHA256SUMS" in (_text(p) or "")
        for n, line in _code_lines(p):
            if (PIN_GREP.search(line) and "SHA256SUMS" in line) or (
                reads_pins and PIN_AWK_MATCH.search(line)
            ):
                hits.append(f"{rel(p, root)}:{n}: {line.strip()[:100]}")
    return hits


# Meson never downloads: a wrap that pkg-config does not satisfy fails the configure instead of
# cloning. Every configure passes common.sh's MESON_WRAP; step 37's HarfBuzz keeps its own stricter
# default (nofallback, which refuses a local subproject too). Contourpy's configure is the one
# exemption: its sdist ships no wrap file and no subprojects folder, so it has nothing to fetch,
# and it writes meson's options into a file that ships, so the flag would change the zip. The
# exemption holds only for the sdist that was checked; a new contourpy is checked again first.
MESON_WRAP_LINE = re.compile(r'^MESON_WRAP="?--wrap-mode=nodownload"?\s*$', re.M)
MESON_SETUP = re.compile(r'\bmeson\s+setup\b|"\$MESON"\s+setup\b')
WRAP_ASSIGNMENT = re.compile(r"(?<![\w$-])wrap=(\S*)")
WRAP_MODES = ("--wrap-mode=nofallback", "--wrap-mode=nodownload")
CONTOURPY_STEP = "55_matplotlib.sh"
CONTOURPY_SETUP = "contourpy-build"
CONTOURPY_CHECKED = "1.4.0"
CONTOURPY_VERSION = re.compile(r"\bcontourpy-(\d+(?:\.\d+)*)")


def meson_wrap_errors(steps: dict[str, str]) -> list[str]:
    """`steps` maps each file name under scripts/steps/ to its text. One line per configure that
    could fetch a subproject, per `wrap=` that names another mode, and for common.sh's variable."""
    errors = []
    if not MESON_WRAP_LINE.search(steps.get("common.sh", "")):
        errors.append('common.sh does not set MESON_WRAP="--wrap-mode=nodownload"')
    setups = 0
    for name, text in sorted(steps.items()):
        code = [
            (n, s) for n, s in enumerate(text.splitlines(), 1) if not s.lstrip().startswith("#")
        ]
        for n, line in code:
            for m in WRAP_ASSIGNMENT.finditer(line):
                if m[1].strip("\"'") not in WRAP_MODES:
                    errors.append(f"{name}:{n}: wrap={m[1]} is not nofallback or nodownload")
            if not MESON_SETUP.search(line):
                continue
            setups += 1
            if "$MESON_WRAP" in line:
                continue
            if name == CONTOURPY_STEP and CONTOURPY_SETUP in line:
                found = set(CONTOURPY_VERSION.findall(text))
                if found != {CONTOURPY_CHECKED}:
                    errors.append(
                        f"{name}:{n}: contourpy's configure is exempt only for contourpy-"
                        f"{CONTOURPY_CHECKED}, whose sdist was checked for wrap files; this step"
                        f" unpacks {', '.join(sorted(found)) or 'no contourpy'}"
                    )
                continue
            errors.append(f"{name}:{n}: a meson configure without $MESON_WRAP")
    if not setups:
        errors.append("no meson setup line under scripts/steps/")
    return errors


# curl keeps HTTPS: on the first request, on every redirect, and at TLS 1.2 or later.
# A command word: at the start, after a separator or a keyword, or after a prefix that runs the next
# word as a command (`!`, `command`, `sudo`, `env`, `timeout N`, a variable assignment).
COMMAND_START = (
    r"(?:^|[;&|(`]|\$\(|\bthen\b|\bdo\b|\bexec\b|\brun:|\bif\b|\bwhile\b|\buntil\b|!|"
    r"\bcommand\b|\bsudo\b|\benv\b|\btimeout\s+\S+|\b[A-Za-z_]\w*=\S*)"
)
CURL_COMMAND = re.compile(COMMAND_START + r"\s*curl(?=\s|$)")
# wget has no way to refuse a redirect off HTTPS, so the fetches use curl alone.
WGET_COMMAND = re.compile(COMMAND_START + r"\s*wget(?=\s|$)")
CURL_FLAGS = ("--proto '=https'", "--proto-redir '=https'", "--tlsv1.2")


def curl_lines(text: str, command: re.Pattern[str] = CURL_COMMAND) -> list[tuple[int, str]]:
    """The curl commands (or those `command` matches) of a shell script or a workflow,
    `\\`-continued lines joined, comments and `curl --version` left out; each with the number of
    its first line."""
    out, start, held = [], 0, ""
    for n, line in enumerate(text.splitlines(), 1):
        if not held:
            start = n
            if line.lstrip().startswith("#"):
                continue
        if line.rstrip().endswith("\\"):
            held += line.rstrip()[:-1] + " "
            continue
        logical, held = held + line, ""
        if command.search(logical) and not re.search(r"\bcurl\s+--version\b", logical):
            out.append((start, logical))
    return out


def curl_flag_errors(files: Iterable[Path], root: Path) -> list[str]:
    """Every curl command in `files` that does not keep HTTPS at TLS 1.2, and every wget command."""
    errors = []
    for p in files:
        text = _text(p) or ""
        for n, line in curl_lines(text):
            missing = [flag for flag in CURL_FLAGS if flag not in line]
            if missing:
                errors.append(f"{rel(p, root)}:{n}: curl without {', '.join(missing)}")
        for n, _ in curl_lines(text, WGET_COMMAND):
            errors.append(f"{rel(p, root)}:{n}: wget, which cannot be held to HTTPS on a redirect")
    return errors


# Every read of a download goes through its pin. In scripts/assemble_artifacts.py the downloads
# folder is `d`; a read of a path built from it is a hit unless it is inside the function that
# checks the pin first, or it reads the pin list itself.
READ_METHODS = frozenset({"read_bytes", "read_text", "open"})
READ_FUNCTIONS = frozenset({"open", "ZipFile"})


def _names(node: ast.AST, name: str, reader: str) -> bool:
    """Whether `node` uses `name` other than as an argument of a call to `reader` (bytes that
    call has already checked)."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == reader:
        return False
    if isinstance(node, ast.Name):
        return node.id == name
    return any(_names(child, name, reader) for child in ast.iter_child_nodes(node))


def _pin_list(node: ast.AST, folder: str) -> bool:
    return (
        isinstance(node, ast.BinOp)
        and isinstance(node.op, ast.Div)
        and isinstance(node.left, ast.Name)
        and node.left.id == folder
        and isinstance(node.right, ast.Constant)
        and node.right.value == "SHA256SUMS"
    )


def _read_target(call: ast.Call) -> ast.expr | None:
    f = call.func
    if isinstance(f, ast.Attribute) and f.attr in READ_METHODS:
        return f.value
    named = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""
    if named in READ_FUNCTIONS and call.args:
        return call.args[0]
    return None


def downloads_read_hits(
    text: str, where: str, folder: str = "d", reader: str = "pinned_bytes"
) -> list[str]:
    """Every `read_bytes`, `read_text`, `open` or `ZipFile` of a path built from `folder` outside
    the function `reader`, but the pin list `folder / "SHA256SUMS"`."""
    hits: list[str] = []

    def visit(node: ast.AST, inside: bool) -> None:
        for child in ast.iter_child_nodes(node):
            now = inside or (
                isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name == reader
            )
            if isinstance(child, ast.Call) and not now:
                target = _read_target(child)
                if (
                    target is not None
                    and _names(target, folder, reader)
                    and not _pin_list(target, folder)
                ):
                    hits.append(f"{where}:{child.lineno}: {ast.unparse(child)[:90]}")
            visit(child, now)

    visit(ast.parse(text), False)
    return hits


# ---------------------------------------------------------------------------------------------
# The Rust build: its pins, its toolchain, its panic switch, step 52's offline cargo and the gates
# the steps run.

CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
CRATE_URL = "https://static.crates.io/crates/{n}/{n}-{v}.crate"
RUST_DIST = "https://static.rust-lang.org/dist/"
RUST_HOST_NAMES = ("RUSTC_ARCHIVE", "CARGO_ARCHIVE", "RUST_STD_ARCHIVE")
LOCK_PACKAGE = re.compile(r"^\[\[package\]\]\n((?:[a-z]+ = .*\n?)+)", re.M)
LOCK_FIELD = re.compile(r'^([a-z]+) = "([^"]*)"$', re.M)


def lock_packages(text: str) -> list[dict[str, str]]:
    """Each `[[package]]` of a Cargo.lock as its string fields (name, version, source,
    checksum)."""
    return [dict(LOCK_FIELD.findall(block)) for block in LOCK_PACKAGE.findall(text)]


def _gets(download: str) -> dict[str, str]:
    """file name -> URL of every `get` line of the download script, read a line at a time so a
    line with no name does not take the next line's first word."""
    found = (GET.match(line) for line in download.splitlines())
    return {g[2] or g[1].rsplit("/", 1)[-1]: g[1] for g in found if g}


def crate_pin_errors(lock: str, pins: dict[str, str], download: str) -> list[str]:
    """Every crates.io package of recipes/rust/Cargo.lock has its pin `<name>-<version>.crate`,
    whose SHA-256 is the lock's checksum, fetched from crates.io's own address for it; and every
    crate pin is a package of the lock."""
    errors, wanted = [], set()
    gets = _gets(download)
    for p in lock_packages(lock):
        if p.get("source") != CRATES_IO:
            continue
        name, version = p["name"], p["version"]
        file = f"{name}-{version}.crate"
        wanted.add(file)
        if file not in pins:
            errors.append(f"{file}: a package of recipes/rust/Cargo.lock with no pin")
        elif pins[file] != p.get("checksum"):
            errors.append(f"{file}: its pin is not the lock's checksum")
        url = CRATE_URL.format(n=name, v=version)
        if gets.get(file) != url:
            errors.append(f"{file}: not fetched from {url}")
    for file in sorted(f for f in pins if f.endswith(".crate") and f not in wanted):
        errors.append(f"{file}: a crate pin recipes/rust/Cargo.lock does not name")
    return errors


def rust_toolchain_errors(conf: str, download: str, pins: Iterable[str]) -> list[str]:
    """Each host's three Rust archives, rust-src and the wasip1 rust-std are at RUST_VERSION,
    pinned, and fetched from Rust's dist server. The host table's rule holds that each host's names
    are fetched in its own branch."""
    m = re.search(r"^RUST_VERSION=(\S+)$", conf, re.M)
    if m is None:
        return ["line.conf: no RUST_VERSION"]
    version, pins, gets = m[1], set(pins), _gets(download)
    files = [
        (f"{key}_{name}", value)
        for key, name, value in CONF_HOST_LINE.findall(conf)
        if name in RUST_HOST_NAMES
    ]
    for name in ("RUST_SRC_ARCHIVE", "RUST_STD_WASIP1_ARCHIVE"):
        found = re.search(rf"^{name}=(\S+)$", conf, re.M)
        if found is None:
            return [f"line.conf: no {name}"]
        files.append((name, found[1]))
    errors = []
    for where, file in files:
        if f"-{version}-" not in file and not file.endswith(f"-{version}.tar.xz"):
            errors.append(f"{where}: {file} is not at RUST_VERSION {version}")
        if file not in pins:
            errors.append(f"{where}: {file} is not pinned")
        if not gets.get(file, "").startswith(RUST_DIST):
            errors.append(f"{where}: {file} is not fetched from {RUST_DIST}")
    return errors


PANIC_FLAG = re.compile(r"-C\s*panic\b")
PANIC_KEY = re.compile(r"^\s*panic\s*=", re.M)
STEP_52 = "scripts/steps/52_rust.sh"
STEP_52_PANIC = "-Cpanic=$RUST_PANIC"


def panic_switch_errors(conf: str, texts: dict[str, str]) -> list[str]:
    """RUST_PANIC is unwind or abort, and the only panic setting under recipes/rust/ and scripts/
    (`texts`: path -> text) is step 52's one `-Cpanic=$RUST_PANIC`."""
    m = re.search(r"^RUST_PANIC=(\S*)$", conf, re.M)
    errors = (
        []
        if m and m[1] in ("unwind", "abort")
        else ["line.conf: RUST_PANIC is not unwind or abort"]
    )
    for rel, text in sorted(texts.items()):
        code = text
        if rel.endswith((".sh", ".toml")) or "/" not in rel:
            code = "\n".join(
                line for line in text.splitlines() if not line.lstrip().startswith("#")
            )
        flags = PANIC_FLAG.findall(code)
        if rel == STEP_52:
            if flags != ["-Cpanic"] or code.count(STEP_52_PANIC) != 1:
                errors.append(f"{rel}: not exactly one {STEP_52_PANIC}")
        elif flags:
            errors.append(f"{rel}: sets -Cpanic; only step 52 passes RUST_PANIC")
        if rel.endswith(".toml") and PANIC_KEY.search(code):
            errors.append(f"{rel}: a panic key; only step 52 passes RUST_PANIC")
    return errors


# What step 52's code must hold, each with why.
STEP_52_WORDS = {
    "--frozen --offline": "its cargo build runs frozen and offline",
    'CH="$R/cargo-home"': "its cargo home is under build/",
    'CARGO_HOME="$CH"': "cargo runs with that cargo home",
    'cat > "$CH/config.toml"': "the source replacement is the cargo home's config.toml",
    'CARGO_ENCODED_RUSTFLAGS="$RUSTFLAGS_TARGET"': "its flags go by CARGO_ENCODED_RUSTFLAGS",
    'cd "$B"': "cargo runs from build/",
    '.cargo/config.toml"': "an ancestor's .cargo/config.toml stops the step",
    "unset RUSTFLAGS RUSTC_WRAPPER RUSTC_WORKSPACE_WRAPPER": "the host's Rust settings are unset",
    'RUSTC_WRAPPER="$R/rustc-wrapper"': "cargo compiles through the build's own wrapper",
    '"$HERE/scripts/rust_ids.py"': (
        "the wrapper names each crate by its own compile, not by cargo's hash, which mixes in the"
        " build host through every build script and proc macro"
    ),
    "CARGO_BUILD_": "every CARGO_BUILD_* is unset",
    "CARGO_PROFILE_": "every CARGO_PROFILE_* is unset",
    '"$OBJS" keep ': "the archive keeps only the crates' own objects",
    '"$OBJS" imports ': "its direct WASI imports are routed through the shim",
    '"$OBJS" inits ': "it defines exactly modules.txt's init functions",
    '"$OBJS" foreign ': "it defines none of the runtime's names",
}
# Each cargo command step 52 runs: `"$RUST/bin/cargo" <command>`.
CARGO_CALL = re.compile(r'/bin/cargo"\s+([a-z-]+)')
# What steps 60 and 80 must run, each failing the step.
GATE_WORDS = {
    "scripts/steps/60_link.sh": ('"$HERE/scripts/rust_objects.py" link-map', "check_imports "),
    "scripts/steps/80_snapshot.sh": ("check_imports ",),
    "scripts/steps/constructors.sh": ("-m harness.import_list",),
}


def rust_step_errors(texts: dict[str, str | None]) -> list[str]:
    """Step 52 builds offline with the host's Rust settings out and runs the archive's four gates;
    step 60 runs the link-map gate and both binaries' import gate. A gate's line must fail the
    step: it ends in `|| { … die …; }` or `|| … die`, or is a function whose failure exits."""
    errors = []
    s52 = texts.get(STEP_52)
    if s52 is None:
        return [f"{STEP_52} is missing"]
    code = "\n".join(line for line in s52.splitlines() if not line.lstrip().startswith("#"))
    for word, why in STEP_52_WORDS.items():
        if word not in code:
            errors.append(f"{STEP_52}: no {word!r}: {why}")
    for line in code.splitlines():
        call = CARGO_CALL.search(line)
        if call and "--frozen --offline" not in line[call.end() :]:
            errors.append(f"{STEP_52}: cargo {call[1]} does not run --frozen --offline")
    for word in ('"$OBJS" keep ', '"$OBJS" imports ', '"$OBJS" inits ', '"$OBJS" foreign '):
        at = code.find(word)
        if (
            at >= 0
            and "die " not in code[at : code.find("\n\n", at) if "\n\n" in code[at:] else None]
        ):
            errors.append(f"{STEP_52}: {word.strip()} does not fail the step")
    for rel, words in GATE_WORDS.items():
        text = texts.get(rel)
        if text is None:
            errors.append(f"{rel} is missing")
            continue
        body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        errors += [f"{rel}: does not run {w.strip()}" for w in words if w not in body]
    return errors


# The PyO3 crates, which share one version: the graph holds one PyO3, since each pyo3-ffi links
# CPython and cargo admits one package per linked library.
PYO3_FAMILY = ("pyo3", "pyo3-build-config", "pyo3-ffi", "pyo3-macros", "pyo3-macros-backend")
PYO3_VERSION = "0.30.1"
SEMVER = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


def _semver(version: str) -> tuple[int, int, int]:
    m = SEMVER.match(version)
    if m is None:
        raise ValueError(f"not a version: {version}")
    return int(m[1]), int(m[2]), int(m[3])


def _semver_line(version: str) -> tuple[int, ...]:
    """The versions cargo treats as compatible with this one share this tuple: the major part,
    or below 1.0 the minor part, or below 0.1 the patch."""
    major, minor, patch = _semver(version)
    return (major,) if major else (0, minor) if minor else (0, 0, patch)


# The crates recipes/rust/Cargo.lock holds above every Rust package's own lock, each at this
# version exactly, where the umbrella's own crates bring a version no package's lock names. It may
# be empty, and is: the two crates it once raised, portable-atomic and syn, are now named at those
# versions by python-calamine's own lock, so neither entry raised anything.
UMBRELLA_RAISED: dict[str, str] = {}

# The crates recipes/rust/Cargo.lock holds above a package's own lock to carry a published fix, each
# at this version exactly. url 2.5.9 ends an unbounded recursion in a blob: URL's origin, where each
# nested blob: prefix cost one stack frame; it also requires form_urlencoded 1.2.3. Each entry goes
# once the package's own lock names its version or higher.
ADVISORY_RAISED = {"url": "2.5.9", "form_urlencoded": "1.2.3"}


# The Rust packages whose own Cargo.lock the rule reads, each from its unpacked tree, each the name
# of its source tree.
RUST_PACKAGE_LOCKS = ("pydantic-core", "rpds-py", "python-calamine")


def package_version_errors(
    lock: str,
    package_locks: dict[str, str],
    umbrella: dict[str, str] = UMBRELLA_RAISED,
    advisory: dict[str, str] = ADVISORY_RAISED,
) -> list[str]:
    """Each crate a Rust package's own Cargo.lock names (`package_locks`: package -> its lock), and
    recipes/rust/Cargo.lock names too, is there on that semver line at exactly the highest version
    the packages' locks name on it: the umbrella builds each package against what it was released
    with, or against the higher version where two packages' locks name two compatible ones. A crate
    of the umbrella's raised table or the advisories' (`umbrella`, `advisory`: UMBRELLA_RAISED and
    ADVISORY_RAISED unless given) is at the version it names there, where that is higher still; no
    other crate sits above its packages' locks. The PyO3 family is PYO3_VERSION alone, whatever a
    package's lock names."""
    ours: dict[str, set[str]] = {}
    for p in lock_packages(lock):
        if p.get("source") == CRATES_IO:
            ours.setdefault(p["name"], set()).add(p["version"])
    errors = []
    for name in PYO3_FAMILY:
        if name in ours and ours[name] != {PYO3_VERSION}:
            have = ", ".join(sorted(ours[name], key=_semver))
            errors.append(
                f"{name}: recipes/rust/Cargo.lock holds {have}, not PyO3 {PYO3_VERSION} alone"
            )
    highest: dict[tuple[str, tuple[int, ...]], tuple[str, str]] = {}
    for package, text in package_locks.items():
        for p in lock_packages(text):
            name, version = p["name"], p["version"]
            if p.get("source") != CRATES_IO or name not in ours or name in PYO3_FAMILY:
                continue
            key = (name, _semver_line(version))
            if key not in highest or _semver(version) > _semver(highest[key][0]):
                highest[key] = (version, package)
    for (name, line), (version, package) in highest.items():
        want = version
        raised = umbrella.get(name) or advisory.get(name)
        if raised and _semver_line(raised) == line and _semver(raised) > _semver(version):
            want = raised
        same = sorted((v for v in ours[name] if _semver_line(v) == line), key=_semver)
        if same == [want]:
            continue
        have = ", ".join(same or sorted(ours[name], key=_semver))
        if want == version:
            errors.append(
                f"{name}: {package}'s Cargo.lock names {version}, recipes/rust/Cargo.lock {have}"
            )
        else:
            errors.append(
                f"{name}: recipes/rust/Cargo.lock holds {have}, not {want}, "
                f"which it names above {package}'s {version}"
            )
    return errors


def raised_table_errors(
    package_locks: dict[str, str],
    umbrella: dict[str, str] = UMBRELLA_RAISED,
    advisory: dict[str, str] = ADVISORY_RAISED,
) -> list[str]:
    """Each raised crate still has its reason: no crate is in both tables, some package's own lock
    names it on its semver line, and none names it at the raised version or higher, which would
    leave the entry raising nothing."""
    errors = [
        f"{name}: named in both UMBRELLA_RAISED and ADVISORY_RAISED"
        for name in sorted(umbrella.keys() & advisory.keys())
    ]
    highest: dict[tuple[str, tuple[int, ...]], tuple[str, str]] = {}
    for package, text in package_locks.items():
        for p in lock_packages(text):
            if p.get("source") != CRATES_IO:
                continue
            key = (p["name"], _semver_line(p["version"]))
            if key not in highest or _semver(p["version"]) > _semver(highest[key][0]):
                highest[key] = (p["version"], package)
    for table, entries in (("UMBRELLA_RAISED", umbrella), ("ADVISORY_RAISED", advisory)):
        for name, raised in entries.items():
            named = highest.get((name, _semver_line(raised)))
            if named is None:
                errors.append(
                    f"{name}: {table} raises it to {raised}, "
                    "but no package's Cargo.lock names it on that line"
                )
            elif _semver(named[0]) >= _semver(raised):
                errors.append(
                    f"{name}: {named[1]}'s Cargo.lock names {named[0]}, so {table}'s {raised} "
                    "raises nothing; remove the entry"
                )
    return sorted(errors)


# The MANIFEST packages the Rust library brings, each in both package tables, or step 90's
# snapshot rows and the licence notices have no package to name: Rust's standard library and PyO3,
# then pydantic-core and the three pure wheels pydantic needs beside it, then rpds-py and the
# three pure wheels of jsonschema that stand on it, then python-calamine.
RUST_PACKAGE_ROWS = (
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
    "python-calamine",
)


def rust_package_row_errors(
    assemble_packages: Iterable[str], harness_packages: Iterable[str]
) -> list[str]:
    """Each of RUST_PACKAGE_ROWS is a MANIFEST package in both tables."""
    a, h = set(assemble_packages), set(harness_packages)
    return [
        f"{name}: not in {where}'s PACKAGES"
        for where, have in (("scripts/assemble_artifacts.py", a), ("tests/harness/paths.py", h))
        for name in RUST_PACKAGE_ROWS
        if name not in have
    ]


REQUIRES_CORE = re.compile(r"^Requires-Dist:\s*pydantic[-_]core\s*([^;\n]*?)\s*(;.*)?$", re.M)


def pydantic_pair_errors(metadata: str, core_version: str) -> list[str]:
    """The pinned pydantic's METADATA requires exactly the pinned pydantic-core, with no marker:
    pydantic is released for one pydantic-core, so the two pins move together or not at all."""
    found = REQUIRES_CORE.findall(metadata)
    if not found:
        return ["pydantic's METADATA requires no pydantic-core"]
    return [
        f"pydantic's METADATA requires pydantic-core{spec}{marker}, not the pinned {core_version}"
        for spec, marker in found
        if spec.replace(" ", "") != f"=={core_version}" or marker
    ]


# Each Rust package's builtin module, as recipes/rust/modules.txt lists it: the module's dotted
# name, then its init function, which step 52's inits gate finds in the archive.
RUST_MODULE_LINES = (
    "pydantic_core._pydantic_core PyInit__pydantic_core",
    "rpds.rpds PyInit_rpds",
    "python_calamine._python_calamine PyInit__python_calamine",
    "_rust_probe PyInit__rust_probe",
)


def rust_module_errors(modules_txt: str) -> list[str]:
    """recipes/rust/modules.txt lists each of RUST_MODULE_LINES."""
    lines = {" ".join(line.split()) for line in modules_txt.splitlines()}
    return [
        f"recipes/rust/modules.txt: no line {want}"
        for want in RUST_MODULE_LINES
        if want not in lines
    ]


# The two carried patches the owner chose for python-calamine 0.10.0, both on 2026-12-04: its
# library is also an rlib, so the umbrella links it; and it asks calamine 0.39.0, which fixes the
# panics and unbounded allocations a crafted .xls, .xlsb or .ods file caused in 0.38.0, since no
# python-calamine release on PyPI asked for it yet. The second goes at the next pin.
CALAMINE_PATCHES = (
    "0001-the-library-is-also-an-rlib.patch",
    "0002-calamine-0-39-for-rustsec-2026-0628.patch",
)


# The carried patches the owner chose for each Rust package's tree, by the tree's top folder.
# rpds-py 2026.9.1's two, chosen on 2026-12-04: the rlib, and PyO3 0.30, since no rpds-py release
# on PyPI asked for it yet; the second goes at the next pin.
CHOSEN_PATCHES = {
    "rpds_py-2026.9.1": (
        "0001-the-library-is-also-an-rlib.patch",
        "0002-pyo3-0-30.patch",
    ),
    "python_calamine-0.10.0": CALAMINE_PATCHES,
}


def chosen_patch_errors(top: str, names: Iterable[str]) -> list[str]:
    """recipes/patches/<top>/ holds exactly the patches CHOSEN_PATCHES names for it."""
    chosen = CHOSEN_PATCHES[top]
    have = set(names)
    errors = [f"recipes/patches/{top}: no {n}" for n in chosen if n not in have]
    return errors + [
        f"recipes/patches/{top}: {n} is not one the owner chose" for n in sorted(have - set(chosen))
    ]


# The environment a pure wheel's requirement markers are read in: the guest's CPython on wasi.
GUEST_MARKERS = {
    "implementation_name": "cpython",
    "implementation_version": "3.15.2",
    "os_name": "posix",
    "platform_machine": "wasm32",
    "platform_python_implementation": "CPython",
    "platform_release": "",
    "platform_system": "",
    "platform_version": "",
    "python_full_version": "3.15.2",
    "python_version": "3.15",
    "sys_platform": "wasi",
    "extra": "",
}


def requirement_errors(wheel: str, metadata: str, pinned: dict[str, str]) -> list[str]:
    """Each Requires-Dist of a pinned pure wheel's METADATA that applies in the guest (no extra,
    its marker true for GUEST_MARKERS) names a distribution `pinned` holds (its name, normalised,
    to its version) at a version the requirement admits."""
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name

    errors = []
    for line in metadata.splitlines():
        if not line.startswith("Requires-Dist:"):
            continue
        req = Requirement(line.split(":", 1)[1].strip())
        if req.marker is not None and not req.marker.evaluate(GUEST_MARKERS):
            continue
        name = canonicalize_name(req.name)
        version = {canonicalize_name(k): v for k, v in pinned.items()}.get(name)
        wanted = f"{wheel}: requires {req.name}{req.specifier}"
        if version is None:
            errors.append(f"{wanted}, which the set does not pin")
        elif not req.specifier.contains(version, prereleases=True):
            errors.append(f"{wanted}, the set pins {version}")
    return errors


def calamine_patch_errors(names: Iterable[str]) -> list[str]:
    """recipes/patches/python_calamine-0.10.0/ holds exactly CALAMINE_PATCHES."""
    return chosen_patch_errors("python_calamine-0.10.0", names)
