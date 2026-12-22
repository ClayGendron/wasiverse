"""Golden job: lxml over libxml2 and libxslt, and pandas' XML reader on it.
Usage: lxml_xml.py <data dir> <out dir>.

It writes three small files into the data folder first, then reads them back by path, so
libxml2's own file input (the carried patch's code on WASI) is what reads them. It prints only
what libxml2 2.14 (the oracle's wheel) and 2.15 (the guest's) share: no library version, no error
message, and no XSLT `method="html"` output, whose `<meta>` form changed in 2.15.
"""

import io
import os
import sys

import lxml
import pandas as pd
from lxml import etree
from lxml import html as lhtml

data, out = sys.argv[1], sys.argv[2]
print(
    f"versions python={sys.version_info[0]}.{sys.version_info[1]} lxml={lxml.__version__} "
    f"pandas={pd.__version__}"
)

# XPath: counts, namespaces, string functions, EXSLT regular expressions, sets and math.
doc = etree.fromstring(
    b"<r xmlns:a='urn:a'><i n='3'>gamma</i><i n='1'>alpha<a:b k='x'/></i>"
    b"<i n='2'>beta</i><!-- c --><?pi d?></r>"
)
EX = {
    "a": "urn:a",
    "re": "http://exslt.org/regular-expressions",
    "set": "http://exslt.org/sets",
    "math": "http://exslt.org/math",
}
print("count", doc.xpath("count(//i)"))
print(
    "ns",
    [e.tag for e in doc.xpath("//a:b", namespaces=EX)],
    doc.xpath("string(//a:b/@k)", namespaces=EX),
)
print("string", doc.xpath("concat(name(/*), '-', sum(//i/@n), '-', translate(//i[1], 'a', 'A'))"))
print(
    "substr", doc.xpath("substring-before(//i[2], 'ph')"), doc.xpath("normalize-space('  x  y ')")
)
print("regex", doc.xpath("//i[re:test(., '^[ab]')]/@n", namespaces=EX))
print("replace", doc.xpath("re:replace(string(//i[1]), 'm+', 'g', 'M')", namespaces=EX))
print("sets", [e.text for e in doc.xpath("set:distinct(//i | //i[1])", namespaces=EX)])
print(
    "math",
    doc.xpath("math:max(//i/@n)", namespaces=EX),
    doc.xpath("math:min(//i/@n)", namespaces=EX),
)
# XSLT with the xml output method: sorting, a parameter, EXSLT strings.
xslt = etree.XSLT(
    etree.fromstring(
        b"""<xsl:stylesheet version='1.0' xmlns:xsl='http://www.w3.org/1999/XSL/Transform'
 xmlns:str='http://exslt.org/strings' extension-element-prefixes='str'>
<xsl:param name='tag' select="'v'"/>
<xsl:output method='xml' indent='no'/>
<xsl:template match='/'><out total='{sum(//i/@n)}'><xsl:for-each select='//i'>
<xsl:sort select='@n' data-type='number' order='descending'/>
<xsl:element name='{$tag}'><xsl:value-of select='str:padding(2, "*")'/>
<xsl:value-of select='str:concat(str:tokenize(., "a"))'/></xsl:element></xsl:for-each>
</out></xsl:template></xsl:stylesheet>"""
    )
)
print("xslt", str(xslt(doc)).strip())
print("xslt param", str(xslt(doc, tag=etree.XSLT.strparam("w"))).strip())

# C14N, 1.0 and 2.0
c = etree.fromstring(b"<r xmlns:z='urn:z' b='2' a='1'><x/><!-- k --></r>")
print("c14n", etree.tostring(c, method="c14n"))
print("c14n2", etree.tostring(c, method="c14n2", with_comments=False))

# lxml.html: links, text_content, a document with a <meta charset> head
h = lhtml.fromstring(
    "<div><a href='/x'>one</a> and <a href='https://e.org/y'>two</a><p>p <b>b</b></p></div>"
)
print("links", [(e.tag, attr, link) for e, attr, link, _ in h.iterlinks()])
print("text", h.text_content())
page = lhtml.document_fromstring(
    "<html><head><meta charset='utf-8'><title>t</title></head><body><p>é</p></body></html>"
)
print("html", lhtml.tostring(page))
print("html broken", etree.tostring(etree.HTML(b"<p>a<b>b<p>c"), method="html"))

# Files by path in the data folder: a parse, XInclude and a DTD validation.
with open(os.path.join(data, "doc.xml"), "wb") as f:
    f.write(
        b'<?xml version="1.0"?>\n<!DOCTYPE d SYSTEM "d.dtd">\n<d k="v"><e>one</e><e>two</e></d>\n'
    )
with open(os.path.join(data, "d.dtd"), "wb") as f:
    f.write(b"<!ELEMENT d (e+)>\n<!ATTLIST d k CDATA #REQUIRED>\n<!ELEMENT e (#PCDATA)>\n")
with open(os.path.join(data, "inc.xml"), "wb") as f:
    f.write(
        b'<?xml version="1.0"?>\n<top xmlns:xi="http://www.w3.org/2001/XInclude">'
        b'<xi:include href="doc.xml"/></top>\n'
    )
t = etree.parse(os.path.join(data, "doc.xml"))
print("parse path", t.getroot().get("k"), [e.text for e in t.getroot()], t.docinfo.system_url)
inc = etree.parse(os.path.join(data, "inc.xml"))
inc.xinclude()
print("xinclude", [e.tag for e in inc.getroot().iter()], inc.getroot()[0].get("k"))
dtd = etree.DTD(os.path.join(data, "d.dtd"))
print("dtd", dtd.validate(t), dtd.validate(etree.fromstring(b"<d><x/></d>")))
print(
    "dtd parser",
    etree.parse(os.path.join(data, "doc.xml"), etree.XMLParser(dtd_validation=True)).getroot().tag,
)

# XML Schema
xsd = etree.XMLSchema(
    etree.XML(
        b"<xs:schema xmlns:xs='http://www.w3.org/2001/XMLSchema'>"
        b"<xs:element name='r'><xs:complexType><xs:sequence>"
        b"<xs:element name='n' type='xs:int' maxOccurs='3'/></xs:sequence></xs:complexType>"
        b"</xs:element></xs:schema>"
    )
)
print(
    "xsd", xsd.validate(etree.XML(b"<r><n>5</n></r>")), xsd.validate(etree.XML(b"<r><n>x</n></r>"))
)

# pandas: read_xml with an XPath, through lxml.
xml = (
    "<data><row><a>1</a><b>x</b></row><row><a>2</a><b>y</b></row><row><a>3</a><b>z</b></row></data>"
)
print("read_xml xpath", pd.read_xml(io.StringIO(xml), xpath="//row[a>1]").to_dict("list"))

# Writing by path, into the output folder.
w = etree.ElementTree(etree.XML(b"<w a='1'><v>\xc3\xa9</v></w>"))
w.write(os.path.join(out, "w.xml"), xml_declaration=True, encoding="UTF-8")
