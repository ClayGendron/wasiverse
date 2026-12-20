# Build an Agent Loop in Node and Bun

An agent loop is a conversation in which a model writes code and your application runs it. The model sends a piece of code. You run it in the sandbox and send back what it printed. The model reads that and sends the next piece. The loop goes on until the model has its answer.

In this tutorial you build one loop in JavaScript, for one conversation about overdue invoices. The model writes Python, and wasiverse runs it.

This lesson is also written for [Python](agent-loop.md) and [Rust](agent-loop-rust.md).

You need Node 22 or later, or Bun 1.2 or later, with wasiverse installed by `npm install wasiverse` and Python downloaded by `await download(["python"])`, as [Your First Run in Node and Bun](first-run-node.md) shows.

## The Loop in Five Steps

1. Tell the model what it can call and what it can import.
2. Open one session for the conversation, an interpreter kept alive from turn to turn.
3. Take the code the model sends and run it as a turn, one piece of code in the session.
4. Turn the result into the model's next message.
5. Repeat until the model answers, then close the session.

Make a file named `agent-loop.mjs`. Each block below adds code to the end of it, and together they make one script. Run it with `node agent-loop.mjs`, or with `bun agent-loop.mjs`. The output under each block is what that block adds.

## What the Model Needs to Know

The model writes code for a machine it cannot see. It needs two lists before it starts. The first is the tools it can call, with their arguments. The second is the packages it can import. A model that guesses a tool's arguments gets a refusal. A model that guesses a package gets `ModuleNotFoundError`, because nothing can be installed in the sandbox.

Start with the data and the tool. The invoices are a file the program reads. Sending a reminder acts outside the sandbox, so it is a tool, a function of your application that the program calls by name. `tool` makes one from a name, a description, the JSON Schema of its arguments, and the function. A gate is your function that sees each tool call first. This one holds back any reminder over 1,000 for a person to approve. It throws `ToolDenied` with a message the program reads.

```js
import { mkdirSync, writeFileSync } from "node:fs";
import { ToolDenied, tool } from "wasiverse";

// the data the model works on
mkdirSync("data", { recursive: true });
writeFileSync(
  "data/invoices.csv",
  "customer,amount,days_late\nAcme,1200,45\nBirch,800,0\nCedar,300,12\n"
);

const sendReminder = tool({
  name: "send_reminder",
  description: "Send a payment reminder.",
  inputSchema: {
    type: "object",
    properties: {
      customer: { type: "string", description: "The customer's name." },
      amount: { type: "integer", description: "The amount owed." },
    },
    required: ["customer", "amount"],
  },
  fn: ({ customer }) => `reminder sent to ${customer}`,
});

// a person approves any reminder over 1,000
function gate(call) {
  if (call.arguments.amount > 1000) {
    throw new ToolDenied("reminders over 1,000 need a person to approve them");
  }
  return true;
}
```

This block prints nothing.

The program calls a tool as a Python function whose arguments are the properties of its schema. `describe` writes the tool that way, from the name, the description, and the schema you gave `tool`. `packages("python")` lists every package with its version and the names it imports as. Put both in the first message, with a few sentences that say how the loop works.

```js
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
```

```text
Answer by writing Python. Each message you send runs as one turn.
You read what it printed. Variables carry from turn to turn.
The invoices are in /data/invoices.csv. There is no network.

Tools you can call, after from host import ToolDenied, tools:
tools.send_reminder(customer: str, amount: int)
    Send a payment reminder.
    customer: The customer's name.
    amount: The amount owed.

Packages you can import:
altair 6.3.0 (import altair)
```

The list goes on with one line per package. The model now knows the one tool, its arguments, and every name it may import.

## A Stand-in for the Model

Your application sends the messages to a model and gets text back. This page cannot call a model, so it uses a stand-in. `askModel` returns the next piece of code from a list written in advance. Each piece is code a model might write, mistakes included.

```js
// code a model might write, one piece per turn
const SCRIPT = [
  "import pandas as pd\ninvoices = pd.read_csv('/data/invoices.csv')\nprint(invoices)",
  "late = invoices[invoices.overdue]\nprint(late)",
  "day = 0\nwhile invoices.days_late.max() > 0:\n    day += 1",
  `import pandas as pd
from host import ToolDenied, tools

invoices = pd.read_csv('/data/invoices.csv')
for row in invoices[invoices.days_late > 0].itertuples():
    try:
        print(tools.send_reminder(row.customer, row.amount))
    except ToolDenied:
        pass
`,
];

// replace this with a call to your model
function askModel(messages) {
  const sent = messages.filter((message) => message.role === "assistant");
  return SCRIPT[sent.length];
}
```

Replace `askModel` with a call to your model. It takes the messages so far and returns the code the model sent.

## One Session for the Conversation

A session keeps one interpreter alive across turns. The model loads the data in one turn and uses it in the next, as a person would at a Python prompt. Open one session per conversation. Two conversations never share one, because one could then read or change the other's variables.

`openSession` takes the same grants, tools, gate, and limits as a run.

```js
import { openSession } from "wasiverse";

function newSession() {
  return openSession("python", {
    grants: [{ hostPath: "data", sandboxPath: "/data" }],
    tools: [sendReminder],
    gate,
    timeoutMs: 30_000,
    maxFuel: 8_000_000_000,
    maxMemoryBytes: 512 << 20,
    maxOutputBytes: 20_000,
  });
}

let session = newSession();
```

Each option has one reason.

- **The grant** gives the program the invoices, read-only, at `/data`.
- **The tools and the gate** let the program send reminders, and only the ones your gate allows.
- **The time limit** stops a turn after 30 seconds on the clock, even one that only waits.
- **The fuel** stops a turn after eight billion instructions. Loading pandas takes a little over half of that.
- **The memory limit** holds the interpreter to 512 MiB for as long as the session lives.
- **The output limit** keeps at most 20,000 bytes of each stream, about as much as you would send a model in one message.

The time, fuel, and output limits apply to each turn on its own. [Set Limits](limits.md) shows how to choose them for your own work.

## What Goes Back to the Model

Every turn returns a result, the same `Completed` a run returns. The model needs four things from it.

- **How it ended.** `exitCode` is 0 for success and 1 when the code raised an error. When a limit stopped the turn, `exitCode` is `null` and `stopped` names the limit.
- **What it printed.** `stdout` is what the code printed, and `stderr` holds a traceback.
- **What was cut.** `truncated` names each stream that passed the output limit. The model should know it saw only part.
- **What the gate denied.** `tools` records every tool call the turn made. A program can catch a denial and say nothing, and the record still shows it.

`reply` turns a result into the model's next message. `takeTurn` runs one round of the loop. It runs the turn with `runAsync`, which leaves the JavaScript thread free while the code runs.

```js
function reply(done) {
  const lines = [];
  if (done.stopped !== null) lines.push(`stopped by a limit: ${done.stopped}`);
  else lines.push(`exit status ${done.exitCode}`);
  for (const name of ["stdout", "stderr"]) {
    const text = done[name].toString().trimEnd();
    if (text) lines.push(`${name}:\n${text}`);
    if (done.truncated.includes(name)) lines.push(`${name} was cut at 20,000 bytes`);
  }
  for (const call of done.tools.outcomes) {
    if (call.outcome !== "denied") continue;
    lines.push(`${call.tool} was denied: ${call.message}`);
  }
  return lines.join("\n");
}

const messages = [
  { role: "system", content: system },
  { role: "user", content: "Remind every customer who is late." },
];

async function takeTurn() {
  const code = askModel(messages);
  messages.push({ role: "assistant", content: code });
  const done = await session.runAsync(code);
  messages.push({ role: "user", content: reply(done) });
  return done;
}
```

The messages are a list of objects with a role and some text. Shape them the way your model takes them.

## The First Turn

The model starts by loading the file and looking at it.

```js
let done = await takeTurn();
console.log(messages.at(-1).content);
```

```text
exit status 0
stdout:
  customer  amount  days_late
0     Acme    1200         45
1    Birch     800          0
2    Cedar     300         12
```

The model now knows the columns. `pd` and `invoices` stay in the session's memory for the next turn.

## When the Code Raises

Models make mistakes. Here the model guesses a column named `overdue`, and the table has none.

```js
done = await takeTurn();
console.log(messages.at(-1).content);
```

```text
exit status 1
stderr:
Traceback (most recent call last):
  File "<turn 2>", line 1, in <module>
    late = invoices[invoices.overdue]
                    ^^^^^^^^^^^^^^^^
  File "/usr/local/lib/python315.zip/pandas/core/generic.py", line 6434, in __getattr__
AttributeError: 'DataFrame' object has no attribute 'overdue'
```

The error ended the turn, not the session. The exit status is 1, and the traceback is in `stderr`, as it would be in a terminal. Send it back as it is. The traceback names the line and the missing column, and that is what the model needs to fix its code. `invoices` is still loaded for the next turn.

## When a Turn Hits a Limit

Now the model writes a loop whose condition never changes. It means to count days, but nothing in the loop changes `days_late`. Left alone, the loop would run forever.

```js
done = await takeTurn();
console.log(messages.at(-1).content);
console.log("exit code:", done.exitCode);
console.log("session ended:", session.endedReason);
```

```text
stopped by a limit: out of fuel
exit code: null
session ended: out of fuel
```

The turn used its eight billion instructions and was stopped where it stood. A stopped turn has no exit code, and `stopped` names the limit. The time limit and the limit on file calls read the same way, as `"timeout"` and `"out of file calls"`.

A turn stopped at a limit, by a cancel, or by a trap ends the session. The limits are its time, its fuel, and its file calls. A trap is a fault in the program, such as `stack overflow`. The interpreter was cut off in the middle of its work, with its memory half changed, and it cannot safely go on. A turn whose code only raises an error does not end the session.

`session.endedReason` holds the reason, and it was `null` until now. Any further turn on this session throws an error whose code is `ERR_WASIVERSE_SESSION_ENDED`.

```js
try {
  session.run("print(len(invoices))");
} catch (err) {
  console.log(err.code);
  console.log(err.message);
}
```

```text
ERR_WASIVERSE_SESSION_ENDED
the session has ended: out of fuel
```

The memory is gone, and `invoices` with it. Open a new session, and tell the model that it starts empty. Otherwise the model's next turn uses `invoices` and fails with a `NameError`.

```js
session = newSession();
messages.at(-1).content += "\nThe session was restarted. Nothing is loaded.";
```

This block prints nothing.

A memory limit is different. A program that asks for more memory than the limit gets Python's `MemoryError`, which it can catch. The turn exits with status 1, and the session goes on.

## When the Gate Denies a Call

The model loads the file again and sends a reminder to each late customer. It catches a refusal and moves on without a word.

```js
done = await takeTurn();
console.log(messages.at(-1).content);
```

```text
exit status 0
stdout:
reminder sent to Cedar
send_reminder was denied: reminders over 1,000 need a person to approve them
```

Acme owes 1,200, and the gate denied its reminder before `sendReminder` ran. In the program, the denial arrived as a `ToolDenied` exception with your gate's message. The program caught it and printed nothing. Without the record, the model would think every late customer was reminded.

The record lists every request the turn made.

```js
for (const call of done.tools.outcomes) {
  console.log(call.seq, call.op, call.tool, call.outcome);
}
```

```text
1 list null ok
2 call send_reminder denied
3 call send_reminder ok
```

The first request is the program asking which tools exist, which `from host import tools` does once per session. Each later line is one call. Numbers start again at 1 on each turn.

Tell the model what was denied and why, as `reply` does. Then decide what happens next. Here, your application would ask a person to approve Acme's reminder. The gate's message is meant for the model to read. Make it say what the model can do instead.

## When to Open a Fresh Session

Keep one session for as long as the conversation lasts. Open a new one in four cases.

- **A new conversation starts.** It must not see the last one's variables.
- **The session has ended.** A turn stopped at a limit, by a cancel, or by a trap ends the session, and so does a session left idle too long. Check `session.endedReason` before a turn. Tell the model it starts empty.
- **The model asks to start over.** A fresh interpreter is the simplest clean slate.
- **The session holds memory you need back.** A session keeps its interpreter's memory until it ends.

A session with no turn for 15 minutes ends on its own. Set `idleTimeoutMs` when you open the session to change that. When every conversation loads the same data first, load it once and start each session from a snapshot, as [Keep a Session](sessions.md#one-session-per-conversation) shows.

## Closing

Close the session when the conversation ends. Its memory is freed at once, instead of after the idle limit.

```js
session.close();
console.log(session.endedReason);
```

```text
closed
```

A loop that serves many conversations keeps each session in a `Map` by conversation, and closes each one when its conversation ends.

## What You Did

You told a model its tool and its packages, and ran each piece of its code as a turn in one session. You sent back what each turn did. You saw a raised error leave the session alive, and a turn stopped at its fuel end it. You opened a new session, saw the gate deny a call the program hid, and closed the session at the end.

[When a Run Fails](when-a-run-fails.md) lists every way a turn can stop. [A Run or a Session](run-or-session.md) weighs a session against a fresh run for each piece of code. [Node and Bun](node.md) lists every option.

## In One Line

Tell the model its tools and packages, run each piece of its code as a turn in one session per conversation, and send back the exit status, the output, the limit that stopped it, and every call the gate denied.
