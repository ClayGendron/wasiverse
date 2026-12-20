"""Each repository scanner, firing on a bad input and quiet on a good one."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from harness import jobs, needs, paths, scan


def write(base: Path, rel: str, text: str) -> Path:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p


def test_embedder_names_in_text_and_in_paths(work) -> None:
    write(work, "src/clean.py", "x = 1\n")
    assert scan.embedder_hits(work, ["src"], ["acme"]) == []
    write(work, "src/acme_door.c", "int x;\n")
    write(work, "src/mod.py", "import os\nfrom ACME import door\n")
    assert scan.embedder_hits(work, ["src"], ["acme"]) == [
        "src/acme_door.c: in the file's path",
        "src/mod.py:2",
    ]


def test_names_file_ignores_comments(work) -> None:
    f = write(work, "names.txt", "# a comment naming nobody\nAcme\n\n")
    assert scan.read_names(f) == ["acme"]


def test_clock_reads(work) -> None:
    # The clock calls are assembled, so this file does not trip the scanner it tests.
    perf, from_time = "time." + "perf_counter()", "from " + "time import monotonic"
    good = write(work, "t/test_a.py", "def test(): assert 1  # " + "time." + "time() noted\n")
    bad = write(work, "t/test_b.py", f"import time\nstart = {perf}\n")
    from_import = write(work, "t/test_c.py", f"{from_time}\n")
    assert scan.clock_hits([good], work) == []
    assert scan.clock_hits([bad, from_import], work) == [
        f"t/test_b.py:2: start = {perf}",
        f"t/test_c.py:1: {from_time}",
    ]


def test_fetches_outside_the_download_script(work) -> None:
    dl = write(work, "s/00_download.sh", "#!/bin/sh\ncurl -o x https://e.org/x\n")
    ok = write(work, "s/build.sh", "#!/bin/sh\n# we never curl here\nmake\n")
    bad = write(work, "s/sneak.sh", "#!/bin/sh\nuv pip install cython\n")
    assert scan.fetch_hits([dl, ok], "00_download.sh", work) == []
    assert scan.fetch_hits([dl, ok, bad], "00_download.sh", work) == [
        "s/sneak.sh:2: uv pip install cython"
    ]


def test_only_a_sole_offline_hash_checked_uv_install_is_exempt(work) -> None:
    good = "uv pip install --target t --offline --no-index --require-hashes -r r.txt"
    lines = {
        "ok": good,
        "chained": good + '; curl -fsSL -o x "$MIRROR"',
        "online": good.replace("--offline ", ""),
        "unhashed": good.replace("--require-hashes ", ""),
        "url": good + " --find-links https://e.org/w",
    }
    for name, line in lines.items():
        write(work, f"s/{name}.sh", f"#!/bin/sh\n{line}\n")
    files = [work / "s" / f"{name}.sh" for name in lines]
    assert [h.split(":")[0] for h in scan.fetch_hits(files, "00_download.sh", work)] == [
        "s/chained.sh",
        "s/online.sh",
        "s/unhashed.sh",
        "s/url.sh",
    ]


def test_scripts_are_found_at_any_depth(work) -> None:
    top = write(work, "scripts/build.sh", "#!/bin/sh\n")
    step = write(work, "scripts/steps/40_x.sh", "#!/bin/sh\ncurl -o x https://e.org/x\n")
    write(work, "scripts/steps/__pycache__/x.pyc", "")
    found = scan.every_file(work / "scripts")
    assert found == [top, step]
    assert scan.fetch_hits(found, "00_download.sh", work) == [
        "scripts/steps/40_x.sh:2: curl -o x https://e.org/x"
    ]


def test_bare_python_is_found_and_paths_and_uv_are_not(work) -> None:
    ok = write(
        work,
        "s/ok.sh",
        '#!/bin/sh\n"$HERE/.venv-build/bin/python" x.py\nuv run python y.py\n# python z\n',
    )
    bad = write(work, "s/bad.sh", "#!/bin/sh\ncurl -s u | python3 -c 'print(1)'\npip install x\n")
    assert scan.bare_python_hits([ok], work) == []
    assert [h.split(":")[1] for h in scan.bare_python_hits([bad], work)] == ["2", "3"]


@pytest.mark.parametrize(
    "line",
    [
        'rm -rf "$x"',
        'rm -fr "$x"',
        'rm -Rf "$x"',
        'rm -r -f "$x"',
        'rm --recursive --force "$x"',
        "cd x && rm -rf y",
        "find . -name z -exec rm -rf {} +",
        'if true; then rm -rf "$x"; fi',
        'if rm -rf "$x"; then :; fi',
        "printf '%s\\0' a | xargs -0 rm -rf",
        '\\rm -rf "$x"',
        '/bin/rm -rf "$x"',
        'x=1 rm -rf "$x"',
        'rm \\\n  -rf "$x"',
    ],
)
def test_a_recursive_forced_rm_is_found(work, line) -> None:
    bad = write(work, "scripts/steps/x.sh", f"#!/bin/sh\n{line}\n")
    assert [h.split(":")[1] for h in scan.bare_rm_hits([bad], work)] == ["2"]


def test_rm_without_both_flags_and_remove_sh_are_not_hits(work) -> None:
    ok = write(
        work, "scripts/steps/ok.sh", '#!/bin/sh\nrm -f "$x"\nrm -r "$y"\nremove "$z"\n# rm -rf q\n'
    )
    sh = write(work, "scripts/steps/remove.sh", 'remove() { rm -rf "$1"; }\n')
    assert scan.bare_rm_hits([ok, sh], work) == []


def test_no_build_script_removes_without_retrying() -> None:
    """Every removal in a build script goes through `remove`."""
    scripts = scan.files_under(paths.REPO, "scripts")
    assert scan.bare_rm_hits(scripts, paths.REPO) == []


REPOSITORY = "https://github.com/o/r"
ORIGIN_URL = "https://e.org/archive/1.tar.gz"


def test_a_mirror_is_this_repositorys_dated_release_asset_of_its_pin(work) -> None:
    asset = "releases/download/test-sources-2026-01-01/a-1-tag.tar.gz"
    good = f"{REPOSITORY}/{asset}"
    dl = write(
        work,
        "00_download.sh",
        f"tests {ORIGIN_URL} a-1-tag.tar.gz {good}\nget https://e.org/b-2.tar.gz b-2.tar.gz\n",
    )
    assert scan.mirror_errors(dl, REPOSITORY) == []
    bad = {
        "another host": f"https://example.org/r/{asset}",
        "another repository": f"https://github.com/o/other/{asset}",
        "a v tag": f"{REPOSITORY}/releases/download/v0.1.1/a-1-tag.tar.gz",
        "another name": f"{REPOSITORY}/releases/download/test-sources-2026-01-01/a-2-tag.tar.gz",
    }
    for why, mirror in bad.items():
        dl.write_text(f"tests {ORIGIN_URL} a-1-tag.tar.gz {mirror}\n")
        errors = scan.mirror_errors(dl, REPOSITORY)
        assert len(errors) == 1 and errors[0].startswith("a-1-tag.tar.gz: "), (why, errors)
    dl.write_text(f"tests {ORIGIN_URL} {good} a-1-tag.tar.gz\n")
    assert scan.mirror_errors(dl, REPOSITORY) == [f"{good}: a URL where the file's name goes"]
    dl.write_text(f"tests {ORIGIN_URL} a-1-tag.tar.gz {good} extra\n")
    assert scan.mirror_errors(dl, REPOSITORY) == [
        "a-1-tag.tar.gz: 4 fields after tests; a pin's line is <url> <name> [<mirror>]"
    ]


def test_every_pin_needs_a_literal_url(work) -> None:
    dl = write(work, "00_download.sh", 'get https://e.org/dl/a-1.tar.gz\nget "$(lookup b)"\n')
    assert scan.url_errors(dl, ["a-1.tar.gz"]) == []
    assert scan.url_errors(dl, ["a-1.tar.gz", "b-2.tar.gz"]) == [
        "b-2.tar.gz: no literal URL ends in it in 00_download.sh"
    ]
    named = write(
        work,
        "named.sh",
        "get https://e.org/download?id=7 c-3.whl\nresearch https://e.org/r r.zip\n",
    )
    assert scan.url_errors(named, ["c-3.whl", "r.zip"]) == []
    assert scan.url_errors(named, ["d-4.whl"]) == ["d-4.whl: no literal URL ends in it in named.sh"]


def test_the_download_script_must_verify_and_not_write(work) -> None:
    good = write(work, "good.sh", "fetch\nshasum -a 256 -c SHA256SUMS\n")
    bad = write(work, "bad.sh", "fetch\nshasum -a 256 *.tar.gz | tee SHA256SUMS\n")
    assert scan.download_script_errors(good) == []
    assert scan.download_script_errors(bad) == [
        "it never checks the downloads against SHA256SUMS (`shasum -a 256 -c`)",
        "it writes SHA256SUMS instead of only reading it",
    ]


def test_recipe_paths_must_exist_outside_generated_roots(work) -> None:
    write(work, "recipes/x.h", "")
    f = write(
        work,
        "s.sh",
        'cp "$HERE/recipes/x.h" "$HERE/build/y"\nsed @S12@/cross/x.h\nls $HERE/downloads/z.\n',
    )
    assert scan.recipe_path_errors([f], work) == ["s.sh:2: names cross/x.h, which does not exist"]
    cross = write(work, "w.cross", "c = '@ROOT@/recipes/x.h'\nd = '@ROOT@/recipes/gone.h'\n")
    assert scan.recipe_path_errors([cross], work) == [
        "w.cross:2: names recipes/gone.h, which does not exist"
    ]


def test_toolchain_pins_for_both_hosts() -> None:
    both = [
        "wasi-sdk-24.0-arm64-macos.tar.gz",
        "wasi-sdk-24.0-x86_64-linux.tar.gz",
        "wasmtime-v49.0.3-aarch64-macos.tar.xz",
        "wasmtime-v49.0.3-x86_64-linux.tar.xz",
    ]
    assert scan.toolchain_errors(both) == []
    assert scan.toolchain_errors(both[:1]) == [
        "wasi-sdk: no Linux x86_64 pin",
        "wasmtime: no Linux x86_64 pin",
        "wasmtime: no macOS arm64 pin",
    ]


def test_pure_python_pins() -> None:
    wheels = [
        "python_dateutil-2.9.0.post0-py2.py3-none-any.whl",
        "tzdata-2026.5-py2.py3-none-any.whl",
        "six-1.17.0-py2.py3-none-any.whl",
    ]
    assert scan.pure_python_errors(wheels) == []
    assert scan.pure_python_errors(wheels[1:]) == ["python-dateutil: not pinned"]


SPEC = """# 009 — A spec

- **Status:** {status}
- **Owner:** someone
- **Kind:** feature
- **Depends on:** nothing
- **Research it stands on:** a memo

## Decisions
## Intent
## Design
## Scope
## Acceptance criteria
## Landing notes
{notes}
"""


def test_spec_shape(work) -> None:
    good = write(work, "009-a.md", SPEC.format(status="draft", notes=""))
    bad = write(work, "010-b.md", "# 010\n\n- **Status:** draft\n\n## Intent\n")
    assert scan.spec_shape_errors(good) == []
    errors = scan.spec_shape_errors(bad)
    assert "010-b.md: no 'Owner' header line" in errors
    assert "010-b.md: no '## Decisions' section" in errors


def test_open_questions_outside_code(work) -> None:
    good = write(work, "a.md", "We forbid `TBD` and `open question` in code spans.\n")
    bad = write(work, "b.md", "## Questions for the owner\nThe size is TBD.\n")
    assert scan.open_question_hits(good) == []
    assert scan.open_question_hits(bad) == [
        "b.md: a questions heading: ## Questions for the owner",
        "b.md: The size is TBD.",
    ]


def test_a_landed_spec_cites_an_existing_review(work) -> None:
    reviews = work / "reviews"
    write(reviews, "009-a-2026-10-16.md", "review")
    landed_ok = write(
        work, "009-a.md", SPEC.format(status="landed", notes="See reviews/009-a-2026-10-16.md.")
    )
    landed_missing = write(
        work, "010-b.md", SPEC.format(status="landed, 2026", notes="See reviews/010-b.md.")
    )
    landed_none = write(work, "011-c.md", SPEC.format(status="landed", notes="Done."))
    draft = write(work, "012-d.md", SPEC.format(status="draft", notes=""))
    assert scan.landed_review_errors(landed_ok, reviews) == []
    assert scan.landed_review_errors(draft, reviews) == []
    assert scan.landed_review_errors(landed_missing, reviews) == [
        "010-b.md: cites reviews/010-b.md, which does not exist"
    ]
    assert scan.landed_review_errors(landed_none, reviews) == [
        "011-c.md: landed, but its landing notes cite no review"
    ]


ROWS = "".join(f"| {tag} {row} | Strong | Strong | holds |\n" for tag, row in scan.STRUCTURAL_ROWS)


def test_a_release_has_its_structural_review(work) -> None:
    reviews = work / "reviews"
    reviews.mkdir()
    assert scan.structural_review_errors("0.1.0a8", reviews) == []  # a prerelease: never
    assert scan.structural_review_errors("0.1.0", reviews) == [
        "0.1.0 is a release; reviews/ has no 0.1.0-structural-review-<date>.md"
    ]
    write(reviews, "0.1.0-security-review-2026-10-21.md", ROWS)  # the twin does not count
    write(reviews, "structural-0.1.0-2026-10-21.md", ROWS)  # nor the other order of words
    assert len(scan.structural_review_errors("0.1.0", reviews)) == 1
    write(reviews, "0.1.0-structural-review-2026-10-21.md", ROWS)
    assert scan.structural_review_errors("0.1.0", reviews) == []
    assert len(scan.structural_review_errors("0.2.0", reviews)) == 1  # another version's file
    write(reviews, "0.1.0-structural-review-2026-10-22.md", ROWS.replace("R4 Process state", "R4"))
    assert scan.structural_review_errors("0.1.0", reviews) == [
        "0.1.0-structural-review-2026-10-22.md: does not score R4 (Process state)"
    ]


def test_a_releases_notes_are_read_in_its_security_review(work) -> None:
    reviews = work / "reviews"
    reviews.mkdir()
    missing = (
        "0.2.0 is a release; reviews/ has no 0.2.0-security-review-<date>.md with a "
        "## Release notes section"
    )
    assert scan.release_notes_read_errors("0.2.0a1", reviews) == []  # a prerelease: never
    assert scan.release_notes_read_errors("0.1.1", reviews) == []  # before the reader's notes
    assert scan.release_notes_read_errors("0.2.0", reviews) == [missing]
    write(reviews, "0.2.0-security-review-2026-11-02.md", "## Findings\n\nNone.\n")
    assert scan.release_notes_read_errors("0.2.0", reviews) == [missing]
    write(reviews, "0.2.0-security-review-2026-11-02.md", "## Release notes\n\n## Verdict\n")
    assert scan.release_notes_read_errors("0.2.0", reviews) == [missing]  # an empty section
    write(reviews, "0.2.0-structural-review-2026-11-02.md", "## Release notes\n\nRead.\n")
    assert scan.release_notes_read_errors("0.2.0", reviews) == [missing]  # the twin does not count
    write(reviews, "0.2.0-release-notes-review-2026-11-02.md", "## Verdict\n\nReads.\n")
    assert scan.release_notes_read_errors("0.2.0", reviews) == [missing]  # a file of its own
    write(
        reviews, "0.2.0-security-review-2026-11-03.md", "## Release notes\n\nRead.\n\n## Verdict\n"
    )
    assert scan.release_notes_read_errors("0.2.0", reviews) == []
    assert scan.release_notes_read_errors("0.3.0", reviews) == [missing.replace("0.2.0", "0.3.0")]


def test_a_release_up_to_0_1_2_may_have_its_notes_read_in_a_file_of_their_own(work) -> None:
    reviews = work / "reviews"
    reviews.mkdir()
    write(reviews, "0.1.2-release-notes-review-2026-11-02.md", "## Findings\n\nNone.\n")
    assert scan.release_notes_read_errors("0.1.2", reviews) == [
        "0.1.2-release-notes-review-2026-11-02.md: has no ## Verdict section"
    ]
    write(reviews, "0.1.2-release-notes-review-2026-11-02.md", "## Verdict\n\nReads.\n")
    assert scan.release_notes_read_errors("0.1.2", reviews) == []


def test_the_0_1_2_reviews_pass_the_release_notes_rule_unchanged() -> None:
    assert scan.release_notes_read_errors("0.1.2", paths.CONTEXT / "reviews") == []


NOTES_NEWS = """# 300: a change

## Changelog

### Fixed

- **It works again.** As spec 144 says, for acme. [Home](https://claygendron.github.io/wasi-python/)

## Claims

```toml
[[claim]]
spec = "300"
```
"""
NOTES_LOG = """# Changelog

The header names context/specifications/x.md.

## 0.1.2 — unreleased

A summary for acme.

### Fixed

- **It works again.** As spec 144 says. [Home](https://claygendron.github.io/wasi-python/)

## 0.1.1 — 2026-10-27

- **Published.** As spec 131 says, for acme, in context/specifications/y.md.
"""


def test_the_release_notes_name_no_project_document(work) -> None:
    """The reader's notes meet the public pages' rule: the news files' entries, the changelog's
    header and its sections from 0.1.2 on name no project document and no reserved name; the
    published sections are not read."""
    write(work, "context/embedders.txt", "# reserved\nacme\n")
    write(work, "context/changes/300-a-change.md", NOTES_NEWS)
    write(work, "context/changes/README.md", "The folder names spec 999.\n")
    write(work, "CHANGELOG.md", NOTES_LOG)
    assert scan.release_note_hits(work) == [
        "CHANGELOG.md:3: context path: context/specifications",
        "CHANGELOG.md:7: embedder: acme",
        "CHANGELOG.md:11: specification: spec 144",
        "context/changes/300-a-change.md:7: embedder: acme",
        "context/changes/300-a-change.md:7: specification: spec 144",
    ]


STRUCTURAL = SPEC.replace(
    "- **Kind:** feature", "- **Kind:** parallel-safe;\n  **structural**: it adds a lock"
)
NOT_STRUCTURAL = SPEC.replace("- **Kind:** feature", "- **Kind:** parallel-safe; not structural")


def test_a_built_structural_spec_cites_its_pre_build_review(work) -> None:
    reviews = work / "reviews"
    write(reviews, "110-a-spec-2026-10-21.md", "review")
    plain = write(work, "110-a.md", SPEC.format(status="**built 2026-10-21**", notes=""))
    word = write(work, "109-z.md", NOT_STRUCTURAL.format(status="**built 2026-10-21**", notes=""))
    drafted = write(work, "111-b.md", STRUCTURAL.format(status="drafted 2026-10-21", notes=""))
    says = write(
        work,
        "115-g.md",
        STRUCTURAL.format(status="drafted 2026-10-21, to be built on 107's tip", notes=""),
    )
    none = write(work, "112-c.md", STRUCTURAL.format(status="**built 2026-10-21**", notes=""))
    ok = write(
        work,
        "110-d.md",
        STRUCTURAL.format(status="landed", notes="Reviewed: reviews/110-a-spec-2026-10-21.md."),
    )
    other = write(
        work,
        "113-e.md",
        STRUCTURAL.format(status="built", notes="Reviewed: reviews/110-a-spec-2026-10-21.md."),
    )
    cites_missing = "reviews/114-f-spec-2026-10-21.md"
    missing = write(work, "114-f.md", STRUCTURAL.format(status="built", notes=cites_missing))
    assert scan.structural_spec_review_errors(plain, reviews) == []  # no token
    assert scan.structural_spec_review_errors(word, reviews) == []  # the word, not the token
    assert scan.structural_spec_review_errors(drafted, reviews) == []  # not yet built
    assert scan.structural_spec_review_errors(says, reviews) == []  # says built, is drafted
    assert scan.structural_spec_review_errors(ok, reviews) == []
    assert scan.structural_spec_review_errors(none, reviews) == [
        "112-c.md: structural and built, but cites no reviews/112-<slug>-spec-<date>.md"
    ]
    assert scan.structural_spec_review_errors(other, reviews) == [  # another spec's review
        "113-e.md: structural and built, but cites no reviews/113-<slug>-spec-<date>.md"
    ]
    assert scan.structural_spec_review_errors(missing, reviews) == [
        "114-f.md: cites reviews/114-f-spec-2026-10-21.md, which does not exist"
    ]


# The programs below are assembled from pieces at run time, so this file's own string constants
# carry no import and patch together and do not trip the scanner they test.
RUNNER_IMPORT = "from wasi_python import runner\n"
PATCH_LINE = "def test(monkeypatch):\n    monkeypatch.setattr(runner, '_x', 1)\n"


def _seams(work: Path, allowed: tuple[str, ...]) -> list[str]:
    files = sorted(p for p in work.rglob("*.py"))
    return scan.seam_hits(files, work, allowed)


def test_a_private_runner_name_the_judge_patches_is_a_hit(work) -> None:
    write(work, "t/test_a.py", RUNNER_IMPORT + PATCH_LINE)
    assert _seams(work, ()) == ["t/test_a.py:3: runner._x"]
    assert _seams(work, ("_x",)) == []
    write(work, "t/test_a.py", RUNNER_IMPORT + "runner._x = 1\n")  # a plain assignment
    assert _seams(work, ()) == ["t/test_a.py:2: runner._x"]
    write(work, "t/test_a.py", "import wasi_python.runner\n" + "wasi_python." + "runner._x = 1\n")
    assert _seams(work, ()) == ["t/test_a.py:2: runner._x"]
    write(work, "t/test_a.py", 'PROGRAM = """\n' + RUNNER_IMPORT + "runner._x = 1\n" + '"""\n')
    assert _seams(work, ()) == ["t/test_a.py:3: runner._x"]  # a child program in a string
    write(work, "t/test_a.py", RUNNER_IMPORT + "def test(m):\n    m.setattr(runner, '_x', 1)\n")
    assert _seams(work, ()) == ["t/test_a.py:3: runner._x"]  # the fixture under another name
    write(work, "t/test_a.py", RUNNER_IMPORT + "runner._x, other = 1, 2\n")
    assert _seams(work, ()) == ["t/test_a.py:2: runner._x"]  # a tuple target
    write(
        work,
        "t/test_a.py",
        "def test(monkeypatch):\n    monkeypatch.setattr('wasi_python." + "runner._x', 1)\n",
    )
    assert _seams(work, ()) == ["t/test_a.py:2: runner._x"]  # the dotted-string form
    write(work, "t/test_a.py", RUNNER_IMPORT + "monkeypatch.setattr(runner._Home, '_x', 1)\n")
    assert _seams(work, ()) == []  # a class attribute
    write(
        work, "t/test_a.py", "from wasi_python import tools\nmonkeypatch.setattr(tools, '_x', 1)\n"
    )
    assert _seams(work, ()) == []  # tools is outside the rule
    write(
        work,
        "t/test_a.py",
        "from wasi_python import _tool_host as H\nmonkeypatch.setattr(H, '_x', 1)\n",
    )
    assert _seams(work, ()) == []  # so is the tool protocol's host, under the name it is bound to
    write(work, "t/test_a.py", "monkeypatch.setattr('wasi_python._tool_host._x', 1)\n")
    assert _seams(work, ()) == []  # and in the dotted-string form
    write(
        work,
        "t/test_a.py",
        "from wasi_python._process import process\n"
        "monkeypatch.setattr(process().observers, '_x', 1)\n",
    )
    assert _seams(work, ()) == []  # the one way: through the process object
    assert _seams(work, ("_x",)) == ["stale allowance: _x"]


def _function(name: str, lines: int, indent: str = "") -> str:
    """A function of exactly `lines` lines, def to last line."""
    body = "".join(f"{indent}    x = {i}\n" for i in range(lines - 1))
    return f"{indent}def {name}():\n{body}"


def test_a_function_over_the_ceiling_is_a_hit(work) -> None:
    over = scan.FUNCTION_CEILING + 1
    f = write(work, "m.py", _function("f", over))
    assert scan.long_function_hits([f], work, {}) == [f"m.py:1: f ({over} lines)"]
    assert scan.long_function_hits([f], work, {"m.py:f": over}) == []
    write(work, "m.py", _function("f", scan.FUNCTION_CEILING))
    assert scan.long_function_hits([f], work, {}) == []  # at the ceiling: fine
    assert scan.long_function_hits([f], work, {"m.py:f": over}) == [
        f"stale allowance: m.py:f ({scan.FUNCTION_CEILING} lines)"
    ]
    write(work, "m.py", "class C:\n" + _function("m", over, "    "))
    assert scan.long_function_hits([f], work, {}) == [f"m.py:2: C.m ({over} lines)"]
    write(work, "m.py", "def f():\n" + _function("g", over, "    ") + "    return g\n")
    assert scan.long_function_hits([f], work, {}) == [
        f"m.py:1: f ({over + 2} lines)",
        f"m.py:2: f.g ({over} lines)",
    ]
    assert scan.long_function_hits([f], work, {"m.py:f": over + 2, "m.py:f.g": over}) == []
    assert scan.long_function_hits(
        [f], work, {"m.py:f": over + 2, "m.py:f.g": over, "m.py:h": 90}
    ) == ["stale allowance: m.py:h (gone)"]


def test_a_listed_function_past_its_length_is_a_hit(work) -> None:
    listed = scan.FUNCTION_CEILING + 1
    f = write(work, "m.py", _function("f", listed + 1))
    assert scan.long_function_hits([f], work, {"m.py:f": listed}) == [
        f"m.py:1: f ({listed + 1} lines, listed {listed})"
    ]
    assert scan.long_function_hits([f], work, {"m.py:f": listed + 1}) == []


def test_a_listed_function_shorter_than_its_length_is_a_stale_allowance(work) -> None:
    length = scan.FUNCTION_CEILING + 1
    f = write(work, "m.py", _function("f", length))
    assert scan.long_function_hits([f], work, {"m.py:f": length + 2}) == [
        f"stale allowance: m.py:f ({length} lines, listed {length + 2})"
    ]


def test_a_function_defined_twice_is_held_at_its_longest_definition(work) -> None:
    short, long = scan.FUNCTION_CEILING + 1, scan.FUNCTION_CEILING + 5
    for first, second in ((short, long), (long, short)):
        f = write(work, "m.py", _function("f", first) + _function("f", second))
        assert scan.long_function_hits([f], work, {"m.py:f": long}) == []
        assert scan.long_function_hits([f], work, {"m.py:f": short}) == [
            f"m.py:{1 + first if second == long else 1}: f ({long} lines, listed {short})"
        ]


def test_memo_labels(work) -> None:
    labelled = write(work, "a.md", "- **Status:** executed\n\nIt ran (EXECUTED).\n")
    placeholder = write(work, "b.md", "- **Status:** placeholder (research to do)\n")
    bare = write(work, "c.md", "- **Status:** executed\n\nIt ran.\n")
    assert scan.memo_label_errors(labelled) == []
    assert scan.memo_label_errors(placeholder) == []
    assert scan.memo_label_errors(bare) == ["c.md: no EXECUTED, READ or INFERRED label"]


def test_prior_art_index(work) -> None:
    write(work, "README.md", "| clone | what | licence |\n|---|---|---|\n| `alpha` | x | MIT |\n")
    write(work, "alpha/LICENSE", "MIT")
    assert scan.prior_art_errors(work) == []
    write(work, "beta/main.c", "")
    assert scan.prior_art_errors(work) == [
        "beta: no row with a licence in context/prior_art/README.md",
        "beta: no licence file in the clone",
    ]


def test_golden_comparison_names_stale_goldens_and_the_first_difference(work) -> None:
    v1 = b"versions python=3.14 numpy=2.5.2 pandas=3.0.6\nrows 3\n"
    v2 = b"versions python=3.14 numpy=2.5.3 pandas=3.0.6\nrows 3\n"
    assert jobs.compare(v1, v1) is None
    assert jobs.compare(v1, v2).startswith("goldens are stale")
    trace = b"Traceback (most recent call last):\nrows 3\n"
    assert jobs.compare(v1, trace).startswith("line 1: expected 'versions")
    assert jobs.compare(v1, v1.replace(b"rows 3", b"rows 4")) == (
        "line 2: expected 'rows 3', got 'rows 4'"
    )
    out = work / "out"
    write(out, "b.csv", "2\n")
    write(out, "a.csv", "1\n")
    assert jobs.render(b"hello\n", out) == b"hello\n=== a.csv\n1\n=== b.csv\n2\n"


def test_a_digest_ignores_line_numbers_but_not_findings() -> None:
    moved = scan.digest(["scripts/a.sh:3: python3 x", "recipes/b.c:10"])
    assert moved == scan.digest(["scripts/a.sh:9: python3 x", "recipes/b.c:12"])
    assert moved != scan.digest(["scripts/a.sh:3: python3 x", "recipes/c.c:10"])
    assert moved != scan.digest(["scripts/a.sh:3: python3 x"])


GOOD_WORKFLOW = """name: release
jobs:
  build:
    runs-on: macos-15
  verify:
    needs: build
  attest:
    if: github.event_name == 'push' && github.ref_type == 'tag'
    needs: [build, verify, judged, pypi-rehearsal]
    permissions:
      id-token: write
      attestations: write
      contents: read
    steps:
      - uses: actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333 # v8.0.2
      - uses: actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6 # v4.2.2
        with:
          subject-path: release-assets/*
      - name: verify
        run: |
          gh attestation verify "$a" --repo "$R" \\
            --signer-workflow "$W" --source-ref "$REF" --deny-self-hosted-runners
  publish:
    if: github.event_name == 'push' && github.ref_type == 'tag'
    needs: [build, verify, attest, judged]
    permissions:
      contents: write
  pypi:
    permissions:
      id-token: write
"""

ATTEST_IF = "  attest:\n    if: github.event_name == 'push' && github.ref_type == 'tag'\n"
VERIFY = '          gh attestation verify "$a" --repo "$R" \\\n'

BAD_WORKFLOWS = [
    (("  attest:\n", "  other:\n"), "no attest job"),
    ((ATTEST_IF, "  attest:\n    if: always()\n"), "attest's or publish's if:"),
    (
        ("    needs: [build, verify, judged, pypi-rehearsal]\n", "    needs: [build]\n"),
        "attest does not need build,",
    ),
    (
        (
            "    needs: [build, verify, judged, pypi-rehearsal]\n",
            "    needs: [build, verify, judged]\n",
        ),
        "attest does not need build, verify, judged and pypi-rehearsal",
    ),
    (("      contents: read\n", "      contents: write\n"), "attest's permissions are not"),
    (
        ("actions/attest@1e69f48acb82d1966a394da916b4c1698aa569d6", "actions/attest@v4"),
        "no actions/attest step pinned by a 40-hex commit",
    ),
    (
        ("subject-path: release-assets/*", "subject-path: release-assets/*.whl"),
        "subject-path is not release-assets/*",
    ),
    ((" --deny-self-hosted-runners", ""), "a gh attestation verify without"),
    (
        ("      - uses: actions/download-artifact@", "      - uses: actions/fetch-artifact@"),
        "attest's steps are not download, attest, verify",
    ),
    (
        ("      - name: verify\n", "      - name: verify\n        continue-on-error: true\n"),
        "a step of attest has if: or continue-on-error:",
    ),
    (
        ("    contents: write\n  pypi:", "    contents: write\n      id-token: write\n  pypi:"),
        "publish has id-token: write or write-all",
    ),
    (
        ("    needs: [build, verify, attest, judged]\n", "    needs: [build, verify, judged]\n"),
        "publish does not need attest and judged",
    ),
    (
        ("    needs: [build, verify, attest, judged]\n", "    needs: [build, verify, attest]\n"),
        "publish does not need attest and judged",
    ),
    # Ways around the first scan.
    (
        ("      - uses: actions/attest@", "      # - uses: actions/attest@"),
        "no actions/attest step pinned by a 40-hex commit",
    ),
    (
        (
            "    needs: [build, verify, judged, pypi-rehearsal]\n",
            "    needs: [build]  # verify, judged\n",
        ),
        "attest does not need build,",
    ),
    (
        (
            "    needs: [build, verify, judged, pypi-rehearsal]\n",
            "    needs: [build, verify, judged, pypi-rehearsal]\n    continue-on-error: true\n",
        ),
        "attest has a job-level continue-on-error:",
    ),
    (
        ("--deny-self-hosted-runners\n", "--deny-self-hosted-runners || true\n"),
        "a step of attest swallows a failure",
    ),
    (
        ("name: release\njobs:\n", "name: release\npermissions: write-all\njobs:\n"),
        "the workflow-level permissions grant",
    ),
    (
        (VERIFY, '          gh attestation verify "$a"\n          echo --repo \\\n'),
        "a gh attestation verify without",
    ),
    (
        ("      - name: verify\n", "      - uses: astral-sh/setup-uv@abc\n      - name: verify\n"),
        "attest runs setup-uv or uv",
    ),
]


def test_release_attestation_scan_passes_a_good_workflow() -> None:
    assert scan.release_attestation_errors(GOOD_WORKFLOW) == []


@pytest.mark.parametrize(("change", "error"), BAD_WORKFLOWS, ids=[e for _, e in BAD_WORKFLOWS])
def test_release_attestation_scan_names_each_breach(change, error) -> None:
    old, new = change
    assert GOOD_WORKFLOW.count(old) == 1, old
    errors = scan.release_attestation_errors(GOOD_WORKFLOW.replace(old, new))
    assert errors and errors[0].startswith(error), errors  # the first breach is the one named


HOST_CONF = """PYTHON_VERSION=3.15.0
A_WASI_SDK_DIR=sdk-a
A_WASMTIME_DIR=wt-a
A_HOST_PYTHON_ARCHIVE=py-a.tar.gz
A_CYTHON_WHEEL=cy-a.whl
A_NINJA_WHEEL=ninja-a.whl
A_RUSTC_ARCHIVE=rustc-a.tar.xz
A_CARGO_ARCHIVE=cargo-a.tar.xz
A_RUST_STD_ARCHIVE=std-a.tar.xz
B_WASI_SDK_DIR=sdk-b
B_WASMTIME_DIR=wt-b
B_HOST_PYTHON_ARCHIVE=py-b.tar.gz
B_CYTHON_WHEEL=cy-b.whl
B_NINJA_WHEEL=ninja-b.whl
B_RUSTC_ARCHIVE=rustc-b.tar.xz
B_CARGO_ARCHIVE=cargo-b.tar.xz
B_RUST_STD_ARCHIVE=std-b.tar.xz
"""
HOST_DOWNLOAD = """get() { :; }
case "$HOST_KEY" in
  A)
    get https://x/sdk-a.tar.gz sdk-a.tar.gz
    get https://x/wt-a.tar.xz wt-a.tar.xz
    get https://x/py-a.tar.gz py-a.tar.gz
    get https://x/cy-a.whl cy-a.whl
    get https://x/ninja-a.whl ninja-a.whl
    get https://x/rustc-a.tar.xz rustc-a.tar.xz
    get https://x/cargo-a.tar.xz cargo-a.tar.xz
    get https://x/std-a.tar.xz std-a.tar.xz
    ;;
  B)
    get https://x/sdk-b.tar.gz sdk-b.tar.gz
    get https://x/wt-b.tar.xz wt-b.tar.xz
    get https://x/py-b.tar.gz py-b.tar.gz
    get https://x/cy-b.whl cy-b.whl
    get https://x/ninja-b.whl ninja-b.whl
    get https://x/rustc-b.tar.xz rustc-b.tar.xz
    get https://x/cargo-b.tar.xz cargo-b.tar.xz
    get https://x/std-b.tar.xz std-b.tar.xz
    ;;
esac
get https://x/meson.whl meson.whl
"""
HOST_PINS = [
    f"{stem}-{key}{ext}"
    for key in "ab"
    for stem, ext in (
        ("sdk", ".tar.gz"),
        ("wt", ".tar.xz"),
        ("py", ".tar.gz"),
        ("cy", ".whl"),
        ("ninja", ".whl"),
        ("rustc", ".tar.xz"),
        ("cargo", ".tar.xz"),
        ("std", ".tar.xz"),
    )
]


def _host_table(conf=HOST_CONF, sh=("A", "B"), py=("A", "B"), download=HOST_DOWNLOAD, pins=None):
    return scan.host_table_errors(conf, sh, py, download, HOST_PINS if pins is None else pins)


def test_host_table_passes_a_whole_table() -> None:
    assert scan.host_case_branches(HOST_DOWNLOAD)["B"][-1] == "std-b.tar.xz"
    assert _host_table() == []


def test_host_table_names_each_breach() -> None:
    assert _host_table(conf=HOST_CONF.replace("B_NINJA_WHEEL=ninja-b.whl\n", "")) == [
        "line.conf: no B_NINJA_WHEEL"
    ]
    assert _host_table(pins=HOST_PINS[1:]) == ["A_WASI_SDK_DIR: sdk-a.tar.gz is not pinned"]
    swapped = HOST_DOWNLOAD.replace("ninja-a.whl ninja-a.whl", "ninja-b.whl ninja-b.whl")
    assert _host_table(download=swapped) == [
        "A_NINJA_WHEEL: ninja-a.whl is not fetched in the A branch"
    ]
    assert _host_table(sh=("A",)) == ["line.sh: hosts ['A'], but line.conf has ['A', 'B']"]
    assert _host_table(py=("A", "B", "C")) == [
        "line.py: hosts ['A', 'B', 'C'], but line.conf has ['A', 'B']"
    ]
    plain = "WASI_SDK_DIR=sdk-a\n" + HOST_CONF
    assert _host_table(conf=plain) == [
        "line.conf: WASI_SDK_DIR is set for every host, not per host key"
    ]
    today = "WASI_SDK_DIR=sdk-a\nWASMTIME_DIR=wt-a\n"
    assert _host_table(conf=today, sh=(), py=(), download="get https://x/a a\n") == [
        "line.conf: WASI_SDK_DIR is set for every host, not per host key",
        "line.conf: WASMTIME_DIR is set for every host, not per host key",
        "line.conf: no host key names a host's inputs",
    ]


# One workflow that every release scan reads. Every reader of the build's files checks this
# commit out and runs the local action, the one copy of the guard, the download by id and the
# check; the rebuilds are two jobs whose rebuild steps are alike.
PIN = "0123456789abcdef0123456789abcdef01234567"
HEAD_REF = "${{ github.event.pull_request.head.sha || github.sha }}"
CHECKOUT = f"""      - uses: actions/checkout@{PIN} # v7.0.1
        with:
          ref: {HEAD_REF}
          persist-credentials: false
"""
USE_ACTION = """      - name: The build's files
        uses: ./.github/actions/verify-artifact
        with:
          assets-id: ${{ needs.build.outputs.assets-id }}
          sums-sha256: ${{ needs.build.outputs.sums-sha256 }}
"""
READ_ASSETS = CHECKOUT + USE_ACTION
SETUP_UV = f"""      - uses: astral-sh/setup-uv@{PIN} # v10.3.0
        with:
          version: ${{{{ env.UV_VERSION }}}}
          enable-cache: false
"""
CHECKOUT_RELEASE = f"""      - uses: actions/checkout@{PIN} # v7.0.1
        with:
          ref: {HEAD_REF}
          sparse-checkout: |
            .github/actions
            release
          persist-credentials: false
"""
CHECKOUT_ATTEST = f"""      - uses: actions/checkout@{PIN} # v7.0.1
        with:
          repository: {scan.ATTEST_ACTION}
          ref: {scan.ATTEST_ACTION_SHA}
          path: attest-action
          persist-credentials: false
"""
SETUP_ATTEST_UV = f"""      - uses: astral-sh/setup-uv@{PIN} # v10.3.0
        with:
          version: {scan.ATTEST_UV_VERSION}
          checksum: {scan.ATTEST_UV_SHA256}
          enable-cache: false
"""


DRY_RUN_STEP = "      - name: uv selects the wheel and its attestation, without a token"
UPLOAD_STEP = "      - name: Upload the wheel and its attestation through trusted publishing\n"
UPLOAD_RUN = "        run: uv publish --no-config --trusted-publishing always dist/*\n"


def _block(script: str) -> str:
    """A `run: |` script indented as a step's block."""
    return "".join(f"          {line}\n" if line else "\n" for line in script.splitlines())


# The local action the scans read beside the workflow: the real one.
ACTION = (paths.REPO / scan.ASSETS_ACTION_FILE).read_text()


def _rebuild_job(job: str, runner: str, minutes: int, cond: str) -> str:
    return f"""  {job}:
    name: rebuild from the pins ({runner})
    needs: plan
    if: {cond}
    runs-on: {runner}
    timeout-minutes: {minutes}
    permissions:
      contents: read
    outputs:
      sums-id: ${{{{ steps.sums.outputs.artifact-id }}}}
      wheel-id: ${{{{ steps.wheel.outputs.artifact-id }}}}
    steps:
      - name: The runner's own tools
        run: |
          uname -srm
          getconf _NPROCESSORS_ONLN
          ls /proc/sys/fs/binfmt_misc/
          python3 --version
      - uses: astral-sh/setup-uv@{PIN} # v10.3.0
        with:
          enable-cache: false
      - name: Build from the pins
        run: scripts/build.sh
      - id: sums
        uses: actions/upload-artifact@{PIN} # v7.0.2
        with:
          name: rebuild-{runner}
          path: build/artifacts/SHA256SUMS
      - id: wheel
        uses: actions/upload-artifact@{PIN} # v7.0.2
        with:
          name: rebuild-wheel-{runner}
          path: dist/wasi_python-*.whl
"""


def _rebuild_download(job: str, output: str, folder: str, runner: str) -> str:
    return f"""      - uses: actions/download-artifact@{PIN} # v8.0.2
        with:
          artifact-ids: ${{{{ needs.{job}.outputs.{output} }}}}
          path: {folder}/{runner}
          digest-mismatch: error
"""


RELEASE_WORKFLOW = (
    f"""name: release
permissions: {{}}
jobs:
  plan:
    permissions:
      contents: read
      actions: read
    outputs:
      build: ${{{{ steps.plan.outputs.build }}}}
      rebuild: ${{{{ steps.plan.outputs.rebuild }}}}
    steps:
      - id: plan
        run: release/ci_plan.py
  build:
    runs-on: macos-15
    permissions:
      contents: read
    outputs:
      assets-id: ${{{{ steps.assets.outputs.artifact-id }}}}
      sums-sha256: ${{{{ steps.sums.outputs.sha256 }}}}
    steps:
      - uses: astral-sh/setup-uv@{PIN} # v10.3.0
        with:
          enable-cache: false
      - name: The SHA-256 of SHA256SUMS
        id: sums
        run: echo "sha256=$(shasum -a 256 release-assets/SHA256SUMS | cut -c1-64)" >> "$OUT"
      - id: assets
        uses: actions/upload-artifact@{PIN} # v7.0.2
        with:
          name: release-assets
          path: release-assets/
      - name: What this run checks, signs and publishes
        env:
          ASSETS_ID: ${{{{ steps.assets.outputs.artifact-id }}}}
          ASSETS_DIGEST: ${{{{ steps.assets.outputs.artifact-digest }}}}
        run: |
          echo "release-assets: artifact $ASSETS_ID, digest $ASSETS_DIGEST"
          cat release-assets/SHA256SUMS
"""
    + _rebuild_job("rebuild-macos-arm64", "macos-15", 120, "needs.plan.outputs.rebuild == 'true'")
    + _rebuild_job(
        "rebuild-linux-x86-64", "ubuntu-24.04", 120, "needs.plan.outputs.rebuild == 'true'"
    )
    + """  same-bytes:
    needs: [plan, build, rebuild-macos-arm64, rebuild-linux-x86-64]
    if: needs.plan.outputs.rebuild == 'true'
    runs-on: ubuntu-24.04
    permissions:
      contents: read
    steps:
"""
    + READ_ASSETS
    + """      - name: The rebuild jobs handed on artifact ids
        env:
          ARM64_SUMS_ID: ${{ needs.rebuild-macos-arm64.outputs.sums-id }}
          ARM64_WHEEL_ID: ${{ needs.rebuild-macos-arm64.outputs.wheel-id }}
          X86_64_SUMS_ID: ${{ needs.rebuild-linux-x86-64.outputs.sums-id }}
          X86_64_WHEEL_ID: ${{ needs.rebuild-linux-x86-64.outputs.wheel-id }}
        run: |
          for id in "$ARM64_SUMS_ID" "$ARM64_WHEEL_ID" "$X86_64_SUMS_ID" "$X86_64_WHEEL_ID"; do
            case "$id" in
              "" | *[!0-9]*) echo "a rebuild job handed on no artifact id"; exit 1 ;;
            esac
          done
"""
    + _rebuild_download("rebuild-macos-arm64", "sums-id", "rebuilds", "macos-15")
    + _rebuild_download("rebuild-macos-arm64", "wheel-id", "rebuilt-wheels", "macos-15")
    + _rebuild_download("rebuild-linux-x86-64", "sums-id", "rebuilds", "ubuntu-24.04")
    + _rebuild_download("rebuild-linux-x86-64", "wheel-id", "rebuilt-wheels", "ubuntu-24.04")
    + """      - name: Every rebuild's SHA256SUMS is the set's
        run: |
          sums=set/SHA256SUMS
          for runner in macos-15 ubuntu-24.04; do
            cmp "$sums" "rebuilds/$runner/SHA256SUMS"
          done
      - name: The wheel is the wheel each host rebuilt
        run: |
          for r in macos-15 ubuntu-24.04; do
            cmp -s "$wheel" "rebuilt-wheels/$r/$(basename "$wheel")"
          done
  verify:
    needs: build
    permissions:
      contents: read
    steps:
"""
    + READ_ASSETS
    + """  red-run-issue:
    permissions:
      issues: write
      actions: read
    steps:
      - name: Open the issue, or comment on the open one
        env:
          GH_TOKEN: ${{ github.token }}
        run: |
          gh issue create --title "$title" --body "$body"
  attest:
    if: github.event_name == 'push' && github.ref_type == 'tag'
    needs: [build, verify, same-bytes, judged, pypi-rehearsal]
    permissions:
      id-token: write
      attestations: write
      contents: read
    steps:
"""
    + READ_ASSETS
    + f"""      - uses: actions/attest@{PIN} # v4.2.2
        with:
          subject-path: release-assets/*
      - name: verify
        run: |
          gh attestation verify "$a" --repo "$R" \\
            --signer-workflow "$W" --source-ref "$REF" --deny-self-hosted-runners
  publish:
    if: github.event_name == 'push' && github.ref_type == 'tag'
    needs: [build, verify, same-bytes, attest, judged]
    environment: release
    permissions:
      contents: write
    steps:
"""
    + READ_ASSETS
    + """      - name: Write the release notes
        run: |
          version="${GITHUB_REF_NAME#v}"
          uv run --no-project python release/version.py notes "$version" > notes.md
      - name: Create the release
        env:
          GH_TOKEN: ${{ github.token }}
        run: gh release create "$GITHUB_REF_NAME" release-assets/* --notes-file notes.md
  pypi:
    if: github.event_name == 'push' && github.ref_type == 'tag' && vars.PYPI_PUBLISH == 'true'
    needs: [build, publish]
    environment: pypi
    permissions:
      contents: read
      id-token: write
    steps:
"""
    + CHECKOUT_RELEASE
    + SETUP_ATTEST_UV
    + USE_ACTION
    + f"""      - name: Only the wheel goes to PyPI
        run: mkdir dist && mv release-assets/*.whl dist/
      - uses: {scan.ATTEST_ACTION}@{scan.ATTEST_ACTION_SHA} # v0.0.7
        with:
          paths: dist/*.whl
      - name: {scan.PYPI_STAGE_STEP}
        run: |
{_block(scan.PYPI_STAGE_CHECK)}{UPLOAD_STEP}{UPLOAD_RUN}  pypi-verify:
    if: github.event_name == 'push' && github.ref_type == 'tag' && vars.PYPI_PUBLISH == 'true'
    needs: [build, pypi]
    timeout-minutes: 15
    permissions:
      contents: read
    steps:
"""
    + CHECKOUT_RELEASE
    + CHECKOUT_ATTEST
    + SETUP_ATTEST_UV
    + USE_ACTION
    + f"""      - name: PyPI serves the release's wheel with its provenance
        run: |
{_block(scan.READBACK_CHECK)}      - name: PyPI's provenance verifies against this repository
        run: |
{_block(scan.READBACK_VERIFY)}  pypi-rehearsal:
    needs: [plan, build]
    if: needs.plan.outputs.rebuild == 'true'
    timeout-minutes: 20
    permissions:
      contents: read
    steps:
"""
    + CHECKOUT_RELEASE
    + CHECKOUT_ATTEST
    + SETUP_ATTEST_UV
    + f"""      - name: The signer's locked tree installs
        run: {scan.REHEARSAL_RUNS[0]}
      - name: The read-back passes on a released wheel
        run: {scan.REHEARSAL_RUNS[1]}
      - name: The signature check passes on a released wheel
        run: |
{_block(scan.REHEARSAL_RUNS[2])}"""
    + USE_ACTION
    + f"""      - name: Only the wheel goes to PyPI
        run: {scan.REHEARSAL_RUNS[3]}
      - name: A stand-in for the signature
        run: |
{_block(scan.REHEARSAL_RUNS[4])}      - name: {scan.PYPI_STAGE_STEP}
        run: |
{_block(scan.REHEARSAL_RUNS[5])}{DRY_RUN_STEP}
        run: |
{_block(scan.REHEARSAL_RUNS[6])}"""
)


def _in_job(text: str, job: str, old: str, new: str) -> str:
    """The workflow with the first `old` inside `job` replaced by `new`."""
    start = text.index(f"\n  {job}:\n")
    end = text.find("\n  ", start + 1)
    while end != -1 and text[end + 3] == " ":
        end = text.find("\n  ", end + 1)
    end = len(text) if end == -1 else end
    section = text[start:end]
    assert old in section, (job, old)
    return text[:start] + section.replace(old, new, 1) + text[end:]


def _binding(text: str, action: str = ACTION) -> list[str]:
    return scan.release_binding_errors(text, action)


def test_the_release_workflow_passes_every_release_scan() -> None:
    assert _binding(RELEASE_WORKFLOW) == []
    assert scan.rebuild_gate_errors(RELEASE_WORKFLOW) == []
    assert scan.release_attestation_errors(RELEASE_WORKFLOW) == []
    assert scan.action_pin_errors(RELEASE_WORKFLOW) == []
    assert scan.checkout_ref_errors(RELEASE_WORKFLOW) == []


REBUILD_GUARD_LOOP = '"$ARM64_SUMS_ID" "$ARM64_WHEEL_ID" "$X86_64_SUMS_ID" "$X86_64_WHEEL_ID"'
ARM_SUMS = "artifact-ids: ${{ needs.rebuild-macos-arm64.outputs.sums-id }}"
FIRST_REBUILD_PATH = "          path: rebuilds/macos-15\n"

UPLOAD = UPLOAD_STEP
SIGN = f"      - uses: {scan.ATTEST_ACTION}@{scan.ATTEST_ACTION_SHA} # v0.0.7\n"
SIGN_STEP = SIGN + "        with:\n          paths: dist/*.whl\n"

# (job, old, new) -> the rules named, one variant per rule and per mutation of the reviews.
BAD_BINDINGS = [
    (("build", "assets-id: ${{ steps.assets.", "assets-id: ${{ steps.other."), {1}),
    (("build", "shasum -a 256 release-assets/SHA256SUMS", "shasum -a 256 dist/x"), {2}),
    (("build", "          cat release-assets/SHA256SUMS", "          true"), {3}),
    *[
        (
            ("same-bytes", FIRST_REBUILD_PATH, f"{FIRST_REBUILD_PATH}          {key}: x\n"),
            {4},
        )
        for key in scan.NOT_BY_ID
    ],
    (("publish", "release create", "run download x; gh release create"), {4}),
    (
        (
            "publish",
            "      - name: Create the release\n",
            "      - uses: actions/github-script@" + PIN + "\n      - name: Create the release\n",
        ),
        {4},
    ),
    (("same-bytes", "          digest-mismatch: error\n", ""), {5}),
    (("pypi", "    needs: [build, publish]\n", "    needs: [publish]\n"), {6}),
    # The action run with another hash, and the action run before this commit is checked out.
    (
        (
            "verify",
            "sums-sha256: ${{ needs.build.outputs.sums-sha256 }}",
            "sums-sha256: ${{ needs.build.outputs.assets-id }}",
        ),
        {7},
    ),
    (("verify", CHECKOUT, ""), {7}),
    # Another local action in pypi: not the one that reads the build's files, nor one it may use.
    (("pypi", "uses: ./.github/actions/verify-artifact", "uses: ./.github/actions/other"), {7, 20}),
    # A copy of the action's check in a job.
    (
        (
            "verify",
            "      - name: The build's files\n",
            "      - name: These are the bytes the build job made\n        run: true\n"
            "      - name: The build's files\n",
        ),
        {9},
    ),
    # A rebuild id bound, but no longer tested.
    (
        ("same-bytes", REBUILD_GUARD_LOOP, REBUILD_GUARD_LOOP.replace(' "$X86_64_WHEEL_ID"', "")),
        {10},
    ),
    (("same-bytes", 'case "$id" in', 'case "$other" in'), {10}),
    (("build", 'echo "release-assets: artifact', 'echo "${{ github.ref }}: artifact'), {11}),
    (("publish", "    environment: release\n", ""), {12}),
    (("pypi", "    environment: pypi\n", "    environment: release\n"), {12}),
    (("build", "enable-cache: false", "enable-cache: true"), {13}),
    (("verify", "      contents: read\n", "      contents: write\n"), {14}),
    (("same-bytes", "    permissions:\n      contents: read\n", "    permissions: {}\n"), {14}),
    # The rebuild guard told to carry on.
    (
        (
            "same-bytes",
            "      - name: The rebuild jobs handed on artifact ids\n",
            "      - name: The rebuild jobs handed on artifact ids\n"
            "        continue-on-error: true\n",
        ),
        {15, 17},
    ),
    # publish's reading of the build's files told to carry on.
    (
        (
            "publish",
            "        uses: ./.github/actions/verify-artifact\n",
            "        uses: ./.github/actions/verify-artifact\n        continue-on-error: true\n",
        ),
        {15, 17},
    ),
    (
        (
            "attest",
            "        uses: ./.github/actions/verify-artifact\n",
            "        uses: ./.github/actions/verify-artifact\n        if: always()\n",
        ),
        {15},
    ),
    # Attest fetches a rebuild's SHA256SUMS into release-assets after the action, guarded and by
    # id, from a job it does not need.
    (
        (
            "attest",
            "      - uses: actions/attest@",
            "      - name: The rebuild handed on an id\n"
            "        env:\n"
            "          R_ID: ${{ needs.rebuild-macos-arm64.outputs.sums-id }}\n"
            "        run: |\n"
            '          case "$R_ID" in\n'
            '            "" | *[!0-9]*) echo "no id"; exit 1 ;;\n'
            "          esac\n"
            f"      - uses: actions/download-artifact@{PIN} # v8.0.2\n"
            "        with:\n"
            "          artifact-ids: ${{ needs.rebuild-macos-arm64.outputs.sums-id }}\n"
            "          path: release-assets\n"
            "          digest-mismatch: error\n"
            "      - uses: actions/attest@",
        ),
        {6, 16},
    ),
    # The same move in same-bytes: a rebuild's wheel into release-assets.
    (
        (
            "same-bytes",
            "          path: rebuilt-wheels/macos-15\n",
            "          path: release-assets\n",
        ),
        {16},
    ),
    # The gate around pypi, and carrying on past a failure.
    (("pypi", "    needs: [build, publish]\n", "    needs: [build]\n"), {18}),
    (("pypi", "    if: github.event_name", "    if: always() && github.event_name"), {18}),
    (
        (
            "pypi",
            "    if: github.event_name == 'push' && github.ref_type == 'tag' && vars",
            "    if: vars",
        ),
        {18},
    ),
    (("verify", "    needs: build\n", "    needs: build\n    continue-on-error: true\n"), {17}),
    (
        (
            "build",
            "      - name: The SHA-256 of SHA256SUMS\n",
            "      - name: The SHA-256 of SHA256SUMS\n        continue-on-error: true\n",
        ),
        {17},
    ),
    # The release token in no environment but the step that creates the release, in every job
    # that can write.
    (
        (
            "publish",
            "run: gh release create",
            "run: uv run python release/version.py notes 0 > notes.md; gh release create",
        ),
        {19},
    ),
    (
        (
            "publish",
            "    environment: release\n",
            "    environment: release\n    env:\n      GH_TOKEN: ${{ github.token }}\n",
        ),
        {19},
    ),
    (
        (
            "publish",
            "      - name: Create the release\n",
            "      - name: Look first\n        env:\n"
            "          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}\n"
            "        run: gh release view x\n      - name: Create the release\n",
        ),
        {19},
    ),
    (("red-run-issue", "gh issue create", "python3 -c pass; gh issue create"), {19}),
    # PyPI's signature and upload: the action at its pin, the signer's uv by checksum, the wheel
    # and its attestation alone, trusted publishing alone, no container, no env.
    (
        (
            (
                "pypi",
                UPLOAD + UPLOAD_RUN.rstrip("\n"),
                f"      - uses: pypa/gh-action-pypi-publish@{PIN} # v1",
            )
        ),
        {20},
    ),
    (("pypi", "    environment: pypi\n", "    environment: pypi\n    container: python:3\n"), {20}),
    (
        (
            "verify",
            "    needs: build\n",
            "    needs: build\n    services:\n      cache:\n        image: redis\n",
        ),
        {20},
    ),
    (("pypi", "--trusted-publishing always", "--trusted-publishing automatic"), {20}),
    (("pypi", "uv publish --no-config ", "uv publish "), {20}),
    (("pypi", "always dist/*", "always --token x dist/*"), {20}),
    (("pypi", "always dist/*", "always --no-attestations dist/*"), {20}),
    # The wheel alone: uv then uploads no attestation, the loss this rule exists to stop.
    (("pypi", "always dist/*", "always dist/*.whl"), {20}),
    (("pypi", "always dist/*", "always release-assets/*"), {20}),
    (
        ("pypi", UPLOAD, UPLOAD + "        env:\n          UV_PUBLISH_URL: https://example.org/\n"),
        {20},
    ),
    (("pypi", UPLOAD, UPLOAD + "        env:\n          UV_CONFIG_FILE: x.toml\n"), {20}),
    (("pypi", f"version: {scan.ATTEST_UV_VERSION}", "version: ${{ env.UV_VERSION }}"), {20}),
    (("pypi", f"          checksum: {scan.ATTEST_UV_SHA256}\n", ""), {20}),
    (("pypi", "            release\n", ""), {20}),
    (("pypi", SIGN_STEP, ""), {20}),
    (("pypi", scan.ATTEST_ACTION_SHA, PIN), {20}),
    (("pypi", "          paths: dist/*.whl\n", "          paths: dist/*\n"), {20}),
    (
        (
            "pypi",
            "          paths: dist/*.whl\n",
            "          paths: dist/*.whl\n          overwrite: true\n",
        ),
        {20},
    ),
    (("pypi", f"      - name: {scan.PYPI_STAGE_STEP}\n", "      - name: Look\n"), {20}),
    (("pypi", "            exit 1\n", "            true\n"), {20}),
    # The signature before the build's files are checked.
    (
        (
            "pypi",
            USE_ACTION + "      - name: Only the wheel goes to PyPI\n"
            "        run: mkdir dist && mv release-assets/*.whl dist/\n" + SIGN_STEP,
            SIGN_STEP + USE_ACTION + "      - name: Only the wheel goes to PyPI\n"
            "        run: mkdir dist && mv release-assets/*.whl dist/\n",
        ),
        {20},
    ),
    # Nothing between the staging check and the upload, and no step of pypi may be skipped: either
    # would let the wheel go to PyPI alone.
    (
        (
            "pypi",
            "          paths: dist/*.whl\n",
            "          paths: dist/*.whl\n        if: false\n",
        ),
        {20},
    ),
    (
        (
            "pypi",
            f"      - name: {scan.PYPI_STAGE_STEP}\n",
            f"      - name: {scan.PYPI_STAGE_STEP}\n        if: false\n",
        ),
        {20},
    ),
    (
        ("pypi", UPLOAD, "      - name: Tidy\n        run: rm -f dist/*.attestation\n" + UPLOAD),
        {20},
    ),
    (
        (
            "pypi",
            UPLOAD,
            f"      - uses: actions/checkout@{PIN}\n        with:\n          repository: x/y\n"
            + UPLOAD,
        ),
        {20},
    ),
    (
        (
            "pypi",
            UPLOAD_RUN.rstrip("\n"),
            UPLOAD_RUN + "      - name: After\n        run: echo done",
        ),
        {20},
    ),
    # uv reads this variable as --no-attestations, wherever the workflow sets it.
    (
        (
            "verify",
            "    needs: build\n",
            '    needs: build\n    env:\n      UV_PUBLISH_NO_ATTESTATIONS: "1"\n',
        ),
        {20},
    ),
    # uv run by a path: named, never a scan that stops on it.
    (("pypi", "run: uv publish --no-config", "run: /usr/bin/uv publish --no-config"), {20}),
    # PyPI read back after the upload, fail-closed, and rehearsed before a tag.
    (("pypi-verify", "    timeout-minutes: 15\n", ""), {21}),
    (("pypi-verify", "    needs: [build, pypi]\n", "    needs: [build]\n"), {21}),
    (("pypi-verify", "    if: github.event_name", "    if: always() && github.event_name"), {21}),
    (
        ("pypi-verify", "      contents: read\n", "      contents: read\n      id-token: write\n"),
        {14},
    ),
    (
        (
            "pypi-verify",
            '--version "${GITHUB_REF_NAME#v}"',
            '--version "${GITHUB_REF_NAME#v}" || true',
        ),
        {21},
    ),
    (("pypi-verify", '--repository "$GITHUB_REPOSITORY"', "--repository someone/else"), {21}),
    (("pypi-verify", "verify pypi --repository", "--help; true verify pypi --repository"), {21}),
    (
        (
            "pypi-verify",
            "      - name: PyPI's provenance",
            "      - continue-on-error: true\n        name: PyPI's provenance",
        ),
        {17, 21},
    ),
    (("pypi-verify", "          set -eu\n", "          set +e\n"), {21}),
    (
        ("pypi-verify", f"          ref: {scan.ATTEST_ACTION_SHA}\n", f"          ref: {PIN}\n"),
        {21},
    ),
    (("pypi-verify", "            release\n", ""), {21}),
    (
        (
            "pypi-rehearsal",
            "    if: needs.plan.outputs.rebuild == 'true'\n",
            "    if: needs.plan.outputs.build == 'true'\n",
        ),
        {21},
    ),
    (("pypi-rehearsal", "pypi_readback.py rehearse", "pypi_readback.py rehearse || true"), {21}),
    (
        ("pypi-rehearsal", f"version: {scan.ATTEST_UV_VERSION}", "version: ${{ env.UV_VERSION }}"),
        {21},
    ),
    (("pypi-rehearsal", "    timeout-minutes: 20\n", ""), {21}),
    (
        ("pypi-rehearsal", "--trusted-publishing never --dry-run", "--trusted-publishing never"),
        {21},
    ),
    (("pypi-rehearsal", "    needs: [plan, build]\n", "    needs: plan\n"), {6, 21}),
    # The token named inline in a run: text, and a path to the release scripts beside gh.
    (
        (
            "publish",
            '          uv run --no-project python release/version.py notes "$version" > notes.md',
            "          GH_TOKEN=${{ github.token }} uv run --no-project python "
            'release/version.py notes "$version" > notes.md',
        ),
        {11, 19},  # an expression in a run: is rule 11's too
    ),
    (
        (
            "publish",
            "run: gh release create",
            "run: ./release/version.py notes 0 > notes.md; gh release create",
        ),
        {19},
    ),
    # A second step of pypi that runs uv with its words in another order.
    (
        (
            "pypi",
            "        run: mkdir dist && mv release-assets/*.whl dist/\n",
            "        run: mkdir dist && mv release-assets/*.whl dist/\n"
            "      - name: Again\n"
            "        run: uv --no-config publish --trusted-publishing automatic release-assets/*\n",
        ),
        {20},
    ),
]


def _rules(errors: list[str]) -> set[int]:
    return {int(re.match(r"rule (\d+):", e)[1]) for e in errors}


@pytest.mark.parametrize(
    ("change", "rules"), BAD_BINDINGS, ids=[f"{c[0]}:{c[1][:40]}" for c, _ in BAD_BINDINGS]
)
def test_release_binding_scan_names_each_breach(change, rules) -> None:
    errors = _binding(_in_job(RELEASE_WORKFLOW, *change))
    assert _rules(errors) == rules, errors


ON_BLOCK = """on:
  pull_request:
    branches: [dev, main]
    types: [opened, synchronize, reopened, labeled, edited]
  push:
    branches: [dev]
"""


def test_the_pull_request_types_are_read_from_the_on_block() -> None:
    assert scan.pull_request_types(ON_BLOCK) == {
        "opened",
        "synchronize",
        "reopened",
        "labeled",
        "edited",
    }


def test_a_pull_request_trigger_without_edited_lacks_it() -> None:
    types = scan.pull_request_types(ON_BLOCK.replace(", edited", ""))
    assert "edited" not in types and "opened" in types


GUARD_LINE = 'case "$ASSETS_ID" in'
# The action's mutants: each is rule 8 with its own reason.
BAD_ACTIONS = [
    ("  using: composite\n", "  using: node20\n", "the action is not a composite action"),
    ("    required: true\n", "    required: false\n", "the action has no required input"),
    (GUARD_LINE, 'case "$OTHER" in', "the action's first step is not the guard"),
    ("    - name: The build job handed on", "    - name: A guard", "the action's first step"),
    ("        path: release-assets\n", "        path: assets\n", "the action's second step"),
    ("        digest-mismatch: error\n", "", "the action's second step"),
    (
        "        artifact-ids: ${{ inputs.assets-id }}\n",
        "        artifact-ids: ${{ inputs.assets-id }}\n        merge-multiple: true\n",
        "the action's second step",
    ),
    (
        "    - name: These are the bytes the build job made\n",
        "    - name: Other bytes\n",
        "the action's third step",
    ),
    ("SUMS_SHA256: ${{ inputs.sums-sha256 }}", "SUMS_SHA256: x", "the action's third step"),
    (
        "    - uses: actions/download-artifact@",
        "    - if: always()\n      uses: actions/download-artifact@",
        "the action's step",
    ),
    ("        set -eu\n", "        set +e\n", "the action's step"),
    (
        "        printf '%s  SHA256SUMS\\n' \"$SUMS_SHA256\"",
        "        printf '%s  SHA256SUMS\\n' \"${{ inputs.sums-sha256 }}\"",
        "the action's step",
    ),
    ("      shell: bash\n", "      shell: sh\n", "the action's step"),
    (
        "  steps:\n",
        "  steps:\n    - name: First\n      shell: bash\n      run: true\n",
        "the action has 4 steps",
    ),
]


@pytest.mark.parametrize(("old", "new", "error"), BAD_ACTIONS, ids=[b[0][:30] for b in BAD_ACTIONS])
def test_the_action_scan_names_each_breach(old, new, error) -> None:
    assert old in ACTION, old
    errors = _binding(RELEASE_WORKFLOW, ACTION.replace(old, new, 1))
    assert any(e.startswith(f"rule 8: {error}") for e in errors), errors


def test_release_binding_scan_reads_with_not_the_display_name() -> None:
    renamed = _in_job(
        RELEASE_WORKFLOW,
        "same-bytes",
        "      - uses: actions/download-artifact@",
        "      - name: release-assets\n        uses: actions/download-artifact@",
    )
    assert _binding(renamed) == []


# Rule 16 reads `path:` as a
# path, so another spelling of release-assets in same-bytes is the plain spelling's breach.
OTHER_SPELLINGS = [
    "./release-assets",
    "rebuilds/../release-assets",
    "${{ github.workspace }}/release-assets",
    "${{github.workspace}}/./release-assets/",
    "./release-assets/wheel",
    # A quoted value, as a YAML formatter may write it, and a doubled slash.
    '"release-assets"',
    "'release-assets'",
    '"./release-assets"',
    "${{ github.workspace }}//release-assets",
]


@pytest.mark.parametrize("spelling", OTHER_SPELLINGS)
def test_rule_16_reads_the_download_path_as_a_path(spelling) -> None:
    old = "          path: rebuilt-wheels/macos-15\n"
    changed = _in_job(RELEASE_WORKFLOW, "same-bytes", old, f"          path: {spelling}\n")
    assert _rules(_binding(changed)) == {16}


@pytest.mark.parametrize(
    "spelling",
    [
        "./rebuilt-wheels/macos-15",
        "${{ github.workspace }}/rebuilt-wheels/macos-15",
        '"rebuilt-wheels/macos-15"',
    ],
)
def test_rule_16_lets_another_spelling_of_a_rebuild_folder_through(spelling) -> None:
    old = "          path: rebuilt-wheels/macos-15\n"
    changed = _in_job(RELEASE_WORKFLOW, "same-bytes", old, f"          path: {spelling}\n")
    assert _binding(changed) == []


def test_the_workflow_level_permissions_must_be_empty() -> None:
    changed = RELEASE_WORKFLOW.replace(
        "permissions: {}\njobs:", "permissions:\n  contents: read\njobs:", 1
    )
    assert _rules(_binding(changed)) == {14}


def test_a_step_script_is_read_exactly_and_its_absence_raises() -> None:
    script = scan.action_step_script(ACTION, scan.CHECK_STEP)
    assert script.startswith("set -eu\n") and "find . -mindepth 1" in script
    with pytest.raises(LookupError):
        scan.action_step_script(ACTION, "No such step")
    script = scan.workflow_step_script(
        RELEASE_WORKFLOW, "same-bytes", "The rebuild jobs handed on artifact ids"
    )
    assert script.startswith("for id in")
    with pytest.raises(LookupError):
        scan.workflow_step_script(RELEASE_WORKFLOW, "attest", "No such step")


def test_actions_must_be_pinned_by_a_full_commit() -> None:
    assert scan.action_pin_errors("      - uses: ./local\n") == []
    for ref in ("actions/checkout@v4", "actions/checkout@3d3c42e", "docker://alpine"):
        assert scan.action_pin_errors(f"      - uses: {ref} # x\n") == [
            f"{ref}: not pinned by a full commit"
        ]


def test_every_fetched_name_must_be_pinned(work) -> None:
    script = work / "00_download.sh"
    script.write_text("get https://e.org/a/x.tar.gz x.tar.gz\nresearch https://e.org/b/y.zip\n")
    assert scan.unpinned_fetch_errors(script, ["x.tar.gz", "y.zip"]) == []
    assert scan.unpinned_fetch_errors(script, ["x.tar.gz"]) == [
        "y.zip: fetched, but not pinned in downloads/SHA256SUMS"
    ]


def test_a_checkout_of_another_ref_is_named() -> None:
    changed = _in_job(RELEASE_WORKFLOW, "verify", f"ref: {HEAD_REF}", "ref: refs/pull/1/merge")
    assert scan.checkout_ref_errors(changed) == [f"verify checks out another ref than {HEAD_REF}"]
    changed = _in_job(RELEASE_WORKFLOW, "attest", f"          ref: {HEAD_REF}\n", "")
    assert scan.checkout_ref_errors(changed) == [f"attest checks out another ref than {HEAD_REF}"]


# (job, old, new) -> the first breach the rebuild gate names.
BAD_REBUILDS = [
    (("rebuild-macos-arm64", "rebuild-macos-arm64:", "build-arm64:"), "no rebuild-macos-arm64 job"),
    (("same-bytes", "same-bytes:", "same-bits:"), "no same-bytes job"),
    (
        ("rebuild-linux-x86-64", "    runs-on: ubuntu-24.04\n", "    runs-on: macos-15\n"),
        "rebuild-linux-x86-64 does not run on ubuntu-24.04",
    ),
    (
        ("rebuild-macos-arm64", "    timeout-minutes: 120\n", "    timeout-minutes: 360\n"),
        "rebuild-macos-arm64's timeout-minutes is not 120",
    ),
    (
        ("rebuild-linux-x86-64", "    timeout-minutes: 120\n", "    timeout-minutes: 360\n"),
        "rebuild-linux-x86-64's timeout-minutes is not 120",
    ),
    (
        ("rebuild-macos-arm64", "    if: needs.plan.outputs.rebuild == 'true'\n", ""),
        "rebuild-macos-arm64's if: is not the plan's",
    ),
    (
        (
            "rebuild-linux-x86-64",
            "    if: needs.plan.outputs.rebuild == 'true'\n",
            "    if: github.ref_type == 'tag'\n",
        ),
        "rebuild-linux-x86-64's if: is not the plan's",
    ),
    (
        ("rebuild-macos-arm64", "          getconf _NPROCESSORS_ONLN\n", ""),
        "rebuild-macos-arm64's tools step does not print the core count",
    ),
    (
        ("rebuild-linux-x86-64", "          ls /proc/sys/fs/binfmt_misc/\n", ""),
        "rebuild-linux-x86-64's tools step does not print binfmt_misc",
    ),
    (
        ("rebuild-macos-arm64", "run: scripts/build.sh", "run: echo"),
        "rebuild-macos-arm64 does not run scripts/build.sh",
    ),
    (
        ("rebuild-linux-x86-64", "name: rebuild-ubuntu-24.04\n", "name: rebuild\n"),
        "rebuild-linux-x86-64 does not upload build/artifacts/SHA256SUMS",
    ),
    (
        ("rebuild-macos-arm64", "      - id: wheel\n", "      - id: wheels\n"),
        "rebuild-macos-arm64 does not upload dist/wasi_python-*.whl",
    ),
    (
        ("rebuild-linux-x86-64", "wheel-id: ${{ steps.wheel.", "wheel-id: ${{ steps.sums."),
        "rebuild-linux-x86-64's outputs are not",
    ),
    (
        (
            "rebuild-linux-x86-64",
            "          uname -srm\n",
            "          uname -srm\n          df -h\n",
        ),
        "the rebuild jobs' rebuild steps differ",
    ),
    (
        ("same-bytes", "    if: needs.plan.outputs.rebuild == 'true'\n", ""),
        "same-bytes' if: is not the plan's",
    ),
    (
        (
            "same-bytes",
            "    permissions:\n      contents: read\n",
            "    permissions:\n      contents: read\n    continue-on-error: true\n",
        ),
        "same-bytes has a job-level continue-on-error:",
    ),
    (
        ("same-bytes", "      contents: read\n", "      id-token: write\n"),
        "same-bytes's permissions are more than",
    ),
    (
        ("same-bytes", "rebuild-macos-arm64, rebuild-linux-x86-64]", "rebuild-macos-arm64]"),
        "same-bytes does not need build and both",
    ),
    (
        ("same-bytes", '            cmp "$sums"', '            diff "$sums"'),
        "same-bytes does not compare",
    ),
    # The x86_64 job's id downloaded into the arm64 job's folder.
    (
        ("same-bytes", ARM_SUMS, "artifact-ids: ${{ needs.rebuild-linux-x86-64.outputs.sums-id }}"),
        "same-bytes does not download rebuild-macos-arm64's SHA256SUMS by id into "
        "rebuilds/macos-15",
    ),
    (
        ("same-bytes", "path: rebuilt-wheels/ubuntu-24.04\n", "path: elsewhere\n"),
        "same-bytes does not download rebuild-linux-x86-64's rebuilt wheel",
    ),
    (
        (
            "same-bytes",
            "for runner in macos-15 ubuntu-24.04;",
            "for runner in ubuntu-24.04;",
        ),
        "same-bytes' SHA256SUMS loop does not run over macos-15",
    ),
    (
        ("same-bytes", "for r in macos-15 ubuntu-24.04;", "for r in macos-15;"),
        "same-bytes' wheel loop does not run over ubuntu-24.04",
    ),
    (("same-bytes", '/SHA256SUMS"\n', '/SHA256SUMS" || true\n'), "a step of same-bytes swallows"),
    # The runner's own python3 is named in the log.
    (
        ("rebuild-macos-arm64", "          python3 --version\n", ""),
        "rebuild-macos-arm64's tools step does not print python3 --version",
    ),
    (
        (
            "attest",
            "    needs: [build, verify, same-bytes, judged, pypi-rehearsal]\n",
            "    needs: [build, verify, judged]\n",
        ),
        "attest does not need same-bytes",
    ),
    (
        ("publish", "same-bytes, attest, judged]", "attest, judged]"),
        "publish does not need same-bytes",
    ),
]


@pytest.mark.parametrize(("change", "error"), BAD_REBUILDS, ids=[e for _, e in BAD_REBUILDS])
def test_rebuild_gate_scan_names_each_breach(change, error) -> None:
    errors = scan.rebuild_gate_errors(_in_job(RELEASE_WORKFLOW, *change))
    assert errors and errors[0].startswith(error), errors


def test_an_expressions_or_is_no_shells() -> None:
    """`||` inside `${{ … }}` picks a value; only a shell's `||` carries on past a failure."""
    assert (
        scan.without_expressions("ref: ${{ a || b }}\nrun: x || true\n")
        == "ref: \nrun: x || true\n"
    )


# Every host compiles with its own SDK; X carries the five emulation names, the
# fallback, switched off (its COMPILER_SDK_DIR is its own SDK; B's would throw the switch).
COMPILER_CONF = """PYTHON_VERSION=3.15.0
A_WASI_SDK_DIR=sdk-a-arm64
A_COMPILER_SDK_DIR=sdk-a-arm64
B_WASI_SDK_DIR=sdk-b-arm64
B_COMPILER_SDK_DIR=sdk-b-arm64
X_WASI_SDK_DIR=sdk-x
X_COMPILER_SDK_DIR=sdk-x
X_EMULATOR_DEB=qemu.deb
X_AARCH64_LIBC_DEB=libc.deb
X_AARCH64_LIBSTDCXX_DEB=libstdcxx.deb
X_AARCH64_LIBGCC_DEB=libgcc.deb
X_AARCH64_LIBTINFO_DEB=libtinfo.deb
"""
COMPILER_DOWNLOAD = """case "$HOST_KEY" in
  A)
    get https://x/sdk-a-arm64.tar.gz sdk-a-arm64.tar.gz
    ;;
  B)
    get https://x/sdk-b-arm64.tar.gz sdk-b-arm64.tar.gz
    ;;
  X)
    get https://x/sdk-x.tar.gz sdk-x.tar.gz
    get https://x/sdk-b-arm64.tar.gz sdk-b-arm64.tar.gz
    get https://x/qemu.deb qemu.deb
    get https://x/libc.deb libc.deb
    get https://x/libstdcxx.deb libstdcxx.deb
    get https://x/libgcc.deb libgcc.deb
    get https://x/libtinfo.deb libtinfo.deb
    ;;
esac
"""
COMPILER_PINS = [
    "sdk-a-arm64.tar.gz",
    "sdk-b-arm64.tar.gz",
    "sdk-x.tar.gz",
    *(f"{n}.deb" for n in ("qemu", "libc", "libstdcxx", "libgcc", "libtinfo")),
]
COMPILER_STEP_10 = """cp "$HERE/scripts/clang-emulated" "$CSDK/bin/clang-emulated"
: > "$T/aarch64-root/etc/ld.so.cache"
"$SDK/bin/clang" -v 2>&1 | grep -F "InstalledDir: $CSDK/bin"
"$SDK/bin/clang-cpp" "$probe"
"$T/emulator/qemu-aarch64" -strace -L "$T/aarch64-root" "$real" --version
"""
COMPILER_LAUNCHER = """for v in $(env | sed -n 's/^\\(QEMU_[A-Za-z0-9_]*\\)=.*/\\1/p'); do
  unset "$v"
done
case "$(basename "$0")" in
  clang) mode="";;
  clang++) mode="--driver-mode=g++";;
  clang-cpp) mode="--driver-mode=cpp";;
esac
exec "$emu" -L "$root" -U LD_PRELOAD -U LD_LIBRARY_PATH -U LD_AUDIT -0 "$A/clang-emulated" "$@"
"""
COMPILER_TEXTS = {
    "conf": COMPILER_CONF,
    "download": COMPILER_DOWNLOAD,
    "step": COMPILER_STEP_10,
    "launcher": COMPILER_LAUNCHER,
}


def _compiler_table(**changed) -> list[str]:
    texts = {**COMPILER_TEXTS, "pins": COMPILER_PINS, **changed}
    return scan.compiler_table_errors(
        texts["conf"], texts["download"], texts["pins"], texts["step"], texts["launcher"]
    )


BAD_COMPILERS = [
    ("conf", ("A_COMPILER_SDK_DIR=sdk-a-arm64\n", ""), "line.conf: no A_COMPILER_SDK_DIR"),
    ("conf", ("PYTHON", "COMPILER_SDK_DIR=sdk-a-arm64\nPYTHON"), "line.conf: COMPILER_SDK_DIR is"),
    (
        "conf",
        ("B_COMPILER_SDK_DIR=sdk-b-arm64", "B_COMPILER_SDK_DIR=sdk-a-arm64"),
        "B compiles with another host's SDK but lacks the five emulation names",
    ),
    (
        "conf",
        ("A_COMPILER_SDK_DIR=sdk-a-arm64\n", "A_COMPILER_SDK_DIR=sdk-a-arm64\nA_EMULATOR_DEB=q\n"),
        "A and X both carry the emulation names",
    ),
    (
        "conf",
        ("X_AARCH64_LIBTINFO_DEB=libtinfo.deb\n", ""),
        "X has 4 of the five emulation names",
    ),
    (
        "conf",
        ("X_COMPILER_SDK_DIR=sdk-x", "X_COMPILER_SDK_DIR=sdk-z"),
        "X_COMPILER_SDK_DIR: sdk-z is no host's own WASI_SDK_DIR",
    ),
    ("pins", ("qemu.deb", "other.deb"), "X_EMULATOR_DEB: qemu.deb is not pinned"),
    (
        "download",
        ("    get https://x/libgcc.deb libgcc.deb\n", ""),
        "X_AARCH64_LIBGCC_DEB: libgcc.deb is not fetched in the X branch",
    ),
    (
        "download",
        (
            "sdk-b-arm64.tar.gz\n    get https://x/qemu",
            "sdk-b-arm64.tar.gz.old\n    get https://x/qemu",
        ),
        "X's branch fetches no other host's SDK (the fallback's compiler)",
    ),
    ("step", ("/clang-emulated", "/launcher"), "10_tools.sh does not name clang-emulated"),
    ("step", ("aarch64-root", "guest-root"), "10_tools.sh does not name aarch64-root"),
    ("step", ("etc/ld.so.cache", "etc/cache"), "10_tools.sh does not name ld.so.cache"),
    ("step", ("InstalledDir", "Dir"), "10_tools.sh does not name InstalledDir"),
    ("step", ("bin/clang-cpp", "bin/cpp"), "10_tools.sh does not name clang-cpp"),
    ("step", (" -strace ", " "), "10_tools.sh does not trace the guest's loader"),
    ("launcher", ("-U LD_PRELOAD ", ""), "scripts/clang-emulated does not pass -U LD_PRELOAD"),
    (
        "launcher",
        ("-U LD_LIBRARY_PATH ", ""),
        "scripts/clang-emulated does not pass -U LD_LIBRARY_PATH",
    ),
    ("launcher", ("-U LD_AUDIT ", ""), "scripts/clang-emulated does not pass -U LD_AUDIT"),
    ("launcher", ('unset "$v"', ":"), "scripts/clang-emulated does not unset the QEMU_"),
    (
        "launcher",
        ('  clang-cpp) mode="--driver-mode=cpp";;\n', ""),
        "scripts/clang-emulated does not map clang-cpp to --driver-mode=cpp",
    ),
    (
        "launcher",
        ("--driver-mode=g++", "--driver-mode=cpp"),
        "scripts/clang-emulated does not map clang++ to --driver-mode=g++",
    ),
    (
        "launcher",
        ('  clang) mode="";;', '  clang) mode="--driver-mode=gcc";;'),
        "scripts/clang-emulated does not map clang to no mode",
    ),
]


def test_compiler_table_passes_a_whole_table() -> None:
    assert _compiler_table() == []


def test_compiler_table_passes_with_the_switch_thrown() -> None:
    """X compiling with B's SDK under the emulator, the five names present,
    is the fallback's legal second position."""
    thrown = COMPILER_CONF.replace("X_COMPILER_SDK_DIR=sdk-x", "X_COMPILER_SDK_DIR=sdk-b-arm64")
    assert _compiler_table(conf=thrown) == []


def test_compiler_table_needs_one_fallback() -> None:
    gone = "".join(line + "\n" for line in COMPILER_CONF.splitlines() if "_DEB=" not in line)
    errors = _compiler_table(conf=gone)
    assert errors == ["no host key carries the emulation names (the fallback is gone)"], errors


@pytest.mark.parametrize(
    ("where", "change", "error"), BAD_COMPILERS, ids=[e for *_, e in BAD_COMPILERS]
)
def test_compiler_table_names_each_breach(where, change, error) -> None:
    old, new = change
    if where == "pins":
        errors = _compiler_table(pins=[new if p == old else p for p in COMPILER_PINS])
    else:
        assert old in COMPILER_TEXTS[where], old  # every occurrence is changed
        errors = _compiler_table(**{where: COMPILER_TEXTS[where].replace(old, new)})
    assert errors and errors[0].startswith(error), errors


def test_compiler_table_needs_the_launcher_and_reads_code_not_comments(work) -> None:
    assert _compiler_table(launcher=None) == ["scripts/clang-emulated is missing"]
    commented = "".join(f"# {line}\n" for line in COMPILER_STEP_10.splitlines())
    step = write(work, "10_tools.sh", "set -eu\n" + commented)
    assert scan.code_text(step) == "set -eu"
    assert scan.code_text(work / "missing") is None
    errors = _compiler_table(step=scan.code_text(step))
    assert errors[0] == "10_tools.sh does not name clang-emulated", errors


def test_a_name_bound_twice_at_module_level_is_found(work) -> None:
    cases = {
        "tests/checks/a.py": 'A = "one"\n\ndef f():\n    pass\n\nA = "two"\n',
        "tests/checks/b.py": "def f():\n    pass\n\ndef f():\n    pass\n",
        "tests/checks/c.py": "def f():\n    pass\n\nclass f:\n    pass\n",
        "tests/checks/d.py": "script = 1\nscript = 2\n",
        "tests/checks/e.py": "A, B = 1, 2\n*C, A = [3, 4]\n",
        "tests/checks/f.py": "import os as A\nA = 1\n",
        "tests/checks/g.py": "x: int = 1\nx: int = 2\n",
    }
    files = [write(work, name, text) for name, text in cases.items()]
    hits = [h.split(":")[0] for h in scan.duplicate_name_hits(files, work)]
    assert hits == sorted(cases)


def test_what_may_be_bound_twice(work) -> None:
    files = [
        write(work, "tests/checks/a.py", "A = 1\n\ndef f():\n    A = 2\n    return A\n"),
        write(work, "tests/jobs/b.py", "blob = 1\nblob = blob + 1\nimport os\nimport os\n"),
        write(work, "tests/checks/c.py", "A = 1\nA += 1\n"),
        write(work, "tests/checks/d.py", "if X:\n    A = 1\nelse:\n    A = 2\n"),
        write(
            work,
            "tests/checks/e.py",
            "from typing import overload\n@overload\ndef f(x: int) -> int: ...\n"
            "@overload\ndef f(x: str) -> str: ...\ndef f(x): return x\n",
        ),
    ]
    assert scan.duplicate_name_hits(files, work) == []
    job = write(work, "tests/jobs/z.py", "LIMIT = 1\nLIMIT = 2\n")  # a constant, even in a job
    assert scan.duplicate_name_hits([job], work) == ["tests/jobs/z.py:2: LIMIT (first bound at 1)"]


# The process's state has one owner: no lock and no mutable at module or class level elsewhere.

LOCKS_MODULE = """\
import threading
from threading import Condition

a = threading.Lock()
b: threading.RLock = threading.RLock()
c = Condition()


class Ticker:
    _cond = threading.Condition()
    _count = 0  # an int is not a lock

    def __init__(self):
        self.lock = threading.Lock()  # an instance attribute: not at class level


def f():
    guard = threading.Lock()  # inside a function: not at module level
    return guard
"""

MUTABLES_MODULE = """\
import collections, itertools, queue, threading, weakref

__all__ = ["a"]
TABLE = {"k": 1}  # an upper-case display is a table that is only read
NAMES = ["a", "b"]
KINDS = {"x", "y"}
a = {}
b = []
c = set()
d = {k: 1 for k in "ab"}
e = [k for k in "ab"]
f = {k for k in "ab"}
g = dict()
h = list()
i = bytearray()
j = collections.deque()
k = collections.defaultdict(int)
l = collections.OrderedDict()
m = weakref.WeakSet()
n = weakref.WeakValueDictionary()
o = weakref.WeakKeyDictionary()
p = queue.SimpleQueue()
q = queue.Queue()
r = itertools.count(1)
s = threading.local()
t, u = [], {}
v: dict[str, int] = {}
w: dict[str, int]
PAIR = (1, 2)
FROZEN = frozenset({1})
SENTINEL = object()
UPPER_CALL = dict()  # an upper-case call is still a mutable: only a display is a table


class Record:
    _fields_ = [("x", int)]  # a ctypes declaration, read once
    table = {}


def g():
    cache = {}
    return cache
"""


def test_a_lock_at_module_or_class_level_is_found(work) -> None:
    p = write(work, "src/wasi_python/_mod.py", LOCKS_MODULE)
    assert scan.module_lock_hits([p], work) == [
        "src/wasi_python/_mod.py:4: a (Lock)",
        "src/wasi_python/_mod.py:5: b (RLock)",
        "src/wasi_python/_mod.py:6: c (Condition)",
        "src/wasi_python/_mod.py:10: Ticker._cond (Condition)",
    ]
    assert scan.module_lock_hits([write(work, "src/notes.txt", "x = Lock()\n")], work) == []


def test_a_mutable_at_module_or_class_level_is_found_and_the_exceptions_are_not(work) -> None:
    p = write(work, "src/wasi_python/_mod.py", MUTABLES_MODULE)
    hits = scan.module_mutable_hits([p], work)
    names = [h.split(": ", 1)[1] for h in hits]
    assert names == [
        "a (Dict)",
        "b (List)",
        "c (set)",
        "d (DictComp)",
        "e (ListComp)",
        "f (SetComp)",
        "g (dict)",
        "h (list)",
        "i (bytearray)",
        "j (deque)",
        "k (defaultdict)",
        "l (OrderedDict)",
        "m (WeakSet)",
        "n (WeakValueDictionary)",
        "o (WeakKeyDictionary)",
        "p (SimpleQueue)",
        "q (Queue)",
        "r (count)",
        "s (local)",
        "t (List)",
        "u (Dict)",
        "v (Dict)",
        "UPPER_CALL (dict)",
        "Record.table (Dict)",
    ], hits
    assert hits[0] == "src/wasi_python/_mod.py:7: a (Dict)"


# Only the engine seam touches wasmtime-py's private API, and the debt is documented.
# Every fixture line below is built by concatenation, so this file is not a hit of the rule.

FFI = "wasmtime." + "_ffi"  # the private module's dotted name, never spelled whole here


def test_private_engine_hits_each_alternation_once_and_the_exempt_files_not(work) -> None:
    lines = [
        "from wasmtime import Store, _" + "ffi",
        "import wasmtime." + "_bindings",
        "context = caller." + "_context()",
        "handle = exports[name]." + "_func",
        "raised = Trap." + "_from" + "_ptr(trap)",
        "address = store." + "ptr()",
        "copy = self." + "_context()",  # the tool host's own method, not wasmtime-py's
        "sym = '_GLOBAL__sub_I_highs_bindings.cpp'",  # no `wasmtime.` prefix
        "x = 1",
    ]
    write(work, "src/wasi_python/runner.py", "\n".join(lines) + "\n")
    write(work, "src/wasi_python/_wasmtime_ffi.py", lines[0] + "\n")
    write(work, "tests/unit/test_wasmtime_ffi.py", lines[1] + "\n")
    write(work, "tests/harness/other.txt", lines[2] + "\n")  # not a .py file
    exempt = (scan.ENGINE_SEAM, scan.ENGINE_SEAM_UNIT)
    hits = scan.private_engine_hits(work, ["src", "tests"], exempt)
    assert hits == [f"src/wasi_python/runner.py:{n}: {lines[n - 1]}" for n in range(1, 7)]
    own = ["tests/harness/scan.py", "tests/unit/test_scan.py"]
    real = scan.private_engine_hits(paths.PROJECT, own, ())
    assert real == [], real  # the rule's own files avoid the rule


ADAPTER = f'''"""The seam.

- `{FFI}.alpha` -> `Store.alpha`
- `wasmtime.Store.beta` -> a public identity
- `{FFI}.gamma` (optional) -> `Config.gamma`
"""

NEEDED: tuple[tuple[str, str], ...] = (("{FFI}", "alpha"), ("wasmtime.Store", "beta"))
OPTIONAL: tuple[tuple[str, str], ...] = (("{FFI}", "gamma"),)
'''

SHEET = f"""# A sheet

## The facts

| not | a binding row under this heading |
|---|---|
| `{FFI}.elsewhere` | not under the table's heading |

## The bindings

| binding | C API function |
|---|---|
| `{FFI}.alpha` | `alpha` |
| `wasmtime.Store.beta` | `beta` |
| `{FFI}.gamma` (optional) | `gamma` |

## Landed

| `{FFI}.old` | landed, so not a row of the table |
"""


def test_private_api_debt_agrees_and_names_each_drift(work) -> None:
    adapter = write(work, "src/wasi_python/_wasmtime_ffi.py", ADAPTER)
    sheet = write(work, "facts.md", SHEET)
    assert scan.private_api_debt_errors(adapter, sheet) == []
    assert scan.sheet_bindings(SHEET) == [f"{FFI}.alpha", "wasmtime.Store.beta", f"{FFI}.gamma"]
    short = write(work, "short.md", SHEET.replace("| `wasmtime.Store.beta` | `beta` |\n", ""))
    assert scan.private_api_debt_errors(adapter, short) == [
        "wasmtime.Store.beta: no row of the sheet's table"
    ]
    extra = write(work, "extra.md", SHEET.replace("## Landed", f"| `{FFI}.delta` | d |\n## Landed"))
    assert scan.private_api_debt_errors(adapter, extra) == [
        f"{FFI}.delta: a row naming no entry of NEEDED or OPTIONAL"
    ]
    quiet = write(work, "quiet.py", ADAPTER.replace(f"- `{FFI}.alpha` -> `Store.alpha`\n", ""))
    assert scan.private_api_debt_errors(quiet, sheet) == [
        f"{FFI}.alpha: not named in the adapter's docstring"
    ]
    computed = write(work, "computed.py", ADAPTER.replace(f'(("{FFI}", "gamma"),)', "tuple(x)"))
    assert scan.private_api_debt_errors(computed, sheet) == [
        "computed.py: OPTIONAL is not a tuple literal",
        f"{FFI}.gamma: a row naming no entry of NEEDED or OPTIONAL",
    ]
    assert scan.private_api_debt_errors(work / "none.py", sheet) == ["none.py does not exist"]


# Every compile contracts nothing.
def test_fp_override_names_the_family_as_whole_tokens() -> None:
    assert scan.fp_override("-ffp-contract=off") is None
    for tok in (
        "-ffp-contract=on",
        "-ffp-contract=fast",
        "-ffp-model=precise",
        "-ffast-math",
        "-Ofast",
        "-funsafe-math-optimizations",
        "--no-default-config",
        "--config",
        "--config=other.cfg",
    ):
        assert scan.fp_override(tok) == tok, tok
    for tok in (
        "-O3",
        "-ffp-contract",
        "--configure",
        "-Ofastest",
        "config",
        "--no-default-configs",
    ):
        assert scan.fp_override(tok) is None, tok
    assert scan.fp_hits("clang -O3 '-ffp-model=precise' -c x.c") == ["-ffp-model=precise"]
    assert scan.fp_hits("wasmtime run --dir a::/ --config x.toml") == ["--config"]
    # A flag inside a quoted multi-flag string, or in NAME=-flag.
    eh = (
        'CXX_EH="-fwasm-exceptions -mllvm -wasm-use-legacy-eh=false'
        ' -fexceptions -ffp-model=precise"'
    )
    assert scan.fp_hits(eh) == ["-ffp-model=precise"]
    assert scan.fp_hits("CFLAGS=-ffast-math") == ["-ffast-math"]
    assert scan.fp_hits('SQLITE_OPTS="-DSQLITE_THREADSAFE=0 -DSQLITE_MAX_MMAP_SIZE=0"') == []
    assert scan.fp_hits("clean $CC -O2 -D_FILE_OFFSET_BITS=64 -c a.c") == []


MAKEFILE = """CC=\t\t/t/wasi-sdk/bin/clang
CFLAGS_NODIST=\t-std=c11 -fvisibility=hidden
PY_STDMODULE_CFLAGS= $(PY_CORE_CFLAGS)
HOSTRUNNER= /t/wasmtime run --argv0 /x/python.wasm --dir /x::/ --config /x/wasmtime.toml
PYTHON_FOR_BUILD=_PYTHON_HOSTRUNNER='/t/wasmtime run --config /x/wasmtime.toml' /x/python.exe
MODULE__SQLITE3_CFLAGS=-I$(srcdir)/Modules/_sqlite
all:
\t$(CC) $(CFLAGS) -c a.c -o a.o
\t/t/wasmtime run --config /x/wasmtime.toml ./python.wasm
"""


def test_fp_makefile_scan_reads_compiler_lines_and_flag_variables_only() -> None:
    hits, read = scan.fp_makefile_hits(MAKEFILE)
    assert hits == [] and read == 5, (
        hits,
        read,
    )  # CC, CFLAGS_NODIST, PY_STDMODULE_CFLAGS, MODULE_, $(CC)
    hits, _ = scan.fp_makefile_hits(MAKEFILE.replace("-std=c11", "-std=c11 -ffast-math"))
    assert hits == ["CFLAGS_NODIST: -ffast-math"], hits
    hits, _ = scan.fp_makefile_hits(MAKEFILE.replace("$(CFLAGS) -c", "$(CFLAGS) --config x.cfg -c"))
    assert hits == ["recipe line: --config"], hits
    joined = MAKEFILE.replace("-fvisibility=hidden", "\\\n\t-fvisibility=hidden -ffp-contract=on")
    hits, _ = scan.fp_makefile_hits(joined)
    assert hits == ["CFLAGS_NODIST: -ffp-contract=on"], hits
    hits, read = scan.fp_command_file_hits(
        "/t/bin/clang --target=wasm32-wasip1 -O3 -c a.c\nwasmtime run --config x\n"
    )
    assert hits == [] and read == 1
    # Automake's COMPILE variable runs the compiler by its value.
    automake = (
        "COMPILE = $(CC) $(DEFS) $(DEFAULT_INCLUDES) $(AM_CFLAGS) $(CFLAGS)\n"
        "all:\n\t$(AM_V_CC)$(COMPILE) -c -o a.o a.c\n"
    )
    hits, read = scan.fp_makefile_hits(automake)
    assert hits == [] and read == 1, (hits, read)  # COMPILE by its value; the recipe line is not
    hits, _ = scan.fp_makefile_hits(automake.replace("$(DEFS)", "$(DEFS) -Ofast"))
    assert hits == ["COMPILE: -Ofast"], hits


def test_fp_record_scan_requires_every_listed_record_and_lists_every_record(work) -> None:
    build = work / "build"
    record = (
        '[{"directory": "/b", "command": "/t/bin/clang -O3 -c a.c -o a.o", '
        '"file": "a.c", "output": "a.o"}]'
    )
    for name in scan.MESON_BUILDS:
        write(build, f"{name}/compile_commands.json", record)
    for rel in scan.AUTOCONF_MAKEFILES:
        write(build, rel, MAKEFILE)
    write(build, "Python-3.15.0/cross-build/wasm32-wasip1/Makefile", MAKEFILE)
    write(build, "link/make-n.txt", "/t/bin/clang -O3 -c a.c -o a.o\n")
    write(
        build,
        "link/reactor-commands.txt",
        "/t/bin/clang -O3 -c r.c -o r.o\n/t/bin/clang -o python.wasm r.o\n",
    )
    errors, read = scan.fp_record_errors(work)
    assert errors == [], errors
    assert len(read) == len(scan.MESON_BUILDS) + len(scan.AUTOCONF_MAKEFILES) + 1 + len(
        scan.LINK_RECORDS
    )
    assert read[0] == "cairo-build/compile_commands.json: 1 commands"  # the first, sorted
    # A listed record missing; an unlisted record present; a banned option on one command.
    (build / "pandas-build" / "compile_commands.json").unlink()
    errors, _ = scan.fp_record_errors(work)
    assert errors == ["pandas-build/compile_commands.json is missing (listed in MESON_BUILDS)"], (
        errors
    )
    write(build, "pandas-build/compile_commands.json", record)
    write(build, "extra-build/compile_commands.json", record)
    errors, _ = scan.fp_record_errors(work)
    assert errors == ["extra-build/compile_commands.json is not listed in MESON_BUILDS"], errors
    (build / "extra-build" / "compile_commands.json").unlink()
    write(
        build, "numpy-build/compile_commands.json", record.replace("-O3", "-O3 -ffp-model=precise")
    )
    errors, _ = scan.fp_record_errors(work)
    assert errors == ["numpy-build: a.c: -ffp-model=precise"], errors
    write(build, "numpy-build/compile_commands.json", record)
    write(build, "link/make-n.txt", "/t/bin/clang -O3 -Ofast -c a.c -o a.o\n")
    errors, _ = scan.fp_record_errors(work)
    assert errors == ["link/make-n.txt: -Ofast"], errors


def test_fp_record_scan_without_any_record(work) -> None:
    errors, read = scan.fp_record_errors(work)
    assert errors == ["no compile record under build/ (build first)"] and read == []


def test_fp_pragmas_are_found_in_source_trees(work) -> None:
    tree = work / "build" / "lib-1.0"
    write(tree, "a.c", "double f(double a, double b, double c) { return a * b + c; }\n")
    write(tree, "b.c", "#pragma STDC FP_CONTRACT ON\ndouble g(void) { return 0; }\n")
    write(tree, "c.cpp", "#pragma clang fp contract(fast)\n")
    write(tree, "d.c", "#pragma clang fp contract(off)\n#pragma STDC FP_CONTRACT OFF\n")
    write(tree, "e.txt", "#pragma STDC FP_CONTRACT ON\n")
    hits = scan.fp_pragma_hits([tree])
    assert hits == [
        "lib-1.0/b.c: a pragma turns contraction on",
        "lib-1.0/c.cpp: a pragma turns contraction on",
    ], hits
    # The project's own C under recipes/, force-included headers too.
    recipes = work / "recipes"
    write(recipes, "npy_rename.h", "#define npy_x wp_npy_x\n#pragma clang fp contract(fast)\n")
    write(recipes, "reactor_main.c", "#pragma STDC FP_CONTRACT ON\nint main(void) { return 0; }\n")
    write(recipes, "patches/numpy-2.5.2/0001.patch", "+#pragma STDC FP_CONTRACT ON\n")  # not C
    hits = scan.fp_pragma_hits([recipes])
    assert hits == [
        "recipes/npy_rename.h: a pragma turns contraction on",
        "recipes/reactor_main.c: a pragma turns contraction on",
    ], hits


def test_fp_cc1_line_must_carry_off_once_and_nothing_else() -> None:
    good = (
        'clang version 22\n "/t/bin/clang-22" "-cc1" "-triple" "wasm32" '
        '"-ffp-contract=off" "-O3" "x.c"\n'
    )
    assert scan.fp_cc1_errors("clang", good) == []
    assert scan.fp_cc1_errors(
        "clang", good.replace('"-ffp-contract=off"', '"-ffp-contract=on"')
    ) == ["clang -###: the -cc1 line carries ['-ffp-contract=on'], not -ffp-contract=off once"]
    doubled = good.replace('"-O3"', '"-O3" "-ffp-contract=off"')
    assert scan.fp_cc1_errors("clang", doubled)[0].startswith(
        "clang -###: the -cc1 line carries ['-ffp-contract=off', '-ffp-contract=off']"
    )
    after = good.replace('"-O3"', '"-O3" "-ffp-contract=fast"')
    assert scan.fp_cc1_errors("clang++", after)[0].startswith(
        "clang++ -###: the -cc1 line carries ['-ffp-contract=off', '-ffp-contract=fast']"
    )
    assert scan.fp_cc1_errors("clang", "clang version 22\n") == ["clang -###: no -cc1 line"]


STEP_10_FP = """printf '%s\\n' "-ffp-contract=off" >> "$1/bin/clang.cfg"
printf '%s\\n' "-ffp-contract=off" >> "$1/bin/clang++.cfg"
"$SDK/bin/clang" --target=wasm32-wasip1 -### -c "$G/fp-probe.c" > "$G/fp-clang.txt" 2>&1
grep -F -- '"-cc1"' "$G/fp-clang.txt"
"""


def test_fp_recipe_scan_reads_step_10_and_forbids_the_family_elsewhere() -> None:
    assert (
        scan.fp_recipe_errors(
            STEP_10_FP, {"scripts/wasi-cc": "exec clang --target=wasm32-wasip1 -O3\n"}
        )
        == []
    )
    assert scan.fp_recipe_errors(None, {}) == ["scripts/steps/10_tools.sh is missing"]
    errors = scan.fp_recipe_errors(STEP_10_FP.replace("clang++.cfg", "clangxx.cfg"), {})
    assert errors == ["10_tools.sh does not name clang++.cfg"], errors
    errors = scan.fp_recipe_errors(STEP_10_FP.replace("-###", "-v"), {})
    assert errors == ["10_tools.sh does not name -###"], errors
    errors = scan.fp_recipe_errors(
        STEP_10_FP, {"recipes/x.cross": "c_args = ['-O3', '-ffast-math']\n"}
    )
    assert errors == ["recipes/x.cross:1: -ffast-math"], errors
    errors = scan.fp_recipe_errors(
        STEP_10_FP, {"scripts/steps/30_zlib.sh": 'CFLAGS="-O2 -ffp-contract=off"\n'}
    )
    assert errors == ["scripts/steps/30_zlib.sh:1: sets -ffp-contract outside step 10"], errors
    # Step 55's quoted C++ flags, and NAME=-flag.
    planted = {
        "scripts/steps/55_matplotlib.sh": (
            'CXX_EH="-fwasm-exceptions -mllvm -wasm-use-legacy-eh=false'
            ' -fexceptions -ffp-model=precise"\n'
        ),
        "scripts/steps/35_stdlib_libs.sh": "CFLAGS=-ffast-math\n",
    }
    errors = scan.fp_recipe_errors(STEP_10_FP, planted)
    assert errors == [
        "scripts/steps/35_stdlib_libs.sh:1: -ffast-math",
        "scripts/steps/55_matplotlib.sh:1: -ffp-model=precise",
    ], errors


# The build runs only the pinned host Python.
SHIMS = scan.shim_names("3.15.0")
COMMON_079 = 'export PATH="$T/host-python:$T/pylib/bin:$T/$WASMTIME_DIR:$PATH"\n'
STEP_10_079 = (
    'printf \'#!/bin/sh\\nexec "%s" "$@"\\n\' "$HOSTPY" > "$T/host-python/python3"\n'
    '[ "$(command -v python3)" = "$T/host-python/python3" ] || die x\n'
    "/usr/bin/env python3 -c 'import sys; print(sys.prefix)'\n"
    'echo "host python: python3 is $a, Python $v, prefix $p; behind it python2 is $b"\n'
)
BUILD_079 = (
    "P_NOPY=$HERE/build/no-host-python\n"
    "P_UNPINNED=$HERE/build/logs/unpinned-python.log\n"
    'ln -s "$HERE/scripts/refuse-python" "$P_NOPY/$1"\n'
    'for p_file in "$p_dir"/python* "$p_dir"/pypy* "$p_dir"/pip* "$p_dir"/pydoc* "$p_dir"/idle*;'
    " do :; done\n"
    "for p_name in python python2 python2.7 python3; do :; done\n"
    'export PATH="$P_NOPY:$P_KEPT"\n'
)
REFUSER_079 = (
    "#!/bin/sh\n"
    'name=$(basename "$0")\n'
    'dir=$(dirname "$0")\n'
    'if [ "$(basename "$dir")" = no-host-python ]; then\n'
    '  printf \'%s\\n\' "$0 $*" >> "$dir/../logs/unpinned-python.log"\n'
    "fi\n"
    'echo "ERROR: an unpinned $name was run" >&2\n'
    "exit 1\n"
)


def _recipe_079(work: Path, **over: str) -> Path:
    files = {
        "scripts/steps/common.sh": COMMON_079,
        "scripts/steps/10_tools.sh": STEP_10_079,
        "scripts/build.sh": BUILD_079,
        "scripts/refuse-python": REFUSER_079,
        **over,
    }
    for rel, text in files.items():
        if text is not None:
            write(work, rel, text)
    return work


def test_host_python_recipe_holds_and_each_part_is_missed(work) -> None:
    assert scan.host_python_recipe_errors(_recipe_079(work)) == []
    errors = scan.host_python_recipe_errors(
        _recipe_079(work, **{"scripts/steps/common.sh": 'export PATH="$T/pylib/bin:$PATH"\n'})
    )
    assert errors == ["common.sh does not put $T/host-python first on PATH"], errors
    errors = scan.host_python_recipe_errors(
        _recipe_079(work, **{"scripts/build.sh": BUILD_079.replace("no-host-python", "nopy")})
    )
    assert errors == ["build.sh does not name build/no-host-python"], errors
    errors = scan.host_python_recipe_errors(
        _recipe_079(work, **{"scripts/build.sh": BUILD_079.replace(' "$p_dir"/idle*', "")})
    )
    assert errors == ['build.sh does not name "$p_dir"/idle*'], errors
    # A stand-in that takes its log from the environment is refused.
    from_env = REFUSER_079.replace('"$dir/../logs/unpinned-python.log"', '"$UNPINNED_PYTHON_LOG"')
    errors = scan.host_python_recipe_errors(
        _recipe_079(work, **{"scripts/refuse-python": from_env + "# unpinned-python.log\n"})
    )
    assert any("reads UNPINNED_PYTHON_LOG" in e for e in errors), errors
    errors = scan.host_python_recipe_errors(
        _recipe_079(work, **{"scripts/steps/10_tools.sh": STEP_10_079.replace("behind it", "and")})
    )
    assert errors == ["10_tools.sh does not name behind it python2 is"], errors


def test_program_word_reads_env_meson_shells_and_shebangs(work) -> None:
    root = work.resolve()
    pinned = f"{root}/build/tools/python/bin/python3"
    shim = f"{root}/build/tools/host-python/python3"
    cross = f"{root}/scripts/python-wasi-cross"
    env_script = write(work, "src/gen.py", "#!/usr/bin/env python3\nprint(1)\n")
    env_script.chmod(0o755)
    abs_script = write(work, "src/old.py", "#!/usr/bin/python3\nprint(1)\n")
    env_i_script = write(work, "src/clean.py", "#!/usr/bin/env -i python3\nprint(1)\n")
    hostpy_script = write(work, "build/tools/pylib/bin/meson", f"#!{pinned}\n")

    def problem(cmd: str) -> str | None:
        return scan.program_problem(scan._tokens(cmd), root, SHIMS, root)

    for good in (
        f"{env_script} a b",
        f"{shim} x.py",
        f"{pinned} x.py",
        f"{cross} --version",
        f"env PYTHONPATH={root}/numpy/_core {cross} -m code_generators.generate_umath",
        f"{hostpy_script} --internal regenerate",
        "cython -3 x.pyx",
        "python3 x.py",
        "rm -f x",
        "-x c -E -dM -",
    ):
        assert problem(good) is None, good
    for bad, says in (
        ("/opt/homebrew/bin/python3 x.py", "/opt/homebrew/bin/python3 is not a pinned"),
        ("env PYTHONPATH=x /usr/bin/python3 y.py", "/usr/bin/python3 is not a pinned"),
        # env's options by their grammar.
        ("env -u FOO /usr/bin/python3 y.py", "/usr/bin/python3 is not a pinned"),
        ("env -P /usr/local/bin python3 y.py", "`env -P` does not search"),
        ("env -i python3 y.py", "`env -i` does not search"),
        ("env - python3 y.py", "`env -` does not search"),
        ("env --unset=PATH python3", "`env --unset=PATH` does not search"),
        ("env -u PATH python3", "`env -u PATH` does not search"),
        ("env PATH=/usr/bin python3", "`env PATH=/usr/bin` does not search"),
        ("env -v python3", "`env -v` is an option the judge does not read"),
        ("sh -c '/usr/bin/python3 y.py'", "`sh -c` runs a string"),
        (f"{hostpy_script} --internal exe --unpickle x.dat", "--unpickle` hides"),
        (f"{hostpy_script} --internal exe -- /usr/bin/python3 y", "/usr/bin/python3 is not"),
        (f"{abs_script} a", "old.py's shebang: /usr/bin/python3 is not a pinned"),
        (f"{env_i_script} a", "clean.py's shebang: `env -i` does not search"),
        ("python3.14 -V", "`python3.14` is no shim name"),
    ):
        got = problem(bad)
        assert got is not None and says in got, (bad, got)


def test_host_python_records_are_read_and_each_breach_named(work) -> None:
    root = work.resolve()
    line = {"PYTHON_VERSION": "3.15.0", "WASMTIME_DIR": "wasmtime-v49"}
    shim = f"{root}/build/tools/host-python/python3"
    steps = {
        "common.sh": 'B="$HERE/build"\nT="$B/tools"\n' + COMMON_079,
        "57_scipy.sh": 'TOOLS="$B/scipy-tools"\nexport PATH="$TOOLS/bin:$PATH"\n',
    }
    write(
        work,
        "build/freetype-build/meson-logs/meson-log.txt",
        f"Program python3 found: YES ({shim})\nRunning command: {shim} x.py\n",
    )
    write(
        work, "build/freetype-build/build.ninja", f" COMMAND = {shim} y.py\n command = $COMMAND\n"
    )
    write(
        work,
        "build/Python-3.15.0/cross-build/aarch64-apple-darwin/config.log",
        f"configure:3876: found {root}/build/tools/host-python/python3.15\n",
    )
    write(work, "build/scipy-tools/bin/f2py", "#!/bin/sh\n")
    write(work, "build/tools/wasmtime-v49/wasmtime", "")
    gate = (
        "host python: python3 is build/tools/host-python/python3, Python 3.15.0, prefix "
        "build/tools/python; behind it python2 is build/no-host-python/python2\n"
    )
    write(work, "build/logs/10_tools.log", gate)
    errors, read = scan.host_python_record_errors(root, line, steps)
    assert errors == [], errors
    assert "freetype-build/build.ninja: 1 commands" in read, read
    # Each breach, named.
    write(
        work,
        "build/freetype-build/meson-logs/meson-log.txt",
        "Program python3 found: YES (/usr/bin/python3)\n"
        "Program python3 found: YES (/opt/x/bin/py)\n",
    )
    write(work, "build/freetype-build/build.ninja", " COMMAND = /opt/homebrew/bin/python3 x.py\n")
    write(
        work,
        "build/xz-build/config.log",
        "configure:3876: found /Users/x/.local/bin/python3.14\n",
    )
    write(work, "build/lane-047/xz-build/config.log", "configure:1: found /usr/bin/python3\n")
    write(work, "build/scipy-tools/bin/python3", "#!/bin/sh\n")
    write(work, "build/logs/10_tools.log", gate.replace("build/no-host-python/python2", "none"))
    write(work, "build/logs/unpinned-python.log", "x\n")
    unresolved = {**steps, "58_x.sh": 'export PATH="$NOWHERE/bin:$PATH"\n'}
    errors, _ = scan.host_python_record_errors(root, line, unresolved)
    joined = "\n".join(errors)
    for says in (
        "meson-log.txt:1: Program python3: /usr/bin/python3 is not a pinned interpreter",
        "meson-log.txt:2: Program python3 found /opt/x/bin/py, not a pinned interpreter",
        "build.ninja:1: /opt/homebrew/bin/python3 is not a pinned interpreter",
        "xz-build/config.log:1: found /Users/x/.local/bin/python3.14",
        "57_scipy.sh: "
        + f"{root}/build/scipy-tools/bin sits ahead of the stand-in and holds python3",
        "58_x.sh: PATH folder $NOWHERE/bin cannot be resolved",
        "behind the shim python2 is none, not the stand-in",
        "build/logs/unpinned-python.log exists",
    ):
        assert says in joined, (says, errors)
    assert "lane-047" not in joined, errors  # the lane's copies are skipped (direct children only)
    assert len(errors) == 8, errors


def test_config_log_skips_only_direct_children_of_build(work) -> None:
    write(work, "build/harness/config.log", "")
    write(work, "build/harness-tmp/a/config.log", "")
    write(work, "build/xz-build/harness/config.log", "")
    got = [str(p.relative_to(work)) for p in scan.config_logs(work / "build")]
    assert got == ["build/xz-build/harness/config.log"], got


def test_ninja_reader_skips_only_command_and_names_other_variables(work) -> None:
    # Only meson's `$COMMAND` indirection is skipped.
    root = work.resolve()
    text = (
        "rule CUSTOM_COMMAND\n command = $COMMAND\n"
        "rule ODD\n command = $PY gen.py\n"
        "build out: ODD in\n PY = /usr/bin/python3\n"
    )
    hits, read = scan.ninja_hits(text, root, SHIMS, root)
    assert hits == ["4: $PY is a ninja variable the judge does not read"], hits
    assert read == 1


def test_step_folder_with_a_command_substitution_is_unresolved(work) -> None:
    # `$(` and backticks are never resolved, so never skipped.
    root = work.resolve()
    steps = {
        "common.sh": 'B="$HERE/build"\n',
        "99_odd.sh": 'export PATH="$(pwd)/x:$PATH"\nPATH=`pwd`/y:$PATH\n',
    }
    folders, unresolved = scan.step_path_folders(steps, root, {})
    assert folders == [], folders
    assert unresolved == [
        "99_odd.sh: PATH folder $(pwd)/x cannot be resolved",
        "99_odd.sh: PATH folder `pwd`/y cannot be resolved",
    ], unresolved


# --------------------------------------------------------------------------------------------- The
# release judges in parallel shards (acceptance 5). The good workflow is the real one; each variant
# breaks one rule of release_shard_errors, or one of the signing ties' widened rules.

REAL_WORKFLOW = (
    paths.RELEASE_WORKFLOW_FILE.read_text() if paths.RELEASE_WORKFLOW_FILE.is_file() else ""
)
WASM_STEP = (
    "      - name: The SHA-256 of python.wasm, handed to the gather\n"
    "        id: wasm\n"
    '        run: echo "sha256=$(shasum -a 256 build/artifacts/python.wasm | cut -c1-64)" >> '
    '"$GITHUB_OUTPUT"\n'
)
ASSETS_IN_GATHER = f"""      - uses: actions/download-artifact@{PIN} # v8.0.2
        with:
          artifact-ids: ${{{{ needs.build.outputs.assets-id }}}}
          path: release-assets
          digest-mismatch: error
      - name: The gather
"""
# The build job runs no shard; the build shard is the x86-64 rebuild's.
REC_IN_BUILD = (
    "      - name: The build shard\n"
    "        run: uv run pytest -p no:cacheprovider --shard=build --progress-latest x\n"
)
LINUX_MATRIX = "        shard: ${{ fromJSON(needs.plan.outputs.linux) }}\n"
WINDOWS_DOWNLOAD = (
    "        if: needs.plan.outputs.windows != '[]'\n"
    "        with:\n"
    "          pattern: record-windows-*\n"
)


def _shard_errors(text: str) -> list[str]:
    from harness import shards

    return scan.release_shard_errors(text, shards.load())


def test_the_real_workflow_passes_every_release_scan() -> None:
    needs.need("release workflow")
    assert _shard_errors(REAL_WORKFLOW) == []
    assert _binding(REAL_WORKFLOW) == []
    assert scan.release_attestation_errors(REAL_WORKFLOW) == []
    assert scan.rebuild_gate_errors(REAL_WORKFLOW) == []
    assert scan.action_pin_errors(REAL_WORKFLOW) == []
    assert scan.checkout_ref_errors(REAL_WORKFLOW) == []
    assert scan.ci_status_errors(REAL_WORKFLOW) == []


def _without_wasm_then_late(text: str) -> str:
    text = text.replace(WASM_STEP, "", 1)
    late = "      - name: Keep the build logs when something fails\n"
    return text.replace(late, WASM_STEP + late, 1)


# The set's own SHA256SUMS, hashed before the upload, for the gather.
SET_SUMS_STEP = (
    "      - name: The SHA-256 of the set's own SHA256SUMS, handed to the gather\n"
    "        id: set-sums\n"
    '        run: echo "sha256=$(shasum -a 256 build/artifacts/SHA256SUMS | cut -c1-64)" >> '
    '"$GITHUB_OUTPUT"\n'
)


def _without_set_sums_then_late(text: str) -> str:
    assert SET_SUMS_STEP in text
    text = text.replace(SET_SUMS_STEP, "", 1)
    late = "      - name: Keep the build logs when something fails\n"
    return text.replace(late, SET_SUMS_STEP + late, 1)


BAD_SHARDS = [
    # A matrix not the plan's output for the job's own system, or written by hand.
    (
        "judge-linux",
        LINUX_MATRIX,
        "        shard: ${{ fromJSON(needs.plan.outputs.macos) }}\n",
        "rule 2: judge-linux",
    ),
    (
        "judge-linux",
        LINUX_MATRIX,
        "        shard: [own-rest, upstream-frame]\n",
        "rule 2: judge-linux",
    ),
    (
        "judge-linux",
        LINUX_MATRIX,
        "        shard: [own-rest, upstream-frame]\n",
        "rule 13: the workflow names the shard own-rest",
    ),
    (
        "judge-macos",
        "    if: needs.plan.outputs.macos != '[]'\n",
        "    if: needs.plan.outputs.linux != '[]'\n",
        "rule 11: judge-macos",
    ),
    (
        "judge-windows",
        "        uses: ./.github/actions/verify-artifact\n",
        "        uses: ./.github/actions/other\n",
        "rule 4: judge-windows",
    ),
    ("judge-linux", "fetch-depth: 0", "fetch-depth: 1", "rule 3:"),
    (
        "judge-linux",
        "    timeout-minutes: 30\n",
        "    timeout-minutes: 30\n    outputs:\n      own-rest-id: x\n",
        "rule 5: judge-linux hands on outputs",
    ),
    ("attest", "judged, pypi-rehearsal]", "pypi-rehearsal]", "rule 8: attest"),
    (
        "gather",
        "artifact-ids: ${{ needs.rebuild-linux-x86-64.outputs.record-id }}",
        "pattern: record-build-*",
        "rule 7: gather does not download",
    ),
    ("gather", "      - name: The gather\n", ASSETS_IN_GATHER, "rule 7: gather does not download"),
    (
        "gather",
        WINDOWS_DOWNLOAD,
        WINDOWS_DOWNLOAD.replace("outputs.windows", "outputs.linux"),
        "rule 7: gather does not download",
    ),
    (
        "gather",
        "          pattern: record-windows-*\n",
        "          pattern: record-*\n",
        "rule 7: gather does not download",
    ),
    (
        "judge-linux",
        "    timeout-minutes: 30\n",
        "    timeout-minutes: 30\n    continue-on-error: true\n",
        "rule 1: judge-linux",
    ),
    ("judge-macos", "      contents: read\n", "      contents: write\n", "rule 1: judge-macos"),
    ("judge-macos", "    needs: [plan, build]\n", "    needs: build\n", "rule 1: judge-macos"),
    (
        "rebuild-linux-x86-64",
        '--shard=build --progress-latest "$RUNNER_TEMP/record/latest.json"',
        "",
        "rule 6:",
    ),
    ("build", "      wasm-sha256: ${{ steps.wasm.outputs.sha256 }}\n", "", "rule 6:"),
    # A leg uploading under another system's name, a written shard's, or another file.
    (
        "judge-macos",
        "name: record-macos-${{ matrix.shard }}",
        "name: record-linux-${{ matrix.shard }}",
        "rule 4: judge-macos",
    ),
    (
        "judge-macos",
        "name: record-macos-${{ matrix.shard }}",
        "name: record-linux-${{ matrix.shard }}",
        "rule 5: judge-macos uploads record-linux-",
    ),
    (
        "judge-macos",
        "path: ${{ runner.temp }}/record/latest.json\n          if-no-files-found: error",
        "path: ${{ runner.temp }}/other.json\n          if-no-files-found: error",
        "rule 4: judge-macos",
    ),
    (
        "build",
        "name: build-logs",
        "name: record-linux-${{ github.run_attempt }}",
        "rule 5: build uploads record-linux-",
    ),
    (
        "judge-linux",
        "          if-no-files-found: error\n",
        "          if-no-files-found: error\n          overwrite: true\n",
        "rule 5: judge-linux uploads with overwrite:",
    ),
    (
        "verify",
        "      - name: The wheel, installed fresh, runs a program in one call\n",
        "      - name: A judge\n        run: uv run pytest\n"
        "      - name: The wheel, installed fresh, runs a program in one call\n",
        "rule 9: verify runs pytest",
    ),
    (
        "verify",
        "      - name: The wheel, installed fresh, runs a program in one call\n",
        "      - name: Say own-guest-a\n        run: echo own-guest-a\n"
        "      - name: The wheel, installed fresh, runs a program in one call\n",
        "rule 13: the workflow names the shard own-guest-a",
    ),
    # The set's own SHA256SUMS, from the build to the gather alone.
    ("build", "      set-sums-sha256: ${{ steps.set-sums.outputs.sha256 }}\n", "", "rule 6:"),
    ("build", "shasum -a 256 build/artifacts/SHA256SUMS", "shasum -a 256 MANIFEST", "rule 6:"),
    (
        "gather",
        "          SET_SUMS_SHA256: ${{ needs.build.outputs.set-sums-sha256 }}\n"
        "          SET_SOURCE:",
        "          SET_SOURCE:",
        "rule 7: gather's step",
    ),
    (
        "gather",
        "          SET_SUMS_SHA256: ${{ needs.build.outputs.set-sums-sha256 }}\n"
        "          SET_SOURCE:",
        "          SET_SUMS_SHA256: ${{ needs.build.outputs.sums-sha256 }}\n          SET_SOURCE:",
        "rule 7: gather's step",
    ),
    # The gather is told where the set came from, whether the build shard ran, and reads the
    # x86-64 rebuild's record of it.
    (
        "gather",
        "          BUILD: ${{ needs.plan.outputs.build }}\n",
        "",
        "rule 7: gather's step",
    ),
    (
        "gather",
        "          SET_SOURCE: ${{ needs.build.outputs.set-source }}\n",
        "",
        "rule 7: gather's step",
    ),
    # PLAN on every event, or none, or on the release pull request too.
    (
        "gather",
        "          PLAN: ${{ github.event_name == 'pull_request' && github.base_ref != 'main' && "
        "needs.plan.outputs.selected || '' }}\n",
        "          PLAN: ${{ needs.plan.outputs.selected }}\n",
        "rule 7: gather's step",
    ),
    (
        "gather",
        "          PLAN: ${{ github.event_name == 'pull_request' && github.base_ref != 'main' && "
        "needs.plan.outputs.selected || '' }}\n",
        "          PLAN: ${{ github.event_name == 'pull_request' && "
        "needs.plan.outputs.selected || '' }}\n",
        "rule 7: gather's step",
    ),
    ("gather", "rebuild-linux-x86-64, judge-macos", "judge-macos", "rule 7: gather is not"),
    # same-bytes gates publishing, not the gather, which reads records that are complete.
    (
        "gather",
        "rebuild-linux-x86-64, judge-macos",
        "rebuild-linux-x86-64, same-bytes, judge-macos",
        "rule 7: gather is not",
    ),
    # No judge job is throttled below the plan's own limit.
    (
        "judge-release",
        "      fail-fast: false\n",
        "      fail-fast: false\n      max-parallel: 18\n",
        "rule 14: judge-release throttles its legs",
    ),
    (
        "build",
        "      - name: The wheel\n",
        REC_IN_BUILD + "      - name: The wheel\n",
        "rule 6: build",
    ),
    (
        "judge-macos",
        "          SHARD: ${{ matrix.shard }}\n",
        "          SHARD: ${{ matrix.shard }}\n"
        "          S: ${{ needs.build.outputs.set-sums-sha256 }}\n",
        "rule 10: judge-macos reads set-sums-sha256",
    ),
    (
        "judge-linux",
        "    timeout-minutes: 30\n",
        "    timeout-minutes: 30\n    outputs:\n      set-sums-sha256: x\n",
        "rule 10: judge-linux sets set-sums-sha256",
    ),
]


@pytest.mark.parametrize(
    ("job", "old", "new", "error"), BAD_SHARDS, ids=[b[3] + b[1][:30] for b in BAD_SHARDS]
)
def test_release_shard_scan_names_each_breach(job, old, new, error) -> None:
    needs.need("release workflow")
    errors = _shard_errors(_in_job(REAL_WORKFLOW, job, old, new))
    assert any(e.startswith(error) for e in errors), errors


COVERAGE_JOB = (
    "  coverage:\n    name: the runner's coverage\n    needs: [plan, build]\n"
    "    runs-on: ubuntu-24.04\n    steps:\n      - run: uv run python tests/harness/coverage.py\n"
)
COVERAGE_ON = "        if: contains(fromJSON(needs.plan.outputs.coverage), matrix.shard) &&"
TOKEN_STEP = "      - env:\n          T: ${{ secrets.CODECOV_TOKEN }}\n        run: echo\n"
BAD_COVERAGE = [
    ("plan", "      coverage: ${{ steps.plan.outputs.coverage }}\n", "", "the plan hands on no"),
    (
        "judge-linux",
        "          COVERAGE: ${{ contains(",
        "          COVERAGE: ${{ true || contains(",
        "judge-linux's shard step does not take COVERAGE",
    ),
    (
        "judge-windows",
        "          files: build/coverage/coverage.xml\n",
        "          files: x.xml\n",
        "judge-windows does not make the coverage report",
    ),
    ("judge-macos", COVERAGE_ON, "        if: always() &&", "judge-macos does not make the"),
    ("gather", "    steps:\n", "    steps:\n" + TOKEN_STEP, "gather: a step other than Codecov's"),
]


def test_the_real_workflow_folds_the_coverage_job() -> None:
    needs.need("release workflow")
    assert scan.coverage_errors(REAL_WORKFLOW) == []
    errors = scan.coverage_errors(
        REAL_WORKFLOW.replace("\n  gather:\n", "\n" + COVERAGE_JOB + "\n  gather:\n", 1)
    )
    assert any(e.startswith("a coverage job runs") for e in errors), errors


@pytest.mark.parametrize(
    ("job", "old", "new", "error"), BAD_COVERAGE, ids=[b[3] for b in BAD_COVERAGE]
)
def test_the_coverage_scan_names_each_breach(job, old, new, error) -> None:
    needs.need("release workflow")
    errors = scan.coverage_errors(_in_job(REAL_WORKFLOW, job, old, new))
    assert any(e.startswith(error) for e in errors), errors


def test_the_python_wasm_hash_must_come_before_the_upload() -> None:
    needs.need("release workflow")
    errors = _shard_errors(_without_wasm_then_late(REAL_WORKFLOW))
    assert any(e.startswith("rule 6:") for e in errors), errors


def test_the_set_sums_hash_must_come_before_the_upload() -> None:
    """Hashed after the upload, it could name a file other than the one uploaded."""
    needs.need("release workflow")
    errors = _shard_errors(_without_set_sums_then_late(REAL_WORKFLOW))
    assert any(e.startswith("rule 6:") for e in errors), errors


def test_the_gather_guards_the_set_sums_hash() -> None:
    """The gather's guard step tests SET_SUMS_SHA256 as 64 hex, with WASM_SHA256."""
    needs.need("release workflow")
    guard = scan.workflow_step_script(
        REAL_WORKFLOW, "gather", "The build job handed on python.wasm's SHA-256 and its set's"
    )
    assert '"$SET_SUMS_SHA256"' in guard and '"${#SET_SUMS_SHA256}"' in guard
    assert '"$WASM_SHA256"' in guard and '"${#WASM_SHA256}"' in guard


def test_a_gather_holding_the_assets_breaks_rule_16_too() -> None:
    needs.need("release workflow")
    text = _in_job(REAL_WORKFLOW, "gather", "      - name: The gather\n", ASSETS_IN_GATHER)
    errors = _binding(text)
    assert any(e.startswith("rule 16: gather holds the build's files") for e in errors), errors
    second = ASSETS_IN_GATHER.replace(
        "needs.build.outputs.assets-id", "needs.rebuild-linux-x86-64.outputs.record-id"
    )
    second = second.replace("path: release-assets", "path: release-assets/more")
    text = _in_job(REAL_WORKFLOW, "gather", "      - name: The gather\n", second)
    errors = _binding(text)
    assert any(e.startswith("rule 16: gather downloads into release-assets") for e in errors), (
        errors
    )


ARM64_SUMS_IDS = "artifact-ids: ${{ needs.rebuild-macos-arm64.outputs.sums-id }}"


def test_a_list_of_ids_from_two_jobs_or_with_one_unguarded_is_refused() -> None:
    needs.need("release workflow")
    mixed = _in_job(
        REAL_WORKFLOW,
        "same-bytes",
        ARM64_SUMS_IDS,
        ARM64_SUMS_IDS + ",${{ needs.rebuild-linux-x86-64.outputs.sums-id }}",
    )
    errors = _binding(mixed)
    assert any(e.startswith("rule 4: same-bytes") for e in errors), errors
    unguarded = _in_job(REAL_WORKFLOW, "same-bytes", ' "$ARM64_SUMS_ID"', "")
    errors = _binding(unguarded)
    assert any(e.startswith("rule 10: same-bytes") for e in errors), errors


def test_records_are_read_by_name_in_the_gather_alone() -> None:
    """A download by name binds the record to the leg that uploaded under it; anywhere else, or
    by another name, it is a download not by one id."""
    needs.need("release workflow")
    by_name = _in_job(
        REAL_WORKFLOW,
        "same-bytes",
        ARM64_SUMS_IDS,
        "pattern: record-linux-*",
    )
    errors = _binding(by_name)
    assert any(e.startswith("rule 4: same-bytes") for e in errors), errors
    other = _in_job(REAL_WORKFLOW, "gather", "pattern: record-linux-*", "pattern: rebuild-*")
    assert any(e.startswith("rule 4: gather") for e in _binding(other))


# numpy's compile records each force-include the fenv recipe header once.
FENV_H = "/r/recipes/npy_fenv_flags.h"


def _compile(compiler: str, src: str, *extra: str, include: int = 1) -> dict:
    """A compile record shaped as meson writes numpy's: `command`, a shell string."""
    flags = " ".join(["-include", "/r/recipes/npy_rename.h"] + ["-include", FENV_H] * include)
    words = [f"/r/scripts/{compiler}", "-Inumpy/_core", flags, *extra, "-o", "x.o", "-c", src]
    return {"file": src, "command": " ".join(words)}


def test_npy_fenv_records_pass_when_every_compile_carries_the_header() -> None:
    records = [
        _compile("wasi-cc", "../numpy/_core/src/npymath/ieee754.c"),
        _compile("wasi-cxx", "../numpy/_core/src/npymath/halffloat.cpp"),
        {"file": "../numpy/random/mtrand.pyx", "command": "/r/build/tools/pylib/bin/cython a.pyx"},
    ]
    errors, counts = scan.npy_fenv_record_errors(records)
    assert errors == [] and counts == {"compiles": 2, "c": 1, "c++": 1, "not compiles": 1}, counts


def test_npy_fenv_records_name_a_missing_or_doubled_header() -> None:
    records = [
        _compile("wasi-cxx", "b.cpp", include=0),
        _compile("wasi-cc", "c.c", include=2),
        _compile("wasi-cc", "d.S", include=0),  # by compiler, not by extension
    ]
    errors, _ = scan.npy_fenv_record_errors(records)
    assert errors == [
        "b.cpp: force-includes recipes/npy_fenv_flags.h 0 times, not once",
        "c.c: force-includes recipes/npy_fenv_flags.h 2 times, not once",
        "d.S: force-includes recipes/npy_fenv_flags.h 0 times, not once",
    ], errors


def test_npy_fenv_records_read_compiles_only_by_the_first_arguments_path() -> None:
    link = {"file": "x", "command": "/r/scripts/wasi-cc a.o b.o -o lib.so"}  # no -c: a link
    named = {"file": "y.c", "command": "/usr/bin/cc -DX=scripts/wasi-cc -c y.c"}  # name elsewhere
    lookalike = {"file": "z.c", "command": "/r/scripts/not-wasi-cc -c z.c"}  # not a path ending
    errors, counts = scan.npy_fenv_record_errors([link, named, lookalike])
    assert counts["compiles"] == 0 and counts["not compiles"] == 3, counts
    assert errors == [f"{scan.NPY_FENV_RECORDS} lists no wasi-cc or wasi-cxx compile"], errors


def test_npy_fenv_records_read_both_record_shapes_and_refuse_none() -> None:
    as_list = {
        "file": "a.c",
        "arguments": ["/r/scripts/wasi-cc", "-include", FENV_H, "-c", "a.c"],
    }
    assert scan.npy_fenv_record_errors([as_list, _compile("wasi-cc", "b.c")])[0] == []
    as_list["arguments"] = ["/r/scripts/wasi-cc", "-c", "a.c"]
    assert scan.npy_fenv_record_errors([as_list])[0] == [
        "a.c: force-includes recipes/npy_fenv_flags.h 0 times, not once"
    ]
    errors, _ = scan.npy_fenv_record_errors([])
    assert errors == [f"{scan.NPY_FENV_RECORDS} lists no entry (a build that compiled nothing)"]


def test_npy_fenv_records_file_missing_is_a_finding(work) -> None:
    errors, counts = scan.npy_fenv_records_file_errors(work)
    assert errors == [f"{scan.NPY_FENV_RECORDS} is missing (numpy's compile records)"]
    assert counts == {}
    write(work, scan.NPY_FENV_RECORDS, '[{"file": "a.c", "command": "/r/scripts/wasi-cc -c a.c"}]')
    errors, counts = scan.npy_fenv_records_file_errors(work)
    assert counts["compiles"] == 1 and errors, errors


def test_npy_fenv_recipe_names_what_the_cross_file_and_header_lack() -> None:
    cross = (paths.REPO / scan.NPY_FENV_CROSS).read_text()
    header = (paths.REPO / scan.NPY_FENV_HEADER).read_text()
    assert scan.npy_fenv_recipe_errors(cross, header) == []
    without = "\n".join(
        t.replace(scan.NPY_FENV_INCLUDE + ", ", "") if t.startswith("cpp_args ") else t
        for t in cross.splitlines()
    )
    assert scan.npy_fenv_recipe_errors(without, header) == [
        "recipes/wasi-numpy.cross: cpp_args force-includes recipes/npy_fenv_flags.h 0 times,"
        " not once"
    ]
    assert scan.npy_fenv_recipe_errors(cross, None) == ["recipes/npy_fenv_flags.h is missing"]
    unguarded = header.replace("#error ", "#warning ")
    weakless = header.replace("__attribute__((weak)) int", "int")
    assert scan.npy_fenv_recipe_errors(cross, unguarded) == [
        "recipes/npy_fenv_flags.h lacks the #error guard"
    ]
    assert scan.npy_fenv_recipe_errors(cross, weakless) == [
        "recipes/npy_fenv_flags.h lacks the weak flag word"
    ]


# The citation rule's fixtures are assembled from parts, so this file's own text is never a
# citation the rule would read.
SPEC_WORD, DOC_TREE = "sp" + "ec", "con" + "text/"


@pytest.mark.parametrize(
    ("prose", "rule", "phrase"),
    [
        (f"see {SPEC_WORD} 052 here", "specification", f"{SPEC_WORD} 052"),
        (f"the {SPEC_WORD}ifications 012 and 040", "specification", f"{SPEC_WORD}ifications 012"),
        ("as the constitution §4.1 says", "constitution", "constitution §"),
        ("the clock-and-random m" + "emo says so", "memo", "m" + "emo"),
        ("the review 2026-10-19 found it", "review", "review 2026-10-19"),
        ("the review reviews/009-a.md", "review", "review reviews/"),
        ("the owner's question 95", "question", "question 95"),
        (f"read {DOC_TREE}research first", "context path", f"{DOC_TREE}research"),
        ("the build review's F4.2 again", "finding", "F4.2"),
        ("a bare (N2) here", "finding", "N2"),
        ("the Confirmation's M5 too", "named finding", "Confirmation's M5"),
        ("as 0" + "37's build found", "specification", "0" + "37's"),
        ("nothing writable (§4" + ".15) here", "constitution", "§4" + ".15"),
        ("as the pre-build re" + "view said", "review", "pre-build re" + "view"),
        ("the re-re" + "view agreed", "review", "re-re" + "view"),
    ],
)
def test_a_citation_in_a_comment_or_docstring_is_a_hit(work, prose, rule, phrase) -> None:
    py = write(work, "t/a.py", f'"""Module. {prose}."""\n\nx = 1  # {prose}\n')
    assert (1, rule, phrase) in scan.context_citation_hits(py)
    assert (3, rule, phrase) in scan.context_citation_hits(py)
    sh = write(work, "s/a.sh", f"#!/bin/sh\n# {prose}\necho hi  # {prose}\n")
    assert [h[0] for h in scan.context_citation_hits(sh) if h[1] == rule] == [2, 3]


def test_code_and_literals_are_not_citations(work) -> None:
    """A path read as data and a string literal are code, not prose: only comments and
    docstrings are read. In a comment, a ruff code or a word with digits in it is not an
    identifier; a lone capital and number is, and is written in words instead."""
    py = write(
        work,
        "t/b.py",
        f'"""Reads the progress history."""\n\nHISTORY = "{DOC_TREE}progress/history"\n'
        f'MESSAGE = "{SPEC_WORD} 052 refused"\n'
        "import os  # noqa: F401\n"
        'DIGEST = "MD5"  # MD5, F401 and D12x are words; C99 is refused\n'
        f"def f():\n    x = 1\n    return '{SPEC_WORD} 063'\n",
    )
    assert scan.context_citation_hits(py) == [(6, "finding", "C99")]
    sh = write(work, "s/b.sh", f'cat "$ROOT/{DOC_TREE}progress/x"\necho "{SPEC_WORD} 052"\n')
    assert scan.context_citation_hits(sh) == []
    # A licence's sections, a graph's number and a reviewed list are not project documents.
    words = write(work, "s/c.sh", "# Apache-2.0 §4(b); graph 100's edges; a reviewed list\n")
    assert scan.context_citation_hits(words) == []
    assert scan.context_citation_hits(write(work, "t/c.py", "def broken(:\n")) == []


def test_the_citation_rule_reads_its_four_trees(work) -> None:
    for rel_path in (
        "tests/a.py",
        "tests/b.toml",
        "tests/c.txt",
        "scripts/d",
        "release/e.in",
        ".github/workflows/f.yml",
        "src/g.py",
    ):
        write(work, rel_path, "x = 1\n")
    picked = [scan.rel(p, work) for p in scan.context_citation_files(work)]
    assert picked == [
        "tests/a.py",
        "tests/b.toml",
        ".github/workflows/f.yml",
        "scripts/d",
        "release/e.in",
    ]


def test_the_citation_rule_reads_the_public_pages_whole(work) -> None:
    """The README, the security policy and every Markdown page under `docs/` are read: a page has
    no comment to set apart, since every word of it is what a user reads. The string rule leaves
    them to it."""
    for rel_path in (
        "README.md",
        "SECURITY.md",
        "docs/a.md",
        "docs/sub/b.md",
        "docs/c.css",
        "notes.md",
    ):
        write(work, rel_path, "x\n")
    picked = [scan.rel(p, work) for p in scan.context_citation_files(work)]
    assert picked == ["README.md", "SECURITY.md", "docs/a.md", "docs/sub/b.md"]
    assert scan.string_citation_files(work) == []
    page = write(work, "docs/d.md", f"# A page\n\nAs `{SPEC_WORD} 025` says, see {DOC_TREE}x.\n")
    assert scan.context_citation_hits(page) == [
        (3, "context path", f"{DOC_TREE}x"),
        (3, "specification", f"{SPEC_WORD} 025"),
    ]


def test_a_citation_split_across_lines_is_one_hit(work) -> None:
    """A citation whose number falls on the next line of a docstring or a comment block is found
    on the line it starts; a code line between two comments ends the block."""
    py = write(
        work,
        "t/split.py",
        f'"""A module that cites a\n{SPEC_WORD}\n052 here."""\n\n'
        f"# the {SPEC_WORD}\n# 052 again\nx = 1\n# {SPEC_WORD}\ny = 2  # 052, not joined\n",
    )
    assert scan.context_citation_hits(py) == [
        (2, "specification", f"{SPEC_WORD} 052"),
        (5, "specification", f"{SPEC_WORD} 052"),
    ]
    sh = write(work, "s/split.sh", f"#!/bin/sh\n# see {SPEC_WORD}\n#   063, Decision 2\necho\n")
    assert scan.context_citation_hits(sh) == [(2, "specification", f"{SPEC_WORD} 063")]


# The string rule's fixtures are assembled from parts too: each string of this file is read by
# that rule, so a citation it needs is written in two strings.
REVIEW_WORD = "re" + "view"


@pytest.mark.parametrize(
    ("text", "rule", "phrase"),
    [
        (f"see {SPEC_WORD} 052 here", "specification", f"{SPEC_WORD} 052"),
        ("as 0" + "37's build found", "specification", "0" + "37's"),
        ("as the constitution" + " §" + "4.1 says", "constitution", "constitution" + " §"),
        ("nothing writable (§4" + ".15) here", "constitution", "§4" + ".15"),
        ("the clock-and-random m" + "emo says so", "memo", "m" + "emo"),
        (f"the {REVIEW_WORD} 2026-10-19 found it", "review", f"{REVIEW_WORD} 2026-10-19"),
        (f"as {REVIEW_WORD} 033 found", "review", f"{REVIEW_WORD} 033"),
        (f"as the pre-build {REVIEW_WORD} said", "review", f"pre-build {REVIEW_WORD}"),
        ("the owner's quest" + "ion 95", "question", "quest" + "ion 95"),
        (f"the {REVIEW_WORD}'s C2 again", "named finding", f"{REVIEW_WORD}'s C2"),
    ],
)
def test_a_citation_in_a_string_is_a_hit(work, text, rule, phrase) -> None:
    py = write(work, "t/a.py", f'"""Module."""\n\nMESSAGE = "{text}"\n')
    assert (3, rule, phrase) in scan.string_citation_hits(py)
    sh = write(work, "s/a.sh", f'#!/bin/sh\n# {text}\necho "{text}"  # {text}\n')
    assert [h[0] for h in scan.string_citation_hits(sh) if h[1] == rule] == [3]


def test_every_kind_of_string_is_read(work) -> None:
    """A plain string, an implicit concatenation split inside a citation, an f-string's literal
    part, a bytes literal, a string statement after the docstring, an f-string where a
    docstring would be, the text given to `re.escape` (alone, and inside a pattern argument), an
    allowance row's reason, a parenthesized first statement (no docstring to the comment rule), a
    shell command and a workflow step's name."""
    cite = f"{SPEC_WORD} 052"
    py = write(
        work,
        "t/kinds.py",
        f'"""Module."""\nimport re\n\nA = "{cite}"\nB = ("see {SPEC_WORD} " "052 here")\n'
        f'C = f"{{A}} {cite}"\nD = b"{cite}"\n"{cite}"\n\n\ndef f():\n    f"""{cite}"""\n\n\n'
        f'E = re.escape("{cite}")\nROWS_ALLOWED = (("t/x.py", "x", "{cite}"),)\n'
        f'F = re.search(re.escape("{cite}"), "x")\n\n\ndef g():\n    ("{cite}")\n',
    )
    assert [h[0] for h in scan.string_citation_hits(py)] == [4, 5, 6, 7, 8, 12, 15, 16, 17, 21]
    sh = write(work, "s/kinds.sh", f'#!/bin/sh\necho "{cite}" >&2\n')
    assert scan.string_citation_hits(sh) == [(2, "specification", cite)]
    yml = write(work, "w/kinds.yml", f"steps:\n  # a comment\n  - name: A step ({cite})\n")
    assert scan.string_citation_hits(yml) == [(3, "specification", cite)]


def test_what_the_string_rule_leaves_to_others_is_no_hit(work) -> None:
    """Docstrings and comments (the comment rule's), a pattern given to `re`, an allowance
    row's phrase, a path, a bare label, a phrase assembled from two strings, and a file that
    does not parse."""
    cite = f"{SPEC_WORD} 052"
    py = write(
        work,
        "t/none.py",
        f'"""{cite}."""\nimport re\n\n\nclass K:\n    """{cite}."""\n\n\n'
        f'def f(s):\n    """{cite}."""\n'
        f'    return re.sub(pattern="{cite}", repl="x", string=s)\n\n\n'
        f'P = re.compile(r"{cite}")  # {cite}\nQ = re.search(rf"{{P}}{cite}", "x")\n'
        f'ROWS_ALLOWED = (("t/x.py", "{cite}", "why"),)\n'
        f'R = ("{DOC_TREE}reviews/x.md", "{REVIEW_WORD}s/009-a.md", "S1", "D0", "@S12@")\n'
        f'S = "{SPEC_WORD}" + " 052"\n',
    )
    assert scan.string_citation_hits(py) == []
    assert scan.string_citation_hits(write(work, "t/broken.py", "def broken(:\n")) == []


def test_the_string_rule_reads_src_and_pyproject(work) -> None:
    for rel_path in (
        "tests/a.py",
        "tests/known_gaps.toml",
        "tests/upstream/x.toml",
        "scripts/d",
        "src/g.py",
        "recipes/h.py",
        "pyproject.toml",
    ):
        write(work, rel_path, "x = 1\n")
    later = ("tests/known_gaps.toml", "tests/upstream/*.toml")
    picked = [scan.rel(p, work) for p in scan.string_citation_files(work, later)]
    assert picked == ["tests/a.py", "scripts/d", "src/g.py", "pyproject.toml"]


def test_a_string_hit_is_on_the_line_it_starts(work) -> None:
    """In a triple-quoted string the newlines before the phrase count; in an implicitly
    concatenated literal each token keeps its own line."""
    py = write(
        work,
        "t/lines.py",
        f'A = """first\nsecond\nsee {SPEC_WORD} 052"""\nB = ("first part, "\n     '
        f'"then {SPEC_WORD} 063")\n',
    )
    assert scan.string_citation_hits(py) == [
        (3, "specification", f"{SPEC_WORD} 052"),
        (5, "specification", f"{SPEC_WORD} 063"),
    ]


# The one-LAPACK check: one OpenBLAS, no lapack_lite, and the shim set (scan.one_lapack_errors).
_OB = "/b/build/openblas-wasi/lib/libopenblas.a"
_SHIMS = "/b/build/numpy-shims/libnumpy_lapack_shims.a"
_XERBLA = "/b/build/link/archives/numpy_lapack_lite.a"
_OB_DEFINED = {"dgesv_", "dgesdd_", "cblas_dgemm", "xerbla_"}


def _map_line(archive: str, member: str, symbol: str) -> str:
    return f"       -   70782f       fb         {archive}({member}):({symbol})"


def _good_map() -> list[str]:
    return [
        *(_map_line(_OB, f"{s}.o", s) for s in sorted(_OB_DEFINED)),
        _map_line(_SHIMS, "numpy_lapack_shims.o", "wasi_numpy_dgesv_"),
        _map_line(_XERBLA, "lapack_lite_python_xerbla.c.o", "wasi_numpy_xerbla_"),
    ]


def _one_lapack(lines, shims=frozenset({"wasi_numpy_dgesv_"}), called=None):
    called = {"wasi_numpy_dgesv_", "wasi_numpy_xerbla_"} if called is None else called
    return scan.one_lapack_errors(lines, _OB_DEFINED, set(shims), set(called))


def test_one_lapack_passes_one_openblas_and_its_shims() -> None:
    assert _one_lapack(_good_map()) == []


def test_one_lapack_names_a_routine_linked_twice_or_from_elsewhere() -> None:
    twice = [*_good_map(), _map_line(_OB, "dgesv2.o", "dgesv_")]
    assert _one_lapack(twice) == ["dgesv_ is linked 2 times"]
    other = _map_line("/b/x/libother.a", "d.o", "dgesv_")
    elsewhere = [other if "(dgesv_)" in t else t for t in _good_map()]
    assert _one_lapack(elsewhere) == ["dgesv_ comes from libother.a, not libopenblas.a"]


def test_one_lapack_counts_only_global_definitions() -> None:
    # f2c's file-local static cdotc_ wrappers (OpenBLAS's chetd2.o, scipy's PROPACK) are not copies
    local = _map_line("/b/x/propack.a", "lanbpro.c.o", "cdotc_")
    lines = [*_good_map(), _map_line(_OB, "cdotc.o", "cdotc_"), local]
    defined = {*_OB_DEFINED, "cdotc_"}
    shims, called = {"wasi_numpy_dgesv_"}, {"wasi_numpy_dgesv_", "wasi_numpy_xerbla_"}
    assert scan.one_lapack_errors(lines, defined, shims, called) == ["cdotc_ is linked 2 times"]
    not_local = lambda archive, member, symbol: member != "lanbpro.c.o"  # noqa: E731
    assert scan.one_lapack_errors(lines, defined, shims, called, not_local) == []


def test_one_lapack_names_lapack_lite() -> None:
    f2c = _map_line(_XERBLA, "lapack_lite_f2c_d_lapack.c.o", "numpy_lapack_lite_dgesv_")
    assert _one_lapack([*_good_map(), f2c]) == [
        "the link takes lapack_lite_f2c_d_lapack.c.o from numpy_lapack_lite.a",
        "the link takes numpy_lapack_lite_dgesv_",
    ]


def test_one_lapack_names_a_shim_from_another_archive() -> None:
    moved = [t.replace(_SHIMS, "/b/x/libscipy_lapack_shims.a") for t in _good_map()]
    assert _one_lapack(moved) == [
        "wasi_numpy_dgesv_ comes from libscipy_lapack_shims.a, not libnumpy_lapack_shims.a"
    ]


def test_one_lapack_with_no_openblas_is_a_finding() -> None:
    errors = _one_lapack([t for t in _good_map() if _OB not in t])
    assert errors[0] == "the link takes no symbol from libopenblas.a"


def test_one_lapack_names_an_uncalled_shim_and_a_call_with_none() -> None:
    extra = _one_lapack(_good_map(), shims={"wasi_numpy_dgesv_", "wasi_numpy_cgeev_"})
    assert extra == ["shim wasi_numpy_cgeev_ is called by no numpy object"]
    called = {"wasi_numpy_dgesv_", "wasi_numpy_dgetrf_", "wasi_numpy_xerbla_"}
    assert _one_lapack(_good_map(), called=called) == [
        "numpy calls wasi_numpy_dgetrf_, which no shim defines"
    ]


def test_one_lapack_recipe_as_written() -> None:
    cross = (paths.REPO / scan.ONE_LAPACK_CROSS).read_text()
    header = (paths.REPO / scan.ONE_LAPACK_HEADER).read_text()
    imap = (paths.REPO / scan.ONE_LAPACK_MAP).read_text()
    step = (paths.REPO / scan.ONE_LAPACK_STEP).read_text()
    assert scan.one_lapack_recipe_errors(cross, header, imap, step) == []
    old = cross.replace("'-DNPY_NO_SIGNAL'", "'-DBLAS_SYMBOL_PREFIX=x', '-DNPY_NO_SIGNAL'")
    assert scan.one_lapack_recipe_errors(old, header, imap, step) == [
        "recipes/wasi-numpy.cross still names BLAS_SYMBOL_PREFIX"
    ]
    assert scan.one_lapack_recipe_errors(cross, None, imap, step) == [
        "recipes/numpy_lapack_abi.h is missing"
    ]
    noblas = step.replace(scan.ONE_LAPACK_MESON, "-Dblas=none -Dlapack=none")
    assert scan.one_lapack_recipe_errors(cross, header, imap, noblas) == [
        f"scripts/steps/40_numpy.sh does not pass {scan.ONE_LAPACK_MESON}"
    ]


def test_one_lapack_include_log() -> None:
    entries = scan.include_map_entries((paths.REPO / scan.ONE_LAPACK_MAP).read_text())
    assert [n for _, _, n in entries] == [1, 1, 2, 1]
    log = "".join(f"{s}\tsrc\n" * n for s, _, n in entries)
    assert scan.include_log_errors(entries, log) == []
    assert scan.include_log_errors(entries, log.replace("common/", "x/")) == [
        "per-file include common/python_xerbla.c matched 0 compiles, not 1"
    ]
    assert scan.include_log_errors(entries, None)[0].endswith("(step 40's per-file include log)")


def test_one_lapack_records_and_deps() -> None:
    f2c = {"file": "../numpy/linalg/lapack_lite/f2c_blas.c", "command": "wasi-cc -c f2c_blas.c"}
    assert scan.numpy_blas_record_errors([f2c], ["a/lapack_lite_f2c_blas.c.o"]) == [
        "numpy compiles ../numpy/linalg/lapack_lite/f2c_blas.c: lapack_lite's f2c LAPACK",
        "build/numpy-build holds a/lapack_lite_f2c_blas.c.o",
    ]
    prefixed = {"file": "a.c", "command": "wasi-cc -DBLAS_SYMBOL_PREFIX=x -c a.c"}
    assert scan.numpy_blas_record_errors([prefixed], []) == ["a.c: carries -DBLAS_SYMBOL_PREFIX"]
    archive = Path("/b/build/openblas-wasi/lib/libopenblas.a")
    assert scan.numpy_deps_errors({"m.deps": [str(archive), "-lm"]}, archive) == []
    by_flags = ["-L/b/build/openblas-wasi/lib", "-lopenblas"]
    assert scan.numpy_deps_errors({"m.deps": by_flags}, archive) == []
    assert scan.numpy_deps_errors({"m.deps": ["-lm"]}, archive) == ["m.deps names no OpenBLAS"]
    other = "/x/lib/libopenblas.a"
    assert scan.numpy_deps_errors({"m.deps": [other]}, archive) == [
        f"m.deps names {other}, not {archive}"
    ]


def test_only_the_body_of_type_checking_is_typing_only(work) -> None:
    """An import under `if TYPE_CHECKING:` is for a type checker; one in its `else:` branch, in
    a function or at module level runs, and so does any import elsewhere in the package."""
    module = write(
        work,
        "pkg/mod.py",
        "from typing import TYPE_CHECKING\n"
        "if TYPE_CHECKING:\n"
        "    from ._fs_table import _Files\n"
        "else:\n"
        "    from ._fs_table import _Files as F\n"
        "from . import mounts\n"
        "def f():\n"
        "    import pkg._fs_memory\n"
        "    if TYPE_CHECKING:\n"
        "        from pkg._fs_paths import x\n"
        "import os\n",
    )
    assert scan.sibling_imports(module) == [
        (3, "_fs_table", True),
        (5, "_fs_table", False),
        (6, "mounts", False),
        (8, "_fs_memory", False),
        (10, "_fs_paths", True),
    ]


LOCK_PROJECT = """\
[project]
name = "p"
requires-python = "==3.15.0"
dependencies = [
    "numpy @ https://e.org/numpy.whl ; platform_machine == 'arm64'",
    "numpy==2.5.2 ; platform_machine != 'arm64'",
    "seaborn==0.13.2",
    "wrapt==2.5.1",
]

[tool.uv.sources]
wrapt = { url = "https://e.org/wrapt.whl" }
"""

NUMPY_BY_SOURCE = """\
    { name = "numpy", version = "2.5.2", source = { registry = "https://pypi.org/simple" } },
    { name = "numpy", version = "2.5.2", source = { url = "https://e.org/numpy.whl" } },
"""


def _lock(seaborn_numpy: str = NUMPY_BY_SOURCE, root_extra: str = "") -> str:
    """A lock in uv's shape: numpy as two packages (a registry pin and a direct wheel), so every
    entry naming numpy must say which."""
    return f"""\
version = 1
revision = 3
requires-python = "==3.15.0"

[[package]]
name = "numpy"
version = "2.5.2"
source = {{ registry = "https://pypi.org/simple" }}

[[package]]
name = "numpy"
version = "2.5.2"
source = {{ url = "https://e.org/numpy.whl" }}

[[package]]
name = "p"
version = "0"
source = {{ virtual = "." }}
dependencies = [
{NUMPY_BY_SOURCE}    {{ name = "seaborn" }},
    {{ name = "wrapt" }},
]

[package.metadata]
requires-dist = [
    {{ name = "numpy", marker = "platform_machine == 'arm64'", url = "https://e.org/numpy.whl" }},
    {{ name = "numpy", marker = "platform_machine != 'arm64'", specifier = "==2.5.2" }},
    {{ name = "seaborn", specifier = "==0.13.2" }},
    {{ name = "wrapt", url = "https://e.org/wrapt.whl" }},{root_extra}
]

[[package]]
name = "seaborn"
version = "0.13.2"
source = {{ registry = "https://pypi.org/simple" }}
dependencies = [
{seaborn_numpy}]

[[package]]
name = "wrapt"
version = "2.5.1"
source = {{ url = "https://e.org/wrapt.whl" }}
"""


def test_a_lock_uv_takes_is_quiet() -> None:
    assert scan.lock_errors(_lock(), LOCK_PROJECT) == []


def test_a_bare_entry_that_two_packages_answer_is_named() -> None:
    # The shape a text merge left twice: the entry uv refuses with "has missing `source` field
    # but has more than one matching package".
    lock = _lock(seaborn_numpy='    { name = "numpy" },\n')
    assert scan.lock_errors(lock, LOCK_PROJECT) == [
        "seaborn 0.13.2: its numpy entry has no source, and 2 packages are named numpy"
    ]


def test_a_shared_name_entry_with_a_version_and_no_source_is_named() -> None:
    # One version matches one package, but uv asks a shared name for its source all the same.
    lock = _lock(seaborn_numpy='    { name = "numpy", version = "2.5.2" },\n')
    lock = lock.replace('version = "2.5.2", source = { url', 'version = "2.4.0", source = { url')
    lock = lock.replace('version = "2.5.2"\nsource = { url', 'version = "2.4.0"\nsource = { url')
    assert scan.lock_errors(lock, LOCK_PROJECT) == [
        "seaborn 0.13.2: its numpy entry has no source, and 2 packages are named numpy"
    ]


def test_a_shared_name_entry_with_a_source_and_no_version_is_named() -> None:
    entry = '    { name = "numpy", source = { registry = "https://pypi.org/simple" } },\n'
    assert scan.lock_errors(_lock(seaborn_numpy=entry), LOCK_PROJECT) == [
        "seaborn 0.13.2: its numpy entry has no version, and 2 packages are named numpy"
    ]


def test_a_shared_name_entry_from_a_source_tree_needs_no_version() -> None:
    lock = _lock(seaborn_numpy='    { name = "numpy", source = { directory = "numpy" } },\n')
    lock = lock.replace(
        'version = "2.5.2", source = { url = "https://e.org/numpy.whl" }',
        'version = "2.5.2", source = { directory = "numpy" }',
    )
    lock = lock.replace(
        'version = "2.5.2"\nsource = { url = "https://e.org/numpy.whl" }',
        'version = "2.5.2"\nsource = { directory = "numpy" }',
    )
    assert scan.lock_errors(lock, LOCK_PROJECT) == []


def test_an_entry_that_no_package_answers_is_named() -> None:
    entry = (
        '    { name = "numpy", version = "2.4.0", source = { url = "https://e.org/numpy.whl" } },\n'
    )
    assert scan.lock_errors(_lock(seaborn_numpy=entry), LOCK_PROJECT) == [
        "seaborn 0.13.2: its numpy entry by version+source matches 0 packages"
    ]


def test_an_unparsable_lock_is_named() -> None:
    (error,) = scan.lock_errors(_lock() + "[[package]\n", LOCK_PROJECT)
    assert error.startswith("the lock does not parse: ")


def test_a_lock_behind_its_project_is_named() -> None:
    project = LOCK_PROJECT.replace('"wrapt==2.5.1",', '"wrapt==2.5.1",\n    "six==1.17.0",')
    project = project.replace('"==3.15.0"', '"==3.15.1"')
    extra = '\n    { name = "tqdm", specifier = "==4.70.1" },'
    assert scan.lock_errors(_lock(root_extra=extra), project) == [
        "the project requires six ==1.17.0, the lock does not",
        "the lock requires tqdm ==4.70.1, the project does not",
        "the lock's requires-python '==3.15.0' is not the project's '==3.15.1'",
    ]


def test_extras_spaces_and_an_unnormalised_name_are_read_as_uv_writes_them() -> None:
    # Extras are left out of the comparison, as markers are; uv writes a specifier without
    # spaces and the project's name normalised.
    project = LOCK_PROJECT.replace('name = "p"', 'name = "P_"')
    project = project.replace('"seaborn==0.13.2"', '"seaborn[stats] == 0.13.2"')
    lock = _lock().replace('name = "p"', 'name = "p-"')
    assert scan.lock_errors(lock, project) == []


# ---------------------------------------------------------------------------------------------
# The release tier in the workflow: judge-release, and the gather beside it

RELEASE_IF = "    if: needs.plan.outputs.release != '[]'\n"
GATHER_IF = "    if: ${{ !cancelled() && !failure() && needs.plan.outputs.judge == 'true' }}\n"

BAD_TIER = [
    # judge-release runs on every run without its if:
    ("judge-release", RELEASE_IF, "", "rule 11: judge-release"),
    # its matrix not the plan's release shards
    (
        "judge-release",
        "        shard: ${{ fromJSON(needs.plan.outputs.release) }}\n",
        "        shard: ${{ fromJSON(needs.plan.outputs.linux) }}\n",
        "rule 2: judge-release",
    ),
    # its steps not judge-linux's
    ("judge-release", "fetch-depth: 0", "fetch-depth: 1", "rule 3:"),
    # the gather's if: lets it run after a failed leg, or on a run the plan does not judge
    ("gather", GATHER_IF, "    if: always()\n", "rule 11: gather"),
    ("gather", GATHER_IF, "    if: ${{ !cancelled() && !failure() }}\n", "rule 11: gather"),
    ("gather", GATHER_IF, "", "rule 11: gather"),
    # the gather does not wait for judge-release, or reads no TIER
    ("gather", ", judge-release]", "]", "rule 7: gather is not"),
    ("gather", "          TIER: ${{ needs.plan.outputs.tier }}\n", "", "rule 7: gather's step"),
    # a job after the gather that a branch run reaches, with no status function in its if:
    (
        "accept-record",
        "    if: ${{ !cancelled() && !failure() && needs.plan.outputs.accept == 'true' && "
        "needs.gather.result == 'success' }}\n",
        "    if: needs.plan.outputs.accept == 'true'\n",
        "rule 12: accept-record",
    ),
]


@pytest.mark.parametrize(
    ("job", "old", "new", "error"), BAD_TIER, ids=[b[3] + b[1][:30] for b in BAD_TIER]
)
def test_the_release_tier_scan_names_each_breach(job, old, new, error) -> None:
    needs.need("release workflow")
    errors = _shard_errors(_in_job(REAL_WORKFLOW, job, old, new))
    assert any(e.startswith(error) for e in errors), errors


def test_a_guard_loop_names_only_ids_its_step_binds() -> None:
    """A guard that loops over a variable its env no longer sets tests an empty string, and the
    job fails on every run: the scan names it."""
    needs.need("release workflow")
    extra = '"$X86_64_WHEEL_ID"; do'
    text = _in_job(REAL_WORKFLOW, "same-bytes", extra, '"$X86_64_WHEEL_ID" "$GONE_ID"; do')
    errors = _binding(text)
    assert any(e.startswith("rule 10: same-bytes's guard loops over GONE_ID") for e in errors), (
        errors
    )


def _ci_plan():
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location(
        "release_ci_plan_scan", paths.PROJECT / "release" / "ci_plan.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses look their module up here
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    ("event", "ref", "input_", "tier"),
    [
        ("push", "refs/tags/v0.1.0", "", ""),
        ("workflow_dispatch", "refs/heads/main", "false", "release"),
        ("workflow_dispatch", "refs/heads/spec/102", "true", "release"),
        ("workflow_dispatch", "refs/heads/spec/102", "false", "normal"),
        ("workflow_dispatch", "refs/heads/spec/102", "", "normal"),
        ("workflow_dispatch", "refs/heads/spec/102", "True", "normal"),
        ("workflow_dispatch", "refs/heads/mainline", "false", "normal"),
    ],
)
def test_the_tier_is_decided_by_the_runners_own_variables(event, ref, input_, tier) -> None:
    """The decision job decides the tier from the event, the ref and the dispatch's input as the
    runner hands them on: a run on main always judges the release tier, a dispatch only when its
    input is exactly true, and a pushed tag judges no tier: the release pull request judged its
    tree."""
    ci_plan = _ci_plan()
    environ = {"GITHUB_EVENT_NAME": event, "GITHUB_REF": ref, "PLAN_RELEASE_TIER": input_}
    e, changed, *_ = ci_plan.from_runner(environ)
    assert ci_plan.decide(changed, e).tier == tier


# The required check's mutants: each named by ci_status_errors.
BAD_CI_STATUS = [
    ("ci-status", "    if: always()\n", "", "ci-status is not named ci-status"),
    ("ci-status", "    name: ci-status\n", "    name: status\n", "ci-status is not named"),
    ("ci-status", ", pypi, pypi-verify, pypi-rehearsal]", ", pypi]", "ci-status does not need"),
    (
        "ci-status",
        'os.environ.get("REFUSALS") != "[]"',
        'not os.environ.get("REFUSALS")',
        "ci-status's one step",
    ),
    ("ci-status", '("success", "skipped")', '("success", "skipped", "cancelled")', "ci-status's"),
    # A tag whose publish was skipped would be green.
    (
        "ci-status",
        'if os.environ.get("PUBLISH") == "true" and',
        'if os.environ.get("PUBLISH") == "yes" and',
        "ci-status's one step",
    ),
    ("ci-status", ", same-bytes, judged,", ", same-bytes,", "ci-status does not need"),
    (
        "ci-status",
        "    permissions: {}\n",
        "    permissions:\n      contents: read\n",
        "ci-status's",
    ),
    (
        "verify",
        "    if: needs.plan.outputs.verify != '[]'\n",
        "",
        "verify does not need the plan",
    ),
    ("inputs", "    needs: plan\n", "", "inputs does not need the plan"),
    # The review is its own check: ci-status does not wait for it, and it gates on the event.
    ("ci-status", "    needs: [plan, quick,", "    needs: [plan, review, quick,",
     "ci-status needs"),
    ("ci-status", "    needs: [plan, quick,", "    needs: [plan,", "ci-status does not need"),
    ("review", "    needs: plan\n", "    needs: [plan, quick]\n", "review does not need"),
    ("review", "github.base_ref == 'dev'", "github.base_ref != 'main'", "review's if:"),
    ("review", "    if: ${{ always() && ", "    if: ${{ needs.plan.outputs.judge == 'true' && ",
     "review's if:"),
    ("review", "    name: review\n", "    name: the review\n", "review is not named review"),
    ("review", "needs.plan.outputs.review_refusals", "needs.plan.outputs.refusals",
     "review's one step"),
    ("review", '[ "$REVIEW_REFUSALS" != "[]" ]', '[ -z "$REVIEW_REFUSALS" ]', "review's one step"),
    ("plan", "      review_refusals: ${{ steps.plan.outputs.review_refusals }}\n", "",
     "the plan hands on no review_refusals"),
    ("plan", "      review_waiting: ${{ steps.plan.outputs.review_waiting }}\n", "",
     "the plan hands on no review_waiting"),
    ("plan", "      waiting: ${{ steps.plan.outputs.waiting }}\n", "",
     "the plan hands on no waiting"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("job", "old", "new", "error"), BAD_CI_STATUS, ids=[b[3] for b in BAD_CI_STATUS]
)
def test_the_ci_status_scan_names_each_breach(job, old, new, error) -> None:
    needs.need("release workflow")
    errors = scan.ci_status_errors(_in_job(REAL_WORKFLOW, job, old, new))
    assert any(e.startswith(error) for e in errors), errors


# A pushed tag's run: each mutant named by tag_run_errors.
PYPI_LIMIT_STEP = scan.PYPI_LIMIT_STEP
TAG_PROOF_RUN = 'uv run python tests/harness/gather.py --prove-set "$sums" "$wasm"'
BAD_TAG_RUN = [
    ("plan", "      publish: ${{ steps.plan.outputs.publish }}\n", "",
     "the plan hands on no publish"),
    ("inputs", " || needs.plan.outputs.rebuild == 'true'", "", "inputs's if:"),
    ("build", " || needs.plan.outputs.rebuild == 'true'", "", "build's if:"),
    # The tree held after the compile, or on every run, or not at all.
    ("build", "        if: github.event_name == 'push' && github.ref_type == 'tag'\n", "",
     "build does not run"),
    ("build", " --prove-set --tree-only", " --prove-set", "build does not run"),
    # The build shard on a tag, with no gather to read its record.
    ("rebuild-linux-x86-64", "        if: needs.plan.outputs.build == 'true'\n", "",
     "rebuild-linux-x86-64's step 'The build shard'"),
    ("judged", "    needs: [plan, build, same-bytes]\n", "    needs: [plan, build]\n",
     "judged does not need"),
    ("judged", "    if: needs.plan.outputs.publish == 'true'\n",
     "    if: needs.plan.outputs.rebuild == 'true'\n", "judged's if:"),
    ("judged", "fetch-depth: 2", "fetch-depth: 1", "judged does not check out"),
    # The release assets' SHA256SUMS (which lists the wheel) in place of the set's own.
    ("judged", 'sha256sum "$1/SHA256SUMS"', "sha256sum release-assets/SHA256SUMS",
     "judged does not run"),
    ("judged", TAG_PROOF_RUN, 'uv run python tests/harness/gather.py --prove-set "$sums" "$sums"',
     "judged does not run"),
    ("judged", TAG_PROOF_RUN, "uv run python tests/harness/gather.py --prove-set --tree-only",
     "judged does not run"),
    ("attest", "judged, pypi-rehearsal]", "pypi-rehearsal]", "attest does not need judged"),
    ("publish", "attest, judged]", "attest]", "publish does not need judged"),
    # The wheel's limit: read from another condition than pypi's, from no variable, or skipped.
    ("judged", "TO_PYPI: ${{ vars.PYPI_PUBLISH == 'true' }}", "TO_PYPI: ${{ vars.PYPI_PUBLISH }}",
     "judged does not run 'The wheel is within"),
    ("judged", "          TO_PYPI: ${{ vars.PYPI_PUBLISH == 'true' }}\n", "",
     "judged does not run 'The wheel is within"),
    ("judged", "${{ vars.PYPI_FILE_LIMIT_GRANTED }}", "268435456",
     "judged does not run 'The wheel is within"),
    ("judged", f"      - name: {PYPI_LIMIT_STEP}\n",
     f"      - name: {PYPI_LIMIT_STEP}\n        if: vars.PYPI_PUBLISH == 'true'\n",
     "judged does not run 'The wheel is within"),
    ("judged", f"      - name: {PYPI_LIMIT_STEP}\n", "      - name: The wheel's size\n",
     "judged does not run 'The wheel is within"),
    ("judged", f"      - name: {PYPI_LIMIT_STEP}\n",
     f"      - name: {PYPI_LIMIT_STEP}\n        continue-on-error: true\n",
     "judged does not run 'The wheel is within"),
]  # fmt: skip


def test_the_real_workflow_holds_the_tag_run_rules() -> None:
    needs.need("release workflow")
    assert scan.tag_run_errors(REAL_WORKFLOW) == []


@pytest.mark.parametrize(
    ("job", "old", "new", "error"), BAD_TAG_RUN, ids=[b[3] for b in BAD_TAG_RUN]
)
def test_the_tag_run_scan_names_each_breach(job, old, new, error) -> None:
    needs.need("release workflow")
    errors = scan.tag_run_errors(_in_job(REAL_WORKFLOW, job, old, new))
    assert any(e.startswith(error) for e in errors), errors


# The build, the rebuilds and the gather's needs, as the reuse rules hold them.
SET_CACHE_WORKFLOW = (paths.REPO / ".github" / "workflows" / "set-cache.yml").read_text()
ZERO_PATCH_NAME = "      - name: The source trees are their tarballs plus the recorded patches\n"
SHARD_NAME = "      - name: The build shard\n"


def _reuse_errors(text: str) -> list[str]:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "set_key_for_the_reuse_rules", paths.REPO / "release" / "set_key.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return scan.release_reuse_errors(text, SET_CACHE_WORKFLOW, mod.ENV)


def _shard_after_the_wheel(text: str) -> str:
    """The x86_64 rebuild with its build shard moved after its wheel, whose copy into src/ would
    make the record's tree unclean."""
    wheel = "      - id: wheel\n"
    start = text.index("\n  rebuild-linux-x86-64:\n")
    begin = text.index(SHARD_NAME, start)
    step = text[begin : text.index("      - ", begin + len(SHARD_NAME))]
    rest = text[:begin] + text[begin + len(step) :]
    at = rest.index(wheel, start)
    return rest[:at] + step + rest[at:]


BAD_REUSE = [
    ("build", "    needs: [plan, inputs]\n", "    needs: [plan, inputs, quick]\n",
     "R3: build does not need the plan and inputs alone"),
    ("build", "'ubuntu-24.04' || 'ubuntu-24.04-arm' }}",
     "'ubuntu-24.04' || needs.plan.outputs.rebuild == 'true' && 'macos-15'"
     " || 'ubuntu-24.04-arm' }}",
     "R3: build's runs-on"),
    ("rebuild-linux-x86-64", "          fetch-depth: 0 # the build shard's rules read the"
     " checkout's history\n", "", "R4: rebuild-linux-x86-64 does not check out the whole history"),
    ("rebuild-linux-x86-64", ZERO_PATCH_NAME, "      - name: The trees\n",
     "R4: rebuild-linux-x86-64 does not run, in order"),
    ("rebuild-macos-arm64", ZERO_PATCH_NAME, "      - name: The trees\n",
     "R4: rebuild-macos-arm64 does not run, in order"),
    ("rebuild-macos-arm64", "            -k test_source_tree_matches_its_tarball",
     "            -k test_source_tree", "R4: rebuild-macos-arm64's zero-patch step is not"),
    ("rebuild-macos-arm64", "    needs: plan\n", "    needs: [plan, build]\n",
     "R4: rebuild-macos-arm64 needs another job than the plan"),
    ("rebuild-linux-x86-64", "--shard=build --progress-latest",
     "--shard=build -k tree --progress-latest",
     "R4: rebuild-linux-x86-64's step 'The build shard' does not run the build shard alone"),
    ("gather", "rebuild-linux-x86-64, judge-macos", "rebuild-linux-x86-64, same-bytes, judge-macos",
     "R6: gather does not need rebuild-linux-x86-64, or needs same-bytes"),
    ("gather", "build, rebuild-linux-x86-64, judge-macos", "build, judge-macos",
     "R6: gather does not need rebuild-linux-x86-64"),
    ("ci-status", "rebuild-macos-arm64, same-bytes, judged", "rebuild-macos-arm64, judged",
     "R6: ci-status does not need same-bytes"),
]  # fmt: skip


def test_the_real_workflow_holds_the_reuse_rules() -> None:
    needs.need("release workflow")
    assert _reuse_errors(REAL_WORKFLOW) == []


@pytest.mark.parametrize(("job", "old", "new", "error"), BAD_REUSE, ids=[b[3] for b in BAD_REUSE])
def test_the_reuse_scan_names_each_breach(job, old, new, error) -> None:
    needs.need("release workflow")
    errors = _reuse_errors(_in_job(REAL_WORKFLOW, job, old, new))
    assert any(e.startswith(error) for e in errors), errors


def test_a_job_of_its_own_that_builds_from_the_pins_is_named() -> None:
    """The build shard runs in the x86_64 rebuild: a build-shard job compiling a fourth time is
    a breach."""
    needs.need("release workflow")
    start = REAL_WORKFLOW.index("\n  rebuild-macos-arm64:\n")
    end = REAL_WORKFLOW.index("\n  same-bytes:\n")
    extra = REAL_WORKFLOW[start:end].replace("  rebuild-macos-arm64:", "  build-shard:", 1)
    text = REAL_WORKFLOW[:end] + extra + REAL_WORKFLOW[end:]
    errors = _reuse_errors(text)
    assert "R4: build-shard builds from the pins, and is not the build or a rebuild" in errors


def test_the_build_shard_runs_before_the_x86_64_rebuilds_wheel() -> None:
    needs.need("release workflow")
    errors = _reuse_errors(_shard_after_the_wheel(REAL_WORKFLOW))
    assert any(e.startswith("R4: rebuild-linux-x86-64 does not run, in order") for e in errors)


def test_a_paths_filter_or_another_concurrency_is_named() -> None:
    needs.need("release workflow")
    filtered = REAL_WORKFLOW.replace(
        "    branches: [dev, main]\n", "    branches: [dev, main]\n    paths: [src/**]\n", 1
    )
    assert "the workflow has a paths: filter on a trigger" in scan.ci_status_errors(filtered)
    always = REAL_WORKFLOW.replace(
        "  cancel-in-progress: ${{ github.event_name == 'pull_request' }}\n",
        "  cancel-in-progress: true\n",
        1,
    )
    assert any(e.startswith("the concurrency is not") for e in scan.ci_status_errors(always))


# The build's pins read by exact name, meson that never downloads, curl that keeps HTTPS, every
# download read through its pin, and the release's inner-file check and re-verify.


def test_a_pin_looked_up_by_a_pattern_is_named(work) -> None:
    good = write(work, "scripts/a.sh", 'pin_line "$1" > "$B/.pin-check"\n')
    bad = write(
        work, "scripts/b.sh", '#!/bin/sh\nsha=$(grep "  $w\\$" "$D/SHA256SUMS" | cut -c1-64)\n'
    )
    other = write(
        work, "scripts/c.sh", 'grep -Fqx "$name: OK" "$checked"\n# grep "  $1\\$" SHA256SUMS\n'
    )
    assert scan.pin_lookup_hits([good, other], work) == []
    assert scan.pin_lookup_hits([bad], work) == [
        'scripts/b.sh:2: sha=$(grep "  $w\\$" "$D/SHA256SUMS" | cut -c1-64)'
    ]


WRAP_COMMON = 'MESON_WRAP="--wrap-mode=nodownload"\n'
WRAP_STEPS = {
    "common.sh": WRAP_COMMON,
    "37_plot_libs.sh": (
        "build() {\n"
        '  meson setup "$dir" "$src" ${wrap:-$MESON_WRAP} --cross-file x\n'
        "}\n"
        "wrap=--wrap-mode=nofallback\n"
        'build "$B/harfbuzz" "$B/harfbuzz-build"\n'
        "unset wrap\n"
    ),
    "40_numpy.sh": '"$HOSTPY" "$MESON" setup "$BUILD" $MESON_WRAP --cross-file x \\\n  -Da=b\n',
    "55_matplotlib.sh": (
        "CONTOURPY_TGZ=$(pinned contourpy-1.4.0.tar.gz)\n"
        'meson setup "$B/matplotlib-build" $MESON_WRAP --cross-file x\n'
        'C="$B/contourpy-1.4.0"\n'
        '  meson setup "$B/contourpy-build" --cross-file x\n'
        "# meson setup in a comment counts for nothing\n"
    ),
    "60_link.sh": 'WRAP="-Wl,--wrap=__wasi_clock_time_get -Wl,--wrap=fcntl"\n',
}


def test_meson_wrap_passes_the_steps_that_cannot_download() -> None:
    assert scan.meson_wrap_errors(WRAP_STEPS) == []


BAD_WRAPS = [
    ("common.sh", WRAP_COMMON, 'MESON_WRAP="--wrap-mode=default"\n', "common.sh does not set"),
    ("40_numpy.sh", " $MESON_WRAP", "", "40_numpy.sh:1: a meson configure without $MESON_WRAP"),
    (
        "37_plot_libs.sh",
        "wrap=--wrap-mode=nofallback",
        "wrap=--wrap-mode=forcefallback",
        "37_plot_libs.sh:4: wrap=--wrap-mode=forcefallback is not",
    ),
    (
        "55_matplotlib.sh",
        "contourpy-1.4.0",
        "contourpy-1.5.0",
        "55_matplotlib.sh:4: contourpy's configure is exempt only for contourpy-1.4.0",
    ),
    (
        "55_matplotlib.sh",
        'matplotlib-build" $MESON_WRAP',
        'matplotlib-build"',
        "55_matplotlib.sh:2: a meson configure without $MESON_WRAP",
    ),
]


@pytest.mark.parametrize(("name", "old", "new", "error"), BAD_WRAPS)
def test_meson_wrap_names_each_breach(name, old, new, error) -> None:
    """Each fixture fails one way: the variable's mode, a configure without it, another mode in
    `wrap=`, contourpy's exemption once its unpacked folder is bumped, and a configure in the
    exempt step that is not contourpy's."""
    steps = dict(WRAP_STEPS)
    assert old in steps[name], (name, old)
    steps[name] = steps[name].replace(old, new, 1)
    errors = scan.meson_wrap_errors(steps)
    assert len(errors) == 1 and errors[0].startswith(error), errors


def test_meson_wrap_needs_a_configure_to_read() -> None:
    assert scan.meson_wrap_errors({"common.sh": WRAP_COMMON}) == [
        "no meson setup line under scripts/steps/"
    ]


CURL_GOOD = (
    "get() {\n"
    '  if ! command -v curl > /dev/null 2>&1; then echo "no curl on PATH"; fi\n'
    "  curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 --retry 3 \\\n"
    '    -o "$D/$2.part" "$1"\n'
    "}\n"
    "# curl -fsSL http://example.org in a comment counts for nothing\n"
    "curl --version | head -n 1\n"
)


def test_curl_keeps_https(work) -> None:
    good = write(work, "scripts/get.sh", CURL_GOOD)
    flow = write(work, ".github/workflows/w.yml", "    steps:\n      - run: curl --version\n")
    assert scan.curl_flag_errors([good, flow], work) == []
    assert [n for n, _ in scan.curl_lines(CURL_GOOD)] == [3]


@pytest.mark.parametrize("flag", scan.CURL_FLAGS)
def test_curl_without_a_flag_is_named(work, flag) -> None:
    bad = write(work, "scripts/get.sh", CURL_GOOD.replace(f" {flag}", "", 1))
    assert scan.curl_flag_errors([bad], work) == [f"scripts/get.sh:3: curl without {flag}"]
    flow = write(work, "w.yml", "      - run: curl -fsSL https://x -o y\n")
    assert scan.curl_flag_errors([flow], work)[0].startswith("w.yml:1: curl without --proto")


READS_GOOD = """
import zipfile
def pinned_bytes(d, name):
    rows = (d / "SHA256SUMS").read_text().splitlines()
    return (d / name).read_bytes()
def main():
    b, d = root / "build", root / "downloads"
    pins = (d / "SHA256SUMS").read_text()
    tree = (b / "zlib" / "LICENSE").read_bytes()
    terms = pinned_bytes(d, "terms.txt")
    nested = zipfile.ZipFile(io.BytesIO(pinned_bytes(d, "x.whl")))
"""


def test_a_download_read_without_its_pin_is_named() -> None:
    assert scan.downloads_read_hits(READS_GOOD, "a.py") == []
    for line, shown in (
        ('    t = (d / "terms.txt").read_bytes()\n', "(d / 'terms.txt').read_bytes()"),
        ("    z = zipfile.ZipFile(d / wheel)\n", "zipfile.ZipFile(d / wheel)"),
        ('    f = open(d / "x")\n', "open(d / 'x')"),
        ("    n = [(d / n).read_text() for n in NAMES]\n", "(d / n).read_text()"),
    ):
        hits = scan.downloads_read_hits(READS_GOOD + line, "a.py")
        assert hits == [f"a.py:12: {shown}"], hits


SAME_BYTES_GOOD = """jobs:
  build:
    steps:
      - name: The source trees are their tarballs plus the recorded patches
        run: |
          uv run pytest -q tests/checks/test_v1_5_rebuild_from_pins.py
      - name: Release assets
        run: |
          uv run --no-project python -I release/set_key.py verify build/artifacts
          uv run python release/version.py assets build/artifacts dist/wasi_python-*.whl out
  same-bytes:
    steps:
      - name: Every rebuild's SHA256SUMS is the set's, byte for byte
        run: |
          mkdir set
          tar -xJf release-assets/*.tar.xz -C set
          cmp set/wasi-python-*/SHA256SUMS rebuilds/a/SHA256SUMS
          if [ -n "$(find set -type l)" ]; then exit 1; fi
          cd set/wasi-python-*
          sha256sum --strict -c SHA256SUMS
          listed=$(awk '{print $2}' SHA256SUMS | LC_ALL=C sort)
          present=$(find . -mindepth 1 ! -type d ! -path ./SHA256SUMS | sed 's#^\\./##' \\
            | LC_ALL=C sort)
          if [ "$listed" != "$present" ]; then exit 1; fi
          for name in python.wasm python-snapshot.wasm python-stdlib.zip MANIFEST; do
            echo "$listed" | grep -qxF "$name"
          done
          echo "$listed" | grep -q '^LICENSES/'
"""


def test_the_same_bytes_inner_check_passes_a_whole_step() -> None:
    assert scan.same_bytes_inner_errors(SAME_BYTES_GOOD, paths.ARTIFACT_FILES) == []
    assert scan.producer_reverify_errors(SAME_BYTES_GOOD) == []


BAD_INNER = [
    ("          sha256sum --strict -c SHA256SUMS\n", "", "does not run sha256sum --strict"),
    ("          cd set/wasi-python-*\n", "", "does not check inside the unpacked set"),
    (" ! -type d ! -path ./SHA256SUMS", " -type f ! -name SHA256SUMS", "every file present"),
    ('"$listed" != "$present"', '"$listed" != ""', "does not compare the listed names"),
    (
        '          if [ -n "$(find set -type l)" ]; then exit 1; fi\n',
        "",
        "does not refuse a symlink",
    ),
    (" python-snapshot.wasm", "", "does not require python-snapshot.wasm"),
    (" MANIFEST;", ";", "does not require MANIFEST"),
    ("'^LICENSES/'", "'^x'", "does not require LICENSES/"),
    ("tar -xJf release-assets/*.tar.xz -C set", "tar -xf x", "does not run 'tar -xJf"),
]


@pytest.mark.parametrize(("old", "new", "error"), BAD_INNER, ids=[e for *_, e in BAD_INNER])
def test_the_same_bytes_inner_check_names_each_breach(old, new, error) -> None:
    text = SAME_BYTES_GOOD.replace(old, new, 1)
    assert text != SAME_BYTES_GOOD
    errors = scan.same_bytes_inner_errors(text, paths.ARTIFACT_FILES)
    assert any(error in e for e in errors), errors


def test_the_inner_check_reads_the_artifact_names_it_is_given() -> None:
    """A new artifact name fails the rule until the step names it."""
    errors = scan.same_bytes_inner_errors(SAME_BYTES_GOOD, (*paths.ARTIFACT_FILES, "python.cwasm"))
    assert errors == ["the same-bytes step does not require python.cwasm among the listed names"]


def test_an_inner_check_before_the_unpack_or_absent_is_refused() -> None:
    renamed = SAME_BYTES_GOOD.replace("byte for byte", "by name")
    assert scan.same_bytes_inner_errors(renamed, paths.ARTIFACT_FILES) == [
        f"same-bytes has no step {scan.SAME_BYTES_STEP!r} with a run: script"
    ]
    head = "          mkdir set\n          tar -xJf release-assets/*.tar.xz -C set\n"
    late = SAME_BYTES_GOOD.replace(head, "          mkdir set\n").replace(
        "          echo \"$listed\" | grep -q '^LICENSES/'\n",
        "          echo \"$listed\" | grep -q '^LICENSES/'\n"
        "          tar -xJf release-assets/*.tar.xz -C set\n",
    )
    errors = scan.same_bytes_inner_errors(late, paths.ARTIFACT_FILES)
    assert (
        "the same-bytes step does not run sha256sum --strict -c SHA256SUMS (after the unpack)"
        in errors
    )


VERIFY_LINE = "          uv run --no-project python -I release/set_key.py verify build/artifacts\n"
PACK_LINE = (
    "          uv run python release/version.py assets build/artifacts dist/wasi_python-*.whl out\n"
)
ZERO_PATCH = (
    "      - name: The source trees are their tarballs plus the recorded patches\n"
    "        run: |\n"
    "          uv run pytest -q tests/checks/test_v1_5_rebuild_from_pins.py\n"
)
BAD_REVERIFY = [
    (VERIFY_LINE, "", "does not run release/set_key.py verify build/artifacts first"),
    (VERIFY_LINE + PACK_LINE, PACK_LINE + VERIFY_LINE, "verify build/artifacts first"),
    (PACK_LINE, "", "does not pack the set after verifying it"),
    (ZERO_PATCH, "", "does not come after the zero-patch step"),
    ("      - name: Release assets\n", "      - name: The assets\n", "build has no step"),
]


@pytest.mark.parametrize(("old", "new", "error"), BAD_REVERIFY, ids=[e for *_, e in BAD_REVERIFY])
def test_the_producer_reverify_names_each_breach(old, new, error) -> None:
    text = SAME_BYTES_GOOD.replace(old, new, 1)
    assert text != SAME_BYTES_GOOD
    errors = scan.producer_reverify_errors(text)
    assert any(error in e for e in errors), errors


def test_a_reverify_after_the_zero_patch_step_moves_is_refused() -> None:
    late = SAME_BYTES_GOOD.replace(ZERO_PATCH, "", 1).replace(
        "  same-bytes:\n", ZERO_PATCH + "  same-bytes:\n", 1
    )
    errors = scan.producer_reverify_errors(late)
    assert errors == ["'Release assets' does not come after the zero-patch step"], errors


def test_a_symlink_check_inside_the_set_misses_the_folder_itself() -> None:
    """The folder the step enters can itself be a symlink to another place, so the check runs on
    the unpacked tree before the `cd`, never after it."""
    link = '          if [ -n "$(find set -type l)" ]; then exit 1; fi\n'
    late = SAME_BYTES_GOOD.replace(link, "", 1).replace(
        "          sha256sum --strict -c SHA256SUMS\n",
        "          sha256sum --strict -c SHA256SUMS\n" + link,
        1,
    )
    assert late != SAME_BYTES_GOOD
    assert scan.same_bytes_inner_errors(late, paths.ARTIFACT_FILES) == [
        "the same-bytes step refuses a symlink only after it enters the set's folder, which can"
        " itself be a symlink"
    ]


@pytest.mark.parametrize(
    "line",
    [
        'sha=$(grep " $w$" "$D/SHA256SUMS")',
        "sha=$(grep '   $w$' SHA256SUMS)",
        'awk -v n="$1" \'$2 ~ n\' "$D/SHA256SUMS"',
        'awk -v n="$1" \'$2~n { print }\' "$D/SHA256SUMS"',
    ],
)
def test_every_pattern_selection_of_a_pin_is_named(work, line) -> None:
    bad = write(work, "scripts/b.sh", f"#!/bin/sh\n{line}\n")
    assert scan.pin_lookup_hits([bad], work) == [f"scripts/b.sh:2: {line}"]


def test_an_awk_match_in_a_multi_line_program_is_named_where_the_pins_are_read(work) -> None:
    text = "#!/bin/sh\nawk '\n  $2 ~ n { print }\n' \"$D/SHA256SUMS\"\n"
    bad = write(work, "scripts/b.sh", text)
    assert scan.pin_lookup_hits([bad], work) == ["scripts/b.sh:3: $2 ~ n { print }"]
    other = write(work, "scripts/c.sh", "#!/bin/sh\nawk '$2 ~ /x/' names.txt\n")
    assert scan.pin_lookup_hits([other], work) == []


@pytest.mark.parametrize(
    "line",
    [
        "if curl -fsSL http://x -o y; then :; fi",
        "! curl -fsSL http://x -o y",
        "X=1 curl -fsSL http://x -o y",
        "sudo curl -fsSL http://x -o y",
        "timeout 9 curl -fsSL http://x -o y",
        "command curl -fsSL http://x -o y",
        "while curl -fsSL http://x -o y; do :; done",
        "env A=b curl -fsSL http://x -o y",
    ],
)
def test_curl_behind_a_prefix_is_still_a_curl_command(work, line) -> None:
    bad = write(work, "scripts/get.sh", f"{line}\n")
    assert scan.curl_flag_errors([bad], work) == [
        "scripts/get.sh:1: curl without --proto '=https', --proto-redir '=https', --tlsv1.2"
    ]


@pytest.mark.parametrize("line", ["wget -q https://x -O y", "if wget https://x; then :; fi"])
def test_wget_is_named(work, line) -> None:
    bad = write(work, "scripts/get.sh", f"#!/bin/sh\n{line}\n")
    assert scan.curl_flag_errors([bad], work) == [
        "scripts/get.sh:2: wget, which cannot be held to HTTPS on a redirect"
    ]
    quiet = write(work, "scripts/ok.sh", '#!/bin/sh\necho "no wget here"\n# wget x\n')
    assert scan.curl_flag_errors([quiet], work) == []


# ---------------------------------------------------------------------------------------------
# The accept jobs: the record accepted with no secret, the push alone holding the key


def test_the_real_workflows_accept_jobs_hold() -> None:
    needs.need("release workflow")
    assert scan.accept_job_errors(REAL_WORKFLOW) == []


GUARD_ENV = "          RECORD_ID: ${{ needs.gather.outputs.record-id }}\n"
ADD = "          git add -- context/progress/accepted.json"
BAD_ACCEPT = [
    ("accept-record", "    permissions:\n      contents: read\n",
     "    environment: accept\n    permissions:\n      contents: read\n",
     "accept-record names an environment"),
    ("accept-record", "--claims=context/changes/", "", "accept-record does not run"),
    ("accept-record", " && needs.gather.result == 'success'", "", "accept-record's if:"),
    ("accept-record", "    needs: [plan, quick,", "    needs: [plan,",
     "accept-record does not need"),
    ("accept-record", GUARD_ENV, GUARD_ENV + "          KEY: ${{ secrets.ACCEPT_DEPLOY_KEY }}\n",
     "the secret ACCEPT_DEPLOY_KEY is named outside accept-push"),
    ("accept-push", "    environment: accept\n", "", "accept-push does not name environment"),
    ("accept-push", "    needs: [plan, accept-record]\n",
     "    needs: [plan, accept-record, gather]\n", "accept-push does not need"),
    ("accept-push", ADD, "          uv run python release/version.py show\n" + ADD,
     "accept-push runs code of the repository"),
    ("accept-push", "tip=$(git ls-remote origin refs/heads/dev | cut -f1)",
     'tip="$GITHUB_SHA"', "accept-push does not check"),
    ("accept-push", "git status --porcelain --untracked-files=all", "git diff --name-only",
     "accept-push does not check"),
    ("accept-push", "          ssh-key: ${{ secrets.ACCEPT_DEPLOY_KEY }}\n", "",
     "accept-push does not check out with the deploy key"),
]  # fmt: skip


@pytest.mark.parametrize(("job", "old", "new", "error"), BAD_ACCEPT, ids=[b[3] for b in BAD_ACCEPT])
def test_the_accept_scan_names_each_breach(job, old, new, error) -> None:
    needs.need("release workflow")
    errors = scan.accept_job_errors(_in_job(REAL_WORKFLOW, job, old, new))
    assert any(e.startswith(error) for e in errors), errors


def test_the_accept_push_runs_on_a_push_alone() -> None:
    """After the release pull request accept-record runs and accept-push does not: on a
    pull_request run the accept environment would be refused, and its workflow file is the pull
    request's own."""
    needs.need("release workflow")
    text = REAL_WORKFLOW.replace(
        " && github.event_name == 'push' && needs.accept-record", " && needs.accept-record"
    )
    assert any(e.startswith("accept-push's if:") for e in scan.accept_job_errors(text))


REAL_ACCEPT_RELEASE = (
    paths.ACCEPT_WORKFLOW_FILE.read_text() if paths.ACCEPT_WORKFLOW_FILE.is_file() else ""
)
JUDGED_TIP = 'if [ "$tip" != "$JUDGED" ]; then'


def test_the_real_release_acceptance_holds() -> None:
    needs.need("acceptance workflow")
    assert scan.accept_release_errors(REAL_ACCEPT_RELEASE) == []


BAD_ACCEPT_RELEASE = [
    ("    workflows: [wasi-python release]\n", "    workflows: [docs]\n",
     "the release acceptance does not run"),
    ("    types: [completed]\n", "    types: [requested]\n", "the release acceptance does not run"),
    ("github.event.workflow_run.conclusion == 'success' && ", "", "accept-release's if:"),
    ("github.event.workflow_run.pull_requests[0].base.ref == 'main'",
     "github.event.workflow_run.pull_requests[0].base.ref != ''", "accept-release's if:"),
    ("    environment: accept\n", "", "accept-release does not name environment"),
    ("      actions: read # the triggering run's artifacts\n",
     "      actions: read # the triggering run's artifacts\n      contents: write\n",
     "accept-release's permissions"),
    ("          ref: ${{ github.event.workflow_run.head_sha }}\n", "",
     "accept-release does not check out"),
    ("          ssh-key: ${{ secrets.ACCEPT_DEPLOY_KEY }}\n", "",
     "accept-release does not check out"),
    (JUDGED_TIP, 'if [ "$tip" != "$GITHUB_SHA" ]; then', "accept-release does not check"),
    ("git status --porcelain --untracked-files=all", "git diff --name-only",
     "accept-release does not check"),
    ("          git add -- context/progress/accepted.json",
     "          uv run python release/version.py show\n          git add -- "
     "context/progress/accepted.json", "accept-release runs code of the repository"),
    ("JUDGED, the head the release pull request judged: nothing is pushed, and the release pull "
     "request runs again on dev's tip\"\n            exit 1",
     "JUDGED, the head the release pull request judged: nothing is pushed, and the release pull "
     "request runs again on dev's tip\"\n            exit 0", "accept-release succeeds"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("old", "new", "error"), BAD_ACCEPT_RELEASE, ids=[b[2] + b[0][:20] for b in BAD_ACCEPT_RELEASE]
)
def test_the_release_acceptance_scan_names_each_breach(old, new, error) -> None:
    needs.need("acceptance workflow")
    assert old in REAL_ACCEPT_RELEASE, old
    errors = scan.accept_release_errors(REAL_ACCEPT_RELEASE.replace(old, new, 1))
    assert any(e.startswith(error) for e in errors), errors


def test_only_the_release_acceptance_may_hold_the_key_beside_accept_push() -> None:
    needs.need("acceptance workflow", "release workflow")
    others = {"accept-release.yml": REAL_ACCEPT_RELEASE, "docs.yml": "environment: accept\n"}
    errors = scan.accept_job_errors(REAL_WORKFLOW, others)
    assert errors == [
        "the secret ACCEPT_DEPLOY_KEY or the accept environment is named in docs.yml"
    ], errors


def test_another_job_in_the_accept_environment_is_named() -> None:
    needs.need("release workflow")
    text = _in_job(
        REAL_WORKFLOW,
        "verify",
        "    permissions:\n",
        "    environment: accept\n    permissions:\n",
    )
    errors = scan.accept_job_errors(text)
    assert "verify names the accept environment, which only accept-push may" in errors, errors


def test_the_real_workflows_weekly_run_holds() -> None:
    needs.need("release workflow")
    assert scan.weekly_errors(REAL_WORKFLOW) == []


def test_the_real_workflows_red_run_issue_holds() -> None:
    needs.need("release workflow")
    assert scan.red_run_issue_errors(REAL_WORKFLOW) == []


BAD_WEEKLY = [
    ("accept-record", "needs.plan.outputs.accept == 'true'", "needs.plan.outputs.full == 'true'",
     "accept-record does not run on the plan's accept output"),
]  # fmt: skip


@pytest.mark.parametrize(("job", "old", "new", "error"), BAD_WEEKLY, ids=[b[3] for b in BAD_WEEKLY])
def test_the_weekly_scan_names_each_breach(job, old, new, error) -> None:
    needs.need("release workflow")
    errors = scan.weekly_errors(_in_job(REAL_WORKFLOW, job, old, new))
    assert any(e.startswith(error) for e in errors), errors


BAD_RED_RUN = [
    ("red-run-issue", "    permissions:\n      issues: write\n",
     "    permissions:\n      issues: write\n      contents: write\n",
     "red-run-issue's permissions"),
    ("red-run-issue", "needs.plan.outputs.weekly == 'true' && ", "", "red-run-issue's if:"),
    ("red-run-issue", " || (needs.plan.outputs.accept == 'true' && github.event_name == 'push')",
     "", "red-run-issue's if:"),
    ("red-run-issue", "gh issue comment", "echo", "red-run-issue does not comment"),
    ("red-run-issue", "gh issue close", "echo", "red-run-issue does not close"),
    ("red-run-issue", "needs.gather.result == 'success' && ", "", "red-run-issue's close step"),
    ("red-run-issue", "        if: ${{ contains(needs.*.result, 'failure') || ",
     "        if: ${{ ", "red-run-issue's open step"),
]  # fmt: skip


@pytest.mark.parametrize(
    ("job", "old", "new", "error"),
    BAD_RED_RUN,
    ids=[b[3] + str(i) for i, b in enumerate(BAD_RED_RUN)],
)
def test_the_red_run_issue_scan_names_each_breach(job, old, new, error) -> None:
    needs.need("release workflow")
    errors = scan.red_run_issue_errors(_in_job(REAL_WORKFLOW, job, old, new))
    assert any(e.startswith(error) for e in errors), errors


MERGE_OUTPUTS = {"weekly": "false", "accept": "true"}
WEEKLY_OUTPUTS = {"weekly": "true", "accept": "false"}
PULL_REQUEST = {"event_name": "pull_request", "ref": "refs/pull/9/merge", "base_ref": "dev"}
SCHEDULE = {"event_name": "schedule", "ref": "refs/heads/dev", "ref_type": "branch"}


def test_the_red_run_issue_opens_on_a_red_merge_or_weekly_run_and_closes_on_a_green_merge() -> None:
    needs.need("release workflow")

    def acts(outputs, context, red):
        return scan.red_run_issue_acts(REAL_WORKFLOW, outputs, context, red)

    assert acts(MERGE_OUTPUTS, PUSH_DEV, red=True) == {"open"}
    assert acts(MERGE_OUTPUTS, PUSH_DEV, red=False) == {"close"}
    assert acts(WEEKLY_OUTPUTS, SCHEDULE, red=True) == {"open"}
    assert acts(WEEKLY_OUTPUTS, SCHEDULE, red=False) == set()
    quiet = {"weekly": "false", "accept": "false"}
    assert acts(quiet, PULL_REQUEST, red=True) == set()
    assert acts(quiet, PUSH_DEV, red=True) == set()
    # The release pull request accepts too, but it is no push: its red run opens nothing.
    assert acts(MERGE_OUTPUTS, {**PULL_REQUEST, "base_ref": "main"}, red=True) == set()


def test_a_merges_run_whose_plan_failed_opens_the_issue_and_no_other_run_does() -> None:
    needs.need("release workflow")

    def acts(context):
        return scan.red_run_issue_acts(REAL_WORKFLOW, {}, context, red=True, plan_failed=True)

    assert acts(PUSH_DEV) == {"open"}
    assert acts(PULL_REQUEST) == set()
    assert acts(SCHEDULE) == set()
    assert acts({**PUSH_DEV, "ref": "refs/tags/v0.1.3", "ref_type": "tag"}) == set()


def test_a_workflow_without_the_weekly_input_is_named() -> None:
    needs.need("release workflow")
    text = REAL_WORKFLOW.replace(scan.WEEKLY_INPUT, "", 1)
    assert "workflow_dispatch has no weekly input" in scan.weekly_errors(text)


def test_quick_and_the_acceptance_push_are_named_when_they_break_the_quiet_acceptance() -> None:
    """A push of the accepted state alone runs the plan and nothing that judges: quick gates on
    the plan's acceptance output; the acceptance's push carries no skip word, which would also
    skip a release pull request whose head it is."""
    needs.need("release workflow")
    no_gate = _in_job(
        REAL_WORKFLOW, "quick", "    if: needs.plan.outputs.acceptance != 'true'\n", ""
    )
    assert any(e.startswith("quick does not") for e in scan.accept_job_errors(no_gate))
    marked = _in_job(
        REAL_WORKFLOW,
        "accept-push",
        ADD,
        "          echo 'x [skip ci]'\n" + ADD,
    )
    assert any("skip word" in e for e in scan.accept_job_errors(marked))


# ---------------------------------------------------------------------------------------------
# Which jobs run, from the plan's outputs and the event, as GitHub evaluates each job's if:

ACCEPTANCE_OUTPUTS = {"acceptance": "true", "judge": "false", "build": "false", "rebuild": "false",
                      "full": "false", "accept": "false", "weekly": "false", "macos": "[]",
                      "linux": "[]", "windows": "[]", "release": "[]", "verify": "[]"}  # fmt: skip
PUSH_DEV = {"event_name": "push", "ref": "refs/heads/dev", "ref_type": "branch", "base_ref": ""}


def test_the_acceptance_push_runs_the_plan_and_ci_status_alone() -> None:
    needs.need("release workflow")
    assert scan.jobs_that_run(REAL_WORKFLOW, ACCEPTANCE_OUTPUTS, PUSH_DEV) == {"plan", "ci-status"}


def test_a_quick_that_is_not_gated_runs_on_the_acceptance_push() -> None:
    needs.need("release workflow")
    ungated = _in_job(
        REAL_WORKFLOW, "quick", "    if: needs.plan.outputs.acceptance != 'true'\n", ""
    )
    assert "quick" in scan.jobs_that_run(ungated, ACCEPTANCE_OUTPUTS, PUSH_DEV)


def test_jobs_that_run_reads_status_functions_and_skipped_needs() -> None:
    text = (
        "jobs:\n"
        "  a:\n    if: needs.plan.outputs.x == 'true'\n    runs-on: u\n"
        "  b:\n    needs: [a]\n    runs-on: u\n"
        "  c:\n    needs: [a]\n    if: always()\n    runs-on: u\n"
        "  d:\n    needs: [a, c]\n    if: ${{ !cancelled() && needs.a.result == 'skipped' }}\n"
        "    runs-on: u\n"
        "  e:\n    if: github.event_name == 'push' && !startsWith(github.ref, 'refs/tags/')\n"
        "    runs-on: u\n"
    )
    assert scan.jobs_that_run(text, {"x": "false"}, PUSH_DEV) == {"c", "d", "e"}
    assert scan.jobs_that_run(text, {"x": "true"}, PUSH_DEV) == {"a", "b", "c", "e"}
    with pytest.raises(ValueError, match="cannot evaluate"):
        scan.jobs_that_run("jobs:\n  a:\n    if: hashFiles('x')\n", {}, PUSH_DEV)


# ---------------------------------------------------------------------------------------------
# The release pull request's build checks now what its tag will

TAG_FREE = 'if git rev-parse -q --verify "refs/tags/v$version" > /dev/null; then'


def test_the_real_release_pull_requests_version_step_holds() -> None:
    needs.need("release workflow")
    assert scan.release_version_errors(REAL_WORKFLOW) == []


@pytest.mark.parametrize(
    "old",
    [
        TAG_FREE,
        'uv run python release/version.py check --tag "v$version"',
        "git merge-base --is-ancestor origin/main HEAD",
        'elif [ "$GITHUB_BASE_REF" = main ]; then',
    ],
)
def test_the_release_version_scan_names_each_missing_check(old) -> None:
    needs.need("release workflow")
    text = _in_job(REAL_WORKFLOW, "build", old, "true")
    assert scan.release_version_errors(text), old


QUICK_LINT = "      - name: lint\n"
QUICK_RULES = "      - name: The rules checks\n"
RUNS_ON = "    runs-on: ubuntu-24.04\n"
QUICK_GATE = "    if: needs.plan.outputs.acceptance != 'true'\n"
LINT_LINE = "run: uv run pytest -p no:cacheprovider -q tests/lint\n"
BAD_LINT_STEP = [
    ("quick", QUICK_LINT, QUICK_LINT + "        if: false\n", "quick's lint step has if:"),
    ("quick", QUICK_LINT, QUICK_LINT + "        continue-on-error: true\n", "quick's lint step"),
    ("quick", QUICK_RULES, QUICK_RULES + "        continue-on-error: true\n", "quick's rules"),
    ("quick", RUNS_ON, "    continue-on-error: true\n" + RUNS_ON, "quick has continue-on-error"),
    ("quick", QUICK_GATE, "    if: false\n", "quick has if: other than"),
    (
        "quick",
        LINT_LINE,
        LINT_LINE.replace("lint\n", "lint || true\n"),
        "quick has no step named lint",
    ),
]


def test_the_real_quick_job_runs_lint_and_the_rules_unsilenced() -> None:
    needs.need("release workflow")
    assert scan.lint_step_errors(REAL_WORKFLOW) == []


@pytest.mark.parametrize(
    ("job", "old", "new", "error"), BAD_LINT_STEP, ids=[b[3] for b in BAD_LINT_STEP]
)
def test_the_lint_step_scan_names_each_silencing(job, old, new, error) -> None:
    needs.need("release workflow")
    errors = scan.lint_step_errors(_in_job(REAL_WORKFLOW, job, old, new))
    assert any(e.startswith(error) for e in errors), errors


# ---------------------------------------------------------------------------------------------
# The type checker's escapes: counted wherever a comment holds one, and each one's shape

ESCAPES = '''\
"""A module whose docstring says type: ignore, which is no comment."""

a = 1  # type: ignore
b = 2  # type: ignore[assignment]
c = 3  # type: ignore[assignment, misc]  # the stubs lack it
d = 4  #type:ignore
e = 5  # noqa: E501  # type: ignore[misc]  # after another tool's comment
f = "# type: ignore in a string"
'''


def test_type_ignores_are_counted_in_comments_bare_or_coded(work) -> None:
    p = write(work, "src/pkg/m.py", ESCAPES)
    found = scan.type_ignores([p], work)
    assert [line.split(":")[1] for line in found] == ["3", "4", "5", "6", "7"], found
    assert found[0] == "src/pkg/m.py:3: # type: ignore", found


def test_a_type_ignore_without_its_code_or_reason_is_named(work) -> None:
    p = write(work, "src/pkg/m.py", ESCAPES)
    named = scan.type_ignore_shape_errors([p], work)
    assert [line.split(":")[1] for line in named] == ["3", "4", "6"], named


# Rule 17's one exception: the review job and ci-status, red while a review waits, nothing needing
# either. Each mutant below lets a check carry on past a failure that stops something, or a
# failure that is not a wait, and rule 17 names it.
REVIEW_CONTINUE = f"    continue-on-error: {scan.WAITING_CONTINUE['review']}\n"
STATUS_CONTINUE = f"    continue-on-error: {scan.WAITING_CONTINUE['ci-status']}\n"
BAD_WAITING = [
    ("review", REVIEW_CONTINUE, "    continue-on-error: true\n", "review's continue-on-error"),
    ("ci-status", "!contains(needs.*.result, 'failure') && ", "", "ci-status's continue-on-error"),
    ("ci-status", "needs.plan.outputs.waiting ==", "needs.plan.outputs.review_waiting ==",
     "ci-status's continue-on-error"),
    ("gather", "    needs: [", "    needs: [review, ", "gather needs review"),
    ("quick", "    timeout-minutes: 30\n", "    timeout-minutes: 30\n" + REVIEW_CONTINUE,
     "rule 17: the workflow has a continue-on-error"),
]  # fmt: skip


def _rule_17(text: str) -> list[str]:
    return [e for e in _binding(text) if e.startswith("rule 17")]


def test_the_real_workflows_waiting_checks_pass_rule_17() -> None:
    needs.need("release workflow")
    assert REVIEW_CONTINUE in REAL_WORKFLOW and STATUS_CONTINUE in REAL_WORKFLOW
    assert _rule_17(REAL_WORKFLOW) == []


@pytest.mark.parametrize(
    ("job", "old", "new", "error"), BAD_WAITING, ids=[b[3] for b in BAD_WAITING]
)
def test_rule_17_names_each_breach_of_its_one_exception(job, old, new, error) -> None:
    needs.need("release workflow")
    mutant = _in_job(REAL_WORKFLOW, job, old, new)
    assert mutant != REAL_WORKFLOW
    assert any(e.startswith(error) or error in e for e in _rule_17(mutant)), _rule_17(mutant)


# The Rust build's rules: each firing on a planted fault and quiet on the good input.

LOCK = """# This file is automatically @generated by Cargo.
version = 4

[[package]]
name = "itoap"
version = "1.0.1"
source = "registry+https://github.com/rust-lang/crates.io-index"
checksum = "aa"

[[package]]
name = "rust_modules"
version = "0.1.0"
dependencies = [
 "itoap",
]
"""
CRATE_GET = "get https://static.crates.io/crates/itoap/itoap-1.0.1.crate\n"


def test_every_crates_io_package_has_its_pin_and_its_address() -> None:
    pins = {"itoap-1.0.1.crate": "aa"}
    assert scan.crate_pin_errors(LOCK, pins, CRATE_GET) == []
    assert scan.crate_pin_errors(LOCK, {}, CRATE_GET) == [
        "itoap-1.0.1.crate: a package of recipes/rust/Cargo.lock with no pin"
    ]
    assert scan.crate_pin_errors(LOCK, {"itoap-1.0.1.crate": "bb"}, CRATE_GET) == [
        "itoap-1.0.1.crate: its pin is not the lock's checksum"
    ]
    mirror = "get https://mirror.example/itoap-1.0.1.crate\n"
    assert scan.crate_pin_errors(LOCK, pins, mirror) == [
        "itoap-1.0.1.crate: not fetched from "
        "https://static.crates.io/crates/itoap/itoap-1.0.1.crate"
    ]
    stray = {**pins, "ryu-1.0.20.crate": "cc"}
    assert scan.crate_pin_errors(LOCK, stray, CRATE_GET) == [
        "ryu-1.0.20.crate: a crate pin recipes/rust/Cargo.lock does not name"
    ]


def rust_conf(version: str = "1.100.0", panic: str = "unwind") -> str:
    lines = [
        f"LINUX_X86_64_RUSTC_ARCHIVE=rustc-{version}-x86_64-unknown-linux-gnu.tar.xz",
        f"LINUX_X86_64_CARGO_ARCHIVE=cargo-{version}-x86_64-unknown-linux-gnu.tar.xz",
        f"LINUX_X86_64_RUST_STD_ARCHIVE=rust-std-{version}-x86_64-unknown-linux-gnu.tar.xz",
        "RUST_VERSION=1.100.0",
        f"RUST_PANIC={panic}",
        "RUST_SRC_ARCHIVE=rust-src-1.100.0.tar.xz",
        "RUST_STD_WASIP1_ARCHIVE=rust-std-1.100.0-wasm32-wasip1.tar.xz",
    ]
    return "\n".join(lines) + "\n"


def rust_gets(conf: str, base: str = "https://static.rust-lang.org/dist/2026-11-12/") -> str:
    files = [line.split("=", 1)[1] for line in conf.splitlines() if "_ARCHIVE=" in line]
    return "".join(f"get {base}{f}\n" for f in files)


def test_the_rust_archives_are_at_rust_version_pinned_and_from_the_dist_server() -> None:
    conf = rust_conf()
    files = [line.split("=", 1)[1] for line in conf.splitlines() if "_ARCHIVE=" in line]
    assert scan.rust_toolchain_errors(conf, rust_gets(conf), files) == []
    old = rust_conf(version="1.99.0")
    old_files = [line.split("=", 1)[1] for line in old.splitlines() if "_ARCHIVE=" in line]
    assert scan.rust_toolchain_errors(old, rust_gets(old), old_files) == [
        f"LINUX_X86_64_{n}: {f} is not at RUST_VERSION 1.100.0"
        for n, f in zip(scan.RUST_HOST_NAMES, old_files[:3], strict=True)
    ]
    assert scan.rust_toolchain_errors(conf, rust_gets(conf), files[1:]) == [
        f"LINUX_X86_64_RUSTC_ARCHIVE: {files[0]} is not pinned"
    ]
    mirror = rust_gets(conf, "https://mirror.example/")
    assert len(scan.rust_toolchain_errors(conf, mirror, files)) == len(files)
    assert scan.rust_toolchain_errors("", "", []) == ["line.conf: no RUST_VERSION"]


STEP_52_TEXT = 'RUSTFLAGS_TARGET="-Cpanic=$RUST_PANIC"\n'


@pytest.mark.parametrize(
    ("panic", "texts", "error"),
    [
        ("unwind", {}, None),
        ("abort", {}, None),
        ("", {}, "line.conf: RUST_PANIC is not unwind or abort"),
        ("unwind", {scan.STEP_52: "x=1\n"}, f"{scan.STEP_52}: not exactly one -Cpanic=$RUST_PANIC"),
        (
            "unwind",
            {scan.STEP_52: STEP_52_TEXT + 'X="-Cpanic=abort"\n'},
            f"{scan.STEP_52}: not exactly one -Cpanic=$RUST_PANIC",
        ),
        (
            "unwind",
            {"scripts/steps/60_link.sh": 'F="-C panic=abort"\n'},
            "scripts/steps/60_link.sh: sets -Cpanic; only step 52 passes RUST_PANIC",
        ),
        (
            "unwind",
            {"recipes/rust/Cargo.toml": '[profile.release]\npanic = "abort"\n'},
            "recipes/rust/Cargo.toml: a panic key; only step 52 passes RUST_PANIC",
        ),
        ("unwind", {"recipes/rust/Cargo.toml": '# panic = "abort"\n'}, None),
    ],
)
def test_the_panic_strategy_is_set_once_by_step_52(panic, texts, error) -> None:
    texts = {scan.STEP_52: STEP_52_TEXT, **texts}
    found = scan.panic_switch_errors(rust_conf(panic=panic), texts)
    assert found == ([error] if error else [])


def step_52_good() -> str:
    lines = [w for w in scan.STEP_52_WORDS if not w.startswith('"$OBJS"')]
    gates = [
        f'python3 x.py {w}a.a || die "gate"' for w in scan.STEP_52_WORDS if w.startswith('"$OBJS"')
    ]
    return "\n".join(lines) + "\n\n" + "\n\n".join(gates) + "\n"


def rust_texts(s52: str | None = None) -> dict[str, str | None]:
    texts: dict[str, str | None] = {scan.STEP_52: step_52_good() if s52 is None else s52}
    for rel, words in scan.GATE_WORDS.items():
        texts[rel] = "\n".join(f"{w} a || die x" for w in words) + "\n"
    return texts


def test_step_52_builds_offline_and_every_gate_runs() -> None:
    assert scan.rust_step_errors(rust_texts()) == []
    online = step_52_good().replace("--frozen --offline", "--locked")
    assert scan.rust_step_errors(rust_texts(online)) == [
        f"{scan.STEP_52}: no '--frozen --offline': its cargo build runs frozen and offline"
    ]
    one_online = step_52_good() + '"$RUST/bin/cargo" build --locked\n'
    assert scan.rust_step_errors(rust_texts(one_online)) == [
        f"{scan.STEP_52}: cargo build does not run --frozen --offline"
    ]
    commented = step_52_good().replace("--frozen --offline", "# --frozen --offline")
    assert scan.rust_step_errors(rust_texts(commented)) == [
        f"{scan.STEP_52}: no '--frozen --offline': its cargo build runs frozen and offline"
    ]
    soft = step_52_good().replace('a.a || die "gate"', "a.a || true", 1)
    assert scan.rust_step_errors(rust_texts(soft)) == [
        f'{scan.STEP_52}: "$OBJS" keep does not fail the step'
    ]
    texts = rust_texts()
    texts["scripts/steps/80_snapshot.sh"] = "true\n"
    assert scan.rust_step_errors(texts) == [
        "scripts/steps/80_snapshot.sh: does not run check_imports"
    ]
    texts = rust_texts()
    texts["scripts/steps/constructors.sh"] = None
    assert scan.rust_step_errors(texts) == ["scripts/steps/constructors.sh is missing"]
    assert scan.rust_step_errors({}) == [f"{scan.STEP_52} is missing"]


def _cargo_lock(*packages: tuple[str, str]) -> str:
    """A Cargo.lock of crates.io packages, each (name, version)."""
    return "version = 4\n\n" + "".join(
        f'[[package]]\nname = "{n}"\nversion = "{v}"\nsource = "{scan.CRATES_IO}"\n'
        'checksum = "aa"\n\n'
        for n, v in packages
    )


def test_the_umbrella_lock_holds_each_packages_own_versions() -> None:
    theirs = LOCK.replace('name = "rust_modules"', 'name = "orjson"')
    assert scan.package_version_errors(LOCK, {"orjson": theirs}) == []
    both = LOCK + LOCK.split("\n\n", 1)[1].split("\n\n")[0].replace("1.0.1", "0.9.0") + "\n"
    assert scan.package_version_errors(both, {"orjson": theirs}) == []
    older = LOCK.replace('version = "1.0.1"', 'version = "1.0.0"')
    assert scan.package_version_errors(older, {"orjson": theirs}) == [
        "itoap: orjson's Cargo.lock names 1.0.1, recipes/rust/Cargo.lock 1.0.0"
    ]


def test_where_two_packages_locks_differ_the_umbrella_holds_the_higher() -> None:
    orjson = _cargo_lock(("libc", "0.2.190"), ("zerocopy", "0.8.27"))
    core = _cargo_lock(("libc", "0.2.185"), ("zerocopy", "0.7.35"), ("zerocopy", "0.8.27"))
    ours = _cargo_lock(("libc", "0.2.190"), ("zerocopy", "0.7.35"), ("zerocopy", "0.8.27"))
    locks = {"orjson": orjson, "pydantic-core": core}
    assert scan.package_version_errors(ours, locks) == []
    lower = _cargo_lock(("libc", "0.2.185"), ("zerocopy", "0.7.35"), ("zerocopy", "0.8.27"))
    assert scan.package_version_errors(lower, locks) == [
        "libc: orjson's Cargo.lock names 0.2.190, recipes/rust/Cargo.lock 0.2.185"
    ]
    no_line = _cargo_lock(("libc", "0.2.190"), ("zerocopy", "0.8.27"))
    assert scan.package_version_errors(no_line, locks) == [
        "zerocopy: pydantic-core's Cargo.lock names 0.7.35, recipes/rust/Cargo.lock 0.8.27"
    ]


# The umbrella's raised table as it stood before python-calamine's lock caught up with both
# entries: the rule's umbrella path is tested through the parameter, whatever the shipped table is.
RAISED_BEFORE = {"portable-atomic": "1.15.0", "syn": "2.0.119"}


def test_the_umbrella_holds_no_version_above_the_packages_unless_named() -> None:
    higher = LOCK.replace('version = "1.0.1"', 'version = "1.0.2"')
    theirs = LOCK.replace('name = "rust_modules"', 'name = "orjson"')
    assert scan.package_version_errors(higher, {"orjson": theirs}) == [
        "itoap: orjson's Cargo.lock names 1.0.1, recipes/rust/Cargo.lock 1.0.2"
    ]
    core = _cargo_lock(("syn", "2.0.82"), ("portable-atomic", "1.6.0"))
    raised = _cargo_lock(*RAISED_BEFORE.items())
    locks = {"pydantic-core": core}
    assert scan.package_version_errors(raised, locks, umbrella=RAISED_BEFORE) == []
    other = _cargo_lock(("syn", "2.0.120"), ("portable-atomic", "1.6.0"))
    assert scan.package_version_errors(other, locks, umbrella=RAISED_BEFORE) == [
        "syn: recipes/rust/Cargo.lock holds 2.0.120, not 2.0.119, "
        "which it names above pydantic-core's 2.0.82",
        "portable-atomic: recipes/rust/Cargo.lock holds 1.6.0, not 1.15.0, "
        "which it names above pydantic-core's 1.6.0",
    ]


def _core_lock(**moved: str) -> str:
    """pydantic-core's own lock as it names the raised crates, with `moved` replacing some."""
    names = {
        "syn": "2.0.82",
        "portable-atomic": "1.6.0",
        "url": "2.5.8",
        "form_urlencoded": "1.2.2",
    }
    names.update(moved)
    return _cargo_lock(*names.items())


def test_an_advisory_raises_a_crate_above_its_packages_lock() -> None:
    assert scan.ADVISORY_RAISED == {"url": "2.5.9", "form_urlencoded": "1.2.3"}
    core = _cargo_lock(("url", "2.5.8"), ("form_urlencoded", "1.2.2"))
    raised = _cargo_lock(*scan.ADVISORY_RAISED.items())
    assert scan.package_version_errors(raised, {"pydantic-core": core}) == []
    past = _cargo_lock(("url", "2.5.10"), ("form_urlencoded", "1.2.3"))
    assert scan.package_version_errors(past, {"pydantic-core": core}) == [
        "url: recipes/rust/Cargo.lock holds 2.5.10, not 2.5.9, "
        "which it names above pydantic-core's 2.5.8"
    ]
    assert scan.raised_table_errors({"pydantic-core": _core_lock()}) == []


def test_the_umbrella_raises_no_crate() -> None:
    """Every crate the umbrella's own crates once raised is now named at that version by a
    package's lock, so the table is empty and the lock holds nothing above the packages' but the
    advisories."""
    assert scan.UMBRELLA_RAISED == {}


def test_a_raised_entry_a_packages_lock_caught_up_with_is_refused() -> None:
    caught_up = {"pydantic-core": _core_lock(url="2.5.9", syn="2.0.120")}
    assert scan.raised_table_errors(caught_up, umbrella=RAISED_BEFORE) == [
        "syn: pydantic-core's Cargo.lock names 2.0.120, so UMBRELLA_RAISED's 2.0.119 "
        "raises nothing; remove the entry",
        "url: pydantic-core's Cargo.lock names 2.5.9, so ADVISORY_RAISED's 2.5.9 "
        "raises nothing; remove the entry",
    ]


def test_a_raised_entry_no_packages_lock_names_is_refused() -> None:
    other_line = {"pydantic-core": _core_lock(form_urlencoded="2.0.0")}
    assert scan.raised_table_errors(other_line) == [
        "form_urlencoded: ADVISORY_RAISED raises it to 1.2.3, "
        "but no package's Cargo.lock names it on that line"
    ]


def test_a_crate_raised_in_both_tables_is_refused() -> None:
    locks = {"pydantic-core": _core_lock()}
    both = scan.raised_table_errors(locks, umbrella={"url": "2.5.9"}, advisory={"url": "2.5.9"})
    assert both[0] == "url: named in both UMBRELLA_RAISED and ADVISORY_RAISED"


def test_the_lock_check_reads_python_calamines_lock() -> None:
    """python-calamine's own lock is one the lock check reads, and a lock that holds its crate
    above that lock is refused, named."""
    assert scan.RUST_PACKAGE_LOCKS == ("pydantic-core", "rpds-py", "python-calamine")
    theirs = _cargo_lock(("calamine", "0.38.0"), ("quick-xml", "0.42.0"))
    ours = _cargo_lock(("calamine", "0.38.0"), ("quick-xml", "0.42.0"))
    assert scan.package_version_errors(ours, {"python-calamine": theirs}) == []
    planted = _cargo_lock(("calamine", "0.38.1"), ("quick-xml", "0.42.0"))
    assert scan.package_version_errors(planted, {"python-calamine": theirs}) == [
        "calamine: python-calamine's Cargo.lock names 0.38.0, recipes/rust/Cargo.lock 0.38.1"
    ]


def test_the_umbrella_holds_one_pyo3_whatever_the_packages_locks_name() -> None:
    rpds = _cargo_lock(("pyo3-ffi", "0.29.3"), ("pyo3-build-config", "0.29.3"))
    ours = _cargo_lock(("pyo3-ffi", scan.PYO3_VERSION), ("pyo3-build-config", scan.PYO3_VERSION))
    assert scan.package_version_errors(ours, {"rpds-py": rpds}) == []
    two = ours + _cargo_lock(("pyo3-ffi", "0.29.3")).split("\n\n", 1)[1]
    assert scan.package_version_errors(two, {"rpds-py": rpds}) == [
        f"pyo3-ffi: recipes/rust/Cargo.lock holds 0.29.3, {scan.PYO3_VERSION}, "
        f"not PyO3 {scan.PYO3_VERSION} alone"
    ]


def test_the_rust_packages_are_in_both_package_tables() -> None:
    names = [*scan.RUST_PACKAGE_ROWS, "zlib"]
    assert scan.rust_package_row_errors(names, names) == []
    assert scan.rust_package_row_errors(names[1:], names) == [
        "rust-std: not in scripts/assemble_artifacts.py's PACKAGES"
    ]
    assert scan.rust_package_row_errors(names, ["rust-std", "pyo3"]) == [
        f"{name}: not in tests/harness/paths.py's PACKAGES"
        for name in scan.RUST_PACKAGE_ROWS
        if name not in ("rust-std", "pyo3")
    ]
    without = [n for n in names if n != "typing-inspection"]
    assert scan.rust_package_row_errors(without, names) == [
        "typing-inspection: not in scripts/assemble_artifacts.py's PACKAGES"
    ]


def test_python_calamine_is_a_rust_package_row() -> None:
    names = [*scan.RUST_PACKAGE_ROWS, "zlib"]
    without = [n for n in names if n != "python-calamine"]
    assert scan.rust_package_row_errors(names, without) == [
        "python-calamine: not in tests/harness/paths.py's PACKAGES"
    ]


PYDANTIC_METADATA = """Metadata-Version: 2.4
Name: pydantic
Version: 2.14.3
Requires-Dist: annotated-types>=0.6.0
Requires-Dist: pydantic-core==2.50.4
Requires-Dist: typing-extensions>=4.16.0
Requires-Dist: email-validator>=2.0.0; extra == 'email'
"""


def test_the_pydantic_wheel_requires_exactly_the_pinned_core() -> None:
    assert scan.pydantic_pair_errors(PYDANTIC_METADATA, "2.50.4") == []
    assert scan.pydantic_pair_errors(PYDANTIC_METADATA, "2.50.5") == [
        "pydantic's METADATA requires pydantic-core==2.50.4, not the pinned 2.50.5"
    ]
    loose = PYDANTIC_METADATA.replace("pydantic-core==2.50.4", "pydantic-core>=2.50.4")
    assert scan.pydantic_pair_errors(loose, "2.50.4") == [
        "pydantic's METADATA requires pydantic-core>=2.50.4, not the pinned 2.50.4"
    ]
    none = PYDANTIC_METADATA.replace("Requires-Dist: pydantic-core==2.50.4\n", "")
    assert scan.pydantic_pair_errors(none, "2.50.4") == [
        "pydantic's METADATA requires no pydantic-core"
    ]
    underscored = PYDANTIC_METADATA.replace("pydantic-core==", "pydantic_core ==")
    assert scan.pydantic_pair_errors(underscored, "2.50.4") == []


MODULES_TXT = (
    "pydantic_core._pydantic_core PyInit__pydantic_core\n"
    "rpds.rpds PyInit_rpds\n"
    "python_calamine._python_calamine PyInit__python_calamine\n"
    "_rust_probe PyInit__rust_probe\n"
)


def test_modules_txt_lists_each_rust_packages_module() -> None:
    assert scan.rust_module_errors(MODULES_TXT) == []
    without = MODULES_TXT.replace("pydantic_core._pydantic_core PyInit__pydantic_core\n", "")
    assert scan.rust_module_errors(without) == [
        "recipes/rust/modules.txt: no line pydantic_core._pydantic_core PyInit__pydantic_core"
    ]
    wrong = MODULES_TXT.replace("PyInit__pydantic_core", "PyInit_pydantic_core")
    assert scan.rust_module_errors(wrong) == [
        "recipes/rust/modules.txt: no line pydantic_core._pydantic_core PyInit__pydantic_core"
    ]
    calamine = "python_calamine._python_calamine PyInit__python_calamine"
    assert scan.rust_module_errors(MODULES_TXT.replace(calamine + "\n", "")) == [
        f"recipes/rust/modules.txt: no line {calamine}"
    ]


def test_the_lock_rule_reads_rpds_pys_lock_beside_the_others() -> None:
    assert scan.RUST_PACKAGE_LOCKS == ("pydantic-core", "rpds-py", "python-calamine")
    rpds = _cargo_lock(("rpds", "1.2.1"), ("archery", "1.2.3"), ("triomphe", "0.1.16"))
    locks = {"pydantic-core": _cargo_lock(("libc", "0.2.190")), "rpds-py": rpds}
    ours = _cargo_lock(("libc", "0.2.190"), ("rpds", "1.2.1"), ("archery", "1.2.3"))
    assert scan.package_version_errors(ours + rpds.split("\n\n", 1)[1], locks) == []
    planted = ours.replace('"1.2.1"', '"1.2.2"')
    assert scan.package_version_errors(planted, locks) == [
        "rpds: rpds-py's Cargo.lock names 1.2.1, recipes/rust/Cargo.lock 1.2.2"
    ]


def test_modules_txt_lists_rpds_pys_module() -> None:
    assert scan.rust_module_errors(MODULES_TXT) == []
    without = MODULES_TXT.replace("rpds.rpds PyInit_rpds\n", "")
    assert scan.rust_module_errors(without) == [
        "recipes/rust/modules.txt: no line rpds.rpds PyInit_rpds"
    ]


def test_jsonschema_and_its_companions_are_rust_package_rows() -> None:
    rows = ("rpds-py", "referencing", "jsonschema-specifications", "jsonschema")
    assert set(rows) <= set(scan.RUST_PACKAGE_ROWS)
    names = [n for n in scan.RUST_PACKAGE_ROWS if n != "jsonschema"]
    assert scan.rust_package_row_errors(names, scan.RUST_PACKAGE_ROWS) == [
        "jsonschema: not in scripts/assemble_artifacts.py's PACKAGES"
    ]


def test_rpds_py_carries_exactly_its_two_patches() -> None:
    top = "rpds_py-2026.9.1"
    names = list(scan.CHOSEN_PATCHES[top])
    assert names == ["0001-the-library-is-also-an-rlib.patch", "0002-pyo3-0-30.patch"]
    assert scan.chosen_patch_errors(top, names) == []
    assert scan.chosen_patch_errors(top, names[:1]) == [
        "recipes/patches/rpds_py-2026.9.1: no 0002-pyo3-0-30.patch"
    ]
    assert scan.chosen_patch_errors(top, [*names, "0003-more.patch"]) == [
        "recipes/patches/rpds_py-2026.9.1: 0003-more.patch is not one the owner chose"
    ]


JSONSCHEMA_METADATA = """Metadata-Version: 2.4
Name: jsonschema
Version: 4.26.0
Requires-Dist: attrs>=22.2.0
Requires-Dist: jsonschema-specifications>=2023.03.6
Requires-Dist: referencing>=0.28.4
Requires-Dist: rpds-py>=0.25.0
Requires-Dist: fqdn; extra == 'format'
Requires-Dist: rfc3987; extra == 'format'
"""
REFERENCING_METADATA = """Metadata-Version: 2.4
Name: referencing
Version: 0.37.0
Requires-Dist: attrs>=22.2.0
Requires-Dist: rpds-py>=0.7.0
Requires-Dist: typing-extensions>=4.4.0; python_version < '3.13'
"""
SPECIFICATIONS_METADATA = """Metadata-Version: 2.4
Name: jsonschema-specifications
Version: 2025.9.1
Requires-Dist: referencing>=0.31.0
"""
SET_PINS = {
    "attrs": "26.1.0",
    "rpds-py": "2026.9.1",
    "referencing": "0.37.0",
    "jsonschema-specifications": "2025.9.1",
    "jsonschema": "4.26.0",
}


def test_each_pure_wheels_requirement_is_a_pin_it_admits() -> None:
    for wheel, metadata in (
        ("jsonschema", JSONSCHEMA_METADATA),
        ("referencing", REFERENCING_METADATA),
        ("jsonschema-specifications", SPECIFICATIONS_METADATA),
    ):
        assert scan.requirement_errors(wheel, metadata, SET_PINS) == []
    old_rpds = {**SET_PINS, "rpds-py": "0.24.0"}
    assert scan.requirement_errors("jsonschema", JSONSCHEMA_METADATA, old_rpds) == [
        "jsonschema: requires rpds-py>=0.25.0, the set pins 0.24.0"
    ]
    old_referencing = {**SET_PINS, "referencing": "0.30.0"}
    assert scan.requirement_errors("jsonschema", JSONSCHEMA_METADATA, old_referencing) == []
    assert scan.requirement_errors(
        "jsonschema-specifications", SPECIFICATIONS_METADATA, old_referencing
    ) == ["jsonschema-specifications: requires referencing>=0.31.0, the set pins 0.30.0"]
    no_attrs = {k: v for k, v in SET_PINS.items() if k != "attrs"}
    assert scan.requirement_errors("referencing", REFERENCING_METADATA, no_attrs) == [
        "referencing: requires attrs>=22.2.0, which the set does not pin"
    ]
    below_313 = REFERENCING_METADATA.replace("< '3.13'", ">= '3.13'")
    assert scan.requirement_errors("referencing", below_313, SET_PINS) == [
        "referencing: requires typing-extensions>=4.4.0, which the set does not pin"
    ]


def test_python_calamine_carries_exactly_its_two_patches() -> None:
    names = [
        "0001-the-library-is-also-an-rlib.patch",
        "0002-calamine-0-39-for-rustsec-2026-0628.patch",
    ]
    assert scan.CALAMINE_PATCHES == tuple(names)
    assert scan.CHOSEN_PATCHES["python_calamine-0.10.0"] == tuple(names)
    assert scan.calamine_patch_errors(names) == []
    assert scan.calamine_patch_errors(names[:1]) == [
        "recipes/patches/python_calamine-0.10.0: no 0002-calamine-0-39-for-rustsec-2026-0628.patch"
    ]
    assert scan.calamine_patch_errors([]) == [
        "recipes/patches/python_calamine-0.10.0: no 0001-the-library-is-also-an-rlib.patch",
        "recipes/patches/python_calamine-0.10.0: no 0002-calamine-0-39-for-rustsec-2026-0628.patch",
    ]
    assert scan.calamine_patch_errors([*names, "0003-more.patch"]) == [
        "recipes/patches/python_calamine-0.10.0: 0003-more.patch is not one the owner chose"
    ]
