"""A JavaScript program run through `wasiverse.run` behaves as it does under Node: what it imports
as data, where code made at run time imports from, its random numbers and clock, its text and
bytes, and the folder it stands in."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any

import pytest
import wasiverse

from tests._fixtures import _wasiverse_test_env, find_built_guests, require_built_guest

__all__ = ["_wasiverse_test_env"]


@pytest.fixture(autouse=True)
def built(monkeypatch: pytest.MonkeyPatch) -> None:
    require_built_guest("js", ("js.wasm", "js-reactor.wasm"))
    find_built_guests(monkeypatch)


def _node(args: list[str], **options: Any) -> wasiverse.Completed:
    return wasiverse.run("node", args, **options)


def _said(code: str, **options: Any) -> str:
    """What `node -e code` prints, for a program that ends well."""
    done = _node(["-e", code], **options)
    assert (done.exit_code, done.stderr) == (0, b""), done
    return done.stdout.decode()


def _script(folder: Path, name: str, code: str, **options: Any) -> wasiverse.Completed:
    (folder / name).write_text(code, encoding="utf-8")
    return _node([f"/{name}"], root=folder, **options)


# Imports.


def test_a_file_is_imported_as_the_type_the_import_names(tmp_path: Path) -> None:
    """`with { type }` reads a file as JSON, text, or bytes, whatever its name, and runs none of
    it. Two imports of one file as one type share their value."""
    (tmp_path / "data").write_bytes(b'{"n": [1, 2]}')
    (tmp_path / "code.js").write_text("console.log('ran');\n", encoding="utf-8")
    done = _script(
        tmp_path,
        "main.mjs",
        'import data from "./data" with { type: "json" };\n'
        'import text from "./code.js" with { type: "text" };\n'
        'import bytes from "./data" with { type: "bytes" };\n'
        'const again = await import("./data", { with: { type: "json" } });\n'
        "console.log(data.n[1], text.trim(), bytes instanceof Uint8Array, bytes.length);\n"
        "console.log(again.default === data);\n",
    )
    want = b"2 console.log('ran'); true 13\ntrue\n"
    assert (done.exit_code, done.stdout) == (0, want), done


@pytest.mark.parametrize("asked", ['{ type: "css" }', '{ kind: "json" }'])
def test_an_unknown_import_attribute_is_refused_before_the_file_is_read(
    tmp_path: Path, asked: str
) -> None:
    """A static import that asks for what the program does not know is an error of its module's
    syntax, so nothing of the module runs. An `import()` rejects with a TypeError."""
    static = _script(
        tmp_path, "static.mjs", f'console.log("ran");\nimport "./absent" with {asked};\n'
    )
    assert (static.exit_code, static.stdout) == (1, b""), static
    assert static.stderr.startswith(b"SyntaxError: import "), static
    dynamic = _script(
        tmp_path,
        "dynamic.mjs",
        f'try {{ await import("./absent", {{ with: {asked} }}); }}\n'
        "catch (e) { console.log(e.name, e.message.slice(0, 7)); }\n",
    )
    assert (dynamic.exit_code, dynamic.stdout) == (0, b"TypeError import \n"), dynamic


def test_code_made_at_run_time_imports_beside_the_file_that_runs(tmp_path: Path) -> None:
    """An `import()` in code given to `eval` or `Function` starts from the folder of the file the
    run was given, and from the working folder when it was given code."""
    folder = tmp_path / "app"
    folder.mkdir()
    (folder / "part.mjs").write_text("export const n = 7;\n", encoding="utf-8")
    code = (
        "const a = await eval('import(\"./part.mjs\")');\n"
        "const b = await new Function('return import(\"./part.mjs\")')();\n"
        "console.log(a.n + b.n);\n"
    )
    (folder / "main.mjs").write_text(code, encoding="utf-8")
    done = _node(["/app/main.mjs"], root=tmp_path)
    assert (done.exit_code, done.stdout) == (0, b"14\n"), done
    given = "eval('import(\"./part.mjs\")').then((m) => console.log(m.n));"
    assert _said(given, root=tmp_path, cwd="/app") == "7\n"


# The functions Node has as built-ins.


def test_math_random_is_a_built_in_with_the_runs_own_numbers() -> None:
    """It shows no source and is no constructor. Two runs draw apart, two runs of one seed draw
    the same, and every number is at least 0 and below 1."""
    code = (
        "let own; try { new Math.random(); } catch (e) { own = e.name; }\n"
        "const all = Array.from({ length: 1000 }, Math.random);\n"
        "console.log(JSON.stringify([/\\[native code\\]/.test(String(Math.random)), own,\n"
        "  all.every((x) => x >= 0 && x < 1), new Set(all).size > 990, all.slice(0, 4)]));\n"
    )
    first, second = (json.loads(_said(code)) for _ in range(2))
    assert first[:4] == [True, "TypeError", True, True], first
    assert first[4] != second[4]
    seeded = wasiverse.Determinism(seed=bytes(range(32)))
    assert _said(code, determinism=seeded) == _said(code, determinism=seeded)


def test_atob_btoa_and_queue_microtask_refuse_what_node_refuses() -> None:
    code = (
        "const name = (f) => { try { return f(); } catch (e) { return e.name; } };\n"
        "console.log(btoa('hé'), atob('aGk='), name(() => atob('a')), name(() => btoa('€')),\n"
        "  name(() => queueMicrotask(1)));\n"
    )
    said = _said(code).split()
    assert said[:2] == [base64.b64encode(b"h\xe9").decode(), "hi"], said
    assert all(word.endswith("Error") for word in said[2:]) and len(said) == 5, said


# Text and bytes.

# Bytes and the text the Encoding Standard gives for them: one replacement character for each part
# that could still have begun a character.
TEXTS = [
    (b"plain", "plain"),
    ("é€😀\0é".encode(), "é€😀\0é"),
    (b"a\xffb", "a\ufffdb"),
    (b"\xc0\x80", "\ufffd\ufffd"),
    (b"\xe2\x82", "\ufffd"),
    (b"\xe2\x82A", "\ufffdA"),
    (b"\xf0\x9f\x98", "\ufffd"),
    (b"\xf0\x9f\x98\xf0\x9f\x98\x80", "\ufffd😀"),
    (b"\xed\xa0\x80", "\ufffd\ufffd\ufffd"),
    (b"\xf4\x90\x80\x80", "\ufffd\ufffd\ufffd\ufffd"),
    (b"\xf8\x88\x80\x80\x80", "\ufffd" * 5),
]


def test_bytes_that_are_not_utf_8_decode_as_the_encoding_standard_says() -> None:
    sent = json.dumps([list(raw) for raw, _ in TEXTS])
    code = (
        f"const all = {sent}.map((x) => Uint8Array.from(x));\n"
        "const units = (s) => Array.from({ length: s.length }, (_, i) => s.charCodeAt(i));\n"
        "console.log(JSON.stringify(all.map((b) => units(new TextDecoder().decode(b)))));\n"
        "console.log(JSON.stringify(all.map((b) => units(Buffer.from(b).toString()))));\n"
        "console.log(JSON.stringify(units(new TextDecoder().decode(all[1].subarray(2, 5)))));\n"
    )
    decoded, buffered, part = (json.loads(line) for line in _said(code).splitlines())
    want = []
    for _, text in TEXTS:
        raw = text.encode("utf-16-le")
        want.append([raw[i] | raw[i + 1] << 8 for i in range(0, len(raw), 2)])
    assert decoded == want
    assert buffered == want
    assert part == [0x20AC]  # a view of an array decodes its own bytes alone


def test_text_encodes_to_utf_8_with_no_half_of_a_pair() -> None:
    code = (
        "const show = (s) => Array.from(new TextEncoder().encode(s)).join(',');\n"
        "console.log(show('é€😀'));\n"
        "console.log(show('a\\ud83db') === show('a\\ufffdb'), show('\\ude00') === '239,191,189');\n"
        "console.log(new TextEncoder().encode().length, Buffer.from('é').length);\n"
    )
    first, halves, lengths = _said(code).splitlines()
    assert bytes(int(n) for n in first.split(",")) == "é€😀".encode()
    assert (halves, lengths) == ("true true", "0 2")


def test_a_buffer_reads_and_writes_base64_and_hexadecimal_as_nodes_does() -> None:
    """Every byte and every length goes through both ways. Base64 is read with either alphabet,
    past what is not a digit, and up to its padding. Hexadecimal ends at the first bad pair."""
    code = (
        "const all = Uint8Array.from({ length: 256 }, (_, i) => i);\n"
        "for (const n of [0, 1, 2, 3, 256]) {\n"
        "  const b = Buffer.from(all.subarray(0, n));\n"
        "  const forms = [b.toString('base64'), b.toString('base64url'), b.toString('hex')];\n"
        "  console.log(JSON.stringify(forms));\n"
        "  const back = ['base64', 'base64url', 'hex'].map((e, i) => Buffer.from(forms[i], e));\n"
        "  if (!back.every((x) => x.equals(b))) throw new Error('not the same ' + n);\n"
        "}\n"
        "const text = (s, e) => Buffer.from(s, e).toString('latin1');\n"
        "console.log(JSON.stringify([text('a G\\nk*=', 'base64'), text('aGk=aGk=', 'base64'),\n"
        "  text('6869zz68', 'hex'), text('686', 'hex')]));\n"
    )
    *forms, lenient = (json.loads(line) for line in _said(code).splitlines())
    for n, shown in zip((0, 1, 2, 3, 256), forms, strict=True):
        raw = bytes(range(n))
        padded = base64.b64encode(raw).decode()
        url = base64.urlsafe_b64encode(raw).decode().rstrip("=")
        assert shown == [padded, url, raw.hex()]
    assert lenient == ["hi", "hi", "hi", "h"]


# What belongs to one run.


def test_each_run_starts_with_its_own_arguments_environment_folder_and_clock(
    tmp_path: Path,
) -> None:
    """The program is made ready once, when it is built. Nothing of that time is seen in a run:
    not a clock, a folder, an argument, or a variable."""
    (tmp_path / "app").mkdir()
    code = (
        "console.log(JSON.stringify([process.argv.slice(-1), process.env, process.cwd(),\n"
        "  performance.now(), performance.timeOrigin + performance.now(), Date.now()]));\n"
    )
    for name in ("one", "two"):
        before = time.time() * 1000
        argv, env, cwd, now, origin, date = json.loads(
            _said(code, root=tmp_path, cwd="/app", env={"NAME": name})
        )
        after = time.time() * 1000
        assert argv == [code]
        assert env["NAME"] == name and set(env) <= {"NAME", "PWD"}, env
        assert cwd == "/app"
        assert 0 <= now < 5000
        assert before - 2 <= date <= after + 2
        assert abs(origin - date) < 50


def test_a_sessions_clock_starts_with_it_and_its_program_has_its_own_state() -> None:
    code = "[performance.now() < 5000, Math.abs(performance.timeOrigin - Date.now()) < 5000]"
    with wasiverse.open_session("node", env={"NAME": "one"}) as session:
        done = session.run(code + ".concat(process.env.NAME, Math.random()).join()")
        assert done.exit_code == 0, done
        first = done.stdout.decode().strip().split(",")
    assert first[:3] == ["true", "true", "one"], first
    with wasiverse.open_session("node") as session:
        second = session.run("String(Math.random())").stdout.decode().strip()
    assert second != first[3]


# The working folder.


def test_the_folder_above_has_a_plain_name_and_an_empty_name_names_nothing(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    code = (
        "const fs = require('fs');\n"
        "process.chdir('/a/b'); process.chdir('..'); console.log(process.cwd());\n"
        "fs.rmdirSync('b'); process.chdir('..'); console.log(process.cwd());\n"
        "for (const f of ['readFileSync', 'statSync', 'readdirSync']) {\n"
        "  try { fs[f](''); console.log(f, 'found'); } catch (e) { console.log(f, e.code); }\n"
        "}\n"
    )
    done = _node(["-e", code], root=tmp_path)
    want = "/a\n/\nreadFileSync ENOENT\nstatSync ENOENT\nreaddirSync ENOENT\n"
    assert (done.exit_code, done.stdout.decode()) == (0, want), done
