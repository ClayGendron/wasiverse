"use strict";

const { FAULT, fsErr, isWhole, shortened } = require("./errors.cjs");

// The size of a page. A write copies the pages it touches and no more of the file.
const PAGE = 64 * 1024;

// The least room a page starts with, so many small writes to a small file move it a few times.
const LEAST = 64;

// How many of a file's bytes are copied before other work may run.
const SLICE = 1 << 20;

// What `whole` gives between two slices of a copy. An async run lets the event loop turn there.
const PAUSE = Symbol("wasiverse.pause");

// The bytes of one file a program holds open on a mount served by path, kept in this process
// until a sync or a close hands them to the provider.
//
// They are the first `kept` bytes of `base`, under the pages the program wrote since, and any
// byte in neither is zero. `base` may be the provider's too, as the Buffer its `read` returned or
// one a sync gave its `write`, so it is never changed in place. A write or a cut costs the pages
// it touches, whatever the file's size.
class StagedBytes {
  // `path` names the file in a fault.
  constructor(bytes, path) {
    this.path = path;
    this.length = bytes.length;
    this.base = bytes;
    this.kept = bytes.length;
    // The pages written, by their place in the file. A page may be shorter than `PAGE`, and the
    // file holds zeros past its end.
    this.pages = new Map();
  }

  // The base, unless its memory went. A provider may transfer a Buffer it shares, and the file's
  // bytes go with it, so the call that needs them is the provider's fault, never read as zeros.
  _base() {
    if (this.base.length >= this.kept) return this.base;
    const name = JSON.stringify(shortened(this.path));
    const message = `the memory of the Buffer shared with the provider for ${name} was detached or cut while the file was open`;
    throw Object.assign(fsErr(message, "EIO"), { [FAULT]: true });
  }

  // The bytes from `start` up to `end`, both within the file. They are a view where one piece
  // holds them all, so the caller copies them before the file changes.
  read(start, end) {
    if (start === end) return Buffer.alloc(0);
    const index = Math.floor(start / PAGE);
    const page = this.pages.get(index);
    const at = index * PAGE;
    if (page !== undefined && end - at <= page.length) return page.subarray(start - at, end - at);
    const unwritten = this.pages.size === 0 || (page === undefined && end - at <= PAGE);
    if (unwritten && end <= this.kept) return this._base().subarray(start, end);
    const out = Buffer.allocUnsafeSlow(end - start);
    this._copyInto(out, start, end);
    return out;
  }

  // Fill `out` with the bytes from `start` up to `end`, every byte of it.
  _copyInto(out, start, end) {
    for (let at = start; at < end; ) {
      const index = Math.floor(at / PAGE);
      const from = at - index * PAGE;
      const stop = Math.min((index + 1) * PAGE, end);
      const page = this.pages.get(index);
      let done = at;
      if (page !== undefined) {
        if (from < page.length) done += page.copy(out, at - start, from, from + stop - at);
      } else if (at < this.kept) {
        done += this._base().copy(out, at - start, at, Math.min(stop, this.kept));
      }
      if (done < stop) out.fill(0, done - start, stop - start);
      at = stop;
    }
  }

  // Put `chunk`, a Buffer that is the library's own, at `at`.
  write(chunk, at) {
    const end = at + chunk.length;
    // A file written in one piece, as most small files are, is that piece, and is never copied.
    if (this.length === 0 && at === 0) {
      this.base = chunk;
      this.kept = chunk.length;
      this.length = end;
      return;
    }
    for (let from = at; from < end; ) {
      const index = Math.floor(from / PAGE);
      const start = index * PAGE;
      const stop = Math.min(start + PAGE, end);
      const page = this._page(index, stop - start, stop - from === PAGE);
      chunk.copy(page, from - start, from - at, stop - at);
      from = stop;
    }
    this.length = Math.max(this.length, end);
  }

  // The page at `index`, with room for `need` bytes, holding what the file holds there unless
  // `replaced` says every byte of it is about to be written. Its room doubles as it grows.
  _page(index, need, replaced) {
    const page = this.pages.get(index);
    if (page !== undefined && page.length >= need) return page;
    const start = index * PAGE;
    const held = page !== undefined ? page.length : Math.min(Math.max(this.kept - start, 0), PAGE);
    const size = Math.min(Math.max(need, held, 2 * (page?.length ?? 0), LEAST), PAGE);
    const next = replaced ? Buffer.allocUnsafeSlow(PAGE) : Buffer.alloc(size);
    if (!replaced && page !== undefined) page.copy(next);
    else if (!replaced && held > 0) this._base().copy(next, 0, start, start + held);
    this.pages.set(index, next);
    return next;
  }

  // Cut the file to `length` bytes, or lengthen it with zeros. A cut gives back the memory of
  // what it cut: each page past the end, a base that holds more than twice what is left of it, and
  // a last page that holds more than four times what is left. Only a cut shrinks the base, and the
  // page it leaves has room for as much again, so no run of writes and cuts copies a file more
  // than a few times in all.
  resize(length) {
    if (length < this.length) {
      const last = Math.floor(length / PAGE);
      const left = length - last * PAGE;
      for (const index of this.pages.keys()) {
        if (index > last || (index === last && left === 0)) this.pages.delete(index);
      }
      const page = this.pages.get(last);
      if (page !== undefined && left < page.length) {
        const room = Math.max(2 * left, LEAST);
        if (2 * room < page.length) {
          const smaller = Buffer.alloc(room);
          page.copy(smaller, 0, 0, left);
          this.pages.set(last, smaller);
        } else {
          page.fill(0, left);
        }
      }
      if (length < this.kept) {
        const base = this._base();
        this.kept = length;
        if (length === 0) this.base = Buffer.alloc(0);
        else if (2 * length < base.length) {
          this.base = Buffer.allocUnsafeSlow(length);
          base.copy(this.base, 0, 0, length);
        }
      }
    }
    this.length = length;
  }

  // The file's bytes in a Buffer that holds them alone, for a provider that may keep it: the base
  // itself where it is the whole file, or one copy, made in slices with a `PAUSE` between them. A
  // base in memory that holds more is copied, since that memory may be another part of the
  // process's. The file must not change until the copy is made.
  *whole() {
    // An empty Buffer has memory too, which a provider may transfer, so each gets one of its own.
    if (this.length === 0) return Buffer.alloc(0);
    const base = this._base();
    if (this.pages.size === 0 && this.kept === this.length && base.length === this.length && isWhole(base)) return base;
    const out = Buffer.allocUnsafeSlow(this.length);
    for (let at = 0; at < this.length; ) {
      const end = Math.min(at + SLICE, this.length);
      this._copyInto(out.subarray(at, end), at, end);
      at = end;
      if (at < this.length) yield PAUSE;
    }
    return out;
  }
}

module.exports = { StagedBytes, PAUSE };
