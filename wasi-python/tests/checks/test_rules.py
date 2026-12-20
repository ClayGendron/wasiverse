"""rules: the mechanically checkable parts of the constitution."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tomllib
import types
from pathlib import Path

import pytest

from harness import history, needs, news, paths, scan, typecheck

pytestmark = pytest.mark.goal("rules")

CODE_DIRS = ("src", "tests", "fixtures", "docs")
SPECS = paths.CONTEXT / "specifications"
RESEARCH = paths.CONTEXT / "research"
LIMITATIONS = paths.PROJECT / "docs" / "reference" / "limitations.md"


def test_no_module_level_name_is_bound_twice() -> None:
    """A second binding silently replaces the first; in a check file it makes other checks run the
    wrong code (a rebase once lost two checks that way)."""
    files = scan.files_under(paths.PROJECT, "tests", "src", "release")
    hits = scan.duplicate_name_hits(files, paths.PROJECT)
    assert not hits, scan.report(hits)


def test_the_wheel_carries_every_component_licence() -> None:
    """Some linked components' licences ask for a notice in the distribution's documentation
    (FreeType's for one), so the wheel's .dist-info/licenses/LICENSE is the project's licence
    followed by every licence the artifact set carries: the release workflow rewrites LICENSE
    with release/licences.py before each wheel build and checks one wheel it built."""
    needs.need("release workflow")
    errors = scan.licence_step_errors(RELEASE_WORKFLOW.read_text(encoding="utf-8"))
    assert not errors, scan.report(errors)


def test_carried_patches_follow_the_rules() -> None:
    """Every carried patch has its pull request draft, its CHANGELOG
    line and a safe shape, and the README counts them."""
    from harness import pins

    # a release tag's archive (`-tag.tar.gz`) unpacks to its tag's folder, the name less `-tag`
    tops = {
        re.sub(r"(-tag)?\.tar\.\w+$", "", name)
        for name in paths.read_pin_list()
        if any(p.fullmatch(name) for p in pins.SOURCE_PATTERNS.values())
    }
    errors = scan.patch_errors(paths.REPO, tops)
    # The pull request drafts are this project's text, so no embedder's name either.
    names = scan.read_names(paths.EMBEDDERS)
    errors += scan.embedder_hits(paths.PROJECT, ["context/upstream/patches"], names)
    assert not errors, scan.report(errors)


def test_no_embedder_name_in_code() -> None:
    """The code and the public pages (the README, the security policy and the site) name no
    embedder."""
    hits = scan.embedder_hits(
        paths.PROJECT, (*CODE_DIRS, *scan.PUBLIC_FILES), scan.read_names(paths.EMBEDDERS)
    )
    assert not hits, scan.report(hits)


def test_no_artifact_or_large_file_is_tracked() -> None:
    needs.need("git")
    bad = []
    for f in paths.project_files("."):
        p = paths.PROJECT / f
        if f.endswith((".wasm", ".cwasm", ".zip")) or ".tar." in f:
            bad.append(f"{f}: an artifact or archive")
        elif p.is_file() and p.stat().st_size > 1 << 20:
            bad.append(f"{f}: {p.stat().st_size} bytes")
    assert not bad, scan.report(bad)


def test_every_prior_art_clone_has_its_licence_recorded() -> None:
    needs.need("prior-art clones")
    errors = scan.prior_art_errors(paths.PRIOR_ART)
    assert not errors, scan.report(errors)


def test_no_test_reads_a_clock() -> None:
    tests = paths.PROJECT / "tests"
    files = scan.files_under(tests, "checks", "unit", "jobs") + sorted(tests.glob("test_*.py"))
    hits = scan.clock_hits(files, paths.PROJECT)
    assert not hits, scan.report(hits)


def _ruff(*args: str) -> subprocess.CompletedProcess:
    ruff = Path(sys.executable).parent / "ruff"
    return subprocess.run(
        [str(ruff), *args, "src", "tests", "release"],
        cwd=paths.PROJECT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_ruff_check_is_clean() -> None:
    r = _ruff("check", "--quiet")
    assert r.returncode == 0, (r.stdout + r.stderr).strip().splitlines()[:3]


def test_ruff_format_is_clean() -> None:
    r = _ruff("format", "--check", "--quiet")
    assert r.returncode == 0, (r.stdout + r.stderr).strip().splitlines()[:3]


# The runner's package is type-checked whole under mypy's --strict (pinned exactly in the dev
# group): every function annotated, every generic given its parameters, no `Any` leaking from a
# declared return. It is read in two passes, each naming its platform so three systems give one
# verdict: the Linux pass reads every module but the Windows half, and the Windows pass reads
# that one module with win32's stubs, where its calls exist. A module still carrying errors is
# listed here with why, in words; an entry whose module is clean is a finding, so the list can
# only shrink, and an error anywhere else is one too.
UNTYPED: dict[str, str] = {}

MYPY_ERROR = re.compile(
    r"^(?:linux|win32): src[\\/]wasi_python[\\/]([^:]+):\d+: error: .*\[([a-z-]+)\]\s*$"
)


def test_src_type_checks_under_mypy_strict() -> None:
    """Both of the type checker's passes (`harness.typecheck.PASSES`): an exit of 2 (a crash or
    a configuration error) fails; an error in a module UNTYPED does not name fails; a module
    UNTYPED names with no error left fails."""
    found = typecheck.run(paths.PROJECT)
    errors = [m.group(1) for line in found if (m := MYPY_ERROR.match(line)) is not None]
    findings = [
        line for line in found if (m := MYPY_ERROR.match(line)) is None or m.group(1) not in UNTYPED
    ]
    for module in UNTYPED:
        if module not in errors:
            findings.append(f"UNTYPED names {module}, which has no error left: delete its entry")
    assert not findings, scan.report(findings)


def _src_python() -> list[Path]:
    return [p for p in scan.files_under(paths.PROJECT, "src") if p.suffix == ".py"]


def test_every_type_ignore_names_its_code_and_reason() -> None:
    """Each escape from the type checker under src/ reads `# type: ignore[<code>]  # <reason>`:
    the code says which error it silences, so no other error on the line hides behind it, and
    the reason on the same line tells the reader why the checker is wrong there."""
    findings = scan.type_ignore_shape_errors(_src_python(), paths.PROJECT)
    assert not findings, scan.report(findings)


def test_the_type_checkers_escapes_are_counted(metric) -> None:
    """Every `type: ignore` in a comment under src/, recorded as the metric `ignores`: the
    ratchet keeps the lowest count accepted, and a rise is growth that needs its reason."""
    metric("ignores", len(scan.type_ignores(_src_python(), paths.PROJECT)))


def test_build_scripts_call_python_only_through_uv_or_a_path() -> None:
    scripts = scan.every_file(paths.REPO / "scripts")
    hits = scan.bare_python_hits(scripts, paths.REPO)
    assert not hits, scan.report(hits)


# No module under src/ over 1,500 lines. A module over it that is not yet split has an entry
# equal to its count, which can only shrink (a stale entry is a finding too), and an entry is
# deleted the day its file is at or under the ceiling.
LINE_CEILING = 1500
ALLOWED: dict[str, int] = {}


def test_no_module_under_src_is_over_the_line_ceiling() -> None:
    """A module a person can hold in their head: every `.py` under src/ is at most 1,500
    physical lines (code, comments, docstrings and blanks alike, as `wc -l` counts a file that
    ends in a newline), but a file ALLOWED holds, at exactly today's count."""
    files = [p for p in scan.files_under(paths.PROJECT, "src") if p.suffix == ".py"]
    counts = {p: len(p.read_text(encoding="utf-8").splitlines()) for p in files}
    findings = []
    for p, count in sorted(counts.items()):
        allowed = ALLOWED.get(p.name)
        if allowed is not None and count != allowed:
            findings.append(
                f"{scan.rel(p, paths.PROJECT)}: {count:,} lines, ALLOWED says {allowed:,}"
            )
        elif allowed is None and count > LINE_CEILING:
            findings.append(f"{scan.rel(p, paths.PROJECT)}: {count:,} lines, over {LINE_CEILING:,}")
    for name in ALLOWED:
        if sum(1 for p in files if p.name == name) != 1:
            findings.append(f"ALLOWED names {name}, which is not one file under src/")
    assert not findings, scan.report(findings)


# The process's state has one owner, `src/wasi_python/_process.py`: a lock made anywhere else
# at module level is inherited across a fork, held by a thread the child does not have, and a
# cache or registry anywhere else is one more list the fork reset and the exit release must
# remember. The owner's own module is the one place such bindings live.
PROCESS_OWNER = "_process.py"


def _runner_modules_but_the_owner() -> list[Path]:
    package = paths.PROJECT / "src" / "wasi_python"
    return [p for p in sorted(package.glob("*.py")) if p.name != PROCESS_OWNER]


def test_no_lock_is_made_at_module_level_outside_the_process() -> None:
    """No `Lock()`, `RLock()` or `Condition()` is bound at module or class level in any module of
    the package but the owner's: every lock is an attribute of the one process object, which
    re-makes each of them for a fork by looking at itself."""
    hits = scan.module_lock_hits(_runner_modules_but_the_owner(), paths.PROJECT)
    assert not hits, scan.report(hits)


def test_no_mutable_is_bound_at_module_level_outside_the_process() -> None:
    """No dict, list or set, and no deque, WeakSet, queue, counter or thread-local, is bound at
    module or class level in any module of the package but the owner's, apart from `__all__`, an
    upper-case table that is only read, and a ctypes `_fields_` declaration."""
    hits = scan.module_mutable_hits(_runner_modules_but_the_owner(), paths.PROJECT)
    assert not hits, scan.report(hits)


def test_only_the_engine_seam_touches_wasmtimes_private_api() -> None:
    """One module, `src/wasi_python/_wasmtime_ffi.py`, and its unit file
    reach wasmtime-py's private API (its underscore modules, the store context, the raw function
    handle, the from-pointer constructors and the pointer method); every other `.py` under `src/`
    and `tests/`, comments and docstrings included, drives the engine through the seam."""
    exempt = (scan.ENGINE_SEAM, scan.ENGINE_SEAM_UNIT)
    hits = scan.private_engine_hits(paths.PROJECT, ["src", "tests"], exempt)
    assert not hits, scan.report(hits)


def test_the_private_api_debt_is_documented() -> None:
    """Every entry of the seam's `NEEDED` and
    `OPTIONAL` tuples is a row of the debt sheet's table, every row is an entry, and the seam's
    docstring names every entry; read statically, so the check needs no wasmtime-py."""
    sheet = paths.CONTEXT / "upstream" / "34-wasmtime-py-public-api-for-the-runner" / "facts.md"
    errors = scan.private_api_debt_errors(paths.PROJECT / scan.ENGINE_SEAM, sheet)
    assert not errors, scan.report(errors)


def test_version_states_the_platform_semantics(guest) -> None:
    """The guest's -V states the platform's facts, and the limitations page says the same, so
    a reader of the page and a reader of the binary are told one thing."""
    r = guest("plain", ["-V"], record=False)
    assert r.exit_code == 0, r.describe()
    line = r.text.strip()
    facts = ("32-bit", "no threads", "ctypes", "times slower than native")
    missing = [f for f in facts if f not in line]
    assert not missing, scan.report(missing, f"-V says {line!r}; it lacks")
    sentence = line.split(" ", 2)[-1]  # after "Python X.Y.Z"
    page = " ".join(LIMITATIONS.read_text(encoding="utf-8").split())
    where = scan.rel(LIMITATIONS, paths.REPO)
    assert sentence in page, f"{where} does not carry the version sentence {sentence!r}"


def test_landed_specifications_cite_an_existing_review() -> None:
    reviews = paths.CONTEXT / "reviews"
    errors = [e for s in sorted(SPECS.glob("*.md")) for e in scan.landed_review_errors(s, reviews)]
    assert not errors, scan.report(errors)


def test_a_release_has_its_structural_review() -> None:
    """AGENTS.md, "Structure is reviewed": a released version (`X.Y.Z`, no `aN`, `bN` or `rcN`)
    has its structural review of `src/` on file among the reviews, scoring the rubric's eight
    rows. A prerelease needs none from the judge: its string is what the tree carries all
    cycle."""
    version = _release_version_module()
    current = version.read_version(version.INIT.read_text())
    errors = scan.structural_review_errors(current, paths.CONTEXT / "reviews")
    assert not errors, scan.report(errors)


def test_a_releases_security_review_reads_its_notes() -> None:
    """A released version whose notes are written for the reader (above 0.1.1) has those notes
    read by someone who wrote none of them, as an embedder would, in a "Release notes" section of
    its review against the threat model; a release up to 0.1.2 may have had that read in a review
    file of its own, ending with its verdict. A prerelease needs none from the judge: its string
    is what the tree carries all cycle."""
    version = _release_version_module()
    current = version.read_version(version.INIT.read_text())
    errors = scan.release_notes_read_errors(current, paths.CONTEXT / "reviews")
    assert not errors, scan.report(errors)


def test_built_structural_specifications_cite_their_pre_build_review() -> None:
    """A specification whose Kind line carries **structural** was reviewed before it was built:
    once built or landed, it cites its own `-spec-` review, and the file exists."""
    reviews = paths.CONTEXT / "reviews"
    errors = [
        e
        for s in sorted(SPECS.glob("*.md"))
        for e in scan.structural_spec_review_errors(s, reviews)
    ]
    assert not errors, scan.report(errors)


def test_generated_pages_are_current() -> None:
    """The documentation's two generated pages, the Python API and the command line, each hold
    exactly one block, equal to what the live package renders, so neither page can fall behind
    the code it describes."""
    from harness import api, cli_doc

    _, api_block = api.render()
    pages = [
        (api.PAGE, api.readme_block, api_block, api.WRITE),
        (cli_doc.PAGE, cli_doc.page_block, cli_doc.live_block(), cli_doc.WRITE),
    ]
    errors = []
    for page, read_block, live, write in pages:
        where = scan.rel(page, paths.PROJECT)
        count, block = read_block(page.read_text(encoding="utf-8") if page.is_file() else "")
        if count != 1 or block is None:
            errors.append(f"{where}: {count} generated blocks, not one; run {write}")
        elif block.strip("\n") != live.strip("\n"):
            errors.append(f"{where}: differs from the live render; run {write}")
    assert not errors, scan.report(errors)


# The writing conventions are lint: the quick job's lint step runs them by their folder, they gate
# ci-status, and they are no goal check, so no area counts them and the ratchet never holds them.
# The rules that hold more than writing stay goal checks: the embedder names (a hard constraint),
# the release's structural review, the landed specifications' reviews and the structural
# specifications' reviews before their build.
LINT_FILE = paths.PROJECT / "tests" / "lint" / "test_writing_conventions.py"
LINT_RULES = (
    "test_specifications_have_their_header_and_sections",
    "test_specifications_have_no_open_question",
    "test_markdown_paragraphs_are_one_line_each",
    "test_executed_memos_label_their_claims",
    "test_readme_carries_the_codecov_badge",
    "test_code_outside_src_names_no_context_document",
    "test_no_string_names_a_context_document",
    "test_src_names_no_context_document",
)
KEPT_RULES = (
    "test_no_embedder_name_in_code",
    "test_a_release_has_its_structural_review",
    "test_landed_specifications_cite_an_existing_review",
    "test_built_structural_specifications_cite_their_pre_build_review",
)


def _functions(path: Path) -> set[str]:
    import ast

    if not path.is_file():
        return set()
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}


def test_the_writing_conventions_are_lint_not_goal_checks() -> None:
    """The eight writing rules live in tests/lint, which marks no goal check and which the fast
    tier does not collect; the four that hold more than writing stay here; and the quick job runs
    the folder as its lint step, with no `if:` or `continue-on-error` on it, on the rules step or
    on the job."""
    needs.need("release workflow")
    here, there = _functions(Path(__file__)), _functions(LINT_FILE)
    errors = [f"{n} is a goal check here, not lint" for n in LINT_RULES if n in here]
    errors += [
        f"{n} is not in {scan.rel(LINT_FILE, paths.REPO)}" for n in LINT_RULES if n not in there
    ]
    errors += [f"{n} is no longer a goal check" for n in KEPT_RULES if n not in here]
    lint = paths.PROJECT / "tests" / "lint"
    if any("mark.goal" in f.read_text(encoding="utf-8") for f in sorted(lint.glob("*.py"))):
        errors.append("a file under tests/lint marks a goal check")
    ini = tomllib.loads((paths.PROJECT / "pyproject.toml").read_text())["tool"]["pytest"]
    if "lint" not in ini["ini_options"].get("norecursedirs", []):
        errors.append("the fast tier collects tests/lint: norecursedirs does not name lint")
    errors += scan.lint_step_errors(RELEASE_WORKFLOW.read_text())
    assert not errors, scan.report(errors)


def test_known_gaps_are_well_formed() -> None:
    from harness import plugin

    gaps, errors = plugin.load_gaps(paths.KNOWN_GAPS)
    checks_dir = paths.PROJECT / "tests" / "checks"
    for gap in gaps.values():
        file, _, name = gap.check.partition("::")
        func = name.split("[", 1)[0]
        source = paths.PROJECT / file
        if not (source.is_file() and source.parent == checks_dir):
            errors.append(f"{gap.check}: not a file under tests/checks/")
        elif f"def {func}(" not in source.read_text():
            errors.append(f"{gap.check}: no such check")
        closer = gap.closes_with.split(" ", 1)[0]
        if not (paths.PROJECT / closer).is_file() or not (
            closer == "README.md" or closer.startswith(("context/", "docs/"))
        ):
            errors.append(
                f"{gap.check}: closer {gap.closes_with} is not a file under context/ or docs/"
            )
        if not gap.reason.strip():
            errors.append(f"{gap.check}: empty reason")
        if "finding(s), digest " not in gap.match:
            errors.append(f"{gap.check}: match does not name an exact finding set (a digest)")
    raw = tomllib.loads(paths.KNOWN_GAPS.read_text()) if paths.KNOWN_GAPS.is_file() else {}
    assert set(raw) <= {"gap"}, f"unknown tables in known_gaps.toml: {sorted(set(raw) - {'gap'})}"
    assert not errors, scan.report(errors)


def _committed_volumes() -> dict[str, bytes] | None:
    """Every history volume in HEAD's tree, with its committed bytes."""
    if not needs.VOCABULARY["git"].met():
        return None
    rel = paths.PROGRESS.relative_to(paths.REPO).as_posix()
    listed = paths.git("ls-tree", "--name-only", "HEAD", "--", f"{rel}/")
    if listed is None:
        return None
    out = {}
    for path in listed.split("\n"):
        name = path.rsplit("/", 1)[-1]
        if path and history.first_line_of(name) is not None:
            r = subprocess.run(
                ["git", "-C", str(paths.REPO), "show", f"HEAD:{path}"],
                capture_output=True,
                check=False,
            )
            if r.returncode == 0:
                out[name] = r.stdout
    return out


def test_progress_history_is_intact() -> None:
    """Every volume of the history: the chain, the names, the budget, the replay with
    every digest, volume 1's seal, and every committed volume only extended."""
    accepted = paths.ACCEPTED.read_text() if paths.ACCEPTED.is_file() else None
    found = history.found_in(paths.PROGRESS)
    errors = history.errors(found, accepted, _committed_volumes(), history.SEALED)
    assert not errors, scan.report(errors)


def test_the_newest_acceptance_sits_on_the_commit_it_judged() -> None:
    """The newest acceptance commit's first
    parent is the commit its history line judged, it carries only the two progress files, and it
    was made on a clean tree. Committed history only, so the lane is never red between accepting
    and committing."""
    needs.need("git", "git history")
    errors = scan.acceptance_errors(paths.PROJECT)
    assert not errors, scan.report(errors)


def test_the_clean_acceptance_key_is_in_the_judge() -> None:
    """Rule 1 requires `dirty: false` of an acceptance whose judge holds this file.
    Kept here, among the protected checks, so that deleting the file cannot quietly end the
    requirement."""
    assert (paths.PROJECT / scan.FIRST_CLEAN_JUDGE).is_file(), scan.FIRST_CLEAN_JUDGE


# The judge files whose change needs `--accept-judge`, written again here: a change to the list is
# a change to this tuple too, so it is a judge change a reader sees.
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


def test_the_release_ledger_holds_claim_blocks_in_their_shape() -> None:
    """Each file of the release ledger, and every block its history keeps under a version, is
    `[[claim]]` tables in the news files' claim shape, so a broken block is red on the pull
    request that adds it, not at the release pull request that reads it."""
    from harness import news

    errors = []
    for name, text in news.ledger_files(paths.PROJECT / news.LEDGER).items():
        try:
            news.ledger_file_claims(name, text)
        except news.NewsError as e:
            errors.append(str(e))
    history_file = paths.PROJECT / news.LEDGER_HISTORY
    text = history_file.read_text(encoding="utf-8") if history_file.is_file() else ""
    if not text:
        errors.append(f"{news.LEDGER_HISTORY} is missing or empty")
    for n, block in enumerate(news.FENCE.findall(text), 1):
        try:
            news.ledger_tables(f"{news.LEDGER_HISTORY} block {n}", block)
        except news.NewsError as e:
            errors.append(str(e))
    assert not errors, scan.report(errors)


def test_the_release_ledger_is_a_file_per_pull_request() -> None:
    """The release ledger is a folder of one file per pull request, each named after its news
    file, `NNN-<slug>.toml`, beside the folder's README: two open pull requests that each write
    a reason for the release write two files, so neither conflicts with the other's merge. The
    single file every pull request once appended to does not come back, and every table header
    is written `[[claim]]`."""
    from harness import news

    errors = []
    if (paths.PROJECT / news.OLD_LEDGER).exists():
        errors.append(
            f"{news.OLD_LEDGER} is back: a pull request writes its claim blocks in its own file, "
            f"{news.LEDGER}/NNN-<slug>.toml, named after its news file"
        )
    folder = paths.PROJECT / news.LEDGER
    if not (folder / "README.md").is_file():
        errors.append(f"{news.LEDGER}/README.md is missing: it keeps the folder and says its rule")
    for p in sorted(folder.iterdir()) if folder.is_dir() else ():
        if p.name != "README.md" and not news.LEDGER_NAME.fullmatch(p.name):
            errors.append(f"{news.LEDGER}/{p.name}: a ledger file is named NNN-<slug>.toml")
    # Every array-of-tables header is `[[claim]]` alone at the start of its line: TOML reads
    # `[[ claim ]]`, `[["claim"]]` and an indented header as the same table, which a reader of
    # the text would miss.
    for name, text in news.ledger_files(folder).items():
        try:
            tables = len(news.ledger_tables(name, text))
        except news.NewsError:
            continue  # the shape check names it
        errors += [f"{news.LEDGER}/{name}: {e}" for e in news.header_errors(text, tables)]
    assert not errors, scan.report(errors)


def test_the_verdict_bearing_files_are_judge_files() -> None:
    """The list `--accept-judge` reads names the known gaps, the upstream suites' allowances, their
    expected failures, their test-side stand-ins, CPython's plan, the shard plan, the public API's
    list and the release tier's claims, and nothing else; each entry matches a file the judge's
    hash holds, so a change to one is seen as a judge change and none of them is a name that
    matches nothing."""
    errors = []
    if paths.VERDICT_BEARING != VERDICT_BEARING:
        errors.append(f"paths.VERDICT_BEARING is {paths.VERDICT_BEARING}, not {VERDICT_BEARING}")
    files = paths.judge_files()
    for pattern in paths.VERDICT_BEARING:
        if not any(paths.is_verdict_bearing(f, (pattern,)) for f in files):
            errors.append(f"{pattern} matches no file the judge's hash holds")
    assert not errors, scan.report(errors)


def test_main_is_linear() -> None:
    """Main moves only by fast-forward."""
    needs.need("git", "git history")
    errors = scan.merge_commit_errors(paths.REPO)
    assert not errors, scan.report(errors)


def _release_version_module() -> types.ModuleType:
    """`release/version.py`, loaded by path: the one reader of the version string."""
    import importlib.util

    path = paths.PROJECT / "release" / "version.py"
    spec = importlib.util.spec_from_file_location("release_version", path)
    version = importlib.util.module_from_spec(spec)
    sys.modules["release_version"] = version  # dataclasses look their module up here
    spec.loader.exec_module(version)
    return version


def test_the_version_is_released_by_the_book() -> None:
    """One version in __init__.py, read dynamically, with its changelog section."""
    version = _release_version_module()
    errors = version.check_errors(
        version.INIT.read_text(), version.PYPROJECT.read_text(), version.CHANGELOG.read_text()
    )
    assert not errors, scan.report(errors)


def test_the_news_files_have_their_shape() -> None:
    """Every news file in the changes folder reads: its entries in the reader's shape under the
    six headings, its package rows, and one claim block in the claims' shape; the release
    assembles them and the acceptance from CI takes its reasons from them. Every link to the
    documentation site, in a news file or in a section of the changelog written for the reader,
    leads to a page under docs/, so a page a published note links keeps its path."""
    folder = paths.PROJECT / news.CHANGES
    docs = paths.PROJECT / "docs"
    errors = []
    for f in sorted(folder.glob("*.md")) if folder.is_dir() else []:
        if f.name == "README.md":
            continue
        try:
            n = news.load(f)
        except news.NewsError as e:
            errors.append(str(e))
            continue
        entries = [line for lines in n.changelog.values() for line in lines]
        errors += [f"{f.name}: {e}" for e in news.link_errors(entries, docs)]
    changelog = (paths.PROJECT / "CHANGELOG.md").read_text(encoding="utf-8")
    for s in news.reader_sections(changelog):
        entries = [line for line in s.body.splitlines() if line.startswith("- ")]
        where = f"CHANGELOG.md's section for {s.version}" if s.version else "CHANGELOG.md's header"
        errors += [f"{where}: {e}" for e in news.link_errors(entries, docs)]
    assert not errors, scan.report(errors)


def test_releases_attest_and_verify_their_assets() -> None:
    needs.need("release workflow")
    workflow = paths.REPO / ".github" / "workflows" / "wasi-python-release.yml"
    errors = scan.release_attestation_errors(workflow.read_text())
    assert not errors, scan.report(errors)


RELEASE_WORKFLOW = paths.REPO / ".github" / "workflows" / "wasi-python-release.yml"
# The local action every reader of the build's files runs.
ASSETS_ACTION = paths.REPO / scan.ASSETS_ACTION_FILE


def test_the_release_signs_and_publishes_what_build_made() -> None:
    """Every job that checks, signs or publishes reads the build's files through the one local
    action, which downloads them by an id it has guarded and checks them against the SHA-256 of
    SHA256SUMS the build job handed on, and acts on nothing else; the publish jobs name their
    environments, setup-uv runs with no cache, and each job holds only the permissions it uses;
    in a job that can write, the token reaches only steps that run gh and no repository code,
    and PyPI's upload runs the pinned uv through trusted publishing alone, with no container and
    no env."""
    needs.need("release workflow")
    errors = scan.release_binding_errors(RELEASE_WORKFLOW.read_text(), ASSETS_ACTION.read_text())
    assert not errors, scan.report(errors)


def test_a_pull_request_is_judged_again_when_its_base_or_description_changes() -> None:
    """An edit of a pull request starts its check again: a new base runs the selection again, so
    a pull request retargeted to main is judged in the release's shape, and a new title or
    description has its refusals read anew. The plan learns which from its step's variables."""
    needs.need("release workflow")
    text = RELEASE_WORKFLOW.read_text()
    assert scan.pull_request_types(text) == {
        "opened",
        "synchronize",
        "reopened",
        "labeled",
        "edited",
    }
    plan = scan.workflow_jobs(scan.without_comments(text))["plan"]
    fields = [scan.step_fields(s) for s in scan.workflow_steps(plan)]
    env = next((f.get("env", {}) for f in fields if f.get("name") == "The plan"), {})
    assert env.get("PLAN_ACTION") == "${{ github.event.action }}", env
    assert env.get("PLAN_OLD_BASE") == "${{ github.event.changes.base.ref.from }}", env


def test_every_action_is_pinned_by_commit() -> None:
    """Every `uses:` in every workflow and every local action is local or pinned by a full
    commit."""
    github = paths.REPO / ".github"
    errors = [
        f"{w.relative_to(github).as_posix()}: {e}"
        for w in sorted([*github.glob("workflows/*.y*ml"), *github.glob("actions/*/action.y*ml")])
        for e in scan.action_pin_errors(w.read_text())
    ]
    assert not errors, scan.report(errors)


def test_every_job_checks_out_the_head_commit() -> None:
    """A pull request's jobs check out its head, never the merge ref: the merge ref is a merge
    commit nobody will merge, which the history rules refuse; the head is judged as it is, and
    the tree the squash puts on dev is judged by the run after the merge."""
    needs.need("release workflow")
    errors = scan.checkout_ref_errors(RELEASE_WORKFLOW.read_text())
    assert not errors, scan.report(errors)


# (the needs' results, the plan's refusals, its publish output, whether ci-status is red)
CI_STATUS_CASES = {
    "every job succeeded or was skipped": (
        {"plan": "success", "quick": "success", "build": "skipped"},
        "[]",
        "false",
        0,
    ),
    "a failed job": ({"plan": "success", "quick": "failure"}, "[]", "false", 1),
    "a cancelled job": ({"plan": "success", "gather": "cancelled"}, "[]", "false", 1),
    "a refusal": (
        {"plan": "success"},
        '["a pull request may not write accepted state"]',
        "false",
        1,
    ),
    "no plan": ({"plan": "failure"}, "", "", 1),
    "a tag that published": ({"plan": "success", "publish": "success"}, "[]", "true", 0),
    "a tag whose publish was skipped": (
        {"plan": "success", "judged": "skipped", "publish": "skipped"},
        "[]",
        "true",
        1,
    ),
}


@pytest.mark.parametrize("case", CI_STATUS_CASES)
def test_ci_status_fails_on_a_job_that_did_not_pass_or_a_refusal(case, tmp_path) -> None:
    """ci-status's own step, run in bash with this environment's python3: green only when every
    job it needs succeeded or was skipped and the plan refused nothing, and, when the plan said
    the run publishes, publish ran: a tag that published nothing is never green."""
    needs.need("release workflow")
    import json

    script = scan.workflow_step_script(
        RELEASE_WORKFLOW.read_text(),
        "ci-status",
        "Every job succeeded or was skipped, and the plan refused nothing",
    )
    results, refusals, publish, want = CI_STATUS_CASES[case]
    (tmp_path / "status.sh").write_text(script)
    r = subprocess.run(
        ["bash", "-e", str(tmp_path / "status.sh")],
        env={
            "PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin",
            "NEEDS": json.dumps({job: {"result": v, "outputs": {}} for job, v in results.items()}),
            "REFUSALS": refusals,
            "PUBLISH": publish,
        },
        capture_output=True,
        text=True,
    )
    assert (r.returncode != 0) == bool(want), (r.returncode, r.stdout + r.stderr)


REVIEW_CASES = {
    "the review file holds": ("[]", 0),
    "a refusal": ('["context/reviews/x-pr-2026-10-30.md: its Reviewer: line is empty"]', 1),
    "no plan": ("", 1),
}


@pytest.mark.parametrize("case", REVIEW_CASES)
def test_the_review_job_fails_on_a_review_refusal_or_no_plan(case, tmp_path) -> None:
    """The review job's own step, run in bash: green only when the plan's review_refusals is the
    empty list, so a plan that failed leaves it red rather than skipped."""
    needs.need("release workflow")
    script = scan.workflow_step_script(
        RELEASE_WORKFLOW.read_text(), scan.REVIEW_JOB, "The plan refused no review file"
    )
    refusals, want = REVIEW_CASES[case]
    (tmp_path / "review.sh").write_text(script)
    r = subprocess.run(
        ["bash", "-e", str(tmp_path / "review.sh")],
        env={"PATH": "/usr/bin:/bin", "REVIEW_REFUSALS": refusals},
        capture_output=True,
        text=True,
    )
    assert (r.returncode != 0) == bool(want), (r.returncode, r.stdout + r.stderr)


def test_one_required_check_holds_every_job() -> None:
    """ci-status is the one required check: it always runs, needs every other job but the
    review, and passes only when each succeeded or was skipped by the plan and the plan refused
    nothing; every other job gates on the decision job's outputs with if:, never a paths: filter,
    so a skipped job reports success and the check is always reported; only a pull request's
    older run is cancelled. The review job is a check of its own on every pull request into dev:
    it needs the plan alone and fails while the plan refuses the review file."""
    needs.need("release workflow")
    errors = scan.ci_status_errors(RELEASE_WORKFLOW.read_text())
    assert not errors, scan.report(errors)


def test_the_accept_jobs_accept_a_green_merge_and_only_the_push_holds_the_key() -> None:
    """accept-record runs after a merge into dev only when every job it needs is green, with
    contents: read and no secret; accept-push alone is in the accept environment and holds the
    deploy key, runs no code of the repository, commits the two progress files alone and pushes
    only onto the commit judged; no other job or workflow names the key."""
    needs.need("release workflow")
    github = paths.REPO / ".github" / "workflows"
    others = {
        w.name: w.read_text()
        for w in sorted(github.glob("*.y*ml"))
        if w.name != "wasi-python-release.yml"
    }
    errors = scan.accept_job_errors(RELEASE_WORKFLOW.read_text(), others)
    assert not errors, scan.report(errors)


ACCEPT_RELEASE_WORKFLOW = paths.REPO / ".github" / "workflows" / "accept-release.yml"


def test_the_release_acceptance_is_pushed_from_devs_own_context() -> None:
    """The release pull request's run accepts its record in accept-record and pushes nothing;
    accept-release.yml, run by its completion on dev's own context, alone beside accept-push in
    the accept environment, runs no code of the repository and pushes that acceptance onto dev
    only while dev's tip is the head the run judged, and is red when it cannot."""
    needs.need("acceptance workflow", "release workflow")
    errors = scan.accept_release_errors(ACCEPT_RELEASE_WORKFLOW.read_text())
    ci_plan = _ci_plan_module()
    event = ci_plan.Event("pull_request", "refs/pull/9/merge", "main")
    d = ci_plan.decide(["src/x.py"], event)
    outputs = ci_plan.outputs(d, ci_plan.select(d, ci_plan.load_shards()), [])
    context = {"event_name": "pull_request", "ref": "refs/pull/9/merge", "base_ref": "main"}
    ran = scan.jobs_that_run(RELEASE_WORKFLOW.read_text(), outputs, context)
    if "accept-record" not in ran:
        errors.append("the release pull request's run does not accept its record")
    errors += [f"the release pull request's run runs {j}" for j in ("accept-push",) if j in ran]
    assert not errors, scan.report(errors)


def test_the_release_pull_request_checks_what_its_tag_will() -> None:
    """On a pull request into main the build job's version step holds now what the tag's run and
    the owner's push will: the version's section dated, its tag not yet made, and main's tip in
    the head's history, so the push to main is a fast-forward."""
    needs.need("release workflow")
    errors = scan.release_version_errors(RELEASE_WORKFLOW.read_text())
    assert not errors, scan.report(errors)


def test_the_weekly_run_opens_an_issue_when_red_and_never_accepts() -> None:
    """The weekly schedule and the dispatch input that selects its shape; the red-run issue job
    (held below) opens or updates an issue when a job of the run failed or was cancelled; the
    accept jobs run on a merge into dev alone."""
    needs.need("release workflow")
    errors = scan.weekly_errors(RELEASE_WORKFLOW.read_text())
    assert not errors, scan.report(errors)


# Every event the workflow runs on: (its name, ref, base, the files it changes, the dispatch's
# weekly input) and what the red-run issue job does when the run is red and when it is green.
NOTHING: tuple[set[str], set[str]] = (set(), set())
CODE = ["src/x.py"]
PR = "refs/pull/9/merge"
DEV = "refs/heads/dev"
RED_RUN_EVENTS = {
    "a pull request into dev": (("pull_request", PR, "dev"), CODE, NOTHING),
    "a pull request into main": (("pull_request", PR, "main"), CODE, NOTHING),
    "a merge into dev": (("push", DEV, ""), CODE, ({"open"}, {"close"})),
    "the acceptance's push": (("push", DEV, ""), ["context/progress/accepted.json"], NOTHING),
    "a pushed tag": (("push", "refs/tags/v0.1.3", ""), None, NOTHING),
    "the weekly run": (("schedule", DEV, ""), None, ({"open"}, set())),
    "the weekly run, dispatched": (("workflow_dispatch", DEV, "", True), None, ({"open"}, set())),
    "a dispatch": (("workflow_dispatch", DEV, ""), None, NOTHING),
}


def test_the_red_run_issue_opens_on_a_red_merge_or_weekly_run_and_on_nothing_else() -> None:
    """A run after a merge into dev, or the weekly run, that ends red opens one issue titled by
    its red legs, or comments on the one open of its kind; a green run after a merge closes the
    open one; no other run, red or green, touches an issue. The job holds issues: write, and no
    other job of the workflow does."""
    needs.need("release workflow")
    ci_plan = _ci_plan_module()
    text = RELEASE_WORKFLOW.read_text()
    errors = scan.red_run_issue_errors(text)
    for case, (event, changed, want) in RED_RUN_EVENTS.items():
        name, ref, base, *weekly = event
        e = ci_plan.Event(name, ref, base, weekly=bool(weekly))
        d = ci_plan.decide(changed, e)
        outputs = ci_plan.outputs(d, ci_plan.select(d, ci_plan.load_shards()), [])
        kind = "tag" if ref.startswith("refs/tags/") else "branch"
        context = {"event_name": name, "ref": ref, "ref_type": kind, "base_ref": base}
        for red, wanted in zip((True, False), want, strict=True):
            got = scan.red_run_issue_acts(text, outputs, context, red)
            if got != wanted:
                errors.append(f"{case}, {'red' if red else 'green'}: the issue job does {got}")
    # A run whose plan failed has no outputs and judged nothing: on a push to dev it is a red dev
    # (the plan cannot say whether the push was a merge or an acceptance), so it opens the issue;
    # on any other event it touches none.
    for case, (event, *_) in RED_RUN_EVENTS.items():
        name, ref, base, *_ = event
        context = {"event_name": name, "ref": ref, "ref_type": "branch", "base_ref": base}
        got = scan.red_run_issue_acts(text, {}, context, red=True, plan_failed=True)
        wanted = {"open"} if (name, ref) == ("push", DEV) else set()
        if got != wanted:
            errors.append(f"{case}, its plan failed: the issue job does {got}")
    assert not errors, scan.report(errors)


ACCEPT_PUSH_STEP = "Commit the acceptance alone, and push it while dev is the commit judged"
ACCEPT_RELEASE_STEP = (
    "Commit the release's acceptance alone, and push it while dev is the head judged"
)
ACCEPT_PUSH_CASES = {
    "dev is the commit judged": ("judged", (), 0, "pushed"),
    "dev moved on": ("moved", (), 0, "nothing is pushed"),
    "a third file changed": ("judged", ("src/x.py",), 1, "accepted.json and one history volume"),
    # The release's acceptance: no later merge carries a release-tier acceptance, so a dev that
    # moved on is red there.
    "the release: dev is the head judged": ("judged", (), 0, "pushed"),
    "the release: dev moved on": ("moved", (), 1, "nothing is pushed"),
    "the release: a third file changed": (
        "judged",
        ("src/x.py",),
        1,
        "accepted.json and one history volume",
    ),
}


def _git_in(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


@pytest.mark.parametrize("case", ACCEPT_PUSH_CASES)
def test_the_accept_push_step_pushes_only_the_acceptance_onto_the_judged_tip(
    case, tmp_path, monkeypatch
) -> None:
    """accept-push's own step, run in bash against a clone of a bare remote: it commits
    accepted.json and the new history volume alone, with the message accept-record wrote, and
    pushes it onto dev only while dev is the commit judged; when dev moved on it pushes nothing
    and succeeds; anything else changed refuses."""
    needs.need("acceptance workflow", "release workflow")
    needs.need("git")
    tip, extra, want, words = ACCEPT_PUSH_CASES[case]
    config = tmp_path / "gitconfig"
    config.write_text("[user]\n\tname = t\n\temail = t@t\n[commit]\n\tgpgsign = false\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    remote, work, clone = tmp_path / "remote.git", tmp_path / "work", tmp_path / "clone"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "dev", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "dev", str(work)], check=True)
    progress = work / "context" / "progress"
    progress.mkdir(parents=True)
    (progress / "accepted.json").write_text("{}\n")
    (progress / "history.jsonl").write_text('{"n": 1}\n')
    (work / "src").mkdir()
    (work / "src" / "x.py").write_text("x = 1\n")
    _git_in(work, "add", "-A")
    _git_in(work, "commit", "-q", "-m", "the merge")
    judged = _git_in(work, "rev-parse", "HEAD")
    _git_in(work, "remote", "add", "origin", str(remote))
    _git_in(work, "push", "-q", "origin", "HEAD:refs/heads/dev")
    if tip == "moved":
        _git_in(work, "commit", "-q", "--allow-empty", "-m", "a newer merge")
        _git_in(work, "push", "-q", "origin", "HEAD:refs/heads/dev")
    before = _git_in(work, "ls-remote", "origin", "refs/heads/dev").split()[0]
    subprocess.run(["git", "clone", "-q", str(remote), str(clone)], check=True)
    _git_in(clone, "checkout", "-q", "--detach", judged)
    acceptance = tmp_path / "acceptance"
    (acceptance / "context" / "progress").mkdir(parents=True)
    (acceptance / "build" / "progress").mkdir(parents=True)
    (acceptance / "context" / "progress" / "accepted.json").write_text('{"commit": 1}\n')
    (acceptance / "context" / "progress" / "history.jsonl").write_text('{"n": 1}\n')
    (acceptance / "context" / "progress" / "history-00002.jsonl").write_text('{"n": 2}\n')
    message = "Accepted: the merge (#1)\n\nno row needed a reason\n"
    (acceptance / "build" / "progress" / "acceptance-message.txt").write_text(message)
    for rel in extra:
        (clone / rel).write_text("changed\n")
    if case.startswith("the release"):
        script = scan.workflow_step_script(
            ACCEPT_RELEASE_WORKFLOW.read_text(), "accept-release", ACCEPT_RELEASE_STEP
        )
    else:
        script = scan.workflow_step_script(
            RELEASE_WORKFLOW.read_text(), "accept-push", ACCEPT_PUSH_STEP
        )
    (tmp_path / "push.sh").write_text(script)
    r = subprocess.run(
        ["bash", "-e", str(tmp_path / "push.sh")],
        cwd=clone,
        env={**os.environ, "GITHUB_SHA": judged, "JUDGED": judged, "ACCEPTANCE": str(acceptance)},
        capture_output=True,
        text=True,
    )
    assert r.returncode == want, r.stdout + r.stderr
    assert words in r.stdout + r.stderr
    after = _git_in(work, "ls-remote", "origin", "refs/heads/dev").split()[0]
    if not case.endswith("dev is the commit judged") and not case.endswith(
        "dev is the head judged"
    ):
        assert after == before
        return
    assert _git_in(clone, "rev-parse", f"{after}^") == judged
    changed = _git_in(clone, "show", "--name-only", "--format=", after).split()
    assert changed == ["context/progress/accepted.json", "context/progress/history-00002.jsonl"]
    assert _git_in(clone, "log", "-1", "--format=%B", after) + "\n" == message


def _fake_assets(folder: Path) -> str:
    """A release-assets folder as the build job writes it: a wheel, the set's .tar.xz, and their
    SHA256SUMS (`release/version.py`, `write_assets`). Returns the SHA-256 of SHA256SUMS."""
    import hashlib

    assets = folder / "release-assets"
    assets.mkdir()
    (assets / "wasi_python-0.1.0a6-py3-none-any.whl").write_bytes(b"wheel bytes")
    (assets / "wasi-python-0.1.0a6-wasm32-wasip1.tar.xz").write_bytes(b"tar bytes")
    sums = "".join(
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}\n"
        for p in sorted(assets.iterdir())
    )
    (assets / "SHA256SUMS").write_text(sums)
    return hashlib.sha256(sums.encode()).hexdigest()


def _resum(assets: Path) -> None:
    import hashlib

    names = sorted(p.name for p in assets.iterdir() if p.name != "SHA256SUMS")
    (assets / "SHA256SUMS").write_text(
        "".join(f"{hashlib.sha256((assets / n).read_bytes()).hexdigest()}  {n}\n" for n in names)
    )


CHECK_CASES = {
    "the build's own files": (lambda a, h: h, 0),
    "SUMS_SHA256 empty": (lambda a, h: "", 1),
    "SUMS_SHA256 another hash": (lambda a, h: "0" * 64, 1),
    "the wheel's bytes changed": (
        lambda a, h: (a / "wasi_python-0.1.0a6-py3-none-any.whl").write_bytes(b"evil") and h,
        1,
    ),
    "the wheel swapped, SHA256SUMS rewritten to match": (
        lambda a, h: (
            (a / "wasi_python-0.1.0a6-py3-none-any.whl").write_bytes(b"evil") and (_resum(a) or h)
        ),
        1,
    ),
    "the .tar.xz removed": (
        lambda a, h: (a / "wasi-python-0.1.0a6-wasm32-wasip1.tar.xz").unlink() or h,
        1,
    ),
    "an extra file": (lambda a, h: (a / "evil.whl").write_bytes(b"x") and h, 1),
    "a hidden file": (lambda a, h: (a / ".hidden").write_bytes(b"x") and h, 1),
    "a sub-folder": (lambda a, h: (a / "more").mkdir() or h, 1),
}


@pytest.mark.parametrize("case", CHECK_CASES)
def test_the_release_check_refuses_other_bytes(case, tmp_path) -> None:
    """The local action's own check step, run in bash: the build's own files pass, and every
    other set of bytes fails closed. Its absence fails every case."""
    script = scan.action_step_script(ASSETS_ACTION.read_text(), scan.CHECK_STEP)
    change, want = CHECK_CASES[case]
    good = _fake_assets(tmp_path)
    sums = change(tmp_path / "release-assets", good)
    (tmp_path / "check.sh").write_text(script)
    r = subprocess.run(
        ["bash", "-e", str(tmp_path / "check.sh")],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "SUMS_SHA256": sums},
        capture_output=True,
        text=True,
    )
    assert (r.returncode != 0) == bool(want), (r.returncode, (r.stdout + r.stderr)[-300:])


GUARD_CASES = {
    "empty": ("", 1),
    "12x": ("12x", 1),
    "1,2": ("1,2", 1),
    "a decimal": ("123456789", 0),
}


@pytest.mark.parametrize("case", GUARD_CASES)
def test_the_id_guard_refuses_a_missing_id(case, tmp_path) -> None:
    """The local action's own id guard, run in bash: an empty artifact-ids would download every
    artifact of the run, so only a non-empty decimal passes."""
    script = scan.action_step_script(ASSETS_ACTION.read_text(), scan.GUARD_STEP)
    value, want = GUARD_CASES[case]
    (tmp_path / "guard.sh").write_text(script)
    r = subprocess.run(
        ["bash", "-e", str(tmp_path / "guard.sh")],
        env={"PATH": "/usr/bin:/bin", "ASSETS_ID": value},
        capture_output=True,
        text=True,
    )
    assert (r.returncode != 0) == bool(want), (r.returncode, r.stdout + r.stderr)


def test_every_build_host_has_its_whole_table() -> None:
    """Each build host names its eight inputs in scripts/line.conf; each is pinned and fetched in
    that host's own branch of the download script; and the four files know the same hosts."""
    import importlib.util

    scripts = paths.REPO / "scripts"
    spec = importlib.util.spec_from_file_location("wasi_python_line_hosts", scripts / "line.py")
    line = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(line)
    errors = scan.host_table_errors(
        (scripts / "line.conf").read_text(),
        scan.SH_HOST_KEY.findall((scripts / "line.sh").read_text()),
        getattr(line, "HOSTS", {}).values(),
        (scripts / "00_download.sh").read_text(),
        paths.read_pin_list(),
    )
    assert not errors, scan.report(errors)


def test_the_builds_wasmtime_is_the_runners_line() -> None:
    """The wasmtime command line that makes the snapshot is on the runner's major version: the
    judge compares fuel within one major, so a snapshot made by another major's `wasmtime wizer`
    would be judged by an engine it was not made for. Each build host's `WASMTIME_DIR` in
    scripts/line.conf names a version whose major is the one the runner's pin admits."""
    pin = re.search(
        r'^PIN = "wasmtime>=(\d+),<(\d+)"$',
        (paths.PROJECT / "src" / "wasi_python" / "_wasmtime_pin.py").read_text(encoding="utf-8"),
        re.M,
    )
    assert pin and int(pin[2]) == int(pin[1]) + 1, "the runner's pin is not one wasmtime major"
    found = {
        host: value
        for host, name, value in scan.CONF_HOST_LINE.findall(
            (paths.REPO / "scripts" / "line.conf").read_text()
        )
        if name == "WASMTIME_DIR"
    }
    assert found, "scripts/line.conf names no WASMTIME_DIR"
    errors = []
    for host, folder in sorted(found.items()):
        version = re.fullmatch(r"wasmtime-v(\d+)\.\d+\.\d+-[a-z0-9_]+-[a-z]+", folder)
        if version is None:
            errors.append(f"{host}_WASMTIME_DIR={folder} names no wasmtime version")
        elif version[1] != pin[1]:
            errors.append(
                f"{host}_WASMTIME_DIR={folder}: major {version[1]}, the runner's is {pin[1]}"
            )
    assert not errors, scan.report(errors)


# The runner carries two guards for wasmtime advisories while the published floor of the
# `wasmtime` requirement admits a vulnerable wasmtime. Each advisory's vulnerable versions, as
# its record states them (`vulnerable_version_range` in the advisory's own JSON record): a list
# of spans, one per release line the advisory knows. A version outside every span is one the
# advisory does not call vulnerable. That is the advisory's own statement, span by span, not an
# "at or past" reading (wasmtime's releases are not one ordered line: v50.0.0-rc.1 came before
# v49.0.3), and the two sandbox checks of the hostile-guest file, which run the attacks against
# the installed engine, are the standing proof that the engine holds.
WASMTIME_GUARDS = {
    # fd_readdir's dirent padding
    "GHSA-96f6-r43r-8c24": "< 36.0.17, >= 37.0.0, < 48.0.4, >= 49.0.0, < 49.0.2",
    # path_rename's trailing slash
    "GHSA-m9f7-9w4p-gv38": "<= 36.0.17, >= 37.0.0, <= 48.0.5, >= 49.0.0, <= 49.0.2",
}
ADVISORIES = RESEARCH / "2026-10-18-wasmtime-49-advisories" / "advisories"

Version = tuple[int, int, int]


def _version(text: str) -> Version:
    parts = [int(p) for p in text.strip().split(".")]
    assert 1 <= len(parts) <= 3, text
    return (*parts, 0, 0)[:3]  # type: ignore[return-value]


def _after(version: Version) -> Version:
    """The next version after `version`: versions are integer triples, so the next is one patch
    on. A bound is written as half-open from here: `> v` and `<= v` both become `after(v)`."""
    return (version[0], version[1], version[2] + 1)


def _clauses(text: str) -> list[tuple[str, Version]] | None:
    """A comma list of `op version` clauses, or None for an operator outside >=, >, <, <=, ==."""
    out = []
    for clause in text.split(","):
        clause = clause.strip()
        op = next((o for o in (">=", "<=", "==", ">", "<") if clause.startswith(o)), None)
        if op is None:
            return None
        out.append((op, _version(clause[len(op) :])))
    return out


def _spans(vulnerable: str) -> list[tuple[Version, Version | None]]:
    """An advisory's vulnerable range as half-open spans [low, high): a lower bound followed by an
    upper bound is one span, a lone upper bound opens at 0.0.0, a lone lower bound has no top
    (None)."""
    clauses = _clauses(vulnerable)
    assert clauses is not None, vulnerable
    spans: list[tuple[Version, Version | None]] = []
    low: Version | None = None
    for op, version in clauses:
        if op in (">=", ">"):
            assert low is None, vulnerable  # two lower bounds in a row bound nothing
            low = version if op == ">=" else _after(version)
        elif op in ("<", "<="):
            high = version if op == "<" else _after(version)
            spans.append((low or (0, 0, 0), high))
            low = None
        else:  # ==
            assert low is None, vulnerable
            spans.append((version, _after(version)))
    if low is not None:
        spans.append((low, None))
    return spans


def _guard_may_go(requirement: str, vulnerable: str) -> bool:
    """A guard may go when no version the requirement admits lies in any of the advisory's
    vulnerable spans. wasmtime releases only `M.0.P` (READ, wasmtime's list of releases). An open
    top, a bound with a minor version, or an operator other than >=, <, <= and == keeps the
    guard: a requirement so written admits versions no reading of the spans should speak for."""
    clauses = _clauses(requirement)
    if clauses is None or any(op == ">" for op, _ in clauses):
        return False
    low: Version | None = None
    high: Version | None = None  # exclusive
    for op, version in clauses:
        if version[1] != 0:
            return False
        if op in (">=", "=="):
            low = version if low is None else max(low, version)
        if op in ("<", "<=", "=="):
            top = version if op == "<" else _after(version)
            high = top if high is None else min(high, top)
    if low is None or high is None:
        return False
    for span_low, span_high in _spans(vulnerable):
        if max(low, span_low) < (high if span_high is None else min(high, span_high)):
            return False  # some admitted version is vulnerable
    return True


def _wasmtime_requirement() -> str:
    project = tomllib.loads((paths.PROJECT / "pyproject.toml").read_text())["project"]
    found = [d for d in project["dependencies"] if re.match(r"wasmtime\s*[<>=!~]", d)]
    assert len(found) == 1, project["dependencies"]
    return found[0][len("wasmtime") :].strip()


def test_the_rename_and_readdir_guard_match_the_floor() -> None:
    """Each guard is in the runner while the published floor (the
    `wasmtime` requirement in pyproject.toml, not uv.lock) admits a wasmtime its advisory calls
    vulnerable, and is gone, with its checks, once it does not."""
    rename, padding = WASMTIME_GUARDS["GHSA-m9f7-9w4p-gv38"], WASMTIME_GUARDS["GHSA-96f6-r43r-8c24"]
    table = {
        ">=49,<50": False,  # 49.0.0 lies in both 49 spans
        ">=50,<51": True,  # the 50 line lies outside every span
        ">=49.0.3,<51": True,  # 49.0.3 and the 50 line lie outside every span
        ">=49.0.2,<50": None,  # 49.0.2 is outside the padding's spans, inside the rename's
        ">=49.0.3": False,  # an open top
    }
    for requirement, both in table.items():
        got = (_guard_may_go(requirement, padding), _guard_may_go(requirement, rename))
        want = (True, False) if both is None else (both, both)
        assert got == want, (requirement, got)
    import json

    for advisory, vulnerable in WASMTIME_GUARDS.items():
        record = json.loads((ADVISORIES / f"{advisory}.json").read_text())
        listed = {v["vulnerable_version_range"] for v in record["vulnerabilities"]}
        assert listed == {vulnerable}, (advisory, listed)
    requirement = _wasmtime_requirement()
    package = paths.PROJECT / "src" / "wasi_python"
    source = "\n".join((package / name).read_text() for name in FILESYSTEM_IMPORTS)
    this = Path(__file__).resolve()
    tests = [p for p in scan.files_under(paths.PROJECT, "tests") if p.suffix == ".py" and p != this]
    errors = []
    for advisory, vulnerable in WASMTIME_GUARDS.items():
        where = f"{advisory}: wasmtime{requirement} admits"
        if not _guard_may_go(requirement, vulnerable):
            if advisory not in source:
                errors.append(f"{where} a vulnerable wasmtime, and the filesystem names no guard")
        else:
            left = [str(p.relative_to(paths.PROJECT)) for p in tests if advisory in p.read_text()]
            if advisory in source or left:
                errors.append(f"{where} only patched ones; remove the guard and {left}")
    assert not errors, scan.report(errors)


def test_every_host_compiles_natively_with_the_fallback_kept() -> None:
    """Every build host compiles with its own pinned clang (its COMPILER_SDK_DIR is its own SDK),
    or, with the fallback's one-line switch thrown, with another host's SDK under the pinned qemu
    while carrying the five emulation names; exactly one key carries those names, each pinned and
    fetched in its branch beside another host's SDK, so the fallback is runnable; step 10 still
    lays out and probes the emulated compiler, and the launcher still clears the emulator's and
    the loader's environment and keeps each name's driver mode."""
    scripts = paths.REPO / "scripts"
    errors = scan.compiler_table_errors(
        (scripts / "line.conf").read_text(),
        (scripts / "00_download.sh").read_text(),
        paths.read_pin_list(),
        scan.code_text(scripts / "steps" / "10_tools.sh") or "",
        scan.code_text(scripts / "clang-emulated"),
    )
    assert not errors, scan.report(errors)


PREIMPORT_DEFINE = re.compile(r'^#define PREIMPORT "(.*)"\s*$', re.M)
PREIMPORT_OVERRIDE = re.compile(r"-DPREIMPORT|PREIMPORT=")
PREIMPORT_COPY = re.compile(r'^\s*PREIMPORT\s*=\s*"', re.M)


def test_the_pre_import_list_is_the_stdlib_bootstrap() -> None:
    """Decision 34: the snapshot pre-imports the stdlib's bootstrap and no
    package. The recipe's `#define` is the list's one source; no build step overrides it, and the
    MANIFEST writer keeps no copy of its own."""
    recipe = (paths.REPO / "recipes" / "reactor_main.c").read_text()
    found = PREIMPORT_DEFINE.findall(recipe)
    want = "import " + ", ".join(paths.PREIMPORT)
    assert found == [want], f"recipes/reactor_main.c defines PREIMPORT as {found}, not [{want!r}]"
    hits = []
    for rel in paths.tracked_files("scripts", "recipes", ".github"):
        p = paths.REPO / rel
        try:
            text = p.read_text()
        except (UnicodeDecodeError, OSError):
            continue
        hits += [f"{rel}: overrides PREIMPORT" for _ in PREIMPORT_OVERRIDE.finditer(text)]
    writer = (paths.REPO / "scripts" / "assemble_artifacts.py").read_text()
    if PREIMPORT_COPY.search(writer):
        hits.append("scripts/assemble_artifacts.py: carries its own PREIMPORT list")
    assert not hits, scan.report(hits)


def test_release_shards_cover_the_judge() -> None:
    """The release's shard plan holds every test file and every upstream group: one rest shard
    takes what no other names, every group is in one Linux shard, our own shards run on all three
    systems, and no system runs a group twice."""
    from harness import shards, upstream

    configs = upstream.load_all()
    groups = [g for c in configs.values() for g in c.groups]
    release = {g.name for c in configs.values() for g in c.groups.values() if g.tier == "release"}
    files = shards.test_files(paths.project_files("tests"))
    errors = shards.plan_errors(shards.load(), files, groups, release)
    assert not errors, scan.report(errors)


def test_every_package_names_its_own_suite() -> None:
    """Every component of the artifact (paths.PACKAGES, the source components, the linked
    runtimes) runs its own suite in the release, or says what reaches it, that it only builds
    another, or which specification will run it."""
    from harness import shards, upstream

    raw = tomllib.loads(shards.PACKAGES_FILE.read_text())
    suites = {p: len(c.groups) for p, c in upstream.load_all().items()}
    errors = shards.package_errors(raw, shards.components(), suites)
    assert not errors, scan.report(errors)


def test_release_judges_in_shards() -> None:
    """The release runs the shards the plan selects in their system's judge job, each leg
    uploading its record under its own name, names no shard by hand, and publishes nothing until
    the judged job has held the bytes to the release pull request's acceptance; the gather holds
    no assets and reads every record."""
    needs.need("release workflow")
    from harness import shards

    errors = scan.release_shard_errors(RELEASE_WORKFLOW.read_text(), shards.load())
    assert not errors, scan.report(errors)


def test_the_runners_coverage_rides_a_judge_leg() -> None:
    """No job runs the fast tier a third time for the badge: the Linux legs the plan names, every
    own shard of the plan on Linux, run their shards under coverage.py and send the reports to
    Codecov, which merges them into the README's badge, and Codecov's token reaches those upload
    steps alone. own-rest alone holds the rules and the harness's self-tests, which barely run the
    runner, so the badge would stop measuring it."""
    needs.need("release workflow")
    from harness import shards

    errors = scan.coverage_errors(RELEASE_WORKFLOW.read_text())
    plan = shards.load()
    linux_own = [n for n in shards.on(plan, "linux") if not plan[n].groups]
    named = list(_ci_plan_module().COVERAGE_SHARDS)
    if named != linux_own:
        errors.append(
            f"the plan measures coverage on {named}, not every Linux own shard {linux_own}"
        )
    assert not errors, scan.report(errors)


def _ci_plan_module() -> types.ModuleType:
    """`release/ci_plan.py`, loaded by path: the decision job's script."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "release_ci_plan_rules", paths.PROJECT / "release" / "ci_plan.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look their module up here
    spec.loader.exec_module(mod)
    return mod


# Every event of the release shape that judges: each judges the whole plan, both tiers, and
# rebuilds. A pushed tag rebuilds and judges nothing (the rows below).
RELEASE_SHAPES = {
    "a pull request into main": ("pull_request", "refs/pull/9/merge", "main"),
    "a dispatch on main": ("workflow_dispatch", "refs/heads/main", ""),
    "the weekly run": ("schedule", "refs/heads/dev", ""),
}


@pytest.mark.parametrize("shape", RELEASE_SHAPES)
def test_the_judge_matrices_are_the_shard_plan_on_every_release(shape) -> None:
    """The workflow writes no shard (test_release_judges_in_shards); each judge job's legs are
    the decision job's output for its system, generated from tests/release_shards.toml. On every
    run of the release shape that output is the plan's own list for the system, in its order,
    the release tier's included, with the build shard, both rebuilds and same-bytes."""
    from harness import shards

    ci_plan = _ci_plan_module()
    name, ref, base = RELEASE_SHAPES[shape]
    d = ci_plan.decide(None if name != "pull_request" else [], ci_plan.Event(name, ref, base))
    sel = ci_plan.select(d, ci_plan.load_shards())
    plan = shards.load()
    errors = [
        f"{system}: the plan's {shards.on(plan, system)}, the decision job's {sel[system]}"
        for system in (*shards.OWN_SYSTEMS, "release")
        if sel[system] != shards.on(plan, system)
    ]
    if not (d.rebuild and sel["build"] and d.tier == "release"):
        errors.append(f"{shape}: rebuild {d.rebuild}, build {sel['build']}, tier {d.tier}")
    assert not errors, scan.report(errors)


# The jobs a pushed tag's run starts, every one taken to succeed: the compile and both rebuilds,
# the vote, the wheel installed fresh on three systems, the proof that these are the accepted
# bytes on the judged tree, the signature and the release. PyPI waits on the owner's switch.
TAG_RUN = {
    "plan",
    "quick",
    "inputs",
    "build",
    "rebuild-linux-x86-64",
    "rebuild-macos-arm64",
    "same-bytes",
    "verify",
    "judged",
    "attest",
    "publish",
    "pypi-rehearsal",
    "ci-status",
}


def test_a_tag_publishes_what_the_release_pull_request_judged() -> None:
    """A pushed tag compiles the set from its pins and requires the same bytes from three hosts;
    the judged job, after the build and same-bytes and on a tag alone, holds those bytes and the
    tagged tree to the release pull request's acceptance (the build job holds the tree first,
    before its compile), and attest and publish need it. No judge leg, build shard or gather runs
    on it: the release pull request judged that tree. On every other event judged does not run."""
    needs.need("release workflow")
    errors = scan.tag_run_errors(RELEASE_WORKFLOW.read_text())
    ci_plan = _ci_plan_module()
    text = RELEASE_WORKFLOW.read_text()
    events = {
        "a pushed tag": (("push", "refs/tags/v0.1.3", ""), "tag"),
        "a pull request into main": (("pull_request", "refs/pull/9/merge", "main"), "branch"),
        "the weekly run": (("schedule", "refs/heads/dev", ""), "branch"),
        "a dispatch on a tag": (("workflow_dispatch", "refs/tags/v0.1.3", ""), "tag"),
    }
    for what, ((name, ref, base), ref_type) in events.items():
        d = ci_plan.decide(
            None if name != "pull_request" else ["src/x.py"], ci_plan.Event(name, ref, base)
        )
        outputs = ci_plan.outputs(d, ci_plan.select(d, ci_plan.load_shards()), [])
        context = {"event_name": name, "ref": ref, "ref_type": ref_type, "base_ref": base}
        ran = scan.jobs_that_run(text, outputs, context)
        if what == "a pushed tag" and ran != TAG_RUN:
            errors.append(f"a pushed tag runs {sorted(ran ^ TAG_RUN)} beside or instead of these")
        if what != "a pushed tag" and ran & {"judged", "attest", "publish"}:
            errors.append(f"{what} runs {sorted(ran & {'judged', 'attest', 'publish'})}")
    assert not errors, scan.report(errors)


# PyPI's file limit for a project it has not raised, 100 MiB (https://pypi.org/help/#file-size-limit).
PYPI_DEFAULT_LIMIT = 104_857_600
WHEEL = "wasi_python-0.1.3-py3-none-any.whl"
# (the pypi job's condition, the granted limit's variable, the wheels' sizes, 1 when it refuses)
PYPI_LIMIT_CASES = {
    "no upload, a wheel past the default": ("false", "", [PYPI_DEFAULT_LIMIT + 1], 0),
    "the default, a wheel at it": ("true", "", [PYPI_DEFAULT_LIMIT], 0),
    "the default, a wheel one byte past": ("true", "", [PYPI_DEFAULT_LIMIT + 1], 1),
    "256 MiB granted, a wheel past the default": ("true", "268435456", [PYPI_DEFAULT_LIMIT + 1], 0),
    "256 MiB granted, a wheel one byte past": ("true", "268435456", [268_435_457], 1),
    "a grant that is not a number": ("true", "256MiB", [1000], 1),
    "a grant of zero": ("true", "0", [1000], 1),
    "a grant with a leading zero": ("true", "0268435456", [1000], 1),
    "a grant too long to compare": ("true", "9" * 30, [1000], 1),
    "a grant that is negative": ("true", "-1", [1000], 1),
    "no wheel": ("true", "", [], 1),
    "two wheels": ("true", "", [1000, 1000], 1),
}


@pytest.mark.parametrize("case", PYPI_LIMIT_CASES)
def test_a_tag_refuses_a_wheel_past_pypis_grant(case, tmp_path) -> None:
    """The judged job's limit step, run in bash on a sparse wheel of each size: when the tag
    uploads to PyPI, a wheel past the limit PyPI has granted (100 MiB while the repository
    variable is unset) stops the run before anything is signed or published, and so does a grant
    that is not a plain whole number or a build that did not make one wheel; when it does not
    upload, any size passes, since the GitHub release takes it."""
    needs.need("release workflow")
    script = scan.workflow_step_script(
        RELEASE_WORKFLOW.read_text(), scan.TAG_PROOF_JOB, scan.PYPI_LIMIT_STEP
    )
    to_pypi, granted, sizes, want = PYPI_LIMIT_CASES[case]
    assets = tmp_path / "release-assets"
    assets.mkdir()
    for i, size in enumerate(sizes):
        with (assets / (WHEEL if i == 0 else f"other-{WHEEL}")).open("wb") as f:
            f.truncate(size)
    (tmp_path / "limit.sh").write_text(script)
    r = subprocess.run(
        ["bash", "-e", str(tmp_path / "limit.sh")],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "TO_PYPI": to_pypi, "PYPI_FILE_LIMIT_GRANTED": granted},
        capture_output=True,
        text=True,
    )
    assert (r.returncode != 0) == bool(want), (r.returncode, r.stdout + r.stderr)


# The wasi-libc emulation layer reads alone: five modules, which ask their host nine questions
# through a protocol `mounts.py` declares (`_CallContext`) and import nothing of the runner but
# the engine seam, which the table's forward uses for the fuel-neutral call. Among themselves
# they form a chain with `mounts.py`, the vocabulary, at the bottom: the bytes that cross the
# WASI boundary, then the descriptor and path calls, then the table that dispatches to them.
# The two handler modules name the table for a type checker only. The runner imports from the
# group, never the other way, so the dependency graph stays acyclic and the unit checks drive
# the table with a fake context instead of patching another module's names.
ENGINE_SEAM_MODULE = scan.ENGINE_SEAM.rsplit("/", 1)[-1].removesuffix(".py")
FILESYSTEM_IMPORTS = {  # module: (at runtime, under TYPE_CHECKING only)
    "mounts.py": ((), ()),
    "_fs_memory.py": (("mounts",), ()),
    "_fs_descriptors.py": (("mounts", "_fs_memory"), ("_fs_table",)),
    "_fs_paths.py": (("mounts", "_fs_memory"), ("_fs_table",)),
    "_fs_table.py": (
        ("mounts", "_fs_memory", "_fs_descriptors", "_fs_paths", ENGINE_SEAM_MODULE),
        (),
    ),
}


def test_the_filesystem_imports_only_itself_and_the_engine_seam() -> None:
    """Each module of the filesystem imports, at module level, inside a function or under
    `TYPE_CHECKING`, only what its row of FILESYSTEM_IMPORTS names: at runtime the first column,
    for a type checker the first or the second; and every module the table names is one file
    under the package. What the group needs of the runner it asks of the `_CallContext` it is
    given."""
    package = paths.PROJECT / "src" / "wasi_python"
    hits = []
    for name, (runtime, typing_only) in FILESYSTEM_IMPORTS.items():
        path = package / name
        if not path.is_file():
            hits.append(f"FILESYSTEM_IMPORTS names {name}, which is not one file under the package")
            continue
        for line, module, typing in scan.sibling_imports(path):
            if module in runtime or (typing and module in typing_only):
                continue
            hits.append(f"{name}:{line}: imports {module}{' for a type checker' if typing else ''}")
    named = {m for runtime, typing in FILESYSTEM_IMPORTS.values() for m in runtime + typing}
    for module in sorted(named - {ENGINE_SEAM_MODULE}):
        if f"{module}.py" not in FILESYSTEM_IMPORTS:
            hits.append(f"FILESYSTEM_IMPORTS lets the group import {module}, which is not in it")
    assert not hits, scan.report(hits)


# The platform is chosen once. `src/wasi_python/_platform.py` holds the one interface and the
# choice, bound to `PLATFORM` at import by `_select`, the one function in the package that reads
# `sys.platform` or `os.name`; `_platform_posix.py` holds the POSIX, Linux and macOS hosts,
# `_platform_windows.py` Windows, and `_platform_common.py` what both families run, below both.
# Every caller reads `_platform.PLATFORM` through its module at the call, so a check that binds
# another platform for its duration is seen by every caller. A reader who asks what Windows does
# differently opens `_platform_windows.py`, and `_platform.py`'s docstring lists every difference.
# Only `_platform.py` imports the Windows module or names the Windows class (by import, as an
# attribute such as `_platform._Windows`, or bare): a caller that made a Windows platform itself
# would choose a platform outside `_select`.
PLATFORM_MODULE = "_platform.py"
PLATFORM_CHOOSER = "_select"
PLATFORM_WINDOWS = "_platform_windows"
WINDOWS_CLASS = "_Windows"
WINDOWS_HOMES = (PLATFORM_MODULE, f"{PLATFORM_WINDOWS}.py")  # where the class may be named
PLATFORM_READ = re.compile(r"\bos\.name\b|\bsys\.platform\b")


def _imports_windows(node: object) -> bool:
    """Whether an import statement names the Windows platform module, in any of its forms."""
    import ast

    if isinstance(node, ast.Import):
        return any(a.name.split(".")[-1] == PLATFORM_WINDOWS for a in node.names)
    if isinstance(node, ast.ImportFrom):
        if node.module and node.module.split(".")[-1] == PLATFORM_WINDOWS:
            return True
        return any(a.name == PLATFORM_WINDOWS for a in node.names)
    return False


def _names_windows_class(node: object) -> bool:
    """Whether a node names the Windows class: imported, read as an attribute, or bare."""
    import ast

    if isinstance(node, ast.ImportFrom):
        return any(a.name == WINDOWS_CLASS for a in node.names)
    if isinstance(node, ast.Attribute):
        return node.attr == WINDOWS_CLASS
    return isinstance(node, ast.Name) and node.id == WINDOWS_CLASS


def _platform_hits(package: Path) -> list[str]:
    import ast

    hits = []
    for path in sorted(package.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        chooser: tuple[int, int] | None = None
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.ImportFrom)
                and node.module
                and node.module.endswith(PLATFORM_MODULE.removesuffix(".py"))
            ):
                for alias in node.names:
                    if alias.name == "PLATFORM":
                        hits.append(f"{path.name}:{node.lineno}: binds PLATFORM by import")
            if path.name != PLATFORM_MODULE and _imports_windows(node):
                hits.append(
                    f"{path.name}:{node.lineno}: imports the Windows platform outside "
                    f"{PLATFORM_MODULE}"
                )
            if path.name not in WINDOWS_HOMES and _names_windows_class(node):
                hits.append(
                    f"{path.name}:{node.lineno}: names the Windows class outside {PLATFORM_MODULE}"
                )
            if (
                path.name == PLATFORM_MODULE
                and isinstance(node, ast.FunctionDef)
                and node.name == PLATFORM_CHOOSER
            ):
                chooser = (node.lineno, node.end_lineno or node.lineno)
        for n, line in enumerate(text.splitlines(), 1):
            if PLATFORM_READ.search(line) and not (
                chooser is not None and chooser[0] <= n <= chooser[1]
            ):
                hits.append(f"{path.name}:{n}: reads the platform outside {PLATFORM_CHOOSER}")
    return hits


# The platform's door. `_platform.py` holds the interface and the choice; the POSIX hosts live
# in `_platform_posix.py`, Windows in `_platform_windows.py`, and what both families run in
# `_platform_common.py`, below both. Every other module reaches them through `_platform`, which
# has a delegate for what a caller needs of the shared half, so the platform module stays the one
# place a reader looks. Only the platform modules import the others: `_platform_common` by
# `_platform.py` and the two host modules, each host module by `_platform.py` alone, so neither
# host module imports the other.
PLATFORM_HALVES = {
    "_platform_common": ("_platform.py", "_platform_posix.py", "_platform_windows.py"),
    "_platform_posix": (PLATFORM_MODULE,),
    PLATFORM_WINDOWS: (PLATFORM_MODULE,),
}


def test_only_the_platform_modules_import_its_halves() -> None:
    """No module under `src/wasi_python/` imports `_platform_common`, `_platform_posix` or
    `_platform_windows`, at module level, inside a function or under `TYPE_CHECKING`, but the
    platform modules PLATFORM_HALVES names; every other caller goes through `_platform`."""
    package = paths.PROJECT / "src" / "wasi_python"
    hits = []
    for path in sorted(package.glob("*.py")):
        for line, module, _ in scan.sibling_imports(path):
            allowed = PLATFORM_HALVES.get(module)
            if allowed is not None and path.name not in allowed:
                hits.append(f"{path.name}:{line}: imports {module} past the platform module")
    assert not hits, scan.report(hits)


def test_the_platform_is_chosen_once() -> None:
    """No `os.name` or `sys.platform` anywhere under `src/wasi_python/` but inside
    `_platform._select`, no import that binds `PLATFORM` to a local name, and no import of the
    Windows platform module, nor any naming of the Windows class, but `_platform.py`'s."""
    hits = _platform_hits(paths.PROJECT / "src" / "wasi_python")
    assert not hits, scan.report(hits)


# Seams are injected, not patched: a check or a unit test sets a seam through a field of the
# process object, never by replacing a private name of a runner module by `setattr` or by
# assignment, in its code or in a child program it runs. These are the private names the judge
# still patches by name, each with what closes it. An entry leaves when its seam is fixed; none
# is ever added; an entry no test patches any more is red.
SEAM_ALLOWED = (
    # _home: the guest thread's home. The flag its watch reads, the stack it asks for, the join
    # it runs and the box it keeps become fields or constructor parameters of the home.
    "_ctrl_c_watched",
    "_stack",
    "_join_guest",
    "_Box",
    # _call: the typed call. Its clock and its stop error come from the process object's clock
    # and the call's own state; the drive is the lifecycle table's.
    "_epoch_now",
    "_stop_error",
    "_drive",
    # _sessions: the session's turn. Both are rows of its lifecycle table.
    "_drive_turn",
    "_abandon_turn",
    # _engines and _artifacts: the compile miss, the artifact check's cache and the two artifact
    # folders become observers or fields of the process object, or parameters of artifacts().
    "_module_miss",
    "_found_and_checked",
    "_ARTIFACT_DIR",
    "_CHECKOUT_ARTIFACT_DIR",
    # _private_dirs: the sweep's budget and its drop hook become parameters of the remover.
    "_REMOVE_BUDGET",
    "_drop",
    # _places and runner: the walk, the preopen check and the defaults, patched by one check
    # each; constructor parameters of the places and the call.
    "_walk_grants",
    "_check_preopens",
    "_current_defaults",
)


def test_the_judge_patches_the_runner_only_through_the_process_object() -> None:
    """No `<fixture>.setattr(<runner module>, "_name", …)` and no `<runner module>._name = …`
    in any `.py` under `tests/`, in code or in a program string, but for SEAM_ALLOWED, which
    only shrinks; the tool protocol's three modules, `cli` and the package itself are outside
    the rule, as is a class attribute or an attribute of a call's result
    (`process().observers`)."""
    files = [p for p in scan.files_under(paths.PROJECT, "tests") if p.suffix == ".py"]
    hits = scan.seam_hits(files, paths.PROJECT, SEAM_ALLOWED)
    assert not hits, scan.report(hits)


# A function a person can read whole: none over 80 lines, def to last line. These are the
# functions over it, each at the length scan.long_function_hits measures, and the length is the
# test: a listed function at any other length is red. A change that shortens one lowers its
# length here; a change that must lengthen one raises it here and gives the reason in its news
# file's claim block. An entry leaves when its function is at or under 80 lines; none is ever
# added.
LONG_FUNCTIONS_FIX = (
    "functions past the ceiling or their listed length (shorten the function, or list the "
    "length it has: lower when it shrank, higher only with its reason in the news file's claim)"
)
LONG_FUNCTIONS = {
    # The two entry points and the session's opening each spell their public signature, their
    # full docstring and the one record their check reads, a line each.
    "runner.py:run": 188,
    "runner.py:run_async": 200,
    "runner.py:Session.__init__": 194,
    # A session's opening: find the set, judge the folders, make the store and instantiate it,
    # in that order.
    "_sessions.py:_open_session": 140,
    # The engine instance's assembly: the linker, the store and the imports, one builder each.
    "_call.py:_instance": 147,
    # The process object's fields, one line each; a dataclass would make them declarations.
    "_process.py:_Process.__init__": 84,
}


def test_no_function_is_over_eighty_lines() -> None:
    """No function or method in src/wasi_python, nested ones included, is over
    scan.FUNCTION_CEILING lines unless LONG_FUNCTIONS lists it, and no listed one is at any
    length but its listed one, so the list only shrinks unless a change claims a rise."""
    files = [p for p in scan.files_under(paths.PROJECT, "src") if p.suffix == ".py"]
    hits = scan.long_function_hits(files, paths.REPO, LONG_FUNCTIONS)
    assert not hits, scan.report(hits, LONG_FUNCTIONS_FIX)


def test_api_lists_every_module_of_the_package() -> None:
    """Every `.py` under src/wasi_python is in the API harness's lists, as a module that defines
    public names or as an internal one, and every name those lists hold is one file there: a
    module the lists do not know is one whose private names could reach a public docstring or
    the README unseen."""
    from harness import api

    package = paths.PROJECT / "src" / "wasi_python"
    files = {p.name for p in package.glob("*.py")}
    listed = set(api.DEFINING) | set(api.INTERNAL_FILES)
    hits = [f"src/wasi_python/{name}: in no list of api.py" for name in sorted(files - listed)]
    hits += [f"api.py lists {name}, not one file under the package" for name in listed - files]
    assert not hits, scan.report(hits)


# The table owns its state. The descriptor and path calls, and the poll the runner answers
# itself, receive the table as `files` and change it only through its methods, so each invariant
# of the state (`staged` is the sum of the rows' `held`, `opened` counts the table and the owed
# rows, `held` holds only wasmtime's numbers, a stop's fuel is recorded once) is kept in one
# file. No allowance: there is no list to grow.
TABLE_HANDLERS = ("_fs_descriptors.py", "_fs_paths.py", "_call.py")


def test_the_handlers_change_the_table_only_through_its_methods() -> None:
    """No handler module writes a field of the table by hand, in any of the five forms: a plain,
    annotated or augmented assignment, a subscript store or a `del` whose target is rooted at
    `files`, or a mutator call `files.<field>.<add, discard, pop, …>(…)`; a read is not a write."""
    package = paths.PROJECT / "src" / "wasi_python"
    handlers = [package / name for name in TABLE_HANDLERS]
    hits = [f"{p.name}: not found" for p in handlers if not p.is_file()]
    hits += scan.table_write_hits([p for p in handlers if p.is_file()], paths.REPO)
    assert not hits, scan.report(hits)


def test_the_oracles_lock_is_its_projects() -> None:
    """The oracle's lock is generated: a text merge can leave it unparsable to uv, and the oracle
    then only reads as unavailable. Read from the files alone, so it holds on every system."""
    from harness import jobs

    errors = scan.lock_errors(
        (jobs.ORACLE_PROJECT / "uv.lock").read_text(),
        (jobs.ORACLE_PROJECT / "pyproject.toml").read_text(),
    )
    assert not errors, scan.report(errors, "tests/jobs/oracle/uv.lock")


# ---------------------------------------------------------------------------------------------
# A faster release run: a proven set reused on branch dispatches

SET_CACHE_WORKFLOW = paths.REPO / ".github" / "workflows" / "set-cache.yml"


def set_key_module():
    """release/set_key.py, imported by path (it is a script, not a package)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "wasi_python_set_key", paths.REPO / "release" / "set_key.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def set_key_inputs() -> dict:
    """What scan.set_key_errors reads, from this checkout."""
    sk = set_key_module()
    tracked = paths.tracked_files(*sk.TREES)
    tests = paths.REPO / sk.GATE_ROOT
    return {
        "closure": sk.closure(paths.REPO),
        "tracked": tracked,
        "texts": {
            rel: (paths.REPO / rel).read_text(errors="replace")
            for rel in tracked
            if (paths.REPO / rel).is_file()
        },
        "release_text": RELEASE_WORKFLOW.read_text(),
        "key_env": sk.ENV,
        "gate_root": sk.GATE_ROOT,
        "gates": sk.GATES,
        "tests_names": sorted(p.name for p in tests.iterdir() if p.suffix == ".py" or p.is_dir()),
        "gate_imports": scan.local_import_files(paths.REPO, sk.GATE_ROOT, sk.GATES),
        "root_names": sorted({rel.split("/")[0] for rel in paths.tracked_files()}),
        "pyproject_text": (paths.PROJECT / "pyproject.toml").read_text(),
        "members": scan.workspace_members(
            paths.PROJECT, (paths.PROJECT / "pyproject.toml").read_text()
        ),
    }


def test_the_set_key_names_every_build_input() -> None:
    """The key of a reused set holds every input of the build: every tracked file under scripts/
    and recipes/, every repository path they name, the gate the build runs from tests/ with its
    imports, and the build's environment: the first of the key's three layers of proof."""
    needs.need("release workflow")
    needs.need("git", "git history")
    errors = scan.set_key_errors(**set_key_inputs())
    assert not errors, scan.report(errors)


def test_the_release_reuses_a_set_only_on_a_branch() -> None:
    """Only a dispatch on a branch other than main reuses a set; the build job's conditional
    steps, the rebuild jobs (the build shard in the x86_64 one, on its clean tree), what the
    gather waits for, the cache's readers and writers, and set-cache.yml follow the reuse rules:
    where a set may be reused, how it is checked, who writes the cache and who reads it."""
    needs.need("release workflow")
    errors = scan.release_reuse_errors(
        RELEASE_WORKFLOW.read_text(),
        SET_CACHE_WORKFLOW.read_text() if SET_CACHE_WORKFLOW.is_file() else "",
        set_key_module().ENV,
    )
    assert not errors, scan.report(errors)


DECIDE_CASES = {
    "a dispatch on a branch, cached": (
        {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF_TYPE": "branch"},
        "refs/heads/spec/x",
        "false",
        "true",
        "true",
    ),
    "a pushed tag": (
        {"GITHUB_EVENT_NAME": "push", "GITHUB_REF_TYPE": "tag"},
        "refs/tags/v1",
        "",
        "true",
        "false",
    ),
    "a dispatch on a tag ref": (
        {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF_TYPE": "tag"},
        "refs/tags/v1",
        "false",
        "true",
        "false",
    ),
    "a dispatch on main": (
        {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF_TYPE": "branch"},
        "refs/heads/main",
        "false",
        "true",
        "false",
    ),
    "from-source": (
        {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF_TYPE": "branch"},
        "refs/heads/spec/x",
        "true",
        "true",
        "false",
    ),
    "a miss": (
        {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF_TYPE": "branch"},
        "refs/heads/spec/x",
        "false",
        "false",
        "false",
    ),
    "an empty hit": (
        {"GITHUB_EVENT_NAME": "workflow_dispatch", "GITHUB_REF_TYPE": "branch"},
        "refs/heads/spec/x",
        "false",
        "",
        "false",
    ),
    # A pull request into dev and a push to dev are judged from the cached set; a pull request
    # into main, the release, builds its own.
    "a pull request into dev, cached": (
        {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF_TYPE": "branch",
            "GITHUB_BASE_REF": "dev",
        },
        "refs/pull/7/merge",
        "",
        "true",
        "true",
    ),
    "a pull request into main, cached": (
        {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF_TYPE": "branch",
            "GITHUB_BASE_REF": "main",
        },
        "refs/pull/8/merge",
        "",
        "true",
        "false",
    ),
    "a push to dev, cached": (
        {"GITHUB_EVENT_NAME": "push", "GITHUB_REF_TYPE": "branch"},
        "refs/heads/dev",
        "",
        "true",
        "true",
    ),
    "a push to main, cached": (
        {"GITHUB_EVENT_NAME": "push", "GITHUB_REF_TYPE": "branch"},
        "refs/heads/main",
        "",
        "true",
        "false",
    ),
    "the weekly run on dev, cached": (
        {"GITHUB_EVENT_NAME": "schedule", "GITHUB_REF_TYPE": "branch"},
        "refs/heads/dev",
        "",
        "true",
        "true",
    ),
    "a pull request into dev, a miss": (
        {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_REF_TYPE": "branch",
            "GITHUB_BASE_REF": "dev",
        },
        "refs/pull/7/merge",
        "",
        "false",
        "false",
    ),
}


@pytest.mark.parametrize("case", DECIDE_CASES)
def test_the_reuse_decision_refuses_tags_and_main(case, tmp_path) -> None:
    """The inputs job's own decision step, run in bash: reuse only where a cached set is trusted
    (a pull request into dev, a push to dev, the weekly run on dev, a dispatch from a branch other
    than main), not from-source, with the key cached; any other value builds from source."""
    needs.need("release workflow")
    script = scan.workflow_step_script(RELEASE_WORKFLOW.read_text(), "inputs", scan.DECIDE_STEP)
    event, ref, from_source, hit, want = DECIDE_CASES[case]
    out = tmp_path / "out"
    (tmp_path / "decide.sh").write_text(script)
    r = subprocess.run(
        ["bash", "-e", str(tmp_path / "decide.sh")],
        env={
            "PATH": "/usr/bin:/bin",
            **event,
            "GITHUB_REF": ref,
            "FROM_SOURCE": from_source,
            "HIT": hit,
            "GITHUB_OUTPUT": str(out),
        },
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert out.read_text() == f"reuse={want}\n", (out.read_text(), r.stdout)


# The build reads its pins by exact name, and the release checks every inner file.

COMMON_SH = paths.REPO / "scripts" / "steps" / "common.sh"
PIN_FUNCTIONS = ("die", "pin_line", "pinned", "pin_of")


def _shell_functions(text: str, names: tuple[str, ...]) -> str:
    """The named functions' definitions, taken from a script's text as written, so a row can
    run them without sourcing the script whole (common.sh finds the repository from $0 and
    sources the line and the removal helper at load)."""
    out = []
    for name in names:
        m = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.M | re.S)
        if m:
            out.append(m[0])
    return "".join(out)


def _sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


# case -> (the files in downloads/, the SHA256SUMS lines as (file whose bytes are hashed, name),
# the call, the exit status wanted (0 or not), what the output must hold)
PIN_CASES = {
    "an exact pin": (
        {"foo.tar.gz": b"foo"},
        [("foo.tar.gz", "foo.tar.gz")],
        "pinned foo.tar.gz",
        0,
        "downloads/foo.tar.gz",
    ),
    "a dot is only a dot": (
        {"foo.tar.gz": b"unpinned", "fooXtar.gz": b"pinned"},
        [("fooXtar.gz", "fooXtar.gz")],
        "pinned foo.tar.gz",
        1,
        "foo.tar.gz is not pinned",
    ),
    "a name pinned twice": (
        {"foo.tar.gz": b"foo"},
        [("foo.tar.gz", "foo.tar.gz"), ("foo.tar.gz", "foo.tar.gz")],
        "pinned foo.tar.gz",
        1,
        "foo.tar.gz is pinned twice",
    ),
    "a numeric-looking name is text": (
        {"100": b"a", "1e2": b"b"},
        [("100", "100")],
        "pinned 1e2",
        1,
        "1e2 is not pinned",
    ),
    "a numeric-looking name matches itself": (
        {"100": b"a"},
        [("100", "100")],
        "pinned 100",
        0,
        "downloads/100",
    ),
    "bytes that changed": (
        {"foo.tar.gz": b"changed"},
        [("foo.tar.gz", "foo.tar.gz")],
        "pinned foo.tar.gz",
        1,
        "does not match its pin",
    ),
    "pin_of an exact pin": (
        {},
        [("foo.tar.gz", "foo.tar.gz")],
        "pin_of foo.tar.gz",
        0,
        _sha(b"foo"),
    ),
    "pin_of: a dot is only a dot": (
        {},
        [("fooXtar.gz", "fooXtar.gz")],
        "pin_of foo.tar.gz",
        1,
        "foo.tar.gz is not pinned",
    ),
    "pin_of a name pinned twice": (
        {},
        [("foo.tar.gz", "foo.tar.gz"), ("foo.tar.gz", "foo.tar.gz")],
        "pin_of foo.tar.gz",
        1,
        "foo.tar.gz is pinned twice",
    ),
}
PIN_BYTES = {"foo.tar.gz": b"foo", "fooXtar.gz": b"pinned", "100": b"a"}


@pytest.mark.parametrize("shell", ["sh", "bash"])
@pytest.mark.parametrize("case", PIN_CASES)
def test_a_pin_is_selected_by_its_exact_name_and_once(case, shell, tmp_path) -> None:
    """common.sh's own pinned() and pin_of(), taken from its text and run under sh and bash: a
    pin is found by its exact name, never by a pattern that lets `.` match another character,
    never by comparing numbers, and exactly once."""
    import shutil

    found = shutil.which(shell)
    assert found, f"no {shell} on PATH"
    text = COMMON_SH.read_text()
    files, lines, call, want, shows = PIN_CASES[case]
    needed = ("die", call.split()[0])
    missing = [n for n in needed if not re.search(rf"^{n}\(\) \{{$", text, re.M)]
    assert not missing, f"common.sh defines no {', '.join(missing)}()"
    d, b = tmp_path / "downloads", tmp_path / "build"
    d.mkdir()
    b.mkdir()
    for name, data in files.items():
        (d / name).write_bytes(data)
    (d / "SHA256SUMS").write_text("".join(f"{_sha(PIN_BYTES[f])}  {n}\n" for f, n in lines))
    script = f'set -eu\nD="{d}"\nB="{b}"\n' + _shell_functions(text, PIN_FUNCTIONS) + call + "\n"
    (tmp_path / "pin.sh").write_text(script)
    r = subprocess.run([found, str(tmp_path / "pin.sh")], capture_output=True, text=True)
    out = r.stdout + r.stderr
    assert (r.returncode != 0) == bool(want), (r.returncode, out[-300:])
    assert shows in out, out[-300:]


def test_no_pin_is_looked_up_by_a_pattern() -> None:
    """No script selects a line of SHA256SUMS with `grep "  $…"`, where a `.` in the name
    matches any character; pins are selected by their exact name field."""
    hits = scan.pin_lookup_hits(scan.files_under(paths.REPO, "scripts"), paths.REPO)
    assert not hits, scan.report(hits)


def test_meson_never_downloads_a_subproject() -> None:
    """Every meson configure under scripts/steps/ passes --wrap-mode=nodownload through
    MESON_WRAP (HarfBuzz its own stricter nofallback), so a wrap pkg-config does not satisfy
    fails the build instead of fetching; contourpy's configure is the one exemption, for the
    sdist that was checked."""
    steps = {p.name: p.read_text() for p in sorted((paths.REPO / "scripts" / "steps").glob("*.sh"))}
    errors = scan.meson_wrap_errors(steps)
    assert not errors, scan.report(errors)


def test_curl_keeps_https_at_tls_1_2() -> None:
    """Every curl command in scripts/ and the workflows stays on HTTPS, on every redirect too,
    at TLS 1.2 or later; the download script has one."""
    files = scan.files_under(paths.REPO, "scripts") + sorted(
        (paths.REPO / ".github" / "workflows").glob("*.y*ml")
    )
    errors = scan.curl_flag_errors(files, paths.REPO)
    assert not errors, scan.report(errors)
    assert scan.curl_lines((paths.REPO / "scripts" / "00_download.sh").read_text())


def test_every_download_the_licences_read_goes_through_its_pin() -> None:
    """scripts/assemble_artifacts.py reads no file under downloads/ but through pinned_bytes,
    which checks it against its pin first; the pin list itself is the one plain read."""
    writer = paths.REPO / "scripts" / "assemble_artifacts.py"
    hits = scan.downloads_read_hits(writer.read_text(), "scripts/assemble_artifacts.py")
    assert not hits, scan.report(hits)


def test_the_same_bytes_job_checks_every_inner_file() -> None:
    """The same-bytes job checks every file inside the set's tarball against its SHA256SUMS,
    refuses any other file and any symlink, and requires every published file to be listed."""
    needs.need("release workflow")
    errors = scan.same_bytes_inner_errors(RELEASE_WORKFLOW.read_text(), paths.ARTIFACT_FILES)
    assert not errors, scan.report(errors)


def test_the_build_job_verifies_the_set_again_before_it_packs() -> None:
    needs.need("release workflow")
    errors = scan.producer_reverify_errors(RELEASE_WORKFLOW.read_text())
    assert not errors, scan.report(errors)


def test_contourpys_exemption_holds_only_for_the_checked_sdist() -> None:
    """A bump of contourpy's unpacked folder fails the meson rule until the new sdist is checked
    for wrap files and the exemption is renewed."""
    steps = {p.name: p.read_text() for p in sorted((paths.REPO / "scripts" / "steps").glob("*.sh"))}
    steps["55_matplotlib.sh"] = steps["55_matplotlib.sh"].replace(
        "contourpy-1.4.0", "contourpy-1.5.0"
    )
    errors = scan.meson_wrap_errors(steps)
    assert any("exempt only for contourpy-1.4.0" in e and "unpacks 1.5.0" in e for e in errors), (
        errors
    )


RUST_LOCK = paths.REPO / "recipes" / "rust" / "Cargo.lock"


def test_every_crate_is_pinned_from_crates_io() -> None:
    """Every crates.io package of recipes/rust/Cargo.lock has one pin, the lock's checksum,
    fetched from crates.io's own address for it, and no crate pin lacks a lock package. The
    standard library's crates come from rust-src and are not read here."""
    errors = scan.crate_pin_errors(
        RUST_LOCK.read_text(),
        paths.read_pin_list(),
        (paths.REPO / "scripts" / "00_download.sh").read_text(),
    )
    assert not errors, scan.report(errors)


def test_the_rust_toolchain_is_at_rust_version() -> None:
    """Each host's rustc, cargo and rust-std, rust-src and the wasip1 rust-std are at
    RUST_VERSION, pinned and fetched from Rust's dist server."""
    scripts = paths.REPO / "scripts"
    errors = scan.rust_toolchain_errors(
        (scripts / "line.conf").read_text(),
        (scripts / "00_download.sh").read_text(),
        paths.read_pin_list(),
    )
    assert not errors, scan.report(errors)


def test_the_panic_strategy_is_set_once() -> None:
    """RUST_PANIC is unwind or abort, and no panic key or -Cpanic flag under recipes/rust/ or
    scripts/ but step 52's one -Cpanic=$RUST_PANIC."""
    texts = {
        rel: (paths.REPO / rel).read_text(errors="replace")
        for rel in paths.tracked_files("recipes/rust", "scripts")
        if (paths.REPO / rel).is_file()
    }
    errors = scan.panic_switch_errors((paths.REPO / "scripts" / "line.conf").read_text(), texts)
    assert not errors, scan.report(errors)


def test_the_rust_steps_build_offline_and_run_their_gates() -> None:
    """Step 52's cargo runs frozen and offline from build/, with its cargo home under build/, its
    flags by CARGO_ENCODED_RUSTFLAGS and the host's Rust settings unset, refuses an ancestor
    .cargo/config, and runs the archive's four gates; steps 60 and 80 run the link-map and import
    gates."""
    texts = {
        rel: (paths.REPO / rel).read_text() if (paths.REPO / rel).is_file() else None
        for rel in (scan.STEP_52, *scan.GATE_WORDS)
    }
    errors = scan.rust_step_errors(texts)
    assert not errors, scan.report(errors)


def test_the_rust_packages_have_their_rows() -> None:
    """Each MANIFEST package the Rust library brings, python-calamine among them, is in
    assemble_artifacts.py's PACKAGES and the harness's."""
    text = (paths.REPO / "scripts" / "assemble_artifacts.py").read_text()
    names = set(
        re.findall(
            r'^\s+"([a-z0-9-]+)": "', text.split("PACKAGES = {", 1)[1].split("}", 1)[0], re.M
        )
    )
    errors = scan.rust_package_row_errors(names, paths.PACKAGES)
    assert not errors, scan.report(errors)


def test_modules_txt_lists_each_rust_module() -> None:
    """recipes/rust/modules.txt lists pydantic-core's, rpds-py's, python-calamine's and the
    probe's builtin modules, each with its init function, which step 52's gate then finds in the
    archive."""
    text = (paths.REPO / "recipes" / "rust" / "modules.txt").read_text()
    errors = scan.rust_module_errors(text)
    assert not errors, scan.report(errors)


def test_rpds_py_carries_the_patches_the_owner_chose() -> None:
    """recipes/patches/rpds_py-2026.9.1/ holds exactly the two patches the owner chose: the rlib,
    and PyO3 0.30 while no rpds-py release asks for it."""
    top = "rpds_py-2026.9.1"
    folder = paths.REPO / "recipes" / "patches" / top
    errors = scan.chosen_patch_errors(top, (p.name for p in folder.glob("*.patch")))
    assert not errors, scan.report(errors)


def test_python_calamine_carries_the_patches_the_owner_chose() -> None:
    """recipes/patches/python_calamine-0.10.0/ holds exactly the two patches the owner chose: the
    library is also an rlib, so the umbrella links it, and it asks calamine 0.39.0, whose fixes for
    malformed files 0.38.0 lacks."""
    folder = paths.REPO / "recipes" / "patches" / "python_calamine-0.10.0"
    errors = scan.calamine_patch_errors(p.name for p in folder.glob("*.patch"))
    assert not errors, scan.report(errors)
