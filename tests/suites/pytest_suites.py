"""numpy's and pandas' own tests, run inside the sandbox, and the plan of every suite:
CPython's (its runner is `cpython_suite`) and the other packages' (`driver = "package"`, a family
each, run by `package_suites`) included.

The suites stage the tests of the Python set's own pinned source trees (tarball members, and files
a recorded patch creates, only) with the pinned test kit into one read-only grant, `/upstream`,
and run pytest in the Python set, one sandbox run per group. The sandbox writes an outcome stream
(`in_sandbox/drive.py`); this module reads it, sorts each failure into the class that admits it,
and names everything else as a finding. Each class and each trap is its own check against its
expected list; a group admits nothing by itself.

A test run alone is a test the plan takes out of its group's run and runs in a second run inside
the group's check, within a cap of its own: its outcomes count with the group's. numpy's string
comparisons are one, since their cases alone take a large share of the group's fuel.
"""

from __future__ import annotations

import json
import re
import shutil
import tarfile
import tempfile
import tomllib
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from tests_wasiverse.suites import findings as found_report
from tests_wasiverse.suites import host_litter, places, sandbox, sources, tiers

HERE = places.PLANS
KIT = HERE / "kit.txt"
EXPECTED = places.EXPECTED
WHEELS = places.KIT_WHEELS
PACKAGES = ("numpy", "pandas", "python")
# The compiled packages' own suites, one family (grant, stage, budget) each.
COMPILED_SUITES = (
    "matplotlib",
    "contourpy",
    "pillow",
    "kiwisolver",
    "lxml",
    "regex",
    "scipy",
    "scikit-learn",
    "statsmodels",
)
# The pure-Python packages' own suites, from their test sources (package_suites), one family each.
PURE_SUITES = (
    "fonttools", "pyparsing", "cycler", "packaging", "python-dateutil", "six", "tzdata",
    "openpyxl", "et-xmlfile", "xlsxwriter", "xlrd", "pypdf", "beautifulsoup4", "soupsieve",
    "html5lib", "webencodings", "defusedxml", "xmltodict", "pyyaml", "tomli-w", "jinja2",
    "markupsafe", "tabulate", "charset-normalizer", "networkx", "patsy", "sympy", "mpmath",
    "attrs", "more-itertools", "toolz", "tqdm", "typing-extensions", "joblib", "cloudpickle",
    "threadpoolctl", "narwhals", "seaborn", "reportlab", "formulaic", "interface-meta", "wrapt",
    "python-docx", "python-pptx",
    "pdfplumber", "pdfminer-six", "xarray",
    "tinycss2", "cssselect2", "imageio", "cairocffi", "cairosvg",
    "plotly",
    "pydantic-core", "pydantic", "annotated-types", "typing-inspection",
    "rpds-py", "referencing", "jsonschema-specifications", "jsonschema",
    "segno", "qrcode-artistic", "python-barcode", "icalendar",
    "python-calamine",
)  # fmt: skip
PACKAGE_SUITES = COMPILED_SUITES + PURE_SUITES
GRANT = "/upstream"
STREAM = "tmp/upstream/outcomes.txt"  # in the guest's root
TIER = "normal"  # a group without `tier` is in the normal tier
TIERS = ("normal", "release")
TRAP_FUEL = 5 * 10**10
ENV = {"TMPDIR": "/tmp", "HOME": "/tmp"}
OUTCOMES = ("failed", "error")


# ---------------------------------------------------------------------------------------------
# The plans: plans/<package>.toml


@dataclass(frozen=True)
class Group:
    name: str
    paths: tuple[str, ...]
    fuel: int
    modules: tuple[str, ...] = ()  # a regrtest group's plan, in run order
    list_file: str = ""
    tier: str = "normal"  # "release": the rest of the suite beside the normal selection
    release_by: str = ""  # a pytest release group's kind, "marker" or "keyword"
    selects_nothing: str = ""  # a marker release group kept as a guard: why it may run no test
    smoke: str | None = None  # a smoke family's normal group: why it is the package's smoke


@dataclass(frozen=True)
class ReleaseSelect:
    """Tests the project runs in the release tier: within `files`, those matching `keyword` that
    the family's normal marker selects."""

    files: tuple[str, ...]
    keyword: str
    reason: str


@dataclass(frozen=True)
class NotSelected:
    files: tuple[str, ...]
    reason: str
    modules: tuple[str, ...] = ()  # regrtest modules listed nowhere


@dataclass(frozen=True)
class Trap:
    id: str
    node: str  # a node id, a node-id prefix or a file
    reason: str
    group: str = ""  # its group: a regrtest trap's, and any in a family with release groups
    test: str = ""  # a regrtest trap's full test id, or
    module: str = ""  # its whole module
    # how the entry's own run is expected to end: "out of fuel" at the entry's node (a test that
    # does not finish within its cap), or "" for a regrtest entry, which records the trap it allows
    ends: str = ""

    @property
    def file(self) -> str:
        return self.node.split("::", 1)[0]


@dataclass(frozen=True)
class FuelFact:
    """A test run alone, in a run and a fuel cap of its own, since its cases alone would take a
    large share of its group's cap. `node` is `file::function` (or `file::Class::function`), a
    parametrized test: the group deselects `node[`, and the entry's own run runs `node`. `fuel` is
    that run's cap."""

    id: str
    group: str
    node: str
    fuel: int
    reason: str

    @property
    def file(self) -> str:
        return self.node.split("::", 1)[0]

    def owns(self, node: str) -> bool:
        """Whether a test's node id is one of the entry's cases."""
        return node.startswith(self.node + "[")


@dataclass(frozen=True)
class Klass:
    """Failures of one cause in one group. An ordinary class claims every outcome that fits it and
    no earlier class, and its list file holds its members. A node-limited class names its tests
    (`nodes`): it claims theirs alone, before any other class, and those tests must fail or error
    for its cause in every run; its list is its nodes. It is for tests whose outcome the run's
    timing chooses among its causes, and nothing else.

    An ordinary class may also name, in `collector_moves`, tests that the collector's timing moves
    into it, into a sibling class or to a pass: the class check leaves those out, and holds every
    other member exactly; the group's passes count and passed digest leave them out, and the
    record lists each with its outcomes. It is for tests on which a leaked object's collection
    lands wherever the set's allocations put it, and nothing else."""

    id: str
    group: str
    outcome: str  # "failed" or "error"; empty when `outcomes` names them
    match: str
    reason: str
    nodes: tuple[str, ...] | None = None  # a node-limited class's tests
    outcomes: tuple[str, ...] = ()  # a node-limited class's outcomes, in place of `outcome`
    collector_moves: tuple[str, ...] | None = None  # tests the collector's timing moves in and out

    def claims(self, outcome: str) -> bool:
        return outcome in (self.outcomes or (self.outcome,))


def klass_of(e: dict) -> Klass:
    """A class from its TOML table."""
    nodes = e.get("nodes")
    return Klass(
        e["id"],
        e["group"],
        e.get("outcome", ""),
        e["match"],
        e["reason"],
        None if nodes is None else tuple(nodes),
        tuple(e.get("outcomes", ())),
        None if "collector_moves" not in e else tuple(e["collector_moves"]),
    )


@dataclass(frozen=True)
class Config:
    package: str
    marker: str
    args: list[str]
    path_packages: list[str]
    markers: list[str]
    support: list[str]
    groups: dict[str, Group]
    not_selected: list[NotSelected]
    traps: list[Trap]
    expected: list[Klass]
    runner: str = "pytest"
    component: str = ""
    grant: str = GRANT
    resources: str = ""
    options: tuple[str, ...] = ()
    warnings: str = ""
    deselected: list = field(default_factory=list)
    environment: list = field(default_factory=list)
    host_dependent: list = field(default_factory=list)
    fuel_facts: list[FuelFact] = field(default_factory=list)  # each run alone, in its own cap
    driver: str = "upstream"  # "package": the packages' own families, read by package_suites
    keys: object = None  # package_suites.PackageKeys when driver == "package"
    release_marker: str = ""  # the -m its marker release groups run
    excluded_marker: str = ""  # what no tier runs, for a capability the guest lacks
    excluded_reason: str = ""
    release_select: list[ReleaseSelect] = field(default_factory=list)
    release_resources: str = ""  # regrtest: the resources its release groups enable
    release_entries: list = field(default_factory=list)  # regrtest: the release lists' ids

    def classes(self, group: str) -> list[Klass]:
        return [k for k in self.expected if k.group == group]

    def facts(self, group: str) -> list[FuelFact]:
        return [f for f in self.fuel_facts if f.group == group]


def _fuel_facts(raw: dict) -> list[FuelFact]:
    return [
        FuelFact(
            f["id"],
            f["group"],
            f["node"],
            int(f["fuel"]),
            f.get("reason", ""),
        )
        for f in raw.get("fuel_fact", [])
    ]


def load(package: str, directory: Path = HERE) -> Config:
    raw = tomllib.loads((directory / f"{package}.toml").read_text())
    if raw.get("runner", "pytest") == "regrtest":
        return _load_regrtest(raw, directory)
    if raw.get("driver") == "package":
        from tests_wasiverse.suites import package_suites

        return package_suites.load(raw, directory)
    return from_raw(raw, directory)


def group_of(name: str, g: dict) -> Group:
    """A pytest family's group, its tier fields read as the TOML gives them."""
    return Group(
        name,
        tuple(g.get("paths", [])),  # an item group (a package family's) names none
        int(g["fuel"]),
        tier=g.get("tier", TIER),
        release_by=g.get("release_by", ""),
        selects_nothing=g.get("selects_nothing", ""),
        smoke=g.get("smoke"),
    )


def tier_fields(raw: dict) -> dict:
    """The family's release-tier keys, as Config takes them."""
    return {
        "release_marker": raw.get("release_marker", ""),
        "excluded_marker": raw.get("excluded_marker", ""),
        "excluded_reason": raw.get("excluded_reason", ""),
        "release_select": [
            ReleaseSelect(tuple(e.get("files", [])), e.get("keyword", ""), e.get("reason", ""))
            for e in raw.get("release_select", [])
        ],
    }


def from_raw(raw: dict, directory: Path = HERE) -> Config:
    """numpy's and pandas' kind of family, from its parsed TOML."""
    return Config(
        package=raw["package"],
        marker=raw["marker"],
        args=list(raw.get("args", [])),
        path_packages=list(raw["path_packages"]),
        markers=list(raw.get("markers", [])),
        support=list(raw.get("support", [])),
        groups={name: group_of(name, g) for name, g in raw.get("groups", {}).items()},
        not_selected=[
            NotSelected(tuple(n["files"]), n["reason"]) for n in raw.get("not_selected", [])
        ],
        traps=[
            Trap(t["id"], t["node"], t["reason"], t.get("group", ""), ends=t.get("ends", ""))
            for t in raw.get("trap", [])
        ],
        expected=[klass_of(e) for e in raw.get("expected", [])],
        fuel_facts=_fuel_facts(raw),
        **tier_fields(raw),
    )


def _load_regrtest(raw: dict, directory: Path) -> Config:
    from tests_wasiverse.suites import cpython_suite

    deselected, environment, hosts = cpython_suite.entries_from(raw)
    groups, entries = cpython_suite.groups_from(raw, directory)
    return Config(
        package=raw["package"],
        marker="",
        args=[],
        path_packages=[],
        markers=[],
        support=[],
        groups=groups,
        not_selected=[
            NotSelected((), n["reason"], tuple(n["modules"])) for n in raw.get("not_selected", [])
        ],
        traps=[
            Trap(
                t["id"],
                "",
                t["reason"],
                t["group"],
                t.get("test", ""),
                t.get("module", ""),
            )
            for t in raw.get("trap", [])
        ],
        expected=[klass_of(e) for e in raw.get("expected", [])],
        runner="regrtest",
        component=raw["component"],
        grant=raw["grant"],
        resources=raw["resources"],
        options=tuple(raw.get("options", [])),
        warnings=raw.get("warnings", ""),
        deselected=deselected,
        environment=environment,
        host_dependent=hosts,
        fuel_facts=_fuel_facts(raw),  # refused by the rules: a regrtest suite has none
        release_resources=raw.get("release_resources", ""),
        release_entries=entries,
    )


def load_all(directory: Path = HERE) -> dict[str, Config]:
    names = PACKAGES + tuple(p for p in PACKAGE_SUITES if (directory / f"{p}.toml").is_file())
    return {p: load(p, directory) for p in names}


def list_path(klass: Klass, expected_dir: Path = EXPECTED) -> Path:
    return expected_dir / klass.group / f"{klass.id}.txt"


def class_list(klass: Klass, expected_dir: Path = EXPECTED) -> list[str]:
    """A class's node ids: a node-limited class's own nodes, any other's list file."""
    if klass.nodes is not None:
        return sorted(klass.nodes)
    return read_list(list_path(klass, expected_dir))


def read_list(path: Path) -> list[str]:
    """A class's node ids, one per line; a missing file is an empty list."""
    if not path.is_file():
        return []
    return [line for line in path.read_text().splitlines() if line.strip()]


# ---------------------------------------------------------------------------------------------
# The test kit

KIT_LINE = re.compile(r"([0-9a-f]{64})  (https://\S+)")
WHEEL_NAME = re.compile(r"[A-Za-z0-9_.]+-[A-Za-z0-9_.!+]+-(py3|py2\.py3)-none-any\.whl")


def kit_entries(text: str) -> list[tuple[str, str, str]]:
    """(sha256, url, file name) per line."""
    out = []
    for line in text.splitlines():
        m = KIT_LINE.fullmatch(line.strip())
        if m:
            out.append((m[1], m[2], m[2].rsplit("/", 1)[1]))
    return out


def kit_errors(text: str) -> list[str]:
    errors = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        m = KIT_LINE.fullmatch(line)
        if not m:
            errors.append(f"kit.txt:{n}: not '<64 hex>  <url>': {line[:80]!r}")
            continue
        url = m[2]
        if not url.startswith("https://files.pythonhosted.org/"):
            errors.append(f"kit.txt:{n}: not a files.pythonhosted.org URL: {url}")
        elif not WHEEL_NAME.fullmatch(url.rsplit("/", 1)[1]):
            errors.append(f"kit.txt:{n}: not a py3-none-any wheel: {url.rsplit('/', 1)[1]}")
    return errors


def kit_met(kit: Path = KIT, wheels: Path = WHEELS) -> bool:
    """Every wheel of kit.txt is in `wheels` with its SHA-256 (the need `upstream kit`)."""
    try:
        entries = kit_entries(kit.read_text())
    except OSError:
        return False
    return bool(entries) and all(
        (wheels / name).is_file() and places.sha256_file(wheels / name) == sha
        for sha, _, name in entries
    )


def safe_unzip(wheel: Path, dest: Path) -> None:
    """Unpack a wheel; refuse an absolute member name or any member with a `..` part."""
    with zipfile.ZipFile(wheel) as z:
        names = z.namelist()
        for name in names:
            parts = re.split(r"[\\/]", name)
            if name.startswith(("/", "\\")) or re.match(r"[A-Za-z]:", name) or ".." in parts:
                raise ValueError(f"{wheel.name}: member {name!r} refused (outside its folder)")
            host_litter.refuse(name, wheel.name)  # the seal's cleanup must never meet it
        dest.mkdir(parents=True, exist_ok=True)
        for info in z.infolist():
            target = dest / info.filename
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(z.read(info))


# ---------------------------------------------------------------------------------------------
# The tie to the Python set and the member filter

TARBALL = {
    "numpy": re.compile(r"numpy-[\w.]+\.tar\.gz"),
    "pandas": re.compile(r"pandas-[\w.]+\.tar\.gz"),
    "python": re.compile(r"Python-\d+\.\d+\.\d+\.tar\.xz"),
    # the compiled packages' pinned sdists
    "matplotlib": re.compile(r"matplotlib-[\w.]+\.tar\.gz"),
    "contourpy": re.compile(r"contourpy-[\w.]+\.tar\.gz"),
    "pillow": re.compile(r"pillow-[\w.]+\.tar\.gz"),
    "kiwisolver": re.compile(r"kiwisolver-[\w.]+\.tar\.gz"),
    "lxml": re.compile(r"lxml-[\w.]+\.tar\.gz"),
    "regex": re.compile(r"regex-[\w.]+\.tar\.gz"),
    "scipy": re.compile(r"scipy-[\w.]+\.tar\.gz"),
    "scikit-learn": re.compile(r"scikit_learn-[\w.]+\.tar\.gz"),
    "statsmodels": re.compile(r"statsmodels-[\w.]+\.tar\.gz"),
}


def tree_top(tarball: Path) -> str:
    """The folder a source tarball unpacks to: its name less `.tar.gz` or `.tar.xz`."""
    return tarball.name.removesuffix(".tar.gz").removesuffix(".tar.xz")


def repo_patches(top: str, repo: Path = places.REPO) -> dict[str, str]:
    """The repository's patches for a tree, as MANIFEST names them: {path: sha256}."""
    folder = repo / "recipes" / "patches" / top
    return {
        p.relative_to(repo).as_posix(): places.sha256_file(p)
        for p in sorted(folder.glob("[0-9][0-9][0-9][0-9]-*.patch"))
    }


def tie_errors(
    package: str,
    manifest: places.Manifest,
    tarball: Path,
    patches: dict[str, str],
    tarball_sha: str | None = None,
) -> list[str]:
    """Why the tests (from `tarball` and `patches`) are not the artifact's; empty when they are."""
    errors = []
    built = {n: s for n, s in manifest.pins.items() if TARBALL[package].fullmatch(n)}
    sha = tarball_sha or places.sha256_file(tarball)
    if tarball.name not in built:
        names = ", ".join(sorted(built)) or f"no {package} tarball"
        errors.append(f"tests from {tarball.name}, artifact built from {names}")
    elif built[tarball.name] != sha:
        errors.append(
            f"tests from {tarball.name} SHA-256 {sha[:12]}, artifact built from "
            f"{tarball.name} SHA-256 {built[tarball.name][:12]}"
        )
    top = tree_top(tarball)
    prefix = f"recipes/patches/{top}/"
    recorded = {
        p: s for p, s in manifest.recipes.items() if p.startswith(prefix) and p.endswith(".patch")
    }
    for p in sorted(set(recorded) | set(patches)):
        if recorded.get(p) != patches.get(p):
            mine = (patches.get(p) or "absent")[:12]
            theirs = (recorded.get(p) or "absent")[:12]
            errors.append(f"tests carry patch {p} {mine}, artifact built with {theirs}")
    return errors


def tarball_members(tarball: Path) -> set[str]:
    """Every regular file the tarball holds, relative to its top folder."""
    out = set()
    with tarfile.open(tarball) as t:
        for m in t:
            parts = m.name.split("/", 1)
            if m.isfile() and len(parts) == 2 and parts[1]:
                out.add(parts[1])
    return out


def patch_created(text: str) -> set[str]:
    """Files a patch creates: its `+++ b/<path>` lines whose `---` side is /dev/null."""
    out, prev = set(), ""
    for line in text.splitlines():
        if line.startswith("+++ ") and prev.strip() == "--- /dev/null":
            name = line[4:].split("\t", 1)[0].strip()
            out.add(name[2:] if name.startswith("b/") else name)
        prev = line
    return out


def _ancestors(rel: str) -> list[str]:
    """The folders from the first `tests` folder above `rel` down to `rel`'s parent."""
    parts = PurePosixPath(rel).parts
    if "tests" not in parts:
        return []
    start = parts.index("tests")
    return ["/".join(parts[: i + 1]) for i in range(start, len(parts) - 1)]


def staged_folders(cfg: Config) -> list[str]:
    folders = {p for g in cfg.groups.values() for p in g.paths}
    folders |= {str(PurePosixPath(t.file).parent) for t in cfg.traps}
    return sorted(f for f in folders if not any(f.startswith(o + "/") for o in folders))


def stage(cfg: Config, tree: Path, allowed: set[str], dest: Path) -> list[str]:
    """Copy the groups' and traps' folders, their `tests` ancestors' __init__.py and conftest.py,
    and the support files from `tree` to `dest`, members only. Returns what was left out."""
    wanted: set[str] = set(cfg.support)
    left_out: list[str] = []
    for folder in staged_folders(cfg):
        root = tree / folder
        for p in sorted(root.rglob("*")):
            if p.is_dir():
                continue
            rel = p.relative_to(tree).as_posix()
            if rel in allowed:
                wanted.add(rel)
            elif not host_litter.unrecorded(rel):  # no fact holds litter or bytecode
                left_out.append(rel)
        for anc in _ancestors(folder + "/x"):
            wanted |= {f"{anc}/__init__.py", f"{anc}/conftest.py"} & allowed
    for rel in sorted(wanted):
        if rel not in allowed or not (tree / rel).is_file():
            continue
        host_litter.refuse(rel, tree.name)  # the seal's cleanup must never meet it
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(tree / rel, target)
    return sorted(left_out)


def preopens(stage_root: Path) -> list[tuple[str, Path, bool]]:
    """The one grant every group and trap check gets: the stage, read-only, at /upstream."""
    return [(GRANT, stage_root, False)]


# ---------------------------------------------------------------------------------------------
# The argv


def _abs(rel: str) -> str:
    return f"{GRANT}/tests/{rel}"


def group_spec(cfg: Config, group: Group) -> dict:
    inside = [p + "/" for p in group.paths]
    mine = lambda f: any(f.startswith(p) for p in inside)  # noqa: E731
    ignores = [f for n in cfg.not_selected for f in n.files if mine(f)]
    ignores += [t.node for t in cfg.traps if "::" not in t.node and mine(t.node)]
    ignores += tiers.smoke_ignores(cfg, group)  # a path release group leaves the smoke files
    deselects = [t.node for t in cfg.traps if "::" in t.node and mine(t.node)]
    deselects += [f.node + "[" for f in cfg.facts(group.name)]  # its cases only
    return {
        "path_packages": cfg.path_packages,
        "markers": cfg.markers,
        "args": [
            *(["-m", m] if (m := tiers.marker_of(cfg, group)) or group.tier == "normal" else []),
            *cfg.args,
            *[_abs(p) for p in group.paths],
            *[f"--ignore={_abs(f)}" for f in dict.fromkeys(ignores)],
            *[f"--deselect={d}" for d in deselects],
            *[f"-k{k}" for k in [tiers.keyword_arg(cfg, group, None)] if k is not None],
        ],
    }


def trap_spec(cfg: Config, trap: Trap) -> dict:
    """The entry alone, with no marker: whatever it names runs."""
    return {
        "path_packages": cfg.path_packages,
        "markers": cfg.markers,
        "args": [*cfg.args, _abs(trap.node)],
    }


def fact_spec(cfg: Config, fact: FuelFact) -> dict:
    """The entry alone, under its group's marker and tier filter, so it runs exactly the cases
    its group would have run."""
    group = cfg.groups[fact.group]
    k = tiers.keyword_arg(cfg, group, None)
    return {
        "path_packages": cfg.path_packages,
        "markers": cfg.markers,
        "args": [
            "-m",
            tiers.marker_of(cfg, group),
            *cfg.args,
            _abs(fact.node),
            *([f"-k{k}"] if k is not None else []),
        ],
    }


def judge_specs(cfg: Config) -> dict[str, dict]:
    """Every JSON a family's stage holds, by name: each group's, both tiers', each trap's and
    each fuel fact's. The tier a run judges never changes what is staged, so a normal row's fuel
    is the same in a normal run and a release run."""
    out = {g.name: group_spec(cfg, g) for g in cfg.groups.values()}
    out |= {t.id: trap_spec(cfg, t) for t in cfg.traps}
    out |= {f.id: fact_spec(cfg, f) for f in cfg.fuel_facts}
    return out


def guest_argv(package: str, name: str) -> list[str]:
    return ["-u", f"{GRANT}/judge/drive.py", package, name]


# ---------------------------------------------------------------------------------------------
# The stream and what a group's run means


@dataclass
class Stream:
    outcomes: list[tuple[str, str, str]] = field(default_factory=list)  # (outcome, node, reason)
    collect_errors: list[tuple[str, str]] = field(default_factory=list)
    profile: str | None = None
    modules: list[tuple[str, str]] = field(default_factory=list)
    exit_code: int | None = None
    open_node: str | None = None  # the last S or C line: what ran when the stream ended
    started: list[str] = field(default_factory=list)  # every S and C node, in order


def parse_stream(text: str) -> Stream:
    s = Stream()
    current = None
    for line in text.splitlines():
        kind, _, rest = line.partition(" ")
        if kind == "C":
            s.open_node = rest
            s.started.append(rest)
        elif kind == "S":
            s.open_node = current = rest
            s.started.append(rest)
        elif kind == "R":
            outcome, _, tail = rest.partition(" ")
            if current is not None and (
                tail.startswith(current + " -- ") or tail.rstrip() == current + " --"
            ):
                node, reason = current, tail[len(current) + 4 :]
            else:
                node, _, reason = tail.partition(" -- ")
            s.outcomes.append((outcome, node, reason.strip()))
        elif kind == "X":
            node, _, reason = rest.partition(" -- ")
            s.collect_errors.append((node, reason.strip()))
        elif kind == "P":
            s.profile = rest
        elif kind == "M":
            name, _, f = rest.partition(" ")
            s.modules.append((name, f))
        elif kind == "E":
            try:
                s.exit_code = int(rest)
            except ValueError:
                s.exit_code = -1
    return s


@dataclass(frozen=True)
class GuestRun:
    exit_code: int | None
    trapped: str | None
    cause: str | None
    fuel: int
    stdout: str
    stderr_tail: str


@dataclass
class GroupOutcome:
    findings: list[str]
    members: dict[str, list[str]]
    passes: int
    passed_digest: str
    counts: dict[str, int]
    finished: bool
    # each test the group's classes name as the collector's moves, with its outcomes this run
    # (none when it did not run): recorded, and never in `passes` or `passed_digest`
    moves: dict[str, list[str]] | None = None


def _counted(passed: list[str], moves: dict[str, list[str]] | None) -> list[str]:
    """The passed ids `passes` and `passed_digest` count: every one but the collector's moves."""
    return [n for n in passed if n not in (moves or {})]


def _moves(stream: Stream, classes: list[Klass]) -> dict[str, list[str]] | None:
    named = sorted({n for k in classes for n in k.collector_moves or ()})
    if not named:
        return None
    seen: dict[str, list[str]] = {n: [] for n in named}
    for outcome, node, _ in stream.outcomes:
        if node in seen:
            seen[node].append(outcome)
    return {n: sorted(o) for n, o in seen.items()}


# The values an id can carry that a run draws afresh: a uuid4 drawn at import, an object's address
# in its repr, and a set's members, shown in hash order. `drawn_form` reads each uuid and address
# as `*` and lists each set display's members (braces with no colon) in sorted order; everything
# else stays as it is: for a group whose `drawn_ids` says so only.
DRAWN = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|(?<= at )0x[0-9a-f]+"
)
SET_DISPLAY = re.compile(r"\{([^{}:]*)\}")


def drawn_form(node: str) -> str:
    masked = DRAWN.sub("*", node)
    return SET_DISPLAY.sub(lambda m: "{" + ", ".join(sorted(m[1].split(", "))) + "}", masked)


def passed_digest(nodes: list[str]) -> str:
    return places.sha256_bytes("\n".join(sorted(nodes)).encode())[:12]


def _ended(stream: Stream, run: GuestRun) -> list[str]:
    """How the session ended, when it did not end normally."""
    if run.trapped:
        where = stream.open_node if stream.open_node is not None else "start"
        if run.trapped == "out of fuel":
            return [f"out of fuel at {where}"]
        return [f"trap: {run.cause or run.trapped} at {where}"]
    if stream.exit_code is None:
        return [f"no E line: the session did not finish (exit {run.exit_code}; {run.stderr_tail})"]
    return []


def trap_findings(stream: Stream, run: GuestRun, entry: str) -> list[str]:
    """A trap check's findings: the trap (or fuel) that ended the entry's session; or, when it
    did not trap, a session that did not finish or never started anything under the entry's
    node id (a renamed test, nothing collected, a usage error), which guards nothing.
    The entry is a node id, a node-id prefix or a file, as `--deselect` reads it."""
    if run.trapped:
        return _ended(stream, run)
    if stream.exit_code is None:
        return _ended(stream, run)
    if not any(node.startswith(entry) for node in stream.started):
        return [f"the entry ran nothing: {entry} (pytest exit code {stream.exit_code})"]
    return []


def _profile_ok(profile: str) -> bool:
    fields = dict(p.partition("=")[::2] for p in profile.split())
    return fields.get("derandomize") == "True" and fields.get("database") == "None"


def _limited_finding(k: Klass, rx: re.Pattern, outcome: str, node: str, reason: str) -> str:
    """Why an outcome of a node-limited class's test is not the class's, or "" when it is: the
    test must fail or error for the class's cause, so a pass, a skip or another cause is a
    finding, never handed to an ordinary class."""
    if k.claims(outcome) and rx.search(reason):
        return ""
    if outcome in OUTCOMES:
        return f"unexpected {outcome} {node} — {reason}"
    return f"{outcome} {node}, which class {k.id} says fails"


def judge_group(stream: Stream, run: GuestRun, classes: list[Klass]) -> GroupOutcome:
    findings: list[str] = []
    members: dict[str, list[str]] = {k.id: [] for k in classes}
    compiled = [(k, re.compile(k.match)) for k in classes]
    limited = {n: (k, rx) for k, rx in compiled if k.nodes is not None for n in k.nodes}
    ordinary = [(k, rx) for k, rx in compiled if k.nodes is None]
    for outcome, node, reason in stream.outcomes:
        if node in limited:
            k, rx = limited[node]
            finding = _limited_finding(k, rx, outcome, node, reason)
            if finding:
                findings.append(finding)
            else:
                members[k.id].append(node)
            continue
        if outcome not in OUTCOMES:
            continue  # pass, skip, xfail, non-strict xpass: upstream's own outcomes
        k = next((k for k, rx in ordinary if k.claims(outcome) and rx.search(reason)), None)
        if k is not None:
            members[k.id].append(node)
        else:
            findings.append(f"unexpected {outcome} {node} — {reason}")
    findings += [f"collection error {node} — {why}" for node, why in stream.collect_errors]
    ended = _ended(stream, run)
    findings += ended
    if not ended:
        code = stream.exit_code
        if code == 3 or "INTERNALERROR" in run.stdout:
            findings.append(f"INTERNALERROR (pytest exit code {code})")
        elif code not in (0, 1):
            findings.append(f"pytest exit code {code}")
        if run.exit_code != 0:
            findings.append(f"guest exit {run.exit_code} after the E line")
        if stream.profile is None:
            findings.append("no P line: collection did not finish")
        elif not _profile_ok(stream.profile):
            findings.append(
                f"hypothesis profile not derandomized or with a database: {stream.profile}"
            )
    for name, f in stream.modules:
        if "tests" not in name.split(".") and name != "pandas.conftest":
            findings.append(f"a product module came from the grant: {name} {f}")
    moves = _moves(stream, classes)
    passed = _counted([n for o, n, _ in stream.outcomes if o == "passed"], moves)
    return GroupOutcome(
        findings=findings,
        members={k: sorted(set(v)) for k, v in members.items()},
        passes=len(passed),
        passed_digest=passed_digest(passed),
        counts=dict(sorted(Counter(o for o, _, _ in stream.outcomes).items())),
        finished=not ended,
        moves=moves,
    )


def _tests(stream: Stream) -> list[str]:
    return list(dict.fromkeys(n for _, n, _ in stream.outcomes))


def fact_findings(group: Stream, alone: Stream, fact: FuelFact) -> list[str]:
    """Whether the entry's cases ran exactly once: none in the group's session, and in
    its own session at least one of them and nothing else."""
    where = f"fuel fact {fact.id}"
    found = [f"{where}: {n} also ran in the group" for n in _tests(group) if fact.owns(n)]
    mine = _tests(alone)
    if not any(fact.owns(n) for n in mine):
        found.append(f"{where}: its session ran nothing of {fact.node}")
    found += [f"{where}: its session ran {n}, outside the entry" for n in mine if not fact.owns(n)]
    return found


def combine(parts: list[tuple[Stream, GroupOutcome, str]], extra: list[str]) -> GroupOutcome:
    """One group's outcome from its sessions, the group's own and each fuel fact's:
    findings keep their session's prefix; members, counts and passes add up; the digest is of every
    counted passed id (the collector's moves are listed with their outcomes, not counted), so it is
    the one a single session gives when nothing else changed."""
    moves: dict[str, list[str]] | None = None
    for _, outcome, _ in parts:
        if outcome.moves is not None:
            moves = moves or {}
            for n, seen in outcome.moves.items():
                moves[n] = sorted(moves.get(n, []) + seen)
    passed = _counted([n for s, _, _ in parts for o, n, _ in s.outcomes if o == "passed"], moves)
    members: dict[str, set[str]] = {}
    counts: Counter[str] = Counter()
    findings: list[str] = []
    for _, outcome, prefix in parts:
        findings += [prefix + f for f in outcome.findings]
        for k, v in outcome.members.items():
            members.setdefault(k, set()).update(v)
        counts.update(outcome.counts)
    return GroupOutcome(
        findings=findings + extra,
        members={k: sorted(v) for k, v in members.items()},
        passes=len(passed),
        passed_digest=passed_digest(passed),
        counts=dict(sorted(counts.items())),
        finished=all(outcome.finished for _, outcome, _ in parts),
        moves=moves,
    )


def class_findings(
    actual: list[str], listed: list[str], moves: tuple[str, ...] | None = None
) -> list[str]:
    """One finding per member, plus `+id` for each not in the list and `-id` for each listed but
    gone; none when the class is empty. The tests the
    collector moves (`moves`) are left out, members or not, so they are never a finding."""
    actual = [n for n in actual if n not in (moves or ())]
    if not actual:
        return []
    now, was = sorted(set(actual)), set(listed)
    return now + [f"+{n}" for n in now if n not in was] + [f"-{n}" for n in sorted(was - set(now))]


# ---------------------------------------------------------------------------------------------
# The rules


def class_check(klass: Klass, outcome: GroupOutcome, listed: list[str]) -> tuple[list[str], str]:
    """A class check's findings and its failure message: its members against its list, the
    collector's moves left out, a group that did not finish, and the moved line under the
    report's first line."""
    findings = class_findings(outcome.members[klass.id], listed, klass.collector_moves)
    if not outcome.finished:
        findings.append(f"group {klass.group} did not finish")
    message = found_report.report(findings, f"class {klass.group}-{klass.id}")
    moved = found_report.moved(findings)
    return findings, message + (f"\n{moved}" if moved else "")


def moves_in(klass: Klass, outcome: GroupOutcome) -> list[str] | None:
    """The fact a class that names collector moves records: those that were its members."""
    if not klass.collector_moves:
        return None
    return sorted(set(outcome.members[klass.id]) & set(klass.collector_moves))


# A test run alone's node: `file::function` or `file::Class::function`, with no parameters.
FACT_NODE = re.compile(r"[\w./-]+\.py::\w+(::\w+)?")


def fact_errors(pkg: str, cfg: Config) -> list[str]:
    """A test run alone names its group, a parametrized test under that group's paths that no
    other entry already takes out, and a reason."""
    errors = []
    # A not_selected path becomes `--ignore`, so a folder takes out every file under it.
    taken = [x.rstrip("/") for n in cfg.not_selected for x in n.files]
    for f in cfg.fuel_facts:
        where = f"{pkg}: fuel fact {f.id}"
        if cfg.runner != "pytest":
            errors.append(f"{where}: only a pytest suite has fuel facts")
            continue
        if f.group not in cfg.groups:
            errors.append(f"{where} names no group of its package: {f.group}")
        elif not any(f.file.startswith(p + "/") for p in cfg.groups[f.group].paths):
            errors.append(f"{where}: {f.file} is not under its group's paths")
        if not FACT_NODE.fullmatch(f.node):
            errors.append(f"{where}: node {f.node!r} is not file::function with no parameters")
        cases = f.node + "["  # what the group deselects: a trap on a sibling name does not overlap
        if any(f.file == x or f.file.startswith(x + "/") for x in taken) or any(
            t.node.startswith(cases) or cases.startswith(t.node) for t in cfg.traps
        ):
            errors.append(f"{where}: {f.node} is also left out by a not_selected or trap entry")
        if not f.reason.strip():
            errors.append(f"{where} has no reason")
        if f.fuel <= 0:
            errors.append(f"{where}: fuel cap {f.fuel} is not positive")
    return errors


def families(configs: dict[str, Config]) -> dict[str, dict[str, Config]]:
    """The configs by grant: each family shares one stage, one grant and one fuel budget."""
    out: dict[str, dict[str, Config]] = {}
    for p, c in configs.items():
        out.setdefault(c.grant, {})[p] = c
    return out


def class_shape_errors(k: Klass, runner: str = "pytest") -> list[str]:
    """A class's outcome keys and nodes: `outcome` or `outcomes`, not both, each failed or error;
    `outcomes` and `nodes` only on a node-limited class, which names at least one node, sorted and
    unique, and only in a pytest family, whose verdict alone reads them."""
    name = f"class {k.group}-{k.id}"
    errors = []
    if k.outcome and k.outcomes:
        errors.append(f"{name} names outcome or outcomes, not both")
    errors += [f"{name}: outcome {o!r}" for o in (k.outcomes or (k.outcome,)) if o not in OUTCOMES]
    if k.outcomes and k.nodes is None:
        errors.append(f"{name} names outcomes only with nodes")
    if k.nodes is not None:
        if not k.nodes:
            errors.append(f"{name} names no node")
        elif list(k.nodes) != sorted(set(k.nodes)):
            errors.append(f"{name}: its nodes are not sorted and unique")
        if runner == "regrtest":
            errors.append(f"{name} names nodes, which only a pytest family's verdict reads")
    return errors + _moves_shape_errors(k, name, runner)


def _moves_shape_errors(k: Klass, name: str, runner: str) -> list[str]:
    """`collector_moves`: on an ordinary class only, at least one node, sorted and unique, and
    only in a pytest family, the one whose class lists the key was made for."""
    moves = k.collector_moves
    if moves is None:
        return []
    errors = []
    if not moves:
        errors.append(f"{name} names no collector move")
    elif list(moves) != sorted(set(moves)):
        errors.append(f"{name}: its collector_moves are not sorted and unique")
    if k.nodes is not None:
        errors.append(f"{name} names collector_moves and nodes: its list is its nodes")
    if runner == "regrtest":
        errors.append(f"{name} names collector_moves, which only a pytest family's verdict reads")
    return errors


def rule_errors(
    configs: dict[str, Config],
    *,
    expected_dir: Path = EXPECTED,
    members: dict[str, set[str]] | None = None,
    sources: dict[str, dict[str, str]] | None = None,
    systems_of: dict[str, set[str]] | None = None,
    product: set[str] | None = None,
) -> list[str]:
    """Every plan is well formed: names unique, classes' lists present, sorted and unique, every
    list file a class's, each family's own rules, and (with the tarballs) every path a member."""
    errors = kit_errors(KIT.read_text()) if KIT.is_file() else ["plans/kit.txt is missing"]
    names: set[str] = set()
    lists: set[Path] = set()
    for pkg, cfg in configs.items():
        for g in cfg.groups:
            if g in names:
                errors.append(f"{pkg}: the name {g} is used twice")
            names.add(g)
        for t in cfg.traps:
            if t.id in names:
                errors.append(f"{pkg}: the name {t.id} is used twice")
            names.add(t.id)
        for f in cfg.fuel_facts:
            if f.id in names:
                errors.append(f"{pkg}: the name {f.id} is used twice")
            names.add(f.id)
        errors += fact_errors(pkg, cfg)
        errors += tiers.rule_errors(pkg, cfg, (members or {}).get(pkg))
        errors += _class_rule_errors(pkg, cfg, expected_dir, lists)
        if cfg.driver == "package":
            from tests_wasiverse.suites import package_suites

            errors += package_suites.rule_errors(pkg, cfg, (members or {}).get(pkg), product)
            continue
        if cfg.runner == "regrtest":
            from tests_wasiverse.suites import cpython_suite

            errors += cpython_suite.rule_errors(
                cfg,
                systems_of=systems_of,
                members=(members or {}).get(pkg),
                sources=(sources or {}).get(pkg),
            )
            continue
        if members is not None and pkg in members:
            have = members[pkg]
            for g in cfg.groups.values():
                errors += [
                    f"{pkg}: group {g.name} path {p} is not a folder of the tarball"
                    for p in g.paths
                    if not any(m.startswith(p + "/") for m in have)
                ]
            files = [f for n in cfg.not_selected for f in n.files] + [t.file for t in cfg.traps]
            files += cfg.support + [f.file for f in cfg.fuel_facts]
            errors += [f"{pkg}: {f} is not a tarball member" for f in files if f not in have]
    if expected_dir.is_dir():
        for f in sorted(expected_dir.rglob("*.txt")):
            if f not in lists:
                errors.append(f"expected/{f.relative_to(expected_dir).as_posix()} names no class")
    return errors


def _class_rule_errors(pkg: str, cfg: Config, expected_dir: Path, lists: set[Path]) -> list[str]:
    """A family's classes: each once, in a group of its own family, of a known shape, with a
    match that compiles, and a list file (sorted and unique) unless its nodes are its list. Every
    class also says why its tests fail, in words. `lists` gains every list file named."""
    errors: list[str] = []
    seen: set[tuple[str, str]] = set()
    limited: set[tuple[str, str]] = set()
    for k in cfg.expected:
        if (k.group, k.id) in seen:
            errors.append(f"{pkg}: class {k.group}-{k.id} is listed twice")
        seen.add((k.group, k.id))
        if k.group not in cfg.groups:
            errors.append(f"{pkg}: class {k.id} names no group of its package: {k.group}")
        if not k.reason.strip():
            errors.append(f"{pkg}: class {k.group}-{k.id} gives no reason")
        errors += [f"{pkg}: {e}" for e in class_shape_errors(k, cfg.runner)]
        try:
            re.compile(k.match)
        except re.error as e:
            errors.append(f"{pkg}: class {k.group}-{k.id}: match does not compile: {e}")
        if k.nodes is not None:
            for n in k.nodes:
                if (k.group, n) in limited:
                    errors.append(f"{pkg}: {n} is named by two node-limited classes")
                limited.add((k.group, n))
            continue  # its list is its nodes: it has no list file
        f = list_path(k, expected_dir)
        lists.add(f)
        if not f.is_file():
            errors.append(f"{pkg}: class {k.group}-{k.id} has no list file {f.name}")
            continue
        listed = read_list(f)
        if listed != sorted(set(listed)):
            errors.append(f"{pkg}: {k.group}/{k.id}.txt is not sorted and unique")
        errors += [
            f"{pkg}: class {k.group}-{k.id}: {n} is in its list and in its collector_moves"
            for n in sorted(set(listed) & set(k.collector_moves or ()))
        ]
    errors += [
        f"{pkg}: {n} is named by a node-limited class and by collector_moves"
        for k in cfg.expected
        for n in k.collector_moves or ()
        if (k.group, n) in limited
    ]
    errors += [f"{pkg}: trap {t.id} gives no reason" for t in cfg.traps if not t.reason.strip()]
    if cfg.runner == "pytest":  # a pytest entry is a test that does not end within its cap
        errors += [
            f"{pkg}: trap {t.id} ends {t.ends!r}, not 'out of fuel'"
            for t in cfg.traps
            if t.ends != "out of fuel"
        ]
    return errors


# ---------------------------------------------------------------------------------------------
# A shard's run: one stage per run, one sandbox run per group, kept for the class checks


@dataclass
class GroupRun:
    outcome: GroupOutcome
    fuel: int  # the group's own run
    left_out: list[str]


@dataclass
class TrapRun:
    findings: list[str]
    fuel: int


class Session:
    """Stages `/upstream` once per shard and runs each group once."""

    def __init__(self, workdir: Path, configs: dict[str, Config]) -> None:
        self.workdir = workdir
        self.configs = configs
        self.root: Path | None = None
        self.prepared: dict[str, str | list[str]] = {}  # package -> tie error, or left out
        self.groups: dict[str, GroupRun] = {}

    def close(self) -> None:
        if self.root is not None:
            host_litter.remove(self.root)  # sealed: unsealed first

    def _stage_root(self) -> Path:
        if self.root is None:
            base = places.STAGES / "upstream"
            base.mkdir(parents=True, exist_ok=True)
            self.root = Path(tempfile.mkdtemp(prefix="run-", dir=base))
            for _, _, name in kit_entries(KIT.read_text()):
                safe_unzip(WHEELS / name, self.root / "kit")
            judge = self.root / "judge"
            judge.mkdir()
            shutil.copyfile(places.IN_SANDBOX / "drive.py", judge / "drive.py")
            for f in ("numpy.ini", "pandas.ini"):
                shutil.copyfile(HERE / f, judge / f)
        return self.root

    def prepare(self, package: str) -> list[str]:
        """Tie, then stage, one package's tests; an AssertionError when the tie fails."""
        if not self.prepared:
            # Every package with a source tree, in a fixed order, whichever check asks first:
            # pytest lists the grant's root folder, so what one group sees does not depend on
            # which other groups the shard runs.
            for p, c in self.configs.items():
                # the other packages' families have stages of their own, never staged into
                # /upstream
                if c.runner == "pytest" and c.driver != "package" and sources.source_pair(p):
                    self.prepared[p] = self._prepare(p)
            if self.root is not None:
                host_litter.seal(self.root)  # the whole stage, once every package is in
        got = self.prepared.get(package, f"no source tree for {package}: fetch the shard first")
        if isinstance(got, str):
            raise AssertionError(got)
        return got

    def _prepare(self, package: str) -> str | list[str]:
        cfg = self.configs[package]
        pair = sources.source_pair(package)
        assert pair is not None, f"no source tree for {package}"
        tarball, tree = pair
        patches = repo_patches(tree.name)
        errors = tie_errors(package, places.manifest(), tarball, patches)
        if errors:
            return "the tests are not the Python set's: " + "; ".join(errors)
        allowed = tarball_members(tarball)
        for p in patches:
            allowed |= patch_created((places.REPO / p).read_text())
        root = self._stage_root()
        left_out = stage(cfg, tree, allowed, root / "tests")
        judge = root / "judge"
        for name, spec in judge_specs(cfg).items():
            (judge / f"{name}.json").write_text(json.dumps(spec, indent=1))
        return left_out

    def _run(self, package: str, name: str, fuel: int) -> tuple[Stream, GuestRun]:
        r = sandbox.run(
            guest_argv(package, name),
            workdir=self.workdir,
            grants=preopens(self._stage_root()),
            env=ENV,
            fuel=fuel,
        )
        stream_file = r.root / STREAM
        text = stream_file.read_text(errors="replace") if stream_file.is_file() else ""
        run = GuestRun(r.exit_code, r.stopped, r.stopped, r.fuel, r.text, r.stderr_tail())
        host_litter.remove(r.root.parent)
        return parse_stream(text), run

    def group(self, package: str, group: str) -> GroupRun:
        """The group's run, then each of its tests run alone, judged as one."""
        if group not in self.groups:
            left_out = self.prepare(package)
            cfg = self.configs[package]
            classes = cfg.classes(group)
            stream, run = self._run(package, group, cfg.groups[group].fuel)
            parts = [(stream, judge_group(stream, run, classes), "")]
            extra: list[str] = []
            for f in cfg.facts(group):
                alone, f_run = self._run(package, f.id, f.fuel)
                parts.append((alone, judge_group(alone, f_run, classes), f"fuel fact {f.id}: "))
                extra += fact_findings(stream, alone, f)
            self.groups[group] = GroupRun(combine(parts, extra), run.fuel, left_out)
        return self.groups[group]

    def trap(self, package: str, trap_id: str) -> TrapRun:
        self.prepare(package)
        stream, run = self._run(package, trap_id, TRAP_FUEL)
        node = next(t.node for t in self.configs[package].traps if t.id == trap_id)
        return TrapRun(trap_findings(stream, run, node), run.fuel)
