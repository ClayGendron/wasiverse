// a run went well when nothing stopped it, it exited 0, and no output was cut
const wentWell = (done) =>
  done.stopped === null && done.exitCode === 0 && done.truncated.length === 0;

const fine = run("python", ["-c", "print('done')"]);
const raised = run("python", ["-c", "1 / 0"]);
const cut = run("python", ["-c", "print('x' * 100)"], { maxOutputBytes: 10 });
for (const [name, done] of Object.entries({ fine, raised, cut })) {
  const { stopped, exitCode, truncated } = done;
  console.log(`${name}:`, wentWell(done), stopped, exitCode, JSON.stringify(truncated));
}
