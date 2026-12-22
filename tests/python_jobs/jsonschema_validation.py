"""Golden job: jsonschema, with rpds-py's maps compiled from Rust.

Usage: jsonschema_validation.py <data dir> <out dir> (both unused). Named `jsonschema_validation`,
not `jsonschema`, so the script's own folder on sys.path cannot hide the package. It validates
documents against a tool-input schema in draft 2020-12, printing every error sorted by its path
and `best_match`, and it uses rpds' four persistent types directly, printing each in sorted order
where its own order is its hash's. Each result is printed as its length and SHA-256, and in full
when it is short, so a change of one byte shows on its own line."""

import hashlib
import importlib.metadata
import json
import sys

import rpds
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match


def show(label, f):
    try:
        out = f()
        if not isinstance(out, (str, bytes)):
            out = json.dumps(out, sort_keys=True)
    except Exception as e:
        print(label, "-> RAISES", type(e).__name__, str(e)[:200].replace("\n", "\\n"))
        return
    if isinstance(out, str):
        out = out.encode()
    digest = hashlib.sha256(out).hexdigest()
    text = out.decode() if len(out) <= 320 else "..."
    print(label, "->", len(out), digest, text.replace("\n", "\\n"))


TOOL = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "https://example.com/tools/search",
    "type": "object",
    "required": ["query", "limit"],
    "properties": {
        "query": {"type": "string", "minLength": 1, "maxLength": 64},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
        "order": {"enum": ["relevance", "newest", "oldest"]},
        "tags": {"type": "array", "items": {"$ref": "#/$defs/tag"}, "uniqueItems": True},
        "where": {
            "oneOf": [
                {"$ref": "#/$defs/point"},
                {"type": "string", "pattern": "^[A-Z]{2}$"},
            ]
        },
    },
    "unevaluatedProperties": False,
    "$defs": {
        "tag": {"type": "string", "pattern": "^[a-z][a-z0-9-]*$"},
        "point": {
            "type": "object",
            "required": ["lat", "lon"],
            "properties": {
                "lat": {"type": "number", "minimum": -90, "maximum": 90},
                "lon": {"type": "number", "minimum": -180, "maximum": 180},
            },
            "additionalProperties": False,
        },
    },
}
GOOD = {"query": "wasm", "limit": 10, "order": "newest", "tags": ["a", "b-2"], "where": "FR"}
BAD = {
    "query": "",
    "limit": 99,
    "order": "random",
    "tags": ["ok", "Not-OK", "ok"],
    "where": {"lat": 91, "lon": 0, "alt": 3},
    "extra": True,
}


def errors(validator, document):
    found = sorted(validator.iter_errors(document), key=lambda e: (list(e.path), e.message))
    return [[list(e.absolute_path), e.validator, e.message] for e in found]


def persistent():
    m = rpds.HashTrieMap({"b": 2, "a": 1}).insert("c", 3).remove("b")
    s = rpds.HashTrieSet(["x", "y"]).insert("z").remove("x")
    lst = rpds.List([1, 2, 3]).push_front(0)
    q = rpds.Queue([1, 2]).enqueue(3).dequeue()
    return {
        "map": sorted(m.items()),
        "map has": ["a" in m, "b" in m, len(m)],
        "map equal": m == rpds.HashTrieMap({"a": 1, "c": 3}),
        "set": sorted(s),
        "set ops": [
            sorted(s | rpds.HashTrieSet(["w"])),
            sorted(s & rpds.HashTrieSet(["y", "q"])),
            sorted(s - rpds.HashTrieSet(["y"])),
        ],
        "list": [list(lst), lst.first, list(lst.rest), repr(lst)],
        "queue": [list(q), q.peek(), len(q), repr(q)],
        "map discard": sorted(m.discard("zz").keys()),
        "map update": sorted(m.update({"d": 4}, e=5).items()),
    }


def main():
    print(
        "versions",
        *(
            importlib.metadata.version(d)
            for d in ("jsonschema", "referencing", "jsonschema-specifications", "rpds-py")
        ),
    )
    v = Draft202012Validator(TOOL)
    show("good", lambda: errors(v, GOOD))
    show("bad", lambda: errors(v, BAD))
    best = best_match(v.iter_errors(BAD))
    show("best_match", lambda: [list(best.absolute_path), best.validator, best.message])
    show("persistent", persistent)


if __name__ == "__main__":
    main()
    sys.stdout.flush()
