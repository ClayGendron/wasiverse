"""Every skip a check can raise gives a host's reason, or goes through `absent`."""

from __future__ import annotations

import ast
from pathlib import Path

from tests._skips import HOST_REASONS

HERE = Path(__file__).resolve().parent

# Plain skips kept on purpose. Every job that runs strict builds a wheel made for tests and,
# where it builds the programs, the command, so a strict run fails if one goes missing.
EVERY_STRICT_JOB_HAS = {
    "test_ending_words.py": ["the wheel was built without the x feature"],
    "test_release_signing.py": ["this tree has no built command under target/"],
    "test_test_catalog_modules.py": ["the wheel was built without the x feature"],
    "test_wheel.py": ["no wasiverse wheel under build/wheels/ and $x is not set"],
}
# A host's reason written with a value in it, which the check reads as `x`.
WRITTEN_WITH_A_VALUE = {"test_install_sh.py": ["x is absent"]}


def _text(node: ast.expr | None) -> str | None:
    """A reason written in place, with a stand-in for each value an f-string fills in."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = [_text(v) if isinstance(v, ast.Constant) else "x" for v in node.values]
        return "".join(p or "" for p in parts)
    return None


def _is_pytest(node: ast.expr, name: str) -> bool:
    return isinstance(node, ast.Attribute) and node.attr == name and "pytest" in ast.unparse(node)


def bare_skips(source: str) -> list[tuple[int, str]]:
    """Each skip in `source` whose reason a strict run would refuse: one that is not written in
    place, or that no host reason matches. A skip raised by `absent` is not written with
    `pytest.skip` and so is not here."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        if _is_pytest(node.func, "skip"):
            given = node.args[0] if node.args else None
            reasons = [k.value for k in node.keywords if k.arg in ("reason", "msg")]
            reason = _text(given if given is not None else (reasons[0] if reasons else None))
        elif _is_pytest(node.func, "skipif"):
            reasons = [k.value for k in node.keywords if k.arg == "reason"]
            reason = _text(reasons[0] if reasons else None)
        else:
            continue
        if reason is None or not any(p.fullmatch(reason) for p in HOST_REASONS):
            found.append((node.lineno, reason or "a reason not written in place"))
    return found


def test_a_skip_for_something_absent_is_seen_and_a_hosts_is_not() -> None:
    assert bare_skips('import pytest\npytest.skip("the addon is absent")\n') == [
        (2, "the addon is absent")
    ]
    assert bare_skips("import pytest\npytest.skip(why)\n") == [(2, "a reason not written in place")]
    assert bare_skips('import pytest\npytest.skip("git is not installed")\n') == []
    marked = 'import pytest\nm = pytest.mark.skipif(sys.platform == "x", reason="needs fork")\n'
    assert bare_skips(marked) == []
    assert bare_skips(marked.replace("needs fork", "no guests")) == [(2, "no guests")]


def test_no_check_skips_for_something_absent_without_saying_which_switch_covers_it() -> None:
    """A whole-suite gate fails a skip that is not a host's. So a check that skips because a
    program, an addon, or a tool is missing raises it through `absent`, which names the switch a
    job sets to say whether it has that thing. A bare skip would pass here and fail the gate."""
    found = {}
    for path in sorted(HERE.rglob("*.py")):
        name = path.relative_to(HERE).as_posix()
        if "suites/" in name or path.name in ("_skips.py", Path(__file__).name):
            continue
        skips = [reason for _, reason in bare_skips(path.read_text(encoding="utf-8"))]
        if skips:
            found[name] = skips
    assert found == EVERY_STRICT_JOB_HAS | WRITTEN_WITH_A_VALUE
