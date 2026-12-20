# Build an Agent Loop in Rust

An agent loop is a conversation in which a model writes code and your application runs it. The model sends a piece of code. You run it in the sandbox and send back what it printed. The model reads that and sends the next piece. The loop goes on until the model has its answer.

In this tutorial you build one loop in Rust, for one conversation about overdue invoices. The model writes Python, and wasiverse runs it.

This lesson is also written for [Python](agent-loop.md) and [Node and Bun](agent-loop-node.md).

You need Rust 1.97 or later, with wasiverse added by `cargo add wasiverse` and Python downloaded by `wv.download(&["python"])`, as [Your First Run in Rust](first-run-rust.md) shows. This program makes the download call itself, in `main`, so it needs a network connection the first time. Make a project and add two crates.

```sh
cargo new agent-loop
cd agent-loop
cargo add wasiverse serde_json
```

## The Loop in Five Steps

1. Tell the model what it can call and what it can import.
2. Open one session for the conversation, an interpreter kept alive from turn to turn.
3. Take the code the model sends and run it as a turn, one piece of code in the session.
4. Turn the result into the model's next message.
5. Repeat until the model answers, then close the session.

The blocks below are the parts of one program, in order. Put each in `src/main.rs` below the one before it. `main` comes last and calls each step in turn. Run the program once it is whole, with `cargo run`. Each step's output appears when the whole program runs at the end. The output under a step is what that step prints.

## What the Model Needs to Know

The model writes code for a machine it cannot see. It needs two lists before it starts. The first is the tools it can call, with their arguments. The second is the packages it can import. A model that guesses a tool's arguments gets a refusal. A model that guesses a package gets `ModuleNotFoundError`, because there is no `pip` in the sandbox and nothing can be installed.

Start with the data and the tool. The invoices are a file the program reads. Sending a reminder acts outside the sandbox. It is a tool, a function of your application that the program calls by name. A gate, your function that sees each tool call first, holds back any reminder over 1,000 for a person to approve.

```rust
use serde_json::json;
use wasiverse::tools::Value;
use wasiverse::{Error, Gate, Tool, ToolCall};

// the data the model works on
const INVOICES: &str = "customer,amount,days_late\nAcme,1200,45\nBirch,800,0\nCedar,300,12\n";

fn send_reminder() -> Result<Tool, Error> {
    let schema = json!({
        "type": "object",
        "properties": {
            "customer": {"type": "string", "description": "The customer's name."},
            "amount": {"type": "integer", "description": "The amount owed."},
        },
        "required": ["customer", "amount"],
    });
    let about = "Send a payment reminder.";
    Tool::new("send_reminder", about, schema, |args: Value| {
        let customer = args["customer"].as_str().unwrap_or_default();
        Ok(Value::from(format!("reminder sent to {customer}").as_str()))
    })
}

// a person approves any reminder over 1,000
fn gate() -> Gate {
    Gate::new(|call: &ToolCall| {
        if call.arguments["amount"].as_i64().unwrap_or(0) > 1000 {
            let message = "reminders over 1,000 need a person to approve them".to_string();
            return Err(Error::ToolDenied { message });
        }
        Ok(true)
    })
}
```

`send_reminder` describes the tool with a JSON Schema of its arguments, which wasiverse checks before the closure runs. The closure returns what the program reads. The gate returns `Ok(true)` to allow a call, and an `Error::ToolDenied` to deny it with a message the program reads.

`tell_the_model` writes the first message. `descriptor()` gives the tool as the program sees it, with its name, its description, and its schema. `wv.packages("python")` lists every package with its version and the names it imports as. Both go in the first message, with a few sentences that say how the loop works.

```rust
use wasiverse::Wasiverse;

const HOW_IT_WORKS: &str = "Answer by writing Python. Each message you send runs as one turn.
You read what it printed. Variables carry from turn to turn.
The invoices are in /data/invoices.csv. There is no network.
Call a tool as tools.<name>(...) after `from host import tools`.";

fn tell_the_model(wv: &Wasiverse) -> Result<String, Error> {
    let tool = serde_json::Value::from(send_reminder()?.descriptor());
    let packages: Vec<String> = wv
        .packages("python")?
        .iter()
        .map(|p| p.to_string())
        .collect();
    let system = [
        HOW_IT_WORKS.to_string(),
        format!("Tools you can call:\n{tool:#}"),
        format!("Packages you can import:\n{}", packages.join("\n")),
    ]
    .join("\n\n");
    // the first lines of what the model reads
    for line in system.lines().take(30) {
        println!("{line}");
    }
    Ok(system)
}
```

```text
Answer by writing Python. Each message you send runs as one turn.
You read what it printed. Variables carry from turn to turn.
The invoices are in /data/invoices.csv. There is no network.
Call a tool as tools.<name>(...) after `from host import tools`.

Tools you can call:
{
  "name": "send_reminder",
  "description": "Send a payment reminder.",
  "inputSchema": {
    "type": "object",
    "properties": {
      "customer": {
        "type": "string",
        "description": "The customer's name."
      },
      "amount": {
        "type": "integer",
        "description": "The amount owed."
      }
    },
    "required": [
      "customer",
      "amount"
    ]
  }
}

Packages you can import:
altair 6.3.0 (import altair)
```

The list goes on with one line per package. The model now knows the one tool, its arguments, and every name it may import. The program may pass the arguments by name or in the schema's order.

## A Stand-in for the Model

Your application sends the messages to a model and gets text back. This page cannot call a model. It uses a stand-in instead. `ask_model` returns the next piece of code from a list written in advance. Each piece is code a model might write, mistakes included.

Replace `ask_model` with a call to your model. It takes the messages so far and returns the code the model sent.

```rust
// code a model might write, one piece per turn
const SCRIPT: [&str; 4] = [
    "import pandas as pd\ninvoices = pd.read_csv('/data/invoices.csv')\nprint(invoices)",
    "late = invoices[invoices.overdue]\nprint(late)",
    "day = 0\nwhile invoices.days_late.max() > 0:\n    day += 1",
    "import pandas as pd
from host import ToolDenied, tools

invoices = pd.read_csv('/data/invoices.csv')
for row in invoices[invoices.days_late > 0].itertuples():
    try:
        print(tools.send_reminder(customer=row.customer, amount=row.amount))
    except ToolDenied:
        pass
",
];

struct Message {
    role: &'static str,
    content: String,
}

// replace this with a call to your model
fn ask_model(messages: &[Message]) -> String {
    let sent = messages.iter().filter(|m| m.role == "assistant").count();
    SCRIPT[sent].to_string()
}
```

A `Message` is a role and some text. Shape the messages the way your model takes them.

## One Session for the Conversation

A session keeps one interpreter alive across turns. The model loads the data in one turn and uses it in the next, as a person would at a Python prompt. Open one session per conversation. Two conversations never share one, because one could then read or change the other's variables.

```rust
use std::time::Duration;

use wasiverse::{Grant, Session, SessionOptions};

fn new_session(wv: &Wasiverse) -> Result<Session, Error> {
    let opts = SessionOptions {
        grants: vec![Grant::read_only("data", "/data")],
        tools: vec![send_reminder()?],
        gate: Some(gate()),
        timeout: Some(Some(Duration::from_secs(30))),
        max_fuel: Some(8_000_000_000),
        max_memory_bytes: Some(512 << 20),
        max_output_bytes: Some(20_000),
        ..SessionOptions::default()
    };
    wv.open_session("python", opts)
}
```

`SessionOptions` takes the same grants, tools, gate, and limits as a run. The time limit, the fuel, and the output limit apply to each turn on its own. The memory limit holds the interpreter for as long as the session lives.

- **The grant** gives the program the invoices, read-only, at `/data`.
- **The tools and the gate** let the program send reminders, and only the ones your gate allows.
- **The time limit** stops a turn after 30 seconds on the clock. A session's `timeout` is an `Option<Option<Duration>>`, and `Some(None)` would lift it.
- **The fuel** stops a turn after eight billion instructions. Loading pandas takes a little over half of that.
- **The memory limit** holds the interpreter to 512 MiB.
- **The output limit** keeps at most 20,000 bytes of each stream, about as much as you would send back to the model in one message.

[Set Limits](limits.md#a-starting-set) explains how to choose each one.

## What Goes Back to the Model

Every turn returns a `Completed`, the same result a run returns. The model needs four things from it.

- **How it ended.** `exit_code` is `Some(0)` for success and `Some(1)` when the code raised. When a limit stopped the turn, `exit_code` is `None` and `stopped` names the limit.
- **What it printed.** `stdout` is what the code printed, and `stderr` holds a traceback.
- **What was cut.** `truncated` names each stream that passed the output limit. The model should know it saw only part.
- **What the gate denied.** `tools` records every tool call the turn made. A program can catch a denial and say nothing, and the record still shows it.

`reply` turns a result into the model's next message. A `Conversation` holds the session and the messages, and `take_turn` runs one round of the loop.

```rust
use wasiverse::{Completed, OutputStream, TurnOptions};

fn reply(done: &Completed) -> String {
    let mut lines = vec![match &done.stopped {
        Some(limit) => format!("stopped by a limit: {limit}"),
        None => format!("exit status {}", done.exit_code.unwrap_or_default()),
    }];
    let streams = [
        ("stdout", &done.stdout, OutputStream::Stdout),
        ("stderr", &done.stderr, OutputStream::Stderr),
    ];
    for (name, bytes, stream) in streams {
        let text = String::from_utf8_lossy(bytes);
        if !text.is_empty() {
            lines.push(format!("{name}:\n{}", text.trim_end()));
        }
        if done.truncated.contains(&stream) {
            lines.push(format!("{name} was cut at 20,000 bytes"));
        }
    }
    for call in done.tools.iter().flat_map(|record| &record.outcomes) {
        if call.outcome == "denied" {
            let tool = call.tool.as_deref().unwrap_or_default();
            let message = call.message.as_deref().unwrap_or_default();
            lines.push(format!("{tool} was denied: {message}"));
        }
    }
    lines.join("\n")
}

struct Conversation {
    session: Session,
    messages: Vec<Message>,
}

impl Conversation {
    fn open(wv: &Wasiverse, system: String) -> Result<Self, Error> {
        let messages = vec![
            Message {
                role: "system",
                content: system,
            },
            Message {
                role: "user",
                content: "Remind every customer who is late.".to_string(),
            },
        ];
        Ok(Self {
            session: new_session(wv)?,
            messages,
        })
    }

    // one round of the loop: the model's code runs as a turn, and the reply goes back
    fn take_turn(&mut self) -> Result<Completed, Error> {
        let code = ask_model(&self.messages);
        self.messages.push(Message {
            role: "assistant",
            content: code.clone(),
        });
        let done = self.session.run(&code, TurnOptions::default())?;
        self.messages.push(Message {
            role: "user",
            content: reply(&done),
        });
        Ok(done)
    }

    fn last_reply(&self) -> &str {
        self.messages.last().map_or("", |m| m.content.as_str())
    }
}
```

## The First Turn

The model starts by loading the file and looking at it.

```rust
fn first_turn(chat: &mut Conversation) -> Result<(), Error> {
    chat.take_turn()?;
    println!("{}", chat.last_reply());
    Ok(())
}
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

```rust
fn turn_that_raises(chat: &mut Conversation) -> Result<(), Error> {
    chat.take_turn()?;
    println!("{}", chat.last_reply());
    println!("session ended: {:?}", chat.session.ended_reason());
    Ok(())
}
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
session ended: None
```

The error ended the turn, not the session. The exit status is 1, and the traceback is in `stderr`, as it would be in a terminal. Send it back as it is. The traceback names the line and the missing column, and that is what the model needs to fix its code. `ended_reason()` is still `None`, and `invoices` is still loaded for the next turn.

## When a Turn Hits a Limit

Now the model writes a loop whose condition never changes. It means to count days, but nothing in the loop changes `days_late`. Left alone, the loop would run forever.

```rust
fn turn_that_runs_forever(chat: &mut Conversation) -> Result<(), Error> {
    let done = chat.take_turn()?;
    println!("{}", chat.last_reply());
    println!("exit code: {:?}", done.exit_code);
    println!("session ended: {:?}", chat.session.ended_reason());
    // any later turn on this session is refused
    if let Err(error) = chat
        .session
        .run("print(len(invoices))", TurnOptions::default())
    {
        println!("{error}");
    }
    Ok(())
}
```

```text
stopped by a limit: out of fuel
exit code: None
session ended: Some("out of fuel")
the session has ended: out of fuel
```

The turn used its eight billion instructions and was stopped where it stood. A stopped turn has no exit code, and `stopped` names the limit. The time limit and the limit on file calls read the same way, as `"timeout"` and `"out of file calls"`.

A turn stopped at a limit, by a cancel, or by a trap ends the session. The limits are its time, its fuel, and its file calls. A trap is a fault in the program, such as `stack overflow`. The interpreter was cut off in the middle of its work, with its memory half changed, and it cannot safely go on. A turn whose code only raises an error does not end the session.

`ended_reason()` gives the reason, and it was `None` until now. Any later turn on this session returns `Error::SessionEnded`.

The memory is gone, and `invoices` with it. Open a new session, and tell the model that it starts empty. Otherwise the model's next turn uses `invoices` and fails with a `NameError`.

```rust
fn start_over(chat: &mut Conversation, wv: &Wasiverse) -> Result<(), Error> {
    chat.session = new_session(wv)?;
    if let Some(last) = chat.messages.last_mut() {
        last.content += "\nThe session was restarted. Nothing is loaded.";
    }
    Ok(())
}
```

A memory limit is different. A program that asks for more memory than the limit gets Python's `MemoryError`, which it can catch. The turn exits with status 1, and the session goes on.

## When the Gate Denies a Call

The model loads the file again and sends a reminder to each late customer. It catches a refusal and moves on without a word.

```rust
fn turn_the_gate_denies(chat: &mut Conversation) -> Result<(), Error> {
    let done = chat.take_turn()?;
    println!("{}", chat.last_reply());
    // every request the turn made, in order
    for call in done.tools.iter().flat_map(|record| &record.outcomes) {
        let op = call.op.as_deref().unwrap_or("-");
        let tool = call.tool.as_deref().unwrap_or("-");
        println!("{} {op} {tool} {}", call.seq, call.outcome);
    }
    Ok(())
}
```

```text
exit status 0
stdout:
reminder sent to Cedar
send_reminder was denied: reminders over 1,000 need a person to approve them
1 list - ok
2 call send_reminder denied
3 call send_reminder ok
```

Acme owes 1,200, and the gate denied its reminder before `send_reminder` ran. In the program, the denial arrived as a `ToolDenied` exception with your gate's message. The program caught it and printed nothing. Without the record, the model would think every late customer was reminded.

The last lines are the record, one line for each request the turn made. The first request is the program asking which tools exist, which `from host import tools` does once per session. Each later line is one call. Numbers start again at 1 on each turn.

Tell the model what was denied and why, as `reply` does. Then decide what happens next. Here, your application would ask a person to approve Acme's reminder. The gate's message is meant for the model to read. Make it say what the model can do instead.

## When to Open a Fresh Session

Keep one session for as long as the conversation lasts. Open a new one in four cases.

- **A new conversation starts.** It must not see the last one's variables.
- **The session has ended.** A turn stopped at a limit, by a cancel, or by a trap ends the session, and so does a session left idle too long. Check `ended_reason()` before a turn. Tell the model it starts empty.
- **The model asks to start over.** A fresh interpreter is the simplest clean slate.
- **The session holds memory you need back.** A session keeps its interpreter's memory until it ends.

A session with no turn for 15 minutes ends on its own. Set `idle_timeout` in `SessionOptions` to change that. When every conversation loads the same data first, load it once and start each session from a snapshot, as [Keep a Session](sessions.md#one-session-per-conversation) shows.

## Closing

Close the session when the conversation ends. Its memory is freed at once, instead of after the idle limit.

```rust
fn close(chat: Conversation) {
    chat.session.close();
    println!("{:?}", chat.session.ended_reason());
}
```

```text
Some("closed")
```

Dropping a `Session` closes it too. A loop that serves many conversations keeps each session in a map by conversation, and closes each one when its conversation ends.

## Run the Loop

`main` writes the invoices and opens the store, the folder on your machine where wasiverse keeps programs. `download` fetches Python into it the first time and checks every file against its pin. Then `main` calls each step in order.

```rust
fn main() -> Result<(), Error> {
    std::fs::create_dir_all("data")?;
    std::fs::write("data/invoices.csv", INVOICES)?;
    let wv = Wasiverse::new()?;
    wv.download(&["python"])?;
    let system = tell_the_model(&wv)?;
    let mut chat = Conversation::open(&wv, system)?;
    first_turn(&mut chat)?;
    turn_that_raises(&mut chat)?;
    turn_that_runs_forever(&mut chat)?;
    start_over(&mut chat, &wv)?;
    turn_the_gate_denies(&mut chat)?;
    close(chat);
    Ok(())
}
```

Run it with `cargo run`. It prints the output of each step above, in order.

## What You Did

You told a model its tool and its packages, and ran each piece of its code as a turn in one session. You sent back what each turn did. You saw a raised error leave the session alive, and a turn stopped at its fuel end it. You opened a new session, saw the gate deny a call the program hid, and closed the session at the end.

[When a Run Fails](when-a-run-fails.md) lists every way a turn can stop. [A Run or a Session](run-or-session.md) weighs a session against a fresh run for each piece of code. [Rust](rust.md) lists every name the crate offers.

## In One Line

Tell the model its tools and packages, run each piece of its code as a turn in one session per conversation, and send back the exit status, the output, the limit that stopped it, and every call the gate denied.
