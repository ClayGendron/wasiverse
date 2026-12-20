# Tools

A program in the sandbox cannot reach your database, your services, or the network. Often that is exactly what you want. Sometimes a program needs one of them, for one purpose, under your rules. A tool is how you give it that.

A tool is a function in your application that a program can call by name. The program calls it like any function in its own language. The call leaves the sandbox, your function runs in your application, and its return value comes back to the program. Nothing else crosses.

## A Program That Calls Several Tools

Agents commonly use tools one at a time. The model asks for one call, waits for the result, reads it, and asks for the next. Ten steps take ten round trips through the model.

With wasiverse, the model can write one program that calls every tool it needs, with loops and conditions between the calls. The program runs once. The model reads one result.

This example offers three tools for chasing overdue invoices. The program, as a model might write it, lists a region's invoices, finds each overdue customer's contact, and sends a reminder. A gate, described below, holds back any reminder over 1,000.

```python
import wasiverse
from wasiverse.tools import ToolCall, ToolDenied, stubs, tool

INVOICES = [
    {"customer": "Acme", "region": "EMEA", "amount": 1200, "overdue": True},
    {"customer": "Birch", "region": "EMEA", "amount": 800, "overdue": False},
    {"customer": "Cedar", "region": "EMEA", "amount": 300, "overdue": True},
]
CONTACTS = {"Acme": "ap@acme.example", "Cedar": "billing@cedar.example"}


@tool(read_only=True)
def list_invoices(region: str) -> list[dict]:
    """List the invoices of a region.

    Args:
        region: The region's name, such as "EMEA".
    """
    return [row for row in INVOICES if row["region"] == region]


@tool(read_only=True)
def find_contact(customer: str) -> str:
    """Find the billing email of a customer.

    Args:
        customer: The customer's name.
    """
    return CONTACTS[customer]


@tool
def send_reminder(email: str, amount: int) -> str:
    """Send a payment reminder.

    Args:
        email: Where to send it.
        amount: The amount owed.
    """
    return "sent"


# a person approves any reminder over 1,000
def gate(call: ToolCall) -> bool:
    if call.tool.name == "send_reminder" and call.arguments["amount"] > 1000:
        raise ToolDenied("reminders over 1,000 need a person to approve them")
    return True


code = """
from host import ToolDenied, tools

for row in tools.list_invoices("EMEA"):
    if not row["overdue"]:
        continue
    email = tools.find_contact(row["customer"])
    try:
        tools.send_reminder(email, row["amount"])
        print("reminded", email)
    except ToolDenied as error:
        print("held", email, "-", error)
"""

offered = [list_invoices, find_contact, send_reminder]
done = wasiverse.run("python", ["-c", code], tools=offered, gate=gate)
print(done.stdout.decode(), end="")
```

```text
held ap@acme.example - reminders over 1,000 need a person to approve them
reminded billing@cedar.example
```

Five tool calls ran in one program. The model wrote the loop, the check for overdue invoices, and the handling of a denial. Your gate decided which reminder went out.

## Making a Tool

In Python, `@tool` turns a function into a tool. It reads three things from the function.

- **The name.** The program calls the tool by the function's name.
- **The signature.** Each parameter's type hint becomes part of the tool's input schema, the description of the arguments it accepts.
- **The docstring.** Its summary becomes the tool's description, and its `Args:` section describes each argument.

The program sees all three. A model can read them with `help(tools)` inside the program, or you can put them in the prompt. `stubs` renders the tools as the program sees them.

```python
# what to tell the model it can call
print(stubs(offered), end="")
```

```text
from host import tools

def list_invoices(region: str):
    """List the invoices of a region.

    Args:
        region: The region's name, such as "EMEA".
    """

def find_contact(customer: str) -> str:
    """Find the billing email of a customer.

    Args:
        customer: The customer's name.
    """

def send_reminder(email: str, amount: int) -> str:
    """Send a payment reminder.

    Args:
        email: Where to send it.
        amount: The amount owed.
    """
```

`list_invoices` has no return type in its stub. A return type appears only when wasiverse can write it as JSON Schema. A bare `dict` names no types for its keys and values. `list[dict]` holds one and is left out. Write `list[dict[str, int]]`, and the stub shows it.

`@tool` also takes four labels, `read_only`, `destructive`, `idempotent`, and `open_world`, which describe the tool to the program. They are labels only, and they grant nothing.

A tool can be an `async def` function. wasiverse awaits it.

## How a Call Travels

Follow `tools.send_reminder(email, 300)` from the program.

1. The program's `tools` module turns the call into a request, a small JSON object that names the tool and its arguments.
2. The request leaves the sandbox through the one import wasiverse gives a program for tools, and arrives in wasiverse.
3. wasiverse checks the request. It must be well formed, name a tool you offered, and carry arguments that match the tool's input schema. `amount` must be an integer, and `"a lot"` is refused before your function runs.
4. wasiverse asks your gate, if you gave one.
5. wasiverse calls your function with the checked arguments.
6. The return value goes back to the program as JSON, and `send_reminder` returns `"sent"`.

A failure at any step comes back to the program as an exception it can catch.

```python
# a wrong argument is refused before the tool runs
code = """
from host import ToolError, tools

try:
    tools.send_reminder("ap@acme.example", "a lot")
except ToolError as error:
    print(type(error).__name__, "-", error)
"""
refused = wasiverse.run("python", ["-c", code], tools=[send_reminder])
print(refused.stdout.decode(), end="")
```

```text
ToolArgumentError - send_reminder: argument amount: expected integer, got string
```

The [Tool Protocol](tool-protocol.md) page describes the requests and answers byte by byte.

## The Gate

A gate is your function that sees every tool call before the tool runs. It receives the call, with the tool and its checked arguments, and decides.

- Return `True` or `None` to let the call run.
- Return `False` to deny it.
- Raise `ToolDenied` with a message to deny it and tell the program why.

A gate that raises any other exception denies the call. A broken gate fails closed.

The gate is where your policy lives. It can allow reads and hold writes, limit amounts, check a user's permissions, or ask a person. The tools stay simple, and the rules stay in one place.

## What the Program Sees

Each kind of failure reaches the program as its own exception. In Python, each comes from the `host` module and is a kind of `host.ToolError`.

| The program catches | When |
|---|---|
| `ToolArgumentError` | No tool has that name, or the arguments do not match its schema |
| `ToolDenied` | The gate denied the call, the tool raised `ToolDenied`, or the session is closing |
| `ToolError` | The tool raised `ToolError`. Its message crosses, and any other exception crosses only as "internal error" |
| `ToolTimeout` | The call ran past the tool's own timeout, or the run's time limit was near |
| `ToolBudgetExceeded` | The run used up its tool calls |

An exception in your tool never shows the program your stack trace. The program sees only a message you chose to raise.

A session that is closing calls no tool. A close can come at a time and on a thread you did not pick, so each call the program's exit handlers make raises `ToolDenied`, and your gate is not asked.

## The Call Record

Every run with tools returns a record of each request the program made. It lists the request's number, its kind, the tool, and its outcome. A model's program cannot hide a call from it.

```python
# one line per request the program made
for call in done.tools.outcomes:
    print(call.seq, call.op, call.tool, call.outcome)
```

```text
1 list None ok
2 call list_invoices ok
3 call find_contact ok
4 call send_reminder denied
5 call find_contact ok
6 call send_reminder ok
```

The first request is the program asking which tools exist, which `from host import tools` does once. Each later line is one call.

[Build an Agent Loop](agent-loop.md#when-the-gate-denies-a-call) shows how to tell the model about a call the gate denied.

## Limits on Tools

Tool calls have limits of their own, beside the run's other limits.

| Limit | Python | Default |
|---|---|---|
| Time of one call | `@tool(timeout_s=...)` | none beyond the run's time limit |
| Requests in one run | `max_tool_requests` | 1,000 |
| Bytes in one request | | 1 MiB |
| Bytes of all requests in one run | `max_tool_request_bytes` | 16 MiB |
| Bytes in one answer | | 16 MiB |

A program past a limit gets an exception, not a stop. It can carry on without the tool. A timeout answers the program and leaves your function running. A tool's timeout counts from the start of the call and covers its gate too. A call the gate holds past it is answered as timed out, and the tool does not run. A gate still running then is left running, and it counts as one of the four below. While four calls are left running this way, the run refuses every further call until one of them ends, in every library. While 64 are left running across the process, every run refuses its next call the same way. The process's counters give the number left running. Give a tool that can hang a timeout, and make it stop when it is cancelled. [Security Model](security.md#what-the-sandbox-does-not-guard) says what limits it. In Node a tool's timeout is `timeoutMs`, and in Rust it is `Tool::builder(...).timeout(d)`.

## Tools in Every Language

Code in the Python, JavaScript, and Perl programs can call tools. Each calls them in its own language, with the same checks, the same gate, and the same record.

| Program | Import the tools | Call one | List them |
|---|---|---|---|
| `python` | `from host import tools` | `tools.list_invoices("EMEA")` | `help(tools)` |
| `js` | `const { tools } = require("wasiverse:host")` | `tools.list_invoices({ region: "EMEA" })` | `tools.help()` |
| `perl` | `use Host::Tools;` | `Host::Tools->list_invoices(region => "EMEA")` | `Host::Tools->help` |

In JavaScript, a call is synchronous and returns the tool's value. A failure throws a `ToolError` with a `.kind`, and a call the gate denies throws `ToolDenied`. Both come from `wasiverse:host`. In Perl, a call returns the value, such as a hash reference, and a failure dies with a `Host::Tools::Error` object that has `->kind` and `->message`.

The tools object has a few names of its own, such as `help` and `call`. A tool may share one of them. `tools.help()` and `Host::Tools->help` still list the tools. `call` reaches any tool by its name, as `tools.call("help", { topic: "x" })` in JavaScript or `Host::Tools->call("help", topic => "x")` in Perl.

- In JavaScript the object keeps `help`, `call`, `then`, `toJSON`, and the names every object has.
- In Perl the package keeps `help`, `call`, and its other subs, which `manual("perl")` lists.

Python, Node, Bun, and Rust can each offer tools, in their own style. The [Python](python.md), [Node and Bun](node.md), and [Rust](rust.md) pages show how.

## In One Line

A tool is a function you choose to offer, checked before it runs and passed through your gate, and a model can write one program that calls many of them.
