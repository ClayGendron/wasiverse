import { packages } from "wasiverse";

const PYTHON_TYPES = { string: "str", integer: "int" };

// a tool as the Python call the model writes, with what each argument means
function describe(t) {
  const args = Object.entries(t.inputSchema.properties);
  const params = args.map(([name, arg]) => `${name}: ${PYTHON_TYPES[arg.type]}`);
  return [
    `tools.${t.name}(${params.join(", ")})`,
    `    ${t.description}`,
    ...args.map(([name, arg]) => `    ${name}: ${arg.description}`),
  ].join("\n");
}

const system = [
  "Answer by writing Python. Each message you send runs as one turn.\n" +
    "You read what it printed. Variables carry from turn to turn.\n" +
    "The invoices are in /data/invoices.csv. There is no network.",
  "Tools you can call, after from host import ToolDenied, tools:\n" +
    describe(sendReminder),
  "Packages you can import:\n" + packages("python").join("\n"),
].join("\n\n");

// the first lines of what the model reads
console.log(system.split("\n").slice(0, 12).join("\n"));
