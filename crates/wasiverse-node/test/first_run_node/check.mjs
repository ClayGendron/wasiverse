// a run went well when nothing stopped it, it exited 0, and no output was cut
const wentWell = (done) =>
  done.stopped === null && done.exitCode === 0 && done.truncated.length === 0;

const long = run("python", ["-c", "print('x' * 100)"], { maxOutputBytes: 10 });
console.log("cut:", long.truncated.join(", "), "and exit code:", long.exitCode);
for (const [name, done] of Object.entries({ first, totaled, refused, runaway, long })) {
  console.log(name, wentWell(done));
}
