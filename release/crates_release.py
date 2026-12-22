"""Publish the release's crates to crates.io and read them back.

    python3 -I release/crates_release.py names [--metadata <file>]
    python3 -I release/crates_release.py pack --dir <folder> [--metadata <file>]
    python3 -I release/crates_release.py publish --dir <assets> --sums <SHA256SUMS>
        [--metadata <file>]
    python3 -I release/crates_release.py readback --dir <assets> --sums <SHA256SUMS>
        [--metadata <file>]
    python3 -I release/crates_release.py rehearse

The set is the five crates the workspace publishes, in the order each needs the ones before it:
`wasiverse-catalog`, `wasiverse-store`, `wasiverse-wasi-p1`, `wasiverse-core`, and `wasiverse`.
Their versions come from `cargo metadata` (read from `--metadata`, else run offline). A crate the
workspace would publish that is not in the set, a crate of the set the workspace does not publish,
a crate that needs one published after it, or a crate that needs another of the set at any
requirement but its exact version (`=0.1.0`), stops the script before anything is published. The
four crates under `wasiverse` are its parts and may change in any release, so no other version of
a part may be mixed with this one.
`names` prints each crate's tarball name, `<crate>-<version>.crate`, one per line in that order.
Every step reads them by that name, never by a pattern: `wasiverse-*.crate` would also match
`wasiverse-core-<version>.crate`. `pack` packs them into a folder, with CRATE_SHA256SUMS.

`publish` first packs the workspace again and requires each tarball to be the attested file, byte
for byte, since `cargo publish` uploads what it packs, not a file it is given. Then, crate by
crate, a version crates.io already holds with the attested file's SHA-256 is skipped, one it holds
with another stops the run naming both, and any other is published with
`cargo publish -p <crate> --locked --no-verify`. `readback` asks crates.io, for each crate, that
the version's checksum is the attested file's SHA-256.

`rehearse` runs `publish` and `readback` against a stand-in for crates.io on a loopback address,
with made-up tarballs, and the cases that must fail: a wrong checksum, a crate missing, a version
held with other bytes; and the one that must be skipped, a version held with the same bytes. It
exits 0 when every case ends as it should. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import shutil
import struct
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
# The release runs its scripts with -I, which keeps this folder off the path; the shared module
# sits beside this one.
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import publish_common as common  # noqa: E402

API = "https://crates.io"
ORDER = (
    "wasiverse-catalog",
    "wasiverse-store",
    "wasiverse-wasi-p1",
    "wasiverse-core",
    "wasiverse",
)


class SetError(Exception):
    """The workspace and the release do not agree on the crates published."""


def cargo_metadata() -> dict[str, Any]:
    done = subprocess.run(
        ["cargo", "metadata", "--format-version", "1", "--no-deps", "--offline", "--locked"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    doc = json.loads(done.stdout)
    assert isinstance(doc, dict)
    return doc


def crate_set(metadata: dict[str, Any]) -> list[tuple[str, str]]:
    """(crate, version) of every crate the release publishes, in ORDER."""
    packages = {str(p["name"]): p for p in metadata["packages"]}
    published = {n for n, p in packages.items() if p.get("publish") is None or p["publish"]}
    problems = []
    for name in sorted(published - set(ORDER)):
        problems.append(f"the workspace publishes {name}, which the release does not")
    for name in ORDER:
        if name not in published:
            problems.append(f"the release publishes {name}, which the workspace does not")
    for at, name in enumerate(ORDER):
        if name not in packages:
            continue
        for dep in packages[name].get("dependencies") or []:
            if dep.get("path") and dep.get("kind") != "dev" and dep["name"] not in ORDER[:at]:
                problems.append(f"{name} needs {dep['name']}, which is not published before it")
            if dep["name"] in packages and dep["name"] in ORDER and dep.get("kind") != "dev":
                exact = f"={packages[dep['name']]['version']}"
                if dep.get("req") != exact:
                    problems.append(
                        f"{name} needs {dep['name']} at {dep.get('req')}, not exactly {exact}"
                    )
    if problems:
        raise SetError("; ".join(problems))
    return [(name, str(packages[name]["version"])) for name in ORDER]


def tarball_name(crate: str, version: str) -> str:
    return f"{crate}-{version}.crate"


class Release:
    """The release's `.crate` files, by exact name, checked against SHA256SUMS."""

    def __init__(self, folder: Path, sums: str, metadata: dict[str, Any]) -> None:
        self.crates = {tarball_name(c, v): (c, v) for c, v in crate_set(metadata)}
        self.data = common.attested_files(folder, sums, self.crates)

    def order(self) -> list[str]:
        return list(self.crates)

    def checksum(self, file: str) -> str:
        return common.sha256(self.data[file])


def source_copy(repo: Path, into: Path) -> Path:
    """The repository's tracked files, as they are in its folder now, with no repository around
    them. cargo writes the commit it finds into every crate it packs, and a release is tagged at
    another commit than the one its build ran at, though the source is the same."""
    listed = subprocess.run(["git", "ls-files", "-z"], cwd=repo, capture_output=True, check=True)
    for name in listed.stdout.decode("utf-8").split("\0"):
        path = repo / name
        if name and path.is_file():
            (into / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, into / name)
    return into


def pack(source: Path, crates: Iterable[str] = ORDER) -> Path:
    """Pack each crate in a copy of the source, and give the folder that holds them."""
    done = subprocess.run(
        ["cargo", "package", "--locked", "--no-verify", "--target-dir", "target"]
        + [arg for crate in crates for arg in ("-p", crate)],
        cwd=source,
    )
    if done.returncode != 0:
        raise common.Wrong(f"cargo package exited {done.returncode}")
    return source / "target" / "package"


def _held(release: Release, api: str, fetch: common.Fetch) -> Callable[[str], str | None]:
    def held(file: str) -> str | None:
        crate, version = release.crates[file]
        url = f"{api}/api/v1/crates/{crate}/{version}"
        doc = common.get_json_or_none(fetch, url, f"crates.io, asked for {crate} {version},")
        if doc is None:
            return None
        return str((doc.get("version") or {}).get("checksum", ""))

    return held


def cargo_publish(release: Release, source: Path) -> Callable[[str], None]:
    """The real upload, from a copy of the source. cargo packs the crate again and uploads that,
    so what it packs is compared with the attested file first, and published only when they are
    the same bytes."""
    folder = pack(source)
    for file in release.order():
        packed = folder / file
        if not packed.is_file():
            raise common.Wrong(f"cargo package wrote no {packed}")
        got = common.sha256(packed.read_bytes())
        if got != release.checksum(file):
            raise common.Wrong(
                f"{file} packs to {got} here, not the attested {release.checksum(file)}"
            )

    def upload(file: str) -> None:
        crate, _ = release.crates[file]
        command = ["cargo", "publish", "-p", crate, "--locked", "--no-verify"]
        done = subprocess.run(command, cwd=source)
        if done.returncode != 0:
            raise common.Wrong(f"cargo publish -p {crate} exited {done.returncode}")

    return upload


def publish(
    folder: Path,
    sums: str,
    metadata: dict[str, Any],
    *,
    api: str = API,
    upload: Callable[[str], None] | None = None,
    fetch: common.Fetch = common.fetch_url,
    out: common.Out = print,
) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        try:
            release = Release(folder, sums, metadata)
            send = upload or cargo_publish(release, source_copy(REPO, Path(tmp) / "source"))
        except (SetError, common.Wrong) as error:
            out(f"FAIL: {error}")
            return 1
        return common.publish_each(
            release.order(),
            _held(release, api, fetch),
            release.checksum,
            send,
            registry=api,
            out=out,
        )


def pack_into(folder: Path, metadata: dict[str, Any]) -> int:
    """The build's crates, and their sums, in a new folder."""
    files = [tarball_name(crate, version) for crate, version in crate_set(metadata)]
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        packed = pack(source_copy(REPO, Path(tmp) / "source"))
        for file in files:
            shutil.copyfile(packed / file, folder / file)
    sums = [f"{common.sha256((folder / file).read_bytes())}  {file}\n" for file in files]
    (folder / "CRATE_SHA256SUMS").write_text("".join(sums), encoding="utf-8")
    return 0


def judge(release: Release, api: str, fetch: common.Fetch) -> Callable[[str], str]:
    def one(file: str) -> str:
        crate, version = release.crates[file]
        url = f"{api}/api/v1/crates/{crate}/{version}"
        doc = common.get_json(fetch, url, f"crates.io, asked for {crate} {version},")
        checksum = str((doc.get("version") or {}).get("checksum", ""))
        if checksum != release.checksum(file):
            raise common.Wrong(
                f"crates.io gives {crate} {version} the checksum {checksum or 'none'}; the "
                f"attested file's is {release.checksum(file)}"
            )
        return f"ok: {crate} {version} on crates.io has the attested file's checksum"

    return one


def readback(
    folder: Path,
    sums: str,
    metadata: dict[str, Any],
    *,
    api: str = API,
    fetch: common.Fetch = common.fetch_url,
    out: common.Out = print,
    wait: float = common.WAIT,
    sleep: common.Sleep | None = None,
) -> int:
    try:
        release = Release(folder, sums, metadata)
    except (SetError, common.Wrong) as error:
        out(f"FAIL: {error}")
        return 1
    kwargs: dict[str, Any] = {"wait": wait, "out": out}
    if sleep is not None:
        kwargs["sleep"] = sleep
    return common.read_back(release.order(), judge(release, api, fetch), **kwargs)


# The rehearsal.


def _put_like_cargo(api: str, release: Release) -> Callable[[str], None]:
    """An upload in the shape `cargo publish` sends: the metadata as JSON and the tarball, each
    after its length as a 32-bit little-endian number."""
    from urllib.request import Request, urlopen

    def upload(file: str) -> None:
        crate, version = release.crates[file]
        meta = json.dumps({"name": crate, "vers": version, "deps": []}).encode()
        data = release.data[file]
        body = struct.pack("<I", len(meta)) + meta + struct.pack("<I", len(data)) + data
        request = Request(f"{api}/api/v1/crates/new", data=body, method="PUT")
        with urlopen(request, timeout=common.TIMEOUT) as response:
            if response.status != 200:
                raise common.Wrong(f"crates.io answered {response.status}")

    return upload


def rehearse(metadata: dict[str, Any], out: common.Out = print) -> int:
    reg = common.sibling("loopback_registries")
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        lines = []
        for crate, version in crate_set(metadata):
            data = f"a made-up tarball of {crate} {version}\n".encode()
            (folder / tarball_name(crate, version)).write_bytes(data)
            lines.append(f"{common.sha256(data)}  {tarball_name(crate, version)}\n")
        sums = "".join(lines)
        release = Release(folder, sums, metadata)
        first = release.order()[0]
        crate = release.crates[first][0]

        def case(label: str, want: int, needle: str, held: str = "", fault: str = "") -> None:
            nonlocal ok
            workflow = reg.Workflow("", "")
            with reg.Loopback("crates", workflow) as server:
                if held:
                    data = release.data[first] if held == "same" else b"another build"
                    server.held[release.crates[first]] = reg.Held(data)
                if fault:
                    server.faults[crate] = fault
                got_lines: list[str] = []
                got = publish(
                    folder,
                    sums,
                    metadata,
                    api=server.url,
                    upload=_put_like_cargo(server.url, release),
                    out=got_lines.append,
                )
                if got == 0:
                    got = readback(
                        folder,
                        sums,
                        metadata,
                        api=server.url,
                        out=got_lines.append,
                        wait=0,
                        sleep=lambda _: None,
                    )
                if want == 0 and not held and server.uploads != list(ORDER):
                    got_lines.append(f"uploaded in the order {server.uploads}")
                    got = 1
                ok = common.expect(label, got, want, got_lines, needle, out) and ok

        case("every crate published in order and read back", 0, f"ok: {crate} ")
        case("a version held with the attested bytes is skipped", 0, f"skip: {first}", "same")
        case("a version held with other bytes stops the run", 1, f"FAIL: {first} is on", "other")
        case("crates.io giving a wrong checksum", 1, f"gives {crate} ", "", "digest")
        missing = f"crates.io, asked for {crate} "
        case("a crate missing from crates.io", 1, missing, "", "missing")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for verb in ("names", "pack", "publish", "readback", "rehearse"):
        p = sub.add_parser(verb)
        p.add_argument("--metadata", type=Path, help="`cargo metadata` output; else run offline")
        if verb in ("pack", "publish", "readback"):
            p.add_argument("--dir", type=Path, required=True)
        if verb in ("publish", "readback"):
            p.add_argument("--sums", type=Path, required=True)
            p.add_argument("--api", default=API)
    ns = parser.parse_args(argv)
    if ns.metadata:
        metadata = json.loads(ns.metadata.read_text(encoding="utf-8"))
    else:
        metadata = cargo_metadata()
    try:
        if ns.command == "names":
            for crate, version in crate_set(metadata):
                print(tarball_name(crate, version))
            return 0
        if ns.command == "pack":
            return pack_into(ns.dir, metadata)
        if ns.command == "rehearse":
            return rehearse(metadata)
    except (SetError, common.Wrong) as error:
        print(f"FAIL: {error}", file=sys.stderr)
        return 1
    sums = ns.sums.read_text(encoding="utf-8")
    api = ns.api.rstrip("/")
    if ns.command == "publish":
        return publish(ns.dir, sums, metadata, api=api)
    return readback(ns.dir, sums, metadata, api=api)


if __name__ == "__main__":
    sys.exit(main())
