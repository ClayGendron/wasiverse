"""A process that has as many files open as it may is told so, and goes on once some are closed."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import wasiverse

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


# The first call of a process opens files that later ones do not. Each is made in a process of its
# own, forked before any engine starts, with ever fewer files left to open.
FIRST_CALLS = """
import json, os, resource, sys
import wasiverse, wasiverse._native

saved = sys.argv[1]
CALLS = {
    "python": lambda: wasiverse.run("python", ["-c", "pass"]),
    "js": lambda: wasiverse.run("js", ["-e", ""]),
    "perl": lambda: wasiverse.run("perl", ["-e", "1"]),
    "jq": lambda: wasiverse.run("jq", ["-n", "1"]),
    "private root": lambda: wasiverse.run("jq", ["-n", "1"], root=True),
    "session": lambda: wasiverse.open_session("python").close(),
    "packages": lambda: wasiverse.packages("python"),
    "snapshot": lambda: wasiverse.Snapshot.load(saved),
}
hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
resource.setrlimit(resource.RLIMIT_NOFILE, (200, hard))
told = []
for name, call in CALLS.items():
    for left in range(16):
        answer, answers = os.pipe()
        if os.fork() == 0:
            filled = []
            try:
                while True:
                    filled.append(os.dup(0))
            except OSError:
                pass
            for _ in range(left):
                os.close(filled.pop())
            try:
                done = call()
                said = ["stopped", False, done.stopped] if getattr(done, "stopped", None) else None
            except BaseException as e:
                said = [type(e).__name__, isinstance(e, OSError), str(e)]
            os.write(answers, json.dumps(said).encode())
            os._exit(0)
        os.close(answers)
        with os.fdopen(answer, "rb") as f:
            said = json.loads(f.read())
        os.wait()
        if said:
            told.append([name, left, *said])
print(json.dumps(told))
"""


@pytest.mark.skipif(sys.platform == "darwin", reason="a forked copy of a Mac's Python may not run")
def test_the_first_call_of_a_process_with_no_file_free_is_an_oserror(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    """Whatever a call opens first, it names the want of files, and leaves no private root."""
    saved = tmp_path / "saved"
    wasiverse.make_snapshot("python", "x = 1").save(saved)
    for program in (["python", "-c", ""], ["js", "-e", ""], ["perl", "-e", "1"], ["jq", "-n", "1"]):
        assert wasiverse.run(program[0], program[1:]).exit_code == 0
    temp = tmp_path / "temp"
    temp.mkdir()
    done = subprocess.run(
        [sys.executable, "-c", FIRST_CALLS, str(saved)],
        env={**os.environ, "TMPDIR": str(temp)},
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert done.returncode == 0, done.stderr
    told = json.loads(done.stdout)
    names = {name for name, *_ in told}
    assert len(names) == 8, names
    assert [t for t in told if not t[3]] == []
    assert [t for t in told if not re.search("files open|open files", t[4])] == []
    assert [entry.name for entry in temp.iterdir() if not (entry / "lock").exists()] == []
