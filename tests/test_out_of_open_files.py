"""A process that has as many files open as it may is told so, and goes on once some are closed."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from tests._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such limit")

# A run and an opening with ever fewer files left to open, then again with enough.
PROGRAM = """
import json, os, resource, sys
import wasiverse

folder = sys.argv[1]
grant = [wasiverse.Grant(folder, "/data")]
def run():
    assert wasiverse.run("python", ["-c", "pass"], grants=grant).exit_code == 0
def open_a_session():
    wasiverse.open_session("python", grants=grant).close()
for call in (run, open_a_session):
    call()
hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
resource.setrlimit(resource.RLIMIT_NOFILE, (200, hard))
raised = []
for left in range(12):
    for call in (run, open_a_session):
        filled = []
        try:
            while True:
                filled.append(os.dup(0))
        except OSError:
            pass
        for _ in range(left):
            os.close(filled.pop())
        try:
            call()
        except Exception as e:
            raised.append([type(e).__name__, isinstance(e, OSError), str(e)])
        for n in filled:
            os.close(n)
        call()
print(json.dumps(raised))
"""


def test_a_grant_that_cannot_be_opened_for_want_of_files_is_an_oserror(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    done = subprocess.run(
        [sys.executable, "-c", PROGRAM, str(tmp_path)], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    raised = json.loads(done.stdout)
    assert raised, "no call ran out of files, so this test shows nothing"
    assert all(is_an_oserror for _, is_an_oserror, _ in raised), raised
    assert any("files open" in told for *_, told in raised), raised
