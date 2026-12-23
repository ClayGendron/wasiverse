// Wasiverse JS/TS sandbox runtime bootstrap (QuickJS-ng 0.18.0 + OXC + SQLite 3.55.0).
(function initWasiverseJs(G) {
  "use strict";

  // 1. Reseed Math.random() from WASI random_get at run() entry for deterministic replay. A session
  // started from a snapshot seeds it again, so two sessions from one snapshot draw apart.
  // One function, whose state a new seed replaces in place: a reference to Math.random kept
  // before a snapshot draws from the new seed too.
  let s0 = 0;
  let s1 = 0;
  let s2 = 0;
  let s3 = 0;
  function seedMathRandom() {
    const seed = G.__wasi_random_bytes(16);
    const dv = new DataView(seed.buffer, seed.byteOffset, seed.byteLength);
    s0 = dv.getUint32(0, true) || 0x9e3779b9;
    s1 = dv.getUint32(4, true) || 0x243f6a88;
    s2 = dv.getUint32(8, true) || 0xb7e15162;
    s3 = dv.getUint32(12, true) || 0x6a09e667;
  }
  function rotl(x, k) {
    return ((x << k) | (x >>> (32 - k))) >>> 0;
  }
  Math.random = function random() {
    const result = Math.imul(rotl(Math.imul(s1, 5) >>> 0, 7), 9) >>> 0;
    const t = (s1 << 9) >>> 0;
    s2 ^= s0;
    s3 ^= s1;
    s1 ^= s2;
    s0 ^= s3;
    s2 ^= t;
    s3 = rotl(s3, 11);
    return result / 4294967296;
  };
  seedMathRandom();

  // 2. UTF-8 TextEncoder / TextDecoder + Base64 atob / btoa
  function utf8Encode(str) {
    const s = String(str);
    const out = [];
    for (let i = 0; i < s.length; i++) {
      let cp = s.codePointAt(i);
      if (cp > 0xffff) i++;
      if (cp < 0x80) {
        out.push(cp);
      } else if (cp < 0x800) {
        out.push(0xc0 | (cp >> 6), 0x80 | (cp & 0x3f));
      } else if (cp < 0x10000) {
        out.push(0xe0 | (cp >> 12), 0x80 | ((cp >> 6) & 0x3f), 0x80 | (cp & 0x3f));
      } else {
        out.push(
          0xf0 | (cp >> 18),
          0x80 | ((cp >> 12) & 0x3f),
          0x80 | ((cp >> 6) & 0x3f),
          0x80 | (cp & 0x3f)
        );
      }
    }
    return new Uint8Array(out);
  }

  function utf8Decode(bytes) {
    const u = bytes instanceof Uint8Array ? bytes : new Uint8Array(bytes);
    let out = "";
    let i = 0;
    while (i < u.length) {
      const b0 = u[i++];
      if (b0 < 0x80) {
        out += String.fromCharCode(b0);
      } else if ((b0 & 0xe0) === 0xc0 && i < u.length) {
        out += String.fromCharCode(((b0 & 0x1f) << 6) | (u[i++] & 0x3f));
      } else if ((b0 & 0xf0) === 0xe0 && i + 1 < u.length) {
        out += String.fromCharCode(((b0 & 0x0f) << 12) | ((u[i++] & 0x3f) << 6) | (u[i++] & 0x3f));
      } else if ((b0 & 0xf8) === 0xf0 && i + 2 < u.length) {
        const cp =
          ((b0 & 0x07) << 18) |
          ((u[i++] & 0x3f) << 12) |
          ((u[i++] & 0x3f) << 6) |
          (u[i++] & 0x3f);
        out += String.fromCodePoint(cp);
      } else {
        out += "\ufffd";
      }
    }
    return out;
  }

  class TextEncoder {
    constructor() {
      this.encoding = "utf-8";
    }
    encode(input = "") {
      return utf8Encode(input);
    }
  }
  class TextDecoder {
    constructor(label = "utf-8") {
      this.encoding = String(label).toLowerCase();
    }
    decode(input) {
      if (!input) return "";
      if (input instanceof ArrayBuffer) return utf8Decode(new Uint8Array(input));
      if (ArrayBuffer.isView(input)) {
        return utf8Decode(new Uint8Array(input.buffer, input.byteOffset, input.byteLength));
      }
      return utf8Decode(input);
    }
  }
  G.TextEncoder = TextEncoder;
  G.TextDecoder = TextDecoder;

  const B64_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  function bytesToBase64(u8) {
    let out = "";
    for (let i = 0; i < u8.length; i += 3) {
      const a = u8[i];
      const b = i + 1 < u8.length ? u8[i + 1] : 0;
      const c = i + 2 < u8.length ? u8[i + 2] : 0;
      const t = (a << 16) | (b << 8) | c;
      out += B64_CHARS[(t >> 18) & 63];
      out += B64_CHARS[(t >> 12) & 63];
      out += i + 1 < u8.length ? B64_CHARS[(t >> 6) & 63] : "=";
      out += i + 2 < u8.length ? B64_CHARS[t & 63] : "=";
    }
    return out;
  }
  function base64ToBytes(str) {
    const clean = String(str).replace(/\s+/g, "");
    const out = [];
    for (let i = 0; i < clean.length; i += 4) {
      const c0 = B64_CHARS.indexOf(clean[i]);
      const c1 = B64_CHARS.indexOf(clean[i + 1]);
      const c2 = clean[i + 2] === "=" ? -1 : B64_CHARS.indexOf(clean[i + 2]);
      const c3 = clean[i + 3] === "=" ? -1 : B64_CHARS.indexOf(clean[i + 3]);
      if (c0 < 0 || c1 < 0) throw new Error("invalid base64");
      const t = (c0 << 18) | (c1 << 12) | ((c2 < 0 ? 0 : c2) << 6) | (c3 < 0 ? 0 : c3);
      out.push((t >> 16) & 0xff);
      if (c2 >= 0) out.push((t >> 8) & 0xff);
      if (c3 >= 0) out.push(t & 0xff);
    }
    return new Uint8Array(out);
  }
  function bytesToHex(u8) {
    let out = "";
    for (let i = 0; i < u8.length; i++) out += u8[i].toString(16).padStart(2, "0");
    return out;
  }
  function hexToBytes(str) {
    const s = String(str);
    const out = new Uint8Array(Math.floor(s.length / 2));
    for (let i = 0; i < out.length; i++) out[i] = parseInt(s.slice(i * 2, i * 2 + 2), 16);
    return out;
  }

  G.btoa = function btoa(s) {
    const raw = String(s);
    const u8 = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) u8[i] = raw.charCodeAt(i) & 0xff;
    return bytesToBase64(u8);
  };
  G.atob = function atob(s) {
    const u8 = base64ToBytes(s);
    let out = "";
    for (let i = 0; i < u8.length; i++) out += String.fromCharCode(u8[i]);
    return out;
  };

  // 3. Node Buffer
  class Buffer extends Uint8Array {
    static isBuffer(x) {
      return x instanceof Buffer;
    }
    static alloc(size, fill = 0) {
      const b = new Buffer(size);
      if (fill) b.fill(typeof fill === "string" ? fill.charCodeAt(0) : fill);
      return b;
    }
    static allocUnsafe(size) {
      return new Buffer(size);
    }
    static from(input, enc = "utf8") {
      if (typeof input === "string") {
        const e = String(enc).toLowerCase();
        if (e === "base64") return new Buffer(base64ToBytes(input));
        if (e === "hex") return new Buffer(hexToBytes(input));
        if (e === "latin1" || e === "binary") {
          const b = new Buffer(input.length);
          for (let i = 0; i < input.length; i++) b[i] = input.charCodeAt(i) & 0xff;
          return b;
        }
        return new Buffer(utf8Encode(input));
      }
      if (input instanceof ArrayBuffer) return new Buffer(new Uint8Array(input));
      if (ArrayBuffer.isView(input)) {
        return new Buffer(new Uint8Array(input.buffer, input.byteOffset, input.byteLength));
      }
      if (Array.isArray(input)) return new Buffer(input);
      throw new TypeError("Unsupported Buffer.from input");
    }
    static concat(list, totalLength) {
      const len = totalLength ?? list.reduce((a, b) => a + b.length, 0);
      const out = new Buffer(len);
      let off = 0;
      for (const item of list) {
        const u = item instanceof Uint8Array ? item : Buffer.from(item);
        const take = Math.min(u.length, len - off);
        out.set(u.subarray(0, take), off);
        off += take;
      }
      return out;
    }
    static byteLength(str, enc = "utf8") {
      return typeof str === "string" ? Buffer.from(str, enc).length : str.byteLength;
    }
    toString(enc = "utf8", start = 0, end = this.length) {
      const slice = this.subarray(start, end);
      const e = String(enc).toLowerCase();
      if (e === "base64") return bytesToBase64(slice);
      if (e === "hex") return bytesToHex(slice);
      if (e === "latin1" || e === "binary") {
        let s = "";
        for (let i = 0; i < slice.length; i++) s += String.fromCharCode(slice[i]);
        return s;
      }
      return utf8Decode(slice);
    }
    equals(other) {
      if (!(other instanceof Uint8Array) || other.length !== this.length) return false;
      for (let i = 0; i < this.length; i++) if (this[i] !== other[i]) return false;
      return true;
    }
  }
  G.Buffer = Buffer;

  // 4. Deep equality & inspection helpers
  function deepEquals(a, b, strict = true) {
    if (Object.is(a, b)) return true;
    if (a === null || b === null || typeof a !== "object" || typeof b !== "object") {
      return strict ? false : a == b;
    }
    if (a instanceof Uint8Array && b instanceof Uint8Array) {
      if (a.length !== b.length) return false;
      for (let i = 0; i < a.length; i++) if (a[i] !== b[i]) return false;
      return true;
    }
    if (a instanceof Date && b instanceof Date) return a.getTime() === b.getTime();
    if (a instanceof RegExp && b instanceof RegExp) return a.source === b.source && a.flags === b.flags;
    if (Array.isArray(a) !== Array.isArray(b)) return false;
    if (Array.isArray(a)) {
      if (a.length !== b.length) return false;
      for (let i = 0; i < a.length; i++) if (!deepEquals(a[i], b[i], strict)) return false;
      return true;
    }
    const ka = Object.keys(a);
    const kb = Object.keys(b);
    if (ka.length !== kb.length) return false;
    for (const k of ka) {
      if (!Object.prototype.hasOwnProperty.call(b, k)) return false;
      if (!deepEquals(a[k], b[k], strict)) return false;
    }
    return true;
  }

  function inspectVal(v, seen = new WeakSet()) {
    if (v === null) return "null";
    if (v === undefined) return "undefined";
    const t = typeof v;
    if (t === "string") return v;
    if (t === "bigint") return `${v}n`;
    if (t !== "object") return String(v);
    if (v instanceof Error) return v.stack || `${v.name}: ${v.message}`;
    if (v instanceof Uint8Array) return `Uint8Array(${v.length}) [ ${Array.from(v.subarray(0, 16)).join(", ")} ]`;
    if (seen.has(v)) return "[Circular]";
    seen.add(v);
    if (Array.isArray(v)) {
      return `[ ${v.map((x) => (typeof x === "string" ? JSON.stringify(x) : inspectVal(x, seen))).join(", ")} ]`;
    }
    const entries = Object.keys(v).map(
      (k) => `${k}: ${typeof v[k] === "string" ? JSON.stringify(v[k]) : inspectVal(v[k], seen)}`
    );
    return `{ ${entries.join(", ")} }`;
  }

  G.structuredClone = function structuredClone(val) {
    if (val === null || typeof val !== "object") return val;
    if (val instanceof Uint8Array) return new Uint8Array(val);
    if (val instanceof Date) return new Date(val.getTime());
    if (val instanceof RegExp) return new RegExp(val.source, val.flags);
    if (Array.isArray(val)) return val.map((x) => structuredClone(x));
    const out = {};
    for (const k of Object.keys(val)) out[k] = structuredClone(val[k]);
    return out;
  };

  // 5. Console, performance, crypto, URL, queueMicrotask, zero-Asyncify timers
  function formatArgs(args) {
    return args.map((a) => (typeof a === "string" ? a : inspectVal(a))).join(" ");
  }
  // Each returns undefined, as Node's do, so a turn that ends with one prints nothing more.
  G.console = {
    log: (...a) => void G.__io_write(1, formatArgs(a) + "\n"),
    info: (...a) => void G.__io_write(1, formatArgs(a) + "\n"),
    debug: (...a) => void G.__io_write(1, formatArgs(a) + "\n"),
    dir: (v) => void G.__io_write(1, inspectVal(v) + "\n"),
    warn: (...a) => void G.__io_write(2, formatArgs(a) + "\n"),
    error: (...a) => void G.__io_write(2, formatArgs(a) + "\n"),
  };

  const t0 = Number(G.__wasi_mono_ns()) / 1e6;
  G.performance = {
    now: () => Number(G.__wasi_mono_ns()) / 1e6 - t0,
    timeOrigin: G.__wasi_now_ms(),
  };
  // A session started from a snapshot: performance.now() goes on from the snapshot's last reading,
  // and timeOrigin moves so that timeOrigin plus now() is the time of day.
  function resumeClock() {
    G.performance.timeOrigin = G.__wasi_now_ms() - G.performance.now();
  }

  G.crypto = {
    getRandomValues(typedArray) {
      const bytes = G.__wasi_random_bytes(typedArray.byteLength);
      new Uint8Array(typedArray.buffer, typedArray.byteOffset, typedArray.byteLength).set(bytes);
      return typedArray;
    },
    randomUUID() {
      const b = G.__wasi_random_bytes(16);
      b[6] = (b[6] & 0x0f) | 0x40;
      b[8] = (b[8] & 0x3f) | 0x80;
      const h = bytesToHex(b);
      return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
    },
  };

  G.queueMicrotask = (fn) => Promise.resolve().then(fn);

  let nextTimerId = 1;
  const timers = new Map();
  G.setTimeout = function setTimeout(fn, delay = 0, ...args) {
    const id = nextTimerId++;
    const nowMs = Number(G.__wasi_mono_ns()) / 1e6;
    timers.set(id, { fn, args, due: nowMs + Math.max(0, Number(delay) || 0) });
    return id;
  };
  G.clearTimeout = function clearTimeout(id) {
    timers.delete(id);
  };
  G.setImmediate = function setImmediate(fn, ...args) {
    return G.setTimeout(fn, 0, ...args);
  };
  G.clearImmediate = G.clearTimeout;

  // Runs the timer that falls due first, waiting for it. Returns whether one ran, so the caller
  // runs the jobs its callback queued before it looks for the next timer.
  Object.defineProperty(G, "__wasiverse_pending_timers", { value: () => timers.size });
  G.__step_timers = function __step_timers() {
    if (timers.size === 0) return false;
    let earliestId = null;
    let earliestDue = Infinity;
    for (const [id, t] of timers.entries()) {
      if (t.due < earliestDue) {
        earliestDue = t.due;
        earliestId = id;
      }
    }
    if (earliestId === null) return false;
    const nowMs = Number(G.__wasi_mono_ns()) / 1e6;
    if (earliestDue > nowMs) {
      G.__wasi_sleep_ms(earliestDue - nowMs);
    }
    const entry = timers.get(earliestId);
    timers.delete(earliestId);
    if (entry) entry.fn(...entry.args);
    return true;
  };

  G.fetch = function fetch() {
    return Promise.reject(new Error("fetch/network is not available in the sandbox"));
  };

  // URL & URLSearchParams
  class URLSearchParams {
    constructor(init = "") {
      this._entries = [];
      if (typeof init === "string") {
        const s = init.startsWith("?") ? init.slice(1) : init;
        if (s) {
          for (const part of s.split("&")) {
            const eq = part.indexOf("=");
            const k = decodeURIComponent((eq >= 0 ? part.slice(0, eq) : part).replace(/\+/g, " "));
            const v = eq >= 0 ? decodeURIComponent(part.slice(eq + 1).replace(/\+/g, " ")) : "";
            this._entries.push([k, v]);
          }
        }
      } else if (init && typeof init === "object") {
        for (const [k, v] of Object.entries(init)) this._entries.push([String(k), String(v)]);
      }
    }
    get(k) {
      const f = this._entries.find((e) => e[0] === k);
      return f ? f[1] : null;
    }
    getAll(k) {
      return this._entries.filter((e) => e[0] === k).map((e) => e[1]);
    }
    has(k) {
      return this._entries.some((e) => e[0] === k);
    }
    set(k, v) {
      this._entries = this._entries.filter((e) => e[0] !== k);
      this._entries.push([String(k), String(v)]);
    }
    append(k, v) {
      this._entries.push([String(k), String(v)]);
    }
    delete(k) {
      this._entries = this._entries.filter((e) => e[0] !== k);
    }
    entries() {
      return this._entries[Symbol.iterator]();
    }
    [Symbol.iterator]() {
      return this.entries();
    }
    toString() {
      return this._entries
        .map(([k, v]) => `${encodeURIComponent(k)}=${encodeURIComponent(v)}`)
        .join("&");
    }
  }
  class URL {
    constructor(raw, base) {
      let full = String(raw);
      if (base && !/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(full)) {
        const b = new URL(base);
        const dir = b.pathname.replace(/\/[^/]*$/, "/");
        full = `${b.protocol}//${b.host}${full.startsWith("/") ? full : dir + full}`;
      }
      const m = /^([a-zA-Z][a-zA-Z0-9+.-]*:)\/\/([^/?#]*)([^?#]*)(\?[^#]*)?(#.*)?$/.exec(full);
      if (!m) throw new TypeError(`Invalid URL: ${raw}`);
      this.protocol = m[1];
      this.host = m[2];
      const colon = this.host.lastIndexOf(":");
      this.hostname = colon >= 0 ? this.host.slice(0, colon) : this.host;
      this.port = colon >= 0 ? this.host.slice(colon + 1) : "";
      this.origin = `${this.protocol}//${this.host}`;
      this.pathname = m[3] || "/";
      this.search = m[4] || "";
      this.hash = m[5] || "";
      this.searchParams = new URLSearchParams(this.search);
    }
    get href() {
      const qs = this.searchParams.toString();
      const s = qs ? `?${qs}` : "";
      return `${this.protocol}//${this.host}${this.pathname}${s}${this.hash}`;
    }
    toString() {
      return this.href;
    }
  }
  G.URL = URL;
  G.URLSearchParams = URLSearchParams;

  // 6. node:path
  function normPath(p) {
    const isAbs = p.startsWith("/");
    const parts = p.split("/");
    const stack = [];
    for (const seg of parts) {
      if (!seg || seg === ".") continue;
      if (seg === "..") {
        if (stack.length && stack[stack.length - 1] !== "..") stack.pop();
        else if (!isAbs) stack.push("..");
      } else {
        stack.push(seg);
      }
    }
    const joined = stack.join("/");
    return isAbs ? `/${joined}` : joined || ".";
  }
  const nodePath = {
    sep: "/",
    delimiter: ":",
    normalize: normPath,
    isAbsolute: (p) => String(p).startsWith("/"),
    join: (...segs) => normPath(segs.filter((s) => s !== "").join("/") || "."),
    resolve: (...segs) => {
      let cur = G.__proc_cwd();
      for (const s of segs) {
        if (!s) continue;
        cur = s.startsWith("/") ? s : `${cur}/${s}`;
      }
      return normPath(cur);
    },
    dirname: (p) => {
      const n = String(p).replace(/\/+$/, "");
      const idx = n.lastIndexOf("/");
      if (idx < 0) return ".";
      return idx === 0 ? "/" : n.slice(0, idx);
    },
    basename: (p, ext) => {
      const n = String(p).replace(/\/+$/, "");
      const base = n.slice(n.lastIndexOf("/") + 1);
      return ext && base.endsWith(ext) ? base.slice(0, -ext.length) : base;
    },
    extname: (p) => {
      const b = nodePath.basename(p);
      const idx = b.lastIndexOf(".");
      return idx > 0 ? b.slice(idx) : "";
    },
    parse: (p) => {
      const dir = nodePath.dirname(p);
      const base = nodePath.basename(p);
      const ext = nodePath.extname(base);
      return { root: p.startsWith("/") ? "/" : "", dir, base, ext, name: base.slice(0, base.length - ext.length) };
    },
    format: (obj) => nodePath.join(obj.dir || obj.root || "", obj.base || `${obj.name || ""}${obj.ext || ""}`),
    relative: (from, to) => {
      const a = nodePath.resolve(from).split("/").filter(Boolean);
      const b = nodePath.resolve(to).split("/").filter(Boolean);
      let i = 0;
      while (i < a.length && i < b.length && a[i] === b[i]) i++;
      return [...Array(a.length - i).fill(".."), ...b.slice(i)].join("/") || ".";
    },
  };
  nodePath.posix = nodePath;

  // 7. node:fs
  function makeStatObj(raw) {
    return {
      size: raw.size,
      mtimeMs: raw.mtimeMs,
      mtime: new Date(raw.mtimeMs),
      isFile: () => Boolean(raw.isFile),
      isDirectory: () => Boolean(raw.isDirectory),
      isSymbolicLink: () => Boolean(raw.isSymbolicLink),
    };
  }
  function mkdirRecursive(p) {
    const abs = nodePath.normalize(p);
    const parts = abs.split("/").filter(Boolean);
    let cur = abs.startsWith("/") ? "" : ".";
    for (const seg of parts) {
      cur = `${cur}/${seg}`;
      try {
        G.__fs_stat(cur, false);
      } catch {
        G.__fs_mkdir(cur);
      }
    }
  }
  // Descriptor 0 and /dev/stdin name standard input, as they do in Node.
  const isStdin = (p) => p === 0 || p === "/dev/stdin";
  const nodeFs = {
    readFileSync(p, opts) {
      const bytes = Buffer.from(isStdin(p) ? G.__read_stdin() : G.__fs_read(String(p)));
      const enc = typeof opts === "string" ? opts : opts && opts.encoding;
      return enc ? bytes.toString(enc) : bytes;
    },
    readSync(fd, buffer, offset, length) {
      if (fd !== 0) {
        const e = new Error("EBADF: bad file descriptor, read");
        e.code = "EBADF";
        e.syscall = "read";
        throw e;
      }
      if (offset !== null && typeof offset === "object") {
        length = offset.length;
        offset = offset.offset;
      }
      const at = offset == null ? 0 : offset;
      const want = length == null ? buffer.byteLength - at : length;
      const got = G.__read_stdin_some(want);
      new Uint8Array(buffer.buffer, buffer.byteOffset, buffer.byteLength).set(got, at);
      return got.length;
    },
    writeFileSync(p, data) {
      G.__fs_write(String(p), typeof data === "string" ? data : Buffer.from(data), false);
    },
    appendFileSync(p, data) {
      G.__fs_write(String(p), typeof data === "string" ? data : Buffer.from(data), true);
    },
    existsSync(p) {
      try {
        G.__fs_stat(String(p), false);
        return true;
      } catch {
        return false;
      }
    },
    statSync: (p) => makeStatObj(G.__fs_stat(String(p), false)),
    lstatSync: (p) => makeStatObj(G.__fs_stat(String(p), true)),
    readdirSync: (p) => G.__fs_readdir(String(p)),
    mkdirSync(p, opts) {
      if (opts && opts.recursive) mkdirRecursive(String(p));
      else G.__fs_mkdir(String(p));
    },
    unlinkSync: (p) => G.__fs_unlink(String(p)),
    rmdirSync: (p) => G.__fs_rmdir(String(p)),
    renameSync: (a, b) => G.__fs_rename(String(a), String(b)),
    copyFileSync: (a, b) => nodeFs.writeFileSync(b, nodeFs.readFileSync(a)),
    rmSync(p, opts) {
      const target = String(p);
      let st;
      try {
        st = nodeFs.lstatSync(target);
      } catch (e) {
        if (opts && opts.force) return;
        throw e;
      }
      if (st.isDirectory()) {
        if (opts && opts.recursive) {
          for (const name of nodeFs.readdirSync(target)) {
            nodeFs.rmSync(nodePath.join(target, name), opts);
          }
        }
        G.__fs_rmdir(target);
      } else {
        G.__fs_unlink(target);
      }
    },
  };
  nodeFs.promises = {
    readFile: async (p, o) => nodeFs.readFileSync(p, o),
    writeFile: async (p, d) => nodeFs.writeFileSync(p, d),
    appendFile: async (p, d) => nodeFs.appendFileSync(p, d),
    stat: async (p) => nodeFs.statSync(p),
    lstat: async (p) => nodeFs.lstatSync(p),
    readdir: async (p) => nodeFs.readdirSync(p),
    mkdir: async (p, o) => nodeFs.mkdirSync(p, o),
    unlink: async (p) => nodeFs.unlinkSync(p),
    rmdir: async (p) => nodeFs.rmdirSync(p),
    rename: async (a, b) => nodeFs.renameSync(a, b),
    rm: async (p, o) => nodeFs.rmSync(p, o),
  };

  // 8. node:crypto, node:zlib, node:assert, node:events, node:util, node:url, node:querystring, node:os
  function algId(name, isHmac) {
    const n = String(name).toLowerCase().replace(/[^a-z0-9]/g, "");
    if (isHmac) {
      if (n === "sha256") return 3;
      if (n === "sha512") return 4;
      throw new Error(`Unsupported HMAC algorithm: ${name}`);
    }
    if (n === "md5") return 0;
    if (n === "sha256") return 1;
    if (n === "sha512") return 2;
    throw new Error(`Unsupported hash algorithm: ${name}`);
  }
  class Hasher {
    constructor(alg, key = null) {
      this._alg = algId(alg, key !== null);
      this._key = key === null ? null : Buffer.from(key);
      this._chunks = [];
    }
    update(data, enc = "utf8") {
      this._chunks.push(typeof data === "string" ? Buffer.from(data, enc) : Buffer.from(data));
      return this;
    }
    digest(enc) {
      const joined = Buffer.concat(this._chunks);
      const out = Buffer.from(G.__crypto_hash(this._alg, this._key, joined));
      return enc ? out.toString(enc) : out;
    }
  }
  const nodeCrypto = {
    createHash: (alg) => new Hasher(alg, null),
    createHmac: (alg, key) => new Hasher(alg, key),
    randomBytes: (n) => Buffer.from(G.__wasi_random_bytes(n)),
    randomUUID: () => G.crypto.randomUUID(),
    getRandomValues: (a) => G.crypto.getRandomValues(a),
    timingSafeEqual(a, b) {
      if (a.length !== b.length) throw new RangeError("Input buffers must have the same byte length");
      let diff = 0;
      for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
      return diff === 0;
    },
  };

  const nodeZlib = {
    gzipSync: (d) => Buffer.from(G.__zlib_op(0, typeof d === "string" ? Buffer.from(d) : d)),
    gunzipSync: (d) => Buffer.from(G.__zlib_op(1, d)),
    deflateSync: (d) => Buffer.from(G.__zlib_op(2, typeof d === "string" ? Buffer.from(d) : d)),
    inflateSync: (d) => Buffer.from(G.__zlib_op(3, d)),
  };

  function assertFn(cond, msg = "Assertion failed") {
    if (!cond) throw new Error(msg);
  }
  assertFn.ok = assertFn;
  assertFn.strictEqual = (a, b, m) => {
    if (!Object.is(a, b)) throw new Error(m || `Expected ${inspectVal(a)} === ${inspectVal(b)}`);
  };
  assertFn.notStrictEqual = (a, b, m) => {
    if (Object.is(a, b)) throw new Error(m || `Expected ${inspectVal(a)} !== ${inspectVal(b)}`);
  };
  assertFn.equal = (a, b, m) => {
    if (a != b) throw new Error(m || `Expected ${a} == ${b}`);
  };
  assertFn.deepStrictEqual = (a, b, m) => {
    if (!deepEquals(a, b, true)) throw new Error(m || `Expected ${inspectVal(a)} deepStrictEqual ${inspectVal(b)}`);
  };
  assertFn.deepEqual = (a, b, m) => {
    if (!deepEquals(a, b, false)) throw new Error(m || `Expected ${inspectVal(a)} deepEqual ${inspectVal(b)}`);
  };
  assertFn.throws = (fn, match) => {
    let threw = false;
    let err;
    try {
      fn();
    } catch (e) {
      threw = true;
      err = e;
    }
    if (!threw) throw new Error("Missing expected exception");
    if (match instanceof RegExp && !match.test(String(err && err.message || err))) {
      throw new Error(`Error '${err}' did not match ${match}`);
    }
  };
  assertFn.rejects = async (p, match) => {
    let threw = false;
    let err;
    try {
      await (typeof p === "function" ? p() : p);
    } catch (e) {
      threw = true;
      err = e;
    }
    if (!threw) throw new Error("Missing expected rejection");
    if (match instanceof RegExp && !match.test(String(err && err.message || err))) {
      throw new Error(`Rejection '${err}' did not match ${match}`);
    }
  };
  assertFn.match = (s, re, m) => {
    if (!re.test(String(s))) throw new Error(m || `${s} did not match ${re}`);
  };
  assertFn.fail = (m) => {
    throw new Error(m || "Failed");
  };
  assertFn.strict = assertFn;

  class EventEmitter {
    constructor() {
      this._events = new Map();
    }
    on(ev, fn) {
      if (!this._events.has(ev)) this._events.set(ev, []);
      this._events.get(ev).push(fn);
      return this;
    }
    addListener(ev, fn) {
      return this.on(ev, fn);
    }
    once(ev, fn) {
      const wrap = (...a) => {
        this.off(ev, wrap);
        fn(...a);
      };
      return this.on(ev, wrap);
    }
    off(ev, fn) {
      const list = this._events.get(ev);
      if (list) this._events.set(ev, list.filter((x) => x !== fn));
      return this;
    }
    removeListener(ev, fn) {
      return this.off(ev, fn);
    }
    emit(ev, ...args) {
      const list = this._events.get(ev);
      if (!list || list.length === 0) return false;
      for (const fn of list.slice()) fn(...args);
      return true;
    }
    listeners(ev) {
      return (this._events.get(ev) || []).slice();
    }
  }

  const nodeUtil = {
    inspect: (v) => inspectVal(v),
    isDeepStrictEqual: (a, b) => deepEquals(a, b, true),
    TextEncoder,
    TextDecoder,
    format: (fmt, ...args) => {
      if (typeof fmt !== "string") return formatArgs([fmt, ...args]);
      let idx = 0;
      const s = fmt.replace(/%[sdifjoO%]/g, (tok) => {
        if (tok === "%%") return "%";
        if (idx >= args.length) return tok;
        const v = args[idx++];
        if (tok === "%j") return JSON.stringify(v);
        if (tok === "%d" || tok === "%i") return String(parseInt(v, 10));
        if (tok === "%f") return String(Number(v));
        return typeof v === "string" ? v : inspectVal(v);
      });
      return idx < args.length ? `${s} ${formatArgs(args.slice(idx))}` : s;
    },
    promisify: (fn) => (...args) =>
      new Promise((resolve, reject) => fn(...args, (err, res) => (err ? reject(err) : resolve(res)))),
  };

  const nodeUrl = {
    URL,
    URLSearchParams,
    fileURLToPath: (u) => new URL(u).pathname,
    pathToFileURL: (p) => new URL(`file://${nodePath.resolve(p)}`),
  };

  const nodeQs = {
    parse(str) {
      const out = {};
      for (const [k, v] of new URLSearchParams(str).entries()) {
        if (k in out) out[k] = Array.isArray(out[k]) ? [...out[k], v] : [out[k], v];
        else out[k] = v;
      }
      return out;
    },
    stringify: (obj) => new URLSearchParams(obj).toString(),
    escape: encodeURIComponent,
    unescape: decodeURIComponent,
  };

  const nodeOs = {
    EOL: "\n",
    platform: () => "wasi",
    arch: () => "wasm32",
    endianness: () => "LE",
    tmpdir: () => "/tmp",
    homedir: () => G.process.env.HOME || "/",
    cpus: () => [{ model: "wasm32-wasip1", speed: 0 }],
  };

  // 9. process global
  // The 'exit' event runs once: when a run ends, at process.exit in a run, and when a session
  // closes. In a session, process.exit ends the turn and the session's close runs the handlers.
  const procEvents = new EventEmitter();
  let exitEmitted = false;
  function emitExit(code) {
    if (exitEmitted) return;
    exitEmitted = true;
    procEvents.emit("exit", code);
  }
  G.__wasiverse_emit_exit = emitExit;
  const proc = {
    argv: G.__raw_argv.slice(),
    env: G.__proc_env(),
    cwd: () => G.__proc_cwd(),
    chdir: (d) => G.__proc_chdir(String(d)),
    exit: (c = 0) => {
      if (!G.__wasiverse_session) emitExit(c);
      G.__proc_exit(c);
    },
    on(ev, fn) {
      procEvents.on(ev, fn);
      return proc;
    },
    addListener(ev, fn) {
      return proc.on(ev, fn);
    },
    once(ev, fn) {
      procEvents.once(ev, fn);
      return proc;
    },
    off(ev, fn) {
      procEvents.off(ev, fn);
      return proc;
    },
    removeListener(ev, fn) {
      return proc.off(ev, fn);
    },
    emit: (ev, ...args) => procEvents.emit(ev, ...args),
    listeners: (ev) => procEvents.listeners(ev),
    platform: "wasi",
    arch: "wasm32",
    version: "v0.1.0-wasiverse",
    versions: { wasiverse: "0.1.0", quickjs: "0.18.0" },
    hrtime: Object.assign(() => [0, 0], { bigint: () => G.__wasi_mono_ns() }),
    stdout: { write: (d) => (G.__io_write(1, d), true) },
    stderr: { write: (d) => (G.__io_write(2, d), true) },
    stdin: { readAllSync: () => Buffer.from(G.__read_stdin()) },
  };
  // process.exitCode is the bootstrap's own record. The end of a run or a turn reads the record,
  // so no code of the program's runs there.
  let exitCodeValue = 0;
  Object.defineProperty(proc, "exitCode", {
    get: () => exitCodeValue,
    set: (v) => {
      exitCodeValue = v;
    },
    enumerable: true,
  });
  Object.defineProperty(G, "__wasiverse_exit_code", {
    value: () => (typeof exitCodeValue === "number" ? exitCodeValue : 0),
  });
  G.process = proc;

  // 10. bun:sqlite, bun:test, wasiverse:host, and Bun global
  class Database {
    constructor(filename = ":memory:", opts) {
      const ro = Boolean(opts && (opts === true || opts.readonly));
      this._id = G.__sqlite_open(String(filename), ro);
    }
    exec(sql) {
      G.__sqlite_exec(this._id, String(sql));
    }
    run(sql, ...params) {
      const r = G.__sqlite_query(this._id, String(sql), params);
      return { changes: r.changes, lastInsertRowid: r.lastInsertRowid };
    }
    query(sql) {
      const id = this._id;
      const q = String(sql);
      return {
        all: (...params) => G.__sqlite_query(id, q, params).rows,
        get: (...params) => G.__sqlite_query(id, q, params).rows[0] ?? null,
        run: (...params) => {
          const r = G.__sqlite_query(id, q, params);
          return { changes: r.changes, lastInsertRowid: r.lastInsertRowid };
        },
        values: (...params) => G.__sqlite_query(id, q, params).rows.map((row) => Object.values(row)),
      };
    }
    prepare(sql) {
      return this.query(sql);
    }
    close() {
      G.__sqlite_close(this._id);
    }
  }
  const bunSqlite = { Database, default: Database };

  // bun:test
  const registeredTests = [];
  let suitePrefix = "";
  function makeExpect(actual) {
    const check = (cond, msg) => {
      if (!cond) throw new Error(msg);
    };
    const matchers = (neg) => ({
      toBe: (exp) => check(neg ? !Object.is(actual, exp) : Object.is(actual, exp), `Expected ${inspectVal(actual)} ${neg ? "not " : ""}toBe ${inspectVal(exp)}`),
      toEqual: (exp) => check(neg ? !deepEquals(actual, exp, true) : deepEquals(actual, exp, true), `Expected ${inspectVal(actual)} ${neg ? "not " : ""}toEqual ${inspectVal(exp)}`),
      toBeTruthy: () => check(neg ? !actual : Boolean(actual), `Expected ${inspectVal(actual)} ${neg ? "not " : ""}to be truthy`),
      toBeFalsy: () => check(neg ? Boolean(actual) : !actual, `Expected ${inspectVal(actual)} ${neg ? "not " : ""}to be falsy`),
      toContain: (item) => {
        const has = typeof actual === "string" || Array.isArray(actual) ? actual.includes(item) : false;
        check(neg ? !has : has, `Expected ${inspectVal(actual)} ${neg ? "not " : ""}to contain ${inspectVal(item)}`);
      },
      toHaveLength: (n) => check(neg ? actual.length !== n : actual.length === n, `Expected length ${actual.length} ${neg ? "!= " : "== "}${n}`),
      toThrow: (re) => {
        let threw = false;
        let err;
        try {
          actual();
        } catch (e) {
          threw = true;
          err = e;
        }
        if (neg) check(!threw, `Expected function not to throw, got ${err}`);
        else {
          check(threw, "Expected function to throw");
          if (re instanceof RegExp) check(re.test(String(err && err.message || err)), `Error '${err}' did not match ${re}`);
        }
      },
    });
    const api = matchers(false);
    api.not = matchers(true);
    return api;
  }
  const beforeEachHooks = [];
  const afterEachHooks = [];
  const beforeAllHooks = [];
  const afterAllHooks = [];
  function addTest(name, fn) {
    registeredTests.push({ name: suitePrefix ? `${suitePrefix} > ${name}` : name, fn });
  }
  const bunTest = {
    describe(name, fn) {
      const prev = suitePrefix;
      suitePrefix = prev ? `${prev} > ${name}` : name;
      try {
        fn();
      } finally {
        suitePrefix = prev;
      }
    },
    test: addTest,
    it: addTest,
    expect: makeExpect,
    beforeEach: (fn) => { if (typeof fn === "function") beforeEachHooks.push(fn); },
    afterEach: (fn) => { if (typeof fn === "function") afterEachHooks.push(fn); },
    beforeAll: (fn) => { if (typeof fn === "function") beforeAllHooks.push(fn); },
    afterAll: (fn) => { if (typeof fn === "function") afterAllHooks.push(fn); },
  };

  // Named tools: the host's tools as functions, over the tool protocol (version 1) on the door. The
  // first use sends one `list` frame; each tool is then a function that takes its arguments as one
  // object, sends one `call` frame, and returns the decoded value or throws the class of its kind.
  class ToolError extends Error {
    constructor(message, kind = "tool_error") {
      super(message);
      this.name = new.target.name;
      this.kind = kind;
    }
  }
  class ToolProtocolError extends ToolError {}
  class ToolArgumentError extends ToolError {}
  class ToolDenied extends ToolError {}
  class ToolTimeout extends ToolError {}
  class ToolCancelled extends ToolError {}
  class ToolTooLarge extends ToolError {}
  class ToolBudgetExceeded extends ToolError {}
  const TOOL_CLASS = {
    protocol: ToolProtocolError,
    unknown_tool: ToolArgumentError,
    invalid_arguments: ToolArgumentError,
    denied: ToolDenied,
    tool_error: ToolError,
    timeout: ToolTimeout,
    cancelled: ToolCancelled,
    too_large: ToolTooLarge,
    budget_exceeded: ToolBudgetExceeded,
  };
  const TOOL_PROTOCOL = 1;
  const TOOL_NESTING = 62; // the most a call's arguments may nest: the frame, with its envelope, nests 64
  const TOOL_NAME = /^[A-Za-z][A-Za-z0-9_]{0,63}$/;
  const LONE_SURROGATE = /[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]/;
  let toolFrame = 0;
  let toolCache = null;

  class NotProtocol extends Error {}
  class NoDoor extends Error {}

  function toolBytes(value) {
    if (value instanceof ArrayBuffer) return new Uint8Array(value);
    if (ArrayBuffer.isView(value)) return new Uint8Array(value.buffer, value.byteOffset, value.byteLength);
    return null;
  }

  // An argument in the protocol's JSON form, within the frame rules' bounds, so a value the host
  // would refuse as `protocol` is refused here, with no frame.
  function toolEncode(value, where, depth) {
    if (typeof value === "string") {
      if (LONE_SURROGATE.test(value)) {
        throw new ToolArgumentError(`${where} holds a lone surrogate, which is not UTF-8`, "invalid_arguments");
      }
      return value;
    }
    if (value === null || typeof value === "boolean") return value;
    if (typeof value === "number") {
      if (!Number.isFinite(value)) {
        throw new ToolArgumentError(`${where} is ${value}; only finite numbers cross`, "invalid_arguments");
      }
      return value;
    }
    if (typeof value === "bigint") {
      if (value > Number.MAX_SAFE_INTEGER || value < Number.MIN_SAFE_INTEGER) {
        throw new ToolArgumentError(`${where} is a BigInt beyond 2**53; pass a string`, "invalid_arguments");
      }
      return Number(value);
    }
    const bytes = toolBytes(value);
    if (bytes !== null) {
      if (depth >= TOOL_NESTING) throw new ToolArgumentError(`${where} nests deeper than ${TOOL_NESTING} levels`, "invalid_arguments");
      return { $bytes: bytesToBase64(bytes) };
    }
    if (Array.isArray(value)) {
      if (depth >= TOOL_NESTING) throw new ToolArgumentError(`${where} nests deeper than ${TOOL_NESTING} levels`, "invalid_arguments");
      return value.map((v, i) => toolEncode(v, `${where}[${i}]`, depth + 1));
    }
    if (typeof value === "object") {
      if (depth >= TOOL_NESTING) throw new ToolArgumentError(`${where} nests deeper than ${TOOL_NESTING} levels`, "invalid_arguments");
      if (Object.prototype.hasOwnProperty.call(value, "$bytes")) {
        throw new ToolArgumentError(`${where}: an object with the key "$bytes" would read as bytes`, "invalid_arguments");
      }
      const out = {};
      for (const k of Object.keys(value)) {
        if (value[k] === undefined) continue;
        if (LONE_SURROGATE.test(k)) {
          throw new ToolArgumentError(`${where} has a key with a lone surrogate, which is not UTF-8`, "invalid_arguments");
        }
        dataKey(out, k, toolEncode(value[k], `${where}.${k}`, depth + 1));
      }
      return out;
    }
    throw new ToolArgumentError(`${where} is a ${typeof value}, which has no JSON form`, "invalid_arguments");
  }

  // Every key is data, `__proto__` among them: an assignment would set the object's prototype.
  function dataKey(obj, key, value) {
    Object.defineProperty(obj, key, { value, enumerable: true, writable: true, configurable: true });
  }

  // `{"$bytes": "<base64>"}` back into a Buffer, at every level of an answer.
  function toolDecode(value) {
    if (Array.isArray(value)) return value.map(toolDecode);
    if (value !== null && typeof value === "object") {
      const keys = Object.keys(value);
      if (keys.length === 1 && keys[0] === "$bytes" && typeof value.$bytes === "string") {
        if (!/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(value.$bytes)) {
          throw new NotProtocol('a "$bytes" value is not strict base64');
        }
        return Buffer.from(value.$bytes, "base64");
      }
      const out = {};
      for (const k of keys) dataKey(out, k, toolDecode(value[k]));
      return out;
    }
    return value;
  }

  // One frame sent and its answer read: [ok, answer]. NoDoor when no host is bound; NotProtocol
  // for an answer that breaks the protocol.
  function toolExchange(request) {
    toolFrame += 1;
    const id = toolFrame;
    const text = JSON.stringify(Object.assign({ v: TOOL_PROTOCOL, id }, request));
    let raw;
    try {
      raw = G.__wasiverse_host_call(utf8Encode(text));
    } catch (e) {
      if (/not enabled/.test(String(e && e.message))) throw new NoDoor();
      throw new ToolProtocolError(`the door failed: ${e && e.message}`, "protocol");
    }
    let answer;
    try {
      answer = JSON.parse(utf8Decode(raw));
    } catch {
      throw new NotProtocol("the answer is not JSON");
    }
    if (answer === null || typeof answer !== "object" || Array.isArray(answer) || !Number.isInteger(answer.v)) {
      throw new NotProtocol("the answer is not a protocol 1 object");
    }
    if (answer.v !== TOOL_PROTOCOL) throw new NotProtocol(`the answer is protocol ${answer.v}, not ${TOOL_PROTOCOL}`);
    if (answer.id !== null && answer.id !== undefined && answer.id !== id) {
      throw new NotProtocol("the answer's id does not match the call");
    }
    if (answer.ok !== true && answer.ok !== false) throw new NotProtocol("the answer has no ok");
    return [answer.ok, answer];
  }

  function toolFailure(answer) {
    const error = answer.error !== null && typeof answer.error === "object" ? answer.error : {};
    const kind = typeof error.kind === "string" ? error.kind : "tool_error";
    const message = typeof error.message === "string" ? error.message : "";
    const Cls = TOOL_CLASS[kind] || ToolError;
    return new Cls(message, kind);
  }

  function toolCall(name, args) {
    if (args === undefined) args = {};
    if (args === null || typeof args !== "object" || Array.isArray(args) || toolBytes(args) !== null) {
      throw new ToolArgumentError(`${name}(): pass the arguments as one object, as in ${name}({ ... })`, "invalid_arguments");
    }
    const encoded = toolEncode(args, `${name}(): arguments`, 0);
    let ok;
    let answer;
    try {
      [ok, answer] = toolExchange({ op: "call", tool: name, args: encoded });
    } catch (e) {
      if (e instanceof NoDoor) throw new ToolProtocolError("no host is bound to the door", "protocol");
      if (e instanceof NotProtocol) throw new ToolProtocolError(`${name}: ${e.message}`, "protocol");
      throw e;
    }
    if (!ok) throw toolFailure(answer);
    try {
      return toolDecode(answer.value);
    } catch (e) {
      if (e instanceof NotProtocol) throw new ToolProtocolError(`${name}: ${e.message}`, "protocol");
      throw e;
    }
  }

  function toolFunction(descriptor) {
    const name = descriptor.name;
    const fn = function (args) {
      return toolCall(name, args);
    };
    Object.defineProperty(fn, "name", { value: name });
    fn.description = typeof descriptor.description === "string" ? descriptor.description : "";
    fn.descriptor = JSON.parse(JSON.stringify(descriptor));
    return fn;
  }

  function discoverTools() {
    if (toolCache !== null) return toolCache;
    let ok;
    let answer;
    try {
      [ok, answer] = toolExchange({ op: "list" });
    } catch (e) {
      if (e instanceof NoDoor) throw new ToolProtocolError("this session has no tools: the caller passed none", "protocol");
      if (e instanceof NotProtocol) throw new ToolProtocolError(`the host's answer is not protocol 1: ${e.message}`, "protocol");
      throw e;
    }
    if (!ok) {
      const e = toolFailure(answer);
      throw new ToolProtocolError(`the host refused the tool list (${e.kind}): ${e.message}`, "protocol");
    }
    if (!Array.isArray(answer.tools)) {
      throw new ToolProtocolError("the host's answer is not protocol 1: it lists no tools", "protocol");
    }
    const found = new Map();
    answer.tools.forEach((d, i) => {
      const name = d !== null && typeof d === "object" ? d.name : undefined;
      if (typeof name !== "string" || !TOOL_NAME.test(name)) {
        throw new ToolProtocolError(`the host's answer is not protocol 1: tool ${i} has no valid name`, "protocol");
      }
      if (found.has(name)) {
        throw new ToolProtocolError(`the host's answer is not protocol 1: two tools named ${name}`, "protocol");
      }
      found.set(name, toolFunction(d));
    });
    toolCache = found;
    return found;
  }

  function schemaText(s, depth = 0) {
    if (s === null || typeof s !== "object" || depth > 8) return "any";
    if (Array.isArray(s.enum) && s.enum.length) return s.enum.map((v) => JSON.stringify(v)).join(" | ");
    if ("const" in s) return JSON.stringify(s.const);
    for (const key of ["anyOf", "oneOf"]) {
      if (Array.isArray(s[key]) && s[key].length) {
        return [...new Set(s[key].map((b) => schemaText(b, depth + 1)))].join(" | ");
      }
    }
    const t = s.type;
    if (Array.isArray(t) && t.length) return t.map((one) => schemaText(Object.assign({}, s, { type: one }), depth + 1)).join(" | ");
    if (t === "string" && s.contentEncoding === "base64") return "Uint8Array";
    if (t === "array") return s.items && typeof s.items === "object" ? `${schemaText(s.items, depth + 1)}[]` : "any[]";
    if (t === "integer" || t === "number") return "number";
    if (t === "string" || t === "boolean" || t === "null" || t === "object") return t;
    return "any";
  }

  // One tool as its call and description: `name({ arg: type, optional?: type })`, the
  // description, then each argument the schema describes.
  function toolHelpText(fn) {
    const d = fn.descriptor;
    const s = d.inputSchema !== null && typeof d.inputSchema === "object" ? d.inputSchema : {};
    const props = s.properties !== null && typeof s.properties === "object" ? s.properties : {};
    const required = Array.isArray(s.required) ? s.required : [];
    const names = Object.keys(props);
    const args = names.map((n) => `${n}${required.includes(n) ? "" : "?"}: ${schemaText(props[n])}`);
    const lines = [`${d.name}(${args.length ? `{ ${args.join(", ")} }` : ""})`];
    if (fn.description) lines.push(...fn.description.trim().split("\n").map((l) => `    ${l}`));
    for (const n of names) {
      const said = props[n] && typeof props[n].description === "string" ? props[n].description : "";
      if (said) lines.push(`    ${n}: ${said}`);
    }
    return lines.join("\n");
  }

  function toolsHelp(name) {
    const found = discoverTools();
    let list = [...found.values()];
    if (name !== undefined) {
      const one = found.get(String(name));
      if (!one) throw new ToolArgumentError(`no tool named ${name}; this session offers: ${[...found.keys()].join(", ") || "none"}`, "unknown_tool");
      list = [one];
    }
    G.__io_write(1, (list.length ? list.map(toolHelpText).join("\n\n") : "no tools") + "\n");
  }

  // Calls the tool `name` with `args`, for a tool whose name is one of the reserved names below.
  function toolsCall(name, args = {}) {
    const found = discoverTools();
    const fn = found.get(String(name));
    if (!fn) throw new ToolArgumentError(`no tool named ${name}; this session offers: ${[...found.keys()].join(", ") || "none"}`, "unknown_tool");
    return fn(args);
  }

  // Names the tools object answers itself, without asking the host: its own two functions, a
  // promise's `then`, and what every object has (toString, valueOf, toJSON, constructor and the
  // rest), which printing or converting the object reads. A tool with one of these names is
  // called with tools.call(name, args).
  const TOOLS_RESERVED = new Set(["help", "call", "then", "toJSON"]);

  const tools = new Proxy(
    {},
    {
      get(_, name) {
        if (name === "help") return toolsHelp;
        if (name === "call") return toolsCall;
        if (typeof name !== "string" || TOOLS_RESERVED.has(name)) return undefined;
        if (name in Object.prototype) return Object.prototype[name];
        const found = discoverTools();
        if (found.has(name)) return found.get(name);
        throw new ToolArgumentError(`no tool named ${name}; this session offers: ${[...found.keys()].join(", ") || "none"}`, "unknown_tool");
      },
      has(_, name) {
        if (name === "help" || name === "call") return true;
        if (typeof name !== "string" || TOOLS_RESERVED.has(name) || name in Object.prototype) return false;
        return discoverTools().has(name);
      },
      ownKeys() {
        return [...discoverTools().keys()];
      },
      getOwnPropertyDescriptor(_, name) {
        const fn = typeof name === "string" ? discoverTools().get(name) : undefined;
        return fn ? { value: fn, enumerable: true, configurable: true, writable: false } : undefined;
      },
    }
  );

  const wasiverseHost = {
    call: (bytes) => G.__wasiverse_host_call(bytes),
    tools,
    ToolError,
    ToolProtocolError,
    ToolArgumentError,
    ToolDenied,
    ToolTimeout,
    ToolCancelled,
    ToolTooLarge,
    ToolBudgetExceeded,
  };

  function walkFiles(dir, prefix = "") {
    const out = [];
    for (const name of nodeFs.readdirSync(dir)) {
      const full = nodePath.join(dir, name);
      const rel = prefix ? `${prefix}/${name}` : name;
      const st = nodeFs.lstatSync(full);
      if (st.isDirectory()) out.push(...walkFiles(full, rel));
      else out.push(rel);
    }
    return out;
  }
  class BunGlob {
    constructor(pattern) {
      this.pattern = String(pattern);
    }
    match(input) {
      return G.__glob_match(this.pattern, String(input));
    }
    *scanSync(opts) {
      const cwd = typeof opts === "string" ? opts : (opts && opts.cwd) || proc.cwd();
      for (const rel of walkFiles(cwd)) {
        if (this.match(rel)) yield rel;
      }
    }
  }

  function sandboxRefusal(name) {
    return function refused() {
      throw new Error(`${name} is not available in the sandbox`);
    };
  }

  G.Bun = {
    version: "0.1.0-wasiverse",
    file(p) {
      const target = String(p);
      return {
        name: target,
        get size() {
          return nodeFs.statSync(target).size;
        },
        exists: async () => nodeFs.existsSync(target),
        bytes: async () => nodeFs.readFileSync(target),
        arrayBuffer: async () => {
          const b = nodeFs.readFileSync(target);
          return b.buffer.slice(b.byteOffset, b.byteOffset + b.byteLength);
        },
        text: async () => nodeFs.readFileSync(target, "utf8"),
        json: async () => JSON.parse(nodeFs.readFileSync(target, "utf8")),
      };
    },
    write: async (p, data) => {
      const buf = typeof data === "string" ? Buffer.from(data) : Buffer.from(data);
      nodeFs.writeFileSync(String(p), buf);
      return buf.length;
    },
    Glob: BunGlob,
    hash(data) {
      const raw = G.__crypto_hash(5, null, typeof data === "string" ? Buffer.from(data) : Buffer.from(data));
      const dv = new DataView(raw.buffer, raw.byteOffset, raw.byteLength);
      return dv.getBigUint64(0, true);
    },
    CryptoHasher: Hasher,
    gzipSync: nodeZlib.gzipSync,
    gunzipSync: nodeZlib.gunzipSync,
    deflateSync: nodeZlib.deflateSync,
    inflateSync: nodeZlib.inflateSync,
    deepEquals,
    inspect: inspectVal,
    TOML: { parse: (s) => JSON.parse(G.__parse_toml(String(s))) },
    YAML: { parse: (s) => JSON.parse(G.__parse_yaml(String(s))) },
    semver: {
      order: (a, b) => G.__semver(0, String(a), String(b)),
      satisfies: (v, r) => G.__semver(1, String(v), String(r)) !== 0,
    },
    spawn: sandboxRefusal("Bun.spawn"),
    spawnSync: sandboxRefusal("Bun.spawnSync"),
    serve: sandboxRefusal("Bun.serve"),
    $: sandboxRefusal("Bun.$"),
  };

  // 11. Builtin module registry, refused modules, ESM loader & CJS require()
  const REFUSED_MODULES = new Set([
    "child_process",
    "net",
    "http",
    "https",
    "dgram",
    "tls",
    "dns",
    "worker_threads",
    "cluster",
  ]);

  const BUILTINS = {
    fs: nodeFs,
    "fs/promises": nodeFs.promises,
    path: nodePath,
    process: proc,
    buffer: { Buffer },
    url: nodeUrl,
    util: nodeUtil,
    crypto: nodeCrypto,
    zlib: nodeZlib,
    assert: assertFn,
    "assert/strict": assertFn,
    events: { EventEmitter, default: EventEmitter },
    querystring: nodeQs,
    os: nodeOs,
    "bun:sqlite": bunSqlite,
    "bun:test": bunTest,
    "wasiverse:host": wasiverseHost,
  };
  G.__wasiverse_builtins = BUILTINS;

  function canonicalBuiltin(spec) {
    if (spec.startsWith("node:")) return spec.slice(5);
    return spec;
  }

  function isFile(p) {
    try {
      return G.__fs_stat(p, false).isFile === true;
    } catch {
      return false;
    }
  }

  // A name with no extension may match one file among these, or one index file in a folder of
  // that name. Two matches are refused: a file planted beside the one a reader sees would
  // otherwise run in its place.
  const EXTENSIONS = [".ts", ".tsx", ".js", ".mjs", ".cjs", ".json"];
  const INDEX_FILES = ["/index.ts", "/index.js"];

  function onlyMatch(spec, paths) {
    const found = paths.filter(isFile);
    if (found.length > 1) {
      throw new Error(`Cannot load module '${spec}': it matches ${found.join(" and ")}; name the file with its extension`);
    }
    return found[0];
  }

  // A name that ends in "/", or is "." or ".." alone, names a folder: only its index files are
  // tried, so a file of the same name beside the folder never answers for it.
  function namesFolder(spec) {
    return spec.endsWith("/") || spec === "." || spec === "..";
  }

  function resolveFilePath(baseFile, spec) {
    const baseDir = baseFile && baseFile.startsWith("/") ? nodePath.dirname(baseFile) : proc.cwd();
    const candidate = spec.startsWith("/") ? nodePath.normalize(spec) : nodePath.resolve(baseDir, spec);
    const folderIndex = () => onlyMatch(spec, INDEX_FILES.map((index) => candidate + index));
    if (namesFolder(spec)) return folderIndex() || candidate;
    if (isFile(candidate)) return candidate;
    return onlyMatch(spec, EXTENSIONS.map((ext) => candidate + ext)) || folderIndex() || candidate;
  }

  // A module name is a built-in or a path: one that begins with "./", "../" or "/", or is "." or
  // ".." alone. There is no package lookup, so any other name, ".hidden.js" and "..." among them,
  // is refused before any file is touched, as Node refuses a package it cannot find.
  function refuseBareName(spec) {
    const isPath =
      spec.startsWith("./") || spec.startsWith("../") || spec.startsWith("/") || spec === "." || spec === "..";
    if (!isPath) {
      throw new Error(`Cannot find module '${spec}'`);
    }
  }

  // A JSON file is data, read as Node reads it: one leading byte-order mark is dropped first.
  function jsonText(raw) {
    return raw.charCodeAt(0) === 0xfeff ? raw.slice(1) : raw;
  }

  G.__resolve_module_specifier = function __resolve_module_specifier(baseName, name) {
    const canon = canonicalBuiltin(name);
    if (REFUSED_MODULES.has(canon)) return `__refused__:${name}`;
    if (Object.prototype.hasOwnProperty.call(BUILTINS, canon)) return `__builtin__:${canon}`;
    refuseBareName(name);
    return resolveFilePath(baseName, name);
  };

  G.__load_module_source = function __load_module_source(modName) {
    if (modName.startsWith("__refused__:")) {
      const orig = modName.slice("__refused__:".length);
      throw new Error(`${orig} is not available in the sandbox`);
    }
    if (modName.startsWith("__builtin__:")) {
      const key = modName.slice("__builtin__:".length);
      const obj = BUILTINS[key];
      const names = Object.keys(obj).filter((k) => /^[A-Za-z_$][A-Za-z0-9_$]*$/.test(k) && k !== "default");
      const exports = names.map((k) => `export const ${k} = __m[${JSON.stringify(k)}];`).join("\n");
      return `const __m = globalThis.__wasiverse_builtins[${JSON.stringify(key)}];\n${exports}\nexport default __m;\n`;
    }
    const raw = nodeFs.readFileSync(modName, "utf8");
    // Data, never code: the text is parsed, so a statement in it fails as JSON.
    if (modName.endsWith(".json")) return `export default JSON.parse(${JSON.stringify(jsonText(raw))});\n`;
    if (/\.(ts|tsx|jsx)$/.test(modName)) return G.__oxc_transpile(raw, modName);
    return raw;
  };

  const cjsCache = new Map();
  function makeRequire(fromFile) {
    return function require(spec) {
      const canon = canonicalBuiltin(spec);
      if (REFUSED_MODULES.has(canon)) {
        throw new Error(`${spec} is not available in the sandbox`);
      }
      if (Object.prototype.hasOwnProperty.call(BUILTINS, canon)) return BUILTINS[canon];
      refuseBareName(spec);
      const resolved = resolveFilePath(fromFile, spec);
      if (cjsCache.has(resolved)) return cjsCache.get(resolved).exports;
      // The entry is made before the module runs, so a module that requires itself in a cycle
      // sees the exports made so far; it is removed if loading throws, so a second require tries
      // again rather than taking a half-made module.
      const mod = { exports: {} };
      cjsCache.set(resolved, mod);
      try {
        loadCommonJs(mod, resolved);
      } catch (err) {
        cjsCache.delete(resolved);
        throw err;
      }
      return mod.exports;
    };
  }

  function loadCommonJs(mod, resolved) {
    const raw = nodeFs.readFileSync(resolved, "utf8");
    if (resolved.endsWith(".json")) {
      mod.exports = JSON.parse(jsonText(raw));
      return;
    }
    const code = /\.(ts|tsx|jsx)$/.test(resolved) ? G.__oxc_transpile(raw, resolved) : raw;
    const fn = new Function("exports", "require", "module", "__filename", "__dirname", code);
    fn(mod.exports, makeRequire(resolved), mod, resolved, nodePath.dirname(resolved));
  }
  G.require = makeRequire(proc.cwd() + "/index.js");

  // 12. argv[0] CLI dispatch (bun / node / js / qjs) and honest --version
  function evalSnippet(code, alias, printResult, isTs) {
    const src = isTs ? G.__oxc_transpile(code, "eval.ts") : code;
    const isEsm = /^\s*(import\s+[\w*{'"\s]|export\s+)/m.test(src);
    if (isEsm) {
      G.__eval_code(src, `${proc.cwd()}/eval.mjs`, true);
      return 0;
    }
    const val = G.__eval_code(src, `${proc.cwd()}/eval.js`, false);
    if (printResult) G.console.log(val);
    return 0;
  }

  function runScriptFile(filePath, isTsForced) {
    const resolved = resolveFilePath(proc.cwd() + "/index.js", filePath);
    G.require = makeRequire(resolved);
    const raw = nodeFs.readFileSync(resolved, "utf8");
    const isTs = isTsForced || /\.(ts|tsx|jsx)$/.test(resolved);
    const code = isTs ? G.__oxc_transpile(raw, resolved) : raw;
    const useCjs = resolved.endsWith(".cjs") || (!resolved.endsWith(".mjs") && /\b(require\(|module\.exports|exports\.)/.test(code) && !/^\s*(import|export)\s/m.test(code));
    if (useCjs) {
      const mod = { exports: {} };
      const fn = new Function("exports", "require", "module", "__filename", "__dirname", code);
      fn(mod.exports, makeRequire(resolved), mod, resolved, nodePath.dirname(resolved));
      return Promise.resolve();
    }
    return Promise.resolve(G.__eval_code(code, resolved, true));
  }

  async function executeBunTests(targets) {
    let files = [];
    if (targets.length === 0) {
      for (const rel of walkFiles(proc.cwd())) {
        if (/\.(test|spec)\.(ts|tsx|js|jsx|mjs)$/.test(rel)) files.push(nodePath.resolve(proc.cwd(), rel));
      }
    } else {
      for (const t of targets) files.push(resolveFilePath(proc.cwd() + "/index.js", t));
    }
    for (const f of files) {
      await runScriptFile(f, true);
    }
    let passed = 0;
    let failed = 0;
    for (const h of beforeAllHooks) await h();
    for (const tc of registeredTests) {
      try {
        for (const h of beforeEachHooks) await h();
        await tc.fn();
        for (const h of afterEachHooks) await h();
        passed++;
        G.console.log(`(pass) ${tc.name}`);
      } catch (err) {
        failed++;
        G.console.error(`(fail) ${tc.name}: ${err && err.message || err}`);
      }
    }
    for (const h of afterAllHooks) await h();
    G.console.log(`${passed} pass, ${failed} fail`);
    if (failed > 0) proc.exitCode = 1;
  }

  // 13. A session's turns (js-reactor.wasm). A turn is a global script with top-level await, as
  // QuickJS's own prompt evaluates a line, so its declarations stay for the next turn. A session
  // opened as `bun` takes TypeScript, as `bun -e` does; the types are stripped first.
  function aliasOf(argv0) {
    const base = nodePath.basename(argv0 || "js").replace(/\.wasm$/, "");
    return ["bun", "node", "js", "qjs"].includes(base) ? base : "js";
  }
  let sessionAlias = aliasOf(proc.argv[0]);

  // A static import cannot run in a script. The parser's own message names a token; this one
  // says what to write instead.
  function staticImportRefusal(err, code) {
    if (!(err instanceof SyntaxError)) return null;
    const m = /^[ \t]*import\s*(?:[\w$*{][^;\n]*?\bfrom\s*)?(["'])([^"'\n]+)\1/m.exec(code);
    if (!m) return null;
    const refusal = new SyntaxError(
      `a turn cannot use a static import; write const m = await import(${JSON.stringify(m[2])}) instead`
    );
    refusal.stack = "";
    return refusal;
  }

  G.__wasiverse_turn_begin = function __wasiverse_turn_begin(source) {
    exitCodeValue = 0;
    const state = { done: false, ok: false };
    let code;
    try {
      code = sessionAlias === "bun" ? G.__oxc_transpile(source, "turn.ts") : source;
    } catch (e) {
      G.__print_error(e);
      state.done = true;
      return state;
    }
    let promise;
    try {
      promise = G.__eval_turn(code, "<turn>");
    } catch (e) {
      G.__print_error(staticImportRefusal(e, code) || e);
      state.done = true;
      return state;
    }
    // The last value is printed, or the error, as soon as the code settles, before any timer
    // that falls due later prints, as Node's prompt prints it.
    promise.then(
      (r) => {
        Object.assign(state, { done: true, ok: true });
        if (r && r.value !== undefined) G.console.log(r.value);
      },
      (e) => {
        Object.assign(state, { done: true });
        G.__print_error(e);
      }
    );
    return state;
  };

  // The turn's status once its jobs and timers are done: 0, or 1 for an error. A top-level await
  // that nothing will settle ends the session with 13, as Node ends a script, so no later turn can
  // resume the code that waits.
  G.__wasiverse_turn_end = function __wasiverse_turn_end(state) {
    if (!state.done) {
      G.__io_write(2, "wasiverse: the turn's top-level await never settled\n");
      return 256 + 13;
    }
    return state.ok ? 0 : 1;
  };

  // The first turn of a session started from a snapshot, after it entered its working directory:
  // its own arguments and environment, the name it was opened by, a fresh seed for Math.random,
  // the clock's origin, and the tool list asked again, since this session's caller may serve
  // other tools.
  G.__wasiverse_resume = function __wasiverse_resume(argv) {
    seedMathRandom();
    resumeClock();
    sessionAlias = aliasOf(argv[0]);
    proc.argv = argv.slice();
    G.__raw_argv = argv.slice();
    proc.env = G.__proc_env();
    G.require = makeRequire(proc.cwd() + "/index.js");
    toolCache = null;
  };

  G.__wasiverse_main = function __wasiverse_main() {
    const argv = proc.argv;
    const raw0 = argv[0] || "js";
    const base0 = nodePath.basename(raw0).replace(/\.wasm$/, "");
    const alias = ["bun", "node", "js", "qjs"].includes(base0) ? base0 : "js";
    const args = argv.slice(1);

    if (args.length > 0 && (args[0] === "--version" || args[0] === "-v")) {
      G.console.log(`wasiverse-js 0.1.0 (QuickJS-ng 0.18.0 + OXC; sandboxed ${alias} compatibility)`);
      return 0;
    }
    if (args.length === 0) {
      const stdinText = Buffer.from(G.__read_stdin()).toString("utf8");
      if (!stdinText.trim()) return 0;
      return evalSnippet(stdinText, alias, false, alias === "bun");
    }

    let idx = 0;
    if (alias === "bun" && args[0] === "run") idx = 1;
    if (alias === "bun" && args[0] === "test") {
      executeBunTests(args.slice(1));
      return 0;
    }

    const flag = args[idx];
    if (flag === "--version" || flag === "-v") {
      G.console.log(`wasiverse-js 0.1.0 (QuickJS-ng 0.18.0 + OXC; sandboxed ${alias} compatibility)`);
      return 0;
    }
    if (flag === "-e" || flag === "--eval") {
      return evalSnippet(args[idx + 1] || "", alias, false, alias === "bun");
    }
    if (flag === "-p" || flag === "--print") {
      return evalSnippet(args[idx + 1] || "", alias, true, alias === "bun");
    }
    if (flag) {
      runScriptFile(flag, alias === "bun");
      return 0;
    }
    return 0;
  };
})(globalThis);
