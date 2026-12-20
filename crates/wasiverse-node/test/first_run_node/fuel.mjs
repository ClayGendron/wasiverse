// a loop that never ends, stopped after a billion instructions
const runaway = run("python", ["-c", "while True: pass"], { maxFuel: 1_000_000_000 });
console.log("stopped:", runaway.stopped);
console.log("exit code:", runaway.exitCode);
