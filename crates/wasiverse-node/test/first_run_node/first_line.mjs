import { download, run } from "wasiverse";

// fetch Python once, then run one line of it
await download(["python"]);
const first = run("python", ["-c", "print(6 * 7)"]);
process.stdout.write(first.stdout);
console.log("exit code:", first.exitCode);
