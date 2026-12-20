"""Four-host conformance runner proving Rust, Python, Node 22, and Bun 1.2 parity.

Compiles ``conformance/fixtures/*.wat`` into a temporary directory at runtime (zero
tracked ``.wasm`` binaries), runs every case in ``conformance/cases.json`` across
all four hosts, validates expected outputs, and asserts exact byte-for-byte parity
on ``exit_code``, ``stdout_b64``, ``stderr_b64``, ``stopped``, ``fuel_used``,
``output_truncated``, and committed ``fs_after`` state. Then runs each catalog program's first
manual example through the command, Python, Node, Bun and Rust (``programs.py``).
"""

from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from programs import run_program_cases

REPO_ROOT = Path(__file__).resolve().parent.parent
CONFORMANCE_DIR = REPO_ROOT / "conformance"
FIXTURES_DIR = CONFORMANCE_DIR / "fixtures"
CASES_PATH = CONFORMANCE_DIR / "cases.json"


def _run_rust_driver(wasm_dir: Path) -> list[dict[str, Any]]:
    env = dict(os.environ)
    env.setdefault("CARGO_BUILD_JOBS", "2")
    proc = subprocess.run(
        [
            "cargo",
            "run",
            "--quiet",
            "-p",
            "wasiverse-tools",
            "--bin",
            "conformance_driver",
            "--",
            "--compile-dir",
            str(FIXTURES_DIR),
            "--wasm-dir",
            str(wasm_dir),
            "--cases",
            str(CASES_PATH),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


class _MemProvider:
    def __init__(self, files: dict[str, bytes]) -> None:
        self._files = {f"/{k.lstrip('/')}": v for k, v in files.items()}

    def stat(self, path: str) -> Any:
        import wasiverse

        norm = "/" + path.lstrip("/") if path else "/"
        if norm == "/":
            return wasiverse.Stat(kind="dir", size=0)
        if norm in self._files:
            return wasiverse.Stat(kind="file", size=len(self._files[norm]))
        raise FileNotFoundError(norm)

    def list(self, path: str) -> list[str]:
        norm = "/" + path.lstrip("/") if path else "/"
        if norm != "/":
            raise FileNotFoundError(norm)
        return sorted(k.lstrip("/") for k in self._files)

    def read(self, path: str) -> bytes:
        norm = "/" + path.lstrip("/") if path else "/"
        if norm not in self._files:
            raise FileNotFoundError(norm)
        return self._files[norm]


class _WritableMemProvider(_MemProvider):
    def write(self, path: str, data: bytes) -> None:
        norm = "/" + path.lstrip("/") if path else "/"
        self._files[norm] = bytes(data)

    def mkdir(self, path: str) -> None:
        raise FileExistsError(path)

    def remove(self, path: str) -> None:
        norm = "/" + path.lstrip("/") if path else "/"
        if norm not in self._files:
            raise FileNotFoundError(norm)
        del self._files[norm]

    def rmdir(self, path: str) -> None:
        raise FileNotFoundError(path)

    def rename(self, old: str, new: str) -> None:
        o = "/" + old.lstrip("/") if old else "/"
        n = "/" + new.lstrip("/") if new else "/"
        if o not in self._files:
            raise FileNotFoundError(o)
        self._files[n] = self._files.pop(o)


def _snapshot_dir_b64(dir_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for entry in sorted(dir_path.iterdir()):
        if entry.is_file():
            out[entry.name] = base64.b64encode(entry.read_bytes()).decode("ascii")
    return out


def _refused_row(case_id: str) -> dict[str, Any]:
    """The row of a case the host refused before the guest started."""
    return {
        "id": case_id,
        "exit_code": None,
        "stopped": None,
        "stdout_b64": "",
        "stderr_b64": "",
        "fuel_used": None,
        "output_truncated": False,
        "fs_after": {},
        "refused": True,
    }


def _run_case(
    run: Any, case: dict[str, Any], results: list[dict[str, Any]], *args: Any, **kwargs: Any
) -> Any:
    """Run one case with its `cwd`; when the host refuses a case that expects the refusal, record
    the case's refused row and return `None`."""
    if "cwd" in case:
        kwargs["cwd"] = case["cwd"]
    try:
        return run(*args, **kwargs)
    except ValueError:
        if not case["expected"].get("refused"):
            raise
        results.append(_refused_row(case["id"]))
        return None


# The named tools every host serves to the tool cases, by the same schemas and behaviour.
ECHO_SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string", "maxLength": 20}},
    "required": ["text"],
    "additionalProperties": False,
}
ADD_SCHEMA = {
    "type": "object",
    "properties": {"a": {"type": "integer"}, "b": {"type": "number", "minimum": 0}},
    "required": ["a", "b"],
    "additionalProperties": False,
}
BLOB_SCHEMA = {
    "type": "object",
    "properties": {"data": {"type": "string", "contentEncoding": "base64"}},
    "required": ["data"],
}
EMPTY_SCHEMA: dict[str, Any] = {"type": "object", "properties": {}}


def _python_tools() -> list[Any]:
    from wasiverse.tools import ToolDenied, ToolError, tool

    def echo(**a: Any):  # no return hint, so no output schema
        return {"echo": a["text"], "length": len(a["text"])}

    def add(**a: Any):  # no return hint, so no output schema
        return {"sum": a["a"] + a["b"]}

    def blob(**a: Any):  # no return hint, so no output schema
        return bytes(reversed(a["data"]))

    def fail(**a: Any):  # no return hint, so no output schema
        raise ToolError("the ledger is closed")

    def crash(**a: Any):  # no return hint, so no output schema
        raise RuntimeError("boom")

    def refuse(**a: Any):  # no return hint, so no output schema
        raise ToolDenied("not for this run")

    def args(**a: Any):  # no return hint, so no output schema
        return a

    return [
        tool(echo, name="echo", description="Say the text back.", input_schema=ECHO_SCHEMA,
             read_only=True),
        tool(add, name="add", description="Add two numbers.", input_schema=ADD_SCHEMA),
        tool(blob, name="blob", description="Reverse the bytes.", input_schema=BLOB_SCHEMA),
        tool(fail, name="fail", description="Fail with a message.", input_schema=EMPTY_SCHEMA),
        tool(crash, name="crash", description="Fail inside.", input_schema=EMPTY_SCHEMA),
        tool(refuse, name="refuse", description="Refuse.", input_schema=EMPTY_SCHEMA),
        tool(args, name="args", description="Give the arguments back.",
             input_schema={"type": "object"}),
    ]  # fmt: skip


def _python_gate(spec: dict[str, Any] | None) -> Any:
    if not spec:
        return None
    from wasiverse.tools import ToolDenied

    def gate(call: Any) -> bool:
        said = (spec.get("deny_with") or {}).get(call.tool.name)
        if said is not None:
            raise ToolDenied(said)
        return call.tool.name not in (spec.get("deny") or [])

    return gate


def _record_row(record: Any) -> dict[str, Any] | None:
    """A tool record as every host writes it, without the faults, whose words are each host's."""
    if record is None:
        return None

    def kept(message: str | None) -> str | None:
        # A Rust string cannot hold a lone surrogate; its record shows U+FFFD in its place.
        if message is None:
            return None
        return "".join("\ufffd" if 0xD800 <= ord(c) <= 0xDFFF else c for c in message)

    return {
        "requests": record.requests,
        "unlisted": record.unlisted,
        "abandoned": record.abandoned,
        "outcomes": [
            [o.seq, o.op, o.tool, o.outcome, kept(o.message), o.request_bytes, o.response_bytes,
             o.abandoned]
            for o in record.outcomes
        ],
    }  # fmt: skip


def _run_python_tools_case(case: dict[str, Any], wasm_bytes: bytes) -> dict[str, Any]:
    """A tool case through the Python library's front door. Its `run_wasm` takes no tools, so
    the case is started as `run_wasm` starts a module, with the tools and the gate added."""
    import dataclasses
    import inspect

    from wasiverse import _run, _wasm_run

    bound = inspect.signature(_wasm_run.run_wasm).bind(
        wasm_bytes,
        case.get("args") or [case["id"]],
        stdin=base64.b64decode(case.get("stdin_b64") or ""),
        allow_host_call=True,
    )
    bound.apply_defaults()
    params = dict(bound.arguments)
    call = _wasm_run._check_wasm_call(params, asynchronous=False)
    # A limit the case names is sent as the caller's own; one it leaves out is the front door's.
    named = {k: case[k] for k in ("max_tool_requests", "max_tool_request_bytes") if k in case}
    call = dataclasses.replace(call, limits={**call.limits, **named})
    door_call = _wasm_run.wasm_call(
        call, params, tools=tuple(_python_tools()), gate=_python_gate(case.get("gate"))
    )
    completed = _run.run_sync(door_call, None)
    return {
        "id": case["id"],
        "exit_code": completed.exit_code,
        "stopped": completed.stopped,
        "stdout_b64": base64.b64encode(completed.stdout).decode("ascii"),
        "stderr_b64": base64.b64encode(completed.stderr).decode("ascii"),
        "fuel_used": completed.fuel_used,
        "output_truncated": bool(completed.truncated),
        "fs_after": {},
        "tools_record": _record_row(completed.tools),
    }


def _run_python_host(wasm_dir: Path, suite: dict[str, Any]) -> list[dict[str, Any]]:
    import wasiverse

    results: list[dict[str, Any]] = []
    for case in suite["cases"]:
        stem = Path(case["fixture"]).stem
        wasm_bytes = (wasm_dir / f"{stem}.wasm").read_bytes()
        if case.get("tools"):
            results.append(_run_python_tools_case(case, wasm_bytes))
            continue
        door_cfg = case.get("host_door") or {}
        door_enabled = bool(door_cfg.get("enabled", False))
        door_mode = door_cfg.get("mode", "")

        writable_providers: list[_WritableMemProvider] = []
        mounts: list[wasiverse.Mount] = []
        for m in case.get("mounts") or []:
            init_files = {rel: base64.b64decode(b64) for rel, b64 in (m.get("files") or {}).items()}
            if m.get("writable"):
                prov = _WritableMemProvider(init_files)
                writable_providers.append(prov)
                mounts.append(wasiverse.Mount(prov, m["guest_path"], writable=True))
            else:
                # A read-only mount's files are held in memory, as Rust's and Node's are.
                mounts.append(
                    wasiverse.Mount(
                        wasiverse.MemorySource(init_files), m["guest_path"], writable=False
                    )
                )

        grant_dirs: list[Path] = []
        grants: list[wasiverse.Grant] = []
        for idx, g in enumerate(case.get("grants") or []):
            gdir = wasm_dir / f"py-grant-{case['id']}-{idx}"
            gdir.mkdir(parents=True, exist_ok=True)
            for rel, b64 in (g.get("files") or {}).items():
                (gdir / rel).write_bytes(base64.b64decode(b64))
            grants.append(
                wasiverse.Grant(str(gdir), g["guest_path"], writable=bool(g.get("writable", False)))
            )
            grant_dirs.append(gdir)

        det = case.get("determinism")
        det_cfg: wasiverse.Determinism | None = None
        if det and det.get("preset"):
            det_cfg = wasiverse.Determinism.deterministic(bytes.fromhex(det["preset"]))
        elif det:
            det_cfg = wasiverse.Determinism(
                seed=bytes.fromhex(det["seed_hex"]) if det.get("seed_hex") else None,
                realtime_start_ns=det.get("realtime_start_ns")
                if det.get("virtual_clock")
                else None,
                monotonic_start_ns=det.get("monotonic_start_ns")
                if det.get("virtual_clock")
                else None,
                tick_per_call_ns=int(det.get("tick_per_call_ns", 0)),
                advance_on_poll_sleep=True,
            )

        def _host_cb(frame: bytes, mode: str = door_mode) -> bytes:
            if mode == "prefix_pong":
                return b"pong:" + frame
            raise RuntimeError("simulated host fault")

        cancel_ev = None
        if case.get("pre_cancel"):
            import threading

            cancel_ev = threading.Event()
            cancel_ev.set()

        extra_kw: dict[str, Any] = {}
        if "max_memory_bytes" in case:
            extra_kw["max_memory_bytes"] = case["max_memory_bytes"]
        if "max_output_bytes" in case:
            extra_kw["max_output_bytes"] = case["max_output_bytes"]
        if "output_keep" in case:
            extra_kw["output_keep"] = case["output_keep"]
        if "max_file_calls" in case:
            extra_kw["max_file_calls"] = case["max_file_calls"]
        if "max_host_call_bytes" in case:
            extra_kw["max_host_call_bytes"] = case["max_host_call_bytes"]
        streamed = bytearray()
        if case.get("stream_output"):
            extra_kw["on_output"] = lambda chunk, sink=streamed: sink.extend(chunk.data)

        completed = _run_case(
            wasiverse.run_wasm,
            case,
            results,
            wasm_bytes,
            args=case.get("args") or [case["id"]],
            env=case.get("env") or {},
            stdin=base64.b64decode(case["stdin_b64"]) if case.get("stdin_b64") else b"",
            max_fuel=case.get("max_fuel"),
            on_host_call=_host_cb if door_enabled else None,
            mounts=mounts,
            grants=grants,
            determinism=det_cfg,
            cancel=cancel_ev,
            **extra_kw,
        )
        if completed is None:
            continue

        fs_after: dict[str, str] = {}
        if grant_dirs:
            fs_after = _snapshot_dir_b64(grant_dirs[0])
        elif writable_providers:
            fs_after = {
                k.lstrip("/"): base64.b64encode(v).decode("ascii")
                for k, v in sorted(writable_providers[0]._files.items())
            }

        row: dict[str, Any] = {
            "id": case["id"],
            "exit_code": completed.exit_code,
            "stopped": completed.stopped,
            "stdout_b64": base64.b64encode(completed.stdout).decode("ascii"),
            "stderr_b64": base64.b64encode(completed.stderr).decode("ascii"),
            "fuel_used": completed.fuel_used,
            "output_truncated": bool(completed.truncated),
            "fs_after": fs_after,
        }
        if case.get("stream_output"):
            row["streamed_b64"] = base64.b64encode(bytes(streamed)).decode("ascii")
        results.append(row)
    return results


def _run_js_host(runtime: str, wasm_dir: Path) -> list[dict[str, Any]]:
    proc = subprocess.run(
        [
            runtime,
            str(CONFORMANCE_DIR / "node_driver.mjs"),
            "--wasm-dir",
            str(wasm_dir),
            "--cases",
            str(CASES_PATH),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _check_expected(case: dict[str, Any], host: str, row: dict[str, Any]) -> None:
    exp = case["expected"]
    if bool(exp.get("refused")) != bool(row.get("refused")):
        raise AssertionError(
            f"{host}/{case['id']}: refused {row.get('refused')!r} != {exp.get('refused')!r}"
        )
    if "exit_code" in exp and row["exit_code"] != exp["exit_code"]:
        raise AssertionError(
            f"{host}/{case['id']}: exit_code {row['exit_code']} != {exp['exit_code']}"
        )
    if "stopped" in exp and row["stopped"] != exp["stopped"]:
        raise AssertionError(
            f"{host}/{case['id']}: stopped {row['stopped']!r} != {exp['stopped']!r}"
        )
    if exp.get("trapped_non_null") and not row["stopped"]:
        raise AssertionError(
            f"{host}/{case['id']}: expected non-null stopped, got {row['stopped']!r}"
        )
    if "stdout_b64" in exp and row["stdout_b64"] != exp["stdout_b64"]:
        raise AssertionError(
            f"{host}/{case['id']}: stdout_b64 {row['stdout_b64']!r} != {exp['stdout_b64']!r}"
        )
    if "stderr_b64" in exp and row["stderr_b64"] != exp["stderr_b64"]:
        raise AssertionError(
            f"{host}/{case['id']}: stderr_b64 {row['stderr_b64']!r} != {exp['stderr_b64']!r}"
        )
    if "fuel_used" in exp and row["fuel_used"] != exp["fuel_used"]:
        raise AssertionError(
            f"{host}/{case['id']}: fuel_used {row['fuel_used']!r} != {exp['fuel_used']!r}"
        )
    if "output_truncated" in exp and row["output_truncated"] != exp["output_truncated"]:
        got_t = row["output_truncated"]
        exp_t = exp["output_truncated"]
        raise AssertionError(f"{host}/{case['id']}: output_truncated {got_t!r} != {exp_t!r}")
    if "streamed_b64" in exp and row.get("streamed_b64") != exp["streamed_b64"]:
        raise AssertionError(
            f"{host}/{case['id']}: streamed_b64 {row.get('streamed_b64')!r} != "
            f"{exp['streamed_b64']!r}"
        )
    if "fs_after" in exp and row["fs_after"] != exp["fs_after"]:
        raise AssertionError(
            f"{host}/{case['id']}: fs_after {row['fs_after']!r} != {exp['fs_after']!r}"
        )


def main() -> int:
    suite = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(prefix="wasiverse-conformance-") as tmp:
        wasm_dir = Path(tmp)
        by_host = {
            "rust": _run_rust_driver(wasm_dir),
            "python": _run_python_host(wasm_dir, suite),
            "node": _run_js_host("node", wasm_dir),
            "bun": _run_js_host("bun", wasm_dir),
        }

    cases = suite["cases"]
    for idx, case in enumerate(cases):
        baseline = by_host["rust"][idx]
        for host, rows in by_host.items():
            row = rows[idx]
            _check_expected(case, host, row)
            for field in (
                "id",
                "exit_code",
                "stopped",
                "stdout_b64",
                "stderr_b64",
                "fuel_used",
                "output_truncated",
                "fs_after",
                "refused",
                "streamed_b64",
                "tools_record",
            ):
                if row.get(field) != baseline.get(field):
                    raise AssertionError(
                        f"parity mismatch on {case['id']}.{field}: "
                        f"rust={baseline.get(field)!r} vs {host}={row.get(field)!r}"
                    )

    print(
        f"CONFORMANCE PASS: {len(cases)} cases verified identically across "
        "rust, python, node, and bun (including exact fuel_used, output caps, mounts, and grants)."
    )
    run_program_cases()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
