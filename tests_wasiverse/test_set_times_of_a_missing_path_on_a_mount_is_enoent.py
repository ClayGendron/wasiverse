"""`os.utime` of a path a writable mount does not hold raises FileNotFoundError, as a granted
folder does, after one question to the mount's provider, and the provider holds no new file."""

from __future__ import annotations

import json
from pathlib import Path

import wasiverse
from wasiverse import Grant, Mount

from tests_wasiverse._embedding_cases import MemoryProvider
from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

SET_TIMES = r"""
import _host, errno, json, os, sys
out = {}
for where in sys.argv[1:]:
    before = int(_host.call(b"total"))
    try:
        os.utime(where + "/missing.txt", (1, 2))
        value = None
    except OSError as e:
        value = [type(e).__name__, errno.errorcode[e.errno]]
    out[where] = [value, int(_host.call(b"total")) - before]
print(json.dumps(out))
"""


def test_set_times_of_a_missing_path_on_a_mount_answers_as_a_grant(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    provider = MemoryProvider()
    tree = dict(provider.tree)
    done = wasiverse.run(
        "python",
        ["-c", SET_TIMES, "/work", "/granted"],
        mounts=[Mount(provider, "/work", writable=True)],
        grants=[Grant(tmp_path, "/granted", writable=True)],
        on_host_call=lambda frame: str(provider.total()).encode(),
    )
    assert (done.exit_code, done.stderr) == (0, b""), done
    assert json.loads(done.stdout) == {
        "/work": [["FileNotFoundError", "ENOENT"], 1],
        "/granted": [["FileNotFoundError", "ENOENT"], 0],
    }
    assert provider.tree == tree
    assert list(tmp_path.iterdir()) == []
