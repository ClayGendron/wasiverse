import fs from "node:fs";
import path from "node:path";
import { Wasiverse, MemorySource, Mount, deterministic } from "../crates/wasiverse-node/index.mjs";
import { namedGate, namedTools } from "./node_tools.mjs";

const args = process.argv.slice(2);
let wasmDir = "";
let casesPath = "";
for (let i = 0; i < args.length; i += 1) {
  if (args[i] === "--wasm-dir") wasmDir = args[++i];
  else if (args[i] === "--cases") casesPath = args[++i];
}
if (!wasmDir || !casesPath) {
  console.error("Usage: node_driver.mjs --wasm-dir <dir> --cases <cases.json>");
  process.exit(2);
}

/** A tool record as every host writes it, without the faults, whose words are each host's. */
function recordRow(record) {
  return {
    requests: record.requests,
    unlisted: record.unlisted,
    abandoned: record.abandoned,
    outcomes: record.outcomes.map((o) => [
      o.seq,
      o.op,
      o.tool,
      o.outcome,
      o.message,
      o.requestBytes,
      o.responseBytes,
      o.abandoned,
    ]),
  };
}

function makeWritableMount(initFiles, sandboxPath) {
  const store = new Map();
  for (const [rel, b64] of Object.entries(initFiles || {})) {
    store.set(rel.replace(/^\/+/, ""), Buffer.from(b64, "base64"));
  }
  const handlers = {
    stat(p) {
      const k = p.replace(/^\/+/, "");
      if (k === "") return { kind: "dir", size: 0 };
      const b = store.get(k);
      if (!b) {
        const e = new Error("not found");
        e.code = "ENOENT";
        throw e;
      }
      return { kind: "file", size: b.length };
    },
    list(p) {
      const k = p.replace(/^\/+/, "");
      if (k !== "") {
        const e = new Error("not found");
        e.code = "ENOENT";
        throw e;
      }
      return Array.from(store.keys()).sort();
    },
    read(p) {
      const k = p.replace(/^\/+/, "");
      const b = store.get(k);
      if (!b) {
        const e = new Error("not found");
        e.code = "ENOENT";
        throw e;
      }
      return b;
    },
    write(p, data) {
      const k = p.replace(/^\/+/, "");
      store.set(k, Buffer.from(data));
    },
    // A writable mount needs every handler that changes a file. Each answers as Python's own
    // writable provider in run_conformance.py does.
    mkdir(p) {
      throw Object.assign(new Error(p), { code: "EEXIST" });
    },
    remove(p) {
      const k = p.replace(/^\/+/, "");
      if (!store.delete(k)) throw Object.assign(new Error(p), { code: "ENOENT" });
    },
    rmdir(p) {
      throw Object.assign(new Error(p), { code: "ENOENT" });
    },
    rename(oldPath, newPath) {
      const o = oldPath.replace(/^\/+/, "");
      if (!store.has(o)) throw Object.assign(new Error(oldPath), { code: "ENOENT" });
      store.set(newPath.replace(/^\/+/, ""), store.get(o));
      store.delete(o);
    },
  };
  return { mount: new Mount(handlers, sandboxPath, { writable: true }), store };
}

function snapshotDirB64(dir) {
  const out = {};
  for (const name of fs.readdirSync(dir).sort()) {
    const full = path.join(dir, name);
    if (fs.statSync(full).isFile()) {
      out[name] = fs.readFileSync(full).toString("base64");
    }
  }
  return out;
}

/** The row of a case the host refused before the guest started. */
function refusedRow(id) {
  return {
    id,
    exit_code: null,
    stopped: null,
    stdout_b64: "",
    stderr_b64: "",
    fuel_used: null,
    output_truncated: false,
    fs_after: {},
    refused: true,
  };
}

const suite = JSON.parse(fs.readFileSync(casesPath, "utf8"));
const tag = typeof Bun !== "undefined" ? "bun" : "node";
const storeDir = path.join(wasmDir, `${tag}-store`);
const wv = new Wasiverse({ store: storeDir, disableCache: true });

const results = [];
for (const c of suite.cases) {
  const stem = path.basename(c.fixture, ".wat");
  const wasm = fs.readFileSync(path.join(wasmDir, `${stem}.wasm`));
  const argv = c.args && c.args.length > 0 ? c.args : [c.id];
  const opts = {
    env: c.env || {},
    stdin: c.stdin_b64 ? Buffer.from(c.stdin_b64, "base64") : Buffer.alloc(0),
    maxFuel: c.max_fuel !== undefined ? c.max_fuel : null,
  };
  if (c.max_memory_bytes !== undefined) opts.maxMemoryBytes = c.max_memory_bytes;
  if (c.max_output_bytes !== undefined) opts.maxOutputBytes = c.max_output_bytes;
  if (c.output_keep !== undefined) opts.outputKeep = c.output_keep;
  if (c.max_file_calls !== undefined) opts.maxFileCalls = c.max_file_calls;
  if (c.cwd !== undefined) opts.cwd = c.cwd;
  if (c.max_host_call_bytes !== undefined) opts.maxHostCallBytes = c.max_host_call_bytes;
  const streamed = [];
  if (c.stream_output) {
    opts.onOutput = (chunk) => {
      streamed.push(Buffer.from(chunk.data));
    };
  }

  if (c.determinism?.preset) {
    opts.determinism = deterministic(Buffer.from(c.determinism.preset, "hex"));
  } else if (c.determinism) {
    const clock = Boolean(c.determinism.virtual_clock);
    opts.determinism = {
      seed: c.determinism.seed_hex ? Buffer.from(c.determinism.seed_hex, "hex") : null,
      realtimeStartNs: clock ? c.determinism.realtime_start_ns : null,
      monotonicStartNs: clock ? c.determinism.monotonic_start_ns : null,
      tickPerCallNs: c.determinism.tick_per_call_ns ?? 1000,
      advanceOnPollSleep: true,
    };
  }

  let writableStore = null;
  if (c.mounts && c.mounts.length > 0) {
    opts.mounts = [];
    for (const m of c.mounts) {
      if (m.writable) {
        const { mount, store } = makeWritableMount(m.files, m.guest_path);
        if (!writableStore) writableStore = store;
        opts.mounts.push(mount);
      } else {
        const files = {};
        for (const [rel, b64] of Object.entries(m.files || {})) {
          files[rel] = Buffer.from(b64, "base64");
        }
        opts.mounts.push(new Mount(new MemorySource(files), m.guest_path));
      }
    }
  }

  const grantDirs = [];
  if (c.grants && c.grants.length > 0) {
    opts.grants = [];
    for (let idx = 0; idx < c.grants.length; idx += 1) {
      const g = c.grants[idx];
      const gdir = path.join(wasmDir, `${tag}-grant-${c.id}-${idx}`);
      fs.mkdirSync(gdir, { recursive: true });
      for (const [rel, b64] of Object.entries(g.files || {})) {
        fs.writeFileSync(path.join(gdir, rel), Buffer.from(b64, "base64"));
      }
      opts.grants.push({
        hostPath: gdir,
        sandboxPath: g.guest_path,
        writable: Boolean(g.writable),
      });
      grantDirs.push(gdir);
    }
  }

  if (c.host_door && c.host_door.enabled) {
    opts.onHostCall =
      c.host_door.mode === "prefix_pong"
        ? (frame) => Buffer.concat([Buffer.from("pong:"), frame])
        : () => null;
  }
  if (c.tools) {
    opts.tools = namedTools();
    if (c.gate) opts.gate = namedGate(c.gate);
    if (c.max_tool_requests !== undefined) opts.maxToolRequests = c.max_tool_requests;
    if (c.max_tool_request_bytes !== undefined) {
      opts.maxToolRequestBytes = c.max_tool_request_bytes;
    }
  }
  if (c.pre_cancel) {
    const ac = new AbortController();
    ac.abort();
    opts.signal = ac.signal;
  }
  let res;
  try {
    res = await wv.runWasmAsync(wasm, argv, opts);
  } catch (err) {
    const refusal = ["ERR_WASIVERSE_INVALID", "ERR_WASIVERSE_INVALID_GRANT"];
    if (err && refusal.includes(err.code) && c.expected && c.expected.refused) {
      results.push(refusedRow(c.id));
      continue;
    }
    throw err;
  }

  let fsAfter = {};
  if (grantDirs.length > 0) {
    fsAfter = snapshotDirB64(grantDirs[0]);
  } else if (writableStore) {
    for (const k of Array.from(writableStore.keys()).sort()) {
      fsAfter[k] = writableStore.get(k).toString("base64");
    }
  }

  const row = {
    id: c.id,
    exit_code: res.exitCode,
    stopped: res.stopped,
    stdout_b64: res.stdout.toString("base64"),
    stderr_b64: res.stderr.toString("base64"),
    fuel_used: res.fuelUsed,
    output_truncated: res.truncated.length > 0,
    fs_after: fsAfter,
  };
  if (c.tools) row.tools_record = res.tools ? recordRow(res.tools) : null;
  if (c.stream_output) row.streamed_b64 = Buffer.concat(streamed).toString("base64");
  results.push(row);
}

console.log(JSON.stringify(results, null, 2));
