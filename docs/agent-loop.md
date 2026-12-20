# Build an Agent Loop in Python

An agent loop is a conversation in which a model writes code and your application runs it. The model sends a piece of code. You run it in the sandbox and send back what it printed. The model reads that and sends the next piece. The loop goes on until the model has its answer.

In this tutorial you build one loop in Python, for one conversation about overdue invoices. The model writes Python, and wasiverse runs it. The loop uses the pieces from [Offer Tools](tools.md) and [Keep a Session](sessions.md), and adds the model's side.

This lesson is also written for [Node and Bun](agent-loop-node.md) and [Rust](agent-loop-rust.md).

You need Python 3.11 or later, with wasiverse installed by `pip install wasiverse` and Python downloaded by `wasiverse.download("python")`, as [Your First Run in Python](first-run.md) shows.

## The Loop in Five Steps

1. Tell the model what it can call and what it can import.
2. Open one session for the conversation, an interpreter kept alive from turn to turn.
3. Take the code the model sends and run it as a turn, one piece of code in the session.
4. Turn the result into the model's next message.
5. Repeat until the model answers, then close the session.

Write each block into one script, `agent_loop.py`, below the one before it, and run it after each step. The script runs from the start each time. The output under each block is what that block adds.

## What the Model Needs to Know

The model writes code for a machine it cannot see. It needs two lists before it starts. The first is the tools it can call, with their arguments. The second is the packages it can import. A model that guesses a tool's arguments gets a refusal. A model that guesses a package gets `ModuleNotFoundError`, because there is no `pip` in the sandbox and nothing can be installed.

Start with the data and the tool. The invoices are a file the program reads. Sending a reminder acts outside the sandbox. It is a tool, a function of your application that the program calls by name. A gate, your function that sees each tool call first, holds back any reminder over 1,000 for a person to approve.

```python
from pathlib import Path

import wasiverse
from wasiverse import Grant
from wasiverse.tools import ToolCall, ToolDenied, stubs, tool

# the data the model works on
Path("data").mkdir(exist_ok=True)
Path("data/invoices.csv").write_text(
    "customer,amount,days_late\nAcme,1200,45\nBirch,800,0\nCedar,300,12\n"
)


@tool
def send_reminder(customer: str, amount: int) -> str:
    """Send a payment reminder.

    Args:
        customer: The customer's name.
        amount: The amount owed.
    """
    return f"reminder sent to {customer}"


def gate(call: ToolCall) -> bool:
    if call.arguments["amount"] > 1000:
        raise ToolDenied("reminders over 1,000 need a person to approve them")
    return True
```

`stubs` renders the tools as the program will see them, as Python `def` lines with their docstrings. `wasiverse.packages("python")` lists every package with its version and the names it imports as. Put both in the first message, with a few sentences that say how the loop works.

```python
packages = wasiverse.packages("python")
system = "\n\n".join([
    "Answer by writing Python. Each message you send runs as one turn.\n"
    "You read what it printed. Variables carry from turn to turn.\n"
    "The invoices are in /data/invoices.csv. There is no network.",
    "Tools you can call:\n" + stubs([send_reminder]),
    "Packages you can import:\n" + "\n".join(map(str, packages)),
])

# the first lines of what the model reads
print(*system.splitlines()[:18], sep="\n")
```

```text
Answer by writing Python. Each message you send runs as one turn.
You read what it printed. Variables carry from turn to turn.
The invoices are in /data/invoices.csv. There is no network.

Tools you can call:
from host import tools

def send_reminder(customer: str, amount: int) -> str:
    """Send a payment reminder.

    Args:
        customer: The customer's name.
        amount: The amount owed.
    """


Packages you can import:
altair 6.3.0 (import altair)
```

The list goes on with one line per package. The model now knows the one tool, its arguments, and every name it may import.

## A Stand-in for the Model

Your application sends the messages to a model and gets text back. This page cannot call a model. It uses a stand-in instead. `ask_model` returns the next piece of code from a list written in advance. Each piece is code a model might write, mistakes included.

Replace `ask_model` with a call to your model. It takes the messages so far and returns the code the model sent.

```python
# code a model might write, one piece per turn
SCRIPT = [
    "import pandas as pd\ninvoices = pd.read_csv('/data/invoices.csv')\nprint(invoices)",
    "late = invoices[invoices.overdue]\nprint(late)",
    "day = 0\nwhile invoices.days_late.max() > 0:\n    day += 1",
    """import pandas as pd
from host import ToolDenied, tools

invoices = pd.read_csv('/data/invoices.csv')
for row in invoices[invoices.days_late > 0].itertuples():
    try:
        print(tools.send_reminder(row.customer, row.amount))
    except ToolDenied:
        pass
""",
]


# replace this with a call to your model
def ask_model(messages: list[dict]) -> str:
    sent = [m for m in messages if m["role"] == "assistant"]
    return SCRIPT[len(sent)]
```

## One Session for the Conversation

A session keeps one interpreter alive across turns. The model loads the data in one turn and uses it in the next, as a person would at a Python prompt. Open one session per conversation. Two conversations never share one, because one could then read or change the other's variables.

The session takes the same grants, tools, gate, and limits as a run. The time limit, the fuel, and the output limit apply to each turn on its own. The memory limit holds the interpreter for as long as the session lives.

```python
def new_session() -> wasiverse.Session:
    return wasiverse.open_session(
        "python",
        grants=[Grant("data", "/data")],
        tools=[send_reminder],
        gate=gate,
        timeout_s=30,
        max_fuel=8_000_000_000,
        max_memory_bytes=512 * 1024 * 1024,
        max_output_bytes=20_000,
    )


session = new_session()
```

Each option has one reason.

- **The grant** gives the program the invoices, read-only, at `/data`.
- **The tools and the gate** let the program send reminders, and only the ones your gate allows.
- **The time limit** stops a turn after 30 seconds on the clock.
- **The fuel** stops a turn after eight billion instructions, a little under twice what loading pandas takes.
- **The memory limit** holds the interpreter to 512 MiB.
- **The output limit** keeps at most 20,000 bytes of each stream, about what you would send back to the model in one message.

[Set Limits](limits.md) shows how to choose each limit for your own work.

## What Goes Back to the Model

Every turn returns a result, the same `Completed` a run returns. The model needs four things from it.

- **How it ended.** `exit_code` is 0 for success and 1 when the code raised. When a limit stopped the turn, `exit_code` is `None` and `stopped` names the limit.
- **What it printed.** `stdout` is what the code printed, and `stderr` holds a traceback.
- **What was cut.** `truncated` names each stream that passed the output limit. The model should know it saw only part.
- **What the gate denied.** `tools` records every tool call the turn made. A program can catch a denial and say nothing, and the record still shows it.

`reply` turns a result into the model's next message. `take_turn` runs one round of the loop.

```python
def reply(done: wasiverse.Completed) -> str:
    if done.stopped is not None:
        lines = [f"stopped by a limit: {done.stopped}"]
    else:
        lines = [f"exit status {done.exit_code}"]
    for name in ("stdout", "stderr"):
        text = getattr(done, name).decode(errors="replace")
        if text:
            lines.append(f"{name}:\n{text.rstrip()}")
        if name in done.truncated:
            lines.append(f"{name} was cut at 20,000 bytes")
    for call in done.tools.outcomes:
        if call.outcome == "denied":
            lines.append(f"{call.tool} was denied: {call.message}")
    return "\n".join(lines)


messages = [
    {"role": "system", "content": system},
    {"role": "user", "content": "Remind every customer who is late."},
]


def take_turn() -> wasiverse.Completed:
    code = ask_model(messages)
    messages.append({"role": "assistant", "content": code})
    done = session.run(code)
    messages.append({"role": "user", "content": reply(done)})
    return done
```

The messages are a list of dictionaries with a role and some text. Shape them the way your model takes them.

## The First Turn

The model starts by loading the file and looking at it.

```python
done = take_turn()
print(messages[-1]["content"])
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

```python
done = take_turn()
print(messages[-1]["content"])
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

```python
done = take_turn()
print(messages[-1]["content"])
print("exit code:", done.exit_code)
print("session ended:", session.ended_reason)
```

```text
stopped by a limit: out of fuel
exit code: None
session ended: out of fuel
```

The turn used its eight billion instructions and was stopped where it stood. A stopped turn has no exit code, and `stopped` names the limit. The time limit and the limit on file calls read the same way, as `"timeout"` and `"out of file calls"`.

A turn stopped at a limit, by a cancel, or by a trap ends the session. The limits are its time, its fuel, and its file calls. A trap is a fault in the program, such as `stack overflow`. The interpreter was cut off in the middle of its work, with its memory half changed, and it cannot safely go on. A turn whose code only raises an error does not end the session.

`session.ended_reason` holds the reason, and it was `None` until now. Any further turn on this session raises `SessionEnded`. [A Run or a Session](run-or-session.md#when-a-turn-is-stopped) compares what a stop costs each way of running steps.

```python
try:
    session.run("print(len(invoices))")
except wasiverse.SessionEnded as error:
    print(error)
```

```text
the session has ended: out of fuel
```

The memory is gone, and `invoices` with it. Open a new session, and tell the model that it starts empty. Otherwise the model's next turn uses `invoices` and fails with a `NameError`.

```python
session = new_session()
messages[-1]["content"] += "\nThe session was restarted. Nothing is loaded."
```

A memory limit is different. A program that asks for more memory than the limit gets Python's `MemoryError`, which it can catch. The turn exits with status 1, and the session goes on.

## When the Gate Denies a Call

The model loads the file again and sends a reminder to each late customer. It catches a refusal and moves on without a word.

```python
done = take_turn()
print(messages[-1]["content"])
```

```text
exit status 0
stdout:
reminder sent to Cedar
send_reminder was denied: reminders over 1,000 need a person to approve them
```

Acme owes 1,200, and the gate denied its reminder before `send_reminder` ran. In the program, the denial arrived as a `ToolDenied` exception with your gate's message. The program caught it and printed nothing. Without the record, the model would think every late customer was reminded.

The record lists every request the turn made.

```python
for call in done.tools.outcomes:
    print(call.seq, call.op, call.tool, call.outcome)
```

```text
1 list None ok
2 call send_reminder denied
3 call send_reminder ok
```

The first request is the program asking which tools exist, which `from host import tools` does once per session. Each later line is one call. Numbers start again at 1 on each turn.

Tell the model what was denied and why, as `reply` does. Then decide what happens next. Here, your application would ask a person to approve Acme's reminder. The gate's message is meant for the model to read. Make it say what the model can do instead.

## When to Open a Fresh Session

Keep one session for as long as the conversation lasts. Open a new one in four cases.

- **A new conversation starts.** It must not see the last one's variables.
- **The session has ended.** A turn stopped at a limit, by a cancel, or by a trap ends the session, and so does a session left idle too long. Check `session.ended_reason` before a turn. Tell the model it starts empty.
- **The model asks to start over.** A fresh interpreter is the simplest clean slate.
- **The session holds memory you need back.** A session keeps its interpreter's memory until it ends.

A session with no turn for 15 minutes ends on its own. Set `idle_timeout_s` when you open the session to change that. When every conversation loads the same data first, load it once and start each session from a snapshot, as [Keep a Session](sessions.md) shows.

## Closing

Close the session when the conversation ends. Its memory is freed at once, instead of after the idle limit.

```python
session.close()
print(session.ended_reason)
```

```text
closed
```

A `with` block closes the session for you. A loop that serves many conversations keeps each session in a dictionary by conversation, as [Keep a Session](sessions.md) shows, and closes each one when its conversation ends.

## What You Did

You told a model its tool and its packages, and ran each piece of its code as a turn in one session. You sent back what each turn did. You saw a raised error leave the session alive, and a turn stopped at its fuel end it. You opened a new session, saw the gate deny a call the program hid, and closed the session at the end.

[When a Run Fails](when-a-run-fails.md) lists every way a turn can stop. [A Run or a Session](run-or-session.md) weighs a session against a fresh run for each piece of code. [Python](python.md) lists every function and option.

## In One Line

Tell the model its tools and packages, run each piece of its code as a turn in one session per conversation, and send back the exit status, the output, the limit that stopped it, and every call the gate denied.
