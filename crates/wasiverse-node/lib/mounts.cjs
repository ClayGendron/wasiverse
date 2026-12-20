"use strict";

const { invalid, toBuffer, mapJsErrno, fsErr, errorMessageOf } = require("./errors.cjs");

// A folder the program sees at `sandboxPath`, served by `source`: files held in memory
// (`{ files, dirs }`), handlers by path (`stat`, `list`, `read`, and for a writable
// mount `write`, `mkdir`, `remove`, `rmdir`, `rename`), or one handler by open handle (`handle`),
// which answers each file request as the engine writes it.
class Mount {
  constructor(source, sandboxPath, options) {
    if (!source || typeof source !== "object") {
      throw invalid("a Mount's source must be an object: { files }, path handlers, or { handle }");
    }
    if (typeof sandboxPath !== "string") {
      throw invalid("a Mount's sandboxPath must be a string");
    }
    this.source = source;
    this.sandboxPath = sandboxPath;
    this.writable = Boolean(options && options.writable);
    if (typeof source.handle === "function") {
      this.kind = "handles";
    } else if (source.files && typeof source.files === "object") {
      this.kind = "memory";
    } else if (["stat", "list", "read"].every((m) => typeof source[m] === "function")) {
      this.kind = "paths";
    } else {
      throw invalid(
        `mount '${sandboxPath}' needs files, the handlers stat, list and read, or a handle function`
      );
    }
    Object.freeze(this);
  }
}

// A mount served by open handle: the caller's function answers each request.
class HandleAdapter {
  constructor(handle) {
    this.handle = handle;
  }

  dispatchSync(req) {
    return this.handle(req);
  }

  async dispatchAsync(req) {
    return this.handle(req);
  }
}

function pathIno(pathKey) {
  let h = 2166136261n;
  for (let i = 0; i < pathKey.length; i += 1) {
    h ^= BigInt(pathKey.charCodeAt(i));
    h = (h * 16777619n) & 0x7fffffffn;
  }
  return Number(h | 1n);
}

// Whether a stat or a listing's entry is a folder. `kind` is "file" or "dir", and a file when
// left out; any other value is the mount's mistake, and the call it answered fails as a fault.
function isDirKind(info) {
  const kind = info ? info.kind : undefined;
  if (kind === undefined || kind === "file") {
    if (info && info.fileType !== undefined) {
      throw new TypeError("a stat names its kind as kind, \"file\" or \"dir\", not fileType");
    }
    return false;
  }
  if (kind === "dir") return true;
  throw new TypeError(`a stat's kind is "file" or "dir", not ${JSON.stringify(kind)}`);
}

function makeStat(info, pathKey) {
  const isDir = isDirKind(info);
  return {
    dev: 1,
    ino: Number((info && info.inode) || (pathKey ? pathIno(pathKey) : 1)),
    file_type: isDir ? "Directory" : "RegularFile",
    nlink: Number((info && info.nlink) || 1),
    size: Number((info && info.size) || 0),
    atim_ns: Number((info && info.atimeNs) || 0),
    mtim_ns: Number((info && info.mtimeNs) || 0),
    ctim_ns: Number((info && info.ctimeNs) || 0),
  };
}

function buildDirPage(dirPath, items, cursor, maxEntries) {
  const entries = (items || []).map((entry) => {
    const childPath = dirPath === "/" ? `/${entry.name}` : `${dirPath}/${entry.name}`;
    return {
      name: entry.name,
      file_type: isDirKind(entry) ? "Directory" : "RegularFile",
      ino: pathIno(childPath),
    };
  });
  const start = cursor ? Number(cursor) || 0 : 0;
  const page = entries.slice(start, start + maxEntries);
  const next = start + page.length < entries.length ? String(start + page.length) : null;
  return { DirPage: { entries: page, next_cursor: next } };
}

function normMountPath(raw) {
  const stripped = String(raw || "").replace(/^\/+|\/+$/g, "");
  return stripped ? `/${stripped}` : "/";
}

class StagingBudget {
  constructor(limitBytes) {
    this.limitBytes = limitBytes;
    this.usedBytes = 0;
  }

  tryAdjust(oldHeld, newHeld) {
    if (!Number.isSafeInteger(newHeld) || newHeld < 0) return false;
    if (newHeld <= oldHeld) {
      this.usedBytes = Math.max(0, this.usedBytes - (oldHeld - newHeld));
      return true;
    }
    const delta = newHeld - oldHeld;
    if (this.usedBytes + delta > this.limitBytes) return false;
    this.usedBytes += delta;
    return true;
  }

  release(held) {
    if (held > 0) this.usedBytes = Math.max(0, this.usedBytes - held);
  }
}

// A failure of the provider's method `name`: an error that names an errno is the program's
// answer, and any other is a fault whose reason names the method, as the record keeps it.
function namedFault(name, err) {
  if (err && typeof err === "object" && err.code && mapJsErrno(err) !== "Io") return err;
  return fsErr(`${name}: ${errorMessageOf(err)}`, "EIO");
}

function checkedStat(st) {
  isDirKind(st);
  return st;
}

function checkedList(items) {
  for (const entry of items || []) isDirKind(entry);
  return items || [];
}

class PathMountAdapter {
  constructor(handlers, writable, budget) {
    this.h = handlers;
    this.writable = Boolean(writable);
    this.budget = budget;
    this.nextHandle = 1;
    this.handles = new Map();
  }

  // Call the provider's method `name`, and check its answer, in a sync run.
  _ask(name, args, check = (v) => v) {
    try {
      return check(this.h[name](...args));
    } catch (err) {
      throw namedFault(name, err);
    }
  }

  async _askAsync(name, args, check = (v) => v) {
    try {
      return check(await this.h[name](...args));
    } catch (err) {
      throw namedFault(name, err);
    }
  }

  // A removed file's open handles keep their bytes for the program but are not written back,
  // so a close does not bring the file back.
  _markRemoved(pathKey) {
    const prefix = `${pathKey}/`;
    for (const h of this.handles.values()) {
      if (h.path === pathKey || h.path.startsWith(prefix)) {
        h.removed = true;
        h.dirty = false;
      }
    }
  }

  // An open file that is renamed takes its writes to its new name. A file the rename replaced
  // is gone, as if removed.
  _markRenamed(oldPath, newPath) {
    this._markRemoved(newPath);
    const prefix = `${oldPath}/`;
    for (const h of this.handles.values()) {
      if (h.removed) continue;
      if (h.path === oldPath) h.path = newPath;
      else if (h.path.startsWith(prefix)) h.path = newPath + h.path.slice(oldPath.length);
    }
  }

  _requireHandle(id) {
    const h = this.handles.get(id);
    if (!h) throw fsErr("bad handle", "EBADF");
    return h;
  }

  _reserveHandleBytes(oldHeld, newHeld) {
    if (!this.budget.tryAdjust(oldHeld, newHeld)) {
      throw fsErr("staged size exceeds run-wide limit", "EFBIG");
    }
  }

  _registerOpened(pathKey, st, buf, openFlags, fdFlags, created, wantWrite) {
    const isDir = isDirKind(st);
    if (openFlags && openFlags.directory && !isDir) {
      throw fsErr("not a directory", "ENOTDIR");
    }
    if (isDir && wantWrite) {
      throw fsErr("is a directory", "EISDIR");
    }
    this._reserveHandleBytes(0, buf.length);
    const id = this.nextHandle++;
    const dirty = Boolean(created || (openFlags && openFlags.truncate));
    const statObj = makeStat({ ...st, size: isDir ? 0 : buf.length }, pathKey);
    this.handles.set(id, {
      path: pathKey,
      isDir,
      writable: Boolean(wantWrite && this.writable),
      append: Boolean(fdFlags && fdFlags.append),
      buf,
      held: buf.length,
      dirty,
      removed: false,
      stat: statObj,
      dirEntries: null,
    });
    return { Opened: { handle: id, stat: statObj } };
  }

  _dispatchLocal(kind, p) {
    if (kind === "ReadAt") {
      const h = this._requireHandle(p.handle);
      if (h.isDir) throw fsErr("is a directory", "EISDIR");
      const start = Math.min(Number(p.offset) || 0, h.buf.length);
      const end = Math.min(start + Number(p.max_bytes || 0), h.buf.length);
      return { Bytes: Array.from(h.buf.subarray(start, end)) };
    }
    if (kind === "Write") {
      const h = this._requireHandle(p.handle);
      if (!this.writable || !h.writable) throw fsErr("read-only", "EPERM");
      const chunk = Buffer.from(p.data);
      const isAppend = p.target === "Append" || h.append;
      const offset = isAppend
        ? h.buf.length
        : Number(p.target && p.target.At !== undefined ? p.target.At : 0);
      if (!Number.isSafeInteger(offset) || offset < 0) {
        throw fsErr("invalid write offset", "EINVAL");
      }
      const nextLen = Math.max(h.buf.length, offset + chunk.length);
      this._reserveHandleBytes(h.held, nextLen);
      const nextBuf = Buffer.alloc(nextLen);
      h.buf.copy(nextBuf, 0);
      chunk.copy(nextBuf, offset);
      h.buf = nextBuf;
      h.held = nextLen;
      h.dirty = !h.removed;
      h.stat.size = h.buf.length;
      return { Written: chunk.length };
    }
    if (kind === "SetSize") {
      const h = this._requireHandle(p.handle);
      if (!this.writable || !h.writable) throw fsErr("read-only", "EPERM");
      const nextSize = Number(p.size);
      if (!Number.isSafeInteger(nextSize) || nextSize < 0) {
        throw fsErr("invalid file size", "EINVAL");
      }
      this._reserveHandleBytes(h.held, nextSize);
      const nextBuf = Buffer.alloc(nextSize);
      h.buf.copy(nextBuf, 0, 0, Math.min(h.buf.length, nextSize));
      h.buf = nextBuf;
      h.held = nextSize;
      h.dirty = !h.removed;
      h.stat.size = nextSize;
      return "Unit";
    }
    if (kind === "SetFlags") {
      const h = this._requireHandle(p.handle);
      h.append = Boolean(p.fd_flags && p.fd_flags.append);
      return "Unit";
    }
    if (kind === "StatHandle") return { Stat: this._requireHandle(p.handle).stat };
    return null;
  }

  dispatchSync(req) {
    const kind = Object.keys(req)[0];
    const p = req[kind];
    const local = this._dispatchLocal(kind, p);
    if (local !== null) return local;
    if (kind === "StatPath") {
      const pathKey = normMountPath(p.path);
      return { Stat: makeStat(this._ask("stat", [pathKey], checkedStat), pathKey) };
    }
    if (kind === "Open") {
      const pathKey = normMountPath(p.path);
      const flags = p.open_flags || {};
      const wantDir = Boolean(p.folder_only || flags.directory);
      const wantWrite =
        p.access === "WriteOnly" ||
        p.access === "ReadWrite" ||
        Boolean(flags.create) ||
        Boolean(flags.truncate);
      if (wantWrite && !this.writable) throw fsErr("read-only", "EPERM");
      let st;
      let created = false;
      try {
        st = this._ask("stat", [pathKey], checkedStat);
        if (flags.create && flags.exclusive) throw fsErr("file exists", "EEXIST");
      } catch (err) {
        if (mapJsErrno(err) !== "NoEnt" || !flags.create || wantDir) throw err;
        if (!this.writable || !this.h.write) throw fsErr("read-only", "EPERM");
        st = { kind: "file", size: 0 };
        created = true;
      }
      const isDir = isDirKind(st);
      if (wantDir && !isDir) throw fsErr("not a directory", "ENOTDIR");
      const buf =
        !isDir && !created && !flags.truncate
          ? this._ask("read", [pathKey], toBuffer)
          : Buffer.alloc(0);
      return this._registerOpened(pathKey, st, buf, flags, p.fd_flags, created, wantWrite);
    }
    if (kind === "Sync") {
      const h = this._requireHandle(p.handle);
      if (h.dirty && this.writable && this.h.write) {
        this._ask("write", [h.path, h.buf]);
        h.dirty = false;
      }
      return "Unit";
    }
    if (kind === "Close") {
      const h = this.handles.get(p.handle);
      this.handles.delete(p.handle);
      if (h) {
        try {
          if (h.dirty && p.commit && this.writable && this.h.write) this._ask("write", [h.path, h.buf]);
        } finally {
          this.budget.release(h.held);
          h.held = 0;
        }
      }
      return "Unit";
    }
    if (kind === "ReaddirPage") {
      const h = this._requireHandle(p.handle);
      if (!h.isDir) throw fsErr("not a directory", "ENOTDIR");
      if (!p.cursor || h.dirEntries === null) {
        h.dirEntries = this._ask("list", [h.path], checkedList);
      }
      return buildDirPage(h.path, h.dirEntries, p.cursor, p.max_entries);
    }
    if (kind === "Mkdir") {
      if (!this.writable || !this.h.mkdir) throw fsErr("read-only", "EPERM");
      this._ask("mkdir", [normMountPath(p.path)]);
      return "Unit";
    }
    if (kind === "Remove" || kind === "Rmdir") {
      const method = kind === "Remove" ? "remove" : "rmdir";
      if (!this.writable || !this.h[method]) throw fsErr("read-only", "EPERM");
      const pathKey = normMountPath(p.path);
      this._ask(method, [pathKey]);
      this._markRemoved(pathKey);
      return "Unit";
    }
    if (kind === "Rename") {
      if (!this.writable || !this.h.rename) throw fsErr("read-only", "EPERM");
      const oldPath = normMountPath(p.old_path);
      const newPath = normMountPath(p.new_path);
      this._ask("rename", [oldPath, newPath]);
      this._markRenamed(oldPath, newPath);
      return "Unit";
    }
    throw fsErr(`unsupported fs op ${kind}`, "ENOTSUP");
  }

  async dispatchAsync(req) {
    const kind = Object.keys(req)[0];
    const p = req[kind];
    const local = this._dispatchLocal(kind, p);
    if (local !== null) return local;
    if (kind === "StatPath") {
      const pathKey = normMountPath(p.path);
      return { Stat: makeStat(await this._askAsync("stat", [pathKey], checkedStat), pathKey) };
    }
    if (kind === "Open") {
      const pathKey = normMountPath(p.path);
      const flags = p.open_flags || {};
      const wantDir = Boolean(p.folder_only || flags.directory);
      const wantWrite =
        p.access === "WriteOnly" ||
        p.access === "ReadWrite" ||
        Boolean(flags.create) ||
        Boolean(flags.truncate);
      if (wantWrite && !this.writable) throw fsErr("read-only", "EPERM");
      let st;
      let created = false;
      try {
        st = await this._askAsync("stat", [pathKey], checkedStat);
        if (flags.create && flags.exclusive) throw fsErr("file exists", "EEXIST");
      } catch (err) {
        if (mapJsErrno(err) !== "NoEnt" || !flags.create || wantDir) throw err;
        if (!this.writable || !this.h.write) throw fsErr("read-only", "EPERM");
        st = { kind: "file", size: 0 };
        created = true;
      }
      const isDir = isDirKind(st);
      if (wantDir && !isDir) throw fsErr("not a directory", "ENOTDIR");
      const buf =
        !isDir && !created && !flags.truncate
          ? await this._askAsync("read", [pathKey], toBuffer)
          : Buffer.alloc(0);
      return this._registerOpened(pathKey, st, buf, flags, p.fd_flags, created, wantWrite);
    }
    if (kind === "Sync") {
      const h = this._requireHandle(p.handle);
      if (h.dirty && this.writable && this.h.write) {
        await this._askAsync("write", [h.path, h.buf]);
        h.dirty = false;
      }
      return "Unit";
    }
    if (kind === "Close") {
      const h = this.handles.get(p.handle);
      this.handles.delete(p.handle);
      if (h) {
        try {
          if (h.dirty && p.commit && this.writable && this.h.write) {
            await this._askAsync("write", [h.path, h.buf]);
          }
        } finally {
          this.budget.release(h.held);
          h.held = 0;
        }
      }
      return "Unit";
    }
    if (kind === "ReaddirPage") {
      const h = this._requireHandle(p.handle);
      if (!h.isDir) throw fsErr("not a directory", "ENOTDIR");
      if (!p.cursor || h.dirEntries === null) {
        h.dirEntries = await this._askAsync("list", [h.path], checkedList);
      }
      return buildDirPage(h.path, h.dirEntries, p.cursor, p.max_entries);
    }
    if (kind === "Mkdir") {
      if (!this.writable || !this.h.mkdir) throw fsErr("read-only", "EPERM");
      await this._askAsync("mkdir", [normMountPath(p.path)]);
      return "Unit";
    }
    if (kind === "Remove" || kind === "Rmdir") {
      const method = kind === "Remove" ? "remove" : "rmdir";
      if (!this.writable || !this.h[method]) throw fsErr("read-only", "EPERM");
      const pathKey = normMountPath(p.path);
      await this._askAsync(method, [pathKey]);
      this._markRemoved(pathKey);
      return "Unit";
    }
    if (kind === "Rename") {
      if (!this.writable || !this.h.rename) throw fsErr("read-only", "EPERM");
      const oldPath = normMountPath(p.old_path);
      const newPath = normMountPath(p.new_path);
      await this._askAsync("rename", [oldPath, newPath]);
      this._markRenamed(oldPath, newPath);
      return "Unit";
    }
    throw fsErr(`unsupported fs op ${kind}`, "ENOTSUP");
  }
}

// The mounts as the native options carry them, and the adapters that serve the caller's own,
// keyed by the sandbox path a file event names. The files the path handlers' open handles hold
// share the run's bound on its writable mounts, which the library resolves and the caller sets
// on the budget before the run starts.
function prepareMounts(mounts) {
  const budget = new StagingBudget(0);
  const served = new Map();
  const native = [];
  if (mounts === undefined || mounts === null) return { native, served, budget };
  if (!Array.isArray(mounts)) throw invalid("mounts must be an array of Mount");
  for (const m of mounts) {
    if (!(m instanceof Mount)) throw invalid("each mount must be a Mount");
    if (m.kind === "memory") {
      const files = Object.entries(m.source.files).map(([rel, data]) => [
        rel,
        toBuffer(data).toString("base64"),
      ]);
      native.push({
        kind: "memory",
        sandboxPath: m.sandboxPath,
        writable: m.writable,
        dirs: m.source.dirs || [],
        files,
      });
      continue;
    }
    const adapter =
      m.kind === "handles"
        ? new HandleAdapter((req) => m.source.handle(req))
        : new PathMountAdapter(m.source, m.writable, budget);
    served.set(m.sandboxPath, adapter);
    native.push({ kind: "served", sandboxPath: m.sandboxPath, writable: m.writable });
  }
  return { native, served, budget };
}

module.exports = {
  Mount,
  prepareMounts,
};
