"""What a release run decides before anything else: whether the tag may be released, which build it
takes its files from, and what it signs. And what the release then says of itself."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests._fixtures import REPO_ROOT, absent

RELEASE = REPO_ROOT / "release"
pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the stand-in command is a script with a #! line"
)
# A `gh` that knows one passed build, of the source whose hash the test gives it.
GH = """#!{python}
import json, os, sys
known = os.environ["TESTED"]
runs = {{"artifacts": [], "total_count": 0}}
if sys.argv[1:3] == ["api", "--paginate"]:
    out = {{"id": 1, "tag_name": os.environ["GITHUB_REF_NAME"], "draft": False, "assets": []}}
    runs = [out] if os.environ.get("IS_OUT") else []
elif f"name=tested-{{known}}&" in sys.argv[2]:
    run = {{"id": 77, "repository_id": 1, "head_repository_id": 1}}
    found = {{"id": 5, "expired": False, "created_at": "2026", "workflow_run": run}}
    runs = {{"artifacts": [found], "total_count": 1}}
elif sys.argv[2].endswith("/runs/77"):
    runs = {{"path": ".github/workflows/build.yml", "status": "completed", "conclusion": "success",
            "event": "push", "id": 77, "head_commit": {{"tree_id": known}}}}
print(json.dumps(runs))
"""


class Tree:
    """A repository with a commit on main and dev, one on dev alone, and one on neither."""

    def __init__(self, root: Path, version: str) -> None:
        self.root = root
        (root / "release").mkdir(parents=True)
        for name in ("plan_release.sh", "platforms.py", "tested_build.py", "github_release.py"):
            shutil.copy(RELEASE / name, root / "release" / name)
        (root / "Cargo.toml").write_text(f'[workspace.package]\nversion = "{version}"\n')
        (root / "gh").write_text(GH.format(python=sys.executable))
        (root / "gh").chmod(0o755)
        self.git("init", "-q")
        self.commits = {}
        for name in ("main", "dev", "neither"):
            (root / "change").write_text(name)
            self.git("add", "-A")
            self.git("commit", "-qm", name)
            self.commits[name] = self.git("rev-parse", "HEAD")
            if name != "neither":
                self.git("update-ref", f"refs/remotes/origin/{name}", "HEAD")

    def git(self, *args: str) -> str:
        who = ("-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false")
        done = subprocess.run(
            ["git", *who, *args], cwd=self.root, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def plan(
        self, at: str, tag: str | None, tested: bool = True, **settings: str
    ) -> subprocess.CompletedProcess[str]:
        self.git("checkout", "-q", self.commits[at])
        env = {
            "PATH": f"{self.root}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_REF_TYPE": "tag" if tag else "branch",
            "GITHUB_REF_NAME": tag or "some-branch",
            "TESTED": self.git("rev-parse", "HEAD^{tree}") if tested else "another",
            **settings,
        }
        script = self.root / "release" / "plan_release.sh"
        return subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)


def _outputs(done: subprocess.CompletedProcess[str]) -> dict[str, str]:
    assert done.returncode == 0, done.stderr
    return dict(line.split("=", 1) for line in done.stdout.splitlines())


def test_a_release_on_main_takes_the_build_of_its_source(tmp_path: Path) -> None:
    tree = Tree(tmp_path / "r", "1.2.3")
    said = _outputs(tree.plan("main", "wasiverse-v1.2.3", PUBLISH="true", WINDOWS_SERVICE="none"))
    assert (said["version"], said["build"], said["publish"]) == ("1.2.3", "77", "true")
    assert said["sign_windows"] == "false"
    signed = [row["platform"] for row in json.loads(said["signed"])["include"]]
    assert signed == ["macos-x86_64", "macos-aarch64"]
    assert len(json.loads(said["platforms"])["include"]) == 6


@pytest.mark.parametrize("service", ["", "None", "azure"])
def test_only_the_word_none_leaves_windows_unsigned(tmp_path: Path, service: str) -> None:
    tree = Tree(tmp_path / "r", "1.2.3")
    said = _outputs(tree.plan("main", "wasiverse-v1.2.3", WINDOWS_SERVICE=service))
    assert said["sign_windows"] == "true"
    assert len(json.loads(said["signed"])["include"]) == 4


def test_nothing_is_published_without_a_tag_or_the_owners_setting(tmp_path: Path) -> None:
    tree = Tree(tmp_path / "r", "1.2.3")
    assert _outputs(tree.plan("neither", None, PUBLISH="true"))["publish"] == "false"
    for setting in ("", "false", "True"):
        said = _outputs(tree.plan("main", "wasiverse-v1.2.3", PUBLISH=setting))
        assert said["publish"] == "false", setting


@pytest.mark.parametrize(
    ("version", "at", "tag", "tested", "fault"),
    [
        ("1.2.3", "main", "wasiverse-v1.2.4", True, "the tree's version is 1.2.3"),
        ("1.2.3", "dev", "wasiverse-v1.2.3", True, "is not on main"),
        ("1.2.3", "neither", "wasiverse-v1.2.3", True, "is not on main"),
        ("1.2.3-rc.1", "neither", "wasiverse-v1.2.3-rc.1", True, "is not on dev"),
        ("1.2.3", "main", "wasiverse-v1.2.3", False, "no "),
    ],
)
def test_a_tag_that_may_not_be_released_stops_at_once(
    tmp_path: Path, version: str, at: str, tag: str, tested: bool, fault: str
) -> None:
    done = Tree(tmp_path / "r", version).plan(at, tag, tested, PUBLISH="true")
    assert done.returncode != 0
    assert fault in done.stderr


def test_a_source_that_dev_never_held_is_not_released(tmp_path: Path) -> None:
    """main can move without dev, when its rules are off or passed by. The release still stops."""
    tree = Tree(tmp_path / "r", "1.2.3")
    tree.git("update-ref", "refs/remotes/origin/main", tree.commits["neither"])
    done = tree.plan("neither", "wasiverse-v1.2.3", PUBLISH="true")
    assert done.returncode != 0
    assert "dev never held the source of wasiverse-v1.2.3" in done.stderr


def test_a_release_that_is_out_is_not_made_again(tmp_path: Path) -> None:
    tree = Tree(tmp_path / "r", "1.2.3")
    done = tree.plan("main", "wasiverse-v1.2.3", PUBLISH="true", IS_OUT="1")
    assert done.returncode != 0
    assert "re-run the failed jobs of its own run" in done.stderr


def test_a_candidate_on_dev_is_tried_and_never_published(tmp_path: Path) -> None:
    """What PyPI and crates.io take cannot be taken back, so no setting lets a trial reach them."""
    tree = Tree(tmp_path / "r", "1.2.3-rc.1")
    said = _outputs(tree.plan("dev", "wasiverse-v1.2.3-rc.1", PUBLISH="true"))
    assert (said["build"], said["publish"]) == ("77", "false")


def _notes(version: str, *more: str) -> str:
    argv = [sys.executable, "-I", str(RELEASE / "release_notes.py")]
    argv += ["--repo", "o/r", "--version", version, *more]
    return subprocess.run(argv, capture_output=True, text=True, check=True).stdout


def test_the_notes_say_how_to_check_a_file_and_what_is_signed() -> None:
    notes = _notes("1.2.3")
    assert notes.startswith("wasiverse 1.2.3\n")
    assert (
        "gh attestation verify <file> --repo o/r"
        " --signer-workflow o/r/.github/workflows/release.yml"
        " --source-ref refs/tags/wasiverse-v1.2.3 --deny-self-hosted-runners\n"
    ) in notes
    assert "The Windows command is not signed" in notes
    assert "The Windows command is signed." in _notes("1.2.3", "--windows-signed")
    for line in (RELEASE / "known.md").read_text(encoding="utf-8").splitlines():
        assert line in notes
    assert "candidate" not in notes and "release candidate" in _notes("1.2.3-rc.1")


def test_the_site_deploys_a_release_tag_only_from_main(tmp_path: Path) -> None:
    """A tag the release refuses, being off main, deploys no site: its install lines would name a
    release that never comes. A hand run deploys the ref it is given."""
    try:
        import yaml
    except ImportError:
        absent("PyYAML is not installed", "WASIVERSE_REQUIRE_RELEASE_LINT")
    docs = yaml.safe_load((REPO_ROOT / ".github/workflows/docs.yml").read_text(encoding="utf-8"))
    deploy = docs["jobs"]["deploy"]
    assert deploy["needs"] == "build"
    assert deploy["if"] == (
        "github.repository == 'ClayGendron/wasiverse' && (startsWith(github.ref, "
        "'refs/tags/wasiverse-v') || github.event_name == 'workflow_dispatch')"
    )
    uses = [str(step.get("uses", "")).split("@")[0] for step in deploy["steps"]]
    (gate,) = (step for step in deploy["steps"] if "merge-base" in step.get("run", ""))
    assert gate["if"] == deploy["steps"][0]["if"] == "github.event_name != 'workflow_dispatch'"
    assert uses[0] == "actions/checkout" and deploy["steps"][0]["with"]["fetch-depth"] == 0
    assert deploy["steps"].index(gate) < uses.index("actions/configure-pages")
    tree = Tree(tmp_path / "r", "1.2.3")
    for at, passes in (("main", True), ("dev", False), ("neither", False)):
        sha = tree.commits[at]
        env = {"PATH": os.environ["PATH"], "GITHUB_SHA": sha, "TAG": "wasiverse-v1.2.3"}
        done = subprocess.run(["bash", "-c", gate["run"]], cwd=tree.root, env=env)
        assert (done.returncode == 0) == passes, at
