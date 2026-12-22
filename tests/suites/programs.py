"""The official test suites of the JavaScript and Perl programs, run in the sandbox.

JavaScript has test262, the language's own suite, and the scripts quickjs-ng tests itself with.
Perl has its core tests and those of the modules the program ships. Each test is a run of its own,
held to the limits below, and starts from what no other test has touched. It passes, or
`expected/programs/<program>.txt` lists it under the reason it cannot. A listed test that passes
fails the check as surely as a new failure does, so a list says what is true today.

A list is made of reasons. Each has a line that names it, what it is in words, and what the output
of each of its tests must show, so a test that fails in another way is not excused:

    [threads]
    # The sandbox has one thread.
    shows: Atomics is not defined
    built-ins/Atomics/wait/good-views.js strict
    built-ins/Atomics/notify/
    built-ins/ with Atomics.waitAsync 4
    t/op/threads.t 12

An entry is one test, a folder, or the tests of a folder that need one feature of test262. The
number is how much of it is right all the same, and none is 0. It counts the tests that pass, and
in Perl, where a test is a file of many results, the results that are ok. Any other number fails.
Where the clock decides a result, as in `28-29`, the entry gives the least and the most.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import tarfile
import tempfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import wasiverse
from tests.suites import places
from tests.suites.findings import Check, report
from tests.suites.sandbox import determinism

PINS = places.REPO / "guests" / "SHA256SUMS"
LISTS = places.EXPECTED / "programs"
DRIVER = places.IN_SANDBOX / "test262.js"

WORKERS = 4
# The fuel is what stops a test that does not end, at the same instruction on every machine. The
# time is a second bound, for a test that waits.
LIMITS: dict[str, Any] = {
    "max_fuel": 30 * 10**9,
    "timeout_s": 300.0,
    "max_memory_bytes": 1 << 30,
    "max_output_bytes": 64 << 20,
}


@dataclass(frozen=True)
class Outcome:
    name: str
    why: str  # how it failed, or nothing for a pass
    ok: int = 0  # the results it counted as ok
    fuel: int = 0


class Suite(Protocol):
    """A suite unpacked into a folder of its own, and its tests with the features each names."""

    source: str  # the archive, as the pin list names it

    def __init__(self, work: Path) -> None: ...

    def tests(self) -> dict[str, frozenset[str]]: ...

    def run(self, name: str) -> Outcome: ...


def pinned(source: str) -> tuple[str, str, str]:
    """The SHA-256, the name, and the URL of the one archive of a source, whatever its version."""
    lines = re.findall(r"^([0-9a-f]{64})  (\S+)  (\S+)$", PINS.read_text(encoding="utf-8"), re.M)
    (found,) = (line for line in lines if line[1].startswith(f"{source}-"))
    return found


def unpack(source: str, work: Path) -> Path:
    """Check a downloaded archive and unpack it under `work`. Returns its one top folder."""
    sha, name, _ = pinned(source)
    archive = places.DOWNLOADS / name
    assert archive.is_file(), f"{name} is not downloaded"
    assert places.sha256_file(archive) == sha, f"{name} is not the pinned file"
    into = work / source
    with tarfile.open(archive) as tar:
        tar.extractall(into, filter="data")
    (top,) = into.iterdir()
    return top


class Test262:
    """Every test starts from one snapshot, of a session that holds the helpers the tests load. That
    gives each a clean realm for less than half of what a start of the program costs."""

    source = "test262"
    folder = "test/"  # what the name of a test leaves out
    late = False  # whether an error after the last line, in a timer or a microtask, is a failure

    def __init__(self, work: Path) -> None:
        self.tree = unpack(self.source, work)
        helpers = self.tree / "harness"
        harness = {p.relative_to(helpers).as_posix(): _text(p) for p in helpers.rglob("*.js")}
        setup = f"const runTest = {_text(DRIVER)}({json.dumps(harness)});"
        with wasiverse.open_session("js", determinism=determinism(), **LIMITS) as session:
            made = session.run(setup)
            assert made.exit_code == 0, made.stderr.decode()
            self.snapshot = session.snapshot()
        self.fronts: dict[str, str] = {}

    def files(self) -> list[str]:
        found = (p.relative_to(self.tree).as_posix() for p in (self.tree / "test").rglob("*.js"))
        return sorted(name.removeprefix("test/") for name in found if "_FIXTURE" not in name)

    def modes(self, flags: list[str]) -> list[str]:
        """A test that says nothing of strict mode is run both without it and in it."""
        once = {"module", "raw", "noStrict", "onlyStrict"} & set(flags)
        return [""] if once else [" sloppy", " strict"]

    def tests(self) -> dict[str, frozenset[str]]:
        found = {}
        for file in self.files():
            front = self.fronts[file] = front_matter(_text(self.tree / (self.folder + file)))
            features = frozenset(front_list(front, "features"))
            found |= {file + m: features for m in self.modes(front_list(front, "flags"))}
        return found

    def spec(self, name: str, flags: list[str]) -> dict[str, Any]:
        """How a test is run, beside its source: as a module or not, and what is loaded first."""
        always = ["assert.js", "sta.js", *["doneprintHandle.js"] * ("async" in flags)]
        return {"module": "module" in flags, "includes": [] if "raw" in flags else always}

    def run(self, name: str) -> Outcome:
        file, _, mode = name.partition(" ")
        front = self.fronts[file]
        flags = front_list(front, "flags")
        test = self.spec(name, flags)
        test["includes"] += front_list(front, "includes")
        test["path"] = f"/tree/{self.folder}{file}"
        strict = mode == "strict" or "onlyStrict" in flags
        test["source"] = '"use strict";\n' * strict + _text(self.tree / (self.folder + file))
        with wasiverse.open_session(
            "js",
            snapshot=self.snapshot,
            grants=[wasiverse.Grant(str(self.tree), "/tree")],
            determinism=determinism(),
            **LIMITS,
        ) as session:
            done = session.run(f"runTest({json.dumps(test)})")
        why = f"stopped: {done.stopped}" if done.stopped else ""
        status = (done.exit_code or 0) if self.late else 0
        why = why or judge_js(done.stdout.decode(errors="replace"), front, status)
        return Outcome(name, why, int(not why), done.fuel_used or 0)


class QuickjsScripts(Test262):
    """The scripts quickjs-ng tests itself with. They say how to run them as test262's do."""

    source = "quickjs-ng"
    folder = ""
    late = True

    def files(self) -> list[str]:
        helpers = re.findall(r"^tests/\S+\.js$", _text(self.tree / "tests.conf"), re.M)
        found = {p.relative_to(self.tree).as_posix() for p in (self.tree / "tests").rglob("*.js")}
        return sorted(found - set(helpers))

    def modes(self, flags: list[str]) -> list[str]:
        return [""]

    def spec(self, name: str, flags: list[str]) -> dict[str, Any]:
        detect = "qjs:no-detect-module" not in flags
        return {"module": "if it parses as one" if detect else "module" in flags, "includes": []}


def _text(path: Path) -> str:
    return path.read_bytes().decode("utf-8")  # with the line ends the file has


def front_matter(source: str) -> str:
    """The part of a test262 file that says how to run it."""
    found = re.search(r"/\*---(.*?)---\*/", source, re.S)
    return re.sub(r"\r\n?", "\n", found[1]) if found else ""


def front_list(front: str, key: str) -> list[str]:
    """A list of the front matter, written on one line or an item a line."""
    found = re.search(rf"^ *{key}: *(?:\[([^\]]*)\]|((?:\n *- .*)+))", front, re.M)
    if not found:
        return []
    return re.findall(r"[^\s,]+", found[1] if found[1] is not None else found[2].replace("- ", " "))


def judge_js(said: str, front: str, status: int = 0) -> str:
    """How a test262 test failed, or nothing. A status other than 0 fails one that returned."""
    wanted = re.search(r"^ *negative:.*?^\s+type:\s*(\w+)", front, re.M | re.S)
    ends = re.findall(r"^@(returned|threw .*)$", said, re.M)
    if len(ends) != 1:
        return "did not end"
    if wanted:
        fine = ends[0].startswith(f"threw {wanted[1]}:")
        return "" if fine else f"{ends[0]}, not a {wanted[1]}"
    if ends[0] != "returned":
        return ends[0]
    if status:
        return f"exit {status} after it returned"
    if "async" in front_list(front, "flags"):
        answers = re.findall(r"^Test262:Async(.*)$", said, re.M)
        return "" if answers == ["TestComplete"] else "; ".join(answers) or "never called $DONE"
    return ""


class PerlTests:
    """Perl's source tree, as it is once Perl is built: `lib` is the library the program ships, with
    the tests the source keeps beside it, and `t/perl` is the program. Tests write into the tree, so
    each worker has its own, and what a test changed is put back before the next."""

    source = "perl"

    def __init__(self, work: Path) -> None:
        self.tree = unpack(self.source, work)
        shipped = places.program_file("perl", "perl-lib.zip")
        with zipfile.ZipFile(shipped) as library:
            for name in library.namelist():
                if found := re.match(r"lib/perl5/[\d.]+/(?:wasm32-wasi/)?(.+)", name):
                    file = self.tree / "lib" / found[1]
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.unlink(missing_ok=True)
                    file.write_bytes(library.read(name))
        shutil.copy(places.program_file("perl", "perl.wasm"), self.tree / "t" / "perl")
        self.trees: queue.SimpleQueue[tuple[Path, dict[str, tuple[int, int]]]] = queue.SimpleQueue()
        for n in range(WORKERS):
            copy = work / f"tree-{n}"
            shutil.copytree(self.tree, copy)
            self.trees.put((copy, inventory(copy)))

    def tests(self) -> dict[str, frozenset[str]]:
        """What Perl's own runner takes from the manifest: each test but those of the extensions the
        program is built without."""
        config = _text(self.tree / "lib" / "Config_heavy.pl")
        known, built = (
            set(re.search(rf"^{key}='(.*)'$", config, re.M)[1].split())  # type: ignore[index]
            for key in ("known_extensions", "extensions")
        )
        print(
            "No tests are run of",
            *sorted(known - built),
            "since the program is built without them.",
        )
        left_out = {name.replace("/", "-") for name in known - built}
        found = {}
        for line in _text(self.tree / "MANIFEST").splitlines():
            name = line.split("\t")[0]
            if not re.match(r"(?:t|lib|cpan|dist|ext)/(?:.+/)?(?:[^/]+\.t|test\.pl)$", name):
                continue
            parts = name.split("/")
            if name != "t/test.pl" and (len(parts) < 3 or parts[1] not in left_out):
                found[name] = frozenset[str]()
        return found

    def command(self, name: str) -> tuple[str, list[str]]:
        """The folder a test starts in and its arguments, as `t/TEST` chooses them."""
        runner = _text(self.tree / "t" / "TEST")
        first = (self.tree / name).open("rb").readline().decode("latin-1")
        taint = re.findall(r"#!.*\bperl.*\s-\w*([tT])", first)
        module = re.match(r"((?:cpan|dist|ext)/[^/]+)/(t/.*)", name)
        if module and module[1] != "ext/File-Glob":
            folder, file = module.groups()
            setup = "-MTestInit=U2T"
            for table, word in (("abs", ",A"), ("temp_no_core", ",NC")):
                named = re.search(rf"^my %{table} = \((.*?)^\s*\);", runner, re.M | re.S)
                assert named, f"t/TEST has no %{table}"
                if f"'../{folder}'" in named[1]:
                    setup += word
            args = ["-I../..", setup]
        elif name.startswith("t/"):
            folder, file = "t", name[2:]
            bare = file.startswith(("base/", "comp/", "run/"))
            args = [] if bare else ["-I..", "-MTestInit"]
        else:
            folder, file = "t", f"../{name}"
            args = ["-I..", "-MTestInit=U1" if name.startswith("lib/") else "-MTestInit"]
        return folder, [*args, *(f"-{switch}" for switch in taint), file]

    def run(self, name: str) -> Outcome:
        folder, args = self.command(name)
        tree, clean = self.trees.get()
        try:
            with tempfile.TemporaryDirectory(dir=tree.parent, prefix="root-") as root:
                Path(root, "tmp").mkdir()
                done = wasiverse.run(
                    "perl",
                    args,
                    root=root,
                    grants=[wasiverse.Grant(str(tree), "/perl", writable=True)],
                    cwd=f"/perl/{folder}",
                    # Tests of taint take the path as a value from outside.
                    env={"PATH": "/usr/bin:/bin"},
                    # The clock is the host's, since tests compare it with the times of files.
                    determinism=wasiverse.Determinism(seed=bytes(32), sort_readdir=True),
                    max_file_calls=None,
                    **LIMITS | {"max_fuel": 300 * 10**9},
                )
            restore(tree, clean, self.tree)
        finally:
            self.trees.put((tree, clean))
        ok, why = judge_tap(done.stdout.decode(errors="replace"), done.exit_code)
        if done.stopped is not None:
            why = f"stopped: {done.stopped}"
        if why:
            why += "\n" + done.stderr.decode(errors="replace")
        return Outcome(name, why, ok, done.fuel_used or 0)


def judge_tap(said: str, status: int | None) -> tuple[int, str]:
    """How many results a Perl test reports as ok, and how it failed, or nothing."""
    results = re.findall(r"^(not )?ok\b([^\n]*)", said, re.M)
    # A test still to do is marked on its own line, or by number in a plan of the older form.
    to_do = re.findall(r"\d+", " ".join(re.findall(r"^1\.\.\d+ todo ([\d ]+)", said, re.M)))
    bad = [
        text
        for failed, text in results
        if failed and not re.search(r"#\s*todo\b", text, re.I) and text.strip() not in to_do
    ]
    ok = len(results) - len(bad)
    plan = re.findall(r"^1\.\.(\d+)(.*)$", said, re.M)
    if len(plan) != 1:
        return ok, f"{len(plan)} plans, exit {status}"
    if plan[0][0] == "0":
        return ok, f"left itself out: {plan[0][1]}"
    if bad:
        return ok, f"{len(bad)} not ok:{bad[0]}, exit {status}"
    if len(results) != int(plan[0][0]) or status != 0:
        return ok, f"{len(results)} results of {plan[0][0]}, exit {status}"
    return ok, ""


def inventory(folder: Path, under: str = "") -> dict[str, tuple[int, int]]:
    """Every file and folder of a tree, with what changes when a file is written or replaced."""
    found = {}
    with os.scandir(folder) as entries:
        for entry in entries:
            name = under + entry.name
            if entry.is_dir(follow_symlinks=False):
                found[name] = (0, 0)
                found |= inventory(Path(entry.path), f"{name}/")
            else:
                at = entry.stat(follow_symlinks=False)
                found[name] = (at.st_ino, at.st_ctime_ns)
    return found


def restore(tree: Path, clean: dict[str, tuple[int, int]], source: Path) -> None:
    """Put back what a test changed in its tree."""
    now = inventory(tree)
    changed = {name for name in now.keys() | clean.keys() if now.get(name) != clean.get(name)}
    for name in sorted(changed & now.keys(), reverse=True):
        path = tree / name
        path.rmdir() if now[name] == (0, 0) else path.unlink()
    for name in sorted(changed & clean.keys()):
        if clean[name] == (0, 0):
            (tree / name).mkdir()
            continue
        shutil.copy2(source / name, tree / name)
        at = (tree / name).lstat()
        clean[name] = (at.st_ino, at.st_ctime_ns)


# What each group runs: a suite, and the folders of it. Every test of a suite is in one group.
GROUPS: dict[str, tuple[type[Suite], tuple[str, ...]]] = {
    "js-language": (Test262, ("language/",)),
    "js-built-ins": (Test262, ("built-ins/",)),
    "js-others": (Test262, ("annexB/", "harness/", "intl402/", "staging/")),
    "js-scripts": (QuickjsScripts, ("tests/",)),
    "perl-core": (PerlTests, ("t/", "lib/")),
    "perl-modules": (PerlTests, ("cpan/", "dist/", "ext/")),
}


PROGRAMS = {group: group.split("-")[0] for group in GROUPS}  # the program each group tests


@dataclass(frozen=True)
class Entry:
    name: str
    feature: str
    right: range

    def covers(self, name: str, features: frozenset[str]) -> bool:
        if self.feature and self.feature not in features:
            return False
        if self.name.endswith("/"):
            return name.startswith(self.name)
        return self.name in (name, name.split(" ")[0])


@dataclass
class Reason:
    id: str
    why: str = ""
    shows: str = "^(?!stopped)"
    entries: list[Entry] = field(default_factory=list)

    def explains(self, why: str) -> bool:
        """A stop is known by its first line alone, whatever the test wrote before it."""
        return bool(re.search(self.shows, why.split("\n")[0] if why.startswith("stopped") else why))


def read_reasons(path: Path) -> list[Reason]:
    reasons: list[Reason] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if named := re.fullmatch(r"\[([\w-]+)\]", line):
            reasons.append(Reason(named[1]))
        elif line.startswith("# "):
            reasons[-1].why += line[1:]
        elif line.startswith("shows: "):
            reasons[-1].shows = line.removeprefix("shows: ")
        elif line:
            entry = re.fullmatch(
                r"(\S+(?: sloppy| strict)?)(?: with (\S+))?(?: (\d+)(?:-(\d+))?)?", line
            )
            assert entry, f"{path.name}: {line}"
            least = int(entry[3] or 0)
            right = range(least, int(entry[4] or least) + 1)
            reasons[-1].entries.append(Entry(entry[1], entry[2] or "", right))
    return reasons


def judge(
    group: str, tests: dict[str, frozenset[str]], outcomes: list[Outcome], reasons: list[Reason]
) -> tuple[list[Check], dict[str, int]]:
    """The group's checks: no failure that no reason explains, and no entry that is out of date."""
    new = [] if outcomes else [f"{group} found no test"]
    listed: set[str] = set()
    checks = []
    for reason in reasons:
        mine = [e for e in reason.entries if e.name.startswith(GROUPS[group][1])]
        if not mine:
            continue
        found = []
        for entry in mine:
            covered = [o for o in outcomes if entry.covers(o.name, tests[o.name])]
            right = sum(o.ok for o in covered)
            what = f"{entry.name} with {entry.feature}" if entry.feature else entry.name
            if all(not o.why for o in covered):
                found.append(f"{what} passes" if covered else f"{what} names no test")
            elif right not in entry.right:
                found.append(f"{what} has {right} right, not {entry.right[0]}")
            listed |= {o.name for o in covered if o.why and reason.explains(o.why)}
        name = f"{group}/{reason.id}"
        checks.append(Check("class", name, not found, report(found, name), found))
    new += [
        f"{o.name}: {' '.join(o.why.split())[:300]}"
        for o in outcomes
        if o.why and o.name not in listed
    ]
    checks.insert(0, Check("group", group, not new, report(new, group), new))
    counts = {
        "tests": len(outcomes),
        "passed": sum(not o.why for o in outcomes),
        "listed": len(listed),
        "results": sum(o.ok for o in outcomes),
        "fuel": sum(o.fuel for o in outcomes),
    }
    return checks, counts


def run_group(group: str, workdir: Path) -> tuple[list[Check], dict[str, int]]:
    kind, folders = GROUPS[group]
    with tempfile.TemporaryDirectory(dir=workdir) as work:
        suite = kind(Path(work))
        tests = {n: f for n, f in suite.tests().items() if n.startswith(folders)}
        with ThreadPoolExecutor(WORKERS) as pool:
            outcomes = list(pool.map(suite.run, tests))
    return judge(group, tests, outcomes, read_reasons(LISTS / f"{PROGRAMS[group]}.txt"))
