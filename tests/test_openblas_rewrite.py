"""OpenBLAS declares its LAPACK subroutines `int` in some files and `void` in others. WebAssembly
traps a call whose two sides disagree, so the build makes every one `void`. The rewrite here runs on
a small tree with one of each shape it must change, and some it must leave alone."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from tests._fixtures import REPO_ROOT

SCRIPT = REPO_ROOT / "scripts" / "openblas_make_void.py"
OLD = 1_000_000_000

SUBROUTINE = """\
/* Subroutine */ int dgetx_(integer *n, integer *info)
{
    extern /* Subroutine */ int xerbla_(char *, integer *);
    extern integer ilaenv_(integer *);
    extern int stranger_(integer *);
    if (*n < 0) {
\txerbla_("DGETX", &i__1);
\treturn 0;
    }
    return 0;
} /* dgetx_ */

int counted_(integer *n)
{
    return 0;
} /* counted_ */
"""
XERBLA = """\
int __xerbla(char *message, blasint *info, blasint length) {
  return openblas_xerbla_dispatch(message, info, length);
}
int BLASFUNC(xerbla)(char *, blasint *, blasint)
int BLASFUNC(xerbla)(char *message, blasint *info, blasint length) {
  return openblas_xerbla_dispatch(message, info, length);
}
"""
TREE = {
    "lapack-netlib/SRC/dgetx.c": SUBROUTINE,
    "interface/lapack/getrf.c": (
        "int NAME(blasint *M)\n{\n  return 0;\n}\nint helper(void)\n{\n  return 0;\n}\n"
    ),
    "common_interface.h": (
        "int BLASFUNC(xerbla)(char *);\nint BLASFUNC(dgetrf)(blasint *);\n"
        "int BLASFUNC(daxpy)(blasint *);\n"
    ),
    "driver/others/xerbla.c": XERBLA,
    "untouched.c": "int main(void) { return 0; }\n",
}


def rewritten(tmp_path: Path, tree: dict[str, str]) -> subprocess.CompletedProcess[str]:
    for rel, text in tree.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        os.utime(path, (OLD, OLD))
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), str(tmp_path)], capture_output=True, text=True
    )


def test_every_subroutine_returns_void_and_nothing_else_changes(tmp_path: Path) -> None:
    done = rewritten(tmp_path, TREE)
    assert done.returncode == 0, done.stderr
    assert (
        (tmp_path / "lapack-netlib/SRC/dgetx.c").read_text()
        == """\
/* Subroutine */ void dgetx_(integer *n, integer *info)
{
    extern /* Subroutine */ void xerbla_(char *, integer *, ftnlen);
    extern integer ilaenv_(integer *);
    extern int stranger_(integer *);
    if (*n < 0) {
\txerbla_("DGETX", &i__1, (ftnlen)5);
\treturn;
    }
    return;
} /* dgetx_ */

int counted_(integer *n)
{
    return 0;
} /* counted_ */
"""
    )
    assert (tmp_path / "interface/lapack/getrf.c").read_text() == (
        "void NAME(blasint *M)\n{\n  return;\n}\nint helper(void)\n{\n  return 0;\n}\n"
    )
    assert (tmp_path / "common_interface.h").read_text() == (
        "void BLASFUNC(xerbla)(char *);\nvoid BLASFUNC(dgetrf)(blasint *);\n"
        "int BLASFUNC(daxpy)(blasint *);\n"
    )
    assert "return openblas" not in (tmp_path / "driver/others/xerbla.c").read_text()
    assert (tmp_path / "untouched.c").read_text() == TREE["untouched.c"]


def test_a_changed_file_keeps_its_date(tmp_path: Path) -> None:
    """make would otherwise rebuild what it finds newer, in an order the clock decides."""
    assert rewritten(tmp_path, TREE).returncode == 0
    dates = {rel: (tmp_path / rel).stat().st_mtime for rel in TREE}
    assert dates == dict.fromkeys(TREE, OLD)


def test_a_rule_that_finds_nothing_stops_the_build(tmp_path: Path) -> None:
    """A newer OpenBLAS may write its sources another way. The build then stops, where a rewrite
    that did half its work would trap in a user's program."""
    tree = {**TREE, "common_interface.h": "int BLASFUNC(daxpy)(blasint *);\n"}
    done = rewritten(tmp_path, tree)
    assert done.returncode == 1
    assert done.stderr == "R4 changed nothing: OpenBLAS's sources have another shape now\n"
