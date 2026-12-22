"""The signing of the macOS and Windows commands, checked here with no certificate, no macOS and no
Windows: the entitlements file, the secrets check, the Windows signer against a stand-in signer for
each service, the notarization check against a made-up notary log, the signature judgement against
made-up `codesign` output, and the macOS signing script against stand-in Apple tools."""

from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import threading
import urllib.parse
import zipfile
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

from tests._fixtures import DOCS_DIR, REPO_ROOT, absent

SIGNING = REPO_ROOT / "release" / "signing"
TAG = "refs/tags/wasiverse-v0.1.0"
MACOS_SECRETS = (
    "APPLE_DEVELOPER_ID_P12",
    "APPLE_DEVELOPER_ID_P12_PASSWORD",
    "APPLE_TEAM_ID",
    "APPLE_NOTARY_KEY_P8",
    "APPLE_NOTARY_KEY_ID",
    "APPLE_NOTARY_ISSUER_ID",
)
WINDOWS_SECRETS = {
    "trusted-signing": (
        "AZURE_TENANT_ID",
        "AZURE_CLIENT_ID",
        "TRUSTED_SIGNING_ENDPOINT",
        "TRUSTED_SIGNING_ACCOUNT",
        "TRUSTED_SIGNING_PROFILE",
    ),
    "ca-cloud-hsm": (
        "WINDOWS_SIGNING_API_KEY",
        "WINDOWS_SIGNING_CREDENTIAL",
        "WINDOWS_SIGNING_CERTIFICATE_ID",
    ),
    "azure-key-vault": (
        "AZURE_TENANT_ID",
        "AZURE_CLIENT_ID",
        "AZURE_KEY_VAULT_URL",
        "AZURE_KEY_VAULT_CERTIFICATE",
    ),
}
SERVICE_VARIABLE = "WASIVERSE_WINDOWS_SIGNING_SERVICE"
TEAM_VARIABLE = "WASIVERSE_APPLE_TEAM_ID"
SIGNER_VARIABLE = "WASIVERSE_WINDOWS_SIGNER"
VARIABLES = (SERVICE_VARIABLE, TEAM_VARIABLE, SIGNER_VARIABLE)
# The services a tag can sign with today; a certificate authority's HSM waits for its choice.
SIGNING_SERVICES = ("azure-key-vault", "trusted-signing")
EVERY_SECRET = sorted(set(MACOS_SECRETS).union(*WINDOWS_SECRETS.values()))


def load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"signing_{name}", SIGNING / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def clean_env(**values: str) -> dict[str, str]:
    """The test's environment with no signing secret in it, then `values`."""
    env = {k: v for k, v in os.environ.items() if k not in EVERY_SECRET and k not in VARIABLES}
    env.update(values)
    return env


def run(script: str, *args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(SIGNING / script), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=REPO_ROOT,
    )


# The entitlements


def test_the_entitlements_hold_what_the_engine_needs_and_no_more() -> None:
    # The engine makes memory it wrote executable, for code it compiles, and maps a precompiled
    # program's file as code. That file has no signature of ours, and macOS 27 refuses it unless
    # library validation is off.
    doc = plistlib.loads((SIGNING / "wasiverse.entitlements").read_bytes())
    assert doc == {
        "com.apple.security.cs.allow-unsigned-executable-memory": True,
        "com.apple.security.cs.disable-library-validation": True,
    }


# The secrets check


def test_the_secrets_check_names_every_empty_macos_secret_on_a_tag(tmp_path: Path) -> None:
    values = {name: "x" for name in MACOS_SECRETS}
    values["APPLE_TEAM_ID"] = ""
    values["APPLE_NOTARY_KEY_P8"] = "  "
    done = run("check_secrets.py", "--ref", TAG, "--platform", "macos", env=clean_env(**values))
    assert done.returncode == 1, done.stdout + done.stderr
    assert "APPLE_TEAM_ID" in done.stderr
    assert "APPLE_NOTARY_KEY_P8" in done.stderr
    for name in MACOS_SECRETS:
        if name not in ("APPLE_TEAM_ID", "APPLE_NOTARY_KEY_P8"):
            assert name not in done.stderr, name
    full = run(
        "check_secrets.py",
        "--ref",
        TAG,
        "--platform",
        "macos",
        env=clean_env(**{name: "x" for name in MACOS_SECRETS}, **{TEAM_VARIABLE: "x"}),
    )
    assert full.returncode == 0, full.stdout + full.stderr


def test_the_team_the_release_names_must_be_set_and_be_the_secret_s() -> None:
    values = {name: f"value-of-{name}" for name in MACOS_SECRETS}
    done = run("check_secrets.py", "--ref", TAG, "--platform", "macos", env=clean_env(**values))
    assert done.returncode == 1
    assert TEAM_VARIABLE in done.stderr
    values[TEAM_VARIABLE] = "ZZZZZ99999"
    done = run("check_secrets.py", "--ref", TAG, "--platform", "macos", env=clean_env(**values))
    assert done.returncode == 1
    assert "differ" in done.stderr and TEAM_VARIABLE in done.stderr
    assert "ZZZZZ99999" not in done.stdout + done.stderr
    assert "value-of-" not in done.stdout + done.stderr
    values[TEAM_VARIABLE] = values["APPLE_TEAM_ID"]
    done = run("check_secrets.py", "--ref", TAG, "--platform", "macos", env=clean_env(**values))
    assert done.returncode == 0, done.stdout + done.stderr


def test_the_windows_signer_the_release_names_must_be_set() -> None:
    own = {name: "x" for name in WINDOWS_SECRETS["trusted-signing"]}
    env = clean_env(**own, **{SERVICE_VARIABLE: "trusted-signing"})
    done = run("check_secrets.py", "--ref", TAG, "--platform", "windows", env=env)
    assert done.returncode == 1
    assert SIGNER_VARIABLE in done.stderr


def test_the_secrets_check_on_a_runner_lane_tag_is_the_same() -> None:
    ref = "refs/tags/sec-runner-2026-12-17"
    done = run("check_secrets.py", "--ref", ref, "--platform", "macos", env=clean_env())
    assert done.returncode == 1
    for name in MACOS_SECRETS:
        assert name in done.stderr, name


@pytest.mark.parametrize("service", ["", "trusted_signing", "pfx"])
def test_an_empty_or_unknown_windows_service_is_named_on_a_tag(service: str) -> None:
    values = {name: "x" for names in WINDOWS_SECRETS.values() for name in names}
    env = clean_env(**values, **{SERVICE_VARIABLE: service})
    done = run("check_secrets.py", "--ref", TAG, "--platform", "windows", env=env)
    assert done.returncode == 1, done.stdout + done.stderr
    assert SERVICE_VARIABLE in done.stderr
    for known in WINDOWS_SECRETS:
        assert known in done.stderr, known


@pytest.mark.parametrize("service", SIGNING_SERVICES)
def test_each_windows_service_needs_its_own_secrets_alone(service: str) -> None:
    own = WINDOWS_SECRETS[service]
    env = clean_env(**{SERVICE_VARIABLE: service, SIGNER_VARIABLE: "x"})
    done = run("check_secrets.py", "--ref", TAG, "--platform", "windows", env=env)
    assert done.returncode == 1
    named = {name for name in EVERY_SECRET if name in done.stderr}
    assert named == set(own)
    values = {name: "x" for name in own}
    env = clean_env(**{SERVICE_VARIABLE: service, SIGNER_VARIABLE: "x"}, **values)
    done = run("check_secrets.py", "--ref", TAG, "--platform", "windows", env=env)
    assert done.returncode == 0, done.stdout + done.stderr


def test_a_certificate_authority_s_hsm_is_refused_in_one_line_on_a_tag() -> None:
    # Its tool, pin and command line wait for the authority to be chosen; its secret names stay,
    # so the choice is visible, but no tag signs with it.
    values = {name: "x" for names in WINDOWS_SECRETS.values() for name in names}
    env = clean_env(**values, **{SERVICE_VARIABLE: "ca-cloud-hsm", SIGNER_VARIABLE: "x"})
    done = run("check_secrets.py", "--ref", TAG, "--platform", "windows", env=env)
    assert done.returncode == 1
    lines = done.stderr.strip().splitlines()
    assert len(lines) == 1, done.stderr
    assert "ca-cloud-hsm" in lines[0] and "not chosen" in lines[0]


@pytest.mark.parametrize("ref", ["refs/heads/dev", "refs/heads/main", ""])
def test_a_dispatch_is_unsigned_and_says_so(ref: str, tmp_path: Path) -> None:
    summary = tmp_path / "summary.md"
    for platform in ("macos", "windows"):
        done = run(
            "check_secrets.py",
            "--ref",
            ref,
            "--platform",
            platform,
            "--summary",
            str(summary),
            env=clean_env(),
        )
        assert done.returncode == 0, done.stdout + done.stderr
        assert done.stdout.strip() == "unsigned: a dispatch run publishes nothing"
    done = run("check_secrets.py", "--ref", ref, "--summary", str(summary), env=clean_env())
    assert done.returncode == 0, done.stdout + done.stderr
    text = summary.read_text(encoding="utf-8")
    assert text.count("unsigned: a dispatch run publishes nothing") == 3


def test_a_tag_names_the_platform_whose_secrets_it_checks() -> None:
    done = run("check_secrets.py", "--ref", TAG, env=clean_env())
    assert done.returncode == 1
    assert "--platform" in done.stderr


def test_the_secrets_check_prints_no_value() -> None:
    values = {name: f"value-of-{name}" for name in MACOS_SECRETS}
    values["APPLE_TEAM_ID"] = ""
    done = run("check_secrets.py", "--ref", TAG, "--platform", "macos", env=clean_env(**values))
    assert done.returncode == 1
    assert "value-of-" not in done.stdout + done.stderr


# The Windows signer, against a stand-in signer for each service

PINS = SIGNING / "SHA256SUMS"
CLIENT = "microsoft.trusted.signing.client.1.0.95.nupkg"
FAKE_SIGNER = """#!{python}
import json, os, sys
record = {{"argv": sys.argv[1:], "env": {{k: v for k, v in os.environ.items() if k in {names}}}}}
argv = sys.argv[1:]
if "/dmdf" in argv:
    path = argv[argv.index("/dmdf") + 1]
    record["metadata_path"] = path
    record["metadata"] = json.load(open(path, encoding="utf-8"))
token_file = os.environ.get("AZURE_FEDERATED_TOKEN_FILE")
if token_file:
    record["token_file"] = token_file
    record["token"] = open(token_file, encoding="utf-8").read()
with open(os.environ["FAKE_SIGNER_RECORD"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps(record) + "\\n")
with open(argv[-1], "ab") as signed:
    signed.write(b"signed")
"""


def fake_signer(path: Path) -> Path:
    names = sorted({*EVERY_SECRET, "AZURE_FEDERATED_TOKEN_FILE"})
    path.write_text(FAKE_SIGNER.format(python=sys.executable, names=names), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def pin_line(path: Path, name: str) -> str:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return f"{digest}  {name}  https://example.invalid/{name}\n"


class Identity(http.server.BaseHTTPRequestHandler):
    """GitHub's OIDC token endpoint and Microsoft's token endpoint, on a loopback address."""

    seen: list[dict[str, str]] = []

    def do_GET(self) -> None:  # noqa: N802
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        self.seen.append(
            {
                "kind": "oidc",
                "auth": self.headers.get("Authorization", ""),
                **{k: v[0] for k, v in query.items()},
            }
        )
        self._answer({"value": "github-oidc-token"})

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"))
        self.seen.append({"kind": "token", "path": self.path, **{k: v[0] for k, v in form.items()}})
        self._answer({"access_token": "key-vault-access-token", "token_type": "Bearer"})

    def _answer(self, body: dict[str, str]) -> None:
        data = json.dumps(body).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def identity() -> Iterator[tuple[str, list[dict[str, str]]]]:
    Identity.seen = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Identity)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", Identity.seen
    finally:
        server.shutdown()
        server.server_close()


def every_secret_set(service: str) -> dict[str, str]:
    values = {name: f"value-of-{name}" for name in EVERY_SECRET}
    values[SERVICE_VARIABLE] = service
    return values


def signer_setup(tmp_path: Path, service: str) -> tuple[Path, Path, list[str]]:
    """(pins file, tools folder, extra arguments) with a stand-in for the service's tool."""
    tools = tmp_path / "tools"
    tools.mkdir()
    pins = tmp_path / "SHA256SUMS"
    extra: list[str] = []
    if service == "trusted-signing":
        client = tools / CLIENT
        with zipfile.ZipFile(client, "w") as z:
            z.writestr("bin/x64/Azure.CodeSigning.Dlib.dll", b"the client library")
            z.writestr("bin/x64/Azure.CodeSigning.Dlib.runtimeconfig.json", b"{}")
            z.writestr("bin/x86/Azure.CodeSigning.Dlib.dll", b"the other architecture")
        pins.write_text(pin_line(client, CLIENT), encoding="utf-8")
        extra = ["--signtool", str(fake_signer(tmp_path / "signtool"))]
    else:
        name = {"ca-cloud-hsm": "ca-signing-tool", "azure-key-vault": "AzureSignTool-x64.exe"}
        tool = fake_signer(tools / name[service])
        pins.write_text(pin_line(tool, name[service]), encoding="utf-8")
    return pins, tools, extra


@pytest.mark.parametrize("service", SIGNING_SERVICES)
def test_each_service_signs_with_its_own_secrets_alone(
    service: str, tmp_path: Path, identity: tuple[str, list[dict[str, str]]]
) -> None:
    url, seen = identity
    pins, tools, extra = signer_setup(tmp_path, service)
    record = tmp_path / "record.jsonl"
    files = [tmp_path / "x64" / "wasiverse.exe", tmp_path / "arm64" / "wasiverse.exe"]
    for f in files:
        f.parent.mkdir()
        f.write_bytes(b"MZ unsigned")
    env = clean_env(
        **every_secret_set(service),
        FAKE_SIGNER_RECORD=str(record),
        ACTIONS_ID_TOKEN_REQUEST_URL=f"{url}/oidc?api-version=2.0",
        ACTIONS_ID_TOKEN_REQUEST_TOKEN="runner-request-token",
        AZURE_AUTHORITY_HOST=url,
        RUNNER_TEMP=str(tmp_path),
    )
    args = [service, "--pins", str(pins), "--tools", str(tools), *extra, *map(str, files)]
    done = run("sign_windows.py", *args, env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    calls = [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]
    assert [c["argv"][-1] for c in calls] == [str(f) for f in files]
    for f in files:
        assert f.read_bytes() == b"MZ unsigned" + b"signed"
    own = set(WINDOWS_SECRETS[service])
    for call in calls:
        text = json.dumps(call)
        for name in EVERY_SECRET:
            assert (f"value-of-{name}" in text) == (name in own), (service, name)
        assert "runner-request-token" not in text
    first = calls[0]
    argv = first["argv"]
    if service == "trusted-signing":
        assert argv[:2] == ["sign", "/v"]
        assert argv[argv.index("/fd") + 1] == "SHA256"
        assert argv[argv.index("/td") + 1] == "SHA256"
        assert argv[argv.index("/tr") + 1] == "http://timestamp.acs.microsoft.com"
        assert Path(argv[argv.index("/dlib") + 1]).name == "Azure.CodeSigning.Dlib.dll"
        assert first["metadata"] == {
            "Endpoint": "value-of-TRUSTED_SIGNING_ENDPOINT",
            "CodeSigningAccountName": "value-of-TRUSTED_SIGNING_ACCOUNT",
            "CertificateProfileName": "value-of-TRUSTED_SIGNING_PROFILE",
        }
        assert first["token"] == "github-oidc-token"
        # The token and the metadata do not outlive the signing.
        assert not Path(first["token_file"]).exists()
        assert not Path(first["metadata_path"]).exists()
    elif service == "azure-key-vault":
        assert argv[0] == "sign"
        assert argv[argv.index("-kvu") + 1] == "value-of-AZURE_KEY_VAULT_URL"
        assert argv[argv.index("-kvc") + 1] == "value-of-AZURE_KEY_VAULT_CERTIFICATE"
        assert argv[argv.index("-kva") + 1] == "key-vault-access-token"
        assert argv[argv.index("-fd") + 1] == "sha256"
        assert argv[argv.index("-td") + 1] == "sha256"
        assert argv[argv.index("-tr") + 1].startswith("http")
    oidc = [s for s in seen if s["kind"] == "oidc"]
    tokens = [s for s in seen if s["kind"] == "token"]
    assert oidc and all(s["auth"] == "bearer runner-request-token" for s in oidc)
    assert all(s["audience"] == "api://AzureADTokenExchange" for s in oidc)
    if service == "azure-key-vault":
        assert len(tokens) == 1
        assert tokens[0]["path"] == "/value-of-AZURE_TENANT_ID/oauth2/v2.0/token"
        assert tokens[0]["client_id"] == "value-of-AZURE_CLIENT_ID"
        assert tokens[0]["client_assertion"] == "github-oidc-token"
        assert tokens[0]["grant_type"] == "client_credentials"
        assert tokens[0]["scope"] == "https://vault.azure.net/.default"
    else:
        assert tokens == []


def test_an_unknown_service_signs_nothing(tmp_path: Path) -> None:
    target = tmp_path / "wasiverse.exe"
    target.write_bytes(b"MZ unsigned")
    done = run("sign_windows.py", "pfx", "--tools", str(tmp_path), str(target), env=clean_env())
    assert done.returncode != 0
    assert "pfx" in done.stderr
    for known in WINDOWS_SECRETS:
        assert known in done.stderr
    assert target.read_bytes() == b"MZ unsigned"


def test_a_certificate_authority_s_hsm_refuses_runs_nothing_and_downloads_nothing(
    tmp_path: Path, identity: tuple[str, list[dict[str, str]]]
) -> None:
    url, seen = identity
    pins, tools, _ = signer_setup(tmp_path, "ca-cloud-hsm")
    before = sorted(p.name for p in tools.iterdir())
    record = tmp_path / "record.jsonl"
    target = tmp_path / "wasiverse.exe"
    target.write_bytes(b"MZ unsigned")
    env = clean_env(
        **every_secret_set("ca-cloud-hsm"),
        FAKE_SIGNER_RECORD=str(record),
        ACTIONS_ID_TOKEN_REQUEST_URL=f"{url}/oidc",
        ACTIONS_ID_TOKEN_REQUEST_TOKEN="runner-request-token",
    )
    for pin_file in (pins, tmp_path / "no-such-pins-file"):
        args = ["ca-cloud-hsm", "--pins", str(pin_file), "--tools", str(tools), str(target)]
        done = run("sign_windows.py", *args, env=env)
        assert done.returncode == 1
        lines = done.stderr.strip().splitlines()
        assert len(lines) == 1, done.stderr
        assert "not chosen" in lines[0]
    assert not record.exists()
    assert seen == []
    assert sorted(p.name for p in tools.iterdir()) == before
    assert target.read_bytes() == b"MZ unsigned"


@pytest.mark.parametrize("service", SIGNING_SERVICES)
def test_an_empty_secret_signs_nothing(service: str, tmp_path: Path) -> None:
    pins, tools, extra = signer_setup(tmp_path, service)
    target = tmp_path / "wasiverse.exe"
    target.write_bytes(b"MZ unsigned")
    values = every_secret_set(service)
    values[WINDOWS_SECRETS[service][-1]] = ""
    args = [service, "--pins", str(pins), "--tools", str(tools), *extra, str(target)]
    done = run("sign_windows.py", *args, env=clean_env(**values))
    assert done.returncode != 0
    assert WINDOWS_SECRETS[service][-1] in done.stderr
    assert target.read_bytes() == b"MZ unsigned"


def test_the_pins_file_pins_the_trusted_signing_client_and_says_what_the_owner_supplies(
    tmp_path: Path,
) -> None:
    signer = load("sign_windows")
    text = PINS.read_text(encoding="utf-8")
    digest, address = signer.pin(CLIENT, text)
    assert len(digest) == 64 and int(digest, 16) >= 0
    want = "https://api.nuget.org/v3-flatcontainer/microsoft.trusted.signing.client/1.0.95/"
    assert address == want + CLIENT
    # AzureSignTool is not pinned yet: a tag that chose Key Vault fails with one line naming the
    # pin the owner must supply, before it signs anything.
    target = tmp_path / "wasiverse.exe"
    target.write_bytes(b"MZ unsigned")
    service = "azure-key-vault"
    args = [service, "--pins", str(PINS), "--tools", str(tmp_path / "tools"), str(target)]
    done = run("sign_windows.py", *args, env=clean_env(**every_secret_set(service)))
    assert done.returncode != 0
    lines = done.stderr.strip().splitlines()
    assert len(lines) == 1, done.stderr
    assert "AzureSignTool" in lines[0] and "SHA-256" in lines[0] and "owner" in lines[0]
    assert target.read_bytes() == b"MZ unsigned"


def test_a_pin_whose_address_is_not_https_is_refused(tmp_path: Path) -> None:
    signer = load("sign_windows")
    digest = "a" * 64
    for address in ("http://example.invalid/tool.exe", "ftp://example.invalid/tool.exe"):
        with pytest.raises(signer.SigningError, match="not https"):
            signer.pin("tool.exe", f"{digest}  tool.exe  {address}\n")
    pins, tools, _ = signer_setup(tmp_path, "azure-key-vault")
    pins.write_text(
        pins.read_text(encoding="utf-8").replace("https://", "http://"), encoding="utf-8"
    )
    target = tmp_path / "wasiverse.exe"
    target.write_bytes(b"MZ unsigned")
    args = ["azure-key-vault", "--pins", str(pins), "--tools", str(tools), str(target)]
    done = run("sign_windows.py", *args, env=clean_env(**every_secret_set("azure-key-vault")))
    assert done.returncode == 1
    assert "not https" in done.stderr
    assert target.read_bytes() == b"MZ unsigned"


def test_a_tool_whose_digest_differs_from_its_pin_is_refused(tmp_path: Path) -> None:
    pins, tools, _ = signer_setup(tmp_path, "azure-key-vault")
    (tools / "AzureSignTool-x64.exe").write_bytes(b"other bytes")
    target = tmp_path / "wasiverse.exe"
    target.write_bytes(b"MZ unsigned")
    args = ["azure-key-vault", "--pins", str(pins), "--tools", str(tools), str(target)]
    done = run("sign_windows.py", *args, env=clean_env(**every_secret_set("azure-key-vault")))
    assert done.returncode != 0
    assert "SHA-256" in done.stderr
    assert target.read_bytes() == b"MZ unsigned"


# The macOS signature and its notarization, judged on made-up output

CDHASH = "0123456789abcdef0123456789abcdef01234567"
TEAM = "ABCDE12345"


def codesign_output(
    *,
    cdhash: str = CDHASH,
    flags: str = "flags=0x10000(runtime)",
    authority: str = f"Developer ID Application: Example Person ({TEAM})",
    team: str = TEAM,
    timestamp: str = "Timestamp=Dec 17, 2026 at 10:00:00 AM",
) -> str:
    """What `codesign -dvvv` prints for a signed command, in its shape."""
    return "\n".join(
        [
            "Executable=/tmp/x/wasiverse",
            "Identifier=wasiverse",
            "Format=Mach-O thin (arm64)",
            f"CodeDirectory v=20500 size=99999 {flags} hashes=3115+7 location=embedded",
            "Hash type=sha256 size=32",
            f"CandidateCDHash sha256={cdhash}",
            f"CandidateCDHashFull sha256={cdhash}{'0' * 24}",
            "Hash choices=sha256",
            f"CDHash={cdhash}",
            "Signature size=9046",
            f"Authority={authority}",
            "Authority=Developer ID Certification Authority",
            "Authority=Apple Root CA",
            timestamp,
            "Info.plist=not bound",
            f"TeamIdentifier={team}",
            "Runtime Version=15.0.0",
            "Sealed Resources=none",
            "Internal requirements count=1 size=180",
        ]
    )


def notary_log(*cdhashes: str, status: str = "Accepted") -> str:
    """Apple's notary log for one submitted zip, in its shape."""
    tickets = [
        {"path": "wasiverse.zip/wasiverse", "digestAlgorithm": "SHA-256", "cdhash": h}
        for h in cdhashes
    ]
    doc = {
        "logFormatVersion": 1,
        "jobId": "2efe2717-52ef-43a5-96dc-0797e4ca1041",
        "status": status,
        "statusSummary": "Ready for distribution",
        "archiveFilename": "wasiverse.zip",
        "ticketContents": tickets,
        "issues": None,
    }
    return json.dumps(doc)


def judge(tmp_path: Path, *args: str, out: str, log: str | None = None) -> int:
    (tmp_path / "codesign.txt").write_text(out, encoding="utf-8")
    extra: list[str] = []
    if log is not None:
        (tmp_path / "log.json").write_text(log, encoding="utf-8")
        extra = ["--log", str(tmp_path / "log.json")]
    done = run("check_signature.py", *args, *extra, str(tmp_path / "codesign.txt"), env=clean_env())
    return done.returncode


def test_the_notarization_is_judged_by_the_cdhash_in_the_log(tmp_path: Path) -> None:
    good = codesign_output()
    assert judge(tmp_path, "notarized", out=good, log=notary_log(CDHASH)) == 0
    assert judge(tmp_path, "notarized", out=good, log=notary_log(CDHASH.upper())) == 0
    assert judge(tmp_path, "notarized", out=good, log=notary_log("f" * 40, CDHASH)) == 0
    assert judge(tmp_path, "notarized", out=good, log=notary_log("f" * 40)) == 1
    assert judge(tmp_path, "notarized", out=good, log=notary_log()) == 1
    assert judge(tmp_path, "notarized", out=good, log=notary_log(CDHASH, status="Invalid")) == 1
    assert judge(tmp_path, "notarized", out=good, log="not json") == 1
    no_hash = "\n".join(x for x in good.splitlines() if not x.startswith("CDHash="))
    assert judge(tmp_path, "notarized", out=no_hash, log=notary_log(CDHASH)) == 1


def test_the_signature_is_judged_by_authority_team_runtime_and_timestamp(tmp_path: Path) -> None:
    assert judge(tmp_path, "codesign", out=codesign_output()) == 0
    assert judge(tmp_path, "codesign", "--team-id", TEAM, out=codesign_output()) == 0
    assert judge(tmp_path, "codesign", "--team-id", "ZZZZZ99999", out=codesign_output()) == 1
    bad = [
        codesign_output(flags="flags=0x20002(adhoc,linker-signed)"),
        codesign_output(flags="flags=0x0(none)"),
        codesign_output(authority="Apple Development: Example Person (ABCDE12345)"),
        codesign_output(team="ZZZZZ99999"),
        codesign_output(team="not set"),
        codesign_output(timestamp="Signed Time=Dec 17, 2026 at 10:00:00 AM"),
    ]
    for out in bad:
        assert judge(tmp_path, "codesign", out=out) == 1, out


# The macOS signing script, against stand-in Apple tools

FAKE_APPLE_TOOL = """#!/bin/sh
printf '%s\\n' "$(basename "$0") $*" >> "$FAKE_TOOL_LOG"
case "$(basename "$0") $1" in
  "security find-identity")
    echo '  1) 1111111111111111111111111111111111111111 "Apple Development: A (ZZZZZ99999)"'
    echo '  2) 2222222222222222222222222222222222222222 "Developer ID Application: B (ABCDE12345)"'
    echo '     2 valid identities found' ;;
  "security import")
    for a; do case "$a" in *.p12) cp "$a" "$FAKE_TOOL_DIR/imported.p12" ;; esac; done ;;
  "security list-keychains")
    echo '    "/Users/runner/Library/Keychains/login.keychain-db"' ;;
  "codesign -dvvv")
    cat "$FAKE_TOOL_DIR/codesign.txt" >&2 ;;
  "ditto -c")
    : > "$5" ;;
  "xcrun notarytool")
    case "$2" in
      submit)
        status="${FAKE_SUBMIT_STATUS:-Accepted}"
        [ "$status" != Unreached ] || { echo "notarytool: the service did not answer" >&2; exit 1; }
        printf '{"id":"2efe2717-52ef-43a5","status":"%s","message":"m"}\\n' "$status"
        [ "$status" = Accepted ] || exit 1 ;;
      log) cp "$FAKE_TOOL_DIR/notary-log.json" "$4" ;;
    esac ;;
esac
exit 0
"""


def apple_tools(tmp_path: Path) -> tuple[dict[str, str], Path]:
    folder = tmp_path / "fake-tools"
    folder.mkdir()
    for name in ("security", "codesign", "xcrun", "ditto"):
        path = folder / name
        path.write_text(FAKE_APPLE_TOOL, encoding="utf-8")
        path.chmod(0o755)
    (folder / "codesign.txt").write_text(codesign_output(), encoding="utf-8")
    (folder / "notary-log.json").write_text(notary_log(CDHASH), encoding="utf-8")
    log = tmp_path / "tools.log"
    env = clean_env(
        PATH=f"{folder}{os.pathsep}{os.environ['PATH']}",
        FAKE_TOOL_LOG=str(log),
        FAKE_TOOL_DIR=str(folder),
        TMPDIR=str(tmp_path),
        APPLE_DEVELOPER_ID_P12="cDEyLWJ5dGVz",
        APPLE_DEVELOPER_ID_P12_PASSWORD="value-of-p12-password",
        APPLE_TEAM_ID=TEAM,
        APPLE_NOTARY_KEY_P8="cDgtYnl0ZXM=",
        APPLE_NOTARY_KEY_ID="value-of-key-id",
        APPLE_NOTARY_ISSUER_ID="value-of-issuer-id",
    )
    return env, log


def macos(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    script = SIGNING / "sign_macos.sh"
    return subprocess.run(
        ["sh", str(script), *args], capture_output=True, text=True, env=env, cwd=REPO_ROOT
    )


def test_the_macos_script_signs_notarizes_and_cleans_up(tmp_path: Path) -> None:
    env, log = apple_tools(tmp_path)
    keychain = tmp_path / "signing.keychain-db"
    target = tmp_path / "macos-aarch64" / "wasiverse"
    target.parent.mkdir()
    target.write_bytes(b"\xcf\xfa\xed\xfe unsigned")
    entitlements = str(SIGNING / "wasiverse.entitlements")
    notary = tmp_path / "notary" / "notary-log-macos-aarch64.json"
    steps = (
        ("keychain", str(keychain)),
        ("sign", str(keychain), entitlements, str(target)),
        ("notarize", str(target), str(notary)),
        ("cleanup", str(keychain)),
    )
    for step in steps:
        done = macos(env, *step)
        assert done.returncode == 0, (step, done.stdout + done.stderr)
    calls = log.read_text(encoding="utf-8").splitlines()
    assert (Path(env["FAKE_TOOL_DIR"]) / "imported.p12").read_bytes() == b"p12-bytes"
    sign = [c for c in calls if c.startswith("codesign --force")]
    assert sign == [
        "codesign --force --options runtime --timestamp --entitlements "
        f"{entitlements} --keychain {keychain} "
        f"--sign 2222222222222222222222222222222222222222 {target}"
    ]
    assert f"codesign --verify --strict --verbose=2 {target}" in calls
    submit = [c for c in calls if c.startswith("xcrun notarytool submit")]
    assert len(submit) == 1
    assert "--key-id value-of-key-id --issuer value-of-issuer-id --wait" in submit[0]
    assert json.loads(notary.read_text(encoding="utf-8"))["ticketContents"][0]["cdhash"] == CDHASH
    assert calls[-1] == f"security delete-keychain {keychain}"
    # The certificate and the key live only in the step's own temporary folder.
    leftovers = [p.name for p in tmp_path.iterdir() if p.name.startswith("tmp")]
    assert leftovers == []
    assert "value-of-p12-password" not in "".join(macos(env, "cleanup", str(keychain)).stdout)


def test_a_refused_notarization_still_keeps_apple_s_log(tmp_path: Path) -> None:
    env, log = apple_tools(tmp_path)
    env["FAKE_SUBMIT_STATUS"] = "Invalid"
    target = tmp_path / "wasiverse"
    target.write_bytes(b"\xcf\xfa\xed\xfe signed")
    kept = tmp_path / "notary" / "log.json"
    done = macos(env, "notarize", str(target), str(kept))
    assert done.returncode != 0
    assert kept.is_file()
    assert any(
        c.startswith("xcrun notarytool log 2efe2717-52ef-43a5")
        for c in log.read_text(encoding="utf-8").splitlines()
    )


def test_a_submission_with_no_id_names_no_log(tmp_path: Path) -> None:
    env, log = apple_tools(tmp_path)
    env["FAKE_SUBMIT_STATUS"] = "Unreached"
    target = tmp_path / "wasiverse"
    target.write_bytes(b"\xcf\xfa\xed\xfe signed")
    kept = tmp_path / "notary" / "log.json"
    done = macos(env, "notarize", str(target), str(kept))
    assert done.returncode != 0
    assert not kept.exists()
    assert "no log could be fetched" in done.stderr
    assert str(kept) not in done.stderr
    assert not any(" log " in c for c in log.read_text(encoding="utf-8").splitlines())


def test_the_macos_script_refuses_a_log_without_the_command(tmp_path: Path) -> None:
    env, _ = apple_tools(tmp_path)
    (Path(env["FAKE_TOOL_DIR"]) / "notary-log.json").write_text(
        notary_log("f" * 40), encoding="utf-8"
    )
    target = tmp_path / "wasiverse"
    target.write_bytes(b"\xcf\xfa\xed\xfe signed")
    done = macos(env, "notarize", str(target), str(tmp_path / "log.json"))
    assert done.returncode != 0
    assert CDHASH in done.stderr


def test_a_reader_s_checks_judge_codesign_and_the_log_and_print_spctl(tmp_path: Path) -> None:
    env, _ = apple_tools(tmp_path)
    folder = Path(env["FAKE_TOOL_DIR"])
    spctl = folder / "spctl"
    spctl.write_text(
        '#!/bin/sh\necho "$1: rejected (the code is valid but does not seem to be an app)"\n'
        "exit 3\n",
        encoding="utf-8",
    )
    spctl.chmod(0o755)
    target = tmp_path / "wasiverse"
    target.write_bytes(b"\xcf\xfa\xed\xfe signed")
    good = tmp_path / "good.json"
    good.write_text(notary_log(CDHASH), encoding="utf-8")
    script = str(SIGNING / "judge_macos.sh")
    done = subprocess.run(
        ["sh", script, str(target), str(good), TEAM], capture_output=True, text=True, env=env
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "does not seem to be an app" in done.stdout
    assert f"CDHash={CDHASH} is in the notary log" in done.stdout
    bad = tmp_path / "bad.json"
    bad.write_text(notary_log("f" * 40), encoding="utf-8")
    done = subprocess.run(
        ["sh", script, str(target), str(bad), TEAM], capture_output=True, text=True, env=env
    )
    assert done.returncode != 0
    # Another team's Developer ID signature is not the release's.
    done = subprocess.run(
        ["sh", script, str(target), str(good), "ZZZZZ99999"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert done.returncode != 0
    (folder / "codesign.txt").write_text(
        codesign_output(flags="flags=0x20002(adhoc,linker-signed)"), encoding="utf-8"
    )
    done = subprocess.run(
        ["sh", script, str(target), str(good), TEAM], capture_output=True, text=True, env=env
    )
    assert done.returncode != 0


def test_the_install_page_gives_a_reader_the_same_checks() -> None:
    page = (DOCS_DIR / "install.md").read_text(encoding="utf-8")
    lines = page.splitlines()
    for line in (
        "codesign --verify --strict wasiverse",
        "codesign -dvvv wasiverse",
        "spctl --assess --type execute -vv wasiverse",
    ):
        assert line in lines, line
    for words in ("Developer ID Application", "flags=0x10000(runtime)"):
        assert words in page, words
    # No ticket is stapled to a bare command, so a downloaded copy's first launch checks online.
    assert "offline" in page.lower() or "without a network" in page.lower()
    assert "quarantine" not in page.lower()


def test_the_pages_say_the_windows_command_is_not_signed() -> None:
    install = DOCS_DIR / "install.md"
    page = install.read_text(encoding="utf-8")
    assert "On Windows, `wasiverse.exe` is not signed." in page
    for words in ("SmartScreen", "Smart App Control", "SHA256SUMS"):
        assert words in page, words
    pages = [
        REPO_ROOT / "README.md",
        *sorted((DOCS_DIR).rglob("*.md")),
        *sorted((REPO_ROOT / "crates").glob("*/README.md")),
    ]
    claims = (
        "Authenticode",
        "macOS and Windows commands are signed",
        "Windows command is signed",
        "`wasiverse.exe` is signed",
    )
    for path in pages:
        text = path.read_text(encoding="utf-8")
        for claim in claims:
            assert claim not in text, (str(path.relative_to(REPO_ROOT)), claim)


# The signed command's runs, judged from its own --json output

# A `wasiverse run --json --wasm jq.wasm -- -n 1` from an empty cache, as a real run printed it,
# but for the program's path, which names the folder it ran from, and for the keys' names, which
# are written here as the command writes them now.
REAL_COMPILED_RUN = (
    "{\n"
    '  "program": "incoming/jq/jq.wasm",\n'
    '  "exit_code": 0,\n'
    '  "stopped": null,\n'
    '  "stdout": "1\\n",\n'
    '  "stderr": "",\n'
    '  "fuel_used": 4499510,\n'
    '  "peak_memory_bytes": 1716736,\n'
    '  "stats": {\n'
    '    "compiled": 1,\n'
    '    "loaded_from_cache": 0,\n'
    '    "written_to_cache": 0,\n'
    '    "snapshots_made": 0,\n'
    '    "snapshot_starts": 0,\n'
    '    "sessions_open": 0,\n'
    '    "tool_threads_running": 0,\n'
    '    "tool_calls_left_running": 0\n'
    "  }\n"
    "}\n"
)
# The same run loading jq precompiled: only the two counters differ.
REAL_LOADED_RUN = REAL_COMPILED_RUN.replace('"compiled": 1,', '"compiled": 0,').replace(
    '"loaded_from_cache": 0,', '"loaded_from_cache": 1,'
)
STAND_IN = """#!/bin/sh
# A stand-in for the signed command: it replays the real command's output. Its download leaves a
# mark in the store and is counted; a run reads only a store holding that mark.
store=""
prev=""
for a in "$@"; do
  [ "$prev" != "--store" ] || store="$a"
  prev="$a"
done
case "$1" in
  --version)
    [ -z "{dead}" ] || {{ echo "cannot execute" >&2; exit 126; }}
    echo "wasiverse 0.1.0" ;;
  download)
    echo download >> "{folder}/downloads.log"
    [ -z "{offline}" ] || {{ echo "wasiverse: cannot reach the release" >&2; exit 1; }}
    touch "$store/jq.fetched" ;;
  run)
    [ ! -p /dev/stdin ] || {{ echo "wasiverse: waiting on standard input" >&2; exit 9; }}
    [ -f "$store/jq.fetched" ] || {{ echo "wasiverse: jq is not downloaded" >&2; exit 3; }}
    [ -z "{broken}" ] || {{ echo "wasiverse: cannot make the code executable" >&2; exit 125; }}
    case "$*" in
      *"/empty "*) cat "{folder}/compiled.json" ;;
      *) cat "{folder}/{second}.json" ;;
    esac ;;
esac
"""


def stand_in(
    folder: Path,
    *,
    broken: bool = False,
    second: str = "loaded",
    offline: bool = False,
    dead: bool = False,
) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "compiled.json").write_text(REAL_COMPILED_RUN, encoding="utf-8")
    (folder / "loaded.json").write_text(REAL_LOADED_RUN, encoding="utf-8")
    command = folder / "wasiverse"
    flags = {"broken": broken, "offline": offline, "dead": dead}
    text = STAND_IN.format(
        folder=folder, second=second, **{k: "yes" if v else "" for k, v in flags.items()}
    )
    command.write_text(text, encoding="utf-8")
    command.chmod(0o755)
    return command


@pytest.mark.parametrize("shell", ["sh", "bash"])
def test_the_signed_run_passes_on_the_command_s_real_output(shell: str, tmp_path: Path) -> None:
    command = stand_in(tmp_path / "good")
    done = subprocess.run(
        [shell, str(SIGNING / "run_signed.sh"), str(command)],
        capture_output=True,
        text=True,
        env=clean_env(TMPDIR=str(tmp_path)),
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "ok: the signed command compiles jq and loads it precompiled" in done.stdout
    # A run of jq that fails or is judged wrong exits 3; a failure before jq runs exits 2.
    for bad, want in (
        (stand_in(tmp_path / "again", second="compiled"), 3),
        (stand_in(tmp_path / "x", broken=True), 3),
        (stand_in(tmp_path / "offline", offline=True), 2),
        (stand_in(tmp_path / "dead", dead=True), 2),
    ):
        done = subprocess.run(
            [shell, str(SIGNING / "run_signed.sh"), str(bad)],
            capture_output=True,
            text=True,
            env=clean_env(TMPDIR=str(tmp_path)),
        )
        assert done.returncode == want, (bad, done.stdout + done.stderr)


def test_the_signed_run_gives_jq_no_open_pipe_to_wait_on(tmp_path: Path) -> None:
    # The command hands its standard input to the program; an open pipe there is never closed.
    command = stand_in(tmp_path / "good")
    with subprocess.Popen(
        ["sh", str(SIGNING / "run_signed.sh"), str(command)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env=clean_env(TMPDIR=str(tmp_path)),
    ) as done:
        said = done.stdout.read() if done.stdout else ""
        code = done.wait()
    assert code == 0, said
    assert "ok: the signed command compiles jq and loads it precompiled" in said


def test_the_run_judge_reads_the_counters_the_command_prints(tmp_path: Path) -> None:
    out = tmp_path / "run.json"
    cases = (
        (REAL_COMPILED_RUN, ("--compiled", "1", "--loaded", "0"), 0),
        (REAL_LOADED_RUN, ("--compiled", "0", "--loaded", "1"), 0),
        (REAL_COMPILED_RUN, ("--compiled", "0", "--loaded", "1"), 1),
        (REAL_COMPILED_RUN.replace('"1\\n"', '"2\\n"'), ("--compiled", "1", "--loaded", "0"), 1),
        (
            REAL_COMPILED_RUN.replace('"exit_code": 0', '"exit_code": 5'),
            ("--compiled", "1", "--loaded", "0"),
            1,
        ),
        ("wasiverse: not JSON\n", ("--compiled", "1", "--loaded", "0"), 1),
    )
    for text, args, want in cases:
        out.write_text(text, encoding="utf-8")
        done = run("judge_run.py", *args, str(out), env=clean_env())
        assert done.returncode == want, (args, text[:60], done.stdout + done.stderr)


def test_the_run_judge_is_told_the_line_a_program_prints(tmp_path: Path) -> None:
    # awk's `BEGIN { print 6 * 7 }` prints 42; with no line named the judge still wants jq's 1.
    awk = REAL_LOADED_RUN.replace('"1\\n"', '"42\\n"')
    out = tmp_path / "run.json"
    cases = (
        (awk, ("--prints", "42"), 0),
        (awk, (), 1),
        (REAL_LOADED_RUN, (), 0),
        (REAL_LOADED_RUN, ("--prints", "42"), 1),
        (awk, ("--prints", "4"), 1),
        (awk.replace('"42\\n"', '"42"'), ("--prints", "42"), 1),
        (awk.replace('"42\\n"', '"42\\n\\n"'), ("--prints", "42"), 1),
        (awk.replace('"42\\n"', '"42\\r\\n"'), ("--prints", "42"), 1),
    )
    for text, prints, want in cases:
        out.write_text(text, encoding="utf-8")
        done = run(
            "judge_run.py", "--compiled", "0", "--loaded", "1", *prints, str(out), env=clean_env()
        )
        assert done.returncode == want, (prints, text[80:140], done.stdout + done.stderr)


def library_row(before: dict[str, object] | object, **changes: object) -> str:
    """A run through a library: the process's counters after the run, and before it."""
    row: dict[str, object] = json.loads(REAL_LOADED_RUN)
    row["stats_before"] = before
    row.update(changes)
    return json.dumps(row)


def test_the_run_judge_refuses_each_run_the_download_gates_refused() -> None:
    """Every run the download gates refused is refused by the one judge they now call: the
    command's JSON, and a library's run with the counters it read before the run."""
    judge = load("judge_run")
    nothing = {"compiled": 0, "loaded_from_cache": 0}
    good = (
        (REAL_LOADED_RUN, {}),
        (library_row(nothing), {}),
        (REAL_LOADED_RUN.replace('"1\\n"', '"42\\n"'), {"prints": "42"}),
    )
    for text, named in good:
        assert judge.judge(text, 0, 1, **named).endswith("compiled 0, loaded 1")
    refused = {
        "not JSON": "wasiverse: not JSON\n",
        "JSON that is not an object": "[1]",
        "no stats": json.dumps({"exit_code": 0, "stdout": "1\n"}),
        "stats that are not an object": json.dumps({"exit_code": 0, "stdout": "1\n", "stats": 1}),
        "a program that failed": REAL_LOADED_RUN.replace('"exit_code": 0', '"exit_code": 5'),
        "no exit code": REAL_LOADED_RUN.replace('"exit_code": 0,', ""),
        "other output": REAL_LOADED_RUN.replace('"1\\n"', '"2\\n"'),
        "a compile": REAL_COMPILED_RUN,
        "a compile and a load": REAL_LOADED_RUN.replace('"compiled": 0', '"compiled": 1'),
        "no load": REAL_LOADED_RUN.replace('"loaded_from_cache": 1', '"loaded_from_cache": 0'),
        "two loads": REAL_LOADED_RUN.replace('"loaded_from_cache": 1', '"loaded_from_cache": 2'),
        "a count that is not a number": REAL_LOADED_RUN.replace(
            '"loaded_from_cache": 1', '"loaded_from_cache": "1"'
        ),
        # A library's process: the download before the run compiled or loaded a module, or the
        # run's own load was one that came before it.
        "a compile before the run": library_row({"compiled": 1, "loaded_from_cache": 0}),
        "a load before the run": library_row({"compiled": 0, "loaded_from_cache": 1}),
        "counters before that are not an object": library_row(0),
        "counters before that name no load": library_row({"compiled": 0}),
    }
    for fault, text in refused.items():
        with pytest.raises(judge.Refused):
            judge.judge(text, 0, 1)
            pytest.fail(fault)


def test_the_run_judge_reads_this_tree_s_built_command(tmp_path: Path) -> None:
    # The judge is tied to the printer, not to a copy of its output: where this tree has a built
    # command and a built jq, the command's own output must pass it.
    from tests._fixtures import GUESTS_DIR, require_built_guest
    from tests._install import EXE, cargo_target_dir

    require_built_guest("jq", ("jq.wasm",), GUESTS_DIR)
    target = cargo_target_dir()
    candidates = (
        target / "release" / f"wasiverse{EXE}",
        target / "debug" / f"wasiverse{EXE}",
    )
    command = next((c for c in candidates if c.is_file()), None)
    if command is None:
        pytest.skip("this tree has no built command under target/")
    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    done = subprocess.run(
        [
            str(command),
            "run",
            "--cache-dir",
            str(cache),
            "--json",
            "--wasm",
            str(GUESTS_DIR / "jq.wasm"),
            "--",
            "-n",
            "1",
        ],
        capture_output=True,
        text=True,
        env=clean_env(),
    )
    assert done.returncode == 0, done.stderr
    out = tmp_path / "run.json"
    out.write_text(done.stdout, encoding="utf-8")
    judged = run("judge_run.py", "--compiled", "1", "--loaded", "0", str(out), env=clean_env())
    assert judged.returncode == 0, judged.stdout + judged.stderr


# Each row's run of the release's programs, from the release's own files

PROGRAMS_RUN = REPO_ROOT / "release" / "run_release_programs.py"


def programs_run() -> ModuleType:
    spec = importlib.util.spec_from_file_location("run_release_programs", PROGRAMS_RUN)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# A stand-in for the command, in Python. Its download leaves the names it fetched and the folder it
# read in the store, and the mirror its option and its environment named; a run reads only that
# store, and answers as FAKE_WASIVERSE says.
STAND_IN_COMMAND = """#!{python}
import hashlib, json, os, sys
from pathlib import Path

WRITES, FILE = {writes!r}, {file!r}
mode = os.environ.get("FAKE_WASIVERSE", "good")
args = sys.argv[1:]


def opt(name):
    return args[args.index(name) + 1] if name in args else None


if args[0] == "download":
    if mode == "offline":
        sys.exit("wasiverse: cannot reach the release")
    names = [a for a in args[1:] if not a.startswith("-") and a not in (opt("--store"),
             opt("--cache-dir"), opt("--from"), opt("--base-url"))]
    Path(opt("--store"), "fetched.json").write_text(json.dumps([names, opt("--from")]))
    mirror = [opt("--base-url"), os.environ.get("WASIVERSE_BASE_URL")]
    Path(opt("--store"), "mirror.json").write_text(json.dumps(mirror))
    sys.exit(0)
assert args[:2] == ["run", "--no-download"], args
fetched = Path(opt("--store"), "fetched.json")
if not fetched.is_file():
    sys.exit("wasiverse: not downloaded")
rest = args[args.index("--json") + 1:]
root = None
if rest[0] == "--root":
    root, rest = rest[1], rest[2:]
program = rest[0]
if mode == "fails":
    sys.exit("wasiverse: cannot make the code executable")
compiled, loaded = (1, 0) if mode == "compiles" else (0, 1)
if program == "python":
    text = WRITES.replace("45", "46") if mode == "other-file" else WRITES
    if root and mode != "no-file":
        Path(root, FILE).parent.mkdir()
        Path(root, FILE).write_text(text)
    out = hashlib.sha256(WRITES.encode()).hexdigest() + "\\n"
else:
    out = "41\\n" if mode == "other-output" else "42\\n"
print(json.dumps({{"exit_code": 0, "stdout": out, "stderr": "",
                  "stats": {{"compiled": compiled, "loaded_from_cache": loaded}}}}))
"""


def stand_in_command(folder: Path) -> Path:
    if os.name == "nt":
        pytest.skip("the stand-in command is a script with a #! line")
    rp = programs_run()
    folder.mkdir(parents=True, exist_ok=True)
    command = folder / "wasiverse"
    command.write_text(
        STAND_IN_COMMAND.format(python=sys.executable, writes=rp.PY_WRITES, file=rp.PY_FILE),
        encoding="utf-8",
    )
    command.chmod(0o755)
    return command


def ran(rp: ModuleType, way: object, work: Path, from_dir: Path | None, mode: str) -> str:
    """The lines a check of `way` prints, or the fault it names."""
    os.environ["FAKE_WASIVERSE"] = mode
    try:
        return "\n".join(rp.check(way, work, from_dir))
    except rp.Failed as error:
        return f"FAILED: {error}"
    finally:
        del os.environ["FAKE_WASIVERSE"]


# Each run a row's check must refuse, by the stand-ins' mode, and what the refusal names.
REFUSED_RUNS = {
    "compiles": "compiled",
    "fails": "cannot make the code executable",
    "other-output": "41",
    "no-file": "answer.json",
    "other-file": "answer.json",
    "offline": "cannot reach the release",
}


def test_the_command_runs_python_and_awk_from_the_release_s_files(tmp_path: Path) -> None:
    rp = programs_run()
    command = stand_in_command(tmp_path / "bin")
    release = tmp_path / "release"
    release.mkdir()
    said = ran(rp, rp.Command(command), tmp_path / "good", release, "good")
    assert said.splitlines() == [
        "command: python: exit 0, printed " + rp.PY_PRINTS + ", compiled 0, loaded 1",
        "command: awk: exit 0, printed 42, compiled 0, loaded 1",
    ], said
    # Both programs in one download, from the folder named, into the way's own store.
    store = tmp_path / "good" / "command" / "store"
    names, folder = json.loads((store / "fetched.json").read_text(encoding="utf-8"))
    assert names == ["python", "awk"] and folder == str(release)
    assert (tmp_path / "good" / "command" / "root" / rp.PY_FILE).read_text() == rp.PY_WRITES
    # With no folder, the download takes the release the built-in catalog names.
    said = ran(rp, rp.Command(command), tmp_path / "catalog", None, "good")
    assert "awk: exit 0" in said, said
    store = tmp_path / "catalog" / "command" / "store"
    assert json.loads((store / "fetched.json").read_text(encoding="utf-8"))[1] is None


@pytest.mark.parametrize("mode", sorted(REFUSED_RUNS))
def test_the_command_s_check_refuses_a_run_judged_wrong(mode: str, tmp_path: Path) -> None:
    rp = programs_run()
    command = stand_in_command(tmp_path / "bin")
    said = ran(rp, rp.Command(command), tmp_path / "work", tmp_path, mode)
    assert said.startswith("FAILED: command: "), said
    assert REFUSED_RUNS[mode] in said, said


def test_the_check_runs_from_its_command_line_and_exits_1_on_a_refusal(tmp_path: Path) -> None:
    command = stand_in_command(tmp_path / "bin")
    for mode, want in (("good", 0), ("compiles", 1)):
        done = subprocess.run(
            [sys.executable, "-I", str(PROGRAMS_RUN), "--work", str(tmp_path / mode)]
            + ["--from", str(tmp_path), "--command", str(command)],
            capture_output=True,
            text=True,
            env=clean_env(FAKE_WASIVERSE=mode),
        )
        assert done.returncode == want, done.stdout + done.stderr
    # A check that names no way of installing wasiverse checks nothing, and is refused.
    done = subprocess.run(
        [sys.executable, "-I", str(PROGRAMS_RUN), "--work", str(tmp_path / "none")],
        capture_output=True,
        text=True,
        env=clean_env(),
    )
    assert done.returncode == 2, done.stdout + done.stderr


def test_the_command_is_given_a_mirror_by_its_option_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rp = programs_run()
    command = stand_in_command(tmp_path / "bin")
    # A mirror the check's own environment names is not the one the command is given.
    monkeypatch.setenv("WASIVERSE_BASE_URL", "http://127.0.0.1:1")
    said = ran_with_mirror(rp, rp.Command(command), tmp_path / "work", "http://127.0.0.1:18941")
    assert "awk: exit 0" in said, said
    store = tmp_path / "work" / "command" / "store"
    assert json.loads((store / "mirror.json").read_text()) == ["http://127.0.0.1:18941", None]
    assert json.loads((store / "fetched.json").read_text()) == [["python", "awk"], None]
    # With no mirror named, the command is given none.
    said = ran(rp, rp.Command(command), tmp_path / "none", None, "good")
    store = tmp_path / "none" / "command" / "store"
    assert json.loads((store / "mirror.json").read_text())[0] is None


def test_a_mirror_serves_the_catalog_s_release_and_not_a_folder(tmp_path: Path) -> None:
    command = stand_in_command(tmp_path / "bin")
    done = subprocess.run(
        [sys.executable, "-I", str(PROGRAMS_RUN), "--work", str(tmp_path / "w")]
        + ["--from", str(tmp_path), "--mirror", "http://127.0.0.1:1", "--command", str(command)],
        capture_output=True,
        text=True,
        env=clean_env(),
    )
    assert done.returncode == 2, done.stdout + done.stderr
    assert "--mirror" in done.stderr
    done = subprocess.run(
        [sys.executable, "-I", str(PROGRAMS_RUN), "--work", str(tmp_path / "w")]
        + ["--catalog-release", "--mirror", "http://127.0.0.1:1", "--command", str(command)],
        capture_output=True,
        text=True,
        env=clean_env(FAKE_WASIVERSE="good"),
    )
    assert done.returncode == 0, done.stdout + done.stderr
    store = tmp_path / "w" / "command" / "store"
    assert json.loads((store / "mirror.json").read_text())[0] == "http://127.0.0.1:1"


def ran_with_mirror(rp: ModuleType, way: object, work: Path, mirror: str) -> str:
    """The lines a check of `way` from the catalog's release at `mirror` prints, or its fault."""
    os.environ["FAKE_WASIVERSE"] = "good"
    try:
        return "\n".join(rp.check(way, work, None, mirror))
    except rp.Failed as error:
        return f"FAILED: {error}"
    finally:
        del os.environ["FAKE_WASIVERSE"]


def test_a_work_folder_in_use_is_refused(tmp_path: Path) -> None:
    rp = programs_run()
    command = stand_in_command(tmp_path / "bin")
    (tmp_path / "work" / "command").mkdir(parents=True)
    said = ran(rp, rp.Command(command), tmp_path / "work", tmp_path, "good")
    assert said.startswith("FAILED: command: ") and "already" in said, said


# A stand-in for the wasiverse Python package, set in a virtual environment's site-packages. It
# downloads only at module level, into the store and the cache its environment names, as the real
# package's `download` does; a `Wasiverse` only runs.
FAKE_PACKAGE = """import hashlib, json, os
from pathlib import Path

WRITES, FILE = {writes!r}, {file!r}
MODE = os.environ.get("FAKE_WASIVERSE", "good")
_counts = {{"compiled": 0, "loaded_from_cache": 0, "written_to_cache": 0}}


def stats():
    return dict(_counts)


class Completed:
    def __init__(self, stdout):
        self.exit_code, self.stdout, self.stderr = 0, stdout, b""


class Wasiverse:
    def __init__(self, store=None, cache_dir=None):
        self.store, self.cache_dir = store, cache_dir
        if MODE == "loads-before-the-run":
            _counts["loaded_from_cache"] += 1

    def run(self, program, args=(), root=None):
        if not Path(self.store, "fetched.json").is_file():
            raise RuntimeError("not downloaded")
        if MODE == "fails":
            raise RuntimeError("cannot make the code executable")
        # Loaded before the run, the module is not loaded again: only the counters before tell.
        if MODE != "loads-before-the-run":
            _counts["compiled" if MODE == "compiles" else "loaded_from_cache"] += 1
        if program == "python":
            if root and MODE != "no-file":
                Path(root, FILE).parent.mkdir()
                text = WRITES.replace("45", "46") if MODE == "other-file" else WRITES
                Path(root, FILE).write_text(text)
            return Completed(hashlib.sha256(WRITES.encode()).hexdigest().encode() + b"\\n")
        return Completed(b"41\\n" if MODE == "other-output" else b"42\\n")


def download(programs, from_dir=None):
    if MODE == "offline":
        raise RuntimeError("cannot reach the release")
    store = os.environ["WASIVERSE_STORE"]
    Path(store, "fetched.json").write_text(json.dumps([list(programs), from_dir]))
    seen = [os.environ.get("WASIVERSE_CACHE"), os.environ.get("WASIVERSE_BASE_URL")]
    Path(store, "environment.json").write_text(json.dumps(seen))
"""


def fake_environment(folder: Path) -> Path:
    """A virtual environment whose `wasiverse` is the stand-in; its Python."""
    rp = programs_run()
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(folder)], check=True)
    sites = list(folder.glob("lib/python*/site-packages")) + list(folder.glob("Lib/site-packages"))
    assert len(sites) == 1, sites
    (sites[0] / "wasiverse.py").write_text(
        FAKE_PACKAGE.format(writes=rp.PY_WRITES, file=rp.PY_FILE), encoding="utf-8"
    )
    found = [
        p for p in (folder / "bin" / "python", folder / "Scripts" / "python.exe") if p.exists()
    ]
    assert found
    return found[0]


def test_the_python_package_runs_python_and_awk_and_each_refusal_is_named(
    tmp_path: Path,
) -> None:
    rp = programs_run()
    python = fake_environment(tmp_path / "venv")
    release = tmp_path / "release"
    release.mkdir()
    said = ran(rp, rp.PythonPackage(python), tmp_path / "good", release, "good")
    assert said.splitlines() == [
        "python package: python: exit 0, printed " + rp.PY_PRINTS + ", compiled 0, loaded 1",
        "python package: awk: exit 0, printed 42, compiled 0, loaded 1",
    ], said
    store = tmp_path / "good" / "python-package" / "store"
    assert json.loads((store / "fetched.json").read_text()) == [["python", "awk"], str(release)]
    for mode, needle in {
        **REFUSED_RUNS,
        "loads-before-the-run": "already compiled or loaded",
    }.items():
        said = ran(rp, rp.PythonPackage(python), tmp_path / mode, release, mode)
        assert said.startswith("FAILED: python package: "), (mode, said)
        assert needle in said, (mode, said)


def test_the_python_package_downloads_at_module_level_where_its_environment_says(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rp = programs_run()
    python = fake_environment(tmp_path / "venv")
    for name in ("WASIVERSE_STORE", "WASIVERSE_CACHE", "WASIVERSE_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    said = ran_with_mirror(rp, rp.PythonPackage(python), tmp_path / "w", "http://127.0.0.1:18941")
    assert "python package: awk: exit 0" in said, said
    way = tmp_path / "w" / "python-package"
    assert json.loads((way / "store" / "fetched.json").read_text()) == [["python", "awk"], None]
    assert json.loads((way / "store" / "environment.json").read_text()) == [
        str(way / "cache"),
        "http://127.0.0.1:18941",
    ]


# A stand-in for the npm package, set in a project's node_modules.
FAKE_NPM = """const crypto = require("crypto");
const fs = require("fs");
const path = require("path");
const WRITES = {writes}, FILE = {file};
const MODE = process.env.FAKE_WASIVERSE || "good";
const counts = {{ compiled: 0, loadedFromCache: 0, writtenToCache: 0 }};
class Wasiverse {{
  constructor(options) {{
    this.store = options.store;
    this.cacheDir = options.cacheDir;
    if (MODE === "loads-before-the-run") counts.loadedFromCache += 1;
  }}
  async download(names, options) {{
    if (MODE === "offline") throw new Error("cannot reach the release");
    const from = options && options.fromDir !== undefined ? options.fromDir : null;
    fs.writeFileSync(path.join(this.store, "fetched.json"), JSON.stringify([names, from]));
    const mirror = process.env.WASIVERSE_BASE_URL;
    fs.writeFileSync(path.join(this.store, "mirror.json"), JSON.stringify(mirror || null));
    return [];
  }}
  run(program, args, options) {{
    if (!fs.existsSync(path.join(this.store, "fetched.json"))) throw new Error("not downloaded");
    if (MODE === "fails") throw new Error("cannot make the code executable");
    // Loaded before the run, the module is not loaded again: only the counters before tell.
    if (MODE !== "loads-before-the-run") {{
      counts[MODE === "compiles" ? "compiled" : "loadedFromCache"] += 1;
    }}
    let out;
    if (program === "python") {{
      const root = options && options.root;
      if (root && MODE !== "no-file") {{
        fs.mkdirSync(path.dirname(path.join(root, FILE)));
        const text = MODE === "other-file" ? WRITES.replace("45", "46") : WRITES;
        fs.writeFileSync(path.join(root, FILE), text);
      }}
      out = crypto.createHash("sha256").update(WRITES).digest("hex") + "\\n";
    }} else {{
      out = MODE === "other-output" ? "41\\n" : "42\\n";
    }}
    return {{ exitCode: 0, stdout: Buffer.from(out), stderr: Buffer.alloc(0) }};
  }}
}}
module.exports = {{ Wasiverse, stats: () => ({{ ...counts }}) }};
"""


def test_the_npm_package_runs_python_and_awk_under_node_and_each_refusal_is_named(
    tmp_path: Path,
) -> None:
    from tests._fixtures import REQUIRE_JAVASCRIPT

    node = shutil.which("node")
    if node is None:
        absent("node is not on PATH", REQUIRE_JAVASCRIPT)
    rp = programs_run()
    project = tmp_path / "project"
    package = project / "node_modules" / "wasiverse"
    package.mkdir(parents=True)
    (package / "index.js").write_text(
        FAKE_NPM.format(writes=json.dumps(rp.PY_WRITES), file=json.dumps(rp.PY_FILE)),
        encoding="utf-8",
    )
    release = tmp_path / "release"
    release.mkdir()
    said = ran(rp, rp.NodePackage(project, node), tmp_path / "good", release, "good")
    assert said.splitlines() == [
        "npm package under Node: python: exit 0, printed "
        + rp.PY_PRINTS
        + ", compiled 0, loaded 1",
        "npm package under Node: awk: exit 0, printed 42, compiled 0, loaded 1",
    ], said
    store = tmp_path / "good" / "npm-package" / "store"
    assert json.loads((store / "fetched.json").read_text()) == [["python", "awk"], str(release)]
    for mode, needle in {
        **REFUSED_RUNS,
        "loads-before-the-run": "already compiled or loaded",
    }.items():
        said = ran(rp, rp.NodePackage(project, node), tmp_path / mode, release, mode)
        assert said.startswith("FAILED: npm package under Node: "), (mode, said)
        assert needle in said, (mode, said)
    # A mirror reaches the package through the environment.
    os.environ.pop("WASIVERSE_BASE_URL", None)
    mirror = "http://127.0.0.1:18941"
    said = ran_with_mirror(rp, rp.NodePackage(project, node), tmp_path / "mirror", mirror)
    assert "npm package under Node: awk: exit 0" in said, said
    store = tmp_path / "mirror" / "npm-package" / "store"
    assert json.loads((store / "mirror.json").read_text()) == mirror


def test_python_s_program_uses_the_standard_library_and_writes_under_its_root() -> None:
    rp = programs_run()
    # More than a print: modules of the standard library, and a file written under a root folder
    # the program sees as `/`, which the check reads back from the host.
    for module in ("hashlib", "json", "pathlib"):
        assert f"import {module}" in rp.PY_CODE or f", {module}" in rp.PY_CODE, module
    assert f"'/{rp.PY_FILE}'" in rp.PY_CODE
    assert rp.PY_PRINTS == hashlib.sha256(rp.PY_WRITES.encode()).hexdigest()
    assert rp.AWK_ARGS == ["BEGIN { print 6 * 7 }"]


# The rehearsal a dispatch runs with an ad-hoc signature


def rehearse(tmp_path: Path, control: Path, entitled: Path) -> tuple[int, str]:
    summary = tmp_path / "summary.md"
    done = subprocess.run(
        ["sh", str(SIGNING / "rehearse_macos.sh"), str(control), str(entitled), str(summary)],
        capture_output=True,
        text=True,
        env=clean_env(TMPDIR=str(tmp_path)),
    )
    text = summary.read_text(encoding="utf-8") if summary.exists() else ""
    return done.returncode, text


def downloads(*commands: Path) -> int:
    logs = [c.parent / "downloads.log" for c in commands]
    return sum(len(log.read_text().splitlines()) for log in logs if log.exists())


def test_the_rehearsal_says_the_entitlement_is_what_lets_the_engine_run(tmp_path: Path) -> None:
    control = stand_in(tmp_path / "control", broken=True)
    entitled = stand_in(tmp_path / "entitled")
    code, summary = rehearse(tmp_path, control, entitled)
    assert code == 0
    assert "the entitlement is what lets the engine make its code executable" in summary
    # jq's files are fetched once, by the entitled command, and the control reads that store.
    assert downloads(entitled) == 1 and downloads(control) == 0


def test_the_rehearsal_claims_nothing_when_the_control_failed_before_jq(tmp_path: Path) -> None:
    control = stand_in(tmp_path / "control", dead=True)
    entitled = stand_in(tmp_path / "entitled")
    code, summary = rehearse(tmp_path, control, entitled)
    assert code == 0
    assert "the control failed before it ran jq" in summary
    assert "shows nothing about the entitlement" in summary
    assert "the entitlement is what lets" not in summary


def test_an_outage_cannot_fail_the_control_alone(tmp_path: Path) -> None:
    # The control's own download would fail; it never downloads, so it is judged by its runs.
    control = stand_in(tmp_path / "control", offline=True)
    entitled = stand_in(tmp_path / "entitled")
    code, summary = rehearse(tmp_path, control, entitled)
    assert code == 0
    assert "the entitlement is what lets" not in summary
    assert "shows nothing" in summary
    assert downloads(control) == 0


def test_the_rehearsal_says_when_it_shows_nothing(tmp_path: Path) -> None:
    code, summary = rehearse(tmp_path, stand_in(tmp_path / "c"), stand_in(tmp_path / "e"))
    assert code == 0
    assert "the hardened runtime was not enforced on an ad-hoc signature" in summary
    assert "shows nothing" in summary


def test_the_rehearsal_is_red_when_the_entitled_command_fails(tmp_path: Path) -> None:
    for control_broken in (True, False):
        for how in ("broken", "offline"):
            control = stand_in(tmp_path / f"c{control_broken}{how}", broken=control_broken)
            entitled = stand_in(tmp_path / f"e{control_broken}{how}", **{how: True})
            code, summary = rehearse(tmp_path, control, entitled)
            assert code != 0, (control_broken, how)
            assert "the entitlement is what lets" not in summary


# The Windows signature check, under whichever PowerShell is here

POWERSHELLS = ("powershell", "pwsh")
STUB = r"""
function New-StubCertificate([string] $Name) {
    $c = New-Object PSObject -Property @{ Subject = "CN=$Name, O=Example" }
    $c | Add-Member -MemberType ScriptMethod -Name GetNameInfo -Value {
        param($Type, $ForIssuer)
        return $this.Subject.Substring(3).Split(',')[0]
    }
    return $c
}
function Get-AuthenticodeSignature {
    param([Parameter(Mandatory = $true)][string] $LiteralPath)
    $status = 'Valid'
    $signer = $null
    $stamper = $null
    if ($env:STUB_CASE -eq 'valid') {
        $signer = New-StubCertificate 'Example Signer'
        $stamper = New-StubCertificate 'Example Timestamps'
    } elseif ($env:STUB_CASE -eq 'other') {
        $signer = New-StubCertificate 'Anyone Else'
        $stamper = New-StubCertificate 'Example Timestamps'
    } elseif ($env:STUB_CASE -eq 'tampered') {
        $status = 'HashMismatch'
        $signer = New-StubCertificate 'Example Signer'
        $stamper = New-StubCertificate 'Example Timestamps'
    } elseif ($env:STUB_CASE -eq 'unstamped') {
        $signer = New-StubCertificate 'Example Signer'
    } else {
        $status = 'NotSigned'
    }
    return New-Object PSObject -Property @{
        Status = $status
        StatusMessage = 'a stand-in answer'
        SignerCertificate = $signer
        TimeStamperCertificate = $stamper
    }
}
"""


@pytest.mark.parametrize("shell", POWERSHELLS)
def test_verify_windows_judges_status_signer_and_timestamp(shell: str, tmp_path: Path) -> None:
    found = shutil.which(shell)
    if found is None:
        reason = f"{shell} is absent"
        if os.environ.get("WASIVERSE_REQUIRE_POWERSHELL") == "1":
            pytest.fail(f"{reason}, and WASIVERSE_REQUIRE_POWERSHELL is 1", pytrace=False)
        absent(reason, "WASIVERSE_REQUIRE_POWERSHELL")
    stub = tmp_path / "stub.ps1"
    stub.write_text(STUB, encoding="utf-8")
    target = tmp_path / "wasiverse.exe"
    target.write_bytes(b"MZ")
    script = SIGNING / "verify_windows.ps1"
    command = f". '{stub}'; & '{script}' -Signer 'Example Signer' '{target}'; exit $LASTEXITCODE"
    for case, want in (
        ("valid", 0),
        ("other", 1),
        ("tampered", 1),
        ("unstamped", 1),
        ("unsigned", 1),
    ):
        done = subprocess.run(
            [
                found,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-Command",
                command,
            ],
            capture_output=True,
            text=True,
            env={**os.environ, "STUB_CASE": case},
        )
        assert done.returncode == want, (case, done.stdout + done.stderr)
        if case == "other":
            assert "Anyone Else" in done.stdout
