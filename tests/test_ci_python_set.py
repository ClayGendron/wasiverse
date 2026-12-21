"""The pull-request workflow tests a Python set built from its own tree.

One job computes the set's key, restores a set kept under it or builds one from the pins, checks
it against the checkout and hands it to the jobs that run the Python guest. No job downloads a
published set. The Python-set checks read the workflow as text so they run with dev tools alone;
the uv-lock check reads every workflow with PyYAML from the release-lint group.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests._fixtures import (
    PYTHON_START_RECIPES,
    REPO_ROOT,
    REQUIRE_TREE_SET,
    absent,
    require_python_from_this_tree,
    require_staged_python_set,
)

WORKFLOWS = REPO_ROOT / ".github" / "workflows"
CI = WORKFLOWS / "wasiverse-ci.yml"
TAKE_ACTION = REPO_ROOT / ".github" / "actions" / "python-set" / "action.yml"
# The writer to dev's set cache, whose sets a pull request's python-set job restores.
SET_CACHE = WORKFLOWS / "set-cache.yml"
SET_JOB = "python-set"
SET_PATH = "wasi-python-set"
CONSUMERS = ("rust-core", "python-binding", "conformance")
MISS = "steps.restore.outputs.cache-hit != 'true'"
VERIFY_RUN = f'uv run --no-project python -I release/set_key.py verify {SET_PATH} --key "$KEY"'
# Python's notices, packed from the checked set as the release's guests job packs them, with the
# release's python3, and held to the committed catalog's pin before any job takes them.
PACK_RUN = (
    f"python3 -I release/pack_python_notices.py {SET_PATH}/LICENSES {SET_PATH}/python-notices.zip"
    " --catalog manifests/artifacts.toml"
)


def _load_set_key() -> ModuleType:
    spec = importlib.util.spec_from_file_location("set_key", REPO_ROOT / "release" / "set_key.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _uncommented(text: str) -> str:
    """The text without whole-line comments and trailing ` # …` comments."""
    out = []
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        out.append(re.sub(r"\s+#\s.*$", "", line))
    return "\n".join(out) + "\n"


def _jobs(text: str) -> dict[str, list[str]]:
    """Each job's lines: a job starts at a two-space-indented `name:` line under `jobs:`."""
    jobs: dict[str, list[str]] = {}
    current: list[str] | None = None
    inside = False
    for line in _uncommented(text).splitlines():
        if line.startswith("jobs:"):
            inside = True
            continue
        if not inside:
            continue
        m = re.fullmatch(r"  ([A-Za-z0-9_-]+):\s*", line)
        if m:
            current = jobs.setdefault(m[1], [])
        elif line and not line.startswith(" "):
            inside, current = False, None
        elif current is not None:
            current.append(line)
    return jobs


def _field(lines: list[str], key: str) -> str | None:
    """A job's one-line key, as written."""
    for line in lines:
        m = re.fullmatch(rf"    {key}:\s*(.*?)\s*", line)
        if m:
            return m[1]
    return None


def _block(lines: list[str], key: str, indent: int) -> list[str]:
    """The lines nested under `key:` at `indent` spaces, stripped."""
    out: list[str] = []
    inside = False
    for line in lines:
        if re.fullmatch(rf"{' ' * indent}{key}:\s*", line):
            inside = True
            continue
        if inside:
            if line.startswith(" " * (indent + 2)) and line.strip():
                out.append(line.strip())
            elif line.strip():
                break
    return out


def _unquoted(value: str) -> str:
    quoted = len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'"
    return value[1:-1] if quoted else value


def _mapping(items: list[str]) -> dict[str, str]:
    """`key: value` lines as a dict, a quoted value unquoted."""
    out: dict[str, str] = {}
    for item in items:
        k, _, v = item.partition(":")
        out[k.strip()] = _unquoted(v.strip())
    return out


def _needs(lines: list[str]) -> set[str]:
    value = _field(lines, "needs")
    if value:
        return set(re.findall(r"[a-z0-9_-]+", value))
    return {item.lstrip("- ").strip() for item in _block(lines, "needs", 4)}


def _steps(lines: list[str], dash: int = 6) -> list[dict]:
    """A job's steps (a composite action's, with `dash` 4), each as its keys: a plain value as its
    text, `with:` and `env:` as dicts, and a `run: |` script as its lines dedented."""
    raw: list[list[str]] = []
    inside = False
    item = " " * dash + "- "
    for line in lines:
        if re.fullmatch(rf"{' ' * (dash - 2)}steps:\s*", line):
            inside = True
            continue
        if not inside:
            continue
        if line.startswith(item):
            raw.append([" " * (dash + 2) + line[len(item) :]])
        elif raw and (line.startswith(" " * (dash + 1)) or not line.strip()):
            raw[-1].append(line)
        elif line.strip():
            break
    return [_keys(step, dash + 2) for step in raw]


def _keys(lines: list[str], indent: int) -> dict:
    """The `key: value` lines at `indent` spaces: a plain value as its text unquoted, a `|` block
    as its lines dedented, and `with:` or `env:` as a dict of the keys nested under it."""
    fields: dict = {}
    i = 0
    while i < len(lines):
        m = re.fullmatch(rf"{' ' * indent}([A-Za-z0-9_-]+):\s*(.*?)\s*", lines[i])
        i += 1
        if not m:
            continue
        key, value = m[1], m[2]
        nested = []
        while i < len(lines) and (lines[i].startswith(" " * (indent + 2)) or not lines[i].strip()):
            nested.append(lines[i])
            i += 1
        if key in ("with", "env") and not value:
            fields[key] = _keys(nested, indent + 2)
        elif value in ("|", "|-"):
            fields[key] = "\n".join(n[indent + 2 :] for n in nested).rstrip("\n") + "\n"
        else:
            fields[key] = _unquoted(value)
    return fields


def _ci() -> dict[str, list[str]]:
    return _jobs(CI.read_text(encoding="utf-8"))


def s_run(step: dict) -> str:
    return str(step.get("run", ""))


def _index(steps: list[dict], pred) -> int | None:
    return next((k for k, s in enumerate(steps) if pred(s)), None)


# No job downloads a published Python set.


def published_set_problems(text: str) -> list[str]:
    problems = []
    # The repository by its old name and its new: a release under either carries a Python set.
    if re.search(r"github\.com/ClayGendron/(?:wasi-python|wasiverse)/releases", text, re.I):
        problems.append("names a release of this repository")
    if "urlretrieve" in text:
        problems.append("fetches with urlretrieve")
    if re.search(r"wasi-python-\d+\.\d+\.\d+-wasm32-wasip1", text):
        problems.append("names a published set's file")
    if re.search(r"\bgh\s+release\s+download\b", text):
        problems.append("downloads a release with gh")
    for line in text.splitlines():
        if re.search(r"ClayGendron/(?:wasi-python|wasiverse)(?![\w-]).*releases", line, re.I):
            problems.append("names this repository's releases, on some host")
        if re.search(r"\bwasi[-_]python\s*(?:==|~=|>=|<=|@)", line, re.IGNORECASE):
            problems.append("pins the wasi-python distribution, which carries a published set")
        if re.search(r"\binstall\b.*\bwasi[-_]python(?![\w-])", line, re.IGNORECASE):
            problems.append("installs the wasi-python distribution, which carries a published set")
    return problems


@pytest.mark.parametrize("name", ["wasi-python", "wasiverse"])
def test_a_release_of_the_repository_by_either_name_is_refused(name: str) -> None:
    """The repository is renamed: a release under its old name or its new carries a set."""
    url = f"https://github.com/ClayGendron/{name}/releases/download/v0.1.8/python.wasm"
    assert "names a release of this repository" in published_set_problems(f"curl -O {url}\n")
    line = f"mirror: ClayGendron/{name} releases\n"
    assert published_set_problems(line) == ["names this repository's releases, on some host"]


def test_no_job_downloads_a_published_python_set() -> None:
    assert published_set_problems(CI.read_text(encoding="utf-8")) == []


# The set job: the key, the restore, the build on a miss, the check on every path, the save, the
# upload.


def set_job_problems(jobs: dict[str, list[str]]) -> list[str]:
    lines = jobs.get(SET_JOB)
    if lines is None:
        return [f"no {SET_JOB} job"]
    steps = _steps(lines)
    problems = []
    key = _index(steps, lambda s: s.get("id") == "key")
    if key is None or s_run(steps[key]).strip() != (
        'uv run --no-project python -I release/set_key.py key >> "$GITHUB_OUTPUT"'
    ):
        problems.append("no step id: key that prints release/set_key.py's key")
    uv = _index(steps, lambda s: s.get("uses", "").startswith("astral-sh/setup-uv@"))
    named = _mapping(_block(lines, "env", 4)).get("UV_VERSION")
    if uv is None or not named or steps[uv].get("with", {}).get("version") != named:
        problems.append("its uv is not the one UV_VERSION names")
    restore = _index(steps, lambda s: s.get("uses", "").startswith("actions/cache/restore@"))
    if restore is None or steps[restore].get("id") != "restore":
        problems.append("no step id: restore that restores from the cache")
    elif steps[restore].get("with") != {
        "path": SET_PATH,
        "key": "${{ steps.key.outputs.key }}",
    }:
        problems.append("the restore is not of the set under the key, alone")
    download = _index(steps, lambda s: s_run(s).strip() == "scripts/00_download.sh")
    build = _index(steps, lambda s: s_run(s).strip() == "scripts/build.sh")
    for name, at in (("scripts/00_download.sh", download), ("scripts/build.sh", build)):
        if at is None:
            problems.append(f"no step runs {name}")
        elif steps[at].get("if") != MISS:
            problems.append(f"{name} does not run on a miss alone")
    verify = _index(steps, lambda s: "release/set_key.py verify" in s_run(s))
    if verify is None:
        problems.append("no step runs release/set_key.py verify")
    else:
        if set(steps[verify]) != {"name", "env", "run"}:
            problems.append(f"the verify step has keys {sorted(steps[verify])}, not name, env, run")
        if s_run(steps[verify]) != VERIFY_RUN:
            problems.append(
                f"the verify step is not the one line that checks {SET_PATH} with --key"
            )
        if steps[verify].get("env") != {"KEY": "${{ steps.key.outputs.key }}"}:
            problems.append("the verify step's KEY is not the key step's")
    sums = _index(steps, lambda s: s.get("id") == "sums")
    if (
        sums is None
        or "if" in steps[sums]
        or s_run(steps[sums])
        != (f'echo "sha256=$(sha256sum {SET_PATH}/SHA256SUMS | cut -c1-64)" >> "$GITHUB_OUTPUT"')
    ):
        problems.append(
            "no step id: sums, on every path, gives the SHA-256 of the set's SHA256SUMS"
        )
    if _mapping(_block(lines, "outputs", 4)).get("sums-sha256") != (
        "${{ steps.sums.outputs.sha256 }}"
    ):
        problems.append("the job does not hand on the SHA-256 of SHA256SUMS as sums-sha256")
    save = _index(steps, lambda s: s.get("uses", "").startswith("actions/cache/save@"))
    if save is None:
        problems.append("no step saves to the cache")
    else:
        if steps[save].get("if") != MISS:
            problems.append("the save does not run on a miss alone")
        if steps[save].get("with") != {"path": SET_PATH, "key": "${{ steps.key.outputs.key }}"}:
            problems.append("the save is not of the set under the key")
    pack = _index(steps, lambda s: "release/pack_python_notices.py" in s_run(s))
    if pack is None:
        problems.append("no step packs Python's notices")
    elif s_run(steps[pack]).strip() != PACK_RUN or set(steps[pack]) != {"name", "run"}:
        problems.append("the pack is not the one line that packs the notices on every path")
    upload = _index(steps, lambda s: s.get("uses", "").startswith("actions/upload-artifact@"))
    if upload is None:
        problems.append("no step uploads the set")
    else:
        if steps[upload].get("id") != "upload" or "if" in steps[upload]:
            problems.append("the upload is not id: upload on every path")
        w = steps[upload].get("with", {})
        if w.get("path") != f"{SET_PATH}/" or w.get("if-no-files-found") != "error":
            problems.append(f"the upload is not of {SET_PATH}/, failing when empty")
        if _mapping(_block(lines, "outputs", 4)).get("set-id") != (
            "${{ steps.upload.outputs.artifact-id }}"
        ):
            problems.append("the job does not hand on the upload's artifact id as set-id")
    # The notices are packed after the cache keeps the set, which they are not part of: the
    # check of a restored set refuses any file the set does not list.
    order = [key, restore, download, build, verify, sums, save, pack, upload]
    if None not in order and order != sorted(order):
        problems.append(
            "the steps are not key, restore, download, build, verify, sums, save, pack, upload"
        )
    return problems


def neutering_problems(jobs: dict[str, list[str]]) -> list[str]:
    """What could make a step of the jobs that make or take the set pass whatever it finds: a
    continue-on-error, or a quoted key the checks would not read."""
    problems = []
    for name in (SET_JOB, *CONSUMERS):
        for line in jobs.get(name, []):
            if re.match(r"\s*(?:- )?continue-on-error\s*:", line):
                problems.append(f"{name} has a continue-on-error")
            if re.match(r"\s*(?:- )?[\"'][^\"']*[\"']\s*:", line):
                problems.append(f"{name} has a quoted key: {line.strip()}")
    return problems


def test_no_step_that_makes_or_takes_the_set_can_be_told_to_pass() -> None:
    assert neutering_problems(_ci()) == []


def test_one_job_keys_restores_builds_on_a_miss_verifies_saves_and_uploads_the_set() -> None:
    assert set_job_problems(_ci()) == []


# The jobs that run the Python guest take the set from that job.


def consumer_problems(jobs: dict[str, list[str]]) -> list[str]:
    problems = []
    for name in CONSUMERS:
        lines = jobs.get(name, [])
        if SET_JOB not in _needs(lines):
            problems.append(f"{name} does not need {SET_JOB}")
        steps = _steps(lines)
        checkout = _index(steps, lambda s: s.get("uses", "").startswith("actions/checkout@"))
        take = _index(steps, lambda s: s.get("uses") == "./.github/actions/python-set")
        tests = [k for k, s in enumerate(steps) if "cargo test" in s_run(s) or "pytest" in s_run(s)]
        if any(s.get("uses", "").startswith("actions/download-artifact@") for s in steps):
            problems.append(f"{name} downloads an artifact past the python-set action")
        if take is None:
            problems.append(f"{name} does not take the set through the python-set action")
            continue
        if steps[take].get("with") != {
            "set-id": f"${{{{ needs.{SET_JOB}.outputs.set-id }}}}",
            "sums-sha256": f"${{{{ needs.{SET_JOB}.outputs.sums-sha256 }}}}",
        } or set(steps[take]) - {"name", "uses", "with"}:
            problems.append(f"{name} does not hand the action the set job's id and hash alone")
        if checkout is None or take < checkout:
            problems.append(f"{name} takes the set before its checkout")
        if not tests or take > min(tests):
            problems.append(f"{name} takes the set after its first test step, or has none")
    return problems


def action_problems(text: str) -> list[str]:
    """The python-set action's three steps: the id guarded, the download by it into
    build/artifacts, then SHA256SUMS against the handed-on hash and every file against it."""
    lines = _uncommented(text).splitlines()
    steps = _steps(lines, dash=4)
    problems = []
    if [_mapping([x]) for x in _block(lines, "inputs", 0) if x.endswith(":")] != [
        {"set-id": ""},
        {"sums-sha256": ""},
    ]:
        problems.append("the action's inputs are not set-id and sums-sha256")
    if len(steps) != 3:
        return [*problems, f"the action has {len(steps)} steps, not 3"]
    guard, fetch, check = steps
    if guard.get("env") != {"SET_ID": "${{ inputs.set-id }}"} or (
        '"" | *[!0-9]*) echo "the set job handed on no artifact id"; exit 1 ;;' not in s_run(guard)
    ):
        problems.append("the first step does not refuse an id that is not all digits")
    if not fetch.get("uses", "").startswith("actions/download-artifact@") or fetch.get("with") != {
        "artifact-ids": "${{ inputs.set-id }}",
        "path": "build/artifacts",
        "digest-mismatch": "error",
    }:
        problems.append("the second step does not download the set by its id into build/artifacts")
    if check.get("env") != {"SUMS_SHA256": "${{ inputs.sums-sha256 }}"}:
        problems.append("the third step is not given the handed-on hash")
    for needed in (
        "$sum -c ../python-set-SHA256SUMS.sha256 && $sum -c SHA256SUMS",
        "echo SHA256SUMS; echo python-notices.zip;",
        "build/artifacts holds other files than the set job's",
        "manifests/artifacts.toml pins no python-notices.zip",
        "not the $pin manifests/artifacts.toml pins",
    ):
        if needed not in s_run(check):
            problems.append(f"the third step does not run: {needed}")
    for k, step in enumerate(steps):
        if "if" in step or "continue-on-error" in step:
            problems.append(f"the action's step {k + 1} has an if: or a continue-on-error")
        if "run" in step and step.get("shell") != "bash":
            problems.append(f"the action's step {k + 1} is not shell: bash")
    return problems


def test_the_python_jobs_place_the_set_in_build_artifacts_before_they_test() -> None:
    assert consumer_problems(_ci()) == []


def test_the_action_guards_the_id_downloads_by_it_and_checks_every_file() -> None:
    assert action_problems(TAKE_ACTION.read_text(encoding="utf-8")) == []


def _action_scripts() -> tuple[str, str]:
    steps = _steps(_uncommented(TAKE_ACTION.read_text(encoding="utf-8")).splitlines(), dash=4)
    return s_run(steps[0]), s_run(steps[2])


def _fake_catalog(root: Path, notices_sha256: str | None) -> None:
    """root/manifests/artifacts.toml, pinning Python's notices at `notices_sha256` when it is
    given, after a precompiled file whose pin must not be taken for theirs."""
    rows = ['[[programs]]\nname = "python"\n']
    rows.append(
        f'[[programs.files]]\nrole = "plain"\nasset_name = "python.wasm"\nsha256 = "{"a" * 64}"\n'
    )
    if notices_sha256 is not None:
        rows.append(
            '[[programs.files]]\nrole = "notices"\nasset_name = "python-notices.zip"\n'
            f'sha256 = "{notices_sha256}"\nsize_bytes = 7\n'
        )
    rows.append(
        f'[[programs.files]]\nrole = "cwasm"\nasset_name = "x.cwasm.zst"\nsha256 = "{"b" * 64}"\n'
    )
    (root / "manifests").mkdir(parents=True)
    (root / "manifests" / "artifacts.toml").write_text("\n".join(rows), encoding="utf-8")


def _fake_set(root: Path) -> str:
    """A small set in root/build/artifacts, with a file in a folder as LICENSES/ is, and the
    notices the set job packs beside it, pinned by root's catalog; returns the SHA-256 of its
    SHA256SUMS."""
    folder = root / "build" / "artifacts"
    (folder / "LICENSES").mkdir(parents=True)
    files = {"python.wasm": b"\0asm", "MANIFEST": b"pin x\n", "LICENSES/a.txt": b"licence\n"}
    for rel, data in files.items():
        (folder / rel).write_bytes(data)
    sums = "".join(f"{hashlib.sha256(d).hexdigest()}  {rel}\n" for rel, d in sorted(files.items()))
    (folder / "SHA256SUMS").write_text(sums, encoding="utf-8")
    (folder / "python-notices.zip").write_bytes(b"notices")
    _fake_catalog(root, hashlib.sha256(b"notices").hexdigest())
    return hashlib.sha256(sums.encode()).hexdigest()


def _bash(script: str, cwd: Path, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=cwd,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash, as the action's steps do")
def test_the_actions_steps_pass_a_whole_set_and_refuse_every_broken_one(tmp_path: Path) -> None:
    guard, check = _action_scripts()
    whole = tmp_path / "whole"
    sums = _fake_set(whole)
    assert _bash(guard, whole, SET_ID="4817").returncode == 0
    ok = _bash(check, whole, SUMS_SHA256=sums)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    for bad_id in ("", "48x7", "-1"):
        refused = _bash(guard, whole, SET_ID=bad_id)
        assert refused.returncode == 1, bad_id
        assert "the set job handed on no artifact id" in refused.stdout
    for label, spoil, line in (
        ("one changed byte", lambda f: f.joinpath("python.wasm").write_bytes(b"\0asn"), "FAILED"),
        ("no SHA256SUMS", lambda f: f.joinpath("SHA256SUMS").unlink(), "no SHA256SUMS"),
        ("another file", lambda f: f.joinpath("extra").write_bytes(b""), "other files"),
        ("no notices", lambda f: f.joinpath("python-notices.zip").unlink(), "other files"),
        (
            "other notices",
            lambda f: f.joinpath("python-notices.zip").write_bytes(b"notices!"),
            "not the " + hashlib.sha256(b"notices").hexdigest() + " manifests/artifacts.toml pins",
        ),
        (
            "no pin",
            lambda f: (
                shutil.rmtree(f.parents[1] / "manifests"),
                _fake_catalog(f.parents[1], None),
            ),
            "manifests/artifacts.toml pins no python-notices.zip",
        ),
        ("another hash", None, "FAILED"),
    ):
        root = tmp_path / label.replace(" ", "-")
        got = _fake_set(root)
        if spoil is not None:
            spoil(root / "build" / "artifacts")
        else:
            got = "0" * 64
        failed = _bash(check, root, SUMS_SHA256=got)
        assert failed.returncode != 0, label
        assert line in failed.stdout + failed.stderr, (label, failed.stdout, failed.stderr)


# The set job's environment is the build's, as the cache's writer gives it, so a pull request's
# key finds the set dev's cache keeps.


def env_problems(ci: dict[str, list[str]], writer_text: str, names: tuple[str, ...]) -> list[str]:
    writer_env = _mapping(_block(_uncommented(writer_text).splitlines(), "env", 0))
    job_env = _mapping(_block(ci.get(SET_JOB, []), "env", 4))
    problems = []
    if set(writer_env) != set(names):
        problems.append(f"set-cache.yml's env is {sorted(writer_env)}, the key reads {names}")
    if job_env != writer_env:
        problems.append(f"{SET_JOB}'s env {job_env} is not set-cache.yml's {writer_env}")
    return problems


def test_the_set_jobs_environment_is_set_caches_name_for_name() -> None:
    names = tuple(_load_set_key().ENV)
    assert env_problems(_ci(), SET_CACHE.read_text(encoding="utf-8"), names) == []


def test_a_change_to_one_side_of_the_environment_is_seen() -> None:
    ci = _ci()
    names = tuple(_load_set_key().ENV)
    writer = SET_CACHE.read_text(encoding="utf-8")
    changed = writer.replace('UV_PYTHON: "3.14.2"', 'UV_PYTHON: "3.14.3"', 1)
    assert changed != writer
    assert env_problems(ci, changed, names) != []


# The set job runs when a job that uses it runs, and the summary fails on its failure.


def condition_problems(jobs: dict[str, list[str]]) -> list[str]:
    problems = []
    lines = jobs.get(SET_JOB, [])
    cond = _field(lines, "if") or ""
    terms = [t.strip() for t in cond.split("||")]
    outputs = set()
    for term in terms:
        m = re.fullmatch(r"needs\.classify\.outputs\.([a-z_]+) == 'true'", term)
        if m is None:
            problems.append(f"{SET_JOB}'s if: has a term that is not a classify output: {term!r}")
        else:
            outputs.add(m[1])
    if outputs != {"rust_core", "python_binding", "conformance", "full"}:
        problems.append(f"{SET_JOB} runs on {sorted(outputs)}")
    if _needs(lines) != {"classify"}:
        problems.append(f"{SET_JOB} needs another job than classify")
    summary = jobs.get("ci-summary", [])
    if _field(summary, "if") != "always()":
        problems.append("ci-summary does not run always(), so a failed set job would skip it")
    if SET_JOB not in _needs(summary):
        problems.append(f"ci-summary does not need {SET_JOB}")
    script = "\n".join(s_run(s) for s in _steps(summary))
    if 'bad = [r for r in results if r not in ("success", "skipped")]' not in script:
        problems.append("ci-summary does not fail on a job that neither passed nor was skipped")
    return problems


def test_the_set_job_runs_only_for_its_users_and_the_summary_reads_it() -> None:
    assert condition_problems(_ci()) == []


# Every action is pinned by commit; the set job reads the repository and nothing more.


def pin_problems(text: str, jobs: dict[str, list[str]]) -> list[str]:
    problems = []
    for line in _uncommented(text).splitlines():
        m = re.search(r"\buses:\s*(\S+)", line)
        if m and not m[1].startswith("./"):
            if not re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", m[1]):
                problems.append(f"not pinned by commit: {m[1]}")
    if _block(jobs.get(SET_JOB, []), "permissions", 4) != ["contents: read"]:
        problems.append(f"{SET_JOB}'s permissions are not contents: read")
    return problems


def test_every_action_is_pinned_by_commit_and_the_set_job_only_reads() -> None:
    text = CI.read_text(encoding="utf-8") + TAKE_ACTION.read_text(encoding="utf-8")
    assert pin_problems(text, _ci()) == []


# In CI a set from another tree is a failure, not a skip.


def test_the_python_job_turns_the_other_tree_skip_into_a_failure() -> None:
    env = _mapping(_block(_ci().get("python-binding", []), "env", 4))
    assert env.get(REQUIRE_TREE_SET) == "1"


def _outcome(call, *args) -> BaseException | None:
    """What `call` raised, a skip included, so a skip where a failure is wanted is a red test and
    not a skipped one."""
    try:
        call(*args)
    except BaseException as raised:  # pytest's outcomes are BaseExceptions
        return raised
    return None


def _manifest_with_one_changed_hash(folder: Path) -> Path:
    lines = [
        f"recipe {hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest()} {rel}"
        for rel in PYTHON_START_RECIPES
    ]
    lines[0] = f"recipe {'0' * 64} {PYTHON_START_RECIPES[0]}"
    manifest = folder / "MANIFEST"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest


def test_the_skip_fails_when_ci_requires_the_trees_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _manifest_with_one_changed_hash(tmp_path / "set")
    monkeypatch.setenv(REQUIRE_TREE_SET, "1")
    failed = _outcome(require_python_from_this_tree, manifest)
    assert isinstance(failed, pytest.fail.Exception), failed
    assert str(failed).startswith(
        f"the staged Python set was built from another {PYTHON_START_RECIPES[0]} than this tree's"
    )


def _run_the_skip(tmp_path: Path, manifest: Path, required: bool) -> subprocess.CompletedProcess:
    test = tmp_path / "test_the_skip.py"
    test.write_text(
        "from pathlib import Path\n"
        "from tests._fixtures import require_python_from_this_tree\n\n\n"
        "def test_on_the_staged_set():\n"
        f"    require_python_from_this_tree(Path({str(manifest)!r}))\n",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k != REQUIRE_TREE_SET}
    env["PYTHONPATH"] = str(REPO_ROOT)
    if required:
        env[REQUIRE_TREE_SET] = "1"
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(test)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )


def test_a_pytest_run_fails_on_the_other_tree_skip_only_when_ci_requires_it(
    tmp_path: Path,
) -> None:
    manifest = _manifest_with_one_changed_hash(tmp_path / "set")
    required = _run_the_skip(tmp_path, manifest, required=True)
    assert required.returncode == 1, required.stdout
    assert "1 failed" in required.stdout
    assert f"another {PYTHON_START_RECIPES[0]}" in required.stdout
    local = _run_the_skip(tmp_path, manifest, required=False)
    assert local.returncode == 0, local.stdout
    assert "1 skipped" in local.stdout


def test_no_staged_set_fails_where_ci_requires_the_trees_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(REQUIRE_TREE_SET, "1")
    failed = _outcome(require_staged_python_set, tmp_path)
    assert isinstance(failed, pytest.fail.Exception), failed
    assert str(failed) == f"{(tmp_path / 'python-snapshot.wasm').as_posix()} not present"


def test_no_staged_set_skips_on_a_developers_machine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(REQUIRE_TREE_SET, raising=False)
    with pytest.raises(pytest.skip.Exception) as skipped:
        require_staged_python_set(tmp_path)
    assert str(skipped.value) == f"{(tmp_path / 'python-snapshot.wasm').as_posix()} not present"
    (tmp_path / "python-snapshot.wasm").write_bytes(b"")
    assert require_staged_python_set(tmp_path) == tmp_path


def test_the_lint_job_runs_these_checks_without_the_set() -> None:
    lint = _ci().get("lint-and-hygiene", [])
    assert "needs" not in "\n".join(lint)
    runs = "\n".join(s_run(s) for s in _steps(lint))
    assert "uv run pytest tests/test_ci_python_set.py -q" in runs.splitlines()


# A test that CI names by its name must exist under that name, and the Node and Bun refusal of a
# mount at Python's library runs where the set is staged, with its skip a failure.

FRONT_DOOR = REPO_ROOT / "crates" / "wasiverse" / "tests" / "front_door.rs"
NODE_PROGRAMS = "crates/wasiverse-node/test/programs.test.mjs"


def front_door_filters(jobs: dict[str, list[str]]) -> list[str]:
    """Every test name a `--test front_door` line passes after `--ignored`."""
    names = []
    for lines in jobs.values():
        for step in _steps(lines):
            for line in s_run(step).splitlines():
                if "--test front_door" in line and "--ignored" in line:
                    after = line.split("--ignored", 1)[1].split()
                    names += [w for w in after if not w.startswith("-")]
    return names


def rust_tests(source: str) -> set[str]:
    """The `fn` names in a Rust file that carry `#[test]` among the attributes above them."""
    found = set()
    for m in re.finditer(r"^fn ([a-z0-9_]+)\(", source, re.M):
        above = source[: m.start()].rsplit("\n}", 1)[-1]
        if re.search(r"^#\[test\]", above, re.M):
            found.add(m[1])
    return found


def test_every_front_door_test_ci_names_is_a_test() -> None:
    names = front_door_filters(_ci())
    assert names, "no --test front_door line names a test after --ignored"
    # Cargo passes when a filter matches nothing, so a renamed test would drop the run silently.
    missing = set(names) - rust_tests(FRONT_DOOR.read_text(encoding="utf-8"))
    assert not missing, f"wasiverse-ci.yml names front_door tests that do not exist: {missing}"


def test_a_name_that_is_not_a_test_is_seen() -> None:
    source = '#[test]\n#[ignore = "x"]\nfn kept() {\n}\n\nfn helper() {\n}\n'
    assert rust_tests(source) == {"kept"}


def test_the_conformance_job_runs_nodes_python_refusal_with_its_skip_a_failure() -> None:
    steps = _steps(_ci().get("conformance", []))
    run = "\n".join(s_run(s) for s in steps)
    lines = [line.strip() for line in run.splitlines()]
    conformance = lines.index("uv run --no-sync python conformance/run_conformance.py")
    node = lines.index(f"{REQUIRE_TREE_SET}=1 node --test {NODE_PROGRAMS}")
    bun_path = '"$PWD/build/bun/bun-linux-x64/bun"'
    bun = lines.index(f"{REQUIRE_TREE_SET}=1 {bun_path} run {NODE_PROGRAMS}")
    assert conformance < node < bun
    script = (REPO_ROOT / NODE_PROGRAMS).read_text(encoding="utf-8")
    assert f'process.env.{REQUIRE_TREE_SET} === "1"' in script
    assert "if (REQUIRE_PYTHON_SET) throw new Error(" in script


def test_the_conformance_job_runs_the_session_suite_through_every_library() -> None:
    steps = _steps(_ci().get("conformance", []))
    lines = [line.strip() for line in "\n".join(s_run(s) for s in steps).splitlines()]
    sessions = [line for line in lines if "conformance/sessions.py" in line]
    # no JavaScript or Perl program is built here, so their cases skip by name
    assert sessions == ["uv run --no-sync python conformance/sessions.py"]
    assert lines.index(sessions[0]) > lines.index(
        "uv run --no-sync python conformance/run_conformance.py"
    )


def test_the_conformance_job_runs_the_node_pages_examples() -> None:
    steps = _steps(_ci().get("conformance", []))
    lines = [line.strip() for line in "\n".join(s_run(s) for s in steps).splitlines()]
    assert any("tests/test_node_page.py" in line for line in lines)


def test_the_conformance_job_carries_a_snapshot_between_the_libraries() -> None:
    """The job with the addon, Bun, and the set runs the check that a snapshot one library saved
    loads in another, and there a skip for a missing runtime or addon is a failure."""
    steps = _steps(_ci().get("conformance", []))
    lines = [line.strip() for line in "\n".join(s_run(s) for s in steps).splitlines()]
    name = "tests/test_snapshot_across_libraries.py"
    at = next(i for i, line in enumerate(lines) if name in line)
    command = " ".join(lines[at - 1 : at + 1]).replace("\\ ", "")
    assert f"{REQUIRE_TREE_SET}=1" in command
    assert "WASIVERSE_REQUIRE_JAVASCRIPT=1" in command
    assert "WASIVERSE_BUN=" in command
    # The check finds each runtime through the shared helper, which fails under that switch.
    check = (REPO_ROOT / name).read_text(encoding="utf-8")
    assert "return require_javascript(name)" in check
    fixtures = (REPO_ROOT / "tests" / "_fixtures.py").read_text(encoding="utf-8")
    assert 'REQUIRE_JAVASCRIPT = "WASIVERSE_REQUIRE_JAVASCRIPT"' in fixtures


def test_the_path_adapters_are_held_alike_where_the_addon_is_built() -> None:
    """The conformance job, which builds the Node addon, holds Python's and Node's path adapters
    to the same answers, and there a skip for a missing addon is a failure."""
    steps = _steps(_ci().get("conformance", []))
    lines = [line.strip() for line in "\n".join(s_run(s) for s in steps).splitlines()]
    name = "tests/test_path_adapters_agree.py"
    command = next(line for line in lines if name in line)
    assert "WASIVERSE_REQUIRE_JAVASCRIPT=1" in command
    check = (REPO_ROOT / name).read_text(encoding="utf-8")
    assert "absent(" in check and "REQUIRE_JAVASCRIPT)" in check
    fixtures = (REPO_ROOT / "tests" / "_fixtures.py").read_text(encoding="utf-8")
    assert 'REQUIRE_JAVASCRIPT = "WASIVERSE_REQUIRE_JAVASCRIPT"' in fixtures


def test_the_conformance_job_runs_the_readmes_examples_through_every_library() -> None:
    steps = _steps(_ci().get("conformance", []))
    lines = [line.strip() for line in "\n".join(s_run(s) for s in steps).splitlines()]
    assert any("tests/test_readme_examples.py" in line for line in lines)


def test_the_rust_job_runs_the_fuel_slice_sweep_on_the_staged_set() -> None:
    steps = _steps(_ci().get("rust-core", []))
    lines = [line.strip() for line in "\n".join(s_run(s) for s in steps).splitlines()]
    first = lines.index("cargo test --release -p wasiverse-core --test python_snapshot_e2e")
    sweep = lines.index(
        "cargo test --release -p wasiverse-core --test python_snapshot_e2e"
        " -- --ignored fuel_slice_sweep_measurement"
    )
    assert first < sweep
    src = (REPO_ROOT / "crates" / "wasiverse-core" / "tests" / "python_snapshot_e2e.rs").read_text(
        encoding="utf-8"
    )
    assert "fn fuel_slice_sweep_measurement()" in src


def test_the_conformance_job_runs_peak_memory_and_not_downloaded_through_node() -> None:
    steps = _steps(_ci().get("conformance", []))
    lines = [line.strip() for line in "\n".join(s_run(s) for s in steps).splitlines()]
    peak = next(line for line in lines if "tests/test_a_run_reports_its_peak_memory.py" in line)
    assert "WASIVERSE_REQUIRE_JAVASCRIPT=1" in peak
    front = next(line for line in lines if "tests/test_front_doors.py" in line)
    assert "WASIVERSE_REQUIRE_JAVASCRIPT=1" in front
    assert "not_downloaded" in front


# Every `uv sync` and `uv run` in every workflow is locked, or runs without syncing the project.

REQUIRE_RELEASE_LINT = "WASIVERSE_REQUIRE_RELEASE_LINT"
_UV_VALUE_FLAGS = frozenset(
    {
        "-C",
        "-P",
        "-f",
        "-i",
        "-p",
        "-w",
        "--allow-insecure-host",
        "--cache-dir",
        "--color",
        "--config-file",
        "--config-setting",
        "--config-settings-package",
        "--default-index",
        "--directory",
        "--env-file",
        "--exclude-newer",
        "--exclude-newer-package",
        "--extra",
        "--extra-index-url",
        "--find-links",
        "--fork-strategy",
        "--group",
        "--index",
        "--index-strategy",
        "--index-url",
        "--keyring-provider",
        "--link-mode",
        "--no-binary-package",
        "--no-build-isolation-package",
        "--no-build-package",
        "--no-editable-package",
        "--no-extra",
        "--no-group",
        "--no-install-package",
        "--no-sources-package",
        "--only-group",
        "--output-format",
        "--package",
        "--prerelease",
        "--prerelease-package",
        "--project",
        "--python",
        "--python-fetch",
        "--python-platform",
        "--python-preference",
        "--refresh-package",
        "--reinstall-package",
        "--resolution",
        "--script",
        "--upgrade-group",
        "--upgrade-package",
        "--with",
        "--with-editable",
        "--with-python",
        "--with-requirements",
    }
)
_SHELL_OPERATORS = frozenset({"&&", "||", ";", "|", "&", "(", ")", "{", "}"})
_ENV_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_SHELL_PREFIX = frozenset({"if", "then", "elif", "else", "do", "!"})


def _uv_locked_truthy(value: Any) -> bool:
    return str(value).strip().lower() in ("1", "true")


def _workflow_docs() -> dict[str, dict[str, Any]]:
    try:
        import yaml
    except ImportError:
        absent("PyYAML is not installed (uv sync --group release-lint)", REQUIRE_RELEASE_LINT)
    folder = REPO_ROOT / ".github"
    files = sorted((folder / "workflows").glob("*.y*ml"))
    files += sorted((folder / "actions").glob("*/action.y*ml"))
    return {
        f.relative_to(folder / "workflows").as_posix()
        if f.parent.name == "workflows"
        else f.relative_to(folder).as_posix(): yaml.safe_load(f.read_text(encoding="utf-8"))
        for f in files
    }


def _split_shell_commands(line: str) -> list[list[str]]:
    """Split a shell line into simple commands, ignoring operators and comments inside quotes."""
    try:
        lexer = shlex.shlex(line, posix=True, punctuation_chars=";&|()")
        lexer.commenters = "#"
        tokens = list(lexer)
    except ValueError:
        tokens = line.split()
    commands: list[list[str]] = []
    current: list[str] = []
    for tok in tokens:
        if tok in _SHELL_OPERATORS:
            if current:
                commands.append(current)
                current = []
        else:
            current.append(tok)
    if current:
        commands.append(current)
    return commands


def _unwrap_command(tokens: list[str], env_locked: bool) -> tuple[list[str], bool] | None:
    """Strip shell prefixes, inline env assignments, and command wrappers (`env`, `exec`,
    `command`, `timeout`), returning `(remaining_tokens, locked)` or `None` when nothing runs."""
    idx = 0
    locked = env_locked
    while idx < len(tokens):
        while idx < len(tokens) and tokens[idx] in _SHELL_PREFIX:
            idx += 1
        while idx < len(tokens):
            match = _ENV_ASSIGN.match(tokens[idx])
            if not match:
                break
            if match[1] == "UV_LOCKED":
                locked = _uv_locked_truthy(match[2])
            idx += 1
        if idx >= len(tokens):
            return None
        head = tokens[idx]
        if head == "env":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                tok = tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-i", "--ignore-environment") or tok == "-":
                    locked = False
                    idx += 1
                elif tok in ("-u", "--unset"):
                    if idx + 1 < len(tokens) and tokens[idx + 1] == "UV_LOCKED":
                        locked = False
                    idx += 2
                elif tok.startswith("--unset="):
                    if tok.split("=", 1)[1] == "UV_LOCKED":
                        locked = False
                    idx += 1
                elif tok in ("-C", "--chdir", "-S", "--split-string"):
                    idx += 2
                else:
                    idx += 1
            continue
        if head == "exec":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                tok = tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok == "-c":
                    locked = False
                    idx += 1
                elif tok == "-a":
                    idx += 2
                else:
                    idx += 1
            continue
        if head == "command":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                tok = tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-v", "-V"):
                    return None
                idx += 1
            continue
        if head == "timeout":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                tok = tokens[idx]
                if tok == "--":
                    idx += 1
                    break
                if tok in ("-k", "--kill-after", "-s", "--signal"):
                    idx += 2
                else:
                    idx += 1
            # Skip the duration argument before the wrapped command.
            idx += 1
            continue
        if head == "time":
            idx += 1
            if idx < len(tokens) and tokens[idx] == "-p":
                idx += 1
            continue
        return tokens[idx:], locked
    return None


def _uv_command_fault(tokens: list[str], env_locked: bool) -> str | None:
    unwrapped = _unwrap_command(tokens, env_locked)
    if unwrapped is None:
        return None
    rest, locked = unwrapped
    if not rest or rest[0] != "uv":
        return None
    idx = 1
    global_flags: set[str] = set()
    while idx < len(rest) and rest[idx].startswith("-"):
        tok = rest[idx]
        name = tok.split("=", 1)[0]
        global_flags.add(name)
        idx += 2 if name in _UV_VALUE_FLAGS and "=" not in tok else 1
    if idx >= len(rest) or rest[idx] not in ("sync", "run"):
        return None
    subcmd = rest[idx]
    idx += 1
    flags = set(global_flags)
    ephemeral = False
    while idx < len(rest):
        tok = rest[idx]
        if tok == "--":
            break
        if tok.startswith("-"):
            name = tok.split("=", 1)[0]
            if tok.startswith("-w") and not tok.startswith("--") and len(tok) > 2:
                ephemeral = True
                flags.add("-w")
                idx += 1
                continue
            flags.add(name)
            if name in ("--with", "-w", "--with-editable", "--with-requirements"):
                ephemeral = True
            idx += 2 if name in _UV_VALUE_FLAGS and "=" not in tok else 1
        elif subcmd == "run":
            # Any option after the target command belongs to that command, not to uv.
            break
        else:
            idx += 1
    shown = " ".join(tokens)
    if "--no-locked" in flags:
        return f"uv {subcmd} disables the lock: {shown}"
    if subcmd == "sync":
        if "--locked" in flags or locked:
            return None
        return f"uv sync can resolve without the lock: {shown}"
    # `--with` and its aliases always resolve ephemeral requirements outside `uv.lock`, even when
    # `UV_LOCKED=1` or `--locked` is set.
    if ephemeral:
        return f"uv run resolves ephemeral requirements without the lock: {shown}"
    if flags & {"--no-project", "--no-sync"}:
        return None
    if "--locked" in flags or locked:
        return None
    return f"uv run can resolve without the lock: {shown}"


def _update_script_env(
    tokens: list[str], env_locked: bool, env_exported: bool
) -> tuple[bool, bool]:
    """Track in-script `export UV_LOCKED=...`, `unset UV_LOCKED`, and reassignments across a
    step's commands."""
    idx = 0
    while idx < len(tokens) and tokens[idx] in _SHELL_PREFIX:
        idx += 1
    if idx >= len(tokens):
        return env_locked, env_exported
    head = tokens[idx]
    if head == "export":
        unexport = False
        for tok in tokens[idx + 1 :]:
            if tok == "-n":
                unexport = True
            elif tok.startswith("-"):
                continue
            elif tok == "UV_LOCKED":
                if unexport:
                    env_locked, env_exported = False, False
            else:
                match = _ENV_ASSIGN.match(tok)
                if match and match[1] == "UV_LOCKED":
                    if unexport:
                        env_locked, env_exported = False, False
                    else:
                        env_exported = True
                        env_locked = _uv_locked_truthy(match[2])
        return env_locked, env_exported
    if head == "unset":
        for tok in tokens[idx + 1 :]:
            if tok == "UV_LOCKED":
                return False, False
        return env_locked, env_exported
    if all(_ENV_ASSIGN.match(tok) for tok in tokens[idx:]):
        for tok in tokens[idx:]:
            match = _ENV_ASSIGN.match(tok)
            if match and match[1] == "UV_LOCKED" and env_exported:
                env_locked = _uv_locked_truthy(match[2])
    return env_locked, env_exported


def uv_lock_faults(docs: dict[str, dict[str, Any]]) -> list[str]:
    """Each `uv sync` or `uv run` across the workflows and local actions that can resolve without
    the lock. `UV_LOCKED` at workflow, job, step, or command level locks both; `--no-project` and
    `--no-sync` (with no `--with`) keep `uv run` from syncing the project."""
    faults: list[str] = []

    def check_script(where: str, script: str, env: dict[str, Any]) -> None:
        env_exported = "UV_LOCKED" in env
        env_locked = env_exported and _uv_locked_truthy(env["UV_LOCKED"])
        joined = re.sub(r"\\\r?\n", " ", script)
        for line in joined.splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            for tokens in _split_shell_commands(line):
                env_locked, env_exported = _update_script_env(tokens, env_locked, env_exported)
                if "uv" not in tokens:
                    continue
                fault = _uv_command_fault(tokens, env_locked)
                if fault is not None:
                    faults.append(f"{where}: {fault}")

    for file, doc in docs.items():
        wf_env = dict(doc.get("env") or {})
        for job_name, j in (doc.get("jobs") or {}).items():
            job_env = {**wf_env, **(j.get("env") or {})}
            for i, step in enumerate(j.get("steps") or []):
                step_env = {**job_env, **(step.get("env") or {})}
                check_script(f"{file} {job_name} step {i}", str(step.get("run", "")), step_env)
        for i, step in enumerate((doc.get("runs") or {}).get("steps") or []):
            step_env = dict(step.get("env") or {})
            check_script(f"{file} step {i}", str(step.get("run", "")), step_env)
    return faults


def test_every_workflow_locks_uv_sync_and_uv_run() -> None:
    docs = _workflow_docs()
    assert {"release.yml", "docs.yml", "set-cache.yml", "wasiverse-ci.yml"} <= set(docs)
    assert uv_lock_faults(docs) == []


def test_the_uv_lock_check_finds_unlocked_sync_and_run() -> None:
    def doc(run: str, wf_env: dict[str, Any] | None = None, job_env: dict[str, Any] | None = None):
        wf: dict[str, Any] = {"jobs": {"j": {"steps": [{"run": run}]}}}
        if wf_env is not None:
            wf["env"] = wf_env
        if job_env is not None:
            wf["jobs"]["j"]["env"] = job_env
        return {"t.yml": wf}

    assert uv_lock_faults(doc("uv sync --group dev")) != []
    assert uv_lock_faults(doc("uv run pytest tests/")) != []
    assert uv_lock_faults(doc("uv run pytest --locked")) != []
    assert uv_lock_faults(doc("uv sync --no-locked", wf_env={"UV_LOCKED": "1"})) != []
    assert (
        uv_lock_faults(
            doc("uv sync --group dev", wf_env={"UV_LOCKED": "1"}, job_env={"UV_LOCKED": "0"})
        )
        != []
    )
    assert uv_lock_faults(doc("UV_LOCKED=0 uv run pytest", wf_env={"UV_LOCKED": "1"})) != []
    assert uv_lock_faults(doc("uv run --no-sync --with ruff ruff check")) != []
    assert uv_lock_faults(doc("uv run --locked --with ruff ruff check")) != []
    assert uv_lock_faults(doc("uv run -wruff ruff check", wf_env={"UV_LOCKED": "1"})) != []
    assert (
        uv_lock_faults(
            doc("uv run --with-requirements req.txt python a.py", wf_env={"UV_LOCKED": "1"})
        )
        != []
    )
    assert uv_lock_faults(doc("uv run -m --no-locked pytest", wf_env={"UV_LOCKED": "1"})) != []
    assert uv_lock_faults(doc("env uv sync --group dev")) != []
    assert (
        uv_lock_faults(doc("env -u UV_LOCKED uv sync --group dev", wf_env={"UV_LOCKED": "1"})) != []
    )
    assert uv_lock_faults(doc("exec uv run pytest")) != []
    assert uv_lock_faults(doc("timeout 30 uv sync --group dev")) != []
    assert uv_lock_faults(doc("uv sync --group dev & wait")) != []
    assert (
        uv_lock_faults(doc("unset UV_LOCKED\nuv sync --group dev", wf_env={"UV_LOCKED": "1"})) != []
    )
    assert uv_lock_faults(doc("export UV_LOCKED=0\nuv run pytest", wf_env={"UV_LOCKED": "1"})) != []
    assert uv_lock_faults(doc('echo "a # b" && uv sync --group dev')) != []

    assert uv_lock_faults(doc("uv sync --locked --group dev")) == []
    assert uv_lock_faults(doc("uv sync --group dev", wf_env={"UV_LOCKED": "1"})) == []
    assert uv_lock_faults(doc("uv run --locked pytest")) == []
    assert uv_lock_faults(doc("uv run -m --locked pytest")) == []
    assert uv_lock_faults(doc("uv run --no-sync pytest")) == []
    assert uv_lock_faults(doc("uv run --no-project python -I script.py")) == []
    assert uv_lock_faults(doc("uv run --group docs mkdocs build", wf_env={"UV_LOCKED": "1"})) == []
    assert uv_lock_faults(doc("export UV_LOCKED=1\nuv sync --group dev")) == []
    assert uv_lock_faults(doc('echo "hello && uv sync --group dev"')) == []
    assert uv_lock_faults(doc("command -v uv")) == []
