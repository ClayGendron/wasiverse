"""Parity map coverage, full public API signature lock, and structural/zero-clock hygiene tests."""

from __future__ import annotations

import ast
import dataclasses
import enum
import importlib.metadata
import inspect
import json
import re
import tomllib
from pathlib import Path
from typing import Any

import wasiverse
import wasiverse.tools as wv_tools
from wasiverse._types import _UNSET

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = Path(__file__).resolve().parent
PYTHON_PKG_DIR = REPO_ROOT / "python" / "wasiverse"


def _accepted_checks() -> dict[str, object]:
    accepted_path = REPO_ROOT.joinpath("context", "progress", "accepted.json")
    data = json.loads(accepted_path.read_text(encoding="utf-8"))
    checks = data["checks"]
    assert isinstance(checks, dict)
    return checks


def _count_executable_tests(path: Path) -> int:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".py":
        tree = ast.parse(text, filename=str(path))
        return sum(
            1
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
        )
    if path.suffix == ".rs":
        return len(re.findall(r"#\[(?:tokio::)?test\b", text))
    return 0


def _load_legacy_parity_module() -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "run_legacy_parity", TESTS_DIR / "run_legacy_parity.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_parity_map_covers_every_accepted_check_with_closed_categories() -> None:
    run_legacy_parity = _load_legacy_parity_module()

    parity_data = tomllib.loads((TESTS_DIR / "parity_map.toml").read_text(encoding="utf-8"))
    closed = set(parity_data["meta"]["closed_categories"])
    assert closed == {
        "ported",
        "legacy_runner_internal",
        "upstream_release_tier",
        "build_recipe_only",
    }
    mappings = parity_data["mappings"]
    assert mappings

    seen_keys: set[tuple[str, str]] = set()
    for entry in mappings:
        cat = entry["category"]
        assert cat in closed, f"unknown parity category {cat!r}"
        has_node, has_prefix = "node" in entry, "prefix" in entry
        assert has_node ^ has_prefix, f"rule must define exactly one of node or prefix: {entry}"
        selector = ("node", entry["node"]) if has_node else ("prefix", entry["prefix"])
        assert selector not in seen_keys, f"duplicate selector {selector}"
        seen_keys.add(selector)
        assert entry.get("reason", "").strip(), f"missing reason for {selector}"
        if cat == "ported":
            targets = entry.get("targets", [])
            assert targets, f"ported mapping {selector} must name target test file(s)"
            for rel in targets:
                target_path = REPO_ROOT / rel
                assert target_path.is_file(), f"missing ported target file {rel}"
                assert _count_executable_tests(target_path) > 0, (
                    f"ported target {rel} contains no executable tests"
                )

    checks = _accepted_checks()
    assert len(checks) >= 2400

    rule_hits: list[int] = [0] * len(mappings)
    resolved_cat: dict[str, str] = {}
    unmapped: list[str] = []
    for key in sorted(checks):
        exact = [i for i, m in enumerate(mappings) if m.get("node") == key]
        if len(exact) > 1:
            unmapped.append(f"{key} (matched {len(exact)} exact rules)")
            continue
        if len(exact) == 1:
            rule_hits[exact[0]] += 1
            resolved_cat[key] = mappings[exact[0]]["category"]
            continue
        pref = [i for i, m in enumerate(mappings) if "prefix" in m and key.startswith(m["prefix"])]
        if not pref:
            unmapped.append(f"{key} (matched 0 rules)")
            continue
        # Longest prefix wins; ties must not exist.
        max_len = max(len(mappings[i]["prefix"]) for i in pref)
        best = [i for i in pref if len(mappings[i]["prefix"]) == max_len]
        if len(best) != 1:
            unmapped.append(f"{key} (ambiguous longest prefix: {best})")
            continue
        rule_hits[best[0]] += 1
        resolved_cat[key] = mappings[best[0]]["category"]
    assert not unmapped, f"unmapped or ambiguously mapped checks: {unmapped[:10]}"

    dead = [mappings[i] for i, hits in enumerate(rule_hits) if hits == 0]
    assert not dead, f"dead parity_map.toml rules matching zero accepted checks: {dead[:5]}"

    # Every ported check in the 8 unmodified v1.2/v1.4 files must be selected by a legacy-* shard.
    all_legacy_files = {
        f for files in run_legacy_parity.LEGACY_V12_V14_SHARD_FILES.values() for f in files
    }
    shard_selected: set[str] = set()
    for shard_name in run_legacy_parity.LEGACY_V12_V14_SHARD_FILES:
        nodes = run_legacy_parity.legacy_shard_nodes(shard_name)
        assert nodes, f"legacy shard {shard_name} selected zero checks"
        shard_selected.update(nodes)
    expected_runnable = {
        k
        for k, cat in resolved_cat.items()
        if cat == "ported" and any(k.startswith(f"{f}::") for f in all_legacy_files)
    }
    assert shard_selected == expected_runnable
    assert len(shard_selected) >= 428

    # Fast CI parity slice must cover every runnable legacy file and never include excluded checks.
    ex_nodes, ex_prefixes = run_legacy_parity.legacy_excluded_matchers()
    fast_files = {n.split("::", 1)[0] for n in run_legacy_parity.FAST_LEGACY_NODES}
    assert all_legacy_files <= fast_files
    for node in run_legacy_parity.FAST_LEGACY_NODES:
        assert node in checks, f"FAST_LEGACY_NODES entry not in accepted.json: {node}"
        assert node not in ex_nodes and not any(node.startswith(p) for p in ex_prefixes), (
            f"FAST_LEGACY_NODES includes excluded check: {node}"
        )

    stage2_shards = run_legacy_parity.list_upstream_shards()
    assert "upstream-meta" in stage2_shards
    for shard_name in run_legacy_parity.LEGACY_V12_V14_SHARD_FILES:
        assert shard_name in stage2_shards


def test_no_excused_row_of_a_legacy_shard_is_stale() -> None:
    """Each shard that runs checks by name leaves out only accepted checks: every row of the
    map for its files names one."""
    run_legacy_parity = _load_legacy_parity_module()
    for shard_name in run_legacy_parity.LEGACY_V12_V14_SHARD_FILES:
        excused, stale = run_legacy_parity.legacy_shard_excused(shard_name)
        assert stale == [], f"{shard_name}: rows that name no accepted check: {stale}"
        assert not set(excused) & set(run_legacy_parity.legacy_shard_nodes(shard_name))


def test_an_excused_check_is_named_and_a_stale_row_fails(monkeypatch: Any) -> None:
    """A run of whole files deselects every excused check by name with pytest's own option,
    names the ones in its own selection, and records each row that names no collected check,
    for which the run fails; a legacy shard records a row that names no accepted check."""
    run_legacy_parity = _load_legacy_parity_module()
    file = "tests/checks/test_v1_3_rust.py"
    here, elsewhere, gone = f"{file}::test_here", f"{file}::test_elsewhere", f"{file}::test_gone"
    old = "tests/checks/test_v1_4_results.py::test_no_such_accepted_check"
    prefix = f"{file}::test_by_prefix["
    monkeypatch.setattr(
        run_legacy_parity,
        "legacy_excluded_matchers",
        lambda: (frozenset({here, elsewhere, gone, old}), (prefix,)),
    )
    asked: list[list[str]] = []

    def collected(pytest_args: Any) -> set[str]:
        asked.append(list(pytest_args))
        if "--shard=s" in pytest_args:  # the shard's own selection holds one excused check
            return {here, f"{file}::test_kept"}
        # By name: one name that is not found lists nothing, as pytest does.
        return set() if gone in pytest_args else set(pytest_args)

    monkeypatch.setattr(run_legacy_parity, "_collected", collected)
    files = run_legacy_parity.UPSTREAM_RELEASE_FILES
    deselect, left_out, stale = run_legacy_parity.whole_file_excused(files, ["--shard=s"])
    assert deselect == [f"--deselect={n}" for n in sorted([here, elsewhere, gone])]
    assert left_out == [here]
    assert stale[0] == gone and stale[1].startswith(f"{prefix} (a row by prefix")
    names = sorted([here, elsewhere, gone])
    assert asked == [names, *([n] for n in names), ["--shard=s", *files]]

    lines: list[str] = []
    run_legacy_parity._say_excused(left_out, stale, lines.append)
    assert lines[:2] == ["excused by the parity map: 1", f"EXCUSED {here}"]
    assert len(lines) == 4 and all(line.startswith("EXCUSED-MISSING ") for line in lines[2:])

    assert run_legacy_parity.legacy_shard_excused("legacy-v14-core")[1] == [old]


def test_no_excused_row_of_the_whole_file_runs_is_by_prefix() -> None:
    """A run of whole files looks each excused check up by name, so the map's rows for those
    files are rows by check."""
    run_legacy_parity = _load_legacy_parity_module()
    nodes, prefixes = run_legacy_parity.excused_rows(run_legacy_parity.UPSTREAM_RELEASE_FILES)
    assert nodes and prefixes == ()


def _format_default(val: Any) -> str:
    if val is _UNSET:
        return "<unset>"
    if val is inspect.Parameter.empty:
        return ""
    return repr(val)


def _format_signature(obj: Any) -> str:
    sig = inspect.signature(obj)
    parts: list[str] = []
    for p in sig.parameters.values():
        if p.name == "self":
            continue
        tok = p.name
        if p.kind == inspect.Parameter.VAR_POSITIONAL:
            tok = "*" + tok
        elif p.kind == inspect.Parameter.VAR_KEYWORD:
            tok = "**" + tok
        elif p.kind == inspect.Parameter.KEYWORD_ONLY:
            tok = f"kw:{tok}"
        if p.default is not inspect.Parameter.empty:
            tok = f"{tok}={_format_default(p.default)}"
        parts.append(tok)
    return "(" + ", ".join(parts) + ")"


def _render_symbol_lines(name: str, obj: Any) -> list[str]:
    if dataclasses.is_dataclass(obj) and isinstance(obj, type):
        frozen = "frozen" if obj.__dataclass_params__.frozen else "mutable"
        fields = [f.name for f in dataclasses.fields(obj) if not f.name.startswith("_")]
        return [f"  dataclass {name} ({frozen}): {', '.join(fields)}"]
    if isinstance(obj, type) and issubclass(obj, enum.Enum):
        members = ", ".join(f"{m.name}={int(m.value)}" for m in obj)
        return [f"  enum {name}({obj.__mro__[1].__name__}): {members}"]
    if isinstance(obj, type) and issubclass(obj, BaseException):
        return [f"  exception {name}({obj.__mro__[1].__name__})"]
    if isinstance(obj, type):
        lines = [f"  class {name}"]
        if not getattr(obj, "_is_protocol", False):
            lines.append(f"    __init__{_format_signature(obj.__init__)}")
        for mname in sorted(vars(obj)):
            if mname.startswith("_"):
                continue
            member = getattr(obj, mname)
            if callable(member):
                lines.append(f"    def {mname}{_format_signature(member)}")
        return lines
    if callable(obj):
        kind = "async def" if inspect.iscoroutinefunction(obj) else "def"
        return [f"  {kind} {name}{_format_signature(obj)}"]
    return [f"  const {name} = {obj!r}"]


def render_public_api_snapshot() -> str:
    """Render the exact locked public surface of `wasiverse` and `wasiverse.tools`."""
    lines: list[str] = ["module wasiverse", "exports:"]
    for name in sorted(wasiverse.__all__):
        lines.extend(_render_symbol_lines(name, getattr(wasiverse, name)))

    lines.append("stats_keys:")
    for k in sorted(wasiverse.stats().keys()):
        lines.append(f"  {k}")

    lines.append("module wasiverse.tools")
    for name in sorted(wv_tools.__all__):
        lines.extend(_render_symbol_lines(name, getattr(wv_tools, name)))

    # The distribution installs one command, the native `wasiverse` binary in its scripts folder,
    # and no Python entry point; `python -m wasiverse` runs that same binary.
    dist = importlib.metadata.distribution("wasiverse")
    lines.append("distribution wasiverse")
    entry_points = sorted(f"{ep.group}:{ep.name}" for ep in dist.entry_points)
    lines.append(f"  entry_points: {' '.join(entry_points) or '(none)'}")
    # The installer records the scripts folder relative to site-packages; the package's own files
    # and the metadata folder are the only other rows.
    commands = sorted(
        f.stem
        for f in dist.files or []
        if f.parts[0] != "wasiverse" and not f.parts[0].endswith(".dist-info")
    )
    lines.append(f"  commands: {' '.join(commands) or '(none)'}")
    return "\n".join(lines) + "\n"


def test_public_api_matches_snapshot() -> None:
    expected = (TESTS_DIR / "public_api.txt").read_text(encoding="utf-8")
    actual = render_public_api_snapshot()
    assert actual == expected, (
        "public API surface or callable signatures drifted from tests_wasiverse/public_api.txt"
    )


def test_python_package_structure_and_zero_wall_clock_test_rules() -> None:
    """Enforce size/function ceilings, isolated locks, no OS branches, and zero test sleeps."""
    for py_file in sorted(PYTHON_PKG_DIR.glob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        line_count = len(src.splitlines())
        assert line_count <= 1500, f"{py_file.name} has {line_count} lines (> 1500 ceiling)"
        tree = ast.parse(src, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.end_lineno is not None
                fn_len = node.end_lineno - node.lineno + 1
                assert fn_len <= 80, f"{py_file.name}:{node.lineno} {node.name} is {fn_len} lines"
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if (node.value.id, node.attr) in {
                    ("sys", "platform"),
                    ("os", "name"),
                    ("platform", "system"),
                }:
                    raise AssertionError(
                        f"forbidden OS branch {node.value.id}.{node.attr} in {py_file.name}"
                    )
        if py_file.name != "_process.py":
            for stmt in tree.body:
                if isinstance(stmt, (ast.Assign, ast.AnnAssign)) and stmt.value is not None:
                    for sub in ast.walk(stmt.value):
                        if (
                            isinstance(sub, ast.Call)
                            and isinstance(sub.func, ast.Attribute)
                            and isinstance(sub.func.value, ast.Name)
                            and sub.func.value.id == "threading"
                            and sub.func.attr
                            in {"Lock", "RLock", "Event", "Condition", "Semaphore"}
                        ):
                            msg = f"module-level threading.{sub.func.attr} in {py_file.name}"
                            raise AssertionError(msg)

    # Verify tests_wasiverse never calls time.sleep for wall-clock timing assertions.
    for test_file in sorted(TESTS_DIR.glob("test_*.py")):
        if test_file.name == "test_parity_map.py":
            continue
        src = test_file.read_text(encoding="utf-8")
        assert "time.sleep(" not in src, f"forbidden wall-clock time.sleep in {test_file.name}"
