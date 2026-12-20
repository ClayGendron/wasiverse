"""Deep recursion in a program ends in an exception the program can catch, or in a named trap.

A program can recurse through Python code, through C code that calls back into Python, or over
deeply nested data. Python's own guard is set to the sandbox's stack, so recursion through Python
raises RecursionError (or the parser's MemoryError) while the engine's stack still has room. What
recursion is left in C alone, over data built deep enough, ends in the trap "stack overflow": the
host survives it, and the next run works.

Each program recurses until it is stopped, and prints its exception's class, the depth it reached
and the message.
"""

from __future__ import annotations

import re

import pytest
import wasiverse

from tests_wasiverse._fixtures import _wasiverse_test_env, artifacts_ready

__all__ = ["_wasiverse_test_env", "artifacts_ready"]

pytestmark = pytest.mark.usefixtures("artifacts_ready")

FUEL = 10**12  # metered, so the depths hold on the engine they were measured on

COUNTED = """
n = 0
def mark():
    global n
    n += 1
{body}
try:
    go()
    print("none", n)
except RecursionError as e:
    print("RecursionError", n, e)
except MemoryError as e:
    print("MemoryError", n, e)
"""
STACK_OVERFLOW = r"Stack overflow \(used 11[23] kB\)"  # the window less CPython's 16 KiB guard
PARSER = r"Parser stack overflowed"

# name: (the recursive body, its exception's class, the message's pattern, the depth floor)
RECURSIONS = {
    "repr": (
        "class A:\n    def __repr__(self):\n        mark(); return repr(self)\ndef go(): repr(A())",
        "RecursionError",
        STACK_OVERFLOW,
        190,
    ),
    "getattr": (
        "class A:\n    def __getattr__(self, k):\n        mark(); return getattr(self, k)\n"
        "def go(): A().x",
        "RecursionError",
        STACK_OVERFLOW,
        190,
    ),
    "eq": (
        "class A:\n    def __eq__(self, o):\n        mark(); return self == o\ndef go(): A() == 1",
        "RecursionError",
        STACK_OVERFLOW,
        215,
    ),
    "hash": (
        "class A:\n    def __hash__(self):\n        mark(); return hash(self)\ndef go(): hash(A())",
        "RecursionError",
        STACK_OVERFLOW,
        195,
    ),
    "str": (
        "class A:\n    def __str__(self):\n        mark(); return str(self)\ndef go(): str(A())",
        "RecursionError",
        STACK_OVERFLOW,
        210,
    ),
    "format": (
        "class A:\n    def __format__(self, s):\n        mark(); return format(self, s)\n"
        "def go(): format(A(), '')",
        "RecursionError",
        STACK_OVERFLOW,
        155,
    ),
    "iter": (
        "class A:\n    def __iter__(self):\n        mark(); return iter(self)\ndef go(): iter(A())",
        "RecursionError",
        STACK_OVERFLOW,
        190,
    ),
    "len": (
        "class A:\n    def __len__(self):\n        mark(); return len(self)\ndef go(): len(A())",
        "RecursionError",
        STACK_OVERFLOW,
        205,
    ),
    "map": (
        "def go():\n    f = lambda x: (mark(), list(map(f, [x])))\n    f(1)",
        "RecursionError",
        STACK_OVERFLOW,
        195,
    ),
    "sorted-key": (
        "def k(x):\n    mark(); return sorted([1], key=k)\ndef go(): k(1)",
        "RecursionError",
        STACK_OVERFLOW,
        45,
    ),
    "cmp-to-key": (
        "import functools\ndef c(a, b):\n    mark(); sorted([1, 2], key=functools.cmp_to_key(c))"
        "\n    return 0\ndef go(): c(1, 2)",
        "RecursionError",
        STACK_OVERFLOW,
        45,
    ),
    "min-key": (
        "def k(x):\n    mark(); return min([1, 2], key=k)\ndef go(): k(1)",
        "RecursionError",
        STACK_OVERFLOW,
        165,
    ),
    "reduce": (
        "import functools\ndef f(a, b):\n    mark(); return functools.reduce(f, [1, 2])\n"
        "def go(): f(0, 0)",
        "RecursionError",
        STACK_OVERFLOW,
        220,
    ),
    "lru-cache": (
        "import functools\n@functools.lru_cache(None)\ndef f(k):\n    mark(); return f(k + 1)\n"
        "def go(): f(0)",
        "RecursionError",
        STACK_OVERFLOW,
        185,
    ),
    "heapq": (  # the thinnest margin measured
        "import heapq\nclass A:\n    def __lt__(self, o):\n        mark(); h = [A(), A()]; "
        "heapq.heapify(h); return True\ndef go(): heapq.heapify([A(), A()])",
        "RecursionError",
        STACK_OVERFLOW,
        215,
    ),
    "repr-list-of-self": (
        "class M:\n    def __repr__(s):\n        mark(); return repr([s])\ndef go(): repr(M())",
        "RecursionError",
        STACK_OVERFLOW,
        180,
    ),
    "pickle-reduce": (
        "import pickle\nclass A:\n    def __reduce__(self):\n        mark(); return (A, (A(),))\n"
        "def go(): pickle.dumps(A())",
        "RecursionError",
        STACK_OVERFLOW,
        145,
    ),
    "pickle-partial": (  # a partial that holds itself
        "import functools, pickle\ndef go():\n    f = functools.partial(min)\n"
        "    f.__setstate__((f, (), {}, {}))\n    pickle.dumps(f)",
        "RecursionError",
        STACK_OVERFLOW,
        0,
    ),
    "re-sub": (
        "import re\ndef r(m):\n    mark(); return re.sub('a', r, 'a')\ndef go(): r(None)",
        "RecursionError",
        STACK_OVERFLOW,
        130,
    ),
    "np-vectorize": (
        "import numpy as np\ndef f(x):\n    mark(); return np.vectorize(f)(np.array([x]))[0]\n"
        "def go(): f(1)",
        "RecursionError",
        STACK_OVERFLOW,
        85,
    ),
    "np-frompyfunc": (
        "import numpy as np\ndef f(x):\n    mark(); return u(x)\nu = np.frompyfunc(f, 1, 1)\n"
        "def go(): f(1)",
        "RecursionError",
        STACK_OVERFLOW,
        45,
    ),
    "np-apply-along-axis": (
        "import numpy as np\ndef f(a):\n    mark(); return np.apply_along_axis(f, 0, a)\n"
        "def go(): f(np.zeros(1))",
        "RecursionError",
        STACK_OVERFLOW,
        90,
    ),
    "pd-map": (
        "import pandas as pd\ndef f(x):\n    mark(); return pd.Series([x]).map(f).iloc[0]\n"
        "def go(): f(1)",
        "RecursionError",
        STACK_OVERFLOW,
        140,
    ),
    "eval": (
        "def f():\n    mark(); return eval('f()')\ndef go(): f()",
        "MemoryError",
        PARSER,
        160,
    ),
    "exec": (
        "def f():\n    mark(); exec('f()')\ndef go(): f()",
        "MemoryError",
        PARSER,
        140,
    ),
    # Callbacks into Python out of lxml's C libraries.
    "lxml-target": (
        "from lxml import etree\nclass Tg:\n    def start(self, tag, attrib):\n        mark(); "
        "etree.fromstring('<a/>', etree.XMLParser(target=Tg()))\n    def close(self): return None\n"
        "def go(): etree.fromstring('<a/>', etree.XMLParser(target=Tg()))",
        "RecursionError",
        STACK_OVERFLOW,
        60,
    ),
    "lxml-xpath-extension": (
        "from lxml import etree\ndoc = etree.fromstring('<a/>')\ndef f(ctx):\n    mark(); "
        "return doc.xpath('f()', extensions={(None, 'f'): f})\ndef go(): f(None)",
        "RecursionError",
        STACK_OVERFLOW,
        70,
    ),
    "lxml-resolver": (
        "from lxml import etree\nclass R(etree.Resolver):\n    def resolve(self, url, pid, ctx):\n"
        "        mark(); parse(); return self.resolve_string('', ctx)\ndef parse():\n"
        "    p = etree.XMLParser(load_dtd=True, no_network=False); p.resolvers.add(R())\n"
        "    etree.fromstring('<!DOCTYPE a SYSTEM \"x.dtd\"><a/>', p)\ndef go(): parse()",
        "RecursionError",
        STACK_OVERFLOW,
        75,
    ),
    "xslt-extension": (
        'from lxml import etree\nSHEET = etree.XML(\'<xsl:stylesheet version="1.0" xmlns:xsl='
        '"http://www.w3.org/1999/XSL/Transform" xmlns:x="urn:x"><xsl:template match="/">'
        '<a><xsl:value-of select="x:f()"/></a></xsl:template></xsl:stylesheet>\')\n'
        "DOC = etree.XML('<a/>')\ndef f(ctx):\n    mark(); etree.XSLT(SHEET)(DOC); return 'x'\n"
        "etree.FunctionNamespace('urn:x')['f'] = f\ndef go(): etree.XSLT(SHEET)(DOC)",
        "RecursionError",
        STACK_OVERFLOW,
        65,
    ),
    "setrecursionlimit": (
        "import sys\nsys.setrecursionlimit(100000)\nclass A:\n    def __repr__(self):\n"
        "        mark(); return repr(self)\ndef go(): repr(A())",
        "RecursionError",
        STACK_OVERFLOW,
        190,
    ),
}

PICKLE_DEEP = """import os, pickle
l = []
for i in range(100000): l = [l]
try:
    pickle.dumps(l)
    print("none", flush=True)
except RecursionError as e:
    print("RecursionError", 0, e, flush=True)
os._exit(0)
"""


DONE = "print('ok', flush=True)\nos._exit(0)"
LIMIT_FREE = (
    "import os\nN = {n}\nx = []\nfor i in range(N): x = [x]\ndel x\nprint('ok', flush=True)"
)
LIMIT_FREE_DICT = (
    "import os\nN = {n}\nx = {{}}\nfor i in range(N): x = {{'k': x}}\ndel x\n"
    "print('ok', flush=True)"
)
LIMIT_COMPILE = (
    "import os\nN = {n}\ntry:\n    compile('+'.join(['1'] * N), 's', 'eval')\n"
    "except RecursionError:\n    pass\n" + DONE
)
LIMIT_C14N = (
    "import os\nfrom lxml import etree\nN = {n}\nroot = etree.Element('a'); e = root\n"
    "for i in range(N): e = etree.SubElement(e, 'a')\netree.tostring(root, method='c14n')\n" + DONE
)
LIMIT_RELAXNG = (
    "import os\nfrom lxml import etree\nN = {n}\nroot = etree.Element('a'); e = root\n"
    "for i in range(N): e = etree.SubElement(e, 'a')\nrng = etree.RelaxNG(etree.XML("
    '\'<grammar xmlns="http://relaxng.org/ns/structure/1.0"><start><ref name="a"/></start>'
    '<define name="a"><element name="a"><optional><ref name="a"/></optional></element>'
    "</define></grammar>'))\nrng.validate(etree.ElementTree(root))\n" + DONE
)
LIMIT_RAISED = (
    "import os, sys\nN = {n}\nsys.setrecursionlimit(N)\ndef f(): f()\ntry:\n    f()\n"
    "except RecursionError:\n    pass\n" + DONE
)
# kind: (program, a depth that ends without a trap, a depth that traps)
LIMITS = {
    "free-list": (LIMIT_FREE, 24_000, 52_500),
    "free-dict": (LIMIT_FREE_DICT, 15_000, 32_000),
    "compile-terms": (LIMIT_COMPILE, 39_000, 82_000),
    "c14n-deep-tree": (LIMIT_C14N, 17_000, 34_000),
    "relaxng-deep-tree": (LIMIT_RELAXNG, 4_300, 9_000),
    "raised-recursion-limit": (LIMIT_RAISED, 32_000, 67_000),
}


CAUGHT = """import os
N = {n}
{build}
try:
    {act}
    r = "ok"
except Exception as e:
    r = type(e).__name__ + " " + str(e)[:60]
print(r, flush=True)
os._exit(0)
"""
NEST = "x = []\nfor i in range(N): x = [x]"
EXPAT_AGAIN = (
    "import xml.parsers.expat as E\ndef h(name, attrs):\n"
    "    p = E.ParserCreate(); p.StartElementHandler = h; p.Parse('<a/>', True)"
)
SAX_AGAIN = (
    "import xml.sax\nclass H(xml.sax.ContentHandler):\n    def startElement(self, n, a):\n"
    "        xml.sax.parseString(b'<a/>', H())"
)
ETREE_AGAIN = (
    "import xml.etree.ElementTree as ET\nclass T(ET.TreeBuilder):\n    def start(self, tag, a):\n"
    "        ET.fromstring('<a/>', parser=ET.XMLParser(target=T()))\n"
    "        return super().start(tag, a)"
)
HOOK = (
    "import json\nclass O:\n    def __init__(self, k): self.k = k\n"
    "def dflt(o): return [O(o.k - 1)] if o.k > 0 else []"
)
DEEP_TREE = (
    "from lxml import etree\nroot = etree.Element('a'); e = root\n"
    "for i in range(N): e = etree.SubElement(e, 'a')"
)
XSLT_CALL = (
    'from lxml import etree\nx = etree.XSLT(etree.XML(\'<xsl:stylesheet version="1.0" '
    'xmlns:xsl="http://www.w3.org/1999/XSL/Transform"><xsl:template match="/">'
    '<xsl:call-template name="r"><xsl:with-param name="n" select="%d"/></xsl:call-template>'
    '</xsl:template><xsl:template name="r"><xsl:param name="n"/><xsl:if test="$n &gt; 0">'
    '<xsl:call-template name="r"><xsl:with-param name="n" select="$n - 1"/></xsl:call-template>'
    "</xsl:if></xsl:template></xsl:stylesheet>' % N))"
)
XSLT_APPLY = (
    DEEP_TREE + '\nx = etree.XSLT(etree.XML(\'<xsl:stylesheet version="1.0" '
    'xmlns:xsl="http://www.w3.org/1999/XSL/Transform"><xsl:template match="a"><b>'
    "<xsl:apply-templates/></b></xsl:template></xsl:stylesheet>'))"
)
# kind: (depth, build, act, the printed line's start)
RAISES = {
    "json-loads": (
        400_000,
        "import json\ns = '[' * N + ']' * N",
        "json.loads(s)",
        "RecursionError",
    ),
    "eq-lists": (
        400_000,
        NEST + "\ny = []\nfor i in range(N): y = [y]",
        "x == y",
        "RecursionError",
    ),
    "repr-list": (400_000, NEST, "repr(x)", "RecursionError"),
    # hashing a tuple is guarded by the C-stack check, so a deep tuple raises
    "hash-tuple": (400_000, "x = ()\nfor i in range(N): x = (x,)", "hash(x)", "RecursionError"),
    "json-dumps": (400_000, "import json\n" + NEST, "json.dumps(x)", "RecursionError"),
    "json-default": (2_000, HOOK, "json.dumps(O(N), default=dflt)", "RecursionError"),
    "eval-parens": (199, "s = '(' * N + '1' + ')' * N", "eval(s)", "MemoryError Parser stack"),
    "eval-unary": (100_000, "s = '-' * N + '1'", "eval(s)", "MemoryError Parser stack"),
    "expat-handler": (0, EXPAT_AGAIN, "h(None, None)", "RecursionError"),
    "sax-handler": (0, SAX_AGAIN, "xml.sax.parseString(b'<a/>', H())", "RecursionError"),
    "etree-target": (
        0,
        ETREE_AGAIN,
        "ET.fromstring('<a/>', parser=ET.XMLParser(target=T()))",
        "RecursionError",
    ),
    "exception-group": (
        10_000,
        "import traceback\ng = ValueError(0)\nfor i in range(N): g = ExceptionGroup('g', [g])",
        "traceback.format_exception(g)",
        "ok",
    ),
    "xpath-parens": (
        6_000,
        "from lxml import etree",
        "etree.XML('<a/>').xpath('(' * N + '1' + ')' * N)",
        "XPathEvalError",
    ),
    "xpath-predicates": (
        6_000,
        "from lxml import etree",
        "etree.XML('<a/>').xpath('/a' + '[1]' * N)",
        "XPathEvalError",
    ),
    "xslt-call-template": (4_000, XSLT_CALL, "x(etree.XML('<a/>'))", "XSLTApplyError"),
    "xslt-apply-templates": (4_000, XSLT_APPLY, "x(etree.ElementTree(root))", "XSLTApplyError"),
}


def _recursed(done: wasiverse.Completed) -> tuple[str, int, str]:
    assert (done.exit_code, done.stopped) == (0, None), (done.stopped, done.stderr[-600:])
    line = done.stdout.decode().strip().splitlines()[-1]
    kind, depth, message = ([*line.split(" ", 2), ""])[:3]
    return kind, int(depth), message


@pytest.mark.parametrize("name", list(RECURSIONS))
def test_recursion_through_python_raises(name: str) -> None:
    """Recursion that runs through Python code, whether it passes through a dunder method, a
    builtin, the standard library, numpy, pandas or lxml's C libraries, raises RecursionError (or
    the parser's MemoryError, for eval and exec) instead of trapping, at no less than the depth
    measured for it less a tenth, with a message that says the stack overflowed."""
    body, kind, pattern, floor = RECURSIONS[name]
    done = wasiverse.run("python", ["-c", COUNTED.format(body=body)])
    got, depth, message = _recursed(done)
    assert got == kind and re.match(pattern, message), (got, depth, message)
    assert depth >= floor, (depth, floor)


def test_pickling_a_deep_list_raises() -> None:
    """pickle.dumps of a list nested 100,000 deep raises RecursionError; the list is never freed,
    so freeing it is not what is measured."""
    done = wasiverse.run("python", ["-c", PICKLE_DEEP])
    assert (done.exit_code, done.stopped) == (0, None), (done.stopped, done.stderr[-600:])
    assert done.stdout.decode().startswith("RecursionError 0 Stack overflow"), done.stdout


def test_the_guard_fires_112_kb_into_the_stack() -> None:
    """Python's guard on a metered run fires 112 kB into the stack, and its message says so."""
    done = wasiverse.run(
        "python", ["-c", COUNTED.format(body=RECURSIONS["repr"][0])], max_fuel=FUEL
    )
    got, _, message = _recursed(done)
    assert (got, message) == ("RecursionError", "Stack overflow (used 112 kB)"), (got, message)


@pytest.mark.parametrize("kind", list(LIMITS))
def test_deep_data_ends_at_its_limit_in_a_named_trap(kind: str) -> None:
    """Freeing, compiling, serializing, validating or recursing over data shallower than its
    limit ends without a trap; data past it ends in the trap "stack overflow", the host survives,
    and the next run works."""
    program, good, deep = LIMITS[kind]
    ok = wasiverse.run("python", ["-c", program.format(n=good)], max_fuel=FUEL)
    assert (ok.exit_code, ok.stopped) == (0, None), (ok.stopped, ok.stderr[-600:])
    assert ok.stdout.decode().startswith("ok"), ok.stdout
    bad = wasiverse.run("python", ["-c", program.format(n=deep)], max_fuel=FUEL)
    assert (bad.exit_code, bad.stopped) == (None, "stack overflow"), (bad, bad.stdout)
    after = wasiverse.run("python", ["-c", "print('ok')"])
    assert (after.exit_code, after.stdout) == (0, b"ok\n"), after


@pytest.mark.parametrize("kind", list(RAISES))
def test_deep_data_raises_its_own_exception(kind: str) -> None:
    """Recursion in C over nested data, in the parser, in expat's callbacks, over a deep
    exception group, in XPath and in XSLT ends in the library's own exception (or completes),
    and the next run works."""
    depth, build, act, start = RAISES[kind]
    done = wasiverse.run(
        "python", ["-c", CAUGHT.format(n=depth, build=build, act=act)], max_fuel=FUEL
    )
    assert (done.exit_code, done.stopped) == (0, None), (done.stopped, done.stderr[-600:])
    assert done.stdout.decode().startswith(start), done.stdout
    after = wasiverse.run("python", ["-c", "print('ok')"])
    assert (after.exit_code, after.stdout) == (0, b"ok\n"), after
