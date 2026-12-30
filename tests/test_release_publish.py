"""The release's publish scripts, against stand-in registries on a loopback address: npm, crates.io,
and PyPI each take the attested files in order, skip a version already held with the same bytes,
stop on one held with other bytes, and fail at read-back, naming the package, on a wrong digest, a
missing provenance, and a missing package. Also the files the release names exactly (the crates'
tarballs, the npm set), the GitHub release made as a draft, and the pinned images."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import tomllib
from collections.abc import Iterable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests import _registries as reg
from tests._fixtures import REPO_ROOT

RELEASE = REPO_ROOT / "release"
NODE = REPO_ROOT / "crates" / "wasiverse-node"


def load(name: str) -> ModuleType:
    if name in sys.modules and getattr(sys.modules[name], "__file__", "").startswith(str(RELEASE)):
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, RELEASE / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def run_script(name: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(RELEASE / f"{name}.py"), *args],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )


# npm


# The version every package of the release carries: the workspace's. The scripts read it from the
# tree, so what they say is held to it here and not to one release's number.
VERSION = str(
    tomllib.loads((REPO_ROOT / "Cargo.toml").read_text(encoding="utf-8"))["workspace"]["package"][
        "version"
    ]
)
NPM_NOT_OURS = f"npm's SLSA provenance for @wasiverse/native-linux-x86_64@{VERSION} does not name"
PYPI_NOT_OURS = "wasiverse-1.0.0-cp311-abi3-win_amd64.whl's provenance does not name"
REPOSITORY = "ClayGendron/wasiverse"
REF = "refs/tags/wasiverse-v0.0.0"


def _tgz(manifest: dict[str, Any]) -> bytes:
    data = json.dumps(manifest).encode()
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as t:
        info = tarfile.TarInfo("package/package.json")
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def npm_release_files(tmp: Path) -> tuple[ModuleType, Path, str]:
    """Made-up tarballs for every package of the set, and their SHA256SUMS."""
    npm = load("npm_release")
    folder = tmp / "assets"
    folder.mkdir()
    sums = ""
    for name, version in npm.package_set(NODE):
        file = npm.tarball_name(name, version)
        data = _tgz({"name": name, "version": version})
        (folder / file).write_bytes(data)
        sums += f"{sha256(data)}  {file}\n"
    return npm, folder, sums


def npm_case(
    tmp: Path, held: str = "", fault: str = ""
) -> tuple[int, list[str], list[str], ModuleType]:
    """One run of publish and read-back against the stand-in npm registry; the first platform
    package is the one held or made wrong."""
    npm, folder, sums = npm_release_files(tmp)
    release = npm.Release(folder, sums, NODE)
    first = release.order()[0]
    lines: list[str] = []
    with reg.Loopback("npm", reg.Workflow(REPOSITORY, REF)) as server:

        def upload(path: Path) -> None:
            reg.put_like_npm(server.url, path, *release.files[path.name])

        if held:
            data = release.data[first] if held == "same" else b"another build"
            server.held[release.files[first]] = reg.Held(data)
        if fault:
            server.faults[release.files[first][0]] = fault
        code = npm.publish(
            folder, sums, NODE, registry=server.url, upload=upload, out=lines.append
        )  # fmt: skip
        if code == 0:
            code = npm.readback(
                folder, sums, NODE, REPOSITORY, REF,
                registry=server.url, out=lines.append, wait=0, sleep=lambda _: None,
            )  # fmt: skip
        uploads = list(server.uploads)
    return code, lines, uploads, npm


def test_npm_publishes_every_package_the_root_last_and_reads_each_back(tmp_path: Path) -> None:
    code, lines, uploads, _ = npm_case(tmp_path)
    assert code == 0, lines
    assert uploads[-1] == "wasiverse"
    assert sorted(uploads[:-1]) == sorted(
        json.loads((NODE / "package.json").read_text())["optionalDependencies"]
    )
    assert sum(line.startswith("ok: ") for line in lines) == 7


@pytest.mark.parametrize(
    ("fault", "needle"),
    [
        ("digest", f"npm serves @wasiverse/native-linux-x86_64@{VERSION} with integrity sha512-"),
        ("provenance", f"npm holds no provenance for @wasiverse/native-linux-x86_64@{VERSION}"),
        ("missing", "npm, asked for @wasiverse/native-linux-x86_64, answered 404"),
        # A provenance made by another repository, at another ref or by another workflow file.
        ("repository", NPM_NOT_OURS),
        ("ref", NPM_NOT_OURS),
        ("workflow", NPM_NOT_OURS),
        # A package document in another shape is a failure that names it, not a traceback.
        ("shape", "the registry's answer is not in the shape it documents (AttributeError)"),
    ],
)
def test_npm_read_back_fails_naming_the_package(tmp_path: Path, fault: str, needle: str) -> None:
    code, lines, _, _ = npm_case(tmp_path, fault=fault)
    assert code == 1
    assert needle in lines[-1], lines


def test_a_registry_that_does_not_answer_is_asked_again() -> None:
    """A lost connection in an hour of waiting is not a wrong release. Before a publish it still
    stops everything, since what the registry holds is then not known."""
    common = load("publish_common")
    answers = [(0, b""), (429, b""), (503, b""), (404, b""), (200, b"{}")]

    def judge(name: str) -> str:
        common.get_json(lambda _: answers.pop(0), "u", name)
        return f"ok: {name}"

    lines: list[str] = []
    code = common.read_back(["a"], judge, wait=0, sleep=lambda _: None, out=lines.append)
    assert (code, lines[-1]) == (0, "ok: a"), lines
    for status in (0, 429, 503):
        with pytest.raises(common.Wrong, match="answered"):
            common.get_json_or_none(lambda _, s=status: (s, b""), "u", "a")


class _Redirects:
    """A loopback server that redirects, or answers a body of a given size."""

    def __init__(self) -> None:
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
                port = outer.server.server_address[1]
                where = {
                    "/same": f"http://127.0.0.1:{port}/ok",
                    "/host": f"http://localhost:{port}/ok",
                    "/scheme": f"https://127.0.0.1:{port}/ok",
                }
                if self.path in where:
                    self.send_response(302)
                    self.send_header("Location", where[self.path])
                    self.end_headers()
                    return
                body = b'{"ok": true}' if self.path == "/ok" else b"x" * 2048
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)

        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_a_read_follows_a_redirect_only_on_its_host_and_caps_the_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    common = load("publish_common")
    monkeypatch.setattr(common, "MAX_BODY", 1024)
    server = _Redirects()
    try:
        assert common.fetch_url(f"{server.url}/same") == (200, b'{"ok": true}')
        for path in ("/host", "/scheme"):
            with pytest.raises(common.Wrong, match="off its scheme or host"):
                common.fetch_url(server.url + path)
        with pytest.raises(common.Wrong, match="more than 1024 bytes"):
            common.fetch_url(f"{server.url}/big")
    finally:
        server.close()


def _set_with_repository(tmp: Path, urls: dict[str, Any]) -> Path:
    """The npm set's files with `repository` as given per package (the root's own otherwise)."""
    npm = load("npm_release")
    folder = tmp / "assets"
    folder.mkdir()
    for name, version in npm.package_set(NODE):
        repository = urls.get(name, {"type": "git", "url": "git+https://github.com/O/R.git"})
        data = _tgz({"name": name, "version": version, "repository": repository})
        (folder / npm.tarball_name(name, version)).write_bytes(data)
    return folder


def test_every_npm_package_names_the_repository_that_publishes_it(tmp_path: Path) -> None:
    npm = load("npm_release")
    # The case, a `git+` prefix and a `.git` suffix do not matter; a string form is read too.
    folder = _set_with_repository(tmp_path, {"wasiverse": "https://github.com/o/r"})
    assert npm.repository_problems(folder, NODE, "O/r") == []
    other = "https://github.com/someone-else/wasiverse.git"
    (tmp_path / "b").mkdir()
    folder = _set_with_repository(
        tmp_path / "b", {"@wasiverse/native-linux-x86_64": {"url": other}}
    )
    problems = npm.repository_problems(folder, NODE, "O/R")
    assert problems == [
        "@wasiverse/native-linux-x86_64 names its repository "
        f"{other}, and https://github.com/O/R publishes it"
    ]
    args = ["repository", "--dir", str(folder), "--root", str(NODE), "--repository", "O/R"]
    done = run_script("npm_release", *args)
    assert done.returncode == 1 and f"FAIL: {problems[0]}" in done.stdout


def tree_repositories(root: Path) -> dict[str, Any]:
    """Each npm package's `repository` field, as the tree's own `package.json` files give it."""
    found = {}
    for doc in [root / "package.json", *sorted(root.glob("npm/*/package.json"))]:
        manifest = json.loads(doc.read_text(encoding="utf-8"))
        found[manifest["name"]] = manifest.get("repository")
    return found


def test_the_tree_s_npm_packages_name_the_repository_that_releases_them(tmp_path: Path) -> None:
    npm = load("npm_release")
    urls = tree_repositories(NODE)
    assert set(urls) == {name for name, _ in npm.package_set(NODE)}
    folder = _set_with_repository(tmp_path, urls)
    assert npm.repository_problems(folder, NODE, "ClayGendron/wasiverse") == []


def test_npm_skips_a_version_held_with_the_attested_bytes(tmp_path: Path) -> None:
    code, lines, uploads, _ = npm_case(tmp_path, held="same")
    assert code == 0, lines
    assert "@wasiverse/native-linux-x86_64" not in uploads
    assert any(line.startswith("skip: wasiverse-native-linux-x86_64-") for line in lines)


def test_npm_stops_on_a_version_held_with_other_bytes(tmp_path: Path) -> None:
    code, lines, uploads, npm = npm_case(tmp_path, held="other")
    assert code == 1
    assert uploads == []
    other = npm.integrity_of(b"another build")
    assert other in lines[-1] and "the attested file's is sha512-" in lines[-1], lines


def test_npm_publishes_the_attested_file_only(tmp_path: Path) -> None:
    npm, folder, sums = npm_release_files(tmp_path)
    first = npm.Release(folder, sums, NODE).order()[0]
    (folder / first).write_bytes(b"a tarball nobody attested")
    lines: list[str] = []
    assert npm.publish(folder, sums, NODE, registry="http://127.0.0.1:9", out=lines.append) == 1
    assert f"FAIL: {first} has SHA-256" in lines[0]


def test_the_real_npm_upload_stages_the_file_with_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    npm = load("npm_release")
    seen: list[list[str]] = []

    def fake_run(command: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="")

    monkeypatch.setattr(npm.subprocess, "run", fake_run)
    npm.npm_stage(tmp_path / "wasiverse-0.1.0.tgz")
    npm.npm_stage(tmp_path / "wasiverse-0.1.1-rc.1.tgz")
    # A person puts a staged version live, with a second factor. A pre-release is never the one a
    # plain install takes.
    assert seen == [
        ["npm", "stage", "publish", str((tmp_path / name).resolve()), "--provenance"]
        + ["--access", "public", "--tag", tag]
        for name, tag in (("wasiverse-0.1.0.tgz", "latest"), ("wasiverse-0.1.1-rc.1.tgz", "next"))
    ]


def test_a_version_staged_by_an_earlier_attempt_stops_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    npm = load("npm_release")
    said = "npm error 409 Conflict - cannot publish over the previously staged version 0.1.1\n"

    def fake_run(command: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, stdout=said)

    monkeypatch.setattr(npm.subprocess, "run", fake_run)
    npm.npm_stage(tmp_path / "wasiverse-0.1.1.tgz")
    said = "npm error 403 Forbidden\n"
    with pytest.raises(npm.common.Wrong, match="exited 1"):
        npm.npm_stage(tmp_path / "wasiverse-0.1.1.tgz")


def test_the_real_npm_upload_names_the_file_by_its_whole_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # npm reads `folder/file.tgz` as a GitHub repository of that owner and name, and clones it.
    # The release names its folder that way, so the upload gives npm the whole path.
    npm = load("npm_release")
    seen: list[list[str]] = []

    def fake_run(command: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="")

    monkeypatch.setattr(npm.subprocess, "run", fake_run)
    monkeypatch.chdir(tmp_path)
    npm.npm_stage(Path("release-assets") / "wasiverse-0.1.0.tgz")
    (command,) = seen
    assert Path(command[3]).is_absolute(), command
    assert Path(command[3]) == (tmp_path / "release-assets" / "wasiverse-0.1.0.tgz").resolve()


def _root_copy(tmp: Path, edit: Any) -> Path:
    root = tmp / "root"
    shutil.copytree(NODE / "npm", root / "npm")
    doc = json.loads((NODE / "package.json").read_text(encoding="utf-8"))
    edit(doc)
    (root / "package.json").write_text(json.dumps(doc), encoding="utf-8")
    return root


def test_the_npm_set_is_the_six_platform_packages_and_the_root() -> None:
    npm = load("npm_release")
    names = [name for name, _ in npm.package_set(NODE)]
    assert len(names) == 7 and names[-1] == "wasiverse"
    assert len(set(names)) == 7
    # This release publishes no package for Android or for musl Linux.
    assert not [name for name in names if "android" in name or "musl" in name]


def test_a_package_in_the_root_without_a_build_row_stops_the_set(tmp_path: Path) -> None:
    npm = load("npm_release")

    def add(doc: dict[str, Any]) -> None:
        doc["optionalDependencies"]["@wasiverse/native-freebsd-x86_64"] = doc["version"]

    with pytest.raises(npm.SetError, match="native-freebsd-x86_64, which no build row makes"):
        npm.package_set(_root_copy(tmp_path, add))


def test_a_build_row_whose_package_the_root_lacks_stops_the_set(tmp_path: Path) -> None:
    npm = load("npm_release")

    def drop(doc: dict[str, Any]) -> None:
        del doc["optionalDependencies"]["@wasiverse/native-windows-aarch64"]

    with pytest.raises(npm.SetError, match="native-windows-aarch64 is not in the root's set"):
        npm.package_set(_root_copy(tmp_path, drop))


def test_the_npm_publisher_guard_passes_the_pinned_node_and_a_new_enough_npm(
    tmp_path: Path,
) -> None:
    guard = load("check_npm_publisher")
    home = tmp_path / "home"
    home.mkdir()
    for npm_version in ("11.15.0", "11.15.1", "11.21.3", "12.0.0"):
        said = guard.judge("v24.24.0\n", npm_version + "\n", None, home)
        assert said == f"node v24.24.0, npm {npm_version}", said
    # An empty variable names no settings file, as the shell's `-z` read it.
    assert guard.judge("v24.24.0", "11.15.0", "", home) == "node v24.24.0, npm 11.15.0"


# Each condition the guard refused when it was written in the workflow, twice: the faults and
# what the refusal names.
NPM_PUBLISHER_REFUSALS = {
    "another node": (("v24.23.0", "11.15.0", None), "node is v24.23.0, not the pinned one"),
    "a newer node": (("v24.24.1", "11.15.0", None), "not the pinned one"),
    "no node": (("", "11.15.0", None), "not the pinned one"),
    "a node line with a space": ((" v24.24.0", "11.15.0", None), "not the pinned one"),
    "npm before 11.15.0": (("v24.24.0", "11.14.9", None), "npm 11.14.9 cannot stage"),
    "npm 10": (("v24.24.0", "10.99.99", None), "npm 10.99.99 cannot stage"),
    "npm 11.5": (("v24.24.0", "11.5", None), "npm 11.5 cannot stage"),
    "no npm": (("v24.24.0", "", None), "cannot stage"),
    "npm not a version": (("v24.24.0", "eleven", None), "cannot stage"),
    "a settings file named": (("v24.24.0", "11.15.0", "/x/.npmrc"), "settings file, /x/.npmrc"),
}


@pytest.mark.parametrize("fault", sorted(NPM_PUBLISHER_REFUSALS))
def test_the_npm_publisher_guard_refuses_each_fault(fault: str, tmp_path: Path) -> None:
    guard = load("check_npm_publisher")
    (node, npm_version, userconfig), needle = NPM_PUBLISHER_REFUSALS[fault]
    home = tmp_path / "home"
    home.mkdir()
    with pytest.raises(guard.Refused, match=re.escape(needle)):
        guard.judge(node, npm_version, userconfig, home)


@pytest.mark.parametrize("kind", ["file", "folder", "link to nothing"])
def test_the_npm_publisher_guard_refuses_any_npmrc_in_home(kind: str, tmp_path: Path) -> None:
    guard = load("check_npm_publisher")
    home = tmp_path / "home"
    home.mkdir()
    npmrc = home / ".npmrc"
    if kind == "file":
        npmrc.write_text("//registry.npmjs.org/:_authToken=x\n", encoding="utf-8")
    elif kind == "folder":
        npmrc.mkdir()
    else:
        if os.name == "nt":
            pytest.skip("a link needs a privilege on Windows")
        npmrc.symlink_to(tmp_path / "nowhere")
    with pytest.raises(guard.Refused, match=r"an ~/\.npmrc stands before the publish"):
        guard.judge("v24.24.0", "11.15.0", None, home)


def test_the_npm_publisher_guard_reads_the_runner_as_it_is(tmp_path: Path) -> None:
    """The guard asks this runner's node and npm, reads its environment and its home folder."""
    if os.name == "nt":
        pytest.skip("the stand-in node and npm are scripts with a #! line")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, line in (("node", "v24.24.0"), ("npm", "11.21.3")):
        tool = bin_dir / name
        tool.write_text(f"#!/bin/sh\necho {line}\n", encoding="utf-8")
        tool.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    script = str(RELEASE / "check_npm_publisher.py")

    def guard(**env: str) -> subprocess.CompletedProcess[str]:
        base = {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "HOME": str(home)}
        base.update(env)
        return subprocess.run(
            [sys.executable, "-I", script], capture_output=True, text=True, env=base
        )

    done = guard()
    assert done.returncode == 0 and done.stdout == "node v24.24.0, npm 11.21.3\n", done
    done = guard(NPM_CONFIG_USERCONFIG="/x/.npmrc")
    assert done.returncode == 1 and "settings file, /x/.npmrc" in done.stderr, done
    (home / ".npmrc").write_text("", encoding="utf-8")
    done = guard()
    assert done.returncode == 1 and "~/.npmrc" in done.stderr, done
    # With no home folder named, there is no telling where npm reads its settings.
    (home / ".npmrc").unlink()
    done = subprocess.run(
        [sys.executable, "-I", script],
        capture_output=True,
        text=True,
        env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
    )
    assert done.returncode == 1 and "HOME" in done.stderr, done
    # A node or an npm that will not start is refused, not taken for an empty line.
    (bin_dir / "npm").write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
    done = guard()
    assert done.returncode == 1 and "npm" in done.stderr, done


# crates.io


def metadata() -> dict[str, Any]:
    return dict(load("crates_release").cargo_metadata())


def crates_case(
    tmp: Path, held: str = "", fault: str = ""
) -> tuple[int, list[str], list[str], ModuleType]:
    crates = load("crates_release")
    meta = metadata()
    lines_sums = []
    for crate, version in crates.crate_set(meta):
        data = f"tarball {crate}\n".encode()
        (tmp / crates.tarball_name(crate, version)).write_bytes(data)
        lines_sums.append(f"{sha256(data)}  {crates.tarball_name(crate, version)}\n")
    sums = "".join(lines_sums)
    release = crates.Release(tmp, sums, meta)
    first = release.order()[0]
    lines: list[str] = []
    with reg.Loopback("crates", reg.Workflow("", "")) as server:

        def upload(file: str) -> None:
            reg.put_like_cargo(server.url, *release.crates[file], release.data[file])

        if held:
            data = release.data[first] if held == "same" else b"another build"
            server.held[release.crates[first]] = reg.Held(data)
        if fault:
            server.faults["wasiverse-catalog"] = fault
        code = crates.publish(tmp, sums, meta, api=server.url, upload=upload, out=lines.append)
        if code == 0:
            code = crates.readback(
                tmp, sums, meta, api=server.url, out=lines.append, wait=0, sleep=lambda _: None
            )
        uploads = list(server.uploads)
    return code, lines, uploads, crates


def test_crates_are_published_in_order_and_read_back(tmp_path: Path) -> None:
    code, lines, uploads, crates = crates_case(tmp_path)
    assert code == 0, lines
    assert uploads == list(crates.ORDER)


@pytest.mark.parametrize(
    ("fault", "needle"),
    [
        ("digest", f"crates.io gives wasiverse-catalog {VERSION} the checksum"),
        ("missing", f"crates.io, asked for wasiverse-catalog {VERSION}, answered 404"),
    ],
)
def test_crates_read_back_fails_naming_the_crate(tmp_path: Path, fault: str, needle: str) -> None:
    code, lines, _, _ = crates_case(tmp_path, fault=fault)
    assert code == 1
    assert needle in lines[-1], lines


def test_crates_skip_the_same_bytes_and_stop_on_others(tmp_path: Path) -> None:
    (tmp_path / "same").mkdir()
    (tmp_path / "other").mkdir()
    code, lines, uploads, _ = crates_case(tmp_path / "same", held="same")
    assert code == 0 and "wasiverse-catalog" not in uploads, lines
    code, lines, uploads, _ = crates_case(tmp_path / "other", held="other")
    assert code == 1 and uploads == []
    assert lines[-1].startswith(f"FAIL: wasiverse-catalog-{VERSION}.crate is on"), lines
    assert sha256(b"another build") in lines[-1]


def test_a_crate_that_packs_to_other_bytes_than_the_attested_file_is_not_published(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crates = load("crates_release")
    meta = metadata()
    packed = tmp_path / "packed"
    packed.mkdir()
    sums = ""
    for crate, version in crates.crate_set(meta):
        name = crates.tarball_name(crate, version)
        (tmp_path / name).write_bytes(name.encode())
        (packed / name).write_bytes(b"other bytes" if crate == "wasiverse" else name.encode())
        sums += f"{sha256(name.encode())}  {name}\n"
    monkeypatch.setattr(crates, "source_copy", lambda repo, into: into)
    monkeypatch.setattr(crates, "pack", lambda source: packed)
    out: list[str] = []
    assert crates.publish(tmp_path, sums, meta, api="http://127.0.0.1:9", out=out.append) == 1
    assert len(out) == 1 and "not the attested" in out[0], out


def test_each_crate_is_read_by_its_exact_name(tmp_path: Path) -> None:
    crates = load("crates_release")
    meta = metadata()
    names = [crates.tarball_name(c, v) for c, v in crates.crate_set(meta)]
    assert names == [
        f"wasiverse-catalog-{VERSION}.crate",
        f"wasiverse-store-{VERSION}.crate",
        f"wasiverse-wasi-p1-{VERSION}.crate",
        f"wasiverse-core-{VERSION}.crate",
        f"wasiverse-{VERSION}.crate",
    ]
    # wasiverse-core's tarball is there and wasiverse's is not: a pattern would take the core's.
    lines = []
    for name in names:
        data = name.encode()
        if name != f"wasiverse-{VERSION}.crate":
            (tmp_path / name).write_bytes(data)
        lines.append(f"{sha256(data)}  {name}\n")
    common = load("publish_common")
    with pytest.raises(common.Wrong, match=re.escape(f"wasiverse-{VERSION}.crate is not in")):
        crates.Release(tmp_path, "".join(lines), meta)
    out: list[str] = []
    assert crates.publish(tmp_path, "".join(lines), meta, api="http://127.0.0.1:9", out=out.append)
    assert out == [f"FAIL: wasiverse-{VERSION}.crate is not in {tmp_path}"]


def test_the_crate_set_refuses_a_crate_out_of_order() -> None:
    crates = load("crates_release")
    meta = metadata()
    for package in meta["packages"]:
        if package["name"] == "wasiverse-py":
            package["publish"] = None
    with pytest.raises(crates.SetError, match="publishes wasiverse-py, which the release does not"):
        crates.crate_set(meta)


def test_every_crate_pins_a_published_crate_to_its_exact_version() -> None:
    # A crate of the set may change in any release, so a crate that needs one names its exact
    # version: no other 0.1.x of a part may be mixed with this release of the whole.
    meta = metadata()
    order = load("crates_release").ORDER
    published = {p["name"]: p["version"] for p in meta["packages"] if p["name"] in order}
    loose = [
        f"{p['name']} needs {d['name']} at {d['req']}"
        for p in meta["packages"]
        for d in p["dependencies"]
        if d["name"] in published and d["req"] != f"={published[d['name']]}"
    ]
    assert loose == []


def test_the_crate_set_refuses_a_part_not_pinned_to_its_exact_version() -> None:
    crates = load("crates_release")
    meta = metadata()
    crates.crate_set(meta)
    for package in meta["packages"]:
        if package["name"] == "wasiverse":
            for dep in package["dependencies"]:
                if dep["name"] == "wasiverse-core":
                    dep["req"] = "^0.1.0"
    # The exact pin the set asks for is the workspace's own version, whatever it is.
    (version,) = {p["version"] for p in meta["packages"] if p["name"] == "wasiverse-core"}
    wanted = re.escape(f"wasiverse needs wasiverse-core at ^0.1.0, not exactly ={version}")
    with pytest.raises(crates.SetError, match=wanted):
        crates.crate_set(meta)


def test_a_crate_packs_the_same_at_another_commit_of_the_same_source(tmp_path: Path) -> None:
    """The build packs the crates at one commit and the release publishes them at another. cargo
    writes the commit it finds into each crate, so the two would differ in nothing else."""
    crates = load("crates_release")
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "lib.rs").write_text("//! Nothing.\n")
    (repo / "Cargo.toml").write_text(
        '[package]\nname = "wasiverse-one"\nversion = "1.0.0"\nedition = "2021"\n'
        'license = "Apache-2.0"\ndescription = "one"\n\n[workspace]\n'
    )
    (repo / "Cargo.lock").write_text(
        'version = 4\n\n[[package]]\nname = "wasiverse-one"\nversion = "1.0.0"\n'
    )
    who = ("-c", "user.name=t", "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    packed = []
    for message in ("one", "two"):
        commit = ["git", *who, "commit", "-q", "--allow-empty", "-m", message]
        subprocess.run(commit, cwd=repo, check=True)
        # The release's catalog replaces the tree's before the crates are packed.
        (repo / "src" / "lib.rs").write_text("//! The release's.\n")
        source = crates.source_copy(repo, tmp_path / message)
        packed.append(crates.pack(source, ("wasiverse-one",)) / "wasiverse-one-1.0.0.crate")
    one, two = (path.read_bytes() for path in packed)
    assert one == two
    with tarfile.open(packed[0]) as crate:
        names = crate.getnames()
        library = crate.extractfile("wasiverse-one-1.0.0/src/lib.rs")
        assert library is not None and library.read() == b"//! The release's.\n"
    assert "wasiverse-one-1.0.0/.cargo_vcs_info.json" not in names


# PyPI


def pypi_case(
    tmp: Path,
    held: str = "",
    fault: str = "",
    attest: bool = True,
    listing: tuple[str, int] | None = None,
) -> tuple[int, list[str], list[str]]:
    pypi = load("pypi_release")
    names = ["wasiverse-1.0.0-cp311-abi3-win_amd64.whl", "wasiverse-1.0.0-cp311-abi3-x.whl"]
    sums = ""
    for name in names:
        data = name.encode()
        (tmp / name).write_bytes(data)
        if attest:
            (tmp / (name + ".publish.attestation")).write_bytes(b"{}")
        sums += f"{sha256(data)}  {name}\n"
    lines: list[str] = []
    with reg.Loopback("pypi", reg.Workflow(REPOSITORY, "")) as server:

        def upload(path: Path) -> None:
            reg.post_like_uv(server.url, path, "1.0.0")

        if held:
            data = names[0].encode() if held == "same" else b"another build"
            server.held[(names[0], "1.0.0")] = reg.Held(data, {"attested": True})
        if fault:
            server.faults[names[0]] = fault
        server.listing = listing
        code = pypi.publish(tmp, sums, "1.0.0", index=server.url, upload=upload, out=lines.append)
        if code == 0:
            code = pypi.readback(
                sums, REPOSITORY, "1.0.0", index=server.url, out=lines.append,
                wait=0, sleep=lambda _: None,
            )  # fmt: skip
        uploads = list(server.uploads)
    return code, lines, uploads


@pytest.mark.parametrize(
    ("fault", "needle"),
    [
        ("digest", "PyPI serves wasiverse-1.0.0-cp311-abi3-win_amd64.whl with SHA-256"),
        ("provenance", "PyPI's provenance for wasiverse-1.0.0-cp311-abi3-win_amd64.whl answered"),
        ("missing", "PyPI does not list wasiverse-1.0.0-cp311-abi3-win_amd64.whl"),
        # A publisher of another repository, workflow file or environment.
        ("repository", PYPI_NOT_OURS),
        ("workflow", PYPI_NOT_OURS),
        ("environment", PYPI_NOT_OURS),
    ],
)
def test_pypi_read_back_fails_naming_the_wheel(tmp_path: Path, fault: str, needle: str) -> None:
    code, lines, _ = pypi_case(tmp_path, fault=fault)
    assert code == 1
    assert needle in lines[-1], lines


def test_pypi_skips_the_same_bytes_stops_on_others_and_needs_each_attestation(
    tmp_path: Path,
) -> None:
    for case in ("ok", "same", "other", "unattested"):
        (tmp_path / case).mkdir()
    code, lines, uploads = pypi_case(tmp_path / "ok")
    assert code == 0 and len(uploads) == 2, lines
    code, lines, uploads = pypi_case(tmp_path / "same", held="same")
    assert code == 0 and uploads == ["wasiverse-1.0.0-cp311-abi3-x.whl"], lines
    code, lines, uploads = pypi_case(tmp_path / "other", held="other")
    assert code == 1 and uploads == [] and sha256(b"another build") in lines[-1]
    code, lines, uploads = pypi_case(tmp_path / "unattested", attest=False)
    assert code == 1 and uploads == []
    assert "has no wasiverse-1.0.0-cp311-abi3-win_amd64.whl.publish.attestation" in lines[-1]


def test_pypi_stops_on_a_file_the_release_did_not_build(tmp_path: Path) -> None:
    pypi = load("pypi_release")
    name = "wasiverse-1.0.0-cp311-abi3-x.whl"
    (tmp_path / name).write_bytes(b"ours")
    (tmp_path / (name + ".publish.attestation")).write_bytes(b"{}")
    sums = f"{sha256(b'ours')}  {name}\n"
    lines: list[str] = []
    with reg.Loopback("pypi", reg.Workflow(REPOSITORY, "")) as server:
        stray = "wasiverse-1.0.0.tar.gz"
        server.held[(stray, "1.0.0")] = reg.Held(b"not ours", {"attested": True})
        assert pypi.publish(tmp_path, sums, "1.0.0", index=server.url, out=lines.append) == 1
        assert server.uploads == []
        assert f"PyPI lists {stray}" in lines[-1] and "did not build" in lines[-1], lines
        assert pypi.readback(
            sums, REPOSITORY, "1.0.0", index=server.url, out=lines.append,
            wait=0, sleep=lambda _: None,
        )  # fmt: skip
        assert f"PyPI lists {stray}" in lines[-1], lines


LISTING_FAULTS = {
    "shape": "the registry's answer is not in the shape it documents (AttributeError)",
    "redirect": "off its scheme or host",
    "big": "answered with more than 1024 bytes",
}


@pytest.mark.parametrize("kind", sorted(LISTING_FAULTS))
def test_pypi_publish_names_a_listing_it_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(load("publish_common"), "MAX_BODY", 1024)
    code, lines, uploads = pypi_case(tmp_path, listing=(kind, 1))
    assert code == 1 and uploads == [], lines
    assert lines[-1].startswith("FAIL: ") and LISTING_FAULTS[kind] in lines[-1], lines


@pytest.mark.parametrize("kind", sorted(LISTING_FAULTS))
def test_pypi_read_back_names_a_last_listing_it_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    # The upload lists once and the read-back once per wheel; the fourth listing is the one that
    # gives the confirmed wheels' addresses.
    monkeypatch.setattr(load("publish_common"), "MAX_BODY", 1024)
    code, lines, uploads = pypi_case(tmp_path, listing=(kind, 4))
    assert code == 1 and len(uploads) == 2, lines
    assert sum(line.startswith("ok: ") for line in lines) == 2, lines
    assert lines[-1].startswith("FAIL: ") and LISTING_FAULTS[kind] in lines[-1], lines


# The GitHub release.


class FakeGitHub:
    """`gh` as the release script calls it, over releases kept in memory. Every call is kept."""

    def __init__(self, lists_late: int = 0) -> None:
        self.releases: dict[str, dict[str, Any]] = {}
        self.calls: list[list[str]] = []
        self.next_id = 1
        # How many lists after a draft is made still leave it out, as GitHub's can.
        self.lists_late = lists_late
        self.unlisted: dict[str, int] = {}
        # Uploads come several at once, and each asset has an id of its own.
        self.one_at_a_time = threading.Lock()

    def __call__(self, args: list[str]) -> tuple[int, str]:
        with self.one_at_a_time:
            return self.answer(args)

    def answer(self, args: list[str]) -> tuple[int, str]:
        self.calls.append(args)
        if args[:2] == ["api", "--paginate"]:
            assert "--jq" not in args, "a filter holding the tag's text"
            # Every release, as GitHub lists them a page at a time: one JSON array per page,
            # here with an unrelated release first and a page of its own.
            listed = [{"id": 99, "tag_name": "other", "draft": False, "assets": []}]
            for n, (tag, rel) in enumerate(self.releases.items(), 1):
                if self.unlisted.get(tag, 0) > 0:
                    self.unlisted[tag] -= 1
                    continue
                assets = [
                    {"id": a["id"], "name": k, "digest": a["digest"]}
                    for k, a in rel["assets"].items()
                ]
                listed.append({"id": n, "tag_name": tag, "draft": rel["draft"], "assets": assets})
            return 0, json.dumps(listed[:1]) + json.dumps(listed[1:]) + "\n"
        if args[:2] == ["release", "create"]:
            assert "--draft" in args and "--latest=false" in args and "--notes-file" in args
            assert ("--verify-tag" in args) != ("--target" in args)
            self.releases[args[2]] = {"draft": True, "assets": {}}
            self.unlisted[args[2]] = self.lists_late
            return 0, ""
        if args[:2] == ["release", "upload"]:
            rel = self.releases[args[2]]
            path = Path(args[3])
            assert path.name not in rel["assets"], "an upload over an asset in place"
            rel["assets"][path.name] = {
                "id": self.next_id,
                "digest": "sha256:" + sha256(path.read_bytes()),
            }
            self.next_id += 1
            return 0, ""
        if args[:3] == ["api", "-X", "DELETE"]:
            asset_id = int(args[3].rsplit("/", 1)[1])
            for rel in self.releases.values():
                assert rel["draft"], "an asset deleted from a published release"
                for name, a in list(rel["assets"].items()):
                    if a["id"] == asset_id:
                        del rel["assets"][name]
            return 0, ""
        if args[:2] == ["release", "edit"]:
            latest = str(args[2].startswith("wasiverse-v")).lower()
            assert "--draft=false" in args and f"--latest={latest}" in args
            self.releases[args[2]]["draft"] = False
            return 0, ""
        raise AssertionError(f"unexpected gh call {args}")


def test_the_tag_is_matched_in_python_never_inside_a_filter() -> None:
    gr = load("github_release")
    fake = FakeGitHub()
    tag = 'sec-runner-x" or true'
    fake.releases[tag] = {"draft": True, "assets": {}}
    fake.releases["sec-runner-x"] = {"draft": False, "assets": {}}
    found = gr.find(fake, "o/r", tag)
    assert found is not None and found.draft
    assert gr.find(fake, "o/r", "sec-runner-y") is None


def _assets(tmp: Path, files: dict[str, bytes]) -> tuple[Path, Path]:
    folder = tmp / "assets"
    folder.mkdir(exist_ok=True)
    sums = ""
    for name, data in files.items():
        (folder / name).write_bytes(data)
        sums += f"{sha256(data)}  {name}\n"
    (folder / "SHA256SUMS").write_text(sums, encoding="utf-8")
    notes = tmp / "notes.md"
    notes.write_text("notes\n", encoding="utf-8")
    return folder, notes


def gh_release(
    fake: Any, verb: str, folder: Path, notes: Path, tag: str = "wasiverse-v1.0.0"
) -> int:
    gr = load("github_release")
    args = [verb, "--repo", "o/r", "--tag", tag]
    if verb != "publish":
        args += ["--dir", str(folder), "--sums", str(folder / "SHA256SUMS")]
    if verb == "upload":
        args += ["--notes", str(notes)]
    return int(gr.main(args, run=fake))


@pytest.mark.parametrize("tag", ["wasiverse-v1.0.0", "programs-7"])
def test_the_release_is_a_draft_until_whole_and_only_wasiverse_is_latest(
    tmp_path: Path, tag: str
) -> None:
    fake = FakeGitHub()
    folder, notes = _assets(tmp_path, {"a.tar.gz": b"a", "b.whl": b"b"})
    assert gh_release(fake, "upload", folder, notes, tag) == 0
    rel = fake.releases[tag]
    assert rel["draft"] and set(rel["assets"]) == {"a.tar.gz", "b.whl", "SHA256SUMS"}
    assert gh_release(fake, "check", folder, notes, tag) == 0
    assert gh_release(fake, "publish", folder, notes, tag) == 0
    assert not rel["draft"]
    creates = [c for c in fake.calls if c[:2] == ["release", "create"]]
    assert len(creates) == 1
    assert all("--clobber" not in c and "--generate-notes" not in c for c in fake.calls)


def test_a_draft_the_list_shows_late_is_waited_for(tmp_path: Path) -> None:
    # GitHub's list of releases can leave out a draft made a moment ago.
    gr = load("github_release")
    fake = FakeGitHub(lists_late=3)
    folder, notes = _assets(tmp_path, {"a.tar.gz": b"a"})
    waits: list[float] = []
    sums = (folder / "SHA256SUMS").read_text(encoding="utf-8")
    gr.upload(fake, "o/r", "wasiverse-v1.0.0", folder, sums, notes, print, pause=waits.append)
    rel = fake.releases["wasiverse-v1.0.0"]
    assert rel["draft"] and set(rel["assets"]) == {"a.tar.gz", "SHA256SUMS"}
    assert len(waits) == 3
    assert len([c for c in fake.calls if c[:2] == ["release", "create"]]) == 1


def test_a_draft_the_list_never_shows_stops_the_upload(tmp_path: Path) -> None:
    gr = load("github_release")
    fake = FakeGitHub(lists_late=10_000)
    folder, notes = _assets(tmp_path, {"a.tar.gz": b"a"})
    waits: list[float] = []
    sums = (folder / "SHA256SUMS").read_text(encoding="utf-8")
    with pytest.raises(gr.ReleaseError, match="cannot be found"):
        gr.upload(fake, "o/r", "wasiverse-v1.0.0", folder, sums, notes, print, pause=waits.append)
    assert 60 <= sum(waits) <= 300
    assert [c for c in fake.calls if c[:2] == ["release", "upload"]] == []


def test_a_rerun_reuses_the_draft_and_replaces_only_what_differs(tmp_path: Path) -> None:
    fake = FakeGitHub()
    folder, notes = _assets(tmp_path, {"a.tar.gz": b"a", "b.whl": b"b"})
    assert gh_release(fake, "upload", folder, notes) == 0
    rel = fake.releases["wasiverse-v1.0.0"]
    rel["assets"]["stray.txt"] = {"id": 99, "digest": "sha256:" + "0" * 64}
    folder, notes = _assets(tmp_path, {"a.tar.gz": b"a", "b.whl": b"rebuilt"})
    fake.calls.clear()
    assert gh_release(fake, "upload", folder, notes) == 0
    assert [c for c in fake.calls if c[:2] == ["release", "create"]] == []
    uploaded = [Path(c[3]).name for c in fake.calls if c[:2] == ["release", "upload"]]
    assert sorted(uploaded) == ["SHA256SUMS", "b.whl"]
    assert "stray.txt" not in rel["assets"]
    assert gh_release(fake, "check", folder, notes) == 0


def test_a_release_whose_tag_is_not_there_names_the_commit_to_tag(tmp_path: Path) -> None:
    gr = load("github_release")
    fake = FakeGitHub()
    folder, notes = _assets(tmp_path, {"jq.wasm.zst": b"jq"})
    argv = ["upload", "--repo", "o/r", "--tag", "programs-7", "--dir", str(folder)]
    argv += ["--sums", str(folder / "SHA256SUMS"), "--notes", str(notes), "--target", "c" * 40]
    assert gr.main(argv, run=fake) == 0
    (create,) = (c for c in fake.calls if c[:2] == ["release", "create"])
    assert create[create.index("--target") + 1] == "c" * 40


def test_a_file_that_will_not_upload_stops_the_release(tmp_path: Path) -> None:
    fake = FakeGitHub()
    folder, notes = _assets(tmp_path, {f"{n}.zst": bytes([n]) for n in range(20)})

    def one_fails(args: list[str]) -> tuple[int, str]:
        if args[:2] == ["release", "upload"] and args[3].endswith("/7.zst"):
            return 1, ""
        return fake(args)

    assert gh_release(one_fails, "upload", folder, notes) == 1
    assert "7.zst" not in fake.releases["wasiverse-v1.0.0"]["assets"]


def test_a_published_release_is_never_changed(tmp_path: Path) -> None:
    fake = FakeGitHub()
    folder, notes = _assets(tmp_path, {"a.tar.gz": b"a"})
    assert gh_release(fake, "upload", folder, notes) == 0
    assert gh_release(fake, "publish", folder, notes) == 0
    # A re-run after publishing finds every file and changes nothing.
    assert gh_release(fake, "upload", folder, notes) == 0
    folder, notes = _assets(tmp_path, {"a.tar.gz": b"another build"})
    assert gh_release(fake, "upload", folder, notes) == 1
    assert gh_release(fake, "check", folder, notes) == 1


# The pinned images and tools.


def test_every_image_is_pinned_by_digest_and_a_line_without_one_is_refused() -> None:
    pins = load("release_pins")
    text = pins.PINS.read_text(encoding="utf-8")
    images = [line.split()[1] for line in text.splitlines() if "docker://" in line]
    assert sorted(images) == ["almalinux-8.10-20261114", "alpine-3.24.4"]
    for name in images:
        ref = pins.image(name, text)
        assert ref.startswith("docker.io/library/") and "@sha256:" in ref
    with pytest.raises(pins.PinError, match="has no digest"):
        pins.image("alpine", "latest  alpine  docker://docker.io/library/alpine:3\n")
    with pytest.raises(pins.PinError, match="is not an image"):
        pins.image("node-v22.24.0-linux-x64.tar.xz", text)
    with pytest.raises(pins.PinError, match="is not fetched over https"):
        pins.fetch("x", f"{'0' * 64}  x  http://example.invalid/x\n", Path("unused"))


# The committed pins of a lane without Stage 1.

COMMITTED = REPO_ROOT / "manifests" / "artifacts.toml"
# The releases the committed catalog's programs come from, each once and in order. A release job
# puts its own catalog in its place, for its own tag, so the checks read the tags there.
COMMITTED_TAGS = list(
    dict.fromkeys(
        str(program["release_tag"])
        for program in tomllib.loads(COMMITTED.read_text(encoding="utf-8"))["programs"]
    )
)


def published_release(tmp: Path, manifest: str) -> Path:
    """A release folder as the lane downloads it: the release's artifacts.toml and a SHA256SUMS
    listing it and every program file by asset name, at the digest the manifest pins."""
    import tomllib

    folder = tmp / "release"
    folder.mkdir()
    (folder / "artifacts.toml").write_text(manifest, encoding="utf-8")
    lines = {"artifacts.toml": sha256(manifest.encode("utf-8"))}
    for program in tomllib.loads(manifest)["programs"]:
        for f in program["files"]:
            lines[f["asset_name"]] = f.get("compressed_sha256", f["sha256"])
    sums = "".join(f"{digest}  {name}\n" for name, digest in sorted(lines.items()))
    (folder / "SHA256SUMS").write_text(sums, encoding="utf-8")
    return folder


def committed_copy(tmp: Path, text: str) -> Path:
    path = tmp / "committed.toml"
    path.write_text(text, encoding="utf-8")
    return path


def check_pins(manifest: Path, release: Path, tags: Iterable[str] = COMMITTED_TAGS) -> Any:
    """Check the pins against one folder, which stands for the release under each of the tags."""
    args = ["check", "--manifest", str(manifest)]
    for tag in tags:
        args += ["--release", f"{tag}={release}"]
    return run_script("committed_pins", *args)


def test_the_committed_pins_name_each_release_once() -> None:
    done = run_script("committed_pins", "tags", "--manifest", str(COMMITTED))
    assert (done.returncode, done.stdout) == (0, "".join(f"{tag}\n" for tag in COMMITTED_TAGS)), (
        done.stderr
    )


def test_a_manifest_its_release_published_passes(tmp_path: Path) -> None:
    text = COMMITTED.read_text(encoding="utf-8")
    done = check_pins(COMMITTED, published_release(tmp_path, text))
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("committed pins: ")


def with_another_reactor(manifest: str) -> str:
    """The manifest with another digest pinned for JavaScript's reactor."""
    old = 'local_path = "js/js-reactor.wasm"\nasset_name = "js-reactor.wasm.zst"\nsha256 = "'
    assert old in manifest
    start = manifest.index(old) + len(old)
    return manifest[:start] + "0" * 64 + manifest[start + 64 :]


def test_each_program_is_held_to_the_release_it_names(tmp_path: Path) -> None:
    """Of two releases that differ in JavaScript's reactor, only the one JavaScript names counts."""
    text = COMMITTED.read_text(encoding="utf-8")
    folders = []
    for name, manifest in (("same", text), ("other", with_another_reactor(text))):
        (tmp_path / name).mkdir()
        folders.append(published_release(tmp_path / name, manifest))
    same, other = folders
    named = re.compile(r'(?m)^(name = "js"\n(?:.+\n)*?release_tag = )"[^"]+"$')
    two, moved = named.subn(r'\1"programs-of-js"', text)
    assert moved == 1
    catalog = committed_copy(tmp_path, two)
    for js, rest, code in ((same, other, 0), (other, same, 1)):
        releases = [f"programs-of-js={js}", *(f"{tag}={rest}" for tag in COMMITTED_TAGS)]
        for given in (releases, releases[::-1]):
            args = [word for release in given for word in ("--release", release)]
            done = run_script("committed_pins", "check", "--manifest", str(catalog), *args)
            assert done.returncode == code, done.stderr
            assert ("js js/js-reactor.wasm: sha256" in done.stderr) == bool(code)


def test_one_changed_pin_fails_and_names_its_file(tmp_path: Path) -> None:
    text = COMMITTED.read_text(encoding="utf-8")
    release = published_release(tmp_path, text)
    changed = with_another_reactor(text)
    done = check_pins(committed_copy(tmp_path, changed), release)
    assert done.returncode == 1
    assert "js js/js-reactor.wasm: sha256" in done.stderr
    assert done.stderr.count("\n") == 1, done.stderr


def test_a_compiled_file_is_not_compared(tmp_path: Path) -> None:
    text = COMMITTED.read_text(encoding="utf-8")
    release = published_release(tmp_path, text)
    anchor = 'local_path = "js/js-notices.zip"\n'
    end = text.index("\n\n", text.index(anchor)) + 1
    compiled = (
        '\n[[programs.files]]\nrole = "cwasm"\nlocal_path = "js/js-linux-x86_64.cwasm"\n'
        f'asset_name = "js-linux-x86_64.cwasm.zst"\nsha256 = "{"0" * 64}"\nsize_bytes = 1\n'
        f'compressed_sha256 = "{"1" * 64}"\ncompressed_size_bytes = 1\n'
        'platform = "linux-x86_64"\n'
    )
    done = check_pins(committed_copy(tmp_path, text[:end] + compiled + text[end:]), release)
    assert done.returncode == 0, done.stderr


def test_a_published_manifest_its_sums_do_not_list_fails(tmp_path: Path) -> None:
    text = COMMITTED.read_text(encoding="utf-8")
    release = published_release(tmp_path, text)
    (release / "artifacts.toml").write_text(text + "\n", encoding="utf-8")
    done = check_pins(COMMITTED, release)
    assert done.returncode == 1
    assert "artifacts.toml is not the one its SHA256SUMS lists" in done.stderr


def test_a_file_the_release_sums_do_not_carry_fails(tmp_path: Path) -> None:
    text = COMMITTED.read_text(encoding="utf-8")
    release = published_release(tmp_path, text)
    sums = (release / "SHA256SUMS").read_text(encoding="utf-8")
    kept = "".join(line for line in sums.splitlines(True) if "  js-notices.zip" not in line)
    (release / "SHA256SUMS").write_text(kept, encoding="utf-8")
    done = check_pins(COMMITTED, release)
    assert done.returncode == 1
    assert "js js/js-notices.zip: js-notices.zip is not in" in done.stderr


def test_a_release_not_given_and_a_strange_tag_are_refused(tmp_path: Path) -> None:
    text = COMMITTED.read_text(encoding="utf-8")
    release = published_release(tmp_path, text)
    done = check_pins(COMMITTED, release, tags=["wasiverse-v9.9.9"])
    assert done.returncode == 1
    assert f"no release folder for {COMMITTED_TAGS[0]}" in done.stderr
    assert f'"{COMMITTED_TAGS[0]}"' in text
    strange = committed_copy(tmp_path, text.replace(f'"{COMMITTED_TAGS[0]}"', '"../v0"'))
    done = run_script("committed_pins", "tags", "--manifest", str(strange))
    assert done.returncode == 1
    assert "not a release tag" in done.stderr
