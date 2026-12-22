"""Stand-ins for npm's registry, crates.io, and PyPI on a loopback address, and uploads in the
shape each real upload tool sends.

Each server answers the few requests the release's publish and read-back scripts make, in the shape
the real registry answers them, and keeps what it was sent in memory:

    npm        GET /<name>, PUT /<name>, GET /-/npm/v1/attestations/<name>@<version>
    crates.io  GET /api/v1/crates/<crate>/<version>, PUT /api/v1/crates/new
    PyPI       GET /pypi/<project>/<version>/json, POST /legacy/,
               GET /integrity/<project>/<version>/<file>/provenance

A test can make one package wrong: `faults[name]` set to "digest" serves another digest for it,
"provenance" serves it without its provenance, and "missing" answers 404 for it whatever was
uploaded. "repository", "ref", "workflow", and "environment" serve its provenance as made by
another repository, at another ref, by another workflow file, or (PyPI) in another environment.
"shape" serves npm's package document with its versions as a list, not the documented object.
`listing = (kind, n)` makes PyPI's listing of a version wrong from its n-th request on, counted
from 1: "shape" lists strings, not file objects; "redirect" moves it to another host; "big"
answers a body of 64 KiB, past a lowered cap.
`held` puts a version on the registry before the run, as an earlier run would have. Every upload
is recorded in order in `uploads`. The server binds 127.0.0.1.
"""

from __future__ import annotations

import base64
import hashlib
import json
import struct
import threading
import uuid
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import HTTP as HTTP_POLICY
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote
from urllib.request import Request, urlopen

SLSA = "https://slsa.dev/provenance/v1"
FILES_HOST = "https://files.pythonhosted.org/packages/"


def sha512_integrity(data: bytes) -> str:
    return "sha512-" + base64.b64encode(hashlib.sha512(data).digest()).decode("ascii")


@dataclass
class Held:
    """One version of one package as the registry holds it."""

    data: bytes
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Workflow:
    """Who the registry says built a package: the provenance it serves names these."""

    repository: str
    ref: str
    path: str = ".github/workflows/release.yml"
    file: str = "release.yml"
    environment: str = "pypi"


OTHER = {
    "repository": "someone-else/wasiverse",
    "ref": "refs/tags/wasiverse-v9.9.9",
    "workflow": "other.yml",
    "environment": "other",
}


class Loopback:
    """A registry of one kind on 127.0.0.1, run in a thread while used as a context manager."""

    def __init__(self, kind: str, workflow: Workflow) -> None:
        if kind not in ("npm", "crates", "pypi"):
            raise ValueError(f"no stand-in for {kind}")
        self.kind = kind
        self.workflow = workflow
        self.held: dict[tuple[str, str], Held] = {}
        self.faults: dict[str, str] = {}
        self.listing: tuple[str, int] | None = None
        self.listings = 0
        self.uploads: list[str] = []
        self.lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - the name http.server calls
                outer._answer(self, "GET", b"")

            def do_PUT(self) -> None:  # noqa: N802
                outer._answer(self, "PUT", self._body())

            def do_POST(self) -> None:  # noqa: N802
                outer._answer(self, "POST", self._body())

            def _body(self) -> bytes:
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self) -> Loopback:
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    # The three registries' answers.

    def _answer(self, h: BaseHTTPRequestHandler, method: str, body: bytes) -> None:
        with self.lock:
            try:
                status, out = getattr(self, f"_{self.kind}")(method, h.path, body, h.headers)
            except (ValueError, KeyError, struct.error) as e:
                status, out = 400, {"error": str(e)}
        moved = 300 <= status < 400
        data = json.dumps(out).encode() if out is not None and not moved else b""
        h.send_response(status)
        if moved:
            h.send_header("Location", str(out))
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    def _versions(self, name: str) -> dict[str, Held]:
        if self.faults.get(name) == "missing":
            return {}
        return {v: held for (n, v), held in self.held.items() if n == name}

    def _npm(self, method: str, path: str, body: bytes, headers: Any) -> tuple[int, Any]:
        prefix = "/-/npm/v1/attestations/"
        if method == "GET" and path.startswith(prefix):
            name, _, version = unquote(path[len(prefix) :]).rpartition("@")
            held = self._versions(name).get(version)
            if held is None or self.faults.get(name) == "provenance":
                return 404, {"error": "not found"}
            fault = self.faults.get(name, "")
            repository = OTHER["repository"] if fault == "repository" else self.workflow.repository
            ref = OTHER["ref"] if fault == "ref" else self.workflow.ref
            where = self.workflow.path
            if fault == "workflow":
                where = f".github/workflows/{OTHER['workflow']}"
            statement = {
                "subject": [
                    {
                        "name": f"pkg:npm/{name}@{version}",
                        "digest": {"sha512": hashlib.sha512(held.data).hexdigest()},
                    }
                ],
                "predicate": {
                    "buildDefinition": {
                        "externalParameters": {
                            "workflow": {
                                "repository": f"https://github.com/{repository}",
                                "ref": ref,
                                "path": where,
                            }
                        }
                    }
                },
            }
            payload = base64.b64encode(json.dumps(statement).encode()).decode()
            entry = {"predicateType": SLSA, "bundle": {"dsseEnvelope": {"payload": payload}}}
            return 200, {"attestations": [entry]}
        name = unquote(path.lstrip("/"))
        if method == "GET":
            versions = self._versions(name)
            if not versions:
                return 404, {"error": "not found"}
            if self.faults.get(name) == "shape":
                return 200, {"name": name, "versions": list(versions)}
            doc: dict[str, Any] = {"name": name, "versions": {}}
            for version, held in versions.items():
                data = b"another build" if self.faults.get(name) == "digest" else held.data
                dist: dict[str, Any] = {
                    "integrity": sha512_integrity(data),
                    "tarball": f"{self.url}/{quote(name, safe='@')}/-/{version}.tgz",
                }
                if self.faults.get(name) != "provenance":
                    where = quote(f"{name}@{version}", safe="@")
                    dist["attestations"] = {
                        "url": f"{self.url}/-/npm/v1/attestations/{where}",
                        "provenance": {"predicateType": SLSA},
                    }
                doc["versions"][version] = {"name": name, "version": version, "dist": dist}
            return 200, doc
        if method == "PUT":
            sent = json.loads(body)
            ((version, meta),) = sent["versions"].items()
            ((_, attachment),) = sent["_attachments"].items()
            data = base64.b64decode(attachment["data"])
            if meta["dist"]["integrity"] != sha512_integrity(data):
                return 400, {"error": "the integrity does not match the tarball"}
            if (name, version) in self.held:
                return 403, {"error": f"cannot publish over {name}@{version}"}
            self.held[(name, version)] = Held(data)
            self.uploads.append(name)
            return 200, {"ok": True}
        return 405, None

    def _crates(self, method: str, path: str, body: bytes, headers: Any) -> tuple[int, Any]:
        if method == "PUT" and path == "/api/v1/crates/new":
            (size,) = struct.unpack_from("<I", body, 0)
            meta = json.loads(body[4 : 4 + size])
            (crate_size,) = struct.unpack_from("<I", body, 4 + size)
            data = body[8 + size : 8 + size + crate_size]
            key = (meta["name"], meta["vers"])
            if key in self.held:
                return 400, {"errors": [{"detail": f"crate version `{meta['vers']}` exists"}]}
            self.held[key] = Held(data)
            self.uploads.append(meta["name"])
            return 200, {"warnings": {}}
        parts = path.strip("/").split("/")
        if method == "GET" and len(parts) == 5 and parts[:3] == ["api", "v1", "crates"]:
            crate, version = parts[3], parts[4]
            held = self._versions(crate).get(version)
            if held is None:
                return 404, {"errors": [{"detail": "Not Found"}]}
            data = b"another build" if self.faults.get(crate) == "digest" else held.data
            checksum = hashlib.sha256(data).hexdigest()
            return 200, {"version": {"crate": crate, "num": version, "checksum": checksum}}
        return 404, {"errors": [{"detail": "Not Found"}]}

    def _pypi(self, method: str, path: str, body: bytes, headers: Any) -> tuple[int, Any]:
        if method == "POST" and path == "/legacy/":
            raw = b"Content-Type: " + headers["Content-Type"].encode() + b"\r\n\r\n" + body
            parsed = BytesParser(policy=HTTP_POLICY).parsebytes(raw)
            fields: dict[str, Any] = {}
            for part in parsed.iter_parts():
                name = part.get_param("name", header="content-disposition")
                fields[str(name)] = (part.get_filename(), part.get_payload(decode=True))
            filename, data = fields["content"]
            version = fields["version"][1].decode()
            if (filename, version) in self.held:
                return 400, {"message": "File already exists"}
            has_attestations = "attestations" in fields
            self.held[(filename, version)] = Held(data, {"attested": has_attestations})
            self.uploads.append(filename)
            return 200, None
        parts = path.strip("/").split("/")
        if method == "GET" and len(parts) == 4 and parts[0] == "pypi" and parts[3] == "json":
            version = parts[2]
            self.listings += 1
            if self.listing and self.listings >= self.listing[1]:
                kind = self.listing[0]
                if kind == "redirect":
                    return 302, f"http://localhost:{self.httpd.server_address[1]}{path}"
                if kind == "big":
                    return 200, {"urls": [], "padding": "x" * 65536}
                return 200, {"urls": ["not a file object"]}
            urls = []
            for (filename, v), held in sorted(self.held.items()):
                if v != version or self.faults.get(filename) == "missing":
                    continue
                data = b"another build" if self.faults.get(filename) == "digest" else held.data
                digest = hashlib.sha256(data).hexdigest()
                address = f"{FILES_HOST}{digest[:2]}/{digest[2:4]}/{digest[4:]}/{filename}"
                urls.append({"filename": filename, "digests": {"sha256": digest}, "url": address})
            if not urls:
                return 404, {"message": "Not Found"}
            return 200, {"urls": urls}
        if method == "GET" and len(parts) == 5 and parts[0] == "integrity":
            filename, version = parts[3], parts[2]
            found = self.held.get((filename, version))
            if (
                found is None
                or not found.extra.get("attested")
                or self.faults.get(filename) in ("provenance", "missing")
            ):
                return 404, {"message": "Not Found"}
            fault = self.faults.get(filename, "")
            publisher = {
                "kind": "GitHub",
                "repository": self.workflow.repository,
                "workflow": self.workflow.file,
                "environment": self.workflow.environment,
            }
            if fault in ("repository", "workflow", "environment"):
                publisher[fault] = OTHER[fault]
            return 200, {"attestation_bundles": [{"publisher": publisher, "attestations": [{}]}]}
        return 404, {"message": "Not Found"}


# The uploads.


def _send(url: str, data: bytes, method: str, headers: dict[str, str] | None = None) -> None:
    with urlopen(Request(url, data=data, method=method, headers=headers or {}), timeout=30):
        pass


def put_like_cargo(api: str, name: str, version: str, data: bytes) -> None:
    """`cargo publish`: the metadata as JSON and the tarball, each after its length as a 32-bit
    little-endian number."""
    meta = json.dumps({"name": name, "vers": version, "deps": []}).encode()
    body = struct.pack("<I", len(meta)) + meta + struct.pack("<I", len(data)) + data
    _send(f"{api}/api/v1/crates/new", body, "PUT")


def put_like_npm(registry: str, path: Path, name: str, version: str) -> None:
    """`npm publish`: the package document with the tarball as a base64 attachment."""
    data = path.read_bytes()
    dist = {"integrity": sha512_integrity(data)}
    attachment = {"data": base64.b64encode(data).decode(), "length": len(data)}
    doc = {
        "name": name,
        "versions": {version: {"name": name, "version": version, "dist": dist}},
        "_attachments": {path.name: attachment},
    }
    _send(f"{registry}/{quote(name, safe='@')}", json.dumps(doc).encode(), "PUT")


def post_like_uv(index: str, path: Path, version: str) -> None:
    """PyPI's upload API: a multipart form with the wheel, its digest, and its attestation."""
    data = path.read_bytes()
    attestation = (path.parent / (path.name + ".publish.attestation")).read_bytes()
    boundary = uuid.uuid4().hex
    fields = [
        ("name", None, b"wasiverse"),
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
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    _send(f"{index}/legacy/", body, "POST", headers)
