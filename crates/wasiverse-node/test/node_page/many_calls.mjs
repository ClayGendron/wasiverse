import { runAsync } from "wasiverse";

// twenty requests, and at most four programs run at once
const requests = Array.from({ length: 20 }, (_, n) => n);
const answers = [];
const limits = { maxMemoryBytes: 256 << 20 };
async function worker() {
  for (let n = requests.shift(); n !== undefined; n = requests.shift()) {
    const done = await runAsync("python", ["-c", `print(${n} * ${n})`], limits);
    answers[n] = done.stdout.toString().trim();
  }
}
await Promise.all(Array.from({ length: 4 }, worker));
console.log(answers.length, "answers, the last", answers[19]);
