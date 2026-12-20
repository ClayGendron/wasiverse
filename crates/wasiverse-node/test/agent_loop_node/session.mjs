import { openSession } from "wasiverse";

function newSession() {
  return openSession("python", {
    grants: [{ hostPath: "data", sandboxPath: "/data" }],
    tools: [sendReminder],
    gate,
    timeoutMs: 30_000,
    maxFuel: 8_000_000_000,
    maxMemoryBytes: 512 << 20,
    maxOutputBytes: 20_000,
  });
}

let session = newSession();
