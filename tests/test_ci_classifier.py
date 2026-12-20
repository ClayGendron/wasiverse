"""Zero-clock unit and CLI integration tests for ``release/ci_classifier.py``."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CLASSIFIER_PATH = REPO_ROOT / "release" / "ci_classifier.py"


def _load_classifier() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ci_classifier", CLASSIFIER_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CLF = _load_classifier()


def _expected(**overrides: bool) -> dict[str, bool]:
    base = {key: False for key in CLF.TRACK_KEYS}
    base.update(overrides)
    return base


def _all_true() -> dict[str, bool]:
    return {key: True for key in CLF.TRACK_KEYS}


@pytest.mark.parametrize(
    ("label", "paths", "expected"),
    [
        ("empty_diff", [], _expected()),
        # The README's examples are run by the Python job and, with Node, by the conformance job.
        ("readme_only", ["README.md"], _expected(python_binding=True, conformance=True)),
        (
            "front_pages",
            ["README.md", "SECURITY.md"],
            _expected(python_binding=True, conformance=True),
        ),
        ("policy_only", ["SECURITY.md"], _expected()),
        # The site's pages are read by the page checks. Those that run Python run in the Python
        # job, and those that run Node run in the conformance job, which builds the addon.
        (
            "site_pages",
            ["docs/index.md", "docs/assets/wasiverse-dark.svg"],
            _expected(python_binding=True, conformance=True),
        ),
        ("node_page", ["docs/node.md"], _expected(python_binding=True, conformance=True)),
        (
            "wasi_pythons_front_pages",
            ["wasi-python/README.md", "wasi-python/SECURITY.md", "wasi-python/mkdocs.yml"],
            _expected(),
        ),
        (
            "front_page_check",
            ["tests/test_front_pages.py"],
            _expected(python_binding=True, conformance=True),
        ),
        (
            "notes_and_metadata_only",
            [
                "/".join(("context", "decisions.md")),
                ".gitignore",
                "LICENSE",
                "LICENSE-APACHE",
                "CHANGELOG.md",
            ],
            _expected(),
        ),
        (
            "manual_and_example_file",
            [
                "crates/wasiverse-catalog/manuals/jq.txt",
                "crates/wasiverse-catalog/manuals/examples/people.csv",
            ],
            _expected(
                rust_core=True,
                cli=True,
                python_binding=True,
                node_binding=True,
                conformance=True,
                guests=True,
            ),
        ),
        (
            "manual_example_runner",
            ["tests/manual_examples.py"],
            _expected(python_binding=True, conformance=True, guests=True),
        ),
        (
            "core_crate_fanout",
            ["crates/wasiverse-core/src/step.rs"],
            _expected(
                rust_core=True,
                cli=True,
                python_binding=True,
                node_binding=True,
                conformance=True,
            ),
        ),
        (
            "wasi_p1_crate_fanout",
            ["crates/wasiverse-wasi-p1/src/fs.rs"],
            _expected(
                rust_core=True,
                cli=True,
                python_binding=True,
                node_binding=True,
                conformance=True,
            ),
        ),
        (
            "manifest_crate_fanout",
            ["crates/wasiverse-catalog/src/lib.rs"],
            _expected(
                rust_core=True,
                cli=True,
                python_binding=True,
                node_binding=True,
                conformance=True,
            ),
        ),
        (
            "workspace_cargo_toml_fanout",
            ["Cargo.toml"],
            _expected(
                rust_core=True,
                cli=True,
                python_binding=True,
                node_binding=True,
                conformance=True,
            ),
        ),
        (
            "cargo_lock_and_artifacts_manifest_fanout",
            ["Cargo.lock", "manifests/artifacts.toml"],
            _expected(
                rust_core=True,
                cli=True,
                python_binding=True,
                node_binding=True,
                conformance=True,
            ),
        ),
        (
            "embedder_example_fanout",
            ["examples/embedder_check/src/main.rs"],
            _expected(
                rust_core=True,
                cli=True,
                python_binding=True,
                node_binding=True,
                conformance=True,
            ),
        ),
        (
            "cli_only",
            ["crates/wasiverse/src/run.rs"],
            _expected(cli=True, python_binding=True),
        ),
        (
            "python_binding_rust",
            ["crates/wasiverse-py/src/lib.rs"],
            _expected(python_binding=True, conformance=True),
        ),
        (
            "python_binding_package",
            ["python/wasiverse/_api.py"],
            _expected(python_binding=True, conformance=True),
        ),
        (
            "python_binding_tests",
            ["tests/test_python_session_turns.py"],
            _expected(python_binding=True, conformance=True),
        ),
        (
            "tools_crate",
            ["crates/wasiverse-tools/src/bin/guest_tool.rs"],
            _expected(
                rust_core=True,
                node_binding=True,
                conformance=True,
                guests=True,
            ),
        ),
        (
            "fuzz_only",
            ["fuzz/src/lib.rs"],
            _expected(rust_core=True),
        ),
        (
            "node_binding",
            ["crates/wasiverse-node/src/lib.rs"],
            _expected(rust_core=True, node_binding=True, conformance=True),
        ),
        (
            "conformance_only",
            ["conformance/cases.json"],
            _expected(conformance=True),
        ),
        (
            "guests_only",
            ["guests/awk/build.sh"],
            _expected(guests=True),
        ),
        (
            "combined_cli_and_guests",
            ["./crates/wasiverse/src/args.rs", "guests/sed/build.sh"],
            _expected(cli=True, python_binding=True, guests=True),
        ),
        (
            "workflow_edit_fail_closed",
            [".github/workflows/wasiverse-ci.yml"],
            _all_true(),
        ),
        (
            "local_action_edit_fail_closed",
            [".github/actions/verify-artifact/action.yml"],
            _all_true(),
        ),
        (
            "classifier_self_edit_fail_closed",
            ["release/ci_classifier.py"],
            _all_true(),
        ),
        (
            "set_input_recipe",
            ["recipes/reactor_bootstrap.py"],
            _all_true(),
        ),
        (
            "set_input_script",
            ["scripts/build.sh"],
            _all_true(),
        ),
        (
            "set_input_pins",
            ["downloads/SHA256SUMS"],
            _all_true(),
        ),
        (
            "set_input_key_script",
            ["release/set_key.py"],
            _all_true(),
        ),
        (
            "set_input_build_constraints",
            ["release/build-constraints.txt"],
            _all_true(),
        ),
        (
            "set_input_gate_module",
            ["scripts/buildcheck/constructors.py"],
            _all_true(),
        ),
        (
            "unrecognized_path_fail_closed",
            ["unclassified/new_tool.py"],
            _all_true(),
        ),
        (
            "docs_plus_unrecognized_fail_closed",
            ["README.md", "pyproject.toml"],
            _all_true(),
        ),
    ],
)
def test_classify_paths_matrix(label: str, paths: list[str], expected: dict[str, bool]) -> None:
    assert CLF.classify_paths(paths) == expected, label


def _load_set_key() -> ModuleType:
    spec = importlib.util.spec_from_file_location("set_key", REPO_ROOT / "release" / "set_key.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_every_input_of_the_python_set_runs_the_jobs_that_use_the_set() -> None:
    """A change to any file the set's key reads runs the jobs that run the Python guest, so a
    set built from the changed tree is tested."""
    closure = _load_set_key().closure(REPO_ROOT)
    assert closure
    missed = [
        path
        for path in closure
        if not all(CLF.classify_paths([path])[k] for k in ("rust_core", "python_binding"))
    ]
    assert missed == []


def test_parse_name_status_renames_classify_both_sides() -> None:
    lines = [
        "R100\tcrates/wasiverse/src/old.rs\tdocs/archived.md",
        "C090\tdocs/guide.md\tcrates/wasiverse-node/index.mjs",
    ]
    parsed = CLF.parse_name_status_lines(lines)
    assert parsed == [
        "crates/wasiverse/src/old.rs",
        "docs/archived.md",
        "docs/guide.md",
        "crates/wasiverse-node/index.mjs",
    ]
    assert CLF.classify_paths(parsed) == _expected(
        rust_core=True, cli=True, python_binding=True, node_binding=True, conformance=True
    )


def test_a_page_moved_out_of_the_root_is_a_change_to_the_roots_page() -> None:
    """A rename names both ends. The policy page moving into wasi-python's folder runs no track.
    The README moving there changes the root's README, whose examples two jobs run."""
    policy = CLF.parse_name_status_lines(["R100\tSECURITY.md\twasi-python/SECURITY.md"])
    assert "wasi-python/SECURITY.md" in policy
    assert CLF.classify_paths(policy) == _expected()
    readme = CLF.parse_name_status_lines(["R100\tREADME.md\twasi-python/README.md"])
    assert "wasi-python/README.md" in readme
    assert CLF.classify_paths(readme) == _expected(python_binding=True, conformance=True)


def test_the_front_page_checks_run_in_the_job_with_no_condition() -> None:
    """The checks that hold the front pages' words and links run in the lint job, which every
    pull request runs and which builds nothing they need: a change to the policy page alone
    runs no track at all."""
    ci = (REPO_ROOT / ".github" / "workflows" / "wasiverse-ci.yml").read_text(encoding="utf-8")
    job = ci[ci.index("\n  lint-and-hygiene:\n") :]
    job = job[: job.index("\n\n  ")]
    assert "\n    if:" not in job
    assert "uv run pytest tests/test_front_pages.py -q" in job


def test_cli_files_stdin_and_github_output(tmp_path: Path) -> None:
    proc = subprocess.run(
        [
            sys.executable,
            str(CLASSIFIER_PATH),
            "--files",
            "crates/wasiverse/src/main.rs",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc.stdout) == _expected(cli=True, python_binding=True)

    gh_out = tmp_path / "github_output.txt"
    stdin_payload = "R100\tguests/jq/build.sh\tdocs/jq.md\n"
    proc2 = subprocess.run(
        [
            sys.executable,
            str(CLASSIFIER_PATH),
            "--stdin",
            "--github-output",
            str(gh_out),
        ],
        input=stdin_payload,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc2.stdout == ""
    lines = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert lines["guests"] == "true"
    assert lines["full"] == "false"
    assert lines["rust_core"] == "false"


def test_cli_git_base_head_rename_detection(tmp_path: Path) -> None:
    def _git(*args: str) -> None:
        subprocess.run(
            ["git", *args],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
            env={
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
                "PATH": "/usr/bin:/bin",
            },
        )

    _git("init", "-q")
    src = tmp_path / "crates" / "wasiverse" / "src" / "helper.rs"
    src.parent.mkdir(parents=True)
    src.write_text("pub fn helper() {}\n", encoding="utf-8")
    _git("add", ".")
    _git("commit", "-q", "-m", "initial")

    dst = tmp_path / "docs" / "moved.md"
    dst.parent.mkdir(parents=True)
    _git("mv", "crates/wasiverse/src/helper.rs", "docs/moved.md")
    _git("commit", "-q", "-m", "move out of cli")

    proc = subprocess.run(
        [
            sys.executable,
            str(CLASSIFIER_PATH),
            "--base",
            "HEAD~1",
            "--head",
            "HEAD",
            "--json",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    # The command's track comes from the file's old place, and the conformance track from its
    # new one, a page of the site.
    assert json.loads(proc.stdout) == _expected(cli=True, python_binding=True, conformance=True)
