"""The watcher offers dev each new Wasmtime once, and finishes an offer that stopped halfway."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests._fixtures import REPO_ROOT

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the stand-in command is a script with a #! line"
)

# A `gh` that keeps what it was asked, and answers from the state the test gives it.
GH = """#!{python}
import json, os, sys
state = json.load(open("{state}"))
args = sys.argv[1:]
print(json.dumps(args), file=open("{calls}", "a"))
if args[:2] == ["pr", "list"]:
    print(state["asked"])
elif args[:2] == ["run", "list"]:
    print(state["runs"])
elif args[:2] == ["pr", "create"]:
    body = open(args[args.index("--body-file") + 1]).read()
    print(json.dumps(body), file=open("{body}", "w"))
    sys.exit(1 if state.get("refuses") else 0)
"""


class Watched:
    def __init__(self, root: Path) -> None:
        self.root, self.origin = root / "r", root / "origin.git"
        (self.root / "release").mkdir(parents=True)
        shutil.copy(REPO_ROOT / "release" / "wasmtime_pr.sh", self.root / "release")
        for name, body in {
            "wasmtime_watch.py": 'print("60.0.1")\n',
            "wasmtime_update.py": 'import sys; open("engine", "w").write(sys.argv[1])\n',
            "set_version.py": (
                'import sys\nopen("Cargo.toml", "w").write(f\'version = "{sys.argv[1]}"\\n\')\n'
            ),
        }.items():
            (self.root / "release" / name).write_text(body)
        (self.root / "Cargo.toml").write_text('version = "1.2.3"\n')
        (self.root / "engine").write_text("60.0.0")
        self.bin = root / "bin"
        self.bin.mkdir()
        self.calls = root / "calls"
        self.state = root / "state.json"
        gh = self.bin / "gh"
        self.body = root / "body"
        given = {"state": self.state, "calls": self.calls, "body": self.body}
        gh.write_text(GH.format(python=sys.executable, **given))
        gh.chmod(0o755)
        subprocess.run(["git", "init", "-q", "--bare", str(self.origin)], check=True)
        self.git("init", "-q", "-b", "dev")
        self.git("remote", "add", "origin", str(self.origin))
        self.git("add", "-A")
        self.git("commit", "-qm", "dev")
        self.git("push", "-q", "origin", "dev")
        self.git("push", "-q", "origin", "dev:refs/tags/wasiverse-v1.2.3")

    def git(self, *args: str) -> str:
        who = ("-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false")
        done = subprocess.run(
            ["git", *who, *args], cwd=self.root, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    def offered(self, what: str) -> str:
        """What GitHub holds of the branch."""
        done = subprocess.run(
            ["git", "-C", str(self.origin), "show", f"wasmtime-60.0.1{what}"],
            check=True,
            capture_output=True,
            text=True,
        )
        return done.stdout.strip()

    def run(self, *args: str, **state: object) -> subprocess.CompletedProcess[str]:
        self.calls.write_text("")
        known = {"asked": 0, "runs": 0}
        self.state.write_text(json.dumps(known | state))
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_REPOSITORY": "o/r",
            "GITHUB_REPOSITORY_OWNER": "o",
            "PUSH_TO": str(self.origin),
            "HOME": str(self.root),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        argv = ["bash", str(self.root / "release" / "wasmtime_pr.sh"), *args]
        return subprocess.run(argv, env=env, capture_output=True, text=True)

    def asked(self) -> list[list[str]]:
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def started(self) -> list[str]:
        return [call[2] for call in self.asked() if call[:2] == ["workflow", "run"]]


def test_a_new_wasmtime_is_named_until_the_owner_was_asked(tmp_path: Path) -> None:
    watched = Watched(tmp_path)
    assert watched.run("look").stdout == "60.0.1\n"
    assert watched.run("look", asked=1).stdout == ""


def test_an_offer_moves_the_workspace_and_starts_its_build(tmp_path: Path) -> None:
    watched = Watched(tmp_path)
    done = watched.run("open", "60.0.1")
    assert done.returncode == 0, done.stderr
    assert watched.offered(":engine") == "60.0.1"
    # 1.2.3 is out, so the offer is the next one.
    assert watched.offered(":Cargo.toml") == 'version = "1.2.4"'
    assert watched.started() == ["build.yml", "upstream.yml"]
    (create,) = (call for call in watched.asked() if call[:2] == ["pr", "create"])
    assert create[create.index("--base") + 1] == "dev"
    assert create[create.index("--head") + 1] == "wasmtime-60.0.1"


def test_an_offer_says_how_its_own_checks_are_started(tmp_path: Path) -> None:
    """GitHub counts no build that a workflow started, and holds the checks of a pull request that
    a workflow opened until somebody starts them."""
    watched = Watched(tmp_path)
    assert watched.run("open", "60.0.1").returncode == 0
    said = " ".join(json.loads(watched.body.read_text()).split())
    assert "Approve workflows to run" in said
    # Started sooner, the check finds no finished build, and builds everything a second time.
    assert said.index("When it passes") < said.index("Approve workflows to run")


def test_a_version_that_is_not_out_is_kept(tmp_path: Path) -> None:
    watched = Watched(tmp_path)
    watched.git("push", "-q", "origin", ":refs/tags/wasiverse-v1.2.3")
    assert watched.run("open", "60.0.1").returncode == 0
    assert watched.offered(":Cargo.toml") == 'version = "1.2.3"'


def test_an_offer_that_stopped_halfway_is_finished(tmp_path: Path) -> None:
    """GitHub can refuse the pull request after the branch is there and its build has started."""
    watched = Watched(tmp_path)
    assert watched.run("open", "60.0.1", refuses=True).returncode != 0
    pushed = watched.offered("")
    watched.git("switch", "-q", "dev")
    watched.git("branch", "-D", "wasmtime-60.0.1")
    assert watched.run("look").stdout == "60.0.1\n"
    done = watched.run("open", "60.0.1", runs=1)
    assert done.returncode == 0, done.stderr
    assert watched.offered("") == pushed
    assert watched.started() == []
    assert [call[:2] for call in watched.asked()][-1] == ["pr", "create"]
