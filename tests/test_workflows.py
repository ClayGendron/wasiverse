"""The rules the workflows may not break: what may publish, what main and dev ask for, and what a
job may reach."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests._fixtures import REPO_ROOT, absent

LINT = "WASIVERSE_REQUIRE_RELEASE_LINT"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
OURS = sorted(WORKFLOWS.glob("*.yml"))
ACTIONS = sorted((REPO_ROOT / ".github" / "actions").glob("*/action.yml"))
FILES = [*OURS, *ACTIONS]


def _load(path: Path) -> dict[str, Any]:
    try:
        import yaml
    except ImportError:
        absent("PyYAML is not installed", LINT)
    doc: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
    # YAML reads the key `on` as true.
    if True in doc:
        doc["on"] = doc.pop(True)  # type: ignore[call-overload]
    return doc


def _jobs(name: str) -> dict[str, dict[str, Any]]:
    jobs: dict[str, dict[str, Any]] = _load(WORKFLOWS / name)["jobs"]
    return jobs


def _steps(path: Path) -> list[dict[str, Any]]:
    doc = _load(path)
    if "runs" in doc:
        return list(doc["runs"]["steps"])
    return [step for job in doc["jobs"].values() for step in job.get("steps", [])]


@pytest.mark.parametrize("path", FILES, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_nothing_from_outside_can_change_what_a_job_runs(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for used in re.findall(r"uses: (.+)", text):
        assert used.startswith("./.github/") or re.fullmatch(
            r"[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+", used
        ), used
    for step in _steps(path):
        # A value GitHub fills into a script is code there. Through `env` it is only a value.
        assert "${{" not in step.get("run", ""), step
        action = step.get("uses", "")
        given = step.get("with", {})
        if action.startswith("actions/checkout@"):
            assert given["persist-credentials"] is False, step
        if action.startswith("actions/download-artifact@"):
            assert given["digest-mismatch"] == "error", step


@pytest.mark.parametrize("path", OURS, ids=lambda p: p.name)
def test_each_job_asks_for_its_own_permissions_and_ends(path: Path) -> None:
    doc = _load(path)
    assert doc["permissions"] == {}
    for name, job in doc["jobs"].items():
        assert "permissions" in job or name == "on-dev", name
        assert "timeout-minutes" in job or "uses" in job, name


def test_only_a_commit_on_dev_gets_mains_mark() -> None:
    doc = _load(WORKFLOWS / "on-dev.yml")
    assert doc["on"] == {"push": {"branches": ["dev"]}}
    # A job that is skipped counts as passed, so this one has no condition.
    assert list(doc["jobs"]) == ["on-dev"] and "if" not in doc["jobs"]["on-dev"]
    assert doc["jobs"]["on-dev"]["name"] == "on-dev"
    for path in OURS:
        if path.name != "on-dev.yml":
            names = {job.get("name", key) for key, job in _load(path)["jobs"].items()}
            assert "on-dev" not in names, path


def test_devs_check_waits_for_every_other_job() -> None:
    doc = _load(WORKFLOWS / "build.yml")
    assert doc["on"]["pull_request"] == doc["on"]["push"] == {"branches": ["dev"]}
    jobs = doc["jobs"]
    last = jobs["build"]
    assert last["name"] == "build" and last["if"] == "always()"
    assert set(last["needs"]) == set(jobs) - {"build"}
    # Only that job may say a source passed.
    for name, job in jobs.items():
        given = [s.get("with", {}).get("name", "") for s in job.get("steps", [])]
        assert any("tested-" in g for g in given) == (name == "build"), name


@pytest.mark.parametrize(
    ("change", "passes"),
    [
        ({}, True),
        ({"host": "failure"}, False),
        ({"host": "cancelled"}, False),
        ({"host": "skipped"}, False),
        ({"upstream": "skipped"}, False),
        ({"upstream": "skipped", "new-programs": "js perl"}, False),
        ({"upstream": "skipped", "new-programs": ""}, False),
        ({"upstream": "skipped", "new-programs": "none"}, True),
        ({"upstream": "failure", "new-programs": "none"}, False),
        ({"plan": "failure"}, False),
        ({"host": "skipped", "tested": "123"}, True),
    ],
)
def test_devs_check_passes_only_what_was_tested(
    tmp_path: Path, change: dict[str, str], passes: bool
) -> None:
    if not shutil.which("jq") or not shutil.which("bash"):
        pytest.skip("bash is absent")
    last = _jobs("build.yml")["build"]
    results = {name: change.get(name, "success") for name in last["needs"]}
    env = {
        "PATH": os.environ["PATH"],
        "TESTED": change.get("tested", ""),
        "TREE": "abc",
        "PLAN": results["plan"],
        "RESULTS": json.dumps({name: {"result": r} for name, r in results.items()}),
        "NEW_PROGRAMS": change.get("new-programs", "python"),
    }
    assert set(last["steps"][0]["env"]) == set(env) - {"PATH"}
    done = subprocess.run(["bash", "-c", last["steps"][0]["run"]], env=env, cwd=tmp_path)
    assert (done.returncode == 0) == passes
    # The mark is written only for a source that this run tested.
    assert (tmp_path / "tested").exists() == (passes and not change.get("tested"))


@pytest.mark.parametrize(
    ("changed", "role", "said"),
    [
        ([], "plain", "none"),
        (["js"], "plain", "js"),
        (["perl", "python"], "plain", "perl python"),
        (["jq"], "plain", "none"),  # it has no suite
        (["perl"], "stdlib", "perl"),
    ],
)
def test_a_build_waits_for_the_suites_of_the_programs_it_pins_anew(
    tmp_path: Path, changed: list[str], role: str, said: str
) -> None:
    """The catalog of dev is this one, with one file of each changed program under another hash."""
    if os.name == "nt":
        pytest.skip("the workflows run in bash on Linux")
    catalog = REPO_ROOT / "manifests" / "artifacts.toml"
    before = catalog.read_text(encoding="utf-8")
    for name in changed:
        files = next(p for p in tomllib.loads(before)["programs"] if p["name"] == name)["files"]
        sha = next(f["sha256"] for f in files if f["role"] == role)
        before = before.replace(sha, "0" * 64)
    (tmp_path / "before.toml").write_text(before, encoding="utf-8")
    git = tmp_path / "git"
    git.write_text('#!/bin/sh\n[ "$1" != show ] || cat "${0%/*}/before.toml"\n', encoding="utf-8")
    git.chmod(0o755)
    done = subprocess.run(
        ["bash", str(REPO_ROOT / "release" / "new_programs.sh")],
        env={"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )
    assert (done.returncode, done.stdout.strip()) == (0, said), done.stderr


@pytest.mark.parametrize(("script", "passes"), [("echo js", True), ("exit 1", False)])
def test_the_plan_fails_when_it_cannot_tell_which_programs_are_new(
    tmp_path: Path, script: str, passes: bool
) -> None:
    if os.name == "nt":
        pytest.skip("the workflows run in bash on Linux")
    (step,) = (s for s in _jobs("build.yml")["plan"]["steps"] if s.get("id") == "plan")
    (tmp_path / "release").mkdir()
    for name in ("tested_build.py", "platforms.py"):
        (tmp_path / "release" / name).write_text("print()\n", encoding="utf-8")
    (tmp_path / "release" / "new_programs.sh").write_text(script, encoding="utf-8")
    shutil.copy(REPO_ROOT / "Cargo.toml", tmp_path)
    git = tmp_path / "git"
    git.write_text("#!/bin/sh\necho abc\n", encoding="utf-8")
    git.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }
    done = subprocess.run(["bash", "-c", step["run"]], env=env, cwd=tmp_path)
    assert (done.returncode == 0) == passes


def test_a_release_publishes_only_from_a_tag_and_builds_nothing() -> None:
    doc = _load(WORKFLOWS / "release.yml")
    assert doc["on"] == {"push": {"tags": ["wasiverse-v*"]}, "workflow_dispatch": None}
    jobs = doc["jobs"]
    text = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    for word in ("actions/cache", "cargo build", "build_host.sh", "maturin"):
        assert word not in text, word

    # Everything that publishes comes after the GitHub release, and that asks the plan.
    publishing = {n for n, j in jobs.items() if j.get("environment") not in (None, "signing")}
    assert publishing == {"github", "pypi", "crates", "npm-stage"}
    assert "needs.plan.outputs.publish == 'true'" in jobs["github"]["if"]
    assert "needs.gather.result == 'success'" in jobs["github"]["if"]
    for name in publishing - {"github"}:
        assert "needs.github.result == 'success'" in jobs[name]["if"], name
    writes = {n for n, j in jobs.items() if j["permissions"].get("contents") == "write"}
    assert writes == {"github"}
    signs = {n for n, j in jobs.items() if j["permissions"].get("id-token") == "write"}
    assert signs == {"sign-windows", "gather", "pypi", "crates", "npm-stage"}
    # A person puts npm's packages live.
    assert "npm publish" not in text


@pytest.mark.skipif(os.name == "nt", reason="the release's own scripts run on Linux")
@pytest.mark.parametrize("bad", ["", "b.whl"])
def test_each_files_attestation_is_checked_with_trust_roots_fetched_once(
    tmp_path: Path, bad: str
) -> None:
    """A check that fetches the trust roots for itself fails when that one answer does. So they are
    fetched once, asked for again when GitHub does not answer, and every file is checked by them."""
    steps = _jobs("release.yml")["gather"]["steps"]
    (step,) = [s for s in steps if s.get("name") == "Verify the attestation of every file"]
    names = ["SHA256SUMS", "a.whl", "b.whl"]
    (tmp_path / "release-assets").mkdir()
    for name in names:
        (tmp_path / "release-assets" / name).write_text(name)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/sleep").write_text("#!/bin/sh\n")
    gh = tmp_path / "bin/gh"
    gh.write_text(
        "#!/bin/bash\n"
        'echo "$*" >> "$LOG"\n'
        'if [ "$2" = trusted-root ]; then\n'
        '  [ -e "$LOG.asked" ] || { touch "$LOG.asked"; echo half; exit 1; }\n'
        "  echo roots; exit 0\n"
        "fi\n"
        '[ -z "$BAD" ] || [ "$3" != "release-assets/$BAD" ]\n'
    )
    for tool in ("bin/gh", "bin/sleep"):
        (tmp_path / tool).chmod(0o755)
    env = os.environ | {
        "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "LOG": str(tmp_path / "log"),
        "BAD": bad,
        "BUNDLE": "bundle.json",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_REF": "refs/tags/t",
    }
    done = subprocess.run(["bash", "-e", "-c", step["run"]], env=env, cwd=tmp_path)
    assert (done.returncode == 0) == (bad == "")
    assert (tmp_path / "trusted-root.jsonl").read_text() == "roots\n"
    calls = (tmp_path / "log").read_text().splitlines()
    assert sum(" trusted-root" in call for call in calls) == 2
    with_bundle = [call for call in calls if "--bundle" in call]
    assert sorted(call.split()[2] for call in with_bundle) == [f"release-assets/{n}" for n in names]
    for call in with_bundle:
        assert f"--custom-trusted-root {tmp_path / 'trusted-root.jsonl'}" in call
        assert "--deny-self-hosted-runners" in call and "--source-ref refs/tags/t" in call


@pytest.mark.skipif(os.name == "nt", reason="the job runs on Linux")
@pytest.mark.parametrize(
    ("minutes_ago", "passes"),
    [([5, 20, 35], True), ([119], True), ([121, 136], False), ([], False)],
)
def test_a_timer_that_stopped_makes_the_daily_look_fail(
    tmp_path: Path, minutes_ago: list[int], passes: bool
) -> None:
    if not shutil.which("jq") or not shutil.which("bash"):
        pytest.skip("bash is absent")
    doc = _load(WORKFLOWS / "wasmtime.yml")
    # The timer can start the job only by hand, as a person does.
    assert "workflow_dispatch" in doc["on"]
    # GitHub's own schedule only stands in for the timer, once a day.
    (daily,) = doc["on"]["schedule"]
    assert re.fullmatch(r"[1-9]\d? \d+ \* \* \*", daily["cron"])
    last = doc["jobs"]["update"]["steps"][-1]
    assert last["if"] == "github.event_name == 'schedule'"
    now = datetime.now(UTC)
    made = [(now - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ") for m in minutes_ago]
    (tmp_path / "runs.json").write_text(json.dumps([{"createdAt": at} for at in made]))
    gh = tmp_path / "gh"
    # Answers as `gh` does, by running the filter it is given over the runs.
    gh.write_text(
        '#!/bin/bash\necho "$*" > asked\nwhile [ "$1" != --jq ]; do shift; done\n'
        'exec jq -r "$2" runs.json\n'
    )
    gh.chmod(0o755)
    env = {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}", "GITHUB_REPOSITORY": "o/r"}
    done = subprocess.run(
        ["bash", "-c", last["run"]], env=env, cwd=tmp_path, capture_output=True, text=True
    )
    assert (done.returncode == 0) == passes, done.stderr
    asked = (tmp_path / "asked").read_text()
    assert "--workflow wasmtime.yml" in asked and "--event workflow_dispatch" in asked
    assert "--repo o/r" in asked
    # GitHub shows the message on the run it mails about.
    assert done.stdout.startswith("::error::") != passes
    assert ("release/timer/wrangler.jsonc" in done.stdout) != passes


def test_no_registry_is_given_a_stored_token() -> None:
    for path in OURS:
        text = path.read_text(encoding="utf-8")
        for word in (
            "registry-url",
            "NODE_AUTH_TOKEN",
            "secrets.CARGO",
            "secrets.PYPI",
            "secrets.NPM",
        ):
            assert word not in text, (path.name, word)


def test_what_the_tests_switch_on_is_in_no_build_that_ships() -> None:
    """The one build with the tests' switches is named for it, and no release takes its files."""
    for path in sorted((REPO_ROOT / "release").glob("*.sh")):
        has = "test-switches" in path.read_text(encoding="utf-8")
        assert has == (path.name == "build_test_libraries.sh"), path.name
    assert "test-libraries" not in (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
    assert "test_libraries" not in json.dumps(_jobs("build.yml")["host"])


def test_the_addon_is_tested_on_every_platform() -> None:
    """A Node addon is its own build on each system, and one system's pass says nothing of
    another's."""
    rust = _jobs("build.yml")["rust"]
    (step,) = (s for s in rust["steps"] if "wasiverse-node/test" in s.get("run", ""))
    assert "if" not in step and "fromJSON" in rust["strategy"]["matrix"]


def test_each_crate_is_built_from_its_package() -> None:
    """A version on crates.io is never replaced, and the upload builds nothing. So the build
    unpacks every crate and builds it, which finds a file its package lacks."""
    order = re.search(
        r"^ORDER = \((.*?)\)", (REPO_ROOT / "release/crates_release.py").read_text(), re.M | re.S
    )
    assert order
    crates = set(re.findall(r'"([\w-]+)"', order[1]))
    (run,) = [s["run"] for s in _jobs("build.yml")["oldest-rust"]["steps"] if "run" in s]
    (command,) = re.findall(r"^cargo .* package (.*)", run.replace("\\\n", " "), re.M)
    assert set(re.findall(r"-p ([\w-]+)", command)) == crates
    assert "--no-verify" not in command


def test_uv_is_installed_in_one_place() -> None:
    for path in FILES:
        has = "astral-sh/setup-uv" in path.read_text(encoding="utf-8")
        assert has == (path.parent.name == "setup"), path


def test_signing_secrets_reach_only_the_signing_jobs() -> None:
    for path in OURS:
        for name, job in _load(path)["jobs"].items():
            has = "secrets." in json.dumps(job)
            assert has == (job.get("environment") == "signing"), (path.name, name)
            if has:
                assert job["if"].startswith("github.ref_type == 'tag'"), name
                (checkout,) = (s for s in job["steps"] if "checkout@" in s.get("uses", ""))
                assert checkout["with"]["sparse-checkout"] == "/release/signing/", name


def test_the_linters_pass() -> None:
    for tool in ("actionlint", "shellcheck"):
        if not shutil.which(tool):
            absent(f"{tool} is not installed", LINT)
    done = subprocess.run(["actionlint", *map(str, OURS)], cwd=REPO_ROOT, capture_output=True)
    assert done.returncode == 0, done.stdout.decode()
    scripts = sorted(str(p) for p in (REPO_ROOT / "release").glob("*.sh"))
    done = subprocess.run(["shellcheck", "-x", *scripts], cwd=REPO_ROOT, capture_output=True)
    assert done.returncode == 0, done.stdout.decode()
