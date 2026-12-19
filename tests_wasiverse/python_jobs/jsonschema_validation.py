"""Golden job: jsonschema, with rpds-py's maps compiled from Rust.

Usage: jsonschema_validation.py <data dir> <out dir> (both unused). Named `jsonschema_validation`,
not `jsonschema`, so the script's own folder on sys.path cannot hide the package. It validates
documents against a tool-input schema in draft 2020-12 (`$defs` and `$ref`, `required`, `enum`,
`pattern`, `oneOf`, `unevaluatedProperties`): every error sorted by its path with its message,
`best_match`, and an `ErrorTree`. It checks formats (email, ipv4, ipv6, date, regex, uuid) with a
`FormatChecker`, refuses a bad schema with `check_schema`, validates under drafts 7 and 4, follows a
`$ref` from one resource to another in a `referencing.Registry`, and uses rpds' four persistent
types directly, printing each in sorted order where its own order is its hash's. Each result is
printed as its length and SHA-256, and in full when it is short, so a change of one byte shows on
its own line. Both sides run jsonschema 4.26.0 over referencing 0.37.0, jsonschema-specifications
2025.9.1 and rpds-py 2026.9.1's own code, so the bytes must be equal.
"""

import hashlib
import importlib.metadata
import json
import sys

import jsonschema
import jsonschema_specifications
import referencing
import referencing.jsonschema
import rpds
from jsonschema import Draft4Validator, Draft7Validator, Draft202012Validator, FormatChecker
from jsonschema.exceptions import ErrorTree, SchemaError, best_match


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


def tree_view(tree, depth=0):
    out = {"errors": sorted(tree.errors), "total": tree.total_errors}
    children = {str(k): tree_view(tree[k], depth + 1) for k in sorted(tree, key=str)}
    if children:
        out["children"] = children
    return out


def formats():
    checker = FormatChecker(["email", "ipv4", "ipv6", "date", "regex", "uuid"])
    schema = {"type": "object", "properties": {k: {"format": k} for k in checker.checkers}}
    v = Draft202012Validator(schema, format_checker=checker)
    good = {
        "email": "a@example.com",
        "ipv4": "192.0.2.1",
        "ipv6": "2001:db8::1",
        "date": "2026-02-28",
        "regex": "^a+$",
        "uuid": "12345678-1234-5678-1234-567812345678",
    }
    bad = {
        "email": "no-at-sign",
        "ipv4": "256.0.0.1",
        "ipv6": "2001:::1",
        "date": "2026-02-30",
        "regex": "(",
        "uuid": "not-a-uuid",
    }
    return {
        "checkers": sorted(checker.checkers),
        "good": errors(v, good),
        "bad": errors(v, bad),
    }


def registry():
    point = referencing.Resource.from_contents(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://example.com/point",
            "type": "object",
            "required": ["x", "y"],
            "properties": {"x": {"type": "number"}, "y": {"type": "number"}},
        }
    )
    shape = referencing.Resource.from_contents(
        {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": "https://example.com/shape",
            "type": "array",
            "items": {"$ref": "https://example.com/point"},
            "minItems": 2,
        }
    )
    reg = referencing.Registry().with_resources(
        [("https://example.com/point", point), ("https://example.com/shape", shape)]
    )
    v = Draft202012Validator({"$ref": "https://example.com/shape"}, registry=reg)
    resolved = reg.resolver().lookup("https://example.com/shape#/items").contents
    return {
        "uris": sorted(reg),
        "resolved": resolved,
        "good": errors(v, [{"x": 1, "y": 2}, {"x": 3.5, "y": -1}]),
        "bad": errors(v, [{"x": "1"}]),
    }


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
    show("schema is valid", lambda: Draft202012Validator.check_schema(TOOL) is None)
    show("good", lambda: errors(v, GOOD))
    show("bad", lambda: errors(v, BAD))
    show("is_valid", lambda: [v.is_valid(GOOD), v.is_valid(BAD)])
    best = best_match(v.iter_errors(BAD))
    show("best_match", lambda: [list(best.absolute_path), best.validator, best.message])
    show("error tree", lambda: tree_view(ErrorTree(v.iter_errors(BAD))))
    show("formats", formats)
    show("check_schema refuses", lambda: Draft202012Validator.check_schema({"type": 12}))

    def refused():
        try:
            Draft202012Validator.check_schema({"type": "object", "required": "query"})
        except SchemaError as e:
            return [list(e.absolute_path), list(e.absolute_schema_path)[:4], e.message]
        return "accepted"

    show("schema error", refused)
    d7 = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "definitions": {"n": {"type": "integer", "exclusiveMinimum": 0}},
        "type": "array",
        "items": {"$ref": "#/definitions/n"},
        "contains": {"const": 3},
    }
    show("draft 7", lambda: errors(Draft7Validator(d7), [3, 0, -1, "x"]))
    d4 = {
        "$schema": "http://json-schema.org/draft-04/schema#",
        "type": "object",
        "properties": {"n": {"type": "number", "minimum": 1, "exclusiveMinimum": True}},
        "required": ["n"],
    }
    show("draft 4", lambda: errors(Draft4Validator(d4), {"n": 1}))
    show("validator for", lambda: jsonschema.validators.validator_for(d4).__name__)
    show("registry", registry)
    show("metaschemas", lambda: sorted(jsonschema_specifications.REGISTRY))
    show("dialect", lambda: referencing.jsonschema.specification_with(TOOL["$schema"]).name)
    show("persistent", persistent)


if __name__ == "__main__":
    main()
    sys.stdout.flush()
