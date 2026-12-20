"""Check the Node and npm that publish to npm, before anything is published.

    python3 -I release/check_npm_publisher.py

npm from 11.5.1 proves a run to the registry by the run's identity token, so the publish needs
no stored token. This passes only when `node --version` is the pinned Node, the one the
workflow's setup step installs; when `npm --version` is 11.5.1 or later; when no settings file is
named by NPM_CONFIG_USERCONFIG; and when nothing stands at ~/.npmrc, not even a broken link,
since a settings file there could name a token. It prints the two versions. Any other case exits
1 with one line naming the fault. The publish job and the job that rehearses it on every run with
runners both call this script. Standard library only.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# The Node the workflow's setup step installs, by its exact version.
NODE_VERSION = "24.24.0"
# The first npm that proves a run by its identity token.
FIRST_NPM = (11, 5, 1)
_NPM_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")


class Refused(Exception):
    """The Node or npm here cannot publish as the release must."""


def judge(node: str, npm: str, userconfig: str | None, home: Path) -> str:
    """The line to print, or Refused. `node` and `npm` are what each printed for `--version`,
    `userconfig` is NPM_CONFIG_USERCONFIG, and `home` is the home folder."""
    # A shell's `$(...)` drops the trailing newlines alone; so does this.
    node = node.rstrip("\r\n")
    npm = npm.rstrip("\r\n")
    if node != f"v{NODE_VERSION}":
        raise Refused(f"node is {node}, not the pinned one")
    found = _NPM_VERSION.fullmatch(npm)
    if found is None or tuple(int(n) for n in found.groups()) < FIRST_NPM:
        first = ".".join(map(str, FIRST_NPM))
        raise Refused(
            f"npm {npm} cannot publish by the run's identity; {first} is the first that can"
        )
    if userconfig:
        raise Refused(f"npm is pointed at a settings file, {userconfig}")
    if os.path.lexists(home / ".npmrc"):
        raise Refused("an ~/.npmrc stands before the publish")
    return f"node {node}, npm {npm}"


def _version(tool: str) -> str:
    found = shutil.which(tool)
    if found is None:
        raise Refused(f"{tool} is not on PATH")
    done = subprocess.run(
        [found, "--version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False
    )
    if done.returncode != 0:
        raise Refused(f"{tool} --version exited {done.returncode}: {done.stderr.strip()}")
    return done.stdout


def main() -> int:
    try:
        home = os.environ.get("HOME")
        if not home:
            raise Refused("HOME is not set, so there is no telling where npm reads its settings")
        line = judge(
            _version("node"), _version("npm"), os.environ.get("NPM_CONFIG_USERCONFIG"), Path(home)
        )
    except Refused as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
