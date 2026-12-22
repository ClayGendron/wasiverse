"""The timer starts the job that looks for a new Wasmtime, and says so when it could not."""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any

import pytest

from tests._fixtures import REPO_ROOT, require_javascript

TIMER = REPO_ROOT / "release" / "timer"
TOKEN = "a-token-nobody-may-read"

# Fires the timer once, with a stand-in for GitHub that keeps what it was sent.
FIRE = """
const [at, token, status] = process.argv.slice(1);
const sent = [];
globalThis.fetch = async (url, given) => {
  sent.push({ url, ...given });
  // What GitHub says is no part of the failure, so a word of its answer is planted here.
  return new Response(+status === 204 ? null : `for ${token}`, { status: +status });
};
const { default: worker } = await import(at);
let failed = null;
try {
  await worker.scheduled({}, { GITHUB_TOKEN: token }, {});
} catch (error) {
  failed = String(error);
}
console.log(JSON.stringify({ handlers: Object.keys(worker), sent, failed }));
"""


def _settings() -> dict[str, Any]:
    text = (TIMER / "wrangler.jsonc").read_text(encoding="utf-8")
    kept = [line for line in text.splitlines() if not line.lstrip().startswith("//")]
    settings: dict[str, Any] = json.loads("\n".join(kept))
    return settings


def _fire(status: int) -> dict[str, Any]:
    at = (TIMER / _settings()["main"]).as_uri()
    done = subprocess.run(
        [
            require_javascript("node", addon=False),
            *("--input-type=module", "-e", FIRE, "--", at, TOKEN, str(status)),
        ],
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    fired: dict[str, Any] = json.loads(done.stdout)
    return fired


@pytest.mark.parametrize("status", [200, 204])
def test_the_timer_starts_the_job_on_dev(status: int) -> None:
    fired = _fire(status)
    assert fired["failed"] is None
    (sent,) = fired["sent"]
    job = "repos/ClayGendron/wasiverse/actions/workflows/wasmtime.yml/dispatches"
    assert (sent["method"], sent["url"]) == ("POST", f"https://api.github.com/{job}")
    assert (REPO_ROOT / ".github" / "workflows" / "wasmtime.yml").is_file()
    assert json.loads(sent["body"]) == {"ref": "dev"}
    assert sent["headers"]["Authorization"] == f"Bearer {TOKEN}"
    # GitHub refuses a request that names no client.
    assert sent["headers"]["User-Agent"]


@pytest.mark.parametrize("status", [401, 403, 404, 422, 500])
def test_a_job_that_did_not_start_is_a_failure_that_shows_no_token(status: int) -> None:
    failed = _fire(status)["failed"]
    assert str(status) in failed
    assert TOKEN not in failed


def test_the_timer_has_no_address_and_fires_four_times_an_hour() -> None:
    settings = _settings()
    assert _fire(204)["handlers"] == ["scheduled"]
    assert settings["workers_dev"] is False and settings["preview_urls"] is False
    assert not {"route", "routes"} & set(settings)
    (cron,) = settings["triggers"]["crons"]
    minutes, *rest = cron.split()
    assert rest == ["*"] * 4
    at = [int(minute) for minute in minutes.split(",")]
    assert at[0] > 0 and at == [at[0] + 15 * n for n in range(4)]


def test_a_failure_is_kept_and_the_token_is_only_asked_for() -> None:
    settings = _settings()
    assert settings["observability"]["enabled"] is True
    assert settings["observability"]["traces"]["enabled"] is True
    # Named here, so a deployment without it is refused, and its value is in no file.
    assert settings["secrets"] == {"required": ["GITHUB_TOKEN"]}
    assert "vars" not in settings


def test_the_tool_that_deploys_the_timer_is_one_exact_version() -> None:
    text = (TIMER / "wrangler.jsonc").read_text(encoding="utf-8")
    used = re.findall(r"npx .*?wrangler(\S*)", text)
    assert len(used) >= 3 and len(set(used)) == 1
    assert re.fullmatch(r"@\d+\.\d+\.\d+", used[0])
