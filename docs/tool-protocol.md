# Tool Protocol

This page describes the bytes a program and wasiverse exchange when the program calls a tool. You need it only to serve tools from your own WebAssembly runtime, or to write the calling side for a program of your own. When you pass tools to a wasiverse library, the library speaks this protocol for you. [Tools](tools.md) explains tools without the bytes.

## One Import, Two Layers

A program may import one function for reaching your application, `wasiverse_host::call`. Through it, the program hands over a request as bytes and gets an answer as bytes. The import gives those bytes no meaning of its own. A host call, answered by a function of yours that receives the bytes as they are, uses the import the same way.

The tool protocol is one meaning for those bytes. In the Python program, code writes `from host import tools` and then calls a tool such as `tools.lookup_region("EMEA")`. The calling side is the pure-Python package `host`, in the Python program's standard library. The answering side is wasiverse.

The protocol is used only when a run offers tools or asks for results. If nothing answers it, `from host import tools` raises `ImportError`. Your gate sees every tool call, and a display calls nothing of yours.

## Version

The protocol's version is `1`. In Python it is `wasiverse.tools.PROTOCOL_VERSION`. The rules on this page belong to the protocol, not to any library or its settings. An answer is the same from every library, and the rules change only with the version.

- A field a peer may ignore can be added within a version.
- A field a peer must act on changes `v`.
- An unknown version or operation gets a `protocol` answer that names what is served.
- The operation `batch` is reserved.

## Frames

A frame is one compact UTF-8 JSON object, sent as one call of the import, in each direction.

- `v` is the protocol version, `1`.
- `id` is the program's number for the frame. The answer echoes it when it is an integer from 0 to 2\*\*53 - 1, and gives `null` otherwise. wasiverse never trusts it.

```text
request    {"v": 1, "id": 7, "op": "list"}
           {"v": 1, "id": 8, "op": "call", "tool": "lookup_region",
            "args": {"code": "EMEA"}}
answer     {"v": 1, "id": 7, "ok": true, "tools": [descriptor, ...]}
           {"v": 1, "id": 8, "ok": true, "value": <JSON>}
           {"v": 1, "id": 8, "ok": false, "error": {"kind": "denied", "message": "..."}}
descriptor {"name", "description", "inputSchema", "outputSchema"?, "annotations"?}
bytes      {"$bytes": "<base64>"}
```

There are two operations.

- `list` asks for the tools. The answer's `tools` holds one descriptor per tool, in the order the run offered them. A descriptor uses the field names of the Model Context Protocol (MCP).
- `call` calls one tool by name with its arguments in `args`. The answer holds the tool's result in `value`, or an `error` with a `kind` and a `message`. A result may nest as deep as `args` may, 62 levels below it. A deeper one fails the call as a `tool_error`.

Bytes travel as an object with exactly one key, `$bytes`, that holds strict base64.

## Displays

A Python run that asks for results (`results=True`) has a third operation, `display`. Through it the program hands over a value or a display.

```text
request    {"v": 1, "id": 9, "op": "display", "value": false,
            "data": {"text/plain": "...", "image/png": {"$bytes": "..."}},
            "truncated": []}
answer     {"v": 1, "id": 9, "ok": true, "kept": true}
           {"v": 1, "id": 9, "ok": true, "kept": false}
           {"v": 1, "id": 9, "ok": false,
            "error": {"kind": "too_large", "message": "..."}, "room": 120}
```

- `value` is `true` for the last expression of the code and `false` for `display()`. Of several value frames, the last is kept.
- `data` holds `text/plain`, and any of `text/html`, `text/markdown`, `image/svg+xml`, and `application/json`, each a string, and `image/png` as `$bytes`. `truncated` may name only those six types.
- Every display frame is judged, whoever sent it. Any other type, a value of the wrong form, or a `value` that is not `true` or `false` is answered `protocol` and kept nowhere.
- A run's displays share `max_output_bytes` decoded bytes and 1,000 records. A display larger than the room left is answered `too_large` with `room`, the bytes left. The program then sends its text alone, cut to fit. A frame longer than six times the room, plus a kibibyte for its keys, is refused the same way before it is read. Once the records or the room are spent, a display is answered `"kept": false`, and the program sends nothing more in that run.
- A display frame that holds more than 64 values outside its strings is refused before it is decoded, with a `protocol` answer.
- A display spends no tool frame and no tool request byte. Without tools, `list` and `call` are answered `protocol`, and `from host import tools` still raises `ImportError`.

The program learns the mode from its first argument after the program's name, `-Xhost-results`, or `-Xhost-results=figures` for Matplotlib's figures. It takes that argument out before the code sees `sys.argv`. A runtime of your own that passes neither gets no display frames.

## Kinds of Failure

Each failure has a kind. In the program, each kind is raised as a subclass of `host.ToolError`, with the kind in its `.kind` attribute.

| Kind | Class in the program | When |
|---|---|---|
| `protocol` | `ToolProtocolError` | The frame breaks a rule below, or the answer does not match |
| `unknown_tool` | `ToolArgumentError` (also `TypeError`) | No tool has that name |
| `invalid_arguments` | `ToolArgumentError` | The arguments do not fit the input schema |
| `denied` | `ToolDenied` (also `PermissionError`) | The gate or the tool denied the call, or the session is closing |
| `tool_error` | `ToolError` | The tool failed. Only a message it chose crosses |
| `timeout` | `ToolTimeout` (also `TimeoutError`) | The call ran out of time |
| `cancelled` | `ToolCancelled` | The run was cancelled during the call |
| `too_large` | `ToolTooLarge` | A request over 1 MiB, or an answer over 16 MiB |
| `budget_exceeded` | `ToolBudgetExceeded` | The run's frames are used up (1,000 by default), or its request bytes (16 MiB by default) |

## The Rules for a Request

A request is checked in this order, before any schema is read. A request that fails the first check is answered `too_large`. A request that fails any of the other five is answered `protocol`.

1. At most 1 MiB, judged from its length before the bytes are read.
2. Strict UTF-8.
3. Nested at most 64 levels, the envelope included, counted outside strings. That leaves 62 levels inside `args`.
4. JSON with no `NaN` or `Infinity`, no number that overflows a double (`1e400`), no integer literal over 64 characters, and no repeated key.
5. No lone surrogate (`"\ud800"`) in a key or a value. A surrogate pair is fine.
6. An object at the top.

Then four more checks run, in order.

1. A `{"$bytes": "<base64>"}` object becomes bytes. Any other `$bytes` object is a `protocol` answer.
2. The version and the operation are checked.
3. The tool's name is looked up, and a missing one is `unknown_tool`.
4. The arguments are checked against the tool's input schema, and a mismatch is `invalid_arguments`.

Every frame counts toward the run's limit, including the `list` frame that `from host import tools` sends. Past the limit, the program gets `ToolBudgetExceeded` and runs on.

Answers are encoded as ASCII JSON. An echoed lone surrogate still encodes. A message is at most 4,096 characters, and each piece of the program's text it repeats is cut to 64 characters first.

## The Schema Subset

A tool's input schema is a subset of JSON Schema. The checker reads these keywords.

- `type`, `enum`, and `const`
- `properties`, `required`, `additionalProperties`, `minProperties`, and `maxProperties`
- `items` (one schema), `prefixItems`, `minItems`, `maxItems`, and `uniqueItems`
- `anyOf`, `oneOf`, and a local `$ref` into `$defs` or `definitions`
- the four numeric bounds, and `multipleOf`
- `minLength` and `maxLength`
- `contentEncoding: "base64"`

The checker ignores the annotations, `title`, `description`, `default`, `examples`, `format`, `deprecated`, `readOnly`, `writeOnly`, `contentMediaType`, `discriminator`, `$schema`, `$id`, and `$comment`.

A tool whose schema uses any other keyword is refused when it is made, unless the tool checks its own input (`validates_input=True` in Python). `pattern` is refused on purpose. A regular expression run on a megabyte of the program's text can backtrack without end.

Three more rules hold.

- **No coercion.** `integer` is an integer, never `true` and never `5.0`. `number` is never a boolean.
- **Bytes** are accepted only where the schema says `{"type": "string", "contentEncoding": "base64"}`.
- **A limit of 100,000 steps per frame.** Past it, the call is `invalid_arguments`, "the arguments are too complex to check". A chain of `$ref`, `anyOf`, and `oneOf` on one value passes at most 8 schema nodes.

## Names

A tool's name is a letter, then up to 63 letters, digits, or underscores.

The Python program calls a tool with its properties as keyword arguments. A keyword argument must be a Python identifier, and it cannot be one of Python's keywords. A tool with a property such as `from`, `class`, or `max-results` is refused when it is made. Rename the property, and map it back in the function.

```python
from wasiverse.tools import tool

schema = {"type": "object", "properties": {"sender": {"type": "string"}},
          "required": ["sender"]}

# the program calls search_mail(sender=...), and the function passes it on as "from"
@tool(name="search_mail", input_schema=schema)
def search_mail(**args):
    return mail.search(**{"from": args["sender"]})
```

`stubs(tools)` renders each tool as the `def` line and docstring the program's function carries, under `from host import tools`, for a prompt.

## Serving the Import From Another Runtime

A runtime that is not wasiverse supplies the import itself. It is `wasiverse_host::call(ptr, len, out_ptr_ptr, out_len_ptr) -> i32`. An older program imports it as `host::call`, with the same signature.

1. Answer -1 when there is no function to call.
2. Otherwise, read the request from the program's memory at `ptr` and `len`.
3. Get space for the answer from the program's exported `host_alloc`, and write the answer there.
4. Store the answer's pointer and length at the two out addresses, and answer 0.
5. Answer -2 if your side fails.

The import treats frames as opaque bytes. To serve tools, read and write them by the rules on this page.

## In One Line

One compact JSON object per call each way, version 1, two operations (`list` and `call`) and a third (`display`) when results are asked for, nine kinds of failure, strict rules for a request, and a small JSON Schema subset, all fixed by the version.
