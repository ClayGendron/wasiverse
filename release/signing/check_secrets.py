"""Check that the signing secrets are there before a tag signs anything.

    python3 -I release/signing/check_secrets.py --ref <GITHUB_REF> --platform macos|windows

Every secret the platform's signing needs must be set and not blank in the environment this runs
in, where the job's `env:` puts them from the `signing` environment. Every empty one is named on
its own line and the exit status is 1: the run is red and nothing is published, never an unsigned
release. A secret's value is never printed.

Two repository variables say whose signature a release carries, so that every job after the
signing can judge it: `WASIVERSE_APPLE_TEAM_ID`, the Apple team id, and `WASIVERSE_WINDOWS_SIGNER`,
the Windows signing certificate's common name. Both are public, as every signature shows them. The
platform's variable must be set, and for macOS it must equal the `APPLE_TEAM_ID` secret; when
they differ the script says so and prints neither.

macOS needs Apple's Developer ID certificate and its password, the team id, and the App Store
Connect API key with its key id and issuer id. Windows signs through Microsoft's Trusted Signing,
and only when the repository variable `WASIVERSE_WINDOWS_SIGNING_SERVICE` says `trusted-signing`,
which the job puts in its environment under the same name. A release with no Windows signing sets
the variable to `none`, and then this job does not run. Standard library only, and Python 3.9 or
later, as a runner's own Python runs it from a checkout of this folder alone.
"""

from __future__ import annotations

import argparse
import os
import sys

SERVICE = "trusted-signing"
SERVICE_VARIABLE = "WASIVERSE_WINDOWS_SIGNING_SERVICE"
TEAM_VARIABLE = "WASIVERSE_APPLE_TEAM_ID"
SIGNER_VARIABLE = "WASIVERSE_WINDOWS_SIGNER"
MACOS = (
    "APPLE_DEVELOPER_ID_P12",
    "APPLE_DEVELOPER_ID_P12_PASSWORD",
    "APPLE_TEAM_ID",
    "APPLE_NOTARY_KEY_P8",
    "APPLE_NOTARY_KEY_ID",
    "APPLE_NOTARY_ISSUER_ID",
)
WINDOWS = (
    "AZURE_TENANT_ID",
    "AZURE_CLIENT_ID",
    "TRUSTED_SIGNING_ENDPOINT",
    "TRUSTED_SIGNING_ACCOUNT",
    "TRUSTED_SIGNING_PROFILE",
)


class SigningSetupError(Exception):
    """Windows signing is off: no service is configured."""


def needed(platform: str, environ: dict[str, str]) -> tuple[str, ...]:
    """The secrets the platform's signing reads."""
    if platform == "macos":
        return MACOS
    service = environ.get(SERVICE_VARIABLE, "").strip()
    if service != SERVICE:
        shown = repr(service) if service else "empty"
        raise SigningSetupError(
            f"no Windows signing service is configured: the repository variable "
            f"{SERVICE_VARIABLE} is {shown}; set it to {SERVICE}, or to none to ship "
            "Windows unsigned"
        )
    return WINDOWS


def empty(names: tuple[str, ...], environ: dict[str, str]) -> list[str]:
    return [name for name in names if not environ.get(name, "").strip()]


def identity_problems(platform: str, environ: dict[str, str]) -> list[str]:
    """What is wrong with the variables that name the release's signer; never their values."""
    variable = TEAM_VARIABLE if platform == "macos" else SIGNER_VARIABLE
    value = environ.get(variable, "").strip()
    if not value:
        return [f"the repository variable {variable} is empty"]
    secret = environ.get("APPLE_TEAM_ID", "").strip()
    if platform == "macos" and secret and value != secret:
        return [f"the repository variable {variable} and the secret APPLE_TEAM_ID differ"]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--ref", required=True)
    parser.add_argument("--platform", choices=("macos", "windows"), required=True)
    ns = parser.parse_args(argv)
    tag = ns.ref.removeprefix("refs/tags/")
    environ = dict(os.environ)
    try:
        missing = empty(needed(ns.platform, environ), environ)
    except SigningSetupError as error:
        print(f"ERROR: {error}; {tag} signs nothing and publishes nothing", file=sys.stderr)
        return 1
    problems = [f"the secret {name} is empty in the environment signing" for name in missing]
    problems += identity_problems(ns.platform, environ)
    for problem in problems:
        print(f"ERROR: {problem}", file=sys.stderr)
    if problems:
        print(f"ERROR: {tag} signs nothing and publishes nothing", file=sys.stderr)
        return 1
    print(f"every {ns.platform} signing secret is set for {tag}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
