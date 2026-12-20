"""What PyPI serves for a wasiverse release's wheels, read back after the upload.

    python3 -I release/pypi_readback.py wasiverse publish --dir <assets> --sums <SHA256SUMS>
        --version <version>
    python3 -I release/pypi_readback.py wasiverse readback --sums <SHA256SUMS>
        --repository <owner>/<repo> --version <version> --url-out <file>
    python3 -I release/pypi_readback.py wasiverse rehearse

PyPI's APIs can lag an upload by a few seconds, so an answer that says something is not there
yet (a 404, or no file listed) is asked again, WAIT seconds apart, by the read-back the release's
publish scripts share (`publish_common.py`). Anything else fails at once: an answer that is there
and wrong (another digest, another file, another publisher), and a host that is down or will not
answer. Every request times out after TIMEOUT seconds. Standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
import time
from collections.abc import Callable
from typing import Any
from urllib.request import Request, urlopen

ENVIRONMENT = "pypi"
WAIT = 30
TIMEOUT = 30
FILES_HOST = "https://files.pythonhosted.org/packages/"

Fetch = Callable[[str], tuple[int, bytes]]


class Wrong(Exception):
    """PyPI holds something other than the release's; never asked again."""


def _same(a: object, b: str) -> bool:
    return isinstance(a, str) and a.casefold() == b.casefold()


def _address(entry: dict, wheel: str) -> str:
    """The wheel's address on PyPI's file host, as the JSON API gives it, or Wrong. Only PyPI's
    own shape is taken: two, two and sixty hex digits of the file's hash, then its name."""
    url = entry.get("url")
    shape = rf"{re.escape(FILES_HOST)}[0-9a-f]{{2}}/[0-9a-f]{{2}}/[0-9a-f]{{60}}/{re.escape(wheel)}"
    if not isinstance(url, str) or not re.fullmatch(shape, url):
        raise Wrong(f"PyPI gives {wheel} the address {url!r}, not one on files.pythonhosted.org")
    return url


def _writer(path: str) -> Callable[[str], object]:
    def keep(address: str) -> None:
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(address + "\n")

    return keep


# The wasiverse release.
#
#     python3 -I release/pypi_readback.py wasiverse publish --dir <assets> --sums <SHA256SUMS>
#         --version <version>
#     python3 -I release/pypi_readback.py wasiverse readback --sums <SHA256SUMS>
#         --repository <owner>/<repo> --version <version> --url-out <file>
#     python3 -I release/pypi_readback.py wasiverse rehearse
#
# The wasiverse project publishes one wheel per platform its release builds, each with its PEP
# 740 attestation (`<wheel>.publish.attestation`) beside it. `publish` asks PyPI which files the
# version already holds: a wheel held with the attested SHA-256 is skipped, one held with another
# stops the run naming both, a file PyPI lists that the release did not build stops it too, and
# every other wheel is uploaded with its attestation by `uv publish` through trusted publishing.
# `readback` requires PyPI to list exactly the release's wheels for the version, each with its
# SHA-256 at an address on files.pythonhosted.org, and each with provenance from this
# repository's release.yml in the pypi environment; it writes the addresses, one per
# line, for the signature check that follows. `rehearse` runs both against a stand-in for PyPI on
# a loopback address, and the cases that must fail (a wrong digest, a wheel with no provenance, a
# wheel missing, a wheel held with other bytes) or be skipped (one held with the same bytes).

WASIVERSE_PROJECT = "wasiverse"
WASIVERSE_WORKFLOW = "release.yml"
WASIVERSE_REHEARSAL_REPOSITORY = "ClayGendron/wasiverse"
PYPI = "https://pypi.org"
ATTESTATION = ".publish.attestation"


def _common() -> Any:
    """The module the wasiverse release's publish scripts share, beside this one."""
    import importlib.util
    from pathlib import Path

    here = Path(__file__).resolve().parent
    if "publish_common" in sys.modules:
        return sys.modules["publish_common"]
    spec = importlib.util.spec_from_file_location("publish_common", here / "publish_common.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["publish_common"] = module
    spec.loader.exec_module(module)
    return module


def wasiverse_wheels(sums: str) -> dict[str, str]:
    """Every wheel SHA256SUMS names, with its SHA-256."""
    wheels = {}
    for line in sums.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].endswith(".whl"):
            wheels[parts[1].lstrip("*")] = parts[0].lower()
    if not wheels:
        raise _common().Wrong("SHA256SUMS names no wheel")
    return wheels


def _listed(fetch: Fetch, index: str, version: str) -> dict[str, dict[str, Any]] | None:
    """The files PyPI lists for the version, by name; None where it lists none."""
    url = f"{index}/pypi/{WASIVERSE_PROJECT}/{version}/json"
    doc = _common().get_json_or_none(fetch, url, f"PyPI, asked for {WASIVERSE_PROJECT} {version},")
    if doc is None:
        return None
    return {str(f.get("filename")): f for f in doc.get("urls", [])}


def uv_publish(index: str) -> Callable[[Any], None]:
    """The real upload: uv sends the wheel and its attestation through trusted publishing."""
    import subprocess

    def upload(path: Any) -> None:
        command = ["uv", "publish", "--no-config", "--trusted-publishing", "always"]
        if index != PYPI:
            command += ["--publish-url", f"{index}/legacy/"]
        done = subprocess.run([*command, str(path), str(path) + ATTESTATION])
        if done.returncode != 0:
            raise _common().Wrong(f"uv publish exited {done.returncode}")

    return upload


def wasiverse_publish(
    folder: Any,
    sums: str,
    version: str,
    *,
    index: str = PYPI,
    upload: Callable[[Any], None] | None = None,
    fetch: Fetch | None = None,
    out: Callable[[str], object] = print,
) -> int:
    common = _common()
    fetch = fetch or common.fetch_url
    try:
        wheels = wasiverse_wheels(sums)
        common.attested_files(folder, sums, wheels)
        for wheel in wheels:
            if not (folder / (wheel + ATTESTATION)).is_file():
                raise common.Wrong(f"{wheel} has no {wheel + ATTESTATION} beside it")
        listed = _listed(fetch, index, version) or {}
    except common.Wrong as error:
        out(f"FAIL: {error}")
        return 1
    except common.SHAPE_ERRORS as error:
        out(f"FAIL: PyPI's list of {version}: {common._shape(error)}; nothing was published")
        return 1
    others = sorted(set(listed) - set(wheels))
    if others:
        out(f"FAIL: PyPI lists {', '.join(others)} for {version}, which this release did not build")
        return 1

    def held(wheel: str) -> str | None:
        entry = listed.get(wheel)
        return None if entry is None else str(entry.get("digests", {}).get("sha256", "")).lower()

    send = upload or uv_publish(index)
    return int(
        common.publish_each(
            list(wheels),
            held,
            lambda wheel: wheels[wheel],
            lambda wheel: send(folder / wheel),
            registry=index,
            out=out,
        )
    )


def wasiverse_judge(
    fetch: Fetch, index: str, version: str, wheels: dict[str, str], repository: str
) -> Callable[[str], str]:
    common = _common()

    def one(wheel: str) -> str:
        listed = _listed(fetch, index, version)
        if listed is None:
            raise common.Missing(f"PyPI lists no file for {WASIVERSE_PROJECT} {version}")
        others = sorted(set(listed) - set(wheels))
        if others:
            raise common.Wrong(f"PyPI lists {', '.join(others)}, which this release did not build")
        if wheel not in listed:
            raise common.Missing(f"PyPI does not list {wheel}")
        served = str(listed[wheel].get("digests", {}).get("sha256", "")).lower()
        if served != wheels[wheel]:
            raise common.Wrong(
                f"PyPI serves {wheel} with SHA-256 {served}, not the release's {wheels[wheel]}"
            )
        try:
            _address(listed[wheel], wheel)
        except Wrong as error:
            raise common.Wrong(str(error)) from error
        url = f"{index}/integrity/{WASIVERSE_PROJECT}/{version}/{wheel}/provenance"
        provenance = common.get_json(fetch, url, f"PyPI's provenance for {wheel}")
        for bundle in provenance.get("attestation_bundles") or []:
            publisher = bundle.get("publisher") or {}
            if (
                _same(publisher.get("kind"), "GitHub")
                and _same(publisher.get("repository"), repository)
                and _same(publisher.get("workflow"), WASIVERSE_WORKFLOW)
                and _same(publisher.get("environment"), ENVIRONMENT)
                and bundle.get("attestations")
            ):
                return f"ok: {wheel} on PyPI has the release's SHA-256 and provenance"
        raise common.Wrong(
            f"{wheel}'s provenance does not name {repository} {WASIVERSE_WORKFLOW} in "
            f"{ENVIRONMENT} with an attestation"
        )

    return one


def wasiverse_readback(
    sums: str,
    repository: str,
    version: str,
    *,
    index: str = PYPI,
    fetch: Fetch | None = None,
    out: Callable[[str], object] = print,
    keep: Callable[[str], object] = lambda _: None,
    wait: float = WAIT,
    sleep: Callable[[float], object] = time.sleep,
) -> int:
    common = _common()
    fetch = fetch or common.fetch_url
    try:
        wheels = wasiverse_wheels(sums)
    except common.Wrong as error:
        out(f"FAIL: {error}")
        return 1
    judge = wasiverse_judge(fetch, index, version, wheels, repository)
    code = int(common.read_back(list(wheels), judge, wait=wait, sleep=sleep, out=out))
    if code != 0:
        return code
    # Each wheel was confirmed above; its address is read from one more listing, which can still
    # fail, and then names why rather than ending in a traceback.
    try:
        listed = _listed(fetch, index, version) or {}
        keep("\n".join(str(listed[w].get("url")) for w in wheels))
    except common.Wrong as error:
        out(f"FAIL: the confirmed wheels' addresses could not be read: {error}")
        return 1
    except common.SHAPE_ERRORS as error:
        out(f"FAIL: the confirmed wheels' addresses could not be read: {common._shape(error)}")
        return 1
    return 0


def _post_like_uv(index: str, version: str) -> Callable[[Any], None]:
    """An upload in the shape of PyPI's upload API: a multipart form with the wheel, its digest
    and its attestation."""
    import hashlib
    import uuid

    def upload(path: Any) -> None:
        data = path.read_bytes()
        attestation = (path.parent / (path.name + ATTESTATION)).read_bytes()
        boundary = uuid.uuid4().hex
        fields = [
            ("name", None, WASIVERSE_PROJECT.encode()),
            ("version", None, version.encode()),
            ("filetype", None, b"bdist_wheel"),
            ("sha256_digest", None, hashlib.sha256(data).hexdigest().encode()),
            ("attestations", None, b"[" + attestation + b"]"),
            ("content", path.name, data),
        ]
        body = b""
        for name, filename, value in fields:
            disposition = f'form-data; name="{name}"'
            if filename:
                disposition += f'; filename="{filename}"'
            body += f"--{boundary}\r\nContent-Disposition: {disposition}\r\n\r\n".encode()
            body += value + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        request = Request(
            f"{index}/legacy/",
            data=body,
            method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urlopen(request, timeout=TIMEOUT) as response:
            if response.status != 200:
                raise _common().Wrong(f"PyPI answered {response.status}")

    return upload


def wasiverse_rehearse(out: Callable[[str], object] = print) -> int:
    import tempfile
    from pathlib import Path

    common = _common()
    reg = common.sibling("loopback_registries")
    version = "0.0.0"
    names = [
        f"wasiverse-{version}-cp311-abi3-manylinux_2_28_x86_64.whl",
        f"wasiverse-{version}-cp311-abi3-macosx_11_0_arm64.whl",
        f"wasiverse-{version}-cp311-abi3-win_amd64.whl",
    ]
    ok = True
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        lines = []
        for name in names:
            data = f"a made-up wheel, {name}\n".encode()
            (folder / name).write_bytes(data)
            (folder / (name + ATTESTATION)).write_bytes(b'{"version": 1}')
            lines.append(f"{common.sha256(data)}  {name}\n")
        sums = "".join(lines)
        first = names[0]

        def case(label: str, want: int, needle: str, held: str = "", fault: str = "") -> None:
            nonlocal ok
            workflow = reg.Workflow(WASIVERSE_REHEARSAL_REPOSITORY, "")
            with reg.Loopback("pypi", workflow) as server:
                if held:
                    data = (folder / first).read_bytes() if held == "same" else b"another build"
                    server.held[(first, version)] = reg.Held(data, {"attested": True})
                if fault:
                    server.faults[first] = fault
                got_lines: list[str] = []
                got = wasiverse_publish(
                    folder,
                    sums,
                    version,
                    index=server.url,
                    upload=_post_like_uv(server.url, version),
                    out=got_lines.append,
                )
                if got == 0:
                    got = wasiverse_readback(
                        sums,
                        WASIVERSE_REHEARSAL_REPOSITORY,
                        version,
                        index=server.url,
                        out=got_lines.append,
                        wait=0,
                        sleep=lambda _: None,
                    )
                ok = common.expect(label, got, want, got_lines, needle, out) and ok

        case("every wheel published and read back", 0, f"ok: {first} on PyPI")
        case("a wheel held with the attested bytes is skipped", 0, f"skip: {first}", "same")
        case("a wheel held with other bytes stops the run", 1, f"FAIL: {first} is on", "other")
        case("PyPI serving another digest", 1, f"PyPI serves {first} with SHA-256", "", "digest")
        case("a wheel with no provenance", 1, f"PyPI's provenance for {first}", "", "provenance")
        case("a wheel missing from PyPI", 1, f"PyPI does not list {first}", "", "missing")
        # A provenance is ours only when this repository's workflow published it in its
        # environment.
        made = f"{first}'s provenance does not name"
        for fault in ("repository", "workflow", "environment"):
            case(f"a provenance from another {fault}", 1, made, "", fault)
    return 0 if ok else 1


def wasiverse_main(argv: list[str]) -> int:
    from pathlib import Path

    parser = argparse.ArgumentParser(prog="pypi_readback.py wasiverse")
    sub = parser.add_subparsers(dest="command", required=True)
    up = sub.add_parser("publish")
    up.add_argument("--dir", type=Path, required=True)
    up.add_argument("--sums", type=Path, required=True)
    up.add_argument("--version", required=True)
    up.add_argument("--index", default=PYPI)
    back = sub.add_parser("readback")
    back.add_argument("--sums", type=Path, required=True)
    back.add_argument("--repository", required=True)
    back.add_argument("--version", required=True)
    back.add_argument("--url-out", required=True)
    back.add_argument("--index", default=PYPI)
    sub.add_parser("rehearse")
    args = parser.parse_args(argv)
    if args.command == "rehearse":
        return wasiverse_rehearse()
    sums = args.sums.read_text(encoding="utf-8")
    index = args.index.rstrip("/")
    if args.command == "publish":
        return wasiverse_publish(args.dir, sums, args.version, index=index)
    return wasiverse_readback(
        sums, args.repository, args.version, index=index, keep=_writer(args.url_out)
    )


def main(argv: list[str]) -> int:
    if argv[:1] != ["wasiverse"]:
        print("usage: pypi_readback.py wasiverse {publish,readback,rehearse} ...", file=sys.stderr)
        return 2
    return wasiverse_main(argv[1:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
