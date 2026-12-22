"""Run the suites: `python -m tests.suites --shard NAME` (or `--group NAME`, repeated).

Each group of the shard runs once in the sandbox, and then every check that reads it is judged
against what the plans record: the group itself (no finding), each class of known failures (its
members exactly its list), each test run alone in its own run (it ends as recorded), and CPython's
deselections, environment entries and per-system results. A check passes only when the outcome is
the recorded one, so a test that starts to pass fails its class's check as surely as a new failure
fails its group's: the plan and the list change together, with their reason.

The groups of JavaScript and Perl run through `programs.py`, which judges them by lists of its own.

Nothing is skipped. A group that cannot run (no Python set, no source tree, a test source that is
not the one the set was built from) fails each of its checks, and the run exits 1. A record of
every check is written to build/suites/results/<shard>.json.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
import traceback
from pathlib import Path

from tests.suites import cpython_suite, package_suites, places, programs, shards, sources
from tests.suites import pytest_suites as upstream
from tests.suites.findings import Check, report


class Runner:
    """Runs each group once, through its family's session, and keeps what it found."""

    def __init__(self, workdir: Path, configs: dict[str, upstream.Config]) -> None:
        self.configs = configs
        self.pytest = upstream.Session(workdir, configs)
        self.cpython = cpython_suite.Session(workdir, configs)
        self.packages = package_suites.Session(workdir, configs)
        self.runs: dict[str, object] = {}  # group -> its run, or the reason it could not run

    def close(self) -> None:
        for s in (self.pytest, self.cpython, self.packages):
            s.close()

    def session(self, package: str):
        cfg = self.configs[package]
        if cfg.driver == "package":
            return self.packages
        return self.cpython if cfg.runner == "regrtest" else self.pytest

    def group(self, package: str, group: str):
        """The group's run, or a string that says why it could not run."""
        if group not in self.runs:
            try:
                self.runs[group] = self.session(package).group(package, group)
            except AssertionError as e:
                self.runs[group] = f"the group could not run: {e}"
            except Exception:
                self.runs[group] = "the group could not run: " + traceback.format_exc(limit=3)
        return self.runs[group]

    def trap(self, package: str, trap_id: str):
        try:
            return self.session(package).trap(package, trap_id)
        except AssertionError as e:
            return f"the entry could not run: {e}"
        except Exception:
            return "the entry could not run: " + traceback.format_exc(limit=3)


def changes(seen: list[str], listed: list[str]) -> list[str]:
    """`+x` for each seen that the list lacks, `-x` for each listed that was not seen: empty
    only when the two are the same set, an empty run against a full list included."""
    now, was = set(seen), set(listed)
    return [f"+{n}" for n in sorted(now - was)] + [f"-{n}" for n in sorted(was - now)]


def traps_of(cfg: upstream.Config, group: str) -> list[upstream.Trap]:
    """The trap entries a group's shard runs: those that name the group, and an entry that names
    none in the group whose paths hold its file."""
    out = []
    for t in cfg.traps:
        if t.group:
            if t.group == group:
                out.append(t)
            continue
        first = next(
            (g for g in cfg.groups.values() if any(t.file.startswith(p + "/") for p in g.paths)),
            None,
        )
        if first is not None and first.name == group:
            out.append(t)
    return out


def group_checks(runner: Runner, cfg: upstream.Config, group: str) -> list[Check]:
    package = cfg.package
    run = runner.group(package, group)
    checks: list[Check] = []
    if isinstance(run, str):
        checks.append(Check("group", group, False, run))
        checks += [
            Check("class", f"{group}/{k.id}", False, run) for k in cfg.expected if k.group == group
        ]
    else:
        found = run.outcome.findings
        checks.append(Check("group", group, not found, report(found, group), list(found)))
        for k in cfg.expected:
            if k.group != group:
                continue
            left_out = set(k.collector_moves or ())
            members = sorted(set(run.outcome.members[k.id]) - left_out)
            listed = [n for n in upstream.class_list(k) if n not in left_out]
            # The members exactly the list, and a group that finished: a `+id` or `-id` is a
            # test that joined or left the class, and either is a change to record. A class
            # whose listed tests all stopped failing has every one of them `-id`.
            bad = changes(members, listed)
            if not run.outcome.finished:
                bad.append(f"group {group} did not finish")
            name = f"{group}/{k.id}"
            detail = report(bad, f"class {name}")
            checks.append(Check("class", name, not bad, detail, members))
    for t in traps_of(cfg, group):
        checks.append(trap_check(runner, cfg, t))
    if cfg.runner == "regrtest":
        checks += cpython_checks(cfg, group, run)
    return checks


def trap_check(runner: Runner, cfg: upstream.Config, t: upstream.Trap) -> Check:
    got = runner.trap(cfg.package, t.id)
    if isinstance(got, str):
        return Check("trap", t.id, False, got)
    if cfg.runner == "regrtest":
        # An open entry allows its named trap, or no trap; anything else is a finding.
        want = [f"open trap entry: {t.id}"]
    else:
        want = [f"out of fuel at {t.node}"] if t.ends == "out of fuel" else []
    found = list(got.findings)
    ok = found == want
    return Check("trap", t.id, ok, "" if ok else f"expected {want}, found {found}", found)


def cpython_checks(cfg: upstream.Config, group: str, run) -> list[Check]:
    checks: list[Check] = []
    entries = (
        [("deselected", e) for e in cfg.deselected if e.group == group]
        + [("environment", e) for e in cfg.environment if e.group == group]
        + [("host", e) for e in cfg.host_dependent if e.group == group]
    )
    for kind, e in entries:
        name = f"{group}/{e.id}"
        if isinstance(run, str):
            checks.append(Check(kind, name, False, run))
            continue
        out = run.outcome
        unfinished = [] if out.finished else [f"group {group} did not finish"]
        if kind == "deselected":
            ran = [f"a deselected test ran: {i}" for i in out.deselected_ran if i in e.tests]
            bad = ran + unfinished
            checks.append(Check(kind, name, not bad, "; ".join(bad)))
        elif kind == "environment":
            altered = sorted(set(out.environment[e.id]))
            bad = changes(altered, list(e.modules)) + unfinished
            checks.append(Check(kind, name, not bad, "; ".join(bad), altered))
        else:
            here = cpython_suite.system()
            seen = out.host_seen.get(e.id, {}).get("result")
            want = e.results.get(here)
            ok = seen == want
            detail = "" if ok else f"on {here}: recorded {want}, seen {seen}"
            checks.append(Check(kind, name, ok, detail, [f"on {here}: {seen}"]))
    return checks


def meta_checks(configs: dict[str, upstream.Config], workdir: Path) -> list[Check]:
    """The plans are well formed, and every compiled family's smoke cover names exactly the
    compiled subpackages the Python set carries."""
    members: dict[str, set[str]] = {}
    found_sources: dict[str, dict[str, str]] = {}
    for package, cfg in configs.items():
        pair = sources.source_pair(cfg.component or package)
        if pair is None:
            continue  # the tarballs are not fetched for this shard: their members are not read
        if cfg.runner == "regrtest":
            got = cpython_suite.tarball_sources(pair[0])
            members[package], found_sources[package] = set(got), got
        else:
            members[package] = upstream.tarball_members(pair[0])
    checks: list[Check] = []
    try:
        stdlib = places.set_file("python-stdlib.zip")
        product = package_suites.product_packages(stdlib)
    except AssertionError as e:
        return [Check("meta", "plans", False, str(e)), Check("meta", "smoke-cover", False, str(e))]
    plan = shards.load()
    groups = {g for c in configs.values() for g in c.groups}
    # Every group runs on Linux in the release and on macOS where people work: a CPython
    # entry that differs by system records a result for both.
    systems_of = {g: {"darwin", "linux"} for g in groups}
    errors = upstream.rule_errors(
        configs,
        members=members,
        sources=found_sources,
        systems_of=systems_of,
        product=product,
    )
    errors += package_suites.lxml_errors(configs, members.get("lxml"))
    errors += package_suites.extra_errors(package_suites.KIT_EXTRA.read_text())
    errors += shards.errors(plan, groups | programs.GROUPS.keys())
    checks.append(Check("meta", "plans", not errors, report(errors, "plans"), errors))
    try:
        names = package_suites.builtin_names(workdir)
    except AssertionError as e:
        checks.append(Check("meta", "smoke-cover", False, str(e)))
        return checks
    families = [p for p, c in configs.items() if c.driver == "package" and c.keys.smoke_cover]
    errors = [] if families else ["no family carries a smoke cover"]
    for package in families:
        cfg = configs[package]
        compiled = package_suites.compiled_families(names, package_suites.top_name(cfg))
        errors += package_suites.cover_errors(package, cfg, compiled)
    checks.append(Check("meta", "smoke-cover", not errors, report(errors, "smoke cover"), errors))
    return checks


def _say(check: Check) -> None:
    word = "PASS" if check.ok else "FAIL"
    line = f"{word}  {check.kind:<11} {check.name}"
    if check.detail:
        line += "\n        " + check.detail.replace("\n", "\n        ")
    print(line, flush=True)


def _group_line(group: str, run) -> str:
    if isinstance(run, str) or run is None:
        return f"      group {group}: did not run"
    out = run.outcome
    return (
        f"      group {group}: fuel {run.fuel:,}, passes {out.passes}, "
        f"passed digest {out.passed_digest}, counts {json.dumps(out.counts, sort_keys=True)}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.suites")
    pick = parser.add_mutually_exclusive_group(required=True)
    pick.add_argument("--shard", help="a shard of shards.toml")
    pick.add_argument("--group", action="append", help="a group of a plan (repeatable)")
    pick.add_argument("--list", action="store_true", help="print the shards' names")
    args = parser.parse_args(argv)
    plan = shards.load()
    if args.list:
        print(json.dumps(list(plan)))
        return 0
    configs = upstream.load_all()
    package_of = {g: c.package for c in configs.values() for g in c.groups}
    if args.shard is not None:
        if args.shard not in plan:
            print(f"error: no shard {args.shard} in shards.toml", file=sys.stderr)
            return 2
        label, groups = args.shard, list(plan[args.shard].groups)
    else:
        unknown = [g for g in args.group if g not in package_of and g not in programs.GROUPS]
        if unknown:
            print(f"error: no plan has the group(s) {', '.join(unknown)}", file=sys.stderr)
            return 2
        label, groups = "groups-" + "-".join(args.group), list(args.group)
    started = time.monotonic()
    workdir = Path(tempfile.mkdtemp(prefix="shard-", dir=places.runs_dir()))
    checks: list[Check] = []
    counts: dict[str, dict[str, int]] = {}  # what each group of another program counted
    runner = Runner(workdir, configs)
    try:
        if label == shards.META:
            for c in meta_checks(configs, workdir):
                _say(c)
                checks.append(c)
        for group in groups:
            if group in programs.GROUPS:
                print(f"---- {group}", flush=True)
                mine, counts[group] = programs.run_group(group, workdir)
                line = f"      group {group}: {json.dumps(counts[group])}"
            else:
                cfg = configs[package_of[group]]
                print(f"---- {group} ({cfg.package})", flush=True)
                mine = group_checks(runner, cfg, group)
                line = _group_line(group, runner.runs.get(group))
            for c in mine:
                _say(c)
            print(line, flush=True)
            checks += mine
    finally:
        runner.close()
        from tests.suites import host_litter

        host_litter.remove(workdir)
    failed = [c for c in checks if not c.ok]
    if not checks:
        failed.append(Check("shard", label, False, "the shard selected no check"))
    minutes = (time.monotonic() - started) / 60
    out = places.BUILD / "suites" / "results"
    out.mkdir(parents=True, exist_ok=True)
    record = {
        "shard": label,
        "system": cpython_suite.system(),
        "minutes": round(minutes, 2),
        "groups": counts
        | {
            g: (
                {
                    "fuel": r.fuel,
                    "passes": r.outcome.passes,
                    "passed_digest": r.outcome.passed_digest,
                    "counts": r.outcome.counts,
                }
                if not isinstance(r, str)
                else {"error": r}
            )
            for g, r in runner.runs.items()
        },
        "checks": [
            {
                "kind": c.kind,
                "name": c.name,
                "ok": c.ok,
                "detail": c.detail,
                "found": c.found,
                "report": report(c.found, c.name),
            }
            for c in checks
        ],
    }
    (out / f"{label}.json").write_text(json.dumps(record, indent=1))
    print(
        f"{label}: {len(checks)} checks, {len(checks) - len(failed)} passed, "
        f"{len(failed)} failed, {minutes:.1f} minutes"
    )
    for c in failed:
        print(f"  failed: {c.kind} {c.name}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
