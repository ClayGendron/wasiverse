"""A program cannot change the standard library it runs on: a write, a removal, a rename or a
link at the library's zip or its folder is refused, by its own path or one spelled another way;
the store's zip is unchanged, the caller's root holds no copy of it and no link a program
planted, and the next run on the same root imports from the library as before."""

from __future__ import annotations

import hashlib
from pathlib import Path

import wasiverse

from tests_wasiverse._fixtures import TEST_ARTIFACTS_DIR, _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

ATTEMPTS = """
import os, sys
ZIP = next(p for p in sys.path if p.endswith('.zip'))
LIB = os.path.dirname(ZIP)
DOTTED = LIB.replace('/usr/local/lib', '/usr/./local/lib')

def rewrite():
    with open(ZIP, 'r+b') as f:
        f.seek(1000)
        f.write(b'X' * 64)

steps = [
    ('rewrite the zip', rewrite),
    ('remove the zip', lambda: os.remove(ZIP)),
    ('make a folder in the zip\\'s place', lambda: os.makedirs(ZIP + '/x')),
    ('rename the folder', lambda: os.rename(LIB, '/usr/local/old')),
    ('rename the folder, spelled with a dot', lambda: os.rename(DOTTED, '/usr/./local/old')),
    ('link in the folder\\'s place', lambda: os.symlink('../../../outside', DOTTED)),
    ('link in the zip\\'s place', lambda: os.symlink('../../../../outside/t', DOTTED + '/x.zip')),
]
for name, step in steps:
    try:
        step()
        print(name, 'done')
    except OSError as e:
        print(name, 'refused', e.errno)
print(os.listdir(LIB) == [os.path.basename(ZIP)])
"""


def test_the_programs_attempts_on_its_library_are_refused_and_change_nothing(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    store_zip = TEST_ARTIFACTS_DIR / "python-stdlib.zip"
    before = hashlib.sha256(store_zip.read_bytes()).hexdigest()
    done = wasiverse.run("python", ["-c", ATTEMPTS], root=str(root))
    assert done.exit_code == 0, done
    lines = done.stdout.decode().splitlines()
    assert lines[-1] == "True", done
    assert [line.rsplit(" ", 2)[-2:] for line in lines[:-1]] == [["refused", "63"]] * 7, lines
    assert hashlib.sha256(store_zip.read_bytes()).hexdigest() == before
    assert not any(p.is_symlink() or p.suffix == ".zip" for p in root.rglob("*"))
    assert list(outside.iterdir()) == []
    after = wasiverse.run("python", ["-c", "import json, csv; print('ok')"], root=str(root))
    assert (after.exit_code, after.stdout) == (0, b"ok\n"), after
