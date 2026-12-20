// a write to a read-only folder, and a file no grant holds
for (const line of ["open('/data/sales.csv', 'w')", "open('/etc/passwd')"]) {
  const refused = run("python", ["-c", line], { grants });
  console.log(refused.stderr.toString().trim().split("\n").at(-1));
}
