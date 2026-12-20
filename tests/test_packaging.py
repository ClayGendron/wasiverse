"""What every published package carries: the crates' READMEs and licences, a licence copy that is
the root's byte for byte, third-party notices that name exactly the crates compiled into each
binary, a rust-version that is the graph's highest, and README examples that print what they
say."""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from types import ModuleType

import pytest

from tests._fixtures import (
    REPO_ROOT,
    TEST_CACHE_DIR,
    require_built_guest,
    require_javascript,
    require_staged_python_set,
)
from tests._install import (
    built_command,
    built_example,
    clean_env,
    current_install,  # noqa: F401 - a fixture, requested by name
    serving,
)
from tests.first_examples import stage

PUBLISHED = (
    "wasiverse",
    "wasiverse-catalog",
    "wasiverse-core",
    "wasiverse-store",
    "wasiverse-wasi-p1",
)
NOTICES = REPO_ROOT / "release" / "third_party_notices.py"
GUEST_LICENCE_CHECK = REPO_ROOT / "guests" / "check_licenses.py"
TARGET = "x86_64-unknown-linux-gnu"
JQ_FILES = ("jq.wasm.zst", "jq-notices.zip")


def _metadata() -> dict[str, object]:
    done = subprocess.run(
        ["cargo", "metadata", "--offline", "--locked", "--format-version", "1", "--no-deps"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    )
    return dict(json.loads(done.stdout))


def _notices() -> ModuleType:
    spec = importlib.util.spec_from_file_location("third_party_notices", NOTICES)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["third_party_notices"] = module
    spec.loader.exec_module(module)
    return module


def test_each_published_crate_packs_its_readme_and_licence() -> None:
    for name in PUBLISHED:
        done = subprocess.run(
            ["cargo", "package", "--offline", "--locked", "--no-verify", "--allow-dirty", "--list"]
            + ["-p", name],
            cwd=REPO_ROOT,
            capture_output=True,
            check=True,
        )
        listed = done.stdout.decode().split()
        assert "README.md" in listed and "LICENSE" in listed, name
    packages = _metadata()["packages"]
    assert isinstance(packages, list)
    for pkg in packages:
        if pkg["name"] in PUBLISHED:
            assert pkg["publish"] is None, pkg["name"]
            for key in ("readme", "homepage", "documentation", "rust_version", "description"):
                assert pkg.get(key), (pkg["name"], key)
            assert pkg["keywords"] and pkg["categories"], pkg["name"]
        else:
            assert pkg["publish"] == [], f"{pkg['name']} must say publish = false"


def test_every_licence_copy_is_the_roots() -> None:
    root = (REPO_ROOT / "LICENSE").read_bytes()
    copies = [REPO_ROOT / "python" / "LICENSE", REPO_ROOT / "crates" / "wasiverse-node" / "LICENSE"]
    copies += [REPO_ROOT / "crates" / name / "LICENSE" for name in PUBLISHED]
    copies += sorted((REPO_ROOT / "crates" / "wasiverse-node" / "npm").glob("*/LICENSE"))
    assert len(copies) == 2 + len(PUBLISHED) + 6
    for path in copies:
        assert path.read_bytes() == root, path


def _proc_macros() -> set[str]:
    """Every procedural-macro crate in the graph, as `name version`."""
    done = subprocess.run(
        ["cargo", "metadata", "--offline", "--locked", "--format-version", "1"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    )
    return {
        f"{p['name']} {p['version']}"
        for p in json.loads(done.stdout)["packages"]
        if any("proc-macro" in t["kind"] for t in p["targets"])
    }


def _walk(crate: str, features: tuple[str, ...]) -> set[tuple[str, str]]:
    """The registry crates linked into one binary: its normal dependencies as its own build
    resolves features, leaving out each procedural macro and what only it uses."""
    macros = _proc_macros()
    args = ["cargo", "tree", "--offline", "--locked", "-p", crate, "--target", TARGET]
    if features:
        args += ["--features", ",".join(features)]
    args += ["-e", "normal", "--no-dedupe", "--prefix", "depth", "--format", "{p}"]
    out = subprocess.run(args, cwd=REPO_ROOT, capture_output=True, check=True, text=True).stdout
    found: set[tuple[str, str]] = set()
    skip_below: int | None = None
    for line in out.splitlines():
        m = re.match(r"^(\d+)(\S+) v(\S+)(.*)$", line)
        assert m, line
        depth, name, version, rest = int(m.group(1)), m.group(2), m.group(3), m.group(4)
        if skip_below is not None and depth > skip_below:
            continue
        skip_below = None
        if f"{name} {version}" in macros:
            skip_below = depth
            continue
        if depth > 0 and "(/" not in rest:
            found.add((name, version))
    return found


@pytest.mark.parametrize("binary", ["command", "python", "node"])
def test_the_notices_name_exactly_the_crates_each_binary_links(binary: str) -> None:
    tpn = _notices()
    crate, features = tpn.BINARIES[binary]
    text, crates = tpn.notices([binary], TARGET)
    listed = set(re.findall(r"^\| (\S+) \| (\S+) \| .+ \|$", text, re.MULTILINE))
    listed.discard(("Crate", "Version"))
    walked = _walk(crate, features)
    assert listed == {(c.name, c.version) for c in crates} == walked
    for c in crates:
        assert c.texts, c.name
    assert "## Rust's standard library" in text


def test_a_crate_without_a_text_or_with_an_unapproved_licence_fails(tmp_path: Path) -> None:
    tpn = _notices()
    bare = tmp_path / "bare"
    bare.mkdir()
    (bare / "Cargo.toml").write_text("[package]\n")
    unapproved = tpn.Crate(name="copyleft", version="1.0.0", licence="GPL-3.0-only", folder=bare)
    with pytest.raises(tpn.NoticeError, match="copyleft 1.0.0: no choice"):
        tpn.place(unapproved)
    either = tpn.Crate(name="choice", version="1.0.0", licence="MPL-2.0 OR GPL-2.0", folder=bare)
    with pytest.raises(tpn.NoticeError, match="choice 1.0.0: no choice"):
        tpn.place(either)
    none = tpn.Crate(name="silent", version="1.0.0", licence=None, folder=bare)
    with pytest.raises(tpn.NoticeError, match="silent 1.0.0 states no licence"):
        tpn.place(none)
    untexted = tpn.Crate(name="plain", version="1.0.0", licence="BSD-3-Clause", folder=bare)
    with pytest.raises(tpn.NoticeError, match="plain 1.0.0 ships no licence file"):
        tpn.place(untexted)
    mit = tpn.Crate(name="small", version="1.0.0", licence="MIT OR Apache-2.0", folder=bare)
    mit.authors = ("A. Person <a@example.org>",)
    placed = tpn.place(mit)
    assert "the authors of small (A. Person)" in placed.texts[0][1]


def test_a_c_notice_that_has_moved_is_refused(tmp_path: Path) -> None:
    tpn = _notices()
    folder = tmp_path / "zstd-sys"
    (folder / "zstd").mkdir(parents=True)
    (folder / "LICENSE-MIT").write_text("the crate's own licence\n")
    crate = tpn.Crate(name="zstd-sys", version="2.0.0", licence="MIT OR Apache-2.0", folder=folder)
    with pytest.raises(tpn.NoticeError, match="zstd-sys 2.0.0: its C notice zstd/LICENSE"):
        tpn.place(crate)
    (folder / "zstd" / "LICENSE").write_text("zstd's own licence\n")
    placed = tpn.place(crate)
    assert ("zstd/LICENSE", "zstd's own licence\n") in placed.texts


def test_a_changed_committed_text_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tpn = _notices()
    copy = tmp_path / "licences"
    copy.mkdir()
    for path in (REPO_ROOT / "release" / "licences").iterdir():
        (copy / path.name).write_bytes(path.read_bytes())
    (copy / "MIT.txt").write_bytes((copy / "MIT.txt").read_bytes() + b" ")
    monkeypatch.setattr(tpn, "LICENCES", copy)
    with pytest.raises(tpn.NoticeError, match="does not match its pin"):
        tpn.pinned_text("MIT.txt")


def test_the_committed_texts_are_pinned_beside_them_and_not_among_the_downloads() -> None:
    """Every committed licence text has its line in the folder's own list and matches it. None is
    named in the list of pinned downloads: the Python set copies that list into its own record, so
    a line added there for a host package changes the set's bytes and its pins stop matching."""
    tpn = _notices()
    folder = REPO_ROOT / "release" / "licences"
    texts = sorted(p.name for p in folder.iterdir() if p.name != "SHA256SUMS")
    pinned = [line.split()[1] for line in (folder / "SHA256SUMS").read_text().splitlines()]
    assert pinned == texts
    for name in texts:
        assert tpn.pinned_text(name)
    downloads = (REPO_ROOT / "downloads" / "SHA256SUMS").read_text().splitlines()
    named = [line.split()[1] for line in downloads if line.strip()]
    assert not [n for n in named if n in texts or "licence" in n.lower()]


def test_every_licence_check_reads_the_one_approved_list() -> None:
    """The check of the programs' crates and the host binaries' notices judge a licence by one
    list, so a licence approved for one thing the project ships is approved for every other."""
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    from buildcheck import licences

    tpn = _notices()
    spec = importlib.util.spec_from_file_location("check_licenses", GUEST_LICENCE_CHECK)
    assert spec and spec.loader
    guests = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guests)
    assert tpn.APPROVED is licences.APPROVED
    for name in sorted(licences.APPROVED):
        assert guests.evaluate_spdx(name), name
        assert tpn.approved_choice(name) == frozenset({name}), name
    for name in ("Unicode-DFS-2016", "GPL-3.0-only", "Made-Up-1.0"):
        assert not guests.evaluate_spdx(name), name
        assert tpn.approved_choice(name) is None, name


def test_rust_version_is_the_graphs_highest_and_ci_builds_with_it() -> None:
    declared = tomllib.loads((REPO_ROOT / "Cargo.toml").read_text())["workspace"]["package"][
        "rust-version"
    ]
    done = subprocess.run(
        ["cargo", "metadata", "--offline", "--locked", "--format-version", "1"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    )

    def key(v: str) -> tuple[int, ...]:
        return tuple(int(x) for x in v.split("."))

    others = [
        p["rust_version"]
        for p in json.loads(done.stdout)["packages"]
        if p["source"] is not None and p.get("rust_version")
    ]
    assert key(declared) == max(key(v) for v in others)
    ci = (REPO_ROOT / ".github" / "workflows" / "wasiverse-ci.yml").read_text()
    job = ci[ci.index("\n  rust-version:\n") :]
    job = job[: job.index("\n\n  ")]
    assert '["workspace"]["package"]["rust-version"]' in job
    assert 'cargo "+$version" build --locked' in job
    for name in PUBLISHED:
        assert f"-p {name}" in job, name
    summary = ci[ci.index("\n  ci-summary:\n") :]
    assert "      - rust-version\n" in summary


def _first_example(readme: Path, lang: str) -> tuple[str, str]:
    """The first `lang` block of a README and the `text` block that follows it."""
    text = readme.read_text(encoding="utf-8")
    m = re.search(rf"```{lang}\n(.*?)```\s*```text\n(.*?)```", text, re.DOTALL)
    assert m, f"{readme} has no {lang} example followed by its output"
    return m.group(1), m.group(2)


def _store_with_python(tmp_path: Path) -> Path:
    """A store that holds the Python program this tree staged, linked in place. Each package
    README's first example downloads Python, which is hundreds of megabytes and is not among the
    files served here, so its download finds the program already verified and asks for nothing.
    Fetching on a first download is the command example's to show, with jq."""
    require_staged_python_set()
    store = tmp_path / "store"
    # staging the Python set links its files and runs no command
    stage(Path(), store, "python")
    return store


@pytest.mark.usefixtures("current_install")
def test_the_python_readmes_first_example_prints_what_it_says(tmp_path: Path) -> None:
    code, output = _first_example(REPO_ROOT / "python" / "README.md", "python")
    store = _store_with_python(tmp_path)
    with serving() as server:
        env = clean_env(WASIVERSE_BASE_URL=server.url, WASIVERSE_STORE=str(store))
        done = subprocess.run(
            [sys.executable, "-c", code], env=env, capture_output=True, cwd=tmp_path
        )
        assert done.returncode == 0, done.stderr.decode()
        assert done.stdout.decode() == output
        assert server.hits == 0


def test_the_crate_readmes_first_example_prints_what_it_says(tmp_path: Path) -> None:
    require_built_guest("jq", JQ_FILES)
    script, output = _first_example(REPO_ROOT / "crates" / "wasiverse" / "README.md", "sh")
    lines = script.strip().splitlines()
    assert lines[0] == "cargo install wasiverse"
    cmd = built_command()
    with serving() as server:
        env = clean_env(WASIVERSE_BASE_URL=server.url, WASIVERSE_STORE=str(tmp_path))
        env["PATH"] = f"{cmd.parent}:{env.get('PATH', '')}"
        done = subprocess.run(
            ["sh", "-c", "\n".join(lines[1:])], env=env, capture_output=True, cwd=tmp_path
        )
        assert done.returncode == 0, done.stderr.decode()
        assert done.stdout.decode() == output
        assert server.hits == 2


def test_the_crate_readmes_rust_example_prints_what_it_says(tmp_path: Path) -> None:
    code, output = _first_example(REPO_ROOT / "crates" / "wasiverse" / "README.md", "rust")
    # The crate's example is the README's code, so the binary run here is what the README shows.
    example = REPO_ROOT / "crates" / "wasiverse" / "examples" / "first_program.rs"
    assert example.read_text(encoding="utf-8") == code
    store = _store_with_python(tmp_path)
    exe = built_example("first_program")
    with serving() as server:
        env = clean_env(
            WASIVERSE_BASE_URL=server.url,
            WASIVERSE_STORE=str(store),
            WASIVERSE_CACHE=str(TEST_CACHE_DIR),
        )
        done = subprocess.run(
            [str(exe)], env=env, capture_output=True, cwd=tmp_path, stdin=subprocess.DEVNULL
        )
        assert done.returncode == 0, done.stderr.decode()
        assert done.stdout.decode() == output
        assert server.hits == 0


NODE_PKG = REPO_ROOT / "crates" / "wasiverse-node"


@pytest.mark.parametrize("runtime", ["node", "bun"])
def test_the_node_readmes_first_example_prints_what_it_says(runtime: str, tmp_path: Path) -> None:
    exe = require_javascript(runtime)
    code, output = _first_example(NODE_PKG / "README.md", "js")
    store = _store_with_python(tmp_path)
    # The example imports the package by name, as an installed one would be found.
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "wasiverse").symlink_to(NODE_PKG, target_is_directory=True)
    (tmp_path / "example.mjs").write_text(code, encoding="utf-8")
    with serving() as server:
        env = clean_env(
            WASIVERSE_BASE_URL=server.url,
            WASIVERSE_STORE=str(store),
            WASIVERSE_CACHE=str(TEST_CACHE_DIR),
        )
        done = subprocess.run(
            [exe, "example.mjs"],
            env=env,
            capture_output=True,
            cwd=tmp_path,
            stdin=subprocess.DEVNULL,
        )
        assert done.returncode == 0, done.stderr.decode()
        assert done.stdout.decode() == output
        assert server.hits == 0
