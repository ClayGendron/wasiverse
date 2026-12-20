"""The release's gather: one verdict from every shard's hashed record.

    uv run python tests/harness/gather.py --records records [--out release-record]

reads `WASM_SHA256` (the build job's `wasm-sha256`), `SET_SUMS_SHA256` (its `set-sums-sha256`, the
set's own `SHA256SUMS`), `RECORD_BUILD_BUILD` (the SHA-256 the x86-64 rebuild handed on for the
build shard's record), `TIER` (the tier the decision job decided), `BUILD` (whether the decision
job ran the build shard: only where a run rebuilds the set from the pins), `PLAN` on a pull request
into dev (the (system, shard) pairs the decision job selected, as a JSON list of `system/shard`),
and `GITHUB_EVENT_NAME`, `GITHUB_REF_TYPE`, `GITHUB_REF` and `GITHUB_BASE_REF` as the runner sets
them (a step cannot override a `GITHUB_*` variable). Each shard's record is the one file of the
artifact its leg uploaded under its own name, `record-<system>-<shard>`, downloaded into its job's
folder; the build shard's, by id, into `rebuild-linux-x86-64/`. From those it derives again whether
this is a release run (a pushed tag, a run on main, or a pull request into main), which must have
judged the release tier. It collects the judge once at this commit and is red, one line per reason,
unless G1 to G7 hold. On a pull request into dev, G1 to G6 hold over the selected pairs, the rows
an acceptance needs a reason for are listed under GROWTH rather than red, and G7 is not evaluated.
After a merge into dev G1 to G6 are whole but for the build shard, which runs only where the pins
are compiled (its checks are not selected there, as the release tier's are not on a normal run); G7
is not evaluated, since that run makes the acceptance it would compare with, and the rows an
acceptance needs a reason for are listed too: the accept job clears each with the claim of a news
file, or refuses it. On both, an absent check a news file's claim retires is listed beside them;
one no claim retires stays red, as a lost pass does. Each listed row names the reason a news file's
claim gives (the news files at this commit), or `unclaimed`. The release pull request into main is
judged whole, with G7 in its own form, its rows that a claim of the news files or of the
release ledger gives a reason for listed as after a merge, and the rest red. It prints the
merged scoreboard, writes the merged record (with its own red lines, the event, and each shard's
commit and guards, which the acceptance from CI's record holds) and the job's summary, and writes
nothing to the progress history. It is the parallel judge's controller merge, across machines.

    uv run python tests/harness/gather.py --prove-set <set-sums-sha256> <wasm-sha256>
    uv run python tests/harness/gather.py --prove-set --tree-only

is a pushed tag's proof that it publishes what the release pull request judged, since its run
judges nothing again: the newest acceptance is a release pull request's, whole and clean, made on
the tagged commit's parent, and on these bytes (the set's own SHA256SUMS and python.wasm, each
hashed from the build's files); and the tagged commit adds that acceptance and nothing else. The
tree alone needs no compile, so the build job runs it before its own; it exits non-zero with one
line naming the first mismatch.
"""

from __future__ import annotations

import ast
import inspect
import json
import math
import os
import re
import subprocess
import sys
import textwrap
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

if __package__ in (None, ""):  # run as a script: the harness package lives one folder up
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from harness import budget, history, news, paths, scoreboard, shards  # noqa: E402

HEX64 = re.compile(r"[0-9a-f]{64}")
# The needs that may block a check in CI, each with the systems (as `expected_keys` names them)
# that lack it: local tooling (the oracle, the prior-art clones) and the claim G6 proves instead,
# everywhere; a host capability one system lacks by nature (Windows has no RLIMIT_NOFILE, and a
# Windows guest deletes a read-only file itself), there alone. Not "wasmtime cli": its
# check runs in the build shard, on the host that has it. A check may be blocked only by a need its
# own body names.
EVERYWHERE = frozenset({"build", "macos", "linux", "windows", "release"})
CI_NEEDS: dict[str, frozenset[str]] = {
    "oracle": EVERYWHERE,
    "prior-art clones": EVERYWHERE,
    "three systems": EVERYWHERE,
    "descriptor limit": frozenset({"windows"}),
    "read-only files": frozenset({"windows"}),
}

# The worst status first; `deselected` last, so a check run anywhere is never shown deselected.
ORDER = ("fail", "unrun", "blocked", "gap", "pass", "deselected")
UPSTREAM_SUITE = re.compile(re.escape(shards.UPSTREAM_FILE) + r"::test_upstream_suite\[(.+)\]$")
# The build record comes from the x86-64 rebuild, which compiles from the pins wherever a run
# rebuilds, and runs the build shard on its own tree.
JOB = {
    "build": "rebuild-linux-x86-64",
    "macos": "judge-macos",
    "linux": "judge-linux",
    "windows": "judge-windows",
    "release": "judge-release",
}
# A set the build job built in this run, as its `set-source` output names it.
BUILT = "built"


def expected_keys(
    plan: dict[str, shards.Shard],
    tier: str = "normal",
    selected: list[tuple[str, str]] | None = None,
    build: bool = True,
) -> list[tuple[str, str]]:
    """(system, shard) for every record the run hands on: each system's shards, and build when
    the run ran the build shard (`build`); the release shards only when the run judged the
    release tier. On a pull request, exactly the pairs its plan selected (`selected`), each one
    the plan runs on that system."""
    if selected is not None:
        return [k for k in selected if _in_plan(plan, k)]
    keys = [("build", "build")] if "build" in plan and build else []
    keys += [(s, name) for s in shards.OWN_SYSTEMS for name in shards.on(plan, s)]
    if tier == "release":
        keys += [("release", name) for name in shards.on(plan, "release")]
    return keys


def _in_plan(plan: dict[str, shards.Shard], key: tuple[str, str]) -> bool:
    system, name = key
    return name in plan and system in plan[name].systems


@dataclass
class Inputs:
    plan: dict[str, shards.Shard]
    records_dir: Path
    handed: dict[tuple[str, str], str]  # (system, shard) -> the SHA-256 its job handed on
    wasm_sha256: str
    set_sums_sha256: str  # the build's set's own SHA256SUMS
    wasmtime: str  # the version uv.lock names
    may_block: dict[str, frozenset[str]]  # goal check -> the CI needs its body names
    goal_nodes: list[str]  # the gather's own collection, goal checks
    unit_nodes: list[str]  # and unit tests
    groups: dict[str, str]  # upstream check -> group (shards.group_of)
    accepted: dict
    history_lines: list[str]
    gaps: set[str]
    judge_hash: str
    head: str
    tag: bool
    # The build job's `set-source`: "built", or "reused <key>", from what ran.
    set_source: str = BUILT
    repo: Path = paths.PROJECT
    tier: str = "normal"  # the tier the run's inputs job decided
    # A pushed tag, a run on main, or a pull request into main: the release tier must have run.
    release_run: bool = False
    release_checks: set[str] = field(default_factory=set)  # by the upstream files at this commit
    # The pairs a pull request's plan selected (PLAN); None on a run judged whole.
    selected: list[tuple[str, str]] | None = None
    # Whether the run ran the build shard (BUILD): only where it rebuilt the set from the pins.
    build: bool = True
    event: str = ""  # GITHUB_EVENT_NAME
    # G7's form for the event: whole, pull-request, post-merge or release-pull-request.
    g7: str = "whole"
    ref: str = ""  # GITHUB_REF
    base_ref: str = ""  # GITHUB_BASE_REF: a pull request's base, main on the release pull request
    claims: list[news.Claim] = field(default_factory=list)  # the news files' claims, for GROWTH
    # The fast tier's budget, the upstream checks' families and the specifications' Status lines:
    # each record's own fuel against its family's cap. None leaves the budget out.
    budget: tuple[budget.Budget, dict[str, str], dict[str, str]] | None = None


@dataclass
class Verdict:
    red: list[str] = field(default_factory=list)
    records: dict[tuple[str, str], dict] = field(default_factory=dict)
    merged: dict = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)
    # On a pull request and after a merge into dev: the rows an acceptance needs a reason for,
    # listed and not red, each with the claim kind and the check a news file's claim must name.
    growth: list[str] = field(default_factory=list)
    growth_keys: list[tuple[str, str]] = field(default_factory=list)

    def list_growth(self, row: str, kind: str, key: str) -> None:
        self.growth.append(row)
        self.growth_keys.append((kind, key))


def rise(claims: list[news.Claim], node: str) -> str:
    """What a rise in an upstream group's pass count is shown with. A rise needs no reason, as the
    ratchet and the acceptance hold, so this is never a verdict. Among the claims that name the
    count under `passes`, the first text that names the group: a `growth`, or a judge file's
    reason whose path names it (a claim's growth may be another row's); else the first such
    claim's number alone."""
    m = UPSTREAM_SUITE.match(node)
    group = m[1] if m else node
    named = [c for c in claims if any(news.names(e, node) for e in c.passes)]
    for c in named:
        texts = [c.growth] if group in c.growth else []
        texts += [r for f, r in c.judge.items() if group in f and r]
        if texts:
            return f"{c.spec}: {texts[0]}"
    return f"{named[0].spec}: names this count under passes" if named else "more, needing no claim"


def allowed(node: str, need, system: str, may_block: dict[str, frozenset[str]]) -> bool:
    """May this check be reported blocked by this need in this system's record (Decision 1)?"""
    if not isinstance(need, str):  # a list cannot be looked up
        return False
    return need in may_block.get(node, ()) and system in CI_NEEDS.get(need, ())


def _whole(x) -> bool:
    return type(x) is int and x >= 0


def _number(x) -> bool:
    """A metric value: an int, or a finite float. json reads NaN and Infinity, and the ratchet's
    `>` is false for NaN."""
    return type(x) is int or (type(x) is float and math.isfinite(x))


def _files(folder: Path) -> list[Path]:
    return sorted(p for p in folder.rglob("*") if p.is_file()) if folder.is_dir() else []


def gather(i: Inputs) -> Verdict:
    v = Verdict()
    red = v.red
    if i.tier not in scoreboard.TIERS:
        red.append(f"G1 TIER is {i.tier!r}, not normal or release")
    if i.release_run and i.tier != "release":
        red.append(
            "G1 a release run (a tag, a run on main or a pull request into main), and the release"
            " tier did not run"
        )
    normal = i.tier != "release"
    # A pull request into dev is judged on what its plan selected; the release pull request into
    # main, like every other event, is judged whole.
    release_pr = i.event == "pull_request" and i.base_ref == "main"
    pull_request = i.event == "pull_request" and not release_pr
    # Where an acceptance's reasons are the news files' (and, on the release pull request, the
    # release ledger's too), a row that needs one is listed, not red: the acceptance clears it
    # with its claim, or refuses it, named. A lost pass stays red everywhere.
    listed = pull_request or i.g7 in ("post-merge", "release-pull-request")
    # After a merge into dev a row no claim gives a reason for is listed too: the acceptance
    # records it unclaimed, and the release pull request's acceptance asks for its reason.
    post_merge = i.g7 == "post-merge"

    def claimed(kind: str, key: str) -> bool:
        """A row a news file's claim gives its reason for: listed on a pull request and after a
        merge; with no claim, listed (named `unclaimed`) on a pull request and after a merge into
        dev, and red on the release pull request, whose own rows need their claim."""
        return pull_request or post_merge or news.reason(i.claims, kind, key) is not None

    def retired(node: str) -> bool:
        """An absent check a news file's claim retires: the acceptance consumes the claim, so
        where the acceptance's reasons are the news files' the row is listed, not red."""
        return listed and news.reason(i.claims, "retired", node) is not None

    if pull_request and i.selected is None:
        red.append(
            "G1 a pull request, and the decision job's selected pairs (PLAN) were not handed on"
        )
    if release_pr and i.selected is not None:
        red.append("G1 PLAN was handed on to a release pull request, which is judged whole")
    elif not pull_request and i.selected is not None:
        red.append(f"G1 PLAN was handed on to a {i.event or 'local'} run, which is judged whole")
    for system, name in i.selected or ():
        if not _in_plan(i.plan, (system, name)):
            red.append(
                f"G1 {system}/{name}: selected, and the plan does not run {name} on {system}"
            )
    keys = expected_keys(i.plan, i.tier, i.selected, i.build)
    # What this run was asked to judge: the selected shards' goal checks, or the whole judge.
    selected_shards = {name for _, name in keys}
    # G1: every record, and only those, one to one, each under its own job's folder.
    handed = {k: i.handed.get(k, "") for k in keys}
    for (system, shard), sha in handed.items():
        if not HEX64.fullmatch(sha):
            where = record_path(Path(), system, shard).as_posix()
            red.append(f"G1 {system}/{shard}: no SHA-256 handed on (no {where})")
    shas = [s for s in handed.values() if s]
    if len(set(shas)) != len(shas):
        red.append("G1 one SHA-256 is handed on for two shards")
    if not HEX64.fullmatch(i.wasm_sha256):
        red.append("G1 the build job handed on no wasm-sha256")
    if not HEX64.fullmatch(i.set_sums_sha256):
        red.append("G1 the build job handed on no set-sums-sha256")
    found: dict[str, list[Path]] = {}
    for f in _files(i.records_dir):
        found.setdefault(paths.sha256_file(f), []).append(f)
    wanted = set(shas)
    for sha, fs in sorted(found.items()):
        if sha not in wanted:
            red += [
                f"G1 {f.relative_to(i.records_dir).as_posix()}: a file no job handed on" for f in fs
            ]
    for (system, shard), sha in handed.items():
        fs = found.get(sha, []) if sha else []
        folder = i.records_dir / JOB[system]
        if len(fs) != 1:
            red.append(f"G1 {system}/{shard}: {len(fs)} files carry its SHA-256, not one")
            continue
        if not fs[0].is_relative_to(folder):
            red.append(f"G1 {system}/{shard}: its record is not under {JOB[system]}/")
            continue
        try:
            v.records[(system, shard)] = json.loads(fs[0].read_text())
        except (OSError, ValueError) as e:
            red.append(f"G1 {system}/{shard}: not a run record ({e})")
    # G2: each record says what it is.
    for (system, shard), r in v.records.items():
        meta = r.get("meta", {})
        where = f"G2 {system}/{shard}"
        wants = [
            (meta.get("shard") == shard, f"meta.shard is {meta.get('shard')!r}"),
            (
                str(meta.get("platform", "")).startswith(shards.PLATFORM[system] + "-"),
                f"platform {meta.get('platform')!r} is not {shards.PLATFORM[system]}",
            ),
            (meta.get("commit") == i.head, f"commit {str(meta.get('commit'))[:12]} is not HEAD"),
            (meta.get("artifact") == i.wasm_sha256, "artifact is not the build's python.wasm"),
            (
                meta.get("set_sums") == i.set_sums_sha256,
                "set_sums is not the build's SHA256SUMS",
            ),
            (
                meta.get("wasmtime") == i.wasmtime,
                f"wasmtime {meta.get('wasmtime')!r} is not uv.lock's {i.wasmtime}",
            ),
            (
                meta.get("judge", {}).get("hash") == i.judge_hash,
                "judge hash is not this commit's",
            ),
            (
                meta.get("tier") == shards.tier_of(i.plan, shard),
                f"meta.tier is {meta.get('tier')!r}, not {shards.tier_of(i.plan, shard)}",
            ),
            (meta.get("dirty") is False, "dirty"),
            (not meta.get("foreign"), f"steered from outside: {meta.get('foreign')}"),
            (not meta.get("partial"), "partial"),
            (meta.get("workers") == 0, f"workers {meta.get('workers')}"),
            (
                len(meta.get("overrides", [])) == 1
                and str(meta["overrides"][0]).startswith("--progress-latest "),
                f"overrides {meta.get('overrides')}",
            ),
        ]
        red += [f"{where}: {why}" for ok, why in wants if not ok]
    # G3: each shard ran exactly its share, and the shares are the whole judge.
    goal_share = shards.select(i.goal_nodes, i.plan, i.groups)
    unit_share = shards.select(i.unit_nodes, i.plan, i.groups)
    collected = set(i.goal_nodes)
    for name in i.plan:
        if not goal_share[name] and not unit_share[name]:
            red.append(f"G3 {name}: the plan selects nothing for it")
    run_somewhere: set[str] = set()
    for (system, shard), r in v.records.items():
        where = f"G3 {system}/{shard}"
        checks = r.get("checks", {})
        if set(checks) != collected:
            red.append(f"{where}: its collection is not the gather's ({len(checks)} goal checks)")
        ran = {n for n, c in checks.items() if c.get("status") != "deselected"}
        run_somewhere |= ran
        want = set(goal_share.get(shard, []))
        if ran != want:
            extra, missing = sorted(ran - want), sorted(want - ran)
            red.append(f"{where}: ran other goal checks (+{len(extra)} -{len(missing)})")
        units = r.get("meta", {}).get("units") or {}
        mine = unit_share.get(shard, [])
        if units.get("count") != len(mine) or units.get("digest") != shards.units_digest(mine):
            red.append(f"{where}: ran other unit tests ({units.get('count')} against {len(mine)})")
        if not ran and not units.get("count"):
            red.append(f"{where}: selected nothing")
    unrun = collected - run_somewhere
    # A check of a shard the plan left out was not this run's to run: on a pull request, every
    # shard it did not select; on a run judged whole, the build shard where it did not rebuild.
    if i.selected is not None:
        in_scope = {n for name in selected_shards for n in goal_share.get(name, [])}
    elif i.build:
        in_scope = collected
    else:  # the judge less the build shard's share: a check in no shard's share stays red
        in_scope = collected - set(goal_share.get("build", []))
    unrun &= in_scope
    if normal:  # the normal tier runs no release-tier check, and must not
        unrun -= i.release_checks
        red += [
            f"G3 {n}: a release-tier check ran in a normal run"
            for n in sorted(run_somewhere & i.release_checks)
        ]
    for node in sorted(unrun):
        red.append(f"G3 {node}: collected, run in no record")
    every = collected | set(i.unit_nodes)
    for name, s in i.plan.items():  # a renamed check cannot quietly unbalance a split
        for entry in s.nodes:
            if not any(shards.names(entry, n) for n in every):
                red.append(f"G3 {name}: names {entry}, which no collected check is")
    shared_units = {n for name in i.plan for n in unit_share[name]}
    for node in sorted(set(i.unit_nodes) - shared_units):
        red.append(f"G3 {node}: a unit test in no shard's share")
    # G4: nothing failed, the unit tests included; the tally is the share.
    for (system, shard), r in v.records.items():
        suite = r.get("suite", {})
        count = (r.get("meta", {}).get("units") or {}).get("count")
        tally = (
            [suite.get(k) for k in ("passed", "skipped", "total")]
            if isinstance(suite, dict)
            else []
        )
        if len(tally) != 3 or not all(map(_whole, tally)) or tally[2] != count:
            red.append(f"G4 {system}/{shard}: suite {suite} is not its {count} unit tests")
        elif tally[2] - tally[0] - tally[1]:
            red.append(f"G4 {system}/{shard}: {tally[2] - tally[0] - tally[1]} unit test(s) failed")
        for node, c in sorted(r.get("checks", {}).items()):
            status = c.get("status")
            where = f"G4 {system}/{shard} {node}"
            if status in ("fail", "unrun"):
                red.append(f"{where}: {status} {str(c.get('reason', ''))[:120]}")
            elif status == "gap" and node not in i.gaps:
                red.append(f"{where}: a gap tests/known_gaps.toml does not hold")
            elif status == "blocked" and (
                not isinstance(c.get("need"), str) or c.get("need") not in CI_NEEDS
            ):
                red.append(f"{where}: blocked by {c.get('need')!r}")
            elif status == "blocked" and c.get("need") not in i.may_block.get(node, ()):
                red.append(f"{where}: blocked by {c.get('need')!r}, which its check does not call")
            elif status == "blocked" and not allowed(node, c.get("need"), system, i.may_block):
                red.append(
                    f"{where}: blocked by {c.get('need')!r}, which does not block on {system}"
                )
    # G5: the lane's acceptance holds. First, every metric the lane accepted for a passing check,
    # on every system, each a finite number. A metric a check stops recording is a growth a news
    # file's `grows` claim gives its reason for, as the ratchet below reads it, so a check the
    # claim names is not red here: the ratchet lists it with that reason. With no claim, it is.
    # Values off darwin are not compared (Decision 9).
    for (system, shard), r in v.records.items():
        for node, c in sorted(r.get("checks", {}).items()):
            if c.get("status") != "pass":
                continue
            have = c.get("metrics", {})
            if not isinstance(have, dict):
                red.append(f"G5 {system}/{shard}: {node} metrics is not a mapping")
                continue
            acc = i.accepted.get("checks", {}).get(node, {}).get("metrics", {})
            want = set(acc.get("darwin-arm64", {})) - set(scoreboard.LABELS)
            dropped = sorted(want - set(have))
            if dropped and (post_merge or news.reason(i.claims, "grows", node) is not None):
                dropped = []  # listed by the ratchet, with its claim's reason or `unclaimed`
            for name in dropped:
                red.append(f"G5 {system}/{shard}: {node} records no {name} (accepted.json has it)")
            for name, value in sorted(have.items()):
                if not _number(value):
                    red.append(f"G5 {system}/{shard}: {node} metric {name} is not a number")
    for (system, shard), r in v.records.items():
        try:
            rt = scoreboard.compare(r, i.accepted, i.repo)
        except (KeyError, TypeError, AttributeError) as e:
            red.append(f"G5 {system}/{shard}: not comparable with accepted.json ({e})")
            continue
        for what, nodes in (
            ("lost", rt.lost),
            ("absent", [n for n in rt.absent if not retired(n)]),
            ("blocked, protected", rt.unrun),
        ):
            red += [f"G5 {system}/{shard}: {what} {n}" for n in nodes[:5]]
        for n in [n for n in rt.absent if retired(n)][:5]:
            v.list_growth(f"G5 {system}/{shard}: absent {n}", "retired", n)
        for what, kind, nodes in (("fewer", "passes", rt.fewer), ("grew", "grows", rt.growth)):
            for n in nodes[:5]:
                row = f"G5 {system}/{shard}: {what} {n}"
                if listed and claimed(kind, n.split(": ", 1)[0]):
                    v.list_growth(row, kind, n.split(": ", 1)[0])
                else:
                    red.append(row)
    # The budget, held on each record's own fuel, so the change that grows a check past its
    # family's cap is the one that is red; a check listed with the specification that moves it is
    # reported, and so is the largest fuel of a family no accepted check is from yet.
    reported: list[str] = []
    if i.budget is not None:
        plan_budget, families, specs = i.budget

        def family(node: str) -> str:
            return budget.family_of(node, families)

        for (system, shard), r in v.records.items():
            over = budget.run_fuel_over(
                r.get("checks", {}), plan_budget.caps, family, i.release_checks
            )
            bad, said = budget.findings(over, plan_budget, specs, stale=False)
            red += [f"G5 budget {system}/{shard}: {line}" for line in bad]
            reported += [f"budget: {system}/{shard}: {line}" for line in said]
            fresh = budget.new_family_fuel(
                r.get("checks", {}), i.accepted, family, i.release_checks
            )
            reported += [f"budget: {system}/{shard}: {line}" for line in fresh]
    # A check accepted in one tier and now in the other: shown on every run, so a pull request
    # names a move before its acceptance needs the reason.
    for node, acc in sorted(i.accepted.get("checks", {}).items()):
        was = acc.get("tier") or "normal"
        now = "release" if node in i.release_checks else "normal"
        if node in collected and was != now:
            row = f"G5 {node}: accepted in the {was} tier, {now}-tier now"
            if listed and claimed("moved", node):
                v.list_growth(row, "moved", node)
            else:
                red.append(row)
    for node, acc in sorted(i.accepted.get("checks", {}).items()):
        if acc.get("status") not in ("pass", "gap"):
            continue
        if normal and node in i.release_checks:
            continue  # its tier did not run here
        if node not in in_scope and node in collected:
            continue  # its shard was not selected here
        if node not in collected and retired(node):
            continue  # absent, and a news file retires it: listed above
        states = [(s, r.get("checks", {}).get(node, {})) for (s, _), r in v.records.items()]
        if any(c.get("status") in ("pass", "gap") for _, c in states):
            continue
        if any(
            c.get("status") == "blocked" and allowed(node, c.get("need"), s, i.may_block)
            for s, c in states
        ):
            continue
        red.append(f"G5 {node}: accepted {acc.get('status')}, ran in no record")
    for node in sorted(collected):
        m = UPSTREAM_SUITE.match(node)
        if not m:
            continue
        runs = [
            (k, r["checks"][node])
            for k, r in v.records.items()
            if r.get("checks", {}).get(node, {}).get("status") == "pass"
        ]
        passes = {c.get("metrics", {}).get("passes") for _, c in runs}
        digests = {c.get("facts", {}).get("passed_digest") for _, c in runs}
        if len(passes) > 1 or len(digests) > 1:
            seen = ", ".join(
                f"{k[0]} {c.get('metrics', {}).get('passes')} "
                f"{c.get('facts', {}).get('passed_digest')}"
                for k, c in sorted(runs, key=lambda r: r[0])
            )
            red.append(f"G5 {m[1]}: passes or passed_digest differ between systems ({seen})")
        acc = i.accepted.get("checks", {}).get(node, {}).get("metrics", {}).get("darwin-arm64", {})
        if runs and "passes" in acc and passes != {acc["passes"]}:
            row = f"G5 {m[1]}: passes {sorted(passes, key=str)} is not accepted {acc['passes']}"
            if _whole(acc["passes"]) and all(_whole(p) and p > acc["passes"] for p in passes):
                v.list_growth(row, "more", node)  # a rise: listed, never red, as the ratchet's
            elif listed and claimed("passes", node):
                v.list_growth(row, "passes", node)
            else:
                red.append(row)
    # G6: three systems, or on a pull request every system among its selected pairs.
    systems = {
        str(r.get("meta", {}).get("platform", "")).split("-")[0]
        for r in v.records.values()
        if r.get("checks", {}).get(history.PROBE, {}).get("status") == "pass"
    }
    wanted = ["darwin", "linux", "win32"]
    if i.selected is not None:
        wanted = [p for p in wanted if p in {shards.PLATFORM[s] for s, _ in keys}]
    if not set(wanted) <= systems:
        names = ", ".join(wanted[:-1]) + " and " + wanted[-1] if len(wanted) > 1 else wanted[0]
        red.append(f"G6 the probe passed on {sorted(systems)}, not {names}")
    red += g7(i)
    v.merged = merge(v.records, i)
    v.merged["meta"]["red"] = list(red)  # the verdict, which the acceptance from CI holds
    providers = {}
    shown = dict(v.merged)
    shown["suite"] = {
        k: sum(s.get(k, 0) for s in v.merged["suite"].values())
        for k in ("passed", "skipped", "total")
    }
    v.lines = scoreboard.render(shown, None, providers, red)
    at = next((n for n, line in enumerate(v.lines) if line.startswith("not machine-checked")), -1)
    if i.g7 in G7_SKIPPED:
        v.lines.insert(at, f"G7: not evaluated {G7_SKIPPED[i.g7]}")
    if v.growth:
        shown_rows = ["GROWTH, each needing its reason at the acceptance:"]
        for row, (kind, key) in zip(v.growth, v.growth_keys, strict=True):
            why = rise(i.claims, key) if kind == "more" else news.reason(i.claims, kind, key)
            shown_rows.append(f"  {row} · {why or 'unclaimed'}")
        v.lines[at:at] = shown_rows
    if not red:
        at = next(
            (n for n, line in enumerate(v.lines) if line.startswith("not machine-checked")), -1
        )
        v.lines.insert(
            at, f"three systems: darwin linux win32 on {i.wasm_sha256} · set {i.set_sums_sha256}"
        )
    at = next((n for n, line in enumerate(v.lines) if line.startswith("not machine-checked")), -1)
    v.lines.insert(at, f"set: {i.set_source or '(none handed on)'}")  # built or reused
    if reported:
        at = next(
            (n for n, line in enumerate(v.lines) if line.startswith("not machine-checked")), -1
        )
        v.lines[at:at] = reported
    quiet = no_trap_anywhere(v.records)
    if quiet:  # never red: a fixed trap asks the change that closes it to go ahead
        at = next(
            (n for n, line in enumerate(v.lines) if line.startswith("not machine-checked")), -1
        )
        v.lines.insert(at, "trap entries with no trap on any system: " + " · ".join(quiet))
    return v


# The events on which G7 is not evaluated, with the reason the summary gives.
G7_SKIPPED = {
    "pull-request": "on a pull request into dev",
    "post-merge": "after a merge into dev",
}


def g7(i: Inputs) -> list[str]:
    """G7: python.wasm is the accepted artifact; on a tag, the judge is the accepted one. Not
    evaluated on a pull request into dev or after a merge into dev (that run makes the acceptance
    it would compare with); a pull request into main holds the newest acceptance to its set, clean
    and whole, and not to the release tier, which its own record is about to be accepted for, and
    its set must be built in its own run, as a tag's is."""
    if i.g7 in G7_SKIPPED:
        return []
    red = []
    newest = json.loads(i.history_lines[-1]) if i.history_lines else {}
    if newest.get("artifact") != i.wasm_sha256:
        red.append("G7 the newest acceptance is not on the release's python.wasm")
    if newest.get("set_sums") != i.set_sums_sha256:  # a line older than the set's own sums has none
        red.append("G7 the newest acceptance is not on the release's set (SHA256SUMS)")
    if newest.get("dirty") is not False:
        red.append("G7 the newest acceptance was not made on a clean tree")
    if newest.get("partial_reason"):
        red.append("G7 the newest acceptance is partial")
    if i.tag and i.accepted.get("judge", {}).get("hash") != i.judge_hash:
        red.append("G7 a tag, and this commit's judge is not the accepted one")
    if i.tag and i.set_source != BUILT:  # a tag publishes what its own run built
        red.append("G7 a tag, and the set was not built in this run")
    if i.g7 == "release-pull-request" and i.set_source != BUILT:  # the bytes main will receive
        red.append("G7 a release pull request, and the set was not built in this run")
    if i.release_run and i.g7 != "release-pull-request" and newest.get("tier") != "release":
        red.append(
            "G7 a tag (or a dispatch on main), and the newest acceptance did not run the release"
            " tier"
        )
    return red


def no_trap_anywhere(records: dict[tuple[str, str], dict]) -> list[str]:
    """The open trap entries that ran in at least one record and recorded
    "no trap on this host" in every record that ran them."""
    seen: dict[str, set[str]] = {}
    for r in records.values():
        for node, c in r.get("checks", {}).items():
            if "::test_upstream_trap[" in node and c.get("status") not in ("deselected", None):
                seen.setdefault(node, set()).add((c.get("facts") or {}).get("trap", ""))
    return [
        node.rsplit("[", 1)[1].rstrip("]")
        for node, facts in sorted(seen.items())
        if facts == {"no trap on this host"}
    ]


def did_run(c: dict) -> bool:
    """Whether a record ran a check: not deselected, and not blocked by a need CI lacks."""
    status = c.get("status")
    need = c.get("need")
    blocked_here = status == "blocked" and isinstance(need, str) and need in CI_NEEDS
    return status != "deselected" and not blocked_here


def _pairs(selected: list[tuple[str, str]] | None) -> list[str] | None:
    """The selected pairs as the record names them, `system/shard`; None on a run judged whole."""
    return None if selected is None else sorted(f"{s}/{n}" for s, n in selected)


def merge(records: dict[tuple[str, str], dict], i: Inputs) -> dict:
    """One record of the release (Decision 9): each goal check's worst status across the records;
    its `source`, the entry of the record that ran it (darwin first, then linux, then any) with
    that record's platform, and its metrics from the same record; `suite` per system and per run;
    and what sameness compares: the platform of the worst status (`worst_platform`),
    the checks no record ran (`deselected`), the union of `collected_files` and of
    `meta.foreign`."""
    checks: dict[str, dict] = {}
    pref = {"darwin": 0, "linux": 1, "win32": 2}
    for node in sorted(i.goal_nodes):
        found = []
        for (_, _), r in records.items():
            c = r.get("checks", {}).get(node)
            if c is not None:
                found.append((str(r.get("meta", {}).get("platform", "")), c))
        if not found:
            continue
        worst_on, worst = min(found, key=lambda pc: ORDER.index(pc[1].get("status", "fail")))
        runs = [(p, c) for p, c in found if did_run(c)]
        if not runs:
            checks[node] = dict(worst)
        else:
            platform, source = min(runs, key=lambda pc: pref.get(pc[0].split("-")[0], 9))
            checks[node] = {
                **worst,
                "metrics": source.get("metrics", {}),
                "source": {
                    **{k: v for k, v in source.items() if k != "metrics"},
                    "platform": platform,
                },
            }
        checks[node]["worst_platform"] = worst_on  # where the worst status was seen (092)
        for entry in (checks[node], checks[node].get("source") or {}):
            need = entry.get("need")
            if need is not None and not isinstance(need, str):  # already red at G4 (B3)
                entry["need"] = repr(need)
    suite: dict[str, dict] = {}
    for (system, _), r in records.items():
        s = suite.setdefault(shards.PLATFORM[system] if system != "build" else "build", {})
        tally = r.get("suite", {})
        for k, n in (tally if isinstance(tally, dict) else {}).items():
            if _whole(n):  # anything else is already red at G4
                s[k] = s.get(k, 0) + n
    foreign = {f for r in records.values() for f in r.get("meta", {}).get("foreign") or []}
    files = {f for r in records.values() for f in r.get("collected_files", [])}
    return {
        "meta": {
            "commit": i.head,
            "artifact": i.wasm_sha256,
            "set_sums": i.set_sums_sha256,
            "judge": {"hash": i.judge_hash},
            "records": sorted(f"{s}/{n}" for s, n in records),
            "tag": i.tag,
            "set_source": getattr(i, "set_source", BUILT),
            "tier": i.tier,
            "foreign": sorted(foreign),
            "event": getattr(i, "event", ""),
            "ref": getattr(i, "ref", ""),
            "base_ref": getattr(i, "base_ref", ""),
            "selected": _pairs(getattr(i, "selected", None)),
        },
        "checks": checks,
        "deselected": sorted(n for n, c in checks.items() if c.get("status") == "deselected"),
        "release_checks": sorted(i.release_checks),
        "collected_files": sorted(files),
        "suite": suite,
        "runs": {f"{s}/{n}": _run(r) for (s, n), r in sorted(records.items())},
    }


def _run(r: dict) -> dict:
    """One shard's entry in the merged record: its platform and suite, and what the acceptance from
    CI's record holds of each shard (its commit, a clean tree, its overrides, what steered it from
    outside the judge, and the probe's status)."""
    meta = r.get("meta", {})
    return {
        "platform": meta.get("platform"),
        "suite": r.get("suite", {}),
        "commit": meta.get("commit"),
        "dirty": meta.get("dirty"),
        "overrides": meta.get("overrides"),
        "foreign": meta.get("foreign"),
        "probe": r.get("checks", {}).get(history.PROBE, {}).get("status"),
    }


def news_claims(repo: Path = paths.PROJECT) -> list[news.Claim]:
    """Every claim of the news files at this commit; none when one is broken, which the rules
    check that holds their shape reports."""
    try:
        return [c for n in news.folder(repo / news.CHANGES) for c in n.claims]
    except news.NewsError:
        return []


def release_ledger(repo: Path = paths.PROJECT) -> list[news.Claim]:
    """The release ledger's claims for this version, which the release pull request's
    acceptance reads beside the news files; none when it is broken, which its acceptance names."""
    try:
        return news.ledger_claims(repo)
    except news.NewsError:
        return []


# ---------------------------------------------------------------------------------------------
# The command line


def _need_call(n: ast.AST) -> bool:
    if not isinstance(n, ast.Call):
        return False
    f = n.func
    return (isinstance(f, ast.Name) and f.id == "need") or (
        isinstance(f, ast.Attribute) and f.attr == "need"
    )


def needs_called(func) -> set[str]:
    """The needs a function's own source names as literal arguments of a `need(…)` or `….need(…)`
    call. A need named any other way is not seen, so a check blocked by it
    is red in the gather; an unreadable source names none."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    except (OSError, TypeError, SyntaxError):
        return set()
    return {
        a.value
        for n in ast.walk(tree)
        if _need_call(n)
        for a in n.args
        if isinstance(a, ast.Constant) and isinstance(a.value, str)
    }


# The two files that define the needs' vocabulary; the scan skips them (Decision 1).
VOCABULARY_FILES = ("tests/harness/needs.py", "tests/harness/gather.py")


def hidden_ci_needs(repo: Path = paths.PROJECT) -> list[str]:
    """Every place a CI need is spelled where `needs_called` cannot see it (Decision 1),
    as `file:line: <string>`: a CI need string
    under tests/checks/ or in tests/conftest.py outside a `test_` function's body; under
    tests/harness/, one used as a call argument, a container member, a keyword value or a module
    constant (never a path piece such as `JOB_DIR / "oracle"`); and any `"needs: "` string,
    anywhere in that scope."""
    found = []
    files = sorted(
        {*repo.glob("tests/checks/**/*.py"), *repo.glob("tests/harness/*.py")}
        | (
            {repo / "tests" / "conftest.py"}
            if (repo / "tests" / "conftest.py").is_file()
            else set()
        )
    )
    for f in files:
        rel = f.relative_to(repo).as_posix()
        if rel in VOCABULARY_FILES:
            continue
        tree = ast.parse(f.read_text(encoding="utf-8"))
        harness = rel.startswith("tests/harness/")
        inside: set[int] = set()
        if not harness:
            for n in ast.walk(tree):
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith(
                    "test_"
                ):
                    # Its body only: decorators and default arguments are not inside (B2).
                    inside |= {id(m) for stmt in n.body for m in ast.walk(stmt)}
        parent = {id(c): n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Constant) and isinstance(n.value, str)):
                continue
            if n.value.startswith("needs: "):
                found.append(f"{rel}:{n.lineno}: {n.value!r}")
            elif n.value in CI_NEEDS and id(n) not in inside:
                up = parent.get(id(n))
                plain = (ast.Call, ast.Dict, ast.List, ast.Tuple, ast.Set, ast.keyword)
                # A module constant or a class attribute, or either through a conditional
                # expression.
                if isinstance(up, ast.IfExp):
                    up = parent.get(id(up))
                constant = isinstance(up, (ast.Assign, ast.AnnAssign)) and isinstance(
                    parent.get(id(up)), (ast.Module, ast.ClassDef)
                )
                if not harness or isinstance(up, plain) or constant:
                    found.append(f"{rel}:{n.lineno}: {n.value!r}")
    return found


def locked_version(name: str, lock: Path = paths.PROJECT / "uv.lock") -> str:
    """A package's version as `uv.lock` names it; empty when it names none."""
    for p in tomllib.loads(lock.read_text(encoding="utf-8")).get("package", []):
        if p.get("name") == name:
            return str(p.get("version", ""))
    return ""


class _Collector:
    """Each collected item's node id and `goal` marker, read as the plugin reads it, and the CI
    needs each goal check's own body names."""

    def __init__(self) -> None:
        self.items: list[tuple[str, str | None]] = []
        self.may_block: dict[str, frozenset[str]] = {}

    def pytest_collection_finish(self, session) -> None:
        from harness import plugin

        self.items = [(item.nodeid, plugin.area_of(item)) for item in session.items]
        for item in session.items:
            if plugin.area_of(item) is None:
                continue
            got = needs_called(getattr(item, "function", None)) & set(CI_NEEDS)
            if got:
                self.may_block[item.nodeid] = frozenset(got)


# The gather's collection. Both tiers: every shard record holds every goal check, the release
# tier's too (deselected in a normal shard, run in a release one), so the gather's collection must,
# or every run is red at G3 and no move between tiers reaches G5. The plugin is named, since it
# takes --tier and its conftest is read after the arguments. faulthandler is left alone: called
# inside a judge run (its own unit rows), a nested session that enabled and then disabled it would
# put back the default handlers and drop wasmtime's, and the next guest trap on Linux would kill
# the run (SIGILL); darwin traps another way and never shows it.
COLLECT_ARGV = (
    "--collect-only",
    "-qq",
    "-p",
    "no:cacheprovider",
    "-p",
    "harness.plugin",
    "-p",
    "no:faulthandler",
    "--tier",
    "release",
)


def collect(
    repo: Path = paths.PROJECT,
) -> tuple[list[str], list[str], dict[str, frozenset[str]]]:
    """The judge's collection at this commit: (goal checks, unit tests, the CI needs each goal
    check's body names). No artifacts needed."""
    import contextlib
    import io

    import pytest

    c = _Collector()
    here = Path.cwd()
    os.chdir(repo)
    try:
        with contextlib.redirect_stdout(io.StringIO()):  # the per-file counts, not the verdict
            code = pytest.main(list(COLLECT_ARGV), plugins=[c])
    finally:
        os.chdir(here)
    if code != 0:
        raise SystemExit(f"the collection failed (pytest exit {code})")
    goal = [n for n, area in c.items if area is not None]
    return goal, [n for n, area in c.items if area is None], c.may_block


# The acceptance commit a release's tag sits on changes these two files and nothing else, the rule
# the push of the release's acceptance holds.
ACCEPTED_FILE = "context/progress/accepted.json"
HISTORY_VOLUME = re.compile(r"context/progress/history(-\d{5,})?\.jsonl")


def prove_set(repo: Path, sums: tuple[str, str] | None = None) -> str | None:
    """The first reason the commit checked out in `repo` may not publish, or None: its parent is
    the commit the newest acceptance judged, that acceptance is a release pull request's (from
    CI, the release tier and a pull request's event: only its acceptance writes them), whole and
    made on a clean tree,
    and the commit changes accepted.json and one history volume alone, so the tagged tree is the
    judged one plus its record; `sums` (the set's own SHA256SUMS' SHA-256 and python.wasm's) are
    the bytes it accepted. None for `sums` holds the tree alone."""

    def git(*args: str) -> str | None:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None

    # git names a changed file from the repository's root; the project may sit in a folder of it.
    prefix = git("rev-parse", "--show-prefix") or ""

    parent = git("rev-parse", "--verify", "-q", "HEAD^")
    if not parent:
        return "the tagged commit has no parent in this checkout"
    lines = history.lines(repo / "context" / "progress")
    try:
        newest = json.loads(lines[-1]) if lines else {}
        accepted = json.loads((repo / ACCEPTED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return f"the accepted state cannot be read ({e})"
    # A line from before the event was recorded has none; CI's source and the release tier
    # name the release pull request's acceptance alone.
    made = (newest.get("source"), newest.get("tier"), newest.get("event", "pull_request"))
    if made != ("ci", "release", "pull_request"):
        return (
            "the newest acceptance is not a release pull request's: source, tier and event "
            f"{made}, not ('ci', 'release', 'pull_request')"
        )
    if newest.get("commit") != parent or accepted.get("commit") != parent:
        return (
            f"the newest acceptance judged {newest.get('commit')} (accepted.json says "
            f"{accepted.get('commit')}), not {parent}, the tagged commit's parent"
        )
    if newest.get("partial_reason"):
        return "the newest acceptance is partial"
    if newest.get("dirty") is not False:
        return "the newest acceptance was not made on a clean tree"
    changed = sorted(
        p.removeprefix(prefix)
        for p in (git("diff", "--name-only", "--no-renames", "HEAD^", "HEAD") or "").split()
    )
    volumes = [p for p in changed if HISTORY_VOLUME.fullmatch(p)]
    if len(changed) != 2 or ACCEPTED_FILE not in changed or len(volumes) != 1:
        return (
            f"the tagged commit must change {ACCEPTED_FILE} and one history volume alone, "
            f"not: {' '.join(changed) or 'nothing'}"
        )
    if sums is not None:
        set_sums, wasm = sums
        if newest.get("set_sums") != set_sums:
            accepted_sums = newest.get("set_sums")
            return f"the set's own SHA256SUMS is {set_sums}, not {accepted_sums}, the set accepted"
        if newest.get("artifact") != wasm:
            return f"python.wasm is {wasm}, not {newest.get('artifact')}, the python.wasm accepted"
    return None


def prove_main(hashes: list[str], tree_only: bool) -> int:
    """`--prove-set`: one line, and 0 when the tagged commit may publish."""
    if tree_only == bool(hashes) or not (tree_only or len(hashes) == 2):
        raise SystemExit("gather: --prove-set takes the two SHA-256 values, or --tree-only alone")
    if not all(HEX64.fullmatch(h) for h in hashes):
        raise SystemExit(f"gather: --prove-set's values are not SHA-256 hex: {hashes}")
    reason = prove_set(paths.PROJECT, None if tree_only else (hashes[0], hashes[1]))
    if reason:
        print(f"prove-set: {reason}")
        return 1
    held = "the tree" if tree_only else "the tree and the bytes"
    print(f"prove-set: {held} are the ones the release pull request judged and accepted")
    return 0


def is_tag(environ) -> bool:
    """A pushed tag, as the runner names it: only then must the judge be the accepted one (G7)."""
    return environ.get("GITHUB_EVENT_NAME") == "push" and environ.get("GITHUB_REF_TYPE") == "tag"


def is_release_run(environ) -> bool:
    """A pushed tag, a run on main, or a pull request into main (the release pull request): it
    publishes, or rehearses publishing, so it must judge the release tier. Read from the runner's
    own variables, which no step can set."""
    return (
        is_tag(environ)
        or environ.get("GITHUB_REF") == "refs/heads/main"
        or (
            environ.get("GITHUB_EVENT_NAME") == "pull_request"
            and environ.get("GITHUB_BASE_REF") == "main"
        )
    )


def g7_form(environ) -> str:
    """G7's form for the run's event, from the runner's own variables."""
    if environ.get("GITHUB_EVENT_NAME") == "pull_request":
        return (
            "release-pull-request" if environ.get("GITHUB_BASE_REF") == "main" else "pull-request"
        )
    if environ.get("GITHUB_EVENT_NAME") == "push" and environ.get("GITHUB_REF") == "refs/heads/dev":
        return "post-merge"
    return "whole"


def read_plan(environ) -> list[tuple[str, str]] | None:
    """The decision job's selected pairs, `PLAN` as a JSON list of `system/shard`; None when no
    PLAN is handed on. A malformed PLAN stops the gather."""
    text = environ.get("PLAN", "")
    if not text:
        return None
    try:
        pairs = [tuple(p.split("/", 1)) for p in json.loads(text)]
    except (ValueError, AttributeError, TypeError) as e:
        raise SystemExit(f"gather: PLAN is not a JSON list of system/shard ({e})") from e
    if any(len(p) != 2 or not all(p) for p in pairs):
        raise SystemExit(f"gather: PLAN is not a JSON list of system/shard: {text[:200]}")
    return [(p[0], p[1]) for p in pairs]


def read_build(environ) -> bool:
    """Whether the run ran the build shard, the decision job's `build` output as `BUILD`; a run
    that hands on none (a local gather) is judged whole. A malformed BUILD stops the gather."""
    text = environ.get("BUILD", "")
    if text not in ("", "true", "false"):
        raise SystemExit(f"gather: BUILD is {text[:40]!r}, not true or false")
    return text != "false"


def record_path(records_dir: Path, system: str, shard: str) -> Path:
    """Where a shard's record lands: the build shard's, downloaded by id, in its job's folder
    itself; every other, downloaded by its artifact's name, in a folder of that name under its
    job's folder."""
    folder = records_dir / JOB[system]
    return (
        folder / "latest.json"
        if system == "build"
        else folder / f"record-{system}-{shard}" / "latest.json"
    )


def handed_from(records_dir: Path, keys: list[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Each expected record's SHA-256, read where its download put it; empty when it is absent.
    A leg uploads its record under a name made from its own system and shard, and an artifact's
    name is unique within a run, so the name binds the record to the leg as an id handed on
    through the job's outputs did; G1 then holds every file to one expected place."""
    out = {}
    for k in keys:
        p = record_path(records_dir, *k)
        out[k] = paths.sha256_file(p) if p.is_file() else ""
    return out


def main(argv: list[str]) -> int:
    import argparse

    from harness import plugin

    ap = argparse.ArgumentParser(prog="gather.py")
    ap.add_argument("--records", type=Path)
    ap.add_argument("--out", default="release-record", type=Path)
    ap.add_argument("--prove-set", nargs="*", metavar="SHA256")
    ap.add_argument("--tree-only", action="store_true")
    a = ap.parse_args(argv)
    if a.prove_set is not None:
        return prove_main(a.prove_set, a.tree_only)
    if a.records is None or a.tree_only:
        ap.error("the gather takes --records; --tree-only goes with --prove-set")
    from harness import upstream

    plan = shards.load()
    tier = os.environ.get("TIER", "")
    selected = read_plan(os.environ)
    build = read_build(os.environ)
    handed = handed_from(a.records, expected_keys(plan, tier, selected, build))
    # The build shard's record also comes with the SHA-256 its job handed on: G1 holds the file
    # downloaded by its id to it.
    if os.environ.get("RECORD_BUILD_BUILD") and ("build", "build") in handed:
        handed[("build", "build")] = os.environ["RECORD_BUILD_BUILD"]
    goal, units, may_block = collect()
    gaps, _ = plugin.load_gaps(paths.KNOWN_GAPS)
    head = subprocess.run(
        ["git", "-C", str(paths.REPO), "rev-parse", "HEAD"], capture_output=True, text=True
    ).stdout.strip()
    tag = is_tag(os.environ)
    v = gather(
        Inputs(
            plan=plan,
            records_dir=a.records,
            handed=handed,
            wasm_sha256=os.environ.get("WASM_SHA256", ""),
            set_sums_sha256=os.environ.get("SET_SUMS_SHA256", ""),
            wasmtime=locked_version("wasmtime"),
            may_block=may_block,
            goal_nodes=goal,
            unit_nodes=units,
            groups=shards.group_of(),
            accepted=json.loads(paths.ACCEPTED.read_text()),
            history_lines=history.lines(paths.PROGRESS),
            gaps=set(gaps),
            judge_hash=paths.judge_hash(paths.judge_files()),
            head=head,
            tag=tag,
            set_source=os.environ.get("SET_SOURCE", ""),
            tier=tier,
            release_run=is_release_run(os.environ),
            release_checks=upstream.release_checks(upstream.load_all()),
            selected=selected,
            build=build,
            event=os.environ.get("GITHUB_EVENT_NAME", ""),
            g7=g7_form(os.environ),
            ref=os.environ.get("GITHUB_REF", ""),
            base_ref=os.environ.get("GITHUB_BASE_REF", ""),
            claims=news_claims()
            + (release_ledger() if os.environ.get("GITHUB_BASE_REF") == "main" else []),
            budget=(
                budget.load(),
                budget.upstream_families(),
                budget.spec_status(paths.CONTEXT / "specifications"),
            ),
        )
    )
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "record.json").write_text(scoreboard.dumps(v.merged))
    text = "\n".join(v.lines) + "\n"
    (a.out / "scoreboard.txt").write_text(text)
    for line in v.red:
        print(line)
    print(text, end="")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:  # the verdict where a reviewer reads it, without opening the logs
        head = f"### The gather: {'red' if v.red else 'green'}\n\n"
        reds = "".join(f"- {line}\n" for line in v.red[:50])
        more = f"- and {len(v.red) - 50} more\n" if len(v.red) > 50 else ""
        with open(summary, "a", encoding="utf-8") as f:
            f.write(head + reds + more + "\n```\n" + text + "```\n")
    return 1 if v.red else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
