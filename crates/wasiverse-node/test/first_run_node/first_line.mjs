import { run } from "wasiverse";

// run one line of Python and read what it printed
const first = run("python", ["-c", "print(6 * 7)"]);
process.stdout.write(first.stdout);
console.log("exit code:", first.exitCode);
