"""Name the run that built and tested a source tree, so its files can be used again.

    python3 -I release/tested_build.py --repo <owner>/<repo> --tree <tree SHA> [--required]

`build.yml` uploads an artifact named `tested-<tree>` once every check of a run has passed. The
name is git's own hash of the whole source, so a pull request, its merge, and the release share
one build when their source is the same. Only a run of `build.yml` in this repository, finished
without a fault, counts; a fork's run may upload a file of any name. The run must also have started
from that same source: a build runs the code of its own source, which could upload a file named for
another. The newest such run's id is printed, or an empty line where there is none, which
`--required` makes a fault. GitHub is asked through `gh`. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

WORKFLOW = ".github/workflows/build.yml"
EVENTS = ("pull_request", "push", "workflow_dispatch")


def ask(address: str) -> dict[str, Any]:
    done = subprocess.run(["gh", "api", address], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        sys.exit(f"ERROR: GitHub did not answer {address}: {done.stderr.strip()}")
    answer: dict[str, Any] = json.loads(done.stdout)
    return answer


def find(repo: str, tree: str) -> int | None:
    listed = ask(f"repos/{repo}/actions/artifacts?name=tested-{tree}&per_page=100")["artifacts"]
    for artifact in sorted(listed, key=lambda a: str(a["created_at"]), reverse=True):
        made_by = artifact["workflow_run"]
        if artifact["expired"] or made_by["head_repository_id"] != made_by["repository_id"]:
            continue
        run = ask(f"repos/{repo}/actions/runs/{made_by['id']}")
        passed = run["status"] == "completed" and run["conclusion"] == "success"
        ours = run["path"] == WORKFLOW and run["event"] in EVENTS
        if passed and ours and run["head_commit"]["tree_id"] == tree:
            return int(made_by["id"])
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", required=True)
    parser.add_argument("--tree", required=True)
    parser.add_argument("--required", action="store_true")
    ns = parser.parse_args()
    run = find(ns.repo, ns.tree)
    if run is None and ns.required:
        sys.exit(f"ERROR: no finished run of {WORKFLOW} tested the source tree {ns.tree}")
    print(run or "")


if __name__ == "__main__":
    main()
