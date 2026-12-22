"""Publish the release's npm packages and read them back.

    python3 -I release/npm_release.py set --root crates/wasiverse-node
    python3 -I release/npm_release.py publish --dir <assets> --sums <SHA256SUMS> --root <folder>
    python3 -I release/npm_release.py readback --dir <assets> --sums <SHA256SUMS> --root <folder>
        --repository <owner>/<repo> --ref refs/tags/<tag>
    python3 -I release/npm_release.py repository --dir <assets> --root <folder>
        --repository <owner>/<repo> [--strict] [--summary <file>]
    python3 -I release/npm_release.py rehearse

The set is the root package's `optionalDependencies`, then the root: one platform package per
row of the release's archives (`release/archives.py`), each at the root's version. A package the
root names that no row builds, a row whose package the root does not name, or a version that is
not the root's, stops the script before anything is published. `set` prints each package's
name and the file `npm pack` gave it, one per line, the root last.

`publish` stages the very files the release packed with `npm pack` and attested, not a new pack of
a folder: `npm stage publish <file>.tgz --provenance --access public`. A staged version is on npm
and cannot be installed until a person puts it live with a second factor, so the run alone can
publish nothing. A version an earlier attempt staged stops nothing. One the registry already holds
with the file's own integrity is skipped; one it holds with another integrity stops the run,
naming both.

`repository` reads `package/package.json` in every file of the set and compares its
`repository.url`, with `git+` and `.git` taken off and case folded, with the repository that
publishes it: npm refuses a provenance publish whose package names another repository. Each
difference is printed (and added to `--summary`); with `--strict`, as on a publishing tag, it
also fails the run.

`readback` asks the registry, for every package, that the version's `dist.integrity` is the
SHA-512 of the attested file, and that npm's SLSA provenance names that file and was made by this
repository's `release.yml` at the tag's ref. `--minutes` is how long it waits for the person.

`rehearse` runs `publish` and `readback` against a stand-in registry on a loopback address, with
made-up packages, and then the cases that must fail: the registry serving another integrity, a
package with no provenance, a package missing, a version held with other bytes, a provenance made
by another repository, at another ref or by another workflow file; and the case that must be
skipped, a version held with the same bytes. It checks the root went last. It exits 0
when every case ends as it should. Standard library only.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
# The release runs its scripts with -I, which keeps this folder off the path; the shared module
# sits beside this one.
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import publish_common as common  # noqa: E402

REGISTRY = "https://registry.npmjs.org"
WORKFLOW_PATH = ".github/workflows/release.yml"
SLSA = "https://slsa.dev/provenance/v1"
SCOPE = "@wasiverse/native-"
# Who the stand-in registry says built the rehearsal's packages.
REHEARSAL_REPOSITORY = "ClayGendron/wasiverse"
REHEARSAL_REF = "refs/tags/wasiverse-v0.0.0-rehearsal"


class SetError(Exception):
    """The root package and the release's rows do not agree on the npm set."""


def integrity_of(data: bytes) -> str:
    """npm's `dist.integrity` of a tarball: its SHA-512, base64, after `sha512-`."""
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")


def tarball_name(name: str, version: str) -> str:
    """The file `npm pack` writes for a package: `@scope/name` becomes `scope-name`."""
    return f"{name.removeprefix('@').replace('/', '-')}-{version}.tgz"


def package_set(root: Path) -> list[tuple[str, str]]:
    """(name, version) of every package the release publishes: the platform packages in the
    root's order, then the root."""
    archives = common.sibling("archives")
    doc = json.loads((root / "package.json").read_text(encoding="utf-8"))
    version = str(doc["version"])
    optional: dict[str, str] = dict(doc.get("optionalDependencies") or {})
    rows = {f"{SCOPE}{archives.npm_folder(t)}": t for t in archives.TARGETS}
    problems = []
    for name, wanted in optional.items():
        if name not in rows:
            problems.append(f"the root names {name}, which no build row makes")
        elif wanted != version:
            problems.append(f"the root asks {name}@{wanted}, not its own version {version}")
        else:
            folder = root / "npm" / archives.npm_folder(rows[name])
            own = json.loads((folder / "package.json").read_text(encoding="utf-8"))
            if (own.get("name"), own.get("version")) != (name, version):
                problems.append(f"{folder}/package.json is {own.get('name')}@{own.get('version')}")
    for name in rows:
        if name not in optional:
            problems.append(f"the build row's package {name} is not in the root's set")
    if problems:
        raise SetError("; ".join(problems))
    return [(name, version) for name in optional] + [(str(doc["name"]), version)]


def _manifest_in(data: bytes) -> dict[str, Any]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as t:
        found = t.extractfile("package/package.json")
        if found is None:
            raise common.Wrong("the tarball has no package/package.json")
        doc = json.loads(found.read())
    if not isinstance(doc, dict):
        raise common.Wrong("the tarball's package.json is not an object")
    return doc


def _address(url: str) -> str:
    """A repository address as npm compares it: no `git+`, no `.git`, no trailing slash."""
    url = url.strip().removeprefix("git+").rstrip("/").removesuffix(".git")
    return url.casefold()


def repository_problems(folder: Path, root: Path, repository: str) -> list[str]:
    """One line for each package of the set whose `repository.url` is not `repository`'s."""
    want = f"https://github.com/{repository}"
    problems = []
    for name, version in package_set(root):
        doc = _manifest_in((folder / tarball_name(name, version)).read_bytes())
        field = doc.get("repository")
        url = str(field.get("url", "") if isinstance(field, dict) else field or "")
        if _address(url) != _address(want):
            problems.append(
                f"{name} names its repository {url or 'nowhere'}, and {want} publishes it"
            )
    return problems


class Release:
    """The release's npm files, checked against SHA256SUMS and against the names they carry."""

    def __init__(self, folder: Path, sums: str, root: Path) -> None:
        self.packages = package_set(root)
        self.files = {tarball_name(n, v): (n, v) for n, v in self.packages}
        self.data = common.attested_files(folder, sums, self.files)
        for file, (name, version) in self.files.items():
            inside = _manifest_in(self.data[file])
            if (inside.get("name"), inside.get("version")) != (name, version):
                raise common.Wrong(
                    f"{file} holds {inside.get('name')}@{inside.get('version')}, not "
                    f"{name}@{version}"
                )

    def order(self) -> list[str]:
        return list(self.files)

    def integrity(self, file: str) -> str:
        return integrity_of(self.data[file])


def _held(release: Release, registry: str, fetch: common.Fetch) -> Callable[[str], str | None]:
    def held(file: str) -> str | None:
        name, version = release.files[file]
        doc = common.get_json_or_none(fetch, f"{registry}/{quote(name, safe='@')}", name)
        entry = ((doc or {}).get("versions") or {}).get(version)
        if entry is None:
            return None
        return str((entry.get("dist") or {}).get("integrity", ""))

    return held


def npm_stage(registry: str) -> Callable[[Path], None]:
    """The real upload: npm stages the attested file and adds its provenance."""

    def upload(path: Path) -> None:
        # npm reads `folder/file.tgz` as a GitHub repository of that owner and name, and clones
        # it. A whole path is always read as a file.
        command = ["npm", "stage", "publish", str(path.resolve()), "--provenance"]
        # A rehearsal's version has a hyphen after its three numbers, and no plain install takes it.
        rehearsal = re.search(r"-\d+\.\d+\.\d+-[a-z]+\.\d+\.tgz$", path.name)
        command += ["--access", "public", "--tag", "next" if rehearsal else "latest"]
        if registry != REGISTRY:
            command += ["--registry", registry + "/"]
        done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        print(done.stdout, end="", flush=True)
        if done.returncode != 0 and "previously staged version" not in done.stdout:
            raise common.Wrong(f"npm stage publish exited {done.returncode}")

    return upload


def publish(
    folder: Path,
    sums: str,
    root: Path,
    *,
    registry: str = REGISTRY,
    upload: Callable[[Path], None] | None = None,
    fetch: common.Fetch = common.fetch_url,
    out: common.Out = print,
) -> int:
    try:
        release = Release(folder, sums, root)
    except (SetError, common.Wrong) as error:
        out(f"FAIL: {error}")
        return 1
    send = upload or npm_stage(registry)
    return common.publish_each(
        release.order(),
        _held(release, registry, fetch),
        release.integrity,
        lambda file: send(folder / file),
        registry=registry,
        out=out,
    )


def judge(
    release: Release, registry: str, repository: str, ref: str, fetch: common.Fetch
) -> Callable[[str], str]:
    want_repo = f"https://github.com/{repository}".casefold()

    def one(file: str) -> str:
        name, version = release.files[file]
        doc = common.get_json(
            fetch, f"{registry}/{quote(name, safe='@')}", f"npm, asked for {name},"
        )
        entry = (doc.get("versions") or {}).get(version)
        if entry is None:
            raise common.Missing(f"npm lists no {name}@{version}")
        dist = entry.get("dist") or {}
        integrity = str(dist.get("integrity", ""))
        if integrity != release.integrity(file):
            raise common.Wrong(
                f"npm serves {name}@{version} with integrity {integrity or 'none'}; the attested "
                f"file's is {release.integrity(file)}"
            )
        url = str((dist.get("attestations") or {}).get("url", ""))
        if not url:
            raise common.Missing(f"npm holds no provenance for {name}@{version}")
        if not url.startswith(registry + "/"):
            raise common.Wrong(f"npm names its provenance at {url!r}, off {registry}")
        sha512 = base64.b64decode(integrity.removeprefix("sha512-")).hex()
        bundle = common.get_json(fetch, url, f"{name}'s provenance")
        for entry in bundle.get("attestations") or []:
            if entry.get("predicateType") != SLSA:
                continue
            payload = ((entry.get("bundle") or {}).get("dsseEnvelope") or {}).get("payload", "")
            statement = json.loads(base64.b64decode(payload))
            subjects = statement.get("subject") or []
            ours = any((s.get("digest") or {}).get("sha512") == sha512 for s in subjects)
            build = (statement.get("predicate") or {}).get("buildDefinition") or {}
            wf = (build.get("externalParameters") or {}).get("workflow") or {}
            if (
                ours
                and str(wf.get("repository", "")).casefold() == want_repo
                and wf.get("ref") == ref
                and wf.get("path") == WORKFLOW_PATH
            ):
                return f"ok: {name}@{version} on npm is the attested file, with its provenance"
        raise common.Wrong(
            f"npm's SLSA provenance for {name}@{version} does not name the attested file built by "
            f"{repository} {WORKFLOW_PATH} at {ref}"
        )

    return one


def readback(
    folder: Path,
    sums: str,
    root: Path,
    repository: str,
    ref: str,
    *,
    registry: str = REGISTRY,
    fetch: common.Fetch = common.fetch_url,
    out: common.Out = print,
    tries: int = common.TRIES,
    wait: float = common.WAIT,
    sleep: common.Sleep | None = None,
) -> int:
    try:
        release = Release(folder, sums, root)
    except (SetError, common.Wrong) as error:
        out(f"FAIL: {error}")
        return 1
    kwargs: dict[str, Any] = {"tries": tries, "wait": wait, "out": out}
    if sleep is not None:
        kwargs["sleep"] = sleep
    return common.read_back(
        release.order(), judge(release, registry, repository, ref, fetch), **kwargs
    )


# The rehearsal.


def _fake_tgz(name: str, version: str) -> bytes:
    manifest = json.dumps({"name": name, "version": version}).encode()
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as t:
        info = tarfile.TarInfo("package/package.json")
        info.size = len(manifest)
        t.addfile(info, io.BytesIO(manifest))
    return raw.getvalue()


def _put_like_npm(registry: str) -> Callable[[Path], None]:
    """An upload in the shape `npm publish` sends: the package document with the tarball as a
    base64 attachment."""
    from urllib.request import Request, urlopen

    def upload(path: Path) -> None:
        data = path.read_bytes()
        meta = _manifest_in(data)
        name, version = str(meta["name"]), str(meta["version"])
        integrity = integrity_of(data)
        doc = {
            "name": name,
            "versions": {version: {**meta, "dist": {"integrity": integrity}}},
            "_attachments": {
                path.name: {
                    "content_type": "application/octet-stream",
                    "data": base64.b64encode(data).decode(),
                    "length": len(data),
                }
            },
        }
        request = Request(
            f"{registry}/{quote(name, safe='@')}",
            data=json.dumps(doc).encode(),
            method="PUT",
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=common.TIMEOUT) as response:
            if response.status != 200:
                raise common.Wrong(f"the registry answered {response.status}")

    return upload


def _stage(tmp: Path, root: Path) -> tuple[Path, str]:
    """Made-up tarballs for every package of the set, and their SHA256SUMS."""
    folder = tmp / "assets"
    folder.mkdir()
    lines = []
    for name, version in package_set(root):
        file = tarball_name(name, version)
        data = _fake_tgz(name, version)
        (folder / file).write_bytes(data)
        lines.append(f"{common.sha256(data)}  {file}\n")
    return folder, "".join(lines)


def rehearse(root: Path, out: common.Out = print) -> int:
    import tempfile

    reg = common.sibling("loopback_registries")
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        folder, sums = _stage(Path(tmp), root)
        release = Release(folder, sums, root)
        files = release.order()
        first, root_file = files[0], files[-1]
        first_name = release.files[first][0]

        def case(
            label: str, want: int, needle: str, held: str = "", fault: tuple[str, str] = ("", "")
        ) -> list[str]:
            nonlocal ok
            workflow = reg.Workflow(REHEARSAL_REPOSITORY, REHEARSAL_REF)
            with reg.Loopback("npm", workflow) as server:
                if held:
                    data = release.data[first] if held == "same" else b"another build"
                    server.held[release.files[first]] = reg.Held(data)
                if fault[0]:
                    server.faults[fault[0]] = fault[1]
                lines: list[str] = []
                got = publish(
                    folder,
                    sums,
                    root,
                    registry=server.url,
                    upload=_put_like_npm(server.url),
                    out=lines.append,
                )
                if got == 0:
                    got = readback(
                        folder,
                        sums,
                        root,
                        REHEARSAL_REPOSITORY,
                        REHEARSAL_REF,
                        registry=server.url,
                        out=lines.append,
                        wait=0,
                        sleep=lambda _: None,
                    )
                ok = common.expect(label, got, want, lines, needle, out) and ok
                return list(server.uploads)

        uploads = case("every package published and read back", 0, f"ok: {first_name}@")
        if uploads[-1] != release.files[root_file][0] or len(uploads) != len(files):
            out(f"rehearsal: the root is published last: FAIL: {uploads}")
            ok = False
        else:
            out("rehearsal: the root is published last: as it should be")
        case("a version held with the attested bytes is skipped", 0, f"skip: {first}", "same")
        case("a version held with other bytes stops the run", 1, f"FAIL: {first} is on", "other")
        case(
            "npm serving another integrity",
            1,
            f"npm serves {first_name}@",
            "",
            (first_name, "digest"),
        )
        case(
            "a package with no provenance",
            1,
            f"no provenance for {first_name}@",
            "",
            (first_name, "provenance"),
        )
        missing = f"npm, asked for {first_name}, answered 404"
        case("a package missing from npm", 1, missing, "", (first_name, "missing"))
        # A provenance is ours only when this repository's workflow made it at the tag's ref.
        made = f"provenance for {first_name}@"
        for fault in ("repository", "ref", "workflow"):
            case(f"a provenance from another {fault}", 1, made, "", (first_name, fault))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    one = sub.add_parser("set")
    one.add_argument("--root", type=Path, required=True)
    for verb in ("publish", "readback"):
        p = sub.add_parser(verb)
        p.add_argument("--dir", type=Path, required=True)
        p.add_argument("--sums", type=Path, required=True)
        p.add_argument("--root", type=Path, required=True)
        p.add_argument("--registry", default=REGISTRY)
        if verb == "readback":
            p.add_argument("--repository", required=True)
            p.add_argument("--ref", required=True)
            p.add_argument("--minutes", type=int, default=2)
    repo = sub.add_parser("repository")
    repo.add_argument("--dir", type=Path, required=True)
    repo.add_argument("--root", type=Path, required=True)
    repo.add_argument("--repository", required=True)
    repo.add_argument("--strict", action="store_true")
    repo.add_argument("--summary", type=Path)
    again = sub.add_parser("rehearse")
    again.add_argument("--root", type=Path, default=HERE.parent / "crates" / "wasiverse-node")
    ns = parser.parse_args(argv)
    if ns.command == "rehearse":
        return rehearse(ns.root)
    if ns.command == "repository":
        try:
            problems = repository_problems(ns.dir, ns.root, ns.repository)
        except (SetError, common.Wrong, OSError) as error:
            print(f"FAIL: {error}")
            return 1
        for line in problems:
            print(f"FAIL: {line}" if ns.strict else line)
        if ns.summary and problems:
            with ns.summary.open("a", encoding="utf-8") as handle:
                handle.writelines(f"- npm: {line}\n" for line in problems)
        if not problems:
            print(f"ok: every npm package names https://github.com/{ns.repository}")
        return 1 if ns.strict and problems else 0
    if ns.command == "set":
        try:
            for name, version in package_set(ns.root):
                print(f"{name}\t{tarball_name(name, version)}")
        except SetError as error:
            print(f"FAIL: {error}", file=sys.stderr)
            return 1
        return 0
    sums = ns.sums.read_text(encoding="utf-8")
    registry = ns.registry.rstrip("/")
    if ns.command == "publish":
        return publish(ns.dir, sums, ns.root, registry=registry)
    tries = ns.minutes * 60 // common.WAIT
    return readback(ns.dir, sums, ns.root, ns.repository, ns.ref, registry=registry, tries=tries)


if __name__ == "__main__":
    sys.exit(main())
