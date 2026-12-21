"""The release workflow, read as YAML: the order of its jobs and the flags each step must carry.

Build, sign (Windows only when a service is named), pack, test, then the sums, the install
scripts and the package manifests, then attest and verify, then one draft GitHub release
published once whole, then the registries.
Every test job is in the attest job's `needs`, so a red test publishes nothing. A dispatch run
publishes nothing; a `sec-runner-*` tag signs as a release tag does; a `sec-guest-*` tag builds,
signs and packs no host file. Images are pinned by digest, nothing is built for Android, and
the crates are named exactly. The CI workflow's Windows leg runs the closed-pipe check and
install.ps1's checks, where a skip is a failure. The linters' check runs actionlint (which
runs shellcheck on every `run:` step) on both workflows and shellcheck on the release's shell
scripts.

PyYAML, actionlint and shellcheck come from the `release-lint` dependency group. Where they are
absent the checks skip, naming what is missing; where `WASIVERSE_REQUIRE_RELEASE_LINT` is 1, as
in the CI job that installs that group, the same reason fails them.
"""

from __future__ import annotations

import hashlib
import importlib.util
import itertools
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests._fixtures import REPO_ROOT, absent

WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
CI_WORKFLOW = WORKFLOW.with_name("wasiverse-ci.yml")
REQUIRE = "WASIVERSE_REQUIRE_RELEASE_LINT"
TEST_JOBS = (
    "test-built-guests",
    "test-hosted",
    "test-containers",
    "verify-w3-live-download-and-upstream",
    "verify-upstream-python-shards",
)
PUBLISH_JOBS = ("publish-pypi", "publish-npm", "publish-crates")


def _absent(reason: str) -> None:
    absent(reason, REQUIRE)


def _release_module(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "release" / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def wf() -> dict[str, Any]:
    try:
        import yaml
    except ImportError:
        _absent("PyYAML is not installed (uv sync --group release-lint)")
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    return doc


def job(wf: dict[str, Any], name: str) -> dict[str, Any]:
    jobs = wf["jobs"]
    assert name in jobs, f"no job {name}"
    found = jobs[name]
    assert isinstance(found, dict)
    return found


def needs(wf: dict[str, Any], name: str) -> list[str]:
    value = job(wf, name).get("needs", [])
    return [value] if isinstance(value, str) else list(value)


def scripts(j: dict[str, Any]) -> str:
    """Every `run:` of a job, in order, one after another."""
    return "\n".join(str(s.get("run", "")) for s in j.get("steps", []))


def step_index(j: dict[str, Any], needle: str) -> int:
    """The index of the first step whose text holds `needle`; -1 when none does."""
    for i, s in enumerate(j.get("steps", [])):
        if needle in str(s):
            return i
    return -1


def in_order(text: str, *needles: str) -> bool:
    places = [text.find(n) for n in needles]
    return all(p >= 0 for p in places) and places == sorted(places)


def rows(j: dict[str, Any]) -> list[dict[str, Any]]:
    return list(j["strategy"]["matrix"]["include"])


# The jobs with a row for each of the release's platforms. A matrix cannot import the table in
# release/platforms.py, so each is held to it here, row by row.
PLATFORM_MATRICES = ("build-runners", "pack", "test-hosted", "post-publish-confirm")
# The jobs with a row for some of the platforms: each row is held to the table's row.
PART_MATRICES = ("run-signed-macos", "test-containers")


def matrix_faults(name: str, found: list[dict[str, Any]], every: bool = True) -> list[str]:
    """Each way a job's matrix differs from the platform table; none when it is the table's."""
    table = _release_module("platforms").PLATFORMS
    want = {p.name: p for p in table}
    names = [r.get("platform") for r in found]
    faults = []
    if every and (sorted(map(str, names)) != sorted(want) or len(names) != len(set(names))):
        faults.append(f"{name}: rows {names}; the table has {list(want)}")
    for r in found:
        p = want.get(r.get("platform"))
        if p is None:
            faults.append(f"{name}: {r.get('platform')!r} is not a platform in the table")
            continue
        # A row that is the whole table's must name each field; a part names the runner.
        fields = {"runner": p.runner, "rust_target": p.target, "uv_checksum": p.uv_sha256}
        for key, value in fields.items():
            if (every or key in r) and r.get(key) != value:
                faults.append(f"{name} {p.name}: {key} is {r.get(key)!r}; the table's is {value!r}")
    return faults


def test_each_platform_matrix_is_the_table_s(wf: dict[str, Any]) -> None:
    for name in PLATFORM_MATRICES:
        assert matrix_faults(name, rows(job(wf, name))) == [], name
    for name in PART_MATRICES:
        assert matrix_faults(name, rows(job(wf, name)), every=False) == [], name
    platforms = _release_module("platforms")
    assert {r["platform"] for r in rows(job(wf, "run-signed-macos"))} == {
        p for p in platforms.NAMES if p.startswith("macos-")
    }
    assert {r["platform"] for r in rows(job(wf, "test-containers"))} == {
        p for p in platforms.NAMES if p.startswith("linux-")
    }
    assert platforms.by_name("macos-x86_64").runner == "macos-15-intel"


def test_the_matrix_check_finds_every_difference(wf: dict[str, Any]) -> None:
    found = rows(job(wf, "pack"))
    changes = {
        "a row lost": found[1:],
        "a row twice": [*found, found[0]],
        "a row of another platform": [*found[1:], {**found[0], "platform": "linux-riscv64"}],
        "another runner": [{**found[0], "runner": "ubuntu-22.04"}, *found[1:]],
        "another target": [{**found[0], "rust_target": "x86_64-unknown-linux-musl"}, *found[1:]],
        "another uv": [{**found[0], "uv_checksum": "0" * 64}, *found[1:]],
        "no uv": [{k: v for k, v in found[0].items() if k != "uv_checksum"}, *found[1:]],
    }
    for change, changed in changes.items():
        assert matrix_faults("pack", changed), change
    part = rows(job(wf, "run-signed-macos"))
    assert matrix_faults("part", [{**part[0], "runner": "macos-14"}, *part[1:]], every=False)
    assert matrix_faults("part", [{**part[0], "platform": "macos-riscv"}], every=False)


def test_the_release_scripts_read_the_one_platform_table() -> None:
    platforms = _release_module("platforms")
    archives = _release_module("archives")
    manifest = _release_module("generate_wasiverse_manifest")
    assert archives.TARGETS == platforms.TARGETS
    assert archives.NPM_FOLDERS == dict(zip(platforms.TARGETS, platforms.NAMES, strict=True))
    assert manifest.REQUIRED_CWASM_PLATFORMS == platforms.NAMES
    assert len(platforms.NAMES) == 6
    # No script keeps a list of its own: a platform's name or target is spelled in the table.
    for script in ("archives", "generate_wasiverse_manifest", "committed_pins"):
        text = (REPO_ROOT / "release" / f"{script}.py").read_text(encoding="utf-8")
        spelled = [w for p in platforms.PLATFORMS for w in (p.name, p.target) if f'"{w}"' in text]
        assert spelled == [], (script, spelled)
    done = subprocess.run(
        [sys.executable, "-I", str(REPO_ROOT / "release" / "platforms.py"), "list"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout == "".join(f"{p.name}\t{p.target}\n" for p in platforms.PLATFORMS)


def test_no_step_keeps_a_list_of_the_platforms(wf: dict[str, Any]) -> None:
    """A step that names three platforms or more keeps a list the table does not hold."""
    platforms = _release_module("platforms")
    for name, j in wf["jobs"].items():
        for s in j.get("steps", []):
            run = str(s.get("run", ""))
            named = {p.name for p in platforms.PLATFORMS if p.name in run or p.target in run}
            assert len(named) < 3, (name, s.get("name"), sorted(named))


def test_the_release_makes_nothing_for_android(wf: dict[str, Any]) -> None:
    """No Android device has run the command, so this release builds, precompiles, packs,
    tests, and publishes nothing for Android, and no job waits on an Android test."""
    assert "android" not in WORKFLOW.read_text(encoding="utf-8").lower()
    assert not [name for name in wf["jobs"] if "emulator" in name]
    archives = _release_module("archives")
    assert not [t for t in archives.TARGETS if "android" in t]
    assert not [f for f in archives.NPM_FOLDERS.values() if "android" in f]
    manifest = _release_module("generate_wasiverse_manifest")
    assert not [p for p in manifest.REQUIRED_CWASM_PLATFORMS if "android" in p]


def test_the_release_makes_nothing_for_musl(wf: dict[str, Any]) -> None:
    """No program runs on a musl system as the engine is built, so this release builds, packs,
    tests, and publishes nothing for musl Linux, and it runs no Alpine container."""
    text = WORKFLOW.read_text(encoding="utf-8").lower()
    assert "musl" not in text and "alpine" not in text
    archives = _release_module("archives")
    assert not [t for t in archives.TARGETS if "musl" in t]
    assert not [f for f in archives.NPM_FOLDERS.values() if "musl" in f]
    # Every Linux row left is linked for the glibc floor.
    linux = [r for r in rows(job(wf, "build-runners")) if r["platform"].startswith("linux-")]
    assert [r.get("glibc_floor") for r in linux] == ["2.28", "2.28"]


def test_the_precompile_list_is_the_platforms_the_catalog_requires(wf: dict[str, Any]) -> None:
    text = scripts(job(wf, "precompile-cwasm"))
    assert "--features all-arch" in text
    # The platforms and their targets come from the table, one line each, read on a descriptor
    # of their own so that no command in the loop reads them.
    assert in_order(
        text,
        "python3 -I release/platforms.py list > platforms.tsv",
        "while IFS=$'\\t' read -r platform triple <&3; do",
        '--target "$triple"',
        "done 3< platforms.tsv",
    )
    assert "TARGET_MAP" not in text
    manifest = _release_module("generate_wasiverse_manifest")
    assert manifest.REQUIRED_CWASM_PLATFORMS == _release_module("platforms").NAMES
    # A lane without Stage 1 holds both committed catalogs to the same platforms.
    check = scripts(job(wf, "build-runners"))
    assert (
        "uv run --no-project python -I release/committed_pins.py precompiled \\\n"
        "  --manifest manifests/artifacts.toml"
        " --manifest crates/wasiverse-catalog/artifacts.toml \\\n"
        '  || { echo "ERROR: sec-runner publish refused: a committed catalog lacks a precompiled'
        ' module" >&2; exit 1; }'
    ) in check
    assert "want_plats" not in check


def test_build_then_sign_then_pack(wf: dict[str, Any]) -> None:
    for sign in ("sign-macos", "sign-windows"):
        assert "build-runners" in needs(wf, sign)
        condition = job(wf, sign)["if"]
        # A sign job runs on every tag that builds host files, sec-runner tags among them.
        assert "needs.plan-lane.outputs.is_tag == 'true'" in condition
        assert "needs.plan-lane.outputs.build_runners == 'true'" in condition
        assert "lane ==" not in condition and "lane !=" not in condition
        assert job(wf, sign)["environment"] == "signing"
    assert {"build-runners", "sign-macos", "sign-windows", "run-signed-macos"} <= set(
        needs(wf, "pack")
    )
    built = (
        "needs.plan-lane.outputs.build_runners == 'true' && needs.build-runners.result == 'success'"
    )
    signs = f"always() && needs.plan-lane.outputs.is_tag == 'true' && {built}"
    assert job(wf, "sign-macos")["if"] == signs
    # The owner's setting may leave the Windows command unsigned; it is asked of nothing else.
    assert job(wf, "sign-windows")["if"] == (
        f"{signs} && needs.plan-lane.outputs.sign_windows == 'true'"
    )
    # On a tag the macOS sign job and the signed commands' runs must have succeeded. The Windows
    # one must have too, or have been skipped by that setting; any other result packs nothing.
    assert job(wf, "pack")["if"] == (
        f"always() && {built} && (needs.plan-lane.outputs.is_tag != 'true' || "
        "(needs.sign-macos.result == 'success' && needs.run-signed-macos.result == 'success' && "
        "(needs.sign-windows.result == 'success' || (needs.sign-windows.result == 'skipped' && "
        "needs.plan-lane.outputs.sign_windows == 'false'))))"
    )
    text = scripts(job(wf, "pack"))
    assert in_order(
        text,
        'command="incoming/signed/wasiverse${exe}"',
        "release/archives.py pack",
        'npm pack "./$stage"',
        "release/pack_wheel.py",
        "release/archives.py same",
        'want="$("${out}/${binary_name}" --version)"',
    )


def run_bash(script: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """A workflow step's script under bash, with this interpreter as its python3."""
    if os.name == "nt":
        pytest.skip("these steps run on Linux and macOS runners' bash here")
    path = os.pathsep.join((str(Path(sys.executable).parent), os.environ["PATH"]))
    return subprocess.run(
        ["bash", "-c", script],
        cwd=cwd,
        env={"PATH": path, "HOME": str(cwd), **env},
        capture_output=True,
        text=True,
    )


def workspace_version() -> str:
    """The release version without any rehearsal suffix, for tests that build both a real release
    commit and rehearsal commits beside it."""
    cargo = tomllib.loads((REPO_ROOT / "Cargo.toml").read_text(encoding="utf-8"))
    return str(cargo["workspace"]["package"]["version"]).partition("-")[0]


class PlanRepo:
    """A made-up repository holding what the plan step reads: a commit on main, one beside it,
    and beside that a rehearsal commit for each suffix, whose workspace version has a hyphen."""

    # The plan reads the workspace's version and, for a lane that builds Python and the host
    # files, the suites' shard list.
    READS = ("tests/suites/shards.py", "tests/suites/shards.toml")
    # The forms a rehearsal's version takes after its hyphen: each is a rehearsal.
    REHEARSALS = ("rc.1", "alpha", "1", "x")

    def __init__(self, path: Path, version: str) -> None:
        self.path = path
        path.mkdir(parents=True)
        for rel in self.READS:
            (path / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO_ROOT / rel, path / rel)
        # A runner lane checks the committed catalogs. These commits stand for catalogs that pin
        # a precompiled module for every platform, so the lane is decided by its tag alone.
        (path / "release").mkdir()
        (path / "release" / "committed_pins.py").write_text("", encoding="utf-8")
        self.git("init", "-q", "-b", "main")
        self.on_main = self.commit(version, "on main")
        self.git("update-ref", "refs/remotes/origin/main", self.on_main)
        self.git("switch", "-q", "-c", "beside")
        self.off_main = self.commit(version, "beside main")
        self.rehearsals = {s: self.commit(f"{version}-{s}", s) for s in self.REHEARSALS}
        self.rehearsal = self.rehearsals["rc.1"]

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
            + list(args),
            cwd=self.path,
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    def commit(self, version: str, what: str) -> str:
        (self.path / "Cargo.toml").write_text(
            f'[workspace.package]\nversion = "{version}"\n', encoding="utf-8"
        )
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", what)
        return self.git("rev-parse", "HEAD")

    def at(self, sha: str) -> Path:
        self.git("switch", "-q", "--detach", sha)
        return self.path


def stand_in_curl(folder: Path) -> tuple[str, Path]:
    """A PATH whose `curl` asks no host: it writes down each address and answers 404, as a
    registry does for a version it has never held."""
    folder.mkdir()
    asked = folder / "asked"
    curl = folder / "curl"
    curl.write_text(f'#!/bin/sh\necho "$*" >> "{asked}"\nprintf 404\n', encoding="utf-8")
    curl.chmod(0o755)
    path = os.pathsep.join((str(folder), str(Path(sys.executable).parent), os.environ["PATH"]))
    return path, asked


# The jobs that sign or attest a rehearsal on purpose, each with its reason. Any other job that
# holds a write permission, names an environment, or reads a secret publishes, so it must check
# that the run is not a rehearsal.
SIGN_A_REHEARSAL: dict[str, str] = {
    "stage1-manifest-and-attest": "attests the programs, so a rehearsal shows attesting works",
    "stage2-attest-and-verify": "attests and verifies the host files, as the release will",
    "sign-macos": "signs and notarizes the macOS command, so a rehearsal shows the keys work",
    "sign-windows": "signs the Windows command, so a rehearsal shows the service works",
}
NOT_A_REHEARSAL = "needs.plan-lane.outputs.prerelease == 'false'"


def holds_power(j: dict[str, Any]) -> list[str]:
    """What a job holds that a run of a rehearsal must not use: a write permission, an
    environment, or a secret other than the run's own token."""
    held = []
    permissions = j.get("permissions", {})
    if isinstance(permissions, str):
        if permissions != "read-all":
            held.append(f"permissions {permissions}")
    else:
        held += [f"{k}: write" for k, v in permissions.items() if str(v) == "write"]
    if j.get("environment"):
        held.append("an environment")
    secrets = set(re.findall(r"secrets\.(\w+)", str(j))) - {"GITHUB_TOKEN"}
    held += [f"secrets.{s}" for s in sorted(secrets)]
    return held


def publishing_jobs(wf: dict[str, Any]) -> set[str]:
    """The jobs that hold a power and are not named to sign a rehearsal, and every job after one
    of them, which reads back what it published."""
    found = {n for n, j in wf["jobs"].items() if holds_power(j) and n not in SIGN_A_REHEARSAL}
    while True:
        after = {n for n in wf["jobs"] if set(needs(wf, n)) & found} - found
        if not after:
            return found
        found |= after


def rehearsal_faults(wf: dict[str, Any]) -> list[str]:
    faults = []
    if wf.get("permissions") != {}:
        faults.append(f"the workflow grants {wf.get('permissions')!r} to every job")
    for name in sorted(publishing_jobs(wf)):
        condition = str(job(wf, name).get("if", "")).strip()
        if condition.startswith("${{") and condition.endswith("}}"):
            condition = condition[3:-2].strip()
        clauses = [c.strip() for c in condition.split("&&")]
        # One clause of a condition joined by `&&` alone, so no other clause can let it through.
        if NOT_A_REHEARSAL not in clauses or "||" in condition:
            faults.append(f"{name} holds {holds_power(job(wf, name))} and runs on a rehearsal")
        if "plan-lane" not in needs(wf, name):
            faults.append(f"{name} does not need plan-lane")
    for name in SIGN_A_REHEARSAL:
        if name not in wf["jobs"] or not holds_power(job(wf, name)):
            faults.append(f"{name} is named to sign a rehearsal and holds nothing")
    return faults


def test_every_job_that_could_publish_refuses_a_rehearsal(wf: dict[str, Any]) -> None:
    assert rehearsal_faults(wf) == []
    assert publishing_jobs(wf)


def test_the_rehearsal_check_finds_a_new_job_that_could_publish(wf: dict[str, Any]) -> None:
    plain = {"needs": ["plan-lane"], "if": "needs.plan-lane.outputs.is_tag == 'true'"}
    powers = [{"permissions": {scope: "write"}} for scope in WRITE_SCOPES]
    powers += [{"permissions": "write-all"}, {"environment": "somewhere"}]
    powers += [{"steps": [{"env": {"T": "${{ secrets.A_TOKEN }}"}, "run": "true"}]}]
    for power in powers:
        changed = {**wf, "jobs": {**wf["jobs"], "publish-extra": {**plain, **power}}}
        assert rehearsal_faults(changed), power
        # The same job checking for a rehearsal passes, and loses it to an `||`.
        checked = {**plain, **power, "if": f"{plain['if']} && {NOT_A_REHEARSAL}"}
        changed["jobs"]["publish-extra"] = checked
        assert rehearsal_faults(changed) == [], power
        changed["jobs"]["publish-extra"] = {**checked, "if": f"{checked['if']} || always()"}
        assert rehearsal_faults(changed), power
    # A job after a publishing one reads back what it published, so it checks too.
    reader = {"needs": ["plan-lane", "publish-github-release"], "if": "always()"}
    assert rehearsal_faults({**wf, "jobs": {**wf["jobs"], "read-extra": reader}})
    assert rehearsal_faults({**wf, "permissions": {"contents": "write"}})


WRITE_SCOPES = ("contents", "id-token", "packages", "attestations", "pages")
PUBLISH_VARIABLE = "vars.ENABLE_WASIVERSE_PUBLISH"


def test_the_plan_reads_all_of_main_and_the_one_publish_switch(wf: dict[str, Any]) -> None:
    """The ancestry check needs main's history: a shallow checkout holds no `origin/main`, and
    would refuse every real tag, which only the real tag would show."""
    plan = job(wf, "plan-lane")
    checkout = [s for s in plan["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkout) == 1 and checkout[0]["with"]["fetch-depth"] == 0
    step = next(s for s in plan["steps"] if s.get("id") == "plan")
    assert step["env"]["PUBLISH_ENABLED"] == f"${{{{ {PUBLISH_VARIABLE} }}}}"
    # Publishing is switched by that one variable: no other has PUBLISH in its name, and the
    # only variable a job's condition reads is it, compared to 'true'.
    text = WORKFLOW.read_text(encoding="utf-8")
    assert {v for v in re.findall(r"vars\.(\w+)", text) if "PUBLISH" in v} == {
        PUBLISH_VARIABLE.removeprefix("vars.")
    }
    for name, j in wf["jobs"].items():
        condition = str(j.get("if", ""))
        for read in re.findall(r"vars\.\w+[^&|)]*", condition):
            assert read.strip() == f"{PUBLISH_VARIABLE} == 'true'", (name, read)


def test_a_release_tag_is_on_main_and_a_rehearsal_tag_never_publishes(
    wf: dict[str, Any], tmp_path: Path
) -> None:
    plan = job(wf, "plan-lane")
    assert plan["outputs"]["prerelease"] == "${{ steps.plan.outputs.prerelease }}"
    step = next(s for s in plan["steps"] if s.get("id") == "plan")
    version = workspace_version()
    repo = PlanRepo(tmp_path / "repo", version)
    path, asked = stand_in_curl(tmp_path / "bin")
    real = f"refs/tags/wasiverse-v{version}"
    guest = "refs/tags/sec-guest-awk-1"
    runner = "refs/tags/sec-runner-1"
    on, off = repo.on_main, repo.off_main
    ancestor = "must be an ancestor of origin/main"
    mismatch = "disagrees with workspace version"
    # (ref, commit, publishing on) -> the plan's `prerelease`, or the refusal's words.
    cases: dict[tuple[str, str, bool], str] = {}
    for publishing in (False, True):
        cases |= {
            (real, on, publishing): "false",
            (real, off, publishing): ancestor,
            (guest, on, publishing): "false",
            (guest, off, publishing): ancestor,
            (runner, on, publishing): "false",
            (runner, off, publishing): ancestor,
            ("refs/heads/dev", off, publishing): "false",
            ("refs/tags/release-v1", on, publishing): "unrecognized release tag",
        }
        for suffix, sha in repo.rehearsals.items():
            want = "never publishes" if publishing else "true"
            cases[(f"{real}-{suffix}", sha, publishing)] = want
            # A rehearsal's tag on a commit of the release's version is not its version.
            cases[(f"{real}-{suffix}", on, publishing)] = mismatch
        # Tags that look like the release's but are not its version, each refused.
        for tag in (
            f"wasiverse-v{version}-",
            f"wasiverse-v{version}+build",
            f"wasiverse-v{version}.post1",
            f"wasiverse-v{version}rc1",
            f"wasiverse-v{version}_rc1",
            f"wasiverse-v-{version}",
            "wasiverse-vX",
            "wasiverse-v",
        ):
            cases[(f"refs/tags/{tag}", on, publishing)] = mismatch
    for i, ((ref, sha, publishing), want) in enumerate(cases.items()):
        output = tmp_path / f"output-{i}"
        env = {
            "PATH": path,
            "EVENT_REF": ref,
            "GITHUB_SHA": sha,
            "INPUT_LANE": "full",
            "INPUT_GUEST": "",
            "PUBLISH_ENABLED": "true" if publishing else "",
            "WINDOWS_SERVICE": "none",
            "GITHUB_OUTPUT": str(output),
        }
        asked.unlink(missing_ok=True)
        done = run_bash(step["run"], repo.at(sha), env)
        case = (ref, sha == on, publishing)
        if want in ("true", "false"):
            assert done.returncode == 0, (case, done.stderr)
            lines = output.read_text(encoding="utf-8").splitlines()
            assert f"prerelease={want}" in lines, case
        else:
            assert done.returncode != 0 and want in done.stderr, (case, done.stderr)
            assert not output.exists() or "prerelease=" not in output.read_text("utf-8"), case
        # Only a runner tag on main with publishing on asks the registries, and only after its
        # commit is found on main.
        assert asked.exists() is (ref == runner and sha == on and publishing), case


def test_only_the_value_none_leaves_windows_unsigned(wf: dict[str, Any], tmp_path: Path) -> None:
    variable = "vars.WASIVERSE_WINDOWS_SIGNING_SERVICE"
    readers = {name for name, j in wf["jobs"].items() if variable in str(j)}
    # The sign job reads it for the service's name; every other job decides by the plan's output.
    assert readers == {"plan-lane", "sign-windows"}
    plan = job(wf, "plan-lane")
    assert plan["outputs"]["sign_windows"] == "${{ steps.plan.outputs.sign_windows }}"
    step = next(s for s in plan["steps"] if s.get("id") == "plan")
    assert step["env"]["WINDOWS_SERVICE"] == f"${{{{ {variable} }}}}"
    version = workspace_version()
    repo = PlanRepo(tmp_path / "repo", version)
    refs = ("refs/heads/dev", f"refs/tags/wasiverse-v{version}")
    values = ("none", "", "trusted-signing", "None", " none", "nonesuch")
    # A tag is the only run that ships; with publishing off it asks no registry here. The lane is
    # the full one, since a runner lane is refused while the committed catalogs pin no
    # precompiled module. The tag's commit is on main, as every release tag's must be.
    for i, (ref, value) in enumerate(itertools.product(refs, values)):
        output = tmp_path / f"output-{i}"
        env = {
            "EVENT_REF": ref,
            "GITHUB_SHA": repo.on_main,
            "INPUT_LANE": "full",
            "INPUT_GUEST": "",
            "PUBLISH_ENABLED": "",
            "WINDOWS_SERVICE": value,
            "GITHUB_OUTPUT": str(output),
        }
        done = run_bash(step["run"], repo.at(repo.on_main), env)
        assert done.returncode == 0, done.stderr
        want = "false" if value == "none" else "true"
        lines = output.read_text(encoding="utf-8").splitlines()
        assert f"sign_windows={want}" in lines, (ref, value)
        assert f"is_tag={'true' if ref.startswith('refs/tags/') else 'false'}" in lines


def test_a_tag_packs_an_unsigned_command_for_windows_alone_and_only_when_told(
    wf: dict[str, Any], tmp_path: Path
) -> None:
    pack = job(wf, "pack")
    download = next(s for s in pack["steps"] if s.get("name") == "Download the signed command")
    assert download["if"] == (
        "matrix.signed == 'true' && needs.plan-lane.outputs.is_tag == 'true' && "
        "(runner.os != 'Windows' || needs.plan-lane.outputs.sign_windows != 'false')"
    )
    signed = {r["platform"]: r["rust_target"] for r in rows(pack) if r.get("signed") == "true"}
    assert set(signed) == {"macos-x86_64", "macos-aarch64", "windows-x86_64", "windows-aarch64"}
    step = next(s for s in pack["steps"] if 'command="incoming/signed/' in s.get("run", ""))
    assert step["env"]["SIGN_WINDOWS"] == "${{ needs.plan-lane.outputs.sign_windows }}"
    choice, rest = step["run"].split('row="$(', 1)
    assert rest and "command=" not in rest
    # The command chosen is the one packed.
    assert 'cp "$command" "${out}/${binary_name}"' in rest
    assert "incoming/built/wasiverse${exe}" not in rest
    for platform, target in signed.items():
        windows = platform.startswith("windows-")
        name = "wasiverse.exe" if windows else "wasiverse"
        for answer in ("true", "false", ""):
            for has_signed in (False, True):
                cwd = tmp_path / f"{platform}-{answer or 'empty'}-{has_signed}"
                (cwd / "incoming" / "built").mkdir(parents=True)
                (cwd / "incoming" / "built" / name).write_bytes(b"built")
                digest = hashlib.sha256(b"built").hexdigest()
                (cwd / "incoming" / "built" / "BUILD_SHA256SUMS").write_text(f"{digest}  {name}\n")
                if has_signed:
                    (cwd / "incoming" / "signed").mkdir()
                    (cwd / "incoming" / "signed" / name).write_bytes(b"signed")
                summary = cwd / "summary.md"
                env = {
                    "VERSION": "0.1.0",
                    "IS_TAG": "true",
                    "TARGET_PLATFORM": platform,
                    "RUST_TARGET": target,
                    "IS_SIGNED": "true",
                    "SIGN_WINDOWS": answer,
                    "GITHUB_STEP_SUMMARY": str(summary),
                }
                done = run_bash(choice + '\necho "chose $command"\n', cwd, env)
                case = (platform, answer, has_signed, done.stderr)
                if windows and answer == "false":
                    assert f"chose incoming/built/{name}" in done.stdout, case
                    assert f"unsigned: {platform}" in summary.read_text(encoding="utf-8"), case
                    continue
                assert not summary.exists(), case
                if has_signed:
                    assert f"chose incoming/signed/{name}" in done.stdout, case
                else:
                    assert done.returncode == 1 and "chose" not in done.stdout, case


def _release_notes_step(wf: dict[str, Any]) -> tuple[dict[str, Any], str]:
    release = job(wf, "publish-github-release")
    step = next(s for s in release["steps"] if "build/release-notes.md" in s.get("run", ""))
    start = step["run"].index("mkdir -p build\n")
    end = step["run"].index("python3 -I release/github_release.py upload")
    return step, "set -euo pipefail\n" + step["run"][start:end]


def test_the_release_notes_say_when_the_windows_command_is_unsigned(
    wf: dict[str, Any], tmp_path: Path
) -> None:
    from tests.test_install_page import verify_faults

    step, script = _release_notes_step(wf)
    assert step["env"]["SIGN_WINDOWS"] == "${{ needs.plan-lane.outputs.sign_windows }}"
    assert step["env"]["BUILD_RUNNERS"] == "${{ needs.plan-lane.outputs.build_runners }}"
    assert step["env"]["LANE"] == "${{ needs.plan-lane.outputs.lane }}"
    assert step["env"]["TARGET_GUEST"] == "${{ needs.plan-lane.outputs.target_guest }}"
    assert step["env"]["PRERELEASE"] == "${{ needs.plan-lane.outputs.prerelease }}"
    for i, (signs, runners, said) in enumerate(
        (("false", "true", True), ("true", "true", False), ("", "true", False))
        + (("false", "false", False),)
    ):
        cwd = tmp_path / str(i)
        cwd.mkdir()
        env = {
            "VERSION": "0.1.0",
            "TAG": "wasiverse-v0.1.0",
            "REPO": "o/r",
            "LANE": "full" if runners == "true" else "class_b_guest",
            "TARGET_GUEST": "" if runners == "true" else "jq",
            "PRERELEASE": "false",
            "SIGN_WINDOWS": signs,
            "BUILD_RUNNERS": runners,
        }
        done = run_bash(script, cwd, env)
        assert done.returncode == 0, done.stderr
        notes = (cwd / "build" / "release-notes.md").read_text(encoding="utf-8")
        # As strict as the release's own verify: this workflow, at this tag, on a hosted runner.
        assert (
            "gh attestation verify <file> --repo o/r"
            " --signer-workflow o/r/.github/workflows/release.yml"
            " --source-ref refs/tags/wasiverse-v0.1.0 --deny-self-hosted-runners"
        ) in notes
        # And so is every other verify line the notes hold, by the pages' own check.
        assert verify_faults(notes, "o/r", "wasiverse-v0.1.0") == [], notes
        assert ("The Windows command is not signed." in notes) is said, (signs, runners)
        built = runners == "true"
        assert ("The Windows command is signed." in notes) is (built and signs == "true"), (
            signs,
            runners,
        )
        assert (
            "built for Linux with glibc 2.28 or later, macOS, and Windows,"
            " each on x86-64 and aarch64." in notes
        ) is built, runners
        assert (
            "No prebuilt file serves another Linux C library or a mobile system." in notes
        ) is built, runners
        assert ("The macOS command is signed and notarized." in notes) is built, runners
        assert ("The Linux command is not signed." in notes) is built, runners
        assert ("wheel's native module" in notes and "npm addon" in notes) is built, runners
        assert ("No Homebrew tap serves the attached formula yet." in notes) is built, runners
        assert ("Known in this release:" in notes) is built, runners
        known = [line[2:] for line in notes.splitlines() if line.startswith("- ")]
        assert len(known) == (6 if built else 0), notes
        if built:
            # Each is a rule a caller meets with no error to explain it, or one error for all.
            for words in (
                "Importing Matplotlib needs a writable folder",
                "A backslash in a file name",
                "virtual clock",
                "signal handler",
                "Compiling a WebAssembly file of your own",
                "In the Python program, with a grant at or under /tmp and no HOME in env,"
                " HOME is /tmp itself.",
            ):
                assert sum(words in line for line in known) == 1, words
            assert sum("catalog of your own" in line for line in known) == 1, known
            assert not any("256 levels" in line for line in known), notes
            # A display of any size is delivered or said to be cut, so no line warns of one.
            assert not any("display" in line for line in known), notes


def test_the_release_notes_name_each_lane_and_mark_a_rehearsal(
    wf: dict[str, Any], tmp_path: Path
) -> None:
    from tests.test_install_page import verify_faults

    _, script = _release_notes_step(wf)

    # A rehearsal tag cannot be mistaken for a public release, whether PRERELEASE is set, the
    # version carries a hyphen, or the tag itself is a rehearsal tag.
    rehearsal_cases = (
        ("0.1.0-rc.1", "wasiverse-v0.1.0-rc.1", "true"),
        ("0.1.0-rc.1", "wasiverse-v0.1.0-rc.1", "false"),
        ("0.1.0", "wasiverse-v0.1.0-rc.1", "false"),
    )
    for i, (version, tag, prerelease) in enumerate(rehearsal_cases):
        cwd = tmp_path / f"rehearsal-{i}"
        cwd.mkdir()
        env = {
            "VERSION": version,
            "TAG": tag,
            "REPO": "o/r",
            "LANE": "full",
            "TARGET_GUEST": "",
            "PRERELEASE": prerelease,
            "SIGN_WINDOWS": "false",
            "BUILD_RUNNERS": "true",
        }
        done = run_bash(script, cwd, env)
        assert done.returncode == 0, done.stderr
        notes = (cwd / "build" / "release-notes.md").read_text(encoding="utf-8")
        first_line = notes.splitlines()[0]
        assert first_line == f"wasiverse {version} (rehearsal, not a public release)", first_line
        assert (
            f"This is a release rehearsal for tag {tag}, not a public release."
            " Nothing is published to PyPI, npm, or crates.io."
        ) in notes
        assert "Known in this rehearsal:" in notes
        assert "Known in this release:" not in notes
        assert "This release is built" not in notes
        assert "Every file of this release" not in notes
        assert verify_faults(notes, "o/r", tag) == [], notes

    # A security lane marked as a rehearsal stays consistent with its rehearsal banner.
    for lane, target, tag, runners in (
        ("class_a_runner", "", "sec-runner-20260418", "true"),
        ("class_b_guest", "jq", "sec-guest-jq-20260418", "false"),
    ):
        cwd = tmp_path / f"rehearsal-{lane}"
        cwd.mkdir()
        done = run_bash(
            script,
            cwd,
            {
                "VERSION": "0.1.0-rc.1",
                "TAG": tag,
                "REPO": "o/r",
                "LANE": lane,
                "TARGET_GUEST": target,
                "PRERELEASE": "true",
                "SIGN_WINDOWS": "false",
                "BUILD_RUNNERS": runners,
            },
        )
        assert done.returncode == 0, done.stderr
        notes = (cwd / "build" / "release-notes.md").read_text(encoding="utf-8")
        assert "This security rehearsal rebuilds" in notes
        assert "This security release" not in notes
        assert notes.lower().count("nothing is published to pypi, npm, or crates.io") == 1, notes
        assert verify_faults(notes, "o/r", tag) == [], notes

    # The runner security lane builds host files only, with no rebuilt programs and no install
    # scripts or package manifests attached.
    runner_cwd = tmp_path / "runner"
    runner_cwd.mkdir()
    runner_tag = "sec-runner-20260418"
    done = run_bash(
        script,
        runner_cwd,
        {
            "VERSION": "0.1.1",
            "TAG": runner_tag,
            "REPO": "o/r",
            "LANE": "class_a_runner",
            "TARGET_GUEST": "",
            "PRERELEASE": "false",
            "SIGN_WINDOWS": "true",
            "BUILD_RUNNERS": "true",
        },
    )
    assert done.returncode == 0, done.stderr
    runner_notes = (runner_cwd / "build" / "release-notes.md").read_text(encoding="utf-8")
    assert runner_notes.splitlines()[0] == "wasiverse 0.1.1"
    assert (
        f"This security release rebuilds the command, libraries, and packages for tag {runner_tag}."
        " No program is rebuilt, and no install script or package manifest is attached."
    ) in runner_notes
    assert "No Homebrew tap serves the attached formula yet." not in runner_notes
    assert "The Windows command is signed." in runner_notes
    assert "The Windows command is not signed." not in runner_notes
    assert "Known in this release:" in runner_notes
    assert verify_faults(runner_notes, "o/r", runner_tag) == [], runner_notes

    # The single-program security lanes rebuild one program only, with no command, library, or
    # package.
    for lane, target, tag in (
        ("class_b_guest", "jq", "sec-guest-jq-20260418"),
        ("class_c_python", "python", "sec-guest-python-20260418"),
    ):
        cwd = tmp_path / lane
        cwd.mkdir()
        done = run_bash(
            script,
            cwd,
            {
                "VERSION": "0.1.0",
                "TAG": tag,
                "REPO": "o/r",
                "LANE": lane,
                "TARGET_GUEST": target,
                "PRERELEASE": "false",
                "SIGN_WINDOWS": "false",
                "BUILD_RUNNERS": "false",
            },
        )
        assert done.returncode == 0, done.stderr
        notes = (cwd / "build" / "release-notes.md").read_text(encoding="utf-8")
        assert notes.splitlines()[0] == "wasiverse 0.1.0"
        assert (
            f"This security release rebuilds the {target} program for tag {tag}."
            " No command, library, or package is attached,"
            " and nothing is published to PyPI, npm, or crates.io."
        ) in notes
        assert "Known in this release:" not in notes
        assert "The macOS command is signed" not in notes
        assert "No Homebrew tap" not in notes
        assert verify_faults(notes, "o/r", tag) == [], notes


SIGN_JOBS = ("sign-macos", "sign-windows")
MACOS_SECRETS = (
    "APPLE_DEVELOPER_ID_P12",
    "APPLE_DEVELOPER_ID_P12_PASSWORD",
    "APPLE_TEAM_ID",
    "APPLE_NOTARY_KEY_P8",
    "APPLE_NOTARY_KEY_ID",
    "APPLE_NOTARY_ISSUER_ID",
)
WINDOWS_SECRETS = (
    "AZURE_TENANT_ID",
    "AZURE_CLIENT_ID",
    "TRUSTED_SIGNING_ENDPOINT",
    "TRUSTED_SIGNING_ACCOUNT",
    "TRUSTED_SIGNING_PROFILE",
    "WINDOWS_SIGNING_API_KEY",
    "WINDOWS_SIGNING_CREDENTIAL",
    "WINDOWS_SIGNING_CERTIFICATE_ID",
    "AZURE_KEY_VAULT_URL",
    "AZURE_KEY_VAULT_CERTIFICATE",
)
TEAM = "${{ vars.WASIVERSE_APPLE_TEAM_ID }}"
SIGNER = "${{ vars.WASIVERSE_WINDOWS_SIGNER }}"
ACTIONS = re.compile(r"actions/(checkout|download-artifact|upload-artifact)@[0-9a-f]{40}$")


def only_signing_folder(j: dict[str, Any]) -> None:
    """The job checks out `release/signing/` alone, with no credential left behind."""
    checkouts = [s for s in j["steps"] if "actions/checkout@" in str(s.get("uses", ""))]
    assert len(checkouts) == 1
    w = checkouts[0]["with"]
    assert w["sparse-checkout"].strip() == "/release/signing/"
    assert w["sparse-checkout-cone-mode"] is False
    assert w["persist-credentials"] is False
    assert "repository" not in w and "ref" not in w


def test_the_sign_jobs_build_nothing_and_read_only_the_signing_folder(wf: dict[str, Any]) -> None:
    for name in SIGN_JOBS:
        j = job(wf, name)
        assert j["environment"] == "signing"
        want = {"contents": "read"}
        if name == "sign-windows":
            # Two of the three Windows services sign in by the job's OIDC token.
            want["id-token"] = "write"
        assert j["permissions"] == want, name
        only_signing_folder(j)
        text = scripts(j)
        for tool in ("cargo", "maturin", "npm", "rustup", "uv ", "pip "):
            assert not re.search(rf"(^|[^-\w]){re.escape(tool)}", text), (name, tool)
        for s in j["steps"]:
            if "uses" in s:
                assert ACTIONS.match(s["uses"].split(" ")[0]), (name, s["uses"])
        # The first step that runs anything checks the secrets, on a tag and the same way on a
        # runner lane's tag.
        first = next(s for s in j["steps"] if "run" in s)
        platform = name.removeprefix("sign-")
        assert (
            f'release/signing/check_secrets.py --ref "$GITHUB_REF" --platform {platform}'
            in first["run"]
        )
        # Each command is checked against its build row's sums before it is signed.
        for p in (f"{platform}-x86_64", f"{platform}-aarch64"):
            downloads = [s for s in j["steps"] if s.get("with", {}).get("name") == f"built-{p}"]
            assert len(downloads) == 1 and downloads[0]["with"]["digest-mismatch"] == "error"
            uploads = [s for s in j["steps"] if s.get("with", {}).get("name") == f"signed-{p}"]
            assert len(uploads) == 1, p
            assert uploads[0]["with"]["if-no-files-found"] == "error"
        assert in_order(text, "sha256sum -c BUILD_SHA256SUMS", "release/signing/sign_")


def test_only_the_sign_jobs_read_the_signing_secrets(wf: dict[str, Any]) -> None:
    for name, j in wf["jobs"].items():
        text = str(j)
        for secret in (*MACOS_SECRETS, *WINDOWS_SECRETS):
            if f"secrets.{secret}" in text:
                want = "sign-macos" if secret in MACOS_SECRETS else "sign-windows"
                assert name == want, (name, secret)
    for name, secrets in (("sign-macos", MACOS_SECRETS), ("sign-windows", WINDOWS_SECRETS)):
        text = str(job(wf, name))
        for secret in secrets:
            assert f"${{{{ secrets.{secret} }}}}" in text, (name, secret)
    windows = job(wf, "sign-windows")
    service = "${{ vars.WASIVERSE_WINDOWS_SIGNING_SERVICE }}"
    for s in windows["steps"]:
        if "check_secrets.py" in s.get("run", "") or "sign_windows.py" in s.get("run", ""):
            assert s["env"]["WASIVERSE_WINDOWS_SIGNING_SERVICE"] == service
    assert 'release/signing/sign_windows.py "$WASIVERSE_WINDOWS_SIGNING_SERVICE"' in scripts(
        windows
    )
    # A secret the code no longer reads is not passed to it.
    assert "AZURE_SUBSCRIPTION_ID" not in WORKFLOW.read_text(encoding="utf-8")


def test_each_sign_job_names_the_signer_the_release_is_judged_against(
    wf: dict[str, Any],
) -> None:
    mac = job(wf, "sign-macos")
    check = next(s for s in mac["steps"] if "check_secrets.py" in s.get("run", ""))
    assert check["env"]["WASIVERSE_APPLE_TEAM_ID"] == TEAM
    windows = job(wf, "sign-windows")
    check = next(s for s in windows["steps"] if "check_secrets.py" in s.get("run", ""))
    assert check["env"]["WASIVERSE_WINDOWS_SIGNER"] == SIGNER
    verify = [s for s in windows["steps"] if "verify_windows.ps1" in s.get("run", "")]
    assert len(verify) == 1
    assert verify[0]["env"]["WASIVERSE_WINDOWS_SIGNER"] == SIGNER
    assert '-Signer "$env:WASIVERSE_WINDOWS_SIGNER"' in verify[0]["run"]


def test_the_macos_job_signs_notarizes_keeps_the_log_and_deletes_its_keychain(
    wf: dict[str, Any],
) -> None:
    j = job(wf, "sign-macos")
    assert j["runs-on"] == "macos-15"
    text = scripts(j)
    assert in_order(
        text,
        "release/signing/check_secrets.py",
        "sign_macos.sh keychain",
        "sign_macos.sh sign",
        "release/signing/wasiverse.entitlements",
        "sign_macos.sh notarize",
    )
    last = [s for s in j["steps"] if "sign_macos.sh cleanup" in s.get("run", "")]
    assert len(last) == 1 and last[0]["if"] == "always()"
    for p in ("macos-x86_64", "macos-aarch64"):
        logs = [s for s in j["steps"] if s.get("with", {}).get("name") == f"notary-log-{p}"]
        assert len(logs) == 1, p
        # A refused notarization still keeps Apple's log; a missing log is an error only when
        # nothing earlier failed.
        assert logs[0]["if"] == "always()", p
        assert (
            logs[0]["with"]["if-no-files-found"]
            == "${{ job.status == 'success' && 'error' || 'warn' }}"
        ), p
    script = (REPO_ROOT / "release" / "signing" / "sign_macos.sh").read_text(encoding="utf-8")
    assert "codesign --force --options runtime --timestamp --entitlements" in script
    assert "ditto -c -k --keepParent" in script
    assert "notarytool submit" in script and "--wait" in script
    assert "notarytool log" in script
    assert "security delete-keychain" in script


def test_the_signed_macos_commands_run_before_anything_is_packed(wf: dict[str, Any]) -> None:
    j = job(wf, "run-signed-macos")
    assert "environment" not in j
    assert "secrets." not in str(j)
    assert j["permissions"] == {"contents": "read"}
    assert "sign-macos" in needs(wf, "run-signed-macos")
    assert "needs.sign-macos.result == 'success'" in j["if"]
    assert {r["platform"]: r["runner"] for r in rows(j)} == {
        "macos-x86_64": "macos-15-intel",
        "macos-aarch64": "macos-15",
    }
    only_signing_folder(j)
    assert "sh release/signing/run_signed.sh incoming/signed/wasiverse" in scripts(j)
    script = (REPO_ROOT / "release" / "signing" / "run_signed.sh").read_text(encoding="utf-8")
    assert in_order(
        script,
        'judge_run.py" --compiled 1 --loaded 0',
        'judge_run.py" --compiled 0 --loaded 1',
    )
    assert "grep" not in script


def test_a_dispatch_rehearses_the_entitlement_with_an_ad_hoc_signature(
    wf: dict[str, Any],
) -> None:
    j = job(wf, "run-signed-macos")
    # On a tag the commands must have been signed; a dispatch that built them rehearses with
    # an ad-hoc signature, and pack's own condition is untouched.
    assert j["if"].startswith("always() && (needs.sign-macos.result == 'success' || (")
    assert "needs.plan-lane.outputs.is_tag != 'true'" in j["if"]
    assert "needs.build-runners.result == 'success'" in j["if"]
    assert "build-runners" in needs(wf, "run-signed-macos")
    assert "signing" not in str(j.get("environment", ""))
    assert "secrets." not in str(j)
    tagged = "needs.sign-macos.result == 'success'"
    dispatched = "needs.sign-macos.result != 'success'"
    named = {s.get("with", {}).get("name"): s for s in j["steps"]}
    assert named["signed-${{ matrix.platform }}"]["if"] == tagged
    assert named["built-${{ matrix.platform }}"]["if"] == dispatched
    rehearsal = [s for s in j["steps"] if "rehearse_macos.sh" in s.get("run", "")]
    assert len(rehearsal) == 1 and rehearsal[0]["if"] == dispatched
    assert in_order(
        rehearsal[0]["run"],
        "sha256sum -c BUILD_SHA256SUMS",
        "chmod 755",
        "codesign --force --sign - --options runtime --entitlements"
        " release/signing/wasiverse.entitlements",
        "codesign --force --sign - --options runtime ",
        'sh release/signing/rehearse_macos.sh "$control" "$entitled" "$GITHUB_STEP_SUMMARY"',
    )
    tag = [s for s in j["steps"] if "run_signed.sh incoming/signed/wasiverse" in s.get("run", "")]
    assert len(tag) == 1 and tag[0]["if"] == tagged
    script = (REPO_ROOT / "release" / "signing" / "rehearse_macos.sh").read_text(encoding="utf-8")
    # jq's files are fetched once, by the entitled command, and the control runs on copies.
    assert in_order(
        script,
        'run_signed.sh" --keep "$shared/jq" "$entitled" "$from"',
        'run_signed.sh" --ready "$shared/jq" "$control"',
    )


def test_the_packed_and_the_published_commands_signatures_are_judged(wf: dict[str, Any]) -> None:
    gate = {
        "test-hosted": "needs.plan-lane.outputs.is_tag == 'true'",
        "post-publish-confirm": "needs.plan-lane.outputs.build_runners == 'true'",
    }
    for name, condition in gate.items():
        j = job(wf, name)
        steps = j["steps"]
        log_name = "notary-log-${{ matrix.platform }}"
        logs = [s for s in steps if s.get("with", {}).get("name") == log_name]
        mac = [s for s in steps if "release/signing/judge_macos.sh" in s.get("run", "")]
        win = [s for s in steps if "release/signing/verify_windows.ps1" in s.get("run", "")]
        assert len(logs) == len(mac) == len(win) == 1, name
        for s in (*logs, *mac):
            assert s["if"] == f"runner.os == 'macOS' && {condition}", name
        # No signature is judged where the owner's setting had none made.
        assert win[0]["if"] == (
            f"runner.os == 'Windows' && {condition} && "
            "needs.plan-lane.outputs.sign_windows == 'true'"
        ), name
        assert win[0]["shell"] == "pwsh"
        assert steps.index(logs[0]) < steps.index(mac[0])
        assert "incoming/notary/notary-log-${TARGET_PLATFORM}.json" in mac[0]["run"]
        # Each is judged against the team and the signer the project states.
        assert mac[0]["env"]["WASIVERSE_APPLE_TEAM_ID"] == TEAM, name
        assert '"$WASIVERSE_APPLE_TEAM_ID"' in mac[0]["run"], name
        assert win[0]["env"]["WASIVERSE_WINDOWS_SIGNER"] == SIGNER, name
        assert '-Signer "$env:WASIVERSE_WINDOWS_SIGNER"' in win[0]["run"], name
    script = (REPO_ROOT / "release" / "signing" / "judge_macos.sh").read_text(encoding="utf-8")
    assert in_order(
        script,
        'codesign --verify --strict --verbose=2 "$cmd"',
        'codesign -dvvv "$cmd"',
        'check_signature.py" codesign',
        'check_signature.py" notarized --log',
        'spctl --assess --type execute -vv "$cmd" 2>&1 || true',
    )
    # spctl's answer is printed, never judged; everything before it is.
    assert script.rstrip().splitlines()[-1].startswith("echo ")
    ps1 = (REPO_ROOT / "release" / "signing" / "verify_windows.ps1").read_text(encoding="utf-8")
    assert "Get-AuthenticodeSignature" in ps1 and "-ne 'Valid'" in ps1
    assert "GetNameInfo('SimpleName', $false)" in ps1 and "-cne $Signer" in ps1


def test_a_dispatch_publishes_nothing_and_says_its_commands_are_unsigned(
    wf: dict[str, Any],
) -> None:
    assert "experimental" not in WORKFLOW.read_text(encoding="utf-8").lower()
    assert set(wf[True]["workflow_dispatch"]["inputs"]) == {"lane", "guest"}
    for name in ("publish-github-release", *PUBLISH_JOBS, "post-publish-assets"):
        assert "startsWith(github.ref, 'refs/tags/')" in job(wf, name)["if"], name
    attest = job(wf, "stage2-attest-and-verify")
    for s in attest["steps"]:
        if "actions/attest@" in str(s.get("uses", "")) or "gh attestation verify" in str(s):
            assert s["if"] == "startsWith(github.ref, 'refs/tags/')"
    # The secrets check prints the unsigned line for any ref that is not a tag.
    i = step_index(attest, "release/signing/check_secrets.py")
    assert i >= 0
    step = attest["steps"][i]
    assert step["if"].startswith("needs.plan-lane.outputs.is_tag != 'true'")
    assert '--ref "$GITHUB_REF" --summary "$GITHUB_STEP_SUMMARY"' in step["run"]


def test_every_test_job_holds_the_attest_job(wf: dict[str, Any]) -> None:
    attest = set(needs(wf, "stage2-attest-and-verify"))
    tests = {name for name in wf["jobs"] if name.startswith("test-")}
    assert tests == {name for name in TEST_JOBS if name.startswith("test-")}
    assert set(TEST_JOBS) | {"build-runners", "pack"} <= attest
    for name in TEST_JOBS:
        if name != "test-built-guests":
            assert "pack" in needs(wf, name), name
    assert "stage1-manifest-and-attest" in needs(wf, "test-built-guests")


def test_the_sums_files_and_the_scripts_between_them_come_before_the_attestations(
    wf: dict[str, Any],
) -> None:
    attest = job(wf, "stage2-attest-and-verify")
    sums = attest["steps"][step_index(attest, "ARCHIVE_SHA256SUMS")]["run"]
    assert in_order(
        sums,
        '"$assets/ARCHIVE_SHA256SUMS"',
        "release/render_install_scripts.py",
        "release/package_manifests.py",
        "> SHA256SUMS",
    )
    assert 'release/archives.py names "$VERSION"' in sums
    assert (
        step_index(attest, "ARCHIVE_SHA256SUMS")
        < step_index(attest, "actions/attest@")
        < step_index(attest, "gh attestation verify")
        < step_index(attest, "actions/upload-artifact@")
    )


def test_one_draft_release_published_once_whole(wf: dict[str, Any]) -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    for banned in ("--clobber", "--generate-notes", "gh release create", "gh release upload"):
        assert banned not in text, banned
    users = [n for n in wf["jobs"] if "release/github_release.py" in scripts(job(wf, n))]
    assert users == ["publish-github-release"]
    release = job(wf, "publish-github-release")
    assert release["environment"] == "release"
    assert "stage2-attest-and-verify" in needs(wf, "publish-github-release")
    assert in_order(
        scripts(release),
        "--notes build/release-notes.md",
        "release/github_release.py check",
        "release/github_release.py publish",
    )
    environments = {n: j.get("environment") for n, j in wf["jobs"].items() if j.get("environment")}
    assert environments == {
        "sign-macos": "signing",
        "sign-windows": "signing",
        "publish-github-release": "release",
        "publish-pypi": "pypi",
        "publish-npm": "npm",
        "publish-crates": "crates",
    }


def test_the_registries_come_after_the_release_and_each_reads_back(wf: dict[str, Any]) -> None:
    for name in PUBLISH_JOBS:
        assert "publish-github-release" in needs(wf, name), name
    npm = scripts(job(wf, "publish-npm"))
    assert in_order(npm, "release/npm_release.py publish", "release/npm_release.py readback")
    crates = scripts(job(wf, "publish-crates"))
    assert in_order(
        crates, "release/crates_release.py publish", "release/crates_release.py readback"
    )
    assert "release/pypi_readback.py wasiverse publish" in scripts(job(wf, "publish-pypi"))
    verify = scripts(job(wf, "verify-pypi"))
    assert in_order(verify, "release/pypi_readback.py wasiverse readback", "pypi_attestations")
    confirm = job(wf, "post-publish-assets")
    assert "sha256sum -c SHA256SUMS" in scripts(confirm)
    assert "gh release download" in scripts(confirm)


def test_every_publish_job_runs_on_every_lane_that_reaches_it(wf: dict[str, Any]) -> None:
    # A job whose `if:` holds no status function is skipped when any job before it, however far
    # back, was skipped; a runner lane skips the guest jobs, so each publish job says `always()`
    # and names the results it needs.
    after = {
        "publish-pypi": "publish-github-release",
        "verify-pypi": "publish-pypi",
        "publish-npm": "publish-github-release",
        "publish-crates": "publish-github-release",
    }
    for name, before in after.items():
        cond = job(wf, name)["if"]
        assert cond.startswith("always() && "), name
        assert f"needs.{before}.result == 'success'" in cond, name
        assert "!contains(needs.*.result, 'failure')" in cond, name
        assert "!contains(needs.*.result, 'cancelled')" in cond, name


def test_the_sums_on_macos_and_windows_need_no_gnu_only_flag(wf: dict[str, Any]) -> None:
    # macOS has `shasum`, and maybe not `sha256sum`; a step that sums falls back to it. `xargs`
    # would run the program, not the fallback, so the files are summed in a loop.
    fallback = 'command -v sha256sum >/dev/null || sha256sum() { shasum -a 256 "$@"; }'
    for name in ("build-runners", "pack", "test-hosted", "post-publish-confirm"):
        j = job(wf, name)
        assert any("macos" in str(r.get("runner", "")) for r in rows(j)), name
        for s in j["steps"]:
            run = str(s.get("run", ""))
            assert "xargs" not in run, (name, s.get("name"))
            if "sha256sum" in run:
                assert fallback in run, (name, s.get("name"))


def test_the_npm_set_is_checked_before_the_root_is_packed(wf: dict[str, Any]) -> None:
    # The set is read from the tree's package files; a root that names a package no row builds
    # stops before anything is packed, and the packed root must be the file the set names.
    pack = scripts(job(wf, "pack"))
    assert in_order(
        pack,
        "py release/npm_release.py set --root crates/wasiverse-node",
        "npm pack ./crates/wasiverse-node",
        '[ -f "dist/npm-root/${root_file}" ]',
    )


def test_each_crate_is_copied_by_its_exact_name(wf: dict[str, Any]) -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert not re.search(r"\*\.crate\b", text)
    assert "release/crates_release.py names > dist/crates/CRATE_NAMES" in scripts(
        job(wf, "build-runners")
    )


def test_images_are_pinned_by_digest(wf: dict[str, Any]) -> None:
    pins = _release_module("release_pins")
    text = pins.PINS.read_text(encoding="utf-8")
    for name, j in wf["jobs"].items():
        assert "container" not in j and "services" not in j, name
    containers = job(wf, "test-containers")
    images = {r["image"] for r in rows(containers)}
    assert images == {"almalinux-8.10-20261114"}
    for image in images:
        assert "@sha256:" in pins.image(image, text)
    run = scripts(containers)
    assert 'image="$(python3 -I release/release_pins.py image "$IMAGE")"' in run
    assert re.findall(r"docker run [^\n]*", run) == [
        'docker run --rm -v "$PWD:/w:ro" -w /w "$image" sh -c \\'
    ]
    for r in rows(containers):
        for tool in (r["node"], r["bun"], r["python"]):
            pins.pin(tool, text)


def test_the_tests_run_where_each_row_runs(wf: dict[str, Any]) -> None:
    hosted = job(wf, "test-hosted")
    assert {r["runner"] for r in rows(hosted)} == {
        "ubuntu-24.04",
        "ubuntu-24.04-arm",
        "macos-15-intel",
        "macos-15",
        "windows-2025",
        "windows-11-arm",
    }
    assert "bun x --bun wasiverse --version" in scripts(hosted)
    assert "bunx" not in scripts(hosted)
    windows = [s for s in hosted["steps"] if s.get("if") == "runner.os == 'Windows'"]
    assert any("release/check_broken_pipe.py" in s["run"] for s in windows)
    ps1 = [s for s in windows if "tests/test_install_ps1.py" in s["run"]]
    assert len(ps1) == 1
    assert ps1[0]["env"] == {"WASIVERSE_TEST_USER_PATH": "1", "WASIVERSE_REQUIRE_POWERSHELL": "1"}
    built = job(wf, "test-built-guests")
    # Three release builds, the whole suite, and the program and session cases.
    assert int(built["timeout-minutes"]) >= 180
    guests = scripts(built)
    assert in_order(
        guests,
        "release/catalog_without_precompiled.py incoming/stage1-manifest/artifacts.toml"
        " build/guest-pins.toml",
        "cp build/guest-pins.toml manifests/artifacts.toml",
        "cp build/guest-pins.toml crates/wasiverse-catalog/artifacts.toml",
        # the wheel carries the command it publishes with
        "cargo build --release --locked -p wasiverse",
        "release/pack_wheel.py build/wheels/wasiverse-*.whl target/release/wasiverse",
        "uv pip install --force-reinstall --no-deps build/wheels/wasiverse-*.whl",
        # every test of wasiverse's runs on the guests and the Python set just built
        "WASIVERSE_REQUIRE_BUILT_GUESTS=1 WASIVERSE_REQUIRE_TREE_PYTHON_SET=1",
        "uv run --no-sync pytest tests/ -q",
        "WASIVERSE_REQUIRE_BUILT_GUESTS=1 WASIVERSE_REQUIRE_PROGRAM_CASES=1",
        "uv run --no-sync python conformance/run_conformance.py",
        # every program was just built, so no session case may skip
        "WASIVERSE_REQUIRE_PROGRAM_CASES=1 WASIVERSE_REQUIRE_BUILT_GUESTS=1",
        "uv run --no-sync python conformance/sessions.py",
    )
    # The release's own catalog names precompiled modules these checks do not hold.
    assert "cp incoming/stage1-manifest/artifacts.toml" not in guests
    # Every file the catalog pins for Python is staged, the notices among them.
    assert "python-stdlib.zip|python-notices.zip) cp" in guests


def _switches(text: str) -> dict[str, str]:
    """Each `NAME=value` or `NAME: "value"` a step or job sets, for the names wasiverse reads."""
    found = re.findall(r'\b(WASIVERSE_[A-Z_]+)(?:=|: ")([01])\b', text)
    return dict(found)


def test_each_whole_suite_gate_is_strict_and_says_what_it_lacks(wf: dict[str, Any]) -> None:
    """The release's whole-suite run and CI's fail on a skip that is not a host's, and each sets
    every switch a skip for something absent names: 1 where it builds or installs that thing,
    0 where it does not."""
    import yaml  # present, as the fixture `wf` ensures

    from tests._fixtures import SWITCHES
    from tests._skips import STRICT

    guests = job(wf, "test-built-guests")
    run = scripts(guests)
    command = run[run.index(f"{STRICT}=1") : run.index("pytest tests/ -q -n 4")]
    released = _switches(command)
    ci = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    binding = job(ci, "python-binding")
    assert "pytest tests/ -q -n 4" in scripts(binding)
    checked = {name: str(value) for name, value in binding["env"].items()}
    for gate, set_ in (("release", released), ("ci", checked)):
        assert set_.get(STRICT) == "1", gate
        assert sorted(n for n in SWITCHES if set_.get(n) not in ("0", "1")) == [], gate
    # The release built every guest, the Python set, the addon, and Bun, and has Node and npm.
    for name in SWITCHES[:3]:
        assert released[name] == "1", name
    # CI's binding job builds the Python set alone.
    assert checked[SWITCHES[0]] == "1"
    assert [n for n in SWITCHES[1:] if checked[n] != "0"] == []


def test_the_guests_job_packs_pythons_notices_with_its_other_files(wf: dict[str, Any]) -> None:
    """The Python set's notices leave the guests job as python-notices.zip, beside the other files
    the catalog pins for Python. The zip it is about to publish is held to the build's own rule,
    the one the tests hold the set to, and to no weaker check beside it."""
    built = scripts(job(wf, "build-guests-linux"))
    assert in_order(
        built,
        "cp build/artifacts/SHA256SUMS build/release-guests/python-SHA256SUMS",
        "python3 -I release/pack_python_notices.py build/artifacts/LICENSES"
        " build/release-guests/python-notices.zip",
        "python3 -I scripts/buildcheck/notices.py python"
        " build/release-guests/python-notices.zip build/artifacts/MANIFEST",
    )
    # The one packer, which CI's set job runs too: no second copy of it in the job's text.
    assert "zipfile" not in built
    assert "-source.whl" not in built


def test_the_downloaded_python_set_runs_wasiverses_own_tests(wf: dict[str, Any]) -> None:
    """The Python set the download gate fetched from the release's own files runs real tests of
    running Python, staged where the tests read it, and a skip for want of it fails."""
    gate = scripts(job(wf, "verify-w3-live-download-and-upstream"))
    assert in_order(
        gate,
        "python3 -I release/run_release_programs.py",
        "--python .venv/bin/python",
        'PY_SET_DIR="${WORK}/python-package/store/${RELEASE_TAG}/python"',
        'cp "${PY_SET_DIR}/${f}" build/artifacts/',
        "WASIVERSE_REQUIRE_TREE_PYTHON_SET=1 uv run --no-sync pytest -q",
    )
    # The folder each way downloads into is the one the check names.
    assert _release_module("run_release_programs").PythonPackage.folder == "python-package"
    # Each file of the set by name: a glob would stop at a folder, and pass over a missing file.
    names = gate[gate.index("for f in ") : gate.index('cp "${PY_SET_DIR}/${f}"')]
    files = names.removeprefix("for f in ").split(";", 1)[0].split()
    assert sorted(files) == sorted(
        ["MANIFEST", "SHA256SUMS", "python-snapshot.wasm", "python.wasm"]
        + ["python-stdlib.zip", "python-notices.zip"]
    )
    assert '"$PY_SET_DIR"/*' not in gate
    # The command and its continued lines, up to the first line that does not end in `\`.
    run: list[str] = []
    for line in gate[gate.index("WASIVERSE_REQUIRE_TREE_PYTHON_SET=1 uv run") :].splitlines():
        run.append(line)
        if not line.endswith("\\"):
            break
    named = re.findall(r"tests/(test_\w+\.py)", "\n".join(run))
    assert len(named) >= 5, named
    # A program that tries to exhaust its host is held, on the downloaded set too.
    assert "test_a_program_cannot_exhaust_its_host.py" in named
    assert [n for n in named if not (REPO_ROOT / "tests" / n).is_file()] == []


def test_the_built_guests_catalog_keeps_every_pin_and_names_no_precompiled_module() -> None:
    cut = _release_module("catalog_without_precompiled").without_precompiled
    row = '[[programs.files]]\nrole = "{role}"\nlocal_path = "jq/{name}"\nasset_name = "{name}"\n'
    row += 'sha256 = "{sha}"\nsize_bytes = 7\n'
    head = 'schema_version = 1\nrelease_tag = "t"\n\n[[programs]]\nname = "jq"\ntools = false\n'
    guest = row.format(role="plain", name="jq.wasm.zst", sha="a" * 64)
    notices = row.format(role="notices", name="jq-notices.zip", sha="b" * 64)
    compiled = row.format(role="cwasm", name="jq-linux-x86_64-portable.cwasm.zst", sha="c" * 64)
    compiled += 'platform = "linux-x86_64"\n'
    patch = '[[programs.patches]]\npath = "p.patch"\nsha256 = "' + "d" * 64 + '"\n'
    full = "\n".join([head, guest, compiled, notices, compiled.replace("x86_64", "aarch64"), patch])
    assert cut(full) == "\n".join([head, guest, notices, patch])
    assert cut(cut(full)) == cut(full)
    # A catalog laid out another way is refused, not passed through with its rows in place.
    with pytest.raises(ValueError, match="not laid out"):
        cut(full.replace(compiled, "# a note\n" + compiled, 1))
    with pytest.raises(ValueError, match="pins no file"):
        cut("\n".join([head, compiled]))


def test_the_container_check_loads_the_wheels_library() -> None:
    check = (REPO_ROOT / "release" / "container_check.sh").read_text(encoding="utf-8")
    assert "import wasiverse; wasiverse.stats(); print(" in check
    assert "the wheel's library did not load" in check


def test_the_hosted_rows_load_the_wheels_library(wf: dict[str, Any]) -> None:
    hosted = scripts(job(wf, "test-hosted"))
    assert "import wasiverse; wasiverse.stats(); print(" in hosted
    assert "'import wasiverse; print(" not in hosted


STAGE1_RAN = "${{ needs.stage1-manifest-and-attest.result == 'success' && 'true' || 'false' }}"


def _stage1_download(j: dict[str, Any], path: str) -> None:
    """The job downloads Stage 1's verified files, when Stage 1 ran, to `path`."""
    found = [s for s in j["steps"] if s.get("with", {}).get("name") == "verified-stage1-assets"]
    assert len(found) == 1
    assert found[0]["if"] == "needs.stage1-manifest-and-attest.result == 'success'"
    assert found[0]["with"]["path"] == path
    assert found[0]["with"]["digest-mismatch"] == "error"


def test_each_hosted_row_runs_python_and_awk_with_each_way_it_installs(wf: dict[str, Any]) -> None:
    """Every platform's row downloads python and awk and runs each, precompiled, with the
    command from its archive, the wheel, and the npm package under Node: from the release's own
    files when Stage 1 ran, else from the release the catalog names."""
    hosted = job(wf, "test-hosted")
    assert "stage1-manifest-and-attest" in needs(wf, "test-hosted")
    assert hosted["if"] == "always() && needs.pack.result == 'success'"
    _stage1_download(hosted, "incoming/stage1")
    i = step_index(hosted, "release/run_release_programs.py")
    # The packed npm package is installed, and seen to refuse a test catalog, before the runs.
    assert i > step_index(hosted, 'Symbol.for("wasiverse.testCatalog")') > 0
    step = hosted["steps"][i]
    assert step["env"]["STAGE1_RAN"] == STAGE1_RAN
    assert in_order(
        step["run"],
        'archive="incoming/packed/$(printf \'%s\' "$row" | cut -f2)"',
        '*.zip) py -m zipfile -e "$archive" build/archive ;;',
        '*) tar -xzf "$archive" -C build/archive ;;',
        'command="build/archive/wasiverse${exe}"',
        'chmod 755 "$command"',
        "files=(--from incoming/stage1)",
        "files=(--catalog-release)",
        "work=\"$(py -c 'import tempfile; print(tempfile.mkdtemp())' | tr -d '\\r')\"",
        'py release/run_release_programs.py --work "$work" "${files[@]}"',
        '--command "$command" --python "$python" --node-project build/npm-check',
    )
    # Each way's compile cache is under the work folder. Windows accepts a cache only where no
    # other user may write, which holds in the user's own temporary folder and may not in the
    # workspace, so no row keeps the work folder in the workspace.
    assert "--work build/" not in step["run"]
    # The import checks stay, before the runs.
    assert step_index(hosted, "import wasiverse; wasiverse.stats(); print(") < i


def test_a_runner_lane_is_refused_at_once_while_a_catalog_lacks_a_precompiled_module(
    wf: dict[str, Any], tmp_path: Path
) -> None:
    """A runner lane builds no programs, so its rows run what the committed catalogs pin. While
    one lacks a precompiled module, every row would fail an hour in. The plan refuses the lane
    first, with the same offline check that later refuses the publish."""
    step = next(s for s in job(wf, "plan-lane")["steps"] if s.get("id") == "plan")
    assert in_order(
        step["run"],
        "python3 -I release/committed_pins.py precompiled",
        "--manifest manifests/artifacts.toml --manifest crates/wasiverse-catalog/artifacts.toml",
        "a runner lane needs a precompiled module for every platform in the committed catalogs",
        'echo "lane=$LANE"',
    )
    # The plan run as the runner runs it, on catalogs that pin a module for no platform, and on
    # the same with one that pins a module for each: only the first is refused, and only for a
    # runner lane.
    committed_pins = _release_module("committed_pins")
    catalogs = [REPO_ROOT / "manifests" / "artifacts.toml"]
    catalogs.append(REPO_ROOT / "crates" / "wasiverse-catalog" / "artifacts.toml")
    lacking = [
        fault
        for path in catalogs
        for fault in committed_pins.missing_precompiled(tomllib.loads(path.read_text("utf-8")))
    ]
    for lane in ("sec-runner", "full"):
        output = tmp_path / f"output-{lane}"
        env = {"EVENT_REF": "refs/heads/dev", "INPUT_LANE": lane, "INPUT_GUEST": ""}
        env |= {"PUBLISH_ENABLED": "", "WINDOWS_SERVICE": "none", "GITHUB_OUTPUT": str(output)}
        done = run_bash(step["run"], REPO_ROOT, env)
        refused = lane == "sec-runner" and bool(lacking)
        assert (done.returncode != 0) is refused, (lane, done.stderr)
        if refused:
            assert "a runner lane needs a precompiled module" in done.stderr
            assert not output.exists() or "lane=" not in output.read_text(encoding="utf-8")
        else:
            assert f"lane={'class_a_runner' if lane == 'sec-runner' else 'full'}" in (
                output.read_text(encoding="utf-8").splitlines()
            )


def test_each_container_row_runs_python_and_awk_with_each_way_it_installs(
    wf: dict[str, Any],
) -> None:
    containers = job(wf, "test-containers")
    assert "stage1-manifest-and-attest" in needs(wf, "test-containers")
    _stage1_download(containers, "build/check/stage1")
    step = containers["steps"][step_index(containers, "release/container_check.sh")]
    assert step["env"]["STAGE1_RAN"] == STAGE1_RAN
    assert in_order(
        step["run"],
        'release="catalog"',
        '[ "$STAGE1_RAN" != "true" ] || release="build/check/stage1"',
        "build/check/packed ${TARGET_PLATFORM} build/check/tools ${release}",
    )
    check = (REPO_ROOT / "release" / "container_check.sh").read_text(encoding="utf-8")
    assert in_order(
        check,
        "import wasiverse; wasiverse.stats(); print(",
        "catalog) set -- --catalog-release ;;",
        '"$tools/python/bin/python3" -I "$here/run_release_programs.py"',
        '--work "$work/programs" "$@"',
        '--command "$work/archive/wasiverse" --python "$work/venv/bin/python"',
        '--node-project "$work/project" --node "$tools/node/bin/node"',
    )


def test_one_judge_holds_every_count_of_a_run(wf: dict[str, Any]) -> None:
    """compiled 0, loaded 1 is judged by release/signing/judge_run.py alone: no step reads the
    counters itself, and the download gate and the confirmation call the scripts."""
    for name, j in wf["jobs"].items():
        text = scripts(j)
        for word in ("loaded_from_cache", '["compiled"]', "loadedFromCache"):
            assert word not in text, (name, word)
    gate = scripts(job(wf, "verify-w3-live-download-and-upstream"))
    assert in_order(
        gate,
        "mirror=()",
        'mirror=(--mirror "http://127.0.0.1:18941")',
        'python3 -I release/run_release_programs.py --work "$WORK" --catalog-release',
        '${mirror[@]+"${mirror[@]}"} --command "$cmd" --python .venv/bin/python',
    )
    assert "WASIVERSE_BASE_URL=" not in gate
    for script in ("run_release_programs.py", "container_check.sh"):
        text = (REPO_ROOT / "release" / script).read_text(encoding="utf-8")
        assert '["compiled"]' not in text and "== 1" not in text, script
    rp = (REPO_ROOT / "release" / "run_release_programs.py").read_text(encoding="utf-8")
    assert 'HERE / "signing" / "judge_run.py"' in rp
    assert "judge.judge(text, 0, 1, prints=prints)" in rp


def test_the_download_gate_expands_an_empty_list_on_old_and_new_bash(wf: dict[str, Any]) -> None:
    """A lane without Stage 1 gives the gate no mirror, so its list of arguments is empty. Under
    `set -u`, bash before 4.4 refuses an empty list written plainly; the gate's way of writing it
    gives nothing there, and every item when there are some, on each bash this host has."""
    gate = scripts(job(wf, "verify-w3-live-download-and-upstream"))
    found = re.findall(r'(\$\{(\w+)\[@\]\+"\$\{\2\[@\]\}"\}|"\$\{(\w+)\[@\]\}")', gate)
    assert len(found) == 1, found
    expansion, guarded, plain = found[0]
    name = guarded or plain
    shells = {path for path in ("/bin/bash", shutil.which("bash")) if path and Path(path).is_file()}
    if not shells:
        pytest.skip("bash is not on PATH")
    for bash in sorted(shells):
        for items, want in (("", "0;"), ('A="x y" B=2', "2;A=x y;B=2;")):
            script = f"set -euo pipefail\n{name}=({items})\nset -- {expansion}\n"
            script += 'printf \'%s;\' "$#" "$@"\n'
            done = subprocess.run([bash, "-c", script], capture_output=True, text=True)
            assert (done.returncode, done.stdout) == (0, want), (bash, items, done.stderr)


def test_the_sums_step_stages_a_windows_rows_files_and_the_winget_folders(
    wf: dict[str, Any], tmp_path: Path
) -> None:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not on PATH")
    script = scripts(job(wf, "stage2-attest-and-verify"))
    start = script.index("assets=release-assets")
    functions = script[start : script.index("if [ -f incoming/stage1/STAGE1_SHA256SUMS ]")]
    assert "stage_listed() {" in functions and "stage_file() {" in functions
    row = tmp_path / "row"
    row.mkdir()
    (row / "a.exe").write_bytes(b"a")
    (row / "b.zip").write_bytes(b"b")
    digest = {n: hashlib.sha256((row / n).read_bytes()).hexdigest() for n in ("a.exe", "b.zip")}
    # One name as a Windows row writes it, after a star, and one as Linux writes it.
    (row / "SUMS").write_text(f"{digest['a.exe']} *a.exe\n{digest['b.zip']}  b.zip\n")
    manifests = tmp_path / "build" / "package-manifests"
    (manifests / "winget").mkdir(parents=True)
    (manifests / "wasiverse.rb").write_text("formula\n")
    (manifests / "winget" / "One.yaml").write_text("one\n")
    stage = script[script.index("# The winget manifest's three files") :]
    stage = stage[: stage.index("done < <(find build/package-manifests") + len("done")]
    stage += " < <(find build/package-manifests -type f | LC_ALL=C sort)"
    shim = 'command -v sha256sum >/dev/null || sha256sum() { shasum -a 256 "$@"; }\n'
    body = f"set -euo pipefail\n{shim}{functions}\nstage_listed row SUMS\n{stage}\n"
    done = subprocess.run([bash, "-c", body], cwd=tmp_path, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    staged = sorted(p.name for p in (tmp_path / "release-assets").iterdir())
    assert staged == ["One.yaml", "a.exe", "b.zip", "wasiverse.rb"]


def test_stage_1_runs_the_session_checks_on_the_programs_it_built(wf: dict[str, Any]) -> None:
    built = scripts(job(wf, "build-guests-linux"))
    # The branch that builds every guest, after the one that builds a single guest.
    every_guest = built.split("guests/verify_all.py --require-upstream\n", 1)[1]
    every_guest = every_guest.split("while IFS= read -r art", 1)[0]
    assert in_order(
        built,
        "uv pip install --force-reinstall --no-deps build/wheels/wasiverse-*.whl",
        "guests/verify_all.py --require-upstream\n",
    )
    assert in_order(
        every_guest,
        "WASIVERSE_REQUIRE_BUILT_GUESTS=1",
        "tests/test_program_sessions.py",
    )
    assert (
        "WASIVERSE_REQUIRE_BUILT_GUESTS=1 cargo test --locked -p wasiverse --test real_programs"
        in (every_guest)
    )


def test_a_lane_without_stage_1_refuses_pins_its_named_releases_did_not_publish(
    wf: dict[str, Any],
) -> None:
    runners = job(wf, "build-runners")
    i = step_index(runners, "release/committed_pins.py check")
    assert i >= 0
    step = runners["steps"][i]
    assert "needs.stage1-manifest-and-attest.result != 'success'" in step["if"]
    assert step_index(runners, "Build the command") > i
    script = step["run"]
    assert in_order(
        script,
        'gh release download "$tag"',
        "gh attestation verify",
        '--source-ref "refs/tags/${tag}"',
        "done < <(py release/committed_pins.py tags",
        "release/committed_pins.py check",
    )
    for flag in ("--signer-workflow", "--deny-self-hosted-runners", "--repo"):
        assert flag in script
    for manifest in ("manifests/artifacts.toml", "crates/wasiverse-catalog/artifacts.toml"):
        assert f"--manifest {manifest}" in script
    assert runners["permissions"] == {"contents": "read", "attestations": "read"}


def test_a_guest_lane_builds_signs_and_packs_no_host_file(wf: dict[str, Any]) -> None:
    plan = scripts(job(wf, "plan-lane"))
    lanes = plan.split('case "$LANE" in\n', 1)[1].split("\n          esac", 1)[0]
    with_runners = re.findall(r"(\w+)\)\n(?:[^)]*?)BUILD_RUNNERS=\"true\"", lanes)
    assert with_runners == ["full", "class_a_runner"]
    for name in ("build-runners", "sign-macos", "sign-windows", "pack"):
        assert "needs.plan-lane.outputs.build_runners == 'true'" in job(wf, name)["if"], name
    # A runner lane's tag publishes the workspace's version, so that version must be new.
    assert "a sec-runner tag needs an unpublished version" in plan


def test_the_ci_windows_leg_runs_install_ps1_where_a_skip_fails(wf: dict[str, Any]) -> None:
    import yaml  # present, as the fixture `wf` ensures

    ci = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    core = job(ci, "rust-core")
    assert "windows-2025" in core["strategy"]["matrix"]["os"]
    windows = [s for s in core["steps"] if s.get("if") == "matrix.os == 'windows-2025'"]
    text = scripts({"steps": windows})
    assert "release/check_broken_pipe.py target/debug/wasiverse.exe" in text
    ps1 = [s for s in windows if "tests/test_install_ps1.py" in s.get("run", "")]
    assert len(ps1) == 1
    assert ps1[0]["env"] == {"WASIVERSE_TEST_USER_PATH": "1", "WASIVERSE_REQUIRE_POWERSHELL": "1"}
    # The Windows signature check runs under both PowerShells here too, a skip failing.
    assert (
        "tests/test_release_signing.py::test_verify_windows_judges_status_signer_and_timestamp"
    ) in ps1[0]["run"]
    # The checks need no Python binding, so the leg builds none, and it has room to run them.
    assert "maturin" not in text and "third_party_notices" not in text
    assert int(core["timeout-minutes"]) >= 45
    # The checks' own file turns each skip into a failure under that variable, and puts back
    # the throwaway variable the script sets, should an install stop between set and clear.
    check = (REPO_ROOT / "tests" / "test_install_ps1.py").read_text(encoding="utf-8")
    assert 'REQUIRE_VARIABLE = "WASIVERSE_REQUIRE_POWERSHELL"' in check
    assert "pytest.skip(" not in check and check.count("_fixtures.absent(") == 1
    assert "_fixtures.absent(reason, REQUIRE_VARIABLE)" in check
    assert "skipif" not in check
    assert '("Path", "WASIVERSE_INSTALL_PATH_CHANGED")' in check.split("finally:")[-1]
    # A refused read of the user's Path after a good install says so and still succeeds.
    script = (REPO_ROOT / "release" / "install" / "install.ps1").read_text(encoding="utf-8")
    path_step = script.split("    try {\n        $envKey = Get-Item", 1)
    assert len(path_step) == 2, "the Path step is not wrapped in try"
    assert in_order(
        path_step[1],
        "New-ItemProperty -LiteralPath 'HKCU:\\Environment'",
        "    } catch {\n",
        "its folder on your user Path was not checked",
    )


# The artifact actions keep no file modes, so a command downloaded from another job runs only
# after a chmod. A command is followed through assignments, `for` loops and copies, and into the
# release's shell scripts a step runs with their arguments.
DOWNLOADS = ("packed-", "built-", "signed-")
ASSIGN = re.compile(r"(?:^|[\s;)])(\w+)=(\"[^\"]*\"|\S+)")
FOR = re.compile(r"^\s*for (\w+) in (.*); do")
COPY = re.compile(r'^\s*cp (?:-\w+ )*("[^"]+"|\S+) ("[^"]+"|\S+)\s*$')
RUNS = re.compile(r'"(\$[^"]+)"\s+(?:--version|download|run)\b|check_broken_pipe\.py\s+"(\$[^"]+)"')
SCRIPT = re.compile(r"sh (release/\w+\.sh)((?: [^\s\"]+)*)")


def _with_scripts(text: str) -> str:
    """The text with each release shell script it runs set in after it, its arguments as $1..."""
    lines = []
    for line in text.splitlines():
        lines.append(line)
        m = SCRIPT.search(line)
        if m:
            args = m[2].split()
            lines += [f'{n}="{a}"' for n, a in enumerate(args, 1)]
            lines += (REPO_ROOT / m[1]).read_text(encoding="utf-8").splitlines()
    return "\n".join(lines)


def unchmodded_runs(text: str, paths: list[str]) -> tuple[list[str], int]:
    """The downloaded commands `text` runs with no chmod first, and how many runs it has."""
    tainted: set[str] = set()
    restored: set[str] = set()
    problems, runs = [], 0

    def touches(value: str) -> bool:
        return any(p in value for p in paths) or any(t in value for t in tainted)

    for line in _with_scripts(text).splitlines():
        for m in [*ASSIGN.finditer(line), *FOR.finditer(line)]:
            if touches(m[2]):
                tainted |= {f"${m[1]}", f"${{{m[1]}}}"}
        c = COPY.match(line)
        if c and touches(c[1]):
            tainted.add(c[2].strip('"'))
        if "chmod" in line:
            restored |= {t for t in tainted if t in line}
        for r in RUNS.finditer(line):
            token = r[1] or r[2]
            if token in tainted:
                runs += 1
                if token not in restored:
                    problems.append(token)
    return problems, runs


def test_every_downloaded_command_is_made_executable_before_it_runs(wf: dict[str, Any]) -> None:
    counted = {}
    for name, j in wf["jobs"].items():
        steps = j.get("steps", [])
        paths = [
            str(s["with"]["path"])
            for s in steps
            if str((s.get("with") or {}).get("name", "")).startswith(DOWNLOADS)
        ]
        if not paths:
            continue
        text = "\n".join(
            str(s.get("run", "")) + "\n" + str((s.get("with") or {}).get("script", ""))
            for s in steps
        )
        problems, counted[name] = unchmodded_runs(text, paths)
        assert not problems, f"{name} runs {problems} with no chmod after the download"
    for name in ("pack", "test-hosted", "test-containers", "verify-w3-live-download-and-upstream"):
        assert counted.get(name), f"{name}: no run of a downloaded command was found"


def test_the_chmod_check_sees_a_run_with_no_chmod() -> None:
    text = 'b="incoming/packed/x"\ncp "$b" "$w/x"\n"$w/x" --version\n'
    assert unchmodded_runs(text, ["incoming/packed"]) == (["$w/x"], 1)
    fixed = text.replace('"$w/x" --', 'chmod 755 "$w/x"\n"$w/x" --')
    assert unchmodded_runs(fixed, ["incoming/packed"]) == ([], 1)


def test_the_npm_set_names_this_repository_before_the_attestations(wf: dict[str, Any]) -> None:
    attest = job(wf, "stage2-attest-and-verify")
    i = step_index(attest, "release/npm_release.py repository")
    assert 0 <= i < step_index(attest, "actions/attest@")
    step = attest["steps"][i]
    assert step["env"]["REPOSITORY"] == "${{ github.repository }}"
    # A difference fails a publishing tag and is only said on a dispatch.
    assert "startsWith(github.ref, 'refs/tags/')" in step["env"]["PUBLISHING"]
    assert 'if [ "$PUBLISHING" = "true" ]; then strict=(--strict); fi' in step["run"]


def test_a_runner_lane_renders_no_install_script_or_package_manifest(wf: dict[str, Any]) -> None:
    attest = job(wf, "stage2-attest-and-verify")
    sums = attest["steps"][step_index(attest, "ARCHIVE_SHA256SUMS")]["run"]
    assert in_order(
        sums,
        '"$assets/ARCHIVE_SHA256SUMS"',
        'if [ "$LANE" = "class_a_runner" ]; then',
        "this release carries no install.sh or install.ps1",
        "this release carries no Homebrew, Scoop or winget manifest",
        "cargo binstall finds no archive",
        "  else\n    python3 -I release/render_install_scripts.py",
        "release/package_manifests.py",
        "done < <(find build/package-manifests -type f | LC_ALL=C sort)\n  fi\n",
    )


def test_each_product_is_released_by_the_file_that_names_it(wf: dict[str, Any]) -> None:
    """The release workflow is wasiverse's, and it is the only one that signs. PyPI, npm and every
    attestation know a release by its workflow's file, so a name left behind would stop a
    release half way, or trust another workflow."""
    import yaml  # present, as the fixture `wf` ensures

    folder = WORKFLOW.parent
    mine = "release.yml"
    # Written joined, since this check refuses the name written out.
    retired = "-".join(("wasiverse", mine))
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO_ROOT, check=True, capture_output=True, text=True
    ).stdout.split("\0")
    knowledge = "/".join(("context", ""))
    stale = []
    for name in filter(None, listed):
        path = REPO_ROOT / name
        if name == "CHANGELOG.md" or name.startswith(knowledge) or not path.is_file():
            continue
        if retired.encode() in path.read_bytes():
            stale.append(name)
    assert stale == []
    # Quoted in a step's command, bare in the command the release notes show a user.
    signer = re.compile(r"--signer-workflow \"?[^\"\s]*/\.github/workflows/([\w.-]+\.yml)")
    signers = {}
    for f in sorted(folder.glob("*.yml")):
        text = f.read_text(encoding="utf-8")
        named = signer.findall(text)
        # A signer written any other way would go unread here, so none is.
        assert text.count("--signer-workflow") == len(named), f.name
        signers[f.name] = set(named)
    assert {f: names for f, names in signers.items() if names} == {mine: {mine}}
    # Each workflow is known by its shown name too, so no two share one.
    shown = {
        f.name: yaml.safe_load(f.read_text(encoding="utf-8"))["name"] for f in folder.glob("*.yml")
    }
    assert len(set(shown.values())) == len(shown)
    assert shown[mine] == "release"
    npm, pypi = _release_module("npm_release"), _release_module("pypi_readback")
    assert npm.WORKFLOW_PATH == f".github/workflows/{mine}"
    assert pypi.WASIVERSE_WORKFLOW == mine
    loopback = (REPO_ROOT / "release" / "loopback_registries.py").read_text(encoding="utf-8")
    assert f'path: str = ".github/workflows/{mine}"' in loopback
    assert f'file: str = "{mine}"' in loopback


def test_the_python_build_starts_each_step_as_the_products_own_build_does() -> None:
    """Some step scripts are not executable in the tree, and the product's build never needed them
    to be: it hands each to `sh`. Started by its path alone, such a step stops the release."""
    layered = (REPO_ROOT / "guests" / "python" / "build_layered.sh").read_text(encoding="utf-8")
    assert 'sh "$REPO_ROOT/$backing"' in layered
    assert not re.search(r'^\s*"\$REPO_ROOT/\$backing"\s*$', layered, re.MULTILINE)
    assert re.search(r'^\s*sh "\$script" ', (REPO_ROOT / "scripts" / "build.sh").read_text(), re.M)


def test_a_failed_guest_build_keeps_the_python_layers_it_made(wf: dict[str, Any]) -> None:
    """The Python build is the long part of the guest job, and the steps after it can fail. A
    layer built once is saved whatever the job's end, under a name that says which layers the
    cache holds, so the next run builds only what is missing."""
    steps = job(wf, "build-guests-linux")["steps"]
    by_name = {s.get("name", ""): s for s in steps}
    restore = by_name["Restore Python 28-step layer cache"]
    before = by_name["Name the layers the cache gave"]
    after = by_name["Name the layers this job holds"]
    save = by_name["Save Python 28-step layer cache"]
    order = [s.get("name", "") for s in steps]
    assert in_order(
        "\n".join(order), restore["name"], before["name"], "Verify pinned downloads", after["name"]
    )
    assert order.index(save["name"]) == order.index(after["name"]) + 1
    assert (before["id"], after["id"]) == ("layers-before", "layers")
    base = restore["with"]["key"]
    assert "hashFiles(" in base and "github.run" not in base
    # No cache has the bare name, so the newest one of this build's inputs is taken.
    assert restore["with"]["restore-keys"].splitlines() == [
        f"{base}-",
        "wasiverse-py-layers-${{ matrix.arch }}-",
    ]
    assert save["with"]["key"] == f"{base}-${{{{ steps.layers.outputs.set }}}}"
    for step in (after, save):
        assert "!cancelled()" in step["if"], step["name"]
    # A set the cache already holds is not saved twice: a cache's name is taken once.
    assert "steps.layers.outputs.set != steps.layers-before.outputs.set" in save["if"]
    # A job that failed before the cache was read holds no layers, and must not save that.
    assert "steps.layers-before.outputs.set != ''" in save["if"]
    for step in (before, after):
        assert in_order(
            step["run"],
            "find build/python-layer-cache -type f",
            "LC_ALL=C sort",
            "sha256sum",
            'echo "set=$set" >> "$GITHUB_OUTPUT"',
        )


# A cache's bytes were made by whatever run saved it, on any ref whose caches a tag can read, and
# no step of the tag's own run checks them. So a tag restores no cache that feeds a file it builds,
# signs, attests, or publishes. A cache that feeds nothing shipped is named here with its reason.
CACHES_THAT_FEED_NOTHING_SHIPPED: dict[tuple[str, str], str] = {}
OFF_ON_A_TAG = "needs.plan-lane.outputs.is_tag == 'false'"
# The actions read for a cache of their own and found to keep none. Any other action is refused
# until it is read and named here or given a rule below.
KEEPS_NO_CACHE = ("actions/checkout", "actions/upload-artifact", "actions/attest")
KEEPS_NO_CACHE += ("astral-sh/attest-action",)
# Bytes from another run or from a cache, reached from a script: a cache tool, a wrapper that
# serves the compiler's output from one, or a download of another run's files.
CACHE_IN_A_SCRIPT = re.compile(
    r"\bsccache\b|RUSTC_WRAPPER|SCCACHE_|rust-cache|actions/cache|ACTIONS_CACHE_URL"
    r"|\bgh\s+cache\b|\bgh\s+run\s+download\b|\bgh\s+api\b[^\n]*actions/(?:caches|artifacts)"
)
CACHE_IN_AN_ENV = re.compile(r"^(?:RUSTC_WRAPPER|CARGO_BUILD_RUSTC_WRAPPER|SCCACHE_\w*)$")


def walked_steps(
    root: Path, steps: list[dict[str, Any]], where: str, seen: tuple[str, ...] = ()
) -> list[tuple[str, dict[str, Any], bool]]:
    """Each step, whether it is a local action whose own steps were read, and after such a step
    the steps of its action file, walked the same way."""
    import yaml

    found = []
    for step in steps:
        uses = str(step.get("uses", ""))
        folder = root / uses
        files = [folder / n for n in ("action.yml", "action.yaml") if (folder / n).is_file()]
        if not uses.startswith("./") or not files or uses in seen:
            found.append((where, step, False))
            continue
        runs = (yaml.safe_load(files[0].read_text(encoding="utf-8")) or {}).get("runs", {})
        read = runs.get("using") == "composite"
        found.append((where, step, read))
        if read:
            found += walked_steps(root, runs.get("steps", []), f"{where} > {uses}", (*seen, uses))
    return found


def _off_on_a_tag(condition: str) -> bool:
    """Whether `condition` requires `OFF_ON_A_TAG` as its own top-level `&&` clause, so neither
    `||`, negation, nor a missing `plan-lane` output can let a tagged build run the step."""
    expr = condition.strip()
    if expr.startswith("${{") and expr.endswith("}}"):
        expr = expr[3:-2].strip()
    if not expr or "||" in expr:
        return False
    clauses: list[str] = []
    depth = 0
    in_quote = False
    start = 0
    i = 0
    while i < len(expr):
        ch = expr[i]
        if ch == "'":
            in_quote = not in_quote
        elif not in_quote:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    return False
            elif depth == 0 and expr[i : i + 2] == "&&":
                clauses.append(expr[start:i].strip())
                i += 2
                start = i
                continue
        i += 1
    if depth != 0 or in_quote:
        return False
    clauses.append(expr[start:].strip())
    return OFF_ON_A_TAG in clauses


def cache_faults(wf: dict[str, Any], root: Path = REPO_ROOT) -> tuple[list[str], list[str]]:
    """Every way a step could feed a tag's run bytes another run made, and the restores found."""
    faults: list[str] = []
    restores: list[str] = []

    def envs(where: str, env: Any) -> None:
        for key, value in (env or {}).items():
            if CACHE_IN_AN_ENV.match(str(key)) or "sccache" in str(value):
                faults.append(f"{where}: env {key} serves the build from a cache")

    envs("the workflow", wf.get("env"))
    for name, j in wf["jobs"].items():
        if "uses" in j:
            faults.append(f"{name}: calls another workflow, whose steps are not read here")
        envs(name, j.get("env"))
        for where, step, read in walked_steps(root, list(j.get("steps", [])), name):
            uses = str(step.get("uses", ""))
            given = step.get("with") or {}
            label = f"{where}: {step.get('name', uses or 'a run step')}"
            envs(label, step.get("env"))
            if CACHE_IN_A_SCRIPT.search(str(step.get("run", ""))):
                faults.append(f"{label}: its script reaches a cache or another run's files")
            action = uses.split("@", 1)[0]
            condition = str(step.get("if", ""))
            off_on_a_tag = _off_on_a_tag(condition)
            if not uses:
                continue
            if action in ("actions/cache", "actions/cache/restore"):
                restores.append(label)
                if (name, str(step.get("name", uses))) in CACHES_THAT_FEED_NOTHING_SHIPPED:
                    continue
                if not off_on_a_tag or "plan-lane" not in needs(wf, name):
                    faults.append(f"{label}: restores a cache on a tag")
            elif action == "actions/cache/save":
                # A tag restores none, so a cache a tag saved would be read by no run.
                if not off_on_a_tag:
                    faults.append(f"{label}: saves a cache on a tag")
            elif action == "astral-sh/setup-uv":
                if str(given.get("enable-cache")).lower() != "false":
                    faults.append(f"{label}: uv's own cache is on")
            elif action == "actions/setup-node":
                if str(given.get("package-manager-cache")).lower() != "false":
                    faults.append(f"{label}: Node's own cache is on")
            elif action == "actions/download-artifact":
                # Without these the download reads this run's uploads alone.
                taken = {"run-id", "github-token", "repository"} & set(given)
                if taken:
                    faults.append(f"{label}: downloads from another run ({sorted(taken)})")
            elif uses.startswith("./"):
                if not read:
                    faults.append(f"{label}: a local action whose steps are not read here")
            elif action not in KEEPS_NO_CACHE:
                faults.append(f"{label}: {action} is an action not read for a cache")
    return faults, restores


def test_a_tag_restores_no_cache_that_feeds_a_shipped_file(wf: dict[str, Any]) -> None:
    faults, restores = cache_faults(wf)
    assert faults == []
    assert restores == ["build-guests-linux: Restore Python 28-step layer cache"]


def test_every_cache_step_in_the_release_fails_closed_on_is_tag(wf: dict[str, Any]) -> None:
    """Every step that uses actions/cache checks `is_tag == 'false'` so a missing plan-lane output
    skips the cache rather than restoring or saving one on a tagged build."""
    found = []
    for name, j in wf["jobs"].items():
        for where, step, _ in walked_steps(REPO_ROOT, list(j.get("steps", [])), name):
            action = str(step.get("uses", "")).split("@", 1)[0]
            if action == "actions/cache" or action.startswith("actions/cache/"):
                found.append(f"{where}: {step.get('name', action)}")
                condition = str(step.get("if", ""))
                assert _off_on_a_tag(condition), (
                    f"{where}: {step.get('name', action)}: {condition!r}"
                )
    assert found == [
        "build-guests-linux: Restore Python 28-step layer cache",
        "build-guests-linux: Save Python 28-step layer cache",
    ]


def test_the_cache_check_finds_each_way_around_it(wf: dict[str, Any], tmp_path: Path) -> None:
    pin = "@" + "0" * 40

    def planted(*steps: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
        built = dict(job(wf, "build-guests-linux"))
        built["steps"] = [*built["steps"], *steps]
        if env:
            built["env"] = {**built.get("env", {}), **env}
        return {**wf, "jobs": {**wf["jobs"], "build-guests-linux": built}}

    download = {"uses": f"actions/download-artifact{pin}", "with": {"name": "packed-x"}}
    restore = {"uses": f"actions/cache/restore{pin}", "with": {"key": "k", "path": "p"}}
    save = {"uses": f"actions/cache/save{pin}", "with": {"key": "k", "path": "p"}}
    fail_open = "needs.plan-lane.outputs.is_tag != 'true'"
    negated = f"!({OFF_ON_A_TAG})"
    negated_conj = f"!(true && {OFF_ON_A_TAG} && true)"
    local = tmp_path / ".github" / "actions" / "layers"
    local.mkdir(parents=True)
    composite = {"runs": {"using": "composite", "steps": [restore]}}
    import yaml

    (local / "action.yml").write_text(yaml.safe_dump(composite), encoding="utf-8")
    changes = {
        "sccache's action": planted({"uses": f"mozilla-actions/sccache-action{pin}"}),
        "rust-cache": planted({"uses": f"Swatinem/rust-cache{pin}"}),
        "another setup action": planted({"uses": f"actions/setup-python{pin}"}),
        "a wrapper in the job's env": planted({"run": "true"}, env={"RUSTC_WRAPPER": "sccache"}),
        "sccache's settings": planted({"run": "true", "env": {"SCCACHE_GHA_ENABLED": "true"}}),
        "sccache in a script": planted({"run": "sccache --start-server"}),
        "gh cache": planted({"run": "gh cache list"}),
        "gh run download": planted({"run": "gh run download 1 -n layers"}),
        "the cache action's service": planted({"run": "npx actions/cache restore"}),
        "another run's files": planted({**download, "with": {"name": "x", "run-id": "123"}}),
        "a token for another run": planted(
            {**download, "with": {"name": "x", "github-token": "${{ github.token }}"}}
        ),
        "a local action that restores": planted({"uses": "./.github/actions/layers"}),
        "a local action not found": planted({"uses": "./.github/actions/absent"}),
        "a restore on a tag": planted(restore),
        "a restore that fails open on missing is_tag": planted({**restore, "if": fail_open}),
        "a save that fails open on missing is_tag": planted({**save, "if": fail_open}),
        "a negated is_tag check": planted({**restore, "if": negated}),
        "a negated conjunction": planted({**save, "if": negated_conj}),
        "another workflow": {
            **wf,
            "jobs": {**wf["jobs"], "x": {"uses": "./.github/workflows/x.yml"}},
        },
    }
    for change, changed in changes.items():
        faults, _ = cache_faults(changed, tmp_path)
        assert faults, change
    # A local action whose steps keep no cache is read and passes.
    composite["runs"]["steps"] = [{"run": "true", "shell": "bash"}]
    (local / "action.yml").write_text(yaml.safe_dump(composite), encoding="utf-8")
    faults, _ = cache_faults(planted({"uses": "./.github/actions/layers"}), tmp_path)
    assert faults == []


def test_the_release_reads_no_cache_the_other_workflows_write(wf: dict[str, Any]) -> None:
    """CI and the set's cache save the Python set and cargo's files under names of their own. A
    release job restores only the Python layers' name, so it never reads what they wrote."""
    step = next(
        s
        for s in job(wf, "build-guests-linux")["steps"]
        if s.get("name") == "Restore Python 28-step layer cache"
    )
    names = [step["with"]["key"], *step["with"]["restore-keys"].splitlines()]
    assert all(n.startswith("wasiverse-py-layers-") for n in names)
    for other in (CI_WORKFLOW, WORKFLOW.with_name("set-cache.yml")):
        assert "wasiverse-py-layers-" not in other.read_text(encoding="utf-8"), other.name


def test_the_release_takes_one_packed_upload_for_each_platform_and_no_other(
    wf: dict[str, Any], tmp_path: Path
) -> None:
    """The download takes every upload whose name matches `packed-*`, and each is checked only
    against the sums inside it. So the folders must be exactly one for each platform."""
    attest = job(wf, "stage2-attest-and-verify")
    step = attest["steps"][step_index(attest, "for dir in incoming/packed/*/; do")]
    start = step["run"].index('want="$(python3 -I release/platforms.py list')
    end = step["run"].index("for dir in incoming/packed/*/; do")
    check = "set -euo pipefail\n" + step["run"][start:end]
    names = _release_module("platforms").NAMES
    cases = {
        "each once": ([f"packed-{n}" for n in names], True),
        "one more": ([f"packed-{n}" for n in names] + ["packed-other"], False),
        "one missing": ([f"packed-{n}" for n in names[1:]], False),
        "none": ([], False),
    }
    for i, (what, (folders, passes)) in enumerate(cases.items()):
        cwd = tmp_path / str(i)
        (cwd / "release").mkdir(parents=True)
        shutil.copyfile(REPO_ROOT / "release" / "platforms.py", cwd / "release" / "platforms.py")
        (cwd / "incoming" / "packed").mkdir(parents=True)
        for folder in folders:
            (cwd / "incoming" / "packed" / folder).mkdir()
        done = run_bash(check, cwd, {})
        assert (done.returncode == 0) is passes, (what, done.stderr)
        if not passes:
            assert "not one for each platform" in done.stderr, what


def test_every_job_installs_the_dev_tools_from_the_lock_as_it_stands(
    wf: dict[str, Any],
) -> None:
    """`uv sync` without `--locked` would write a new lock when the tree's is stale, and the job
    would run tools no one reviewed. With it, a stale lock fails the job. A runner lane skips the
    guest jobs, so each job that syncs holds the lock itself."""
    found = 0
    for name, j in wf["jobs"].items():
        for line in re.findall(r"\buv\s+sync\b[^\n]*", scripts(j)):
            found += 1
            assert "--locked" in line.split(), (name, line)
    assert found >= 5


def _npm_setup(j: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The job's Node step and the guard step right after it."""
    steps = j["steps"]
    node = [s for s in steps if str(s.get("uses", "")).startswith("actions/setup-node@")]
    assert len(node) == 1
    return node[0], steps[steps.index(node[0]) + 1]


def test_npm_takes_the_release_with_no_stored_token(wf: dict[str, Any]) -> None:
    """Each package trusts this repository's release workflow in the npm environment, and npm
    proves the run by its identity token. A stored token would be a second way in."""
    text = WORKFLOW.read_text(encoding="utf-8")
    for word in ("NPM_TOKEN", "NODE_AUTH_TOKEN", "_authToken"):
        assert word not in text, word
    npm = job(wf, "publish-npm")
    assert "secrets." not in str(npm)
    assert npm["environment"] == "npm"
    assert npm["permissions"] == {"contents": "read", "id-token": "write"}
    steps = npm["steps"]
    node, guard = _npm_setup(npm)
    # The action by its commit and Node by its exact version: its npm is the one that publishes.
    assert re.fullmatch(r"actions/setup-node@[0-9a-f]{40}", node["uses"])
    assert re.fullmatch(r"\d+\.\d+\.\d+", node["with"]["node-version"])
    assert node["with"]["package-manager-cache"] is False
    # A registry address given here would write a settings file that names a token.
    assert "registry-url" not in node["with"]
    # One script judges the Node and the npm: the pinned Node is the one the setup step
    # installs, and npm below 11.5.1 cannot prove the run.
    assert guard["run"] == "set -euo pipefail\npython3 -I release/check_npm_publisher.py\n"
    publisher = _release_module("check_npm_publisher")
    assert node["with"]["node-version"] == publisher.NODE_VERSION
    assert "11.5.1" not in "\n".join(str(s.get("run", "")) for s in steps)
    publish = [s for s in steps if "npm_release.py publish" in str(s.get("run", ""))]
    assert len(publish) == 1 and steps.index(guard) < steps.index(publish[0])
    run = publish[0]["run"]
    assert in_order(run, '[ ! -e "$HOME/.npmrc" ]', "npm_release.py publish")
    assert "npm_release.py readback" not in run
    back = [s for s in steps if "npm_release.py readback" in str(s.get("run", ""))]
    assert len(back) == 1 and '[ ! -e "$HOME/.npmrc" ]' in back[0]["run"]


def test_a_run_with_no_tag_sets_up_the_npm_publisher_as_the_publish_job_does(
    wf: dict[str, Any],
) -> None:
    """The publish job runs on a publishing tag alone, after the release is out. Its Node step
    and its guards run, word for word, in a job that every run with runners reaches."""
    rehearsal = job(wf, "rehearse-npm-publisher")
    assert rehearsal["if"] == "needs.plan-lane.outputs.build_runners == 'true'"
    assert rehearsal["needs"] == ["plan-lane"]
    assert rehearsal["permissions"] == {"contents": "read"}
    assert "environment" not in rehearsal
    # The checkout holds the guard's script, and keeps no credentials for npm to find.
    checkout, *setup = rehearsal["steps"]
    assert re.fullmatch(r"actions/checkout@[0-9a-f]{40}", checkout["uses"])
    assert checkout["with"] == {"persist-credentials": False}
    assert list(_npm_setup(rehearsal)) == setup
    assert _npm_setup(rehearsal) == _npm_setup(job(wf, "publish-npm"))


def test_one_machine_builds_the_programs_and_every_later_job_holds_its_list(
    wf: dict[str, Any],
) -> None:
    """The release's programs are one machine's bytes. Each later job that takes them takes that
    machine's files and holds them to the list the digest job named."""
    assert [(r["arch"], r["runner"]) for r in rows(job(wf, "build-guests-linux"))] == [
        ("x86_64", "ubuntu-24.04")
    ]
    digests = job(wf, "verify-guest-digests")
    assert "(cd dist/x86_64 && sha256sum -c GUEST_SHA256SUMS)" in scripts(digests)
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "guests-aarch64" not in text
    for name in ("precompile-cwasm", "stage1-manifest-and-attest"):
        taker = job(wf, name)
        assert "verify-guest-digests" in taker["needs"]
        assert "needs.verify-guest-digests.outputs.guest_sums_sha256" in str(taker)


def test_the_front_doors_test_finds_python_beside_the_other_programs(wf: dict[str, Any]) -> None:
    """The Rust test reads every program from one folder, and this job builds Python into
    another. The copies are taken away again, since the loop after it would count them twice."""
    run = "\n".join(str(s.get("run", "")) for s in job(wf, "build-guests-linux")["steps"])
    names = (
        "python-snapshot.wasm python.wasm python-stdlib.zip python-MANIFEST python-SHA256SUMS"
        " python-notices.zip"
    )
    assert run.count(f"for f in {names}; do") == 2
    # Python is required of the test only where this job built it.
    both = (
        r'WASIVERSE_REQUIRE_TREE_PYTHON_SET="\$python_set" \\\n\s+WASIVERSE_REQUIRE_BUILT_GUESTS=1 '
    )
    assert re.search(both + "cargo test", run)
    assert in_order(
        run,
        'if [ -n "$python_set" ]; then',
        f"for f in {names}; do",
        'cp "build/release-guests/$f" "build/guests/$f"',
        "WASIVERSE_REQUIRE_BUILT_GUESTS=1 cargo test --locked -p wasiverse --test real_programs",
        'rm "build/guests/$f"',
        "done < <(find build/guests -maxdepth 1 -type f",
    )


def test_no_expression_reaches_a_shell_but_through_env(wf: dict[str, Any]) -> None:
    for name, j in wf["jobs"].items():
        for s in j.get("steps", []):
            for key in ("run",):
                assert "${{" not in str(s.get(key, "")), (name, s.get("name"))
            for key in ("script", "pre-emulator-launch-script"):
                assert "${{" not in str((s.get("with") or {}).get(key, "")), (name, s.get("name"))


def test_the_confirmation_reads_the_json_and_unpacks_with_python(wf: dict[str, Any]) -> None:
    confirm = scripts(job(wf, "post-publish-confirm"))
    assert (
        'py release/signing/judge_run.py --compiled 0 --loaded 1 --prints 42 "$live/live.json"'
    ) in confirm
    assert "unzip" not in confirm
    assert 'py -m zipfile -e "$live/$archive" "$live/unpacked"' in confirm


def _tool(name: str) -> str:
    found = shutil.which(name) or shutil.which(name, path=str(Path(sys.executable).parent))
    if found is None:
        _absent(f"{name} is not installed (uv sync --group release-lint)")
    assert found is not None
    return found


def test_actionlint_and_shellcheck_pass() -> None:
    shellcheck = _tool("shellcheck")
    actionlint = _tool("actionlint")
    env = {**os.environ, "PATH": f"{Path(shellcheck).parent}{os.pathsep}{os.environ['PATH']}"}
    done = subprocess.run(
        [actionlint, str(WORKFLOW), str(CI_WORKFLOW)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    shell = sorted((REPO_ROOT / "release").glob("*.sh"))
    shell += sorted((REPO_ROOT / "release" / "signing").glob("*.sh"))
    assert shell
    done = subprocess.run(
        [shellcheck, *map(str, shell)], cwd=REPO_ROOT, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stdout + done.stderr


TEST_FEATURE = "test-switches"
# The Node addon's feature that lets a check plant a panic in it. Only CI's Node job builds it.
PANIC_FEATURE = "test-panic"
# The jobs that build something only to test it, and never pack or publish what they build.
TEST_BUILDS = ("test-built-guests", "test-hosted")


def test_only_a_build_made_for_tests_lets_a_catalog_fill_a_cache(wf: dict[str, Any]) -> None:
    """A build with the test feature lets a catalog of the caller's own put compiled code into a
    cache. No job that builds, packs, signs, or publishes what a release ships turns it on; the
    jobs that test it do, and the packed command and wheel are seen to lack the switch."""
    import yaml  # present, as the fixture `wf` ensures

    for name, j in wf["jobs"].items():
        text = yaml.safe_dump(j)
        assert "--all-features" not in text, name
        assert PANIC_FEATURE not in text, name
        if name not in TEST_BUILDS:
            assert TEST_FEATURE not in text, name
    guests = scripts(job(wf, "test-built-guests"))
    assert in_order(
        guests,
        f"maturin build --release --locked --features extension-module,{TEST_FEATURE} -o"
        " ../build/wheels",
        "uv run --no-sync pytest tests/ -q",
    )
    hosted = scripts(job(wf, "test-hosted"))
    assert in_order(
        hosted,
        '"$binary" download python --allow-test-catalog-modules',
        "unknown option '--allow-test-catalog-modules' for download",
        "native_download_test_catalog_modules",
        'py release/no_test_feature.py "$binary" incoming/packed/*.whl "$platform_tgz"',
        "cargo test --workspace --locked",
        f"cargo test --locked -p wasiverse --features {TEST_FEATURE} --lib --test delivery_e2e",
    )
    ci = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    binding = scripts(job(ci, "python-binding"))
    # The build's lines joined where each ends in `\`.
    built = " ".join(binding.replace("\\\n", " ").split())
    assert f"maturin build --release --features extension-module,{TEST_FEATURE}" in built
    assert f"cargo clippy -p wasiverse-py --all-targets --features {TEST_FEATURE}" in binding
    for name in ("rust-core", "cli"):
        run = scripts(job(ci, name))
        assert f"-p wasiverse --all-targets --features {TEST_FEATURE} -- -D warnings" in run, name
        assert f"cargo test -p wasiverse --features {TEST_FEATURE} --lib --test delivery_e2e" in run


def test_every_node_addon_a_check_runs_on_has_the_switches_and_none_that_ships_does(
    wf: dict[str, Any],
) -> None:
    """The npm package's checks name catalogs of their own, which only an addon built with the
    test switches takes. Each job that builds an addon for its checks builds it so; the addon
    `build-runners` ships is built without them, and the packed package is seen to refuse a
    test catalog."""
    import yaml  # present, as the fixture `wf` ensures

    ci = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    built = 0
    for workflow in (wf, ci):
        for name, j in workflow["jobs"].items():
            for line in scripts(j).splitlines():
                if "cargo" not in line or "-p wasiverse-node" not in line:
                    continue
                if " build" not in line and "zigbuild" not in line:
                    continue
                built += 1
                if name == "build-runners":
                    assert TEST_FEATURE not in line and PANIC_FEATURE not in line, line
                else:
                    assert f"--features {TEST_FEATURE}" in line, (name, line)
    assert built >= 5
    node = scripts(job(ci, "node-binding"))
    assert in_order(
        node,
        f"cargo clippy -p wasiverse-node --all-targets --features {TEST_FEATURE},{PANIC_FEATURE}",
        f"cargo build -p wasiverse-node --release --features {TEST_FEATURE},{PANIC_FEATURE}",
        "WASIVERSE_REQUIRE_PLANTED_PANIC=1 node --test"
        " crates/wasiverse-node/test/node_bun.test.mjs",
        "WASIVERSE_REQUIRE_PLANTED_PANIC=1 ./build/bun/bun-linux-x64/bun run"
        " crates/wasiverse-node/test/node_bun.test.mjs",
    )
    hosted = scripts(job(wf, "test-hosted"))
    assert in_order(
        hosted,
        'require("wasiverse")[Symbol.for("wasiverse.testCatalog")] = "x"',
        '*"has no test switches"*) ;;',
        f"cargo build -p wasiverse-node --release --locked --features {TEST_FEATURE}",
        "node --test crates/wasiverse-node/test/node_bun.test.mjs",
    )


# What a step would use or run to send a file out of its job.
SENDS_OUT = (
    "actions/upload-artifact",
    "actions/cache",
    "gh release",
    "gh api",
    "npm publish",
    "cargo publish",
    "uv publish",
    "twine",
    "pypa/gh-action-pypi-publish",
)


def test_a_build_with_the_test_switches_never_leaves_its_job(wf: dict[str, Any]) -> None:
    """The jobs that build with the test switches send nothing out: no step uploads, caches or
    publishes, and the job has no outputs. So no job that needs them can be given what they
    built, and nothing they built can be packed, signed or published."""
    import yaml  # present, as the fixture `wf` ensures

    for name in TEST_BUILDS:
        j = job(wf, name)
        assert "outputs" not in j, name
        for step in j.get("steps", []):
            text = yaml.safe_dump(step)
            for word in SENDS_OUT:
                assert word not in text, (name, word)
    for name, j in wf["jobs"].items():
        if set(TEST_BUILDS) & set(needs(wf, name)):
            for step in j.get("steps", []):
                assert "needs.test-" not in yaml.safe_dump(step.get("with", {})), name
    # In CI, the one job that builds an addon a panic can be planted in sends nothing out, and
    # no other job names the feature.
    ci = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    for name, j in ci["jobs"].items():
        if PANIC_FEATURE not in yaml.safe_dump(j):
            continue
        assert name == "node-binding", name
        assert "outputs" not in j, name
        for step in j.get("steps", []):
            text = yaml.safe_dump(step)
            for word in SENDS_OUT:
                assert word not in text, (name, word)


# Folders whose files no build of wasiverse reads.
NOT_WASIVERSE = {".git", "target", "node_modules", "build", "wasi-python", ".venv"}


def _cargo_manifests() -> list[Path]:
    found = []
    for folder, subfolders, files in os.walk(REPO_ROOT):
        subfolders[:] = [d for d in subfolders if d not in NOT_WASIVERSE]
        found += [Path(folder, f) for f in files if f == "Cargo.toml"]
    return sorted(found)


def _named_features(table: Any) -> list[str]:
    """Every feature a dependency table, or a table of them, names."""
    names: list[str] = []
    if isinstance(table, dict):
        features = table.get("features")
        if isinstance(features, list):
            names += [str(f) for f in features]
        for value in table.values():
            names += _named_features(value)
    return names


def test_no_build_that_ships_can_be_given_the_test_feature(wf: dict[str, Any]) -> None:
    """Beside a job's own command line, the test feature could reach a build that ships by the
    workflow's environment or a cargo configuration file, with `--cfg feature=...` in the flags
    rustc is given; by the Python package's features, which every wheel is built with; or by a
    crate's features, the default ones or those a crate names for one it depends on. None of
    these names it, and the jobs that build only to test it are the only ones that do."""
    import yaml  # present, as the fixture `wf` ensures

    release = WORKFLOW.read_text(encoding="utf-8")
    ci_text = CI_WORKFLOW.read_text(encoding="utf-8")
    ci = yaml.safe_load(ci_text)
    for workflow in (wf, ci):
        outside_jobs = {k: v for k, v in workflow.items() if k != "jobs"}
        for feature in (TEST_FEATURE, PANIC_FEATURE):
            assert feature not in yaml.safe_dump(outside_jobs)
    # No flags for rustc in the release at all, and none that set a cfg in CI.
    assert "RUSTFLAGS" not in release
    for line in ci_text.splitlines():
        if "RUSTFLAGS" in line:
            assert "--cfg" not in line and TEST_FEATURE not in line, line
            assert PANIC_FEATURE not in line, line
    for folder, subfolders, files in os.walk(REPO_ROOT):
        subfolders[:] = [d for d in subfolders if d not in NOT_WASIVERSE]
        if Path(folder).name == ".cargo":
            assert not {"config", "config.toml"} & set(files), folder
    pyproject = tomllib.loads((REPO_ROOT / "python" / "pyproject.toml").read_text("utf-8"))
    assert pyproject["tool"]["maturin"]["features"] == ["extension-module"]
    manifests = _cargo_manifests()
    assert REPO_ROOT / "crates" / "wasiverse" / "Cargo.toml" in manifests
    for path in manifests:
        cargo = tomllib.loads(path.read_text(encoding="utf-8"))
        for test_feature in (TEST_FEATURE, PANIC_FEATURE):
            for feature, turns_on in cargo.get("features", {}).items():
                if feature != test_feature:
                    named = [f for f in turns_on if f.split("/")[-1] == test_feature]
                    assert not named, (path, feature, named)
            tables = {k: v for k, v in cargo.items() if k != "features"}
            assert test_feature not in _named_features(tables), path


SETUP_UV = "astral-sh/setup-uv@"
# A script that installs uv by a means no checksum holds.
OTHER_UV = re.compile(
    r"astral\.sh/uv|\bpipx?3?\s+install\b[^\n]*\buv\b|\bbrew\s+install\b[^\n]*\buv\b"
    r"|\bcargo\s+install\b[^\n]*\buv\b"
)


def uv_faults(docs: dict[str, dict[str, Any]]) -> list[str]:
    """Each place a workflow or local action installs a uv other than the release's, or by other
    means: the same action at the same commit, the same version, the checksum of the runner's
    build from the platform table, and the action's own cache off."""
    table = _release_module("platforms").PLATFORMS
    by_runner = {p.runner: p.uv_sha256 for p in table}
    release = docs["release.yml"]
    setups = [
        s
        for j in release["jobs"].values()
        for s in j.get("steps", [])
        if str(s.get("uses", "")).startswith(SETUP_UV)
    ]
    if not setups:
        return ["release.yml installs no uv"]
    uses, version = setups[0]["uses"], str(setups[0]["with"]["version"])
    faults = []

    def held(where: str, step: dict[str, Any], runner: str, row_list: list[Any]) -> None:
        given = step.get("with") or {}
        if step["uses"] != uses:
            faults.append(f"{where}: {step['uses']}, not release.yml's {uses}")
        if set(given) != {"version", "checksum", "enable-cache"}:
            faults.append(f"{where}: inputs {sorted(given)}, not version, checksum, enable-cache")
        if str(given.get("version")) != version:
            faults.append(f"{where}: uv {given.get('version')!r}, not {version!r}")
        if str(given.get("enable-cache")).lower() != "false":
            faults.append(f"{where}: the action's own cache is on")
        checksum = str(given.get("checksum"))
        if checksum == "${{ matrix.uv_checksum }}" and runner == "${{ matrix.runner }}":
            # Each row's checksum is its runner's, row by row.
            for row in row_list or [{}]:
                if by_runner.get(row.get("runner")) != row.get("uv_checksum"):
                    faults.append(f"{where}: row {row} takes another runner's uv")
        elif by_runner.get(runner) != checksum:
            faults.append(f"{where}: checksum {checksum!r} is not the table's for {runner!r}")

    for file, doc in docs.items():
        envs = [doc.get("env") or {}]
        for name, j in (doc.get("jobs") or {}).items():
            envs.append(j.get("env") or {})
            include = ((j.get("strategy") or {}).get("matrix") or {}).get("include") or []
            for i, step in enumerate(j.get("steps", [])):
                where = f"{file} {name} step {i}"
                envs.append(step.get("env") or {})
                if OTHER_UV.search(str(step.get("run", ""))):
                    faults.append(f"{where}: installs uv by a script")
                if not str(step.get("uses", "")).startswith(SETUP_UV):
                    continue
                runner = str(j.get("runs-on", ""))
                # A step of a matrix job that runs on one runner names it in its condition.
                only = re.fullmatch(r"matrix\.os == '([^']+)'", str(step.get("if", "")))
                if only:
                    runner = only[1]
                held(where, step, runner, include)
        for step in (doc.get("runs") or {}).get("steps", []):
            if str(step.get("uses", "")).startswith(SETUP_UV):
                faults.append(f"{file}: installs uv in an action, apart from its job's runner")
            if OTHER_UV.search(str(step.get("run", ""))):
                faults.append(f"{file}: installs uv by a script")
        # The Python set's key hashes UV_VERSION, so it names the uv that is installed.
        for env in envs:
            if "UV_VERSION" in env and str(env["UV_VERSION"]) != version:
                faults.append(f"{file}: UV_VERSION {env['UV_VERSION']!r}, not {version!r}")
    return faults


def workflow_docs() -> dict[str, dict[str, Any]]:
    import yaml

    folder = REPO_ROOT / ".github"
    files = sorted((folder / "workflows").glob("*.y*ml"))
    files += sorted((folder / "actions").glob("*/action.y*ml"))
    return {
        f.relative_to(folder / "workflows").as_posix()
        if f.parent.name == "workflows"
        else f.relative_to(folder).as_posix(): yaml.safe_load(f.read_text(encoding="utf-8"))
        for f in files
    }


def test_every_workflow_installs_the_release_s_uv_by_version_and_checksum(
    wf: dict[str, Any],
) -> None:
    """The root lock is written by one uv. A workflow on another may read it otherwise, and one
    installed without its checksum is whatever the download gave."""
    docs = workflow_docs()
    assert {"release.yml", "docs.yml", "set-cache.yml", "wasiverse-ci.yml"} <= set(docs)
    assert uv_faults(docs) == []


def test_the_uv_check_finds_each_other_uv(wf: dict[str, Any]) -> None:
    docs = workflow_docs()
    ci = docs["wasiverse-ci.yml"]
    name, j = next(
        (n, j)
        for n, j in ci["jobs"].items()
        if any(str(s.get("uses", "")).startswith(SETUP_UV) for s in j.get("steps", []))
    )
    at = next(i for i, s in enumerate(j["steps"]) if str(s.get("uses", "")).startswith(SETUP_UV))
    step = j["steps"][at]

    def changed(new_step: dict[str, Any] | None = None, env: Any = None) -> dict[str, Any]:
        steps = list(j["steps"])
        if new_step is not None:
            steps[at] = new_step
        new_job = {**j, "steps": steps, **({"env": env} if env is not None else {})}
        return {**docs, "wasiverse-ci.yml": {**ci, "jobs": {**ci["jobs"], name: new_job}}}

    w = step["with"]
    for what, other in {
        "another version": changed({**step, "with": {**w, "version": "0.9.22"}}),
        "no checksum": changed({**step, "with": {k: v for k, v in w.items() if k != "checksum"}}),
        "another runner's checksum": changed({**step, "with": {**w, "checksum": "0" * 64}}),
        "the action's cache": changed({**step, "with": {**w, "enable-cache": True}}),
        "another commit": changed({**step, "uses": SETUP_UV + "0" * 40}),
        "the newest": changed({**step, "with": {**w, "version": "latest"}}),
        "an extra input": changed({**step, "with": {**w, "python-version": "3.14"}}),
        "an installer script": changed({"run": "curl -LsSf https://astral.sh/uv/install.sh | sh"}),
        "pip": changed({"run": "pip install uv==0.9.22"}),
        "the key's version": changed(env={"UV_VERSION": "0.9.22"}),
    }.items():
        assert uv_faults(other), what


NOT_BY_HAND = "github.event_name != 'workflow_dispatch'"


def test_the_site_deploys_a_release_tag_only_from_main(wf: dict[str, Any], tmp_path: Path) -> None:
    """A tag the release refuses, being off main, deploys no site: its install lines would name
    a release that never comes. A hand run deploys the ref it is given, as before."""
    import yaml  # present, as the fixture `wf` ensures

    docs = yaml.safe_load(WORKFLOW.with_name("docs.yml").read_text(encoding="utf-8"))
    deploy = docs["jobs"]["deploy"]
    assert deploy["needs"] == "build"
    assert deploy["if"] == (
        "github.repository == 'ClayGendron/wasiverse' && (startsWith(github.ref, "
        "'refs/tags/wasiverse-v') || github.event_name == 'workflow_dispatch')"
    )
    assert deploy["permissions"] == {"contents": "read", "pages": "write", "id-token": "write"}
    steps = deploy["steps"]
    uses = [str(s.get("uses", "")).split("@")[0] for s in steps]
    checkout = steps[uses.index("actions/checkout")]
    gate = next(s for s in steps if "merge-base" in str(s.get("run", "")))
    # Every run but a hand run is checked, so a run of any other kind fails closed.
    assert checkout["if"] == gate["if"] == NOT_BY_HAND
    assert checkout["with"] == {"fetch-depth": 0, "persist-credentials": False}
    assert (
        uses.index("actions/checkout")
        < steps.index(gate)
        < uses.index("actions/configure-pages")
        < uses.index("actions/deploy-pages")
    )
    repo = PlanRepo(tmp_path / "repo", workspace_version())
    for sha, passes in ((repo.on_main, True), (repo.off_main, False), (repo.rehearsal, False)):
        done = run_bash(gate["run"], repo.at(sha), {"GITHUB_SHA": sha, "TAG": "wasiverse-v0"})
        assert (done.returncode == 0) is passes, (sha, done.stderr)
        if not passes:
            assert "must be an ancestor of origin/main" in done.stderr
    # With no main to read, as after a shallow fetch, the tag is refused.
    repo.git("update-ref", "-d", "refs/remotes/origin/main")
    done = run_bash(gate["run"], repo.at(repo.on_main), {"GITHUB_SHA": repo.on_main, "TAG": "x"})
    assert done.returncode != 0


def test_the_built_guests_job_runs_the_crate_install_compile_limits_jq_cwd_and_node_programs_checks(
    wf: dict[str, Any],
) -> None:
    """Every check that needs all built guests or takes several minutes of offline cargo packaging
    runs in `test-built-guests`, and its guest skips fail closed under
    `WASIVERSE_REQUIRE_BUILT_GUESTS=1`."""
    guests = scripts(job(wf, "test-built-guests"))
    assert "WASIVERSE_SLOW=1 uv run --no-sync pytest tests/test_crate_install.py -q" in guests
    assert (
        "cargo test --release --locked -p wasiverse --test compile_limits -- --ignored "
        "the_programs_wasiverse_ships_pass_the_default_with_room --nocapture" in guests
    )
    assert (
        "cargo test --release --locked -p wasiverse --test front_door -- --ignored "
        "jq_installed_from_a_folder_runs_by_name_and_by_alias" in guests
    )
    assert (
        "WASIVERSE_REQUIRE_BUILT_GUESTS=1 cargo test --release --locked -p wasiverse "
        "--test delivery_e2e cwd_flag_sets_pwd_and_a_built_guest_reads_a_relative_name_there"
        in guests
    )
    assert (
        "WASIVERSE_REQUIRE_BUILT_GUESTS=1 WASIVERSE_REQUIRE_TREE_PYTHON_SET=1 "
        "node --test crates/wasiverse-node/test/programs.test.mjs" in guests
    )
    assert (
        "WASIVERSE_REQUIRE_BUILT_GUESTS=1 WASIVERSE_REQUIRE_TREE_PYTHON_SET=1 "
        '"$PWD/build/bun/bun-linux-x64/bun" run crates/wasiverse-node/test/programs.test.mjs'
        in guests
    )
    compile_limits = (REPO_ROOT / "crates" / "wasiverse" / "tests" / "compile_limits.rs").read_text(
        encoding="utf-8"
    )
    assert "fn the_programs_wasiverse_ships_pass_the_default_with_room()" in compile_limits
    assert '.join("guests")' in compile_limits
    front_door = (REPO_ROOT / "crates" / "wasiverse" / "tests" / "front_door.rs").read_text(
        encoding="utf-8"
    )
    assert "fn jq_installed_from_a_folder_runs_by_name_and_by_alias()" in front_door
    delivery = (REPO_ROOT / "crates" / "wasiverse" / "tests" / "delivery_e2e.rs").read_text(
        encoding="utf-8"
    )
    assert "fn cwd_flag_sets_pwd_and_a_built_guest_reads_a_relative_name_there()" in delivery
    assert "WASIVERSE_REQUIRE_BUILT_GUESTS" in delivery
    programs = (REPO_ROOT / "crates" / "wasiverse-node" / "test" / "programs.test.mjs").read_text(
        encoding="utf-8"
    )
    assert 'process.env.WASIVERSE_REQUIRE_BUILT_GUESTS === "1"' in programs
    assert "if (REQUIRE_BUILT_GUESTS) throw new Error(" in programs
