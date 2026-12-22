"""Compile every program for one platform, ready to download.

    python3 -I release/precompile.py --command <wasiverse> --platform <name>
        --programs <folder of .wasm files> [--programs <folder>] --out <folder>

A job runs this for each platform, so the platforms are compiled side by side. For each program it
writes `<program>-<platform>-portable.cwasm.zst`, and beside it a `.cwasm.json` of what the command
printed and the program's digest, which the catalog's writer reads. One program is compressed while
the next is compiled. It uses zstd's threads, whose number does not change the bytes. A program that
cannot be compiled fails the step. Standard library only, with `zstd` on the path.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from platforms import PLATFORMS

ZSTD = ("zstd", "-q", "-19", "-T0", "--rm", "-f")


def compile_one(command: Path, program: Path, platform: str, target: str, out: Path) -> Path:
    module = out / f"{program.stem}-{platform}-portable.cwasm"
    argv = [str(command), "compile", "--wasm", str(program), "--cpu-profile", "portable"]
    argv += ["--target", target, "--out", str(module), "--json"]
    started = time.monotonic()
    done = subprocess.run(argv, stdout=subprocess.PIPE, check=False)
    if done.returncode != 0:
        sys.exit(f"ERROR: {program.name} did not compile for {platform}")
    digest = hashlib.sha256(program.read_bytes()).hexdigest()
    said = json.loads(done.stdout) | {"program_sha256": digest}
    module.with_name(f"{module.name}.json").write_text(json.dumps(said, indent=2) + "\n")
    print(f"{program.name}: compiled in {time.monotonic() - started:.0f}s", flush=True)
    return module


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--command", type=Path, required=True)
    parser.add_argument("--platform", required=True)
    parser.add_argument("--programs", type=Path, action="append", required=True)
    parser.add_argument("--out", type=Path, required=True)
    ns = parser.parse_args()
    targets = {p.name: p.target for p in PLATFORMS}
    if ns.platform not in targets:
        sys.exit(f"ERROR: '{ns.platform}' is not a platform of the release")
    programs = []
    for folder in ns.programs:
        found = sorted(folder.glob("*.wasm"))
        if not found:
            sys.exit(f"ERROR: no program is in '{folder}'")
        programs += found
    ns.out.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=1) as compressor:
        packed = []
        for program in programs:
            module = compile_one(ns.command, program, ns.platform, targets[ns.platform], ns.out)
            packed.append(compressor.submit(subprocess.run, [*ZSTD, str(module)], check=True))
        for job in packed:
            job.result()


if __name__ == "__main__":
    main()
