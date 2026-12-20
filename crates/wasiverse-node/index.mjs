import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const api = require("./index.cjs");

export const {
  PROTOCOL_VERSION,
  Errno,
  Wasiverse,
  Session,
  Snapshot,
  Completed,
  Display,
  MemorySource,
  Mount,
  Tool,
  ToolError,
  ToolDenied,
  ERROR_CODES,
  tool,
  deterministic,
  download,
  run,
  runAsync,
  runWasm,
  runWasmAsync,
  openSession,
  makeSnapshot,
  packages,
  catalog,
  manual,
  stats,
} = api;

export default api;
