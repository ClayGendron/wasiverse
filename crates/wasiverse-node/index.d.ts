export type ErrorCode =
  | "ERR_WASIVERSE_UNKNOWN_PROGRAM"
  | "ERR_WASIVERSE_NOT_DOWNLOADED"
  | "ERR_WASIVERSE_DOWNLOAD_FAILED"
  | "ERR_WASIVERSE_NOT_SUPPORTED"
  | "ERR_WASIVERSE_SESSION_ENDED"
  | "ERR_WASIVERSE_SESSION_BUSY"
  | "ERR_WASIVERSE_SNAPSHOT_MISMATCH"
  | "ERR_WASIVERSE_SNAPSHOT_FAILED"
  | "ERR_WASIVERSE_TOOL_ERROR"
  | "ERR_WASIVERSE_TOOL_DENIED"
  | "ERR_WASIVERSE_INVALID"
  | "ERR_WASIVERSE_INVALID_STATE"
  | "ERR_WASIVERSE_INVALID_GRANT"
  | "ERR_WASIVERSE_DISALLOWED_IMPORT"
  | "ERR_WASIVERSE_POOL_EXHAUSTED"
  | "ERR_WASIVERSE_PROTOCOL"
  | "ERR_WASIVERSE_RUNTIME"
  | "ERR_WASIVERSE_UNSUPPORTED_PLATFORM"
  | "ERR_WASIVERSE_NATIVE_PACKAGE_MISSING";

/**
 * Why the program was stopped: one of these words, or a trap's text, such as
 * `"stack overflow"`. Any other string is a trap's text.
 */
export type StopReason =
  | "timeout"
  | "out of fuel"
  | "out of file calls"
  | "cancelled"
  | "memory limit exceeded"
  | "uncaught exception"
  | (string & {});

/**
 * Why a session ended: one of these words, the `StopReason` of the turn that ended it, or the
 * line of a first turn that could not enter the working directory.
 */
export type SessionEnd =
  | "closed"
  | "idle"
  | "lifetime"
  | "quit"
  | "exit"
  | "error"
  | "forked"
  | "snapshot error"
  | StopReason;

/** How the program's own shutdown went once its session ended. */
export type ShutdownOutcome = "finished" | "stopped" | "skipped";

/** Where a write was refused. */
export type RefusedAt = "call" | "close" | "sync" | "end";

/** Why a write was refused. */
export type RefusedCause = "read-only" | "denied" | "fault" | "limit" | "stopped";

export interface WasiverseError extends Error {
  code: ErrorCode;
  /**
   * With `ERR_WASIVERSE_SNAPSHOT_FAILED`: why the snapshot was refused. With
   * `ERR_WASIVERSE_SESSION_ENDED`: why the session ended, such as `"closed"`, `"idle"`, or `"quit"`.
   */
  reason?: string;
  /** With `ERR_WASIVERSE_SNAPSHOT_FAILED`: the output of the code that ran, or `null` if none ran. */
  completed?: Readonly<{
    exitCode: number | null;
    stopped: StopReason | null;
    stdout: Buffer;
    stderr: Buffer;
    fuelUsed: null;
  }> | null;
}

export declare const ERROR_CODES: Readonly<{
  /** No catalog program has this name. The message lists the catalog. */
  UNKNOWN_PROGRAM: "ERR_WASIVERSE_UNKNOWN_PROGRAM";
  /** The program is in the catalog and not downloaded. The message names `wasiverse download`. */
  NOT_DOWNLOADED: "ERR_WASIVERSE_NOT_DOWNLOADED";
  /** A download could not fetch a program's file, or could not write it where it goes. The message names the file. */
  DOWNLOAD_FAILED: "ERR_WASIVERSE_DOWNLOAD_FAILED";
  /** The program has no sessions, no snapshots, or no package listing; the message lists those that do. */
  NOT_SUPPORTED: "ERR_WASIVERSE_NOT_SUPPORTED";
  /** The session has ended; the message and the error's `reason` give why. */
  SESSION_ENDED: "ERR_WASIVERSE_SESSION_ENDED";
  /** The session is doing something else: a turn runs in it, a step is in flight, or a snapshot is being made. The message says which. */
  SESSION_BUSY: "ERR_WASIVERSE_SESSION_BUSY";
  /** A snapshot was given to another program, or to one whose files changed since. */
  SNAPSHOT_MISMATCH: "ERR_WASIVERSE_SNAPSHOT_MISMATCH";
  /** A snapshot could not be made: a file was left open, or its code failed. */
  SNAPSHOT_FAILED: "ERR_WASIVERSE_SNAPSHOT_FAILED";
  /** A tool's own error, as `ToolError` carries it. */
  TOOL_ERROR: "ERR_WASIVERSE_TOOL_ERROR";
  /** A denial of a tool call, as `ToolDenied` carries it. */
  TOOL_DENIED: "ERR_WASIVERSE_TOOL_DENIED";
  /** An argument was wrong: an option out of range, or one the program cannot take. */
  INVALID: "ERR_WASIVERSE_INVALID";
  /** A call came at the wrong moment, such as a step of a run that has ended. */
  INVALID_STATE: "ERR_WASIVERSE_INVALID_STATE";
  /** A grant the engine judged unsafe, or a working folder no grant or mount serves. */
  INVALID_GRANT: "ERR_WASIVERSE_INVALID_GRANT";
  /** The WebAssembly file imports a function wasiverse does not offer. */
  DISALLOWED_IMPORT: "ERR_WASIVERSE_DISALLOWED_IMPORT";
  /** Every pooled instance is in use. */
  POOL_EXHAUSTED: "ERR_WASIVERSE_POOL_EXHAUSTED";
  /** A step or an answer came out of turn. */
  PROTOCOL: "ERR_WASIVERSE_PROTOCOL";
  /** Any other failure of the engine or the store. */
  RUNTIME: "ERR_WASIVERSE_RUNTIME";
  /** This machine's platform has no native package; the message lists the supported ones. */
  UNSUPPORTED_PLATFORM: "ERR_WASIVERSE_UNSUPPORTED_PLATFORM";
  /** This machine's platform has a native package, and it is not installed. */
  NATIVE_PACKAGE_MISSING: "ERR_WASIVERSE_NATIVE_PACKAGE_MISSING";
}>;

/** Where wasiverse keeps programs and compiled programs, and how it makes instances. */
export interface WasiverseOptions {
  /** The store's folder, in place of `$WASIVERSE_STORE` or the platform's folder. */
  store?: string;
  /** Where compiled programs are kept, in place of the default cache. */
  cacheDir?: string;
  /** Keep no compiled programs. */
  disableCache?: boolean;
  /** Load a cache copied from another folder or host; a compiled program is native code, so copy only a cache you made. */
  trustCopiedCache?: boolean;
  /** Keep instances ready in a pool, each of at most 1 GiB, rather than make each on demand. */
  pooling?: boolean;
}

/** A folder of the host, `hostPath`, that a program sees at `sandboxPath`; read-only unless `writable`. */
export interface Grant {
  hostPath: string;
  sandboxPath: string;
  writable?: boolean;
}

/** Each field is the library's field of the same name; one left out changes nothing. */
export interface Determinism {
  /** The random source's key, 32 bytes; `null` draws from the host. */
  seed?: Buffer | Uint8Array | null;
  /** The realtime clock's start. With `monotonicStartNs`, either one makes the clocks virtual. */
  realtimeStartNs?: number | bigint | null;
  monotonicStartNs?: number | bigint | null;
  /** How far a virtual clock moves on each reading. */
  tickPerCallNs?: number | bigint;
  /** Whether a sleep moves a virtual clock forward rather than waiting. */
  advanceOnPollSleep?: boolean;
  /** List each folder in name order. */
  sortReaddir?: boolean;
  /** Give every file the same times and owner. */
  normalizeFilestat?: boolean;
  /** Give every NaN one bit pattern, so floating-point results repeat on every machine. */
  canonicalizeNans?: boolean;
}

/**
 * What a path provider's `stat` returns, as Python's `Stat` does. It names a kind, a size, 0
 * when left out, and a time in nanoseconds since 1970, 0 when left out. The adapter makes the
 * inode number and the link count, and gives the time as the access and change times too.
 */
export interface Stat {
  /** `"file"` or `"dir"`, as Python names them. */
  kind: "file" | "dir";
  size?: number | bigint;
  mtimeNs?: number | bigint;
}

export interface PathListEntry {
  name: string;
  /** `"file"` or `"dir"`, as Python names them. */
  kind: "file" | "dir";
}

/**
 * Files a mount holds in memory, by path, with empty folders. `files` is a plain object, whose
 * own string keys are each a file, or a `Map` whose keys are strings. `dirs` is any iterable
 * of paths but a string. A path may begin with one `/`, and a folder may end with one. A name
 * the mount would lose, and any other kind of argument, is refused with `ERR_WASIVERSE_INVALID`.
 * The bytes are copied once, when the source is made. A run's options cross to the engine as
 * text in one JavaScript string. Its memory files, their names and folders, and its stdin, the
 * bytes as base64, may take the runtime's longest string less 1 MiB, 535,822,312 characters in
 * Node, about 383 MiB of bytes. The other options share what is left, at least that 1 MiB. A run,
 * a session, a snapshot, or a turn with more is refused with `ERR_WASIVERSE_INVALID` before its
 * memory files and stdin are written as text, in words that give each part's size.
 */
export declare class MemorySource {
  constructor(
    files: Record<string, Buffer | Uint8Array | string> | Map<string, Buffer | Uint8Array | string>,
    dirs?: Iterable<string>
  );
  /**
   * Each file's name within the mount, with no leading `/`, and a copy of its bytes in memory of
   * its own.
   */
  readonly files: Readonly<Record<string, Buffer>>;
  /** Empty folders, by name within the mount, with no leading or trailing `/`. */
  readonly dirs: readonly string[];
}

/** A mount served by path: the handlers the program's file calls reach. */
export interface FileProvider {
  stat(path: string): Stat | Errno | Promise<Stat | Errno>;
  list(path: string): PathListEntry[] | Errno | Promise<PathListEntry[] | Errno>;
  read(path: string): Buffer | Uint8Array | string | Errno | Promise<Buffer | Uint8Array | string | Errno>;
}

/** A writable mount served by path: a `FileProvider` that also keeps the program's writes. */
export interface WritableFileProvider extends FileProvider {
  write(path: string, data: Buffer): void | Errno | Promise<void | Errno>;
  mkdir(path: string): void | Errno | Promise<void | Errno>;
  remove(path: string): void | Errno | Promise<void | Errno>;
  rmdir(path: string): void | Errno | Promise<void | Errno>;
  rename(oldPath: string, newPath: string): void | Errno | Promise<void | Errno>;
}

/** What an open asks for beyond reading and writing. */
export interface OpenFlags {
  create: boolean;
  exclusive: boolean;
  truncate: boolean;
}

/** How the program asked an open file to be written. */
export interface FdFlags {
  append: boolean;
  dsync: boolean;
  nonblock: boolean;
  rsync: boolean;
  sync: boolean;
}

/** What a request to set a file's times asks for one time: a time is always a `BigInt` of nanoseconds since 1970. */
export type TimeSpec = "Omit" | "Now" | { TimestampNs: bigint };

/**
 * A file request a `{ handle }` mount answers, named by its one key. Each field has one type
 * whatever its size. A time is always a `BigInt`. A handle, an offset, a size, and a length are
 * always numbers: a handle is the number the open answered, and no request carries an offset or
 * a size past 2^53 - 1, since the library answers such a request itself.
 */
export type FileRequest =
  | {
      Open: {
        mount_id: number;
        path: string;
        folder_only: boolean;
        follow_symlinks: boolean;
        open_flags: OpenFlags;
        access: "ReadOnly" | "WriteOnly" | "ReadWrite";
        fd_flags: FdFlags;
      };
    }
  | { ReadAt: { mount_id: number; handle: number; offset: number; max_bytes: number } }
  | { Write: { mount_id: number; handle: number; target: "Append" | { At: number }; data: Buffer } }
  | { SetSize: { mount_id: number; handle: number; size: number } }
  | { SetFlags: { mount_id: number; handle: number; fd_flags: FdFlags } }
  | { StatHandle: { mount_id: number; handle: number } }
  | { Sync: { mount_id: number; handle: number; data_only: boolean } }
  | { Close: { mount_id: number; handle: number; commit: boolean } }
  | { ReaddirPage: { mount_id: number; handle: number; cursor: string | null; max_entries: number } }
  | { StatPath: { mount_id: number; path: string; follow_symlinks: boolean } }
  | { Mkdir: { mount_id: number; path: string } }
  | { Remove: { mount_id: number; path: string } }
  | { Rmdir: { mount_id: number; path: string } }
  | { Rename: { mount_id: number; old_path: string; new_path: string } }
  | {
      SetTimes: {
        mount_id: number;
        path: string | null;
        handle: number | null;
        follow_symlinks: boolean;
        atim: TimeSpec;
        mtim: TimeSpec;
      };
    }
  | { Readlink: { mount_id: number; path: string } }
  | { Symlink: { mount_id: number; target: string; link_path: string } }
  | { Link: { mount_id: number; old_path: string; new_path: string; follow_symlinks: boolean } };

/**
 * A mount served by open handle: one function answers each file request as the engine writes it.
 * A request that changes files and carries no value back, such as `Mkdir` or `Close`, is answered
 * with nothing, `"Unit"`, or an `Errno`, and a `Write` with `{ Written: n }`, from 0 to the bytes
 * it was given. Any other answer is a fault, and the change the function made may stand. A
 * request that carries a value back is answered with its one variant or an `Errno`: `Open` with
 * `{ Opened: { handle, stat } }`, `ReadAt` with `{ Bytes: bytes }`, the bytes a `Buffer`, a
 * `Uint8Array`, or an array of byte values, `StatPath` and `StatHandle` with `{ Stat: stat }`,
 * `ReaddirPage` with `{ DirPage: { entries, next_cursor } }`, and `Readlink` with
 * `{ LinkTarget: text }`. A link's target and a listing's names are text. Another variant, or
 * anything else in its place, is a fault, and so is a key that a stat, an `Opened`, a `DirPage`,
 * or a listing's entry `{ name, ino, file_type }` does not take.
 */
export interface HandleFileProvider {
  handle(request: FileRequest): unknown | Promise<unknown>;
}

/** A folder a program sees at `sandboxPath`, whose files `source` serves. */
export declare class Mount {
  /**
   * A mount that may be writable takes a path provider as a `WritableFileProvider`, so a function
   * that changes files and returns a value, such as the Map `map.set` gives, is refused here.
   */
  constructor(
    source: MemorySource | WritableFileProvider | HandleFileProvider,
    sandboxPath: string,
    options: { writable: true }
  );
  constructor(
    source: MemorySource | FileProvider | HandleFileProvider,
    sandboxPath: string,
    options?: { writable?: false }
  );
  constructor(
    source: MemorySource | WritableFileProvider | HandleFileProvider,
    sandboxPath: string,
    options?: { writable?: boolean }
  );
  readonly source: MemorySource | FileProvider | WritableFileProvider | HandleFileProvider;
  readonly sandboxPath: string;
  readonly writable: boolean;
  readonly kind: "memory" | "paths" | "handles";
}

/** What `tool()` takes. */
export interface ToolSpec {
  /** A letter, then up to 63 letters, digits, or underscores. */
  name: string;
  description: string;
  /** An object schema the arguments must fit, in the protocol's subset. */
  inputSchema: Record<string, unknown>;
  outputSchema?: Record<string, unknown> | null;
  /**
   * Answers a call. Bytes arrive as a Buffer where the schema says base64, and an integer
   * JavaScript cannot hold exactly as a BigInt. Throw `ToolError` or `ToolDenied` for the
   * program to read the message; any other throw reaches it as an internal error.
   */
  fn(args: any): unknown | Promise<unknown>;
  /** How long an async run waits for `fn`. */
  timeoutMs?: number | null;
  /** Whether `fn` checks its own input, so the schema is not checked here. */
  validatesInput?: boolean;
  readOnly?: boolean;
  destructive?: boolean;
  idempotent?: boolean;
  openWorld?: boolean;
}

export declare class Tool {
  private constructor();
  readonly name: string;
  readonly description: string;
  readonly inputSchema: Record<string, unknown>;
  readonly outputSchema: Record<string, unknown> | null;
  readonly timeoutMs: number | null;
  readonly validatesInput: boolean;
  readonly readOnly: boolean;
  readonly destructive: boolean;
  readonly idempotent: boolean;
  readonly openWorld: boolean;
}

/** A tool a program may call. */
export declare function tool(spec: ToolSpec): Tool;

/** A tool's failure the program reads as the tool's own error. */
export declare class ToolError extends Error {
  constructor(message: string);
  /** `ERR_WASIVERSE_TOOL_DENIED` on a `ToolDenied`. */
  readonly code: "ERR_WASIVERSE_TOOL_ERROR" | "ERR_WASIVERSE_TOOL_DENIED";
}

/** A denial of a tool call, by the gate or by the tool. It is a `ToolError`, read as a denial. */
export declare class ToolDenied extends ToolError {
  constructor(message: string);
  readonly code: "ERR_WASIVERSE_TOOL_DENIED";
}

/** One tool call, as the gate sees it. */
export interface ToolCall {
  seq: number;
  tool: Tool;
  arguments: any;
  requestBytes: number;
}

/** The options a run and a session share. A limit left out is the default; `null` is none. */
export interface CommonOptions {
  env?: Record<string, string>;
  /** The working folder: an absolute sandbox path a grant or a mount serves (`"/"` always is). */
  cwd?: string;
  /** A private folder as the program's `/` (`true`), or this host folder, writable. */
  root?: boolean | string | null;
  grants?: Grant[];
  mounts?: Mount[];
  /** Python's alone: folders added to its import path. */
  importPath?: string[];
  /** Python's alone: let it import from its working folder. */
  localImports?: boolean;
  maxMemoryBytes?: number | null;
  timeoutMs?: number | null;
  maxFuel?: number | bigint | null;
  maxOutputBytes?: number | null;
  maxFileCalls?: number | null;
  maxOpenFiles?: number | null;
  maxHostCallBytes?: number | null;
  /** The most bytes the writable mounts hold together, files open included, in the host's
   * memory. By default the smaller of `maxMemoryBytes` and 64 MiB. A number named here is not
   * limited by `maxMemoryBytes`. Unlike other limits, `null` gives the default, not no limit. */
  maxStagedBytes?: number | bigint | null;
  /** Answers each host call the program makes, or `null` for none. */
  onHostCall?: (
    request: Buffer
  ) => Buffer | Uint8Array | string | null | undefined | Promise<Buffer | Uint8Array | string | null | undefined>;
  /** Tools the program may call. */
  tools?: Tool[];
  /** Allows (`true`) or denies (`false`, or a thrown `ToolDenied`) each call before its tool runs. */
  gate?: (call: ToolCall) => boolean | Promise<boolean>;
  /** The most tool requests a run or a turn may send. Default 1000. */
  maxToolRequests?: number | null;
  /** The most request bytes a run or a turn may send. Default 16 MiB. */
  maxToolRequestBytes?: number | null;
  determinism?: Determinism;
  /** Python's alone: keep its last expression's value and each `display()` in `Completed`. */
  results?: boolean;
  /** With `results`, keep each figure shown too. */
  figures?: boolean;
}

export interface RunOptions extends CommonOptions {
  stdin?: Buffer | Uint8Array | string;
  outputKeep?: "head" | "tail";
  /** Receives each piece of output as it is written. */
  onOutput?: (chunk: OutputChunk) => void | Promise<void>;
  /** Stops an async run. */
  signal?: AbortSignal;
  /** A snapshot to start a catalog program from. For `js` and `perl`, open a session from it. */
  snapshot?: Snapshot;
}

/** A WebAssembly file of your own also names where it starts. */
export interface WasmRunOptions extends Omit<RunOptions, "snapshot" | "importPath" | "localImports"> {
  /** `"command"` (`_start`, the default), `"reactor"` (`_initialize`, then `run`), or an export's name. */
  entrypoint?: "command" | "reactor" | string;
  /** Let a WebAssembly file that imports the host call start with no `onHostCall` and no `tools`; its
   * requests are then told there is no host. */
  allowHostCall?: boolean;
  /** The largest file compiled, in bytes. Default 128 MiB. Nothing stops a compile once it
   * starts, so these two refuse a file before it does. */
  maxWasmBytes?: number | bigint | null;
  /** The highest estimated compile cost one function may have, an estimate computed from the
   * function's shape whose formula may change between releases. It guards against shapes known
   * to make a compile grow far faster than the file, and does not bound a compile's time or
   * memory. Default 1,000. */
  maxWasmFunctionCost?: number | bigint | null;
}

export interface SessionOptions extends CommonOptions {
  /** A snapshot to start from. */
  snapshot?: Snapshot;
  /** How long the session may go with no turn before it ends. Default 900000 (15 minutes). */
  idleTimeoutMs?: number | null;
  /** How long the session may live from its opening. Default `null`, no limit. */
  lifetimeMs?: number | null;
  /** How long the program's own shutdown may take at a close. Default 5000, which `null` also means. */
  shutdownTimeoutMs?: number | null;
}

/** One turn's input and limits. A limit left out is the session's; `null` lifts it for this turn. */
export interface TurnOptions {
  stdin?: Buffer | Uint8Array | string;
  timeoutMs?: number | null;
  maxFuel?: number | bigint | null;
  maxOutputBytes?: number | null;
  outputKeep?: "head" | "tail";
  /** Receives each piece of output as it is written. */
  onOutput?: (chunk: OutputChunk) => void | Promise<void>;
  signal?: AbortSignal;
}

/** One piece of output, as it was written. */
export interface OutputChunk {
  readonly stream: "stdout" | "stderr";
  readonly data: Buffer;
  /** Whether the stream reached its limit here. */
  readonly truncated: boolean;
}

export interface FileFault {
  method: string;
  path: string;
  error: string;
}

/**
 * One write that did not reach its folder. `at` is the `"call"`, a `"close"`, a `"sync"`, or the
 * `"end"` of the run or the turn. `cause` is `"read-only"`, `"denied"` by the folder, a `"fault"`
 * of your code, a `"limit"`, or `"stopped"`, a write a stop threw away.
 */
export interface RefusedWrite {
  mount: string;
  method: string;
  paths: string[];
  errno: string;
  at: RefusedAt;
  cause: RefusedCause;
}

/**
 * What a run's or a turn's file calls did. `calls` counts the file calls the program made to its
 * root, grants, and mounts, by name. `faults` and `refused` keep the first 1,000 of each, and
 * `refusedTotal` counts every refused write.
 */
export interface FileRecord {
  calls: Record<string, number>;
  faults: FileFault[];
  refused: RefusedWrite[];
  refusedTotal: number;
}

/** One tool request, as the record lists it. */
export interface ToolOutcome {
  seq: number;
  op: "list" | "call" | null;
  tool: string | null;
  /** `"ok"`, or the kind of failure the program was told. */
  outcome: string;
  message: string | null;
  requestBytes: number;
  responseBytes: number;
  /** An error not meant for the program: its first line. */
  fault: string | null;
  /** Whether the tool still ran when the program was answered. */
  abandoned: boolean;
}

/** Every tool request of a run or a turn counted, the first 1,000 listed. */
export interface ToolRecord {
  requests: number;
  outcomes: ToolOutcome[];
  unlisted: number;
  abandoned: number;
}

/** How a run or a session's turn ended. */
export declare class Completed {
  private constructor();
  readonly exitCode: number | null;
  readonly stopped: StopReason | null;
  readonly stdout: Buffer;
  readonly stderr: Buffer;
  readonly fuelUsed: number | null;
  /** The streams cut at the output limit. */
  readonly truncated: ("stdout" | "stderr")[];
  /** The SHA-256 of the memory of the snapshot the run or session started from, if any. */
  readonly snapshotMemorySha256: string | null;
  readonly files: FileRecord;
  /** The tool record, when the run or the session served tools. */
  readonly tools: ToolRecord | null;
  /** With `results`, the value of Python's last expression, if it had one. */
  readonly value: Display | null;
  /** With `results`, each other display, in the order sent. */
  readonly displays: readonly Display[];
  /** Whether a display was cut, refused, or not kept. */
  readonly displaysTruncated: boolean;
  /**
   * The most memory the program held, in bytes: its WebAssembly memories and tables at their
   * largest, the same on every platform, or 0 when it did not start. A turn counts from the
   * session's start.
   */
  readonly peakMemoryBytes: number;
}

/** One display Python sent. */
export declare class Display {
  private constructor();
  /** Its content by MIME type: text, or a Buffer for `image/png`. `text/plain` is always there. */
  readonly data: Readonly<Record<string, string | Buffer>>;
  /** The MIME types cut to fit. */
  readonly truncated: readonly string[];
  /** The bytes of standard output written before it. */
  readonly stdoutAt: number;
  /** The bytes of standard error written before it. */
  readonly stderrAt: number;
}

/** One catalog program. */
export interface Program {
  name: string;
  aliases: string[];
  version: string;
  license: string;
  description: string;
  /** Whether every file a run of the program reads is in the store. */
  downloaded: boolean;
  /** Whether the program keeps a live instance across turns. */
  sessions: boolean;
  /** Whether a session of the program can be saved and started from. */
  snapshots: boolean;
  /** Whether the program can call the host's tools. */
  tools: boolean;
  /** Whether the program lists the packages it carries. */
  packages: boolean;
}

/** One file a download checked against its pin and keeps in the store. */
export interface DownloadedFile {
  program: string;
  role: string;
  path: string;
  sha256: string;
  sizeBytes: number;
}

/** Where a snapshot came from. */
export interface SnapshotOrigin {
  program: string;
  madeFrom: string;
  code: string;
  codeSha256: string;
  codeFuelUsed: number | null;
  memoryBytes: number;
  memorySha256: string;
  home: string;
  sandboxPaths: string[];
  envNames: string[];
  wasmSha256: string;
  librarySha256: string;
  wasiverseVersion: string;
  madeAt: string;
  parentMemorySha256: string | null;
}

/** One package a program carries. */
export interface Package {
  name: string;
  version: string;
  imports: string[];
  /** One line: the name, the version, and the names it imports as, when it has any. */
  toString(): string;
}

/** What a snapshot is made from: code, or the packages to import (`null` for all of them). */
export type SnapshotFrom = { code: string } | { packages: string[] | null };

/** A session's memory, kept to start a session or a run of the same program from. */
export declare class Snapshot {
  private constructor();
  static load(path: string): Snapshot;
  readonly origin: SnapshotOrigin;
  /** The program's linear memory when the snapshot was taken. */
  readonly memory: Buffer;
  /** Save with owner-only permissions, replacing any file at `path` in one step. */
  save(path: string): void;
  /**
   * Check that the program that made the snapshot is in the store with the same files: the store
   * of the `Wasiverse` that made it, or the default one for a loaded snapshot.
   */
  check(): void;
}

/** One live instance of a catalog program, kept across turns. */
export declare class Session {
  private constructor();
  readonly program: string;
  /** Why the session ended, or will once its shutdown returns; `null` while it lives. A session past its idle time or its lifetime ends when this is read. */
  readonly endedReason: SessionEnd | null;
  /** How the program's own shutdown went once the session ended, or `null` before. */
  readonly shutdownOutcome: ShutdownOutcome | null;
  /**
   * Run `code` as one turn. A first turn whose working folder cannot be entered runs no code:
   * it ends the session and throws `ERR_WASIVERSE_SESSION_ENDED` with the program's line.
   */
  run(code: string, options?: TurnOptions): Completed;
  runAsync(code: string, options?: TurnOptions): Promise<Completed>;
  /** Keep the session's memory, between turns. Before a turn of its own has returned, a session is refused with `ERR_WASIVERSE_SNAPSHOT_FAILED`. */
  snapshot(): Snapshot;
  /** End the session; it never waits. A step under way is cancelled and ends the session `closed`, and a turn waiting on a gate or a tool settles. */
  close(): void;
  [Symbol.dispose](): void;
}

export interface Stats {
  compiled: number;
  loadedFromCache: number;
  writtenToCache: number;
  snapshotsMade: number;
  snapshotStarts: number;
  sessionsOpen: number;
  /** The threads running a tool call. Your tools run on JavaScript's own thread and are not counted. */
  toolThreadsRunning: number;
  /** The tool calls answered as timed out or cancelled that have not ended, across the process. */
  toolCallsLeftRunning: number;
}

/** A store of catalog programs, and the engines that run them and WebAssembly files of your own. */
export declare class Wasiverse {
  constructor(options?: WasiverseOptions);
  /** Fetch each named catalog program once, checking every file against its pin. */
  /** With `fromDir`, the release's files are read from that folder, not fetched. */
  download(names: string[], options?: { fromDir?: string }): Promise<DownloadedFile[]>;
  /** Run a downloaded catalog program by name or alias; it never downloads. */
  run(program: string, args?: string[], options?: RunOptions): Completed;
  runAsync(program: string, args?: string[], options?: RunOptions): Promise<Completed>;
  /** Run a WebAssembly file of your own: its bytes or a file's path; `args` is the list it sees, its name first. */
  runWasm(wasm: Buffer | Uint8Array | string, args?: string[], options?: WasmRunOptions): Completed;
  runWasmAsync(wasm: Buffer | Uint8Array | string, args?: string[], options?: WasmRunOptions): Promise<Completed>;
  /** Open a session of a downloaded catalog program by name or alias; it never downloads. */
  openSession(program: string, options?: SessionOptions): Session;
  /** Make a snapshot of `program` from code, or from the packages to import. */
  makeSnapshot(program: string, from: SnapshotFrom, options?: SessionOptions): Snapshot;
  /** The packages a program carries, read without starting it. Only Python has a listing. */
  packages(program: string): Package[];
  /** Every catalog program. */
  catalog(): Program[];
  /** The manual of any name the catalog answers to, or `null`. */
  manual(name: string): string | null;
  stats(): Stats;
}

export declare function download(
  names: string[],
  options?: { fromDir?: string }
): Promise<DownloadedFile[]>;
export declare function run(program: string, args?: string[], options?: RunOptions): Completed;
export declare function runAsync(program: string, args?: string[], options?: RunOptions): Promise<Completed>;
export declare function runWasm(wasm: Buffer | Uint8Array | string, args?: string[], options?: WasmRunOptions): Completed;
export declare function runWasmAsync(
  wasm: Buffer | Uint8Array | string,
  args?: string[],
  options?: WasmRunOptions
): Promise<Completed>;
export declare function openSession(program: string, options?: SessionOptions): Session;
export declare function makeSnapshot(program: string, from: SnapshotFrom, options?: SessionOptions): Snapshot;
export declare function packages(program: string): Package[];
export declare function catalog(): Program[];
export declare function manual(name: string): string | null;
/** The tool protocol's version, as the program sees it. */
export declare const PROTOCOL_VERSION: 1;
/** The name of an `Errno`, as a thrown error's `code` and the file record spell it. */
export type ErrnoName =
  | "EACCES"
  | "EBADF"
  | "EBUSY"
  | "ECANCELED"
  | "EDQUOT"
  | "EEXIST"
  | "EFBIG"
  | "EINVAL"
  | "EIO"
  | "EISDIR"
  | "ELOOP"
  | "ENAMETOOLONG"
  | "ENOENT"
  | "ENOSPC"
  | "ENOSYS"
  | "ENOTDIR"
  | "ENOTEMPTY"
  | "ENOTSUP"
  | "EPERM"
  | "EROFS"
  | "ESTALE"
  | "ETIMEDOUT"
  | "EXDEV";

/**
 * The errors a mount's code may give a file call. Each is one frozen value, so a string a mount
 * returns is always data. An errno from another copy of the library in the same process counts
 * too, but a structured clone or a JSON copy of one does not: throw an error whose `code` is the
 * errno's name where a value may have crossed such a copy. Return one from any method, a handle
 * provider's `handle` among them, or throw an error whose `code` is one or its name; any other
 * error is `EIO`.
 * `EOPNOTSUPP` is read as `ENOTSUP`. `String(Errno.ENOENT)` is `"ENOENT"`.
 */
export declare class Errno {
  private constructor();
  readonly name: ErrnoName;
  toString(): ErrnoName;
  toJSON(): ErrnoName;
  static readonly EACCES: Errno;
  static readonly EBADF: Errno;
  static readonly EBUSY: Errno;
  static readonly ECANCELED: Errno;
  static readonly EDQUOT: Errno;
  static readonly EEXIST: Errno;
  static readonly EFBIG: Errno;
  static readonly EINVAL: Errno;
  static readonly EIO: Errno;
  static readonly EISDIR: Errno;
  static readonly ELOOP: Errno;
  static readonly ENAMETOOLONG: Errno;
  static readonly ENOENT: Errno;
  static readonly ENOSPC: Errno;
  static readonly ENOSYS: Errno;
  static readonly ENOTDIR: Errno;
  static readonly ENOTEMPTY: Errno;
  static readonly ENOTSUP: Errno;
  static readonly EPERM: Errno;
  static readonly EROFS: Errno;
  static readonly ESTALE: Errno;
  static readonly ETIMEDOUT: Errno;
  static readonly EXDEV: Errno;
}
export declare function stats(): Stats;
/** The library's deterministic preset for a 32-byte seed: every field fixed. */
export declare function deterministic(seed: Buffer | Uint8Array): Required<Determinism>;

declare const defaultExport: {
  Wasiverse: typeof Wasiverse;
  Session: typeof Session;
  Snapshot: typeof Snapshot;
  Completed: typeof Completed;
  Display: typeof Display;
  MemorySource: typeof MemorySource;
  Mount: typeof Mount;
  Tool: typeof Tool;
  ToolError: typeof ToolError;
  ToolDenied: typeof ToolDenied;
  ERROR_CODES: typeof ERROR_CODES;
  tool: typeof tool;
  download: typeof download;
  run: typeof run;
  runAsync: typeof runAsync;
  runWasm: typeof runWasm;
  runWasmAsync: typeof runWasmAsync;
  openSession: typeof openSession;
  makeSnapshot: typeof makeSnapshot;
  packages: typeof packages;
  catalog: typeof catalog;
  manual: typeof manual;
  PROTOCOL_VERSION: typeof PROTOCOL_VERSION;
  Errno: typeof Errno;
  stats: typeof stats;
  deterministic: typeof deterministic;
};
export default defaultExport;
