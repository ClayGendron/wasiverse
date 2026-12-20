"""A Delaunay triangulation in the `python` program writes nothing to the folders it may write.

Matplotlib's qhull wrapper sends qhull's error messages to a file it opens by the name of the
null device. A sandbox has no device files, so that name would be an ordinary path in the
program's writable root. The program carries a change that sends the messages to a stream that
writes nowhere, and this test holds what a caller sees: after a triangulation that succeeds and
one that qhull refuses, the writable root and the writable grant hold exactly what they held
before, even when the root already has a `dev` folder.
"""

from __future__ import annotations

from pathlib import Path

import wasiverse

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready
from tests_wasiverse._python_program_cases import MPL_ENV, printed

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

IMPORT = "import matplotlib.tri as mtri\n"

# Four points on a line, which qhull refuses, then the corners of a square.
TRIANGULATE = """
try:
    mtri.Triangulation([0.0, 1.0, 2.0, 3.0], [0.0, 1.0, 2.0, 3.0])
except RuntimeError as e:
    print("collinear", str(e).split(":")[0])
print("good", mtri.Triangulation([0.0, 1.0, 0.0, 1.0], [0.0, 0.0, 1.0, 1.0]).triangles.shape)
"""


def listing(folder: Path) -> list[tuple[str, str, int]]:
    """Every path under `folder`, with its type and, for a file, its size."""
    out = []
    for p in sorted(folder.rglob("*")):
        kind = "link" if p.is_symlink() else "dir" if p.is_dir() else "file"
        size = p.lstat().st_size if kind == "file" else 0
        out.append((p.relative_to(folder).as_posix(), kind, size))
    return out


def test_a_triangulation_and_a_qhull_error_leave_the_writable_root_and_grant_as_they_were(
    artifacts_ready: Path, tmp_path: Path
) -> None:
    root = tmp_path / "root"
    (root / "dev").mkdir(parents=True)
    (root / "dev" / "keep").write_bytes(b"")
    cache = tmp_path / "mplconfig"
    cache.mkdir()
    folders = {"root": root, "/mplconfig": cache}
    with wasiverse.open_session(
        "python",
        root=str(root),
        grants=[wasiverse.Grant(str(cache), "/mplconfig", writable=True)],
        env=MPL_ENV,
    ) as session:
        printed(session.run(IMPORT))
        before = {name: listing(path) for name, path in folders.items()}
        assert before["/mplconfig"], "Matplotlib's import wrote no font cache: the grant is unused"
        assert printed(session.run(TRIANGULATE)) == (
            "collinear Error in qhull Delaunay triangulation calculation\ngood (2, 3)\n"
        )
        after = {name: listing(path) for name, path in folders.items()}
    changed = {
        name: sorted(set(after[name]) ^ set(before[name]))
        for name in folders
        if after[name] != before[name]
    }
    assert not changed, f"a writable folder changed: {changed}"
