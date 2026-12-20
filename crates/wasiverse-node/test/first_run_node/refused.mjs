import { existsSync } from "node:fs";

// data is read-only, so this write is refused
const refused = run("python", ["-c", "open('/data/notes.txt', 'w')"], { grants });
console.log("exit code:", refused.exitCode);
console.log(refused.stderr.toString().trim().split("\n").at(-1));
console.log("data/notes.txt exists:", existsSync("data/notes.txt"));
