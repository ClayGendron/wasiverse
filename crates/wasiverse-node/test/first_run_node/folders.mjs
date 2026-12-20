import { mkdirSync, readFileSync, writeFileSync } from "node:fs";

mkdirSync("data", { recursive: true });
mkdirSync("out", { recursive: true });
writeFileSync("data/sales.csv", "region,amount\neast,165\nwest,80\n");

const code = `
rows = open("/data/sales.csv").read().splitlines()[1:]
total = sum(int(row.split(",")[1]) for row in rows)
open("/out/total.txt", "w").write(str(total))
print("total", total)
`;
// data is read-only, and out is writable
const grants = [
  { hostPath: "data", sandboxPath: "/data" },
  { hostPath: "out", sandboxPath: "/out", writable: true },
];
const totaled = run("python", ["-c", code], { grants });
process.stdout.write(totaled.stdout);
console.log("out/total.txt holds", readFileSync("out/total.txt", "utf8"));
