# Offer Tools

A program in the sandbox cannot reach your database, your services, or the network. Sometimes a program needs one of them, for one purpose, under your rules. A tool is how you give it that.

A tool is a function in your application that a program can call by name. The program calls it like any function in its own language. The call leaves the sandbox, your function runs in your application, and its return value comes back to the program. Nothing else crosses.

## Offer Tools to a Program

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

[Node and Bun](node.md#tools) and [Rust](rust.md#tools) offer a tool from its name, its description, its schema, and your function.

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

`list_invoices` has no return type in its stub. A return type appears only when wasiverse can write it as JSON Schema. A bare `dict` names no types for its keys and values. So `list[dict]` gets no return type in the stub. Write `list[dict[str, int]]`, and the stub shows it.

`@tool` also takes four labels, `read_only`, `destructive`, `idempotent`, and `open_world`, which describe the tool to the program. They are labels only, and they grant nothing.

A tool can be an `async def` function. wasiverse awaits it.

## See What the Program Gets

A failure reaches the program as an exception it can catch. A wrong argument is refused before your function runs.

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

[Kinds of Failure](tool-protocol.md#kinds-of-failure) lists the exception for each failure. [How It Works](how-it-works.md#following-one-tool-call) follows one call through each check.

## The Gate

A gate is your function that sees every tool call before the tool runs. It receives the call, with the tool and its checked arguments, and decides.

- Return `True` or `None` to let the call run.
- Return `False` to deny it.
- Raise `ToolDenied` with a message to deny it and tell the program why.

A gate that raises any other exception denies the call. A broken gate fails closed. An exception in your tool never shows the program your stack trace. The program sees only a message you chose to raise. Any other exception reaches the program as the tool's name and `failed (internal error)`.

The gate is where your policy lives. It can allow reads and hold writes, limit amounts, check a user's permissions, or ask a person. The tools stay simple, and the rules stay in one place.

A session that is closing calls no tool. A close can come at a time and on a thread you did not pick, so each call the program's exit handlers make raises `ToolDenied`, and your gate is not asked.

`gate` is an option of a run in [Node and Bun](node.md#options-of-a-run) and a field of [`RunOptions`](rust.md#fields-of-runoptions) in Rust.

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

The record is `tools` on the result in [Node and Bun](node.md#types-of-a-result) and in [Rust](rust.md#results).

## Limit Tools

Give a tool a time limit with `@tool(timeout_s=...)`, and limit a run's tool requests with `max_tool_requests` and `max_tool_request_bytes`. A program past a limit gets an exception, not a stop. It can carry on without the tool. [Limits](sandbox.md#limits) lists each tool limit and its default.

A call also times out when the run's time limit is near. A timeout answers the program and leaves your function running. A tool's timeout counts from the start of the call and covers its gate too. A call the gate holds past it is answered as timed out, and the tool does not run. Give a tool that can hang a timeout, and make it stop when it is cancelled. [Security Model](security.md#what-the-sandbox-does-not-guard) says how many calls may be left running. In Node a tool's timeout is `timeoutMs`, and in Rust it is `Tool::builder(...).timeout(d)`.

Node and Bun name these limits among [the options of a run](node.md#options-of-a-run), and Rust among [the fields of `RunOptions`](rust.md#fields-of-runoptions).

## Answer Host Calls Yourself

A program of your own may use the same import without the tool protocol. Pass `on_host_call`, a function that takes each request as bytes and returns the answer as bytes. It cannot be combined with `tools`. [One Import, Two Layers](tool-protocol.md#one-import-two-layers) explains the import, and [Python](python.md#options-of-a-run) lists the option with its size limit.

## In Other Languages

Code in the JavaScript and Perl programs calls tools too, with the same checks, the same gate, and the same record. [Calling Tools From a Program](programs.md#calling-tools-from-a-program) shows the line in each language. Node, Bun, and Rust offer tools in their own style, as the [Python](python.md#tools), [Node and Bun](node.md#tools), and [Rust](rust.md#tools) pages show.

## In One Line

A tool is a function you choose to offer, checked before it runs and passed through your gate, and a model can write one program that calls many of them.
