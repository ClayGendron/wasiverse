import { mkdirSync, readFileSync, writeFileSync } from "node:fs";

// a file to read, and a folder to write in
mkdirSync("data", { recursive: true });
writeFileSync("data/sales.csv", "region,amount\neast,165\nwest,80\n");
mkdirSync("out", { recursive: true });

const code = `
import csv
rows = list(csv.DictReader(open("/data/sales.csv")))
total = sum(int(row["amount"]) for row in rows)
open("/out/total.txt", "w").write(str(total))
print("total", total)
`;
const grants = [
  { hostPath: "data", sandboxPath: "/data" },
  { hostPath: "out", sandboxPath: "/out", writable: true },
];
const totaled = run("python", ["-c", code], { grants });
process.stdout.write(totaled.stdout);
console.log("out/total.txt holds", readFileSync("out/total.txt", "utf8"));
