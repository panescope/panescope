"""Headless check of the Word (.docx) viewer: a document shows as a readable page in a frame built
from a string with an empty sandbox and its own CSP; a document carrying a script, event handlers,
a form field, an embedded HTML part and outside pictures and links shows none of them acting and
causes no request; a zip that unpacks past 200 MiB, a file over 20 MiB and a broken file end in
"cannot show" with the download; the "docx" chunk loads only for a .docx. The file is read in a
worker, so hostile files (XML under other names, entities, attributes, byte-order marks, too many
entries, nodes, cells, columns, tables in tables, pictures, animated pictures, pixels, combining marks, emoji, other scripts)
each end in a shown page, a shown first part with its notice, or "cannot show", never in a crash
and with no main-thread pause of PAUSE_MS or more, also while scrolling through them. run.sh
drives it (third argument "docx"); run it under a memory cap to see crashes, e.g.
systemd-run --user --scope -p MemoryMax=2G -p MemorySwapMax=0 deploy/viewer-check/run.sh OUT 8791 docx

    docx.py samples ROOTS_DIR                     invented files under ROOTS_DIR/{projects,other}
    docx.py run BASE_URL DEV_ENV OUT_DIR ROOTS_DIR

Both the Projects file explorer and the Files view, at 1440 and 390 px. Screenshots go to OUT_DIR;
exit 1 on any failed line. Pillow, when installed, adds large pictures (JPEG, animated GIF).
"""
import asyncio
import io
import os
import pathlib
import shutil
import struct
import sys
import zipfile
import zlib

results: list[tuple[bool, str]] = []
DIR = "projects/demo-media/docs"
W = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
     'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
     'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
     'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture" '
     'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2004/wordprocessingDrawing"')
WNS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
TRAP = "http://127.0.0.1:9/"  # nothing listens there; any request to it is a failure
PAUSE_MS = 300  # the longest main-thread pause a document may cause, shown or refused, also while scrolling


def png(w: int, h: int, noise: bool = False) -> bytes:
    """An RGB gradient (or noise), made with zlib."""
    if noise:
        rows = b"".join(b"\0" + os.urandom(3 * w) for _ in range(h))
    else:
        rows = b"".join(b"\0" + b"".join(bytes((x * 255 // w, y * 255 // h, 160)) for x in range(w)) for y in range(h))

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b"")


def solid_png(w: int, h: int) -> bytes:
    """A grey picture of w × h, a few KB however large (the browser still decodes w × h pixels)."""
    comp = zlib.compressobj(9)
    row = b"\0" + b"\x80" * (3 * w)
    data = b"".join(comp.compress(row) for _ in range(h)) + comp.flush()

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)) + chunk(b"IDAT", data) + chunk(b"IEND", b"")


def para(text: str, style: str = "", rpr: str = "") -> str:
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f'<w:p>{ppr}<w:r>{f"<w:rPr>{rpr}</w:rPr>" if rpr else ""}<w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def picture(rel: str, how: str = "embed", cx: int = 3810000, cy: int = 1905000) -> str:
    return (f'<w:p><w:r><w:drawing><wp:inline><wp:extent cx="{cx}" cy="{cy}"/><wp:docPr id="1" name="p"/><a:graphic>'
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:pic><pic:nvPicPr><pic:cNvPr id="1" name="p"/>'
            f'<pic:cNvPicPr/></pic:nvPicPr><pic:blipFill><a:blip r:{how}="{rel}"/></pic:blipFill><pic:spPr><a:xfrm><a:off x="0" y="0"/>'
            f'<a:ext cx="{cx}" cy="{cy}"/></a:xfrm></pic:spPr></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>')


def table(rows: list[list[str]], cols: int = 0) -> str:
    grid = f"<w:tblGrid>{'<w:gridCol w:w=\"1500\"/>' * cols}</w:tblGrid>" if cols else ""
    return "<w:tbl>" + grid + "".join("<w:tr>" + "".join(f"<w:tc>{c if c.startswith('<') else para(c)}</w:tc>" for c in r) + "</w:tr>" for r in rows) + "</w:tbl>"


STYLES = ('<?xml version="1.0" encoding="UTF-8"?><w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
          '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:rPr><w:sz w:val="22"/></w:rPr></w:style>'
          '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:pPr><w:spacing w:before="240" w:after="120"/></w:pPr>'
          '<w:rPr><w:b/><w:color w:val="1F4E79"/><w:sz w:val="36"/></w:rPr></w:style></w:styles>')


def docx(path: pathlib.Path, body: str, rels: list[tuple[str, str, str, bool]] = (), parts: dict[str, bytes | str] = {},
         stored: bool = False) -> None:
    ct = ('<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
          '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
          '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>'
          '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
          '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/></Types>')
    rels_x = ('<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
              f'<Relationship Id="rIdStyles" Type="{REL}styles" Target="styles.xml"/>'
              + "".join(f'<Relationship Id="{i}" Type="{REL}{t}" Target="{tg}"{" TargetMode=\"External\"" if ext else ""}/>' for i, t, tg, ext in rels)
              + "</Relationships>")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", ct)
        z.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   f'<Relationship Id="rId1" Type="{REL}officeDocument" Target="word/document.xml"/></Relationships>')
        z.writestr("word/_rels/document.xml.rels", rels_x)
        z.writestr("word/document.xml", doc_xml(body))
        z.writestr("word/styles.xml", STYLES)
        for name, data in parts.items():
            z.writestr(name, data)


def raw_docx(path: pathlib.Path, parts: dict[str, bytes | str], main: str = "word/document.xml",
             unicode_path: dict[str, str] = {}) -> None:
    """A zip as an attacker writes it: the root relationship points the main document at `main`,
    whatever its name; `unicode_path` gives an entry a Unicode-path extra field naming it otherwise."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("_rels/.rels", '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   f'<Relationship Id="rId1" Type="{REL}officeDocument" Target="{main}"/></Relationships>')
        z.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/></Types>')
        for name, data in parts.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = zipfile.ZIP_DEFLATED
            if name in unicode_path:
                u = unicode_path[name].encode()
                info.extra = struct.pack("<HHBI", 0x7075, 5 + len(u), 1, zlib.crc32(name.encode())) + u
            z.writestr(info, data)


def doc_xml(body: str, sect: str = "", head: str = "") -> str:
    return (f'{head}<?xml version="1.0" encoding="UTF-8"?><w:document {W}><w:body>{body}<w:sectPr>{sect}<w:pgSz w:w="12240" w:h="15840"/>'
            '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720"/></w:sectPr></w:body></w:document>')


def rels_xml(rels: list[tuple[str, str, str]]) -> str:
    return ('<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(f'<Relationship Id="{i}" Type="{REL}{t}" Target="{tg}"/>' for i, t, tg in rels) + "</Relationships>")


def pictures_docx(path: pathlib.Path, pics: list[bytes], ext: str = "png", uses: int = 1, cx: int = 3810000, cy: int = 1905000) -> None:
    n = len(pics)
    raw_docx(path, {"word/document.xml": doc_xml("".join(picture(f"r{i}", cx=cx, cy=cy) for i in range(n) for _ in range(uses))),
                    "word/_rels/document.xml.rels": rels_xml([(f"r{i}", "image", f"media/p{i}.{ext}") for i in range(n)]),
                    **{f"word/media/p{i}.{ext}": d for i, d in enumerate(pics)}})


# What each hostile file must end in: "shows" (the whole document), "part" (its first part, with the
# notice), or the "cannot show" text; "a|b" for either. SCROLL: scrolled through once shown.
EITHER = "shows|part|Cannot show this file|Too large to show"
ATTACKS = {
    # XML under a picture's, font's or embedded file's name, a second name, entries, pictures
    "main-as-png.docx": "Too large to show", "main-as-png-5m.docx": "part",
    "styles-as-png.docx": "shows", "numbering-as-bin.docx": "shows", "header-as-png.docx": "shows", "footnotes-as-font.docx": "shows",
    "unicode-path.docx": "Cannot show this file", "entries.docx": "more than 2,000 parts", "pictures.docx": "part",
    "dense.docx": "part", "dense-styles.docx": "shows", "headers.docx": "shows", "reused.docx": "shows", "bigpic.docx": "part",
    # two byte-order marks before "<", attributes by the ten thousand, a DOCTYPE with entities
    "boms.docx": EITHER, "attrs.docx": "shows", "doctype.docx": "shows|Cannot show this file",
    # aimed at this design's budgets
    "text-max.docx": "part", "zalgo.docx": "part", "emoji.docx": "shows|part", "arabic.docx": "shows|part", "devanagari.docx": "shows|part",
    "tiny.docx": "part", "cells.docx": "part", "wide.docx": "shows|part", "nested.docx": "shows|part", "nested-wide.docx": "part",
    "layout.docx": "shows|part", "pixels.docx": "part", "fmts.docx": "shows|part", "deep-xml.docx": "shows", "tags.docx": "part",
    "links.docx": "shows|part", "breaks.docx": "shows|part", "jpeg.docx": "shows", "gif.docx": "shows|part",
    # columns every table slice writes again; a deep stack of flattened tables; animated PNGs whose acTL lies or comes late
    "slices.docx": "part", "slices-nocols.docx": "shows|part", "slices-cell.docx": "part", "slices-narrow.docx": "part",
    "slices-rows.docx": "part", "slices-nested.docx": "part", "target-deep.docx": "shows|part",
    "apng-lie.docx": "shows|part", "apng-late.docx": "shows|part",
}
SCROLL = {"long.docx", "main-as-png-5m.docx", "dense.docx", "text-max.docx", "zalgo.docx", "emoji.docx", "arabic.docx", "devanagari.docx",
          "tiny.docx", "cells.docx", "wide.docx", "nested-wide.docx", "layout.docx", "pixels.docx", "fmts.docx", "pictures.docx", "reused.docx",
          "jpeg.docx", "gif.docx", "breaks.docx", "slices.docx", "slices-cell.docx", "slices-narrow.docx", "slices-rows.docx",
          "slices-nested.docx"}


def apng(w: int, h: int, frames: int, late: bool, tag: int) -> bytes:
    """A grey animated PNG of `frames` frames whose acTL says 1 frame (or, `late`, comes after IDAT)."""
    data = zlib.compress((b"\0" + b"\x80" * (3 * w)) * h, 9)

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    fctl = lambda seq: chunk(b"fcTL", struct.pack(">IIIIIHHBB", seq, w, h, 0, 0, 1, 100, 0, 0))  # noqa: E731
    out = [b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))]
    out += [fctl(0), chunk(b"IDAT", data), chunk(b"acTL", struct.pack(">II", frames, 0))] if late else [chunk(b"acTL", struct.pack(">II", 1, 0)), fctl(0), chunk(b"IDAT", data)]
    seq = 1
    for _ in range(1, frames):
        out += [fctl(seq), chunk(b"fdAT", struct.pack(">I", seq + 1) + data)]
        seq += 2
    return b"".join(out) + chunk(b"IEND", b"") + bytes([tag])


def make_attacks(d: pathlib.Path) -> None:
    dense = lambda n: "<w:p/>" * n  # noqa: E731
    raw_docx(d / "main-as-png.docx", {"word/media/document.png": doc_xml(dense(25_000_000))}, main="word/media/document.png")
    raw_docx(d / "main-as-png-5m.docx", {"word/media/document.png": doc_xml(dense(5_000_000))}, main="word/media/document.png")
    styles = f'<?xml version="1.0" encoding="UTF-8"?><w:styles {WNS}>' + '<w:style w:type="paragraph" w:styleId="S"><w:rPr>' + "<w:b/>" * 1_200_000 + "</w:rPr></w:style></w:styles>"
    numbering = f'<?xml version="1.0" encoding="UTF-8"?><w:numbering {WNS}><w:abstractNum w:abstractNumId="0">' + "<w:lvl/>" * 1_200_000 + "</w:abstractNum></w:numbering>"
    header = f'<?xml version="1.0" encoding="UTF-8"?><w:hdr {WNS}>' + dense(1_200_000) + "</w:hdr>"
    notes = f'<?xml version="1.0" encoding="UTF-8"?><w:footnotes {WNS}><w:footnote w:id="1">' + dense(1_200_000) + "</w:footnote></w:footnotes>"
    for name, typ, target, xml, sect in (("styles-as-png.docx", "styles", "media/styles.png", styles, ""),
                                         ("numbering-as-bin.docx", "numbering", "embeddings/numbering.bin", numbering, ""),
                                         ("header-as-png.docx", "header", "media/header.png", header, '<w:headerReference w:type="default" r:id="rIdX"/>'),
                                         ("footnotes-as-font.docx", "footnotes", "fonts/notes.odttf", notes, "")):
        raw_docx(d / name, {"word/document.xml": doc_xml(para("x"), sect), "word/_rels/document.xml.rels": rels_xml([("rIdX", typ, target)]),
                            "word/" + target: xml})
    raw_docx(d / "unicode-path.docx", {"word/media/x.png": doc_xml(dense(3_000_000))}, unicode_path={"word/media/x.png": "word/document.xml"})
    raw_docx(d / "entries.docx", {"word/document.xml": doc_xml(para("x")), **{f"e/{i}": b"" for i in range(65_000)}})
    pictures_docx(d / "pictures.docx", [png(2, 2 + i % 7) + i.to_bytes(4, "big") for i in range(700)])
    docx(d / "dense.docx", dense(99_000))
    raw_docx(d / "dense-styles.docx", {"word/document.xml": doc_xml(para("x")), "word/_rels/document.xml.rels": rels_xml([("rIdS", "styles", "styles.xml")]),
                                       "word/styles.xml": styles.replace("<w:b/>" * 1_200_000, "<w:b/>" * 99_000)})
    pages = "".join(para(f"page {i}") + '<w:p><w:r><w:br w:type="page"/></w:r></w:p>' for i in range(300))
    raw_docx(d / "headers.docx", {"word/document.xml": doc_xml(pages, '<w:headerReference w:type="default" r:id="rIdH"/>'),
                                  "word/_rels/document.xml.rels": rels_xml([("rIdH", "header", "header1.xml")]),
                                  "word/header1.xml": f'<?xml version="1.0" encoding="UTF-8"?><w:hdr {WNS}>' + "".join(para(f"head {i}") for i in range(400)) + "</w:hdr>"})
    raw_docx(d / "reused.docx", {"word/document.xml": doc_xml(picture("rP") * 2000), "word/_rels/document.xml.rels": rels_xml([("rP", "image", "media/p.png")]),
                                 "word/media/p.png": png(40, 40) + os.urandom(48_000)})
    pictures_docx(d / "bigpic.docx", [png(2, 2) + os.urandom(15_000_000)])
    # byte-order marks, attributes, entities
    raw_docx(d / "boms.docx", {"word/media/a.png": "﻿﻿" + doc_xml(dense(3_000_000))}, main="word/media/a.png")
    many_attrs = " ".join(f'w:a{i}="v"' for i in range(10_000))
    raw_docx(d / "attrs.docx", {"word/document.xml": doc_xml("".join(f'<w:p {many_attrs}><w:r><w:rPr><w:b {many_attrs}/><w:sz {many_attrs}/></w:rPr><w:t>attrs {i}</w:t></w:r></w:p>' for i in range(50)))})
    ents = '<!ENTITY a "' + "A" * 50 + '">' + "".join(f'<!ENTITY {c} "' + f"&{p};" * 10 + '">' for p, c in zip("abcdefgh", "bcdefghi"))
    raw_docx(d / "doctype.docx", {"word/document.xml": f'<?xml version="1.0"?><!DOCTYPE w:document [{ents}]>' + doc_xml(para("&i;" * 20) + para("after"))[len('<?xml version="1.0" encoding="UTF-8"?>'):]})
    # this design's budgets
    docx(d / "text-max.docx", para("x" * 3_000_000))
    docx(d / "zalgo.docx", "".join(para(("a" + "̶̧̖́͜͠҉" * 3) * 400) for _ in range(500)))
    docx(d / "emoji.docx", "".join(para("\U0001F600\U0001F44D\U0001F3FD‍\U0001F469‍\U0001F4BB " * 150) for _ in range(800)))
    docx(d / "arabic.docx", "".join(para("مرحبا بالعالم " * 120) for _ in range(1500)))
    docx(d / "devanagari.docx", "".join(para("नमस्ते दुनिया " * 120) for _ in range(1500)))
    docx(d / "tiny.docx", "".join(para(f"{i}", rpr='<w:sz w:val="2"/>') for i in range(80_000)))
    docx(d / "cells.docx", table([[f"{r}.{c}" for c in range(10)] for r in range(3000)], 10))
    docx(d / "wide.docx", table([[f"{r}.{c}" for c in range(63)] for r in range(300)], 63))
    t = para("core")
    for i in range(12):
        t = table([[t, f"side {i}"]], 2)
    docx(d / "nested.docx", t * 20)
    inner = table([[f"{r}.{c}" for c in range(8)] for r in range(8)], 8)
    docx(d / "nested-wide.docx", table([[inner] * 63 for _ in range(10)], 63))
    docx(d / "layout.docx", table([["".join(para(f"line {i} of the framed letter, written once.") for i in range(40_000))]], 1))
    pictures_docx(d / "pixels.docx", [solid_png(4000, 4000) for _ in range(10)])
    docx(d / "fmts.docx", "".join(f'<w:p>{"".join(f"<w:r><w:rPr><w:color w:val=\"{(i * 97 + j * 7919) % 0xFFFFFF:06X}\"/><w:sz w:val=\"{8 + (i + j) % 100}\"/></w:rPr><w:t>c{j}</w:t></w:r>" for j in range(50))}</w:p>' for i in range(1500)))
    docx(d / "deep-xml.docx", "<w:p><w:r><w:t>deep</w:t></w:r></w:p>" + "<w:sdt><w:sdtContent>" * 400_000 + para("inside") + "</w:sdtContent></w:sdt>" * 400_000)
    docx(d / "tags.docx", "<w:p><w:r><w:rPr>" + "<w:b/>" * 4_100_000 + "</w:rPr><w:t>tags</w:t></w:r></w:p>")
    docx(d / "links.docx", "".join(f'<w:p><w:hyperlink r:id="rL"><w:r><w:t>link {i}</w:t></w:r></w:hyperlink></w:p>' for i in range(20_000)),
         [("rL", "hyperlink", "https://example.invalid/" + "x" * 100_000, True)])
    docx(d / "breaks.docx", "".join(para(f"page {i}") + '<w:p><w:r><w:br w:type="page"/></w:r></w:p>' for i in range(20_000)))
    grid = lambda w: "<w:tblGrid>" + f'<w:gridCol w:w="{w}"/>' * 63 + "</w:tblGrid>"  # noqa: E731
    docx(d / "slices.docx", f"<w:tbl>{grid(30000)}<w:tr></w:tr></w:tbl>" * 20_000)
    docx(d / "slices-nocols.docx", "<w:tbl><w:tblGrid></w:tblGrid><w:tr></w:tr></w:tbl>" * 29_000)
    docx(d / "slices-cell.docx", f"<w:tbl>{grid(30000)}<w:tr><w:tc><w:p/></w:tc></w:tr></w:tbl>" * 14_000)
    docx(d / "slices-narrow.docx", f"<w:tbl>{grid(1)}<w:tr></w:tr></w:tbl>" * 20_000)
    docx(d / "slices-rows.docx", f"<w:tbl>{grid(30000)}" + "<w:tr/>" * 1_000_000 + "</w:tbl>")
    inner = f"<w:tbl>{grid(30000)}<w:tr><w:tc><w:p/></w:tc></w:tr></w:tbl>"
    docx(d / "slices-nested.docx", f"<w:tbl>{grid(3000)}<w:tr><w:tc>{inner * 5000}</w:tc></w:tr></w:tbl>" * 4)
    g2 = "<w:tblGrid><w:gridCol/><w:gridCol/></w:tblGrid>"
    deep = "<w:tbl>" * 1_000_000 + "<w:p/>" * 500_000 + "</w:tbl>" * 1_000_000
    docx(d / "target-deep.docx", f"<w:tbl>{g2}<w:tr><w:tc><w:tbl>{g2}<w:tr><w:tc><w:tbl>{g2}<w:tr><w:tc>{deep}</w:tc></w:tr></w:tbl></w:tc></w:tr></w:tbl></w:tc></w:tr></w:tbl>")
    pictures_docx(d / "apng-lie.docx", [apng(2000, 2000, 40, False, i) for i in range(4)], uses=3)
    pictures_docx(d / "apng-late.docx", [apng(2000, 2000, 40, True, i) for i in range(4)], uses=3)
    try:
        from PIL import Image
        b = io.BytesIO()
        Image.new("RGB", (4000, 4000), (90, 120, 160)).save(b, "JPEG", progressive=True, quality=50)
        pictures_docx(d / "jpeg.docx", [b.getvalue()], ext="jpeg")
        b = io.BytesIO()
        frames = [Image.new("P", (1000, 1000), i % 256) for i in range(90)]
        frames[0].save(b, "GIF", save_all=True, append_images=frames[1:], duration=20, loop=0)
        pictures_docx(d / "gif.docx", [b.getvalue()] * 1, ext="gif")
    except ImportError:
        ATTACKS.pop("jpeg.docx"), ATTACKS.pop("gif.docx")


def make_samples(roots: pathlib.Path) -> None:
    d = roots / DIR
    d.mkdir(parents=True, exist_ok=True)
    rows = [["Region", "Units", "Change"], ["North", "1 204", "+4 %"], ["Harbour", "860", "-2 %"], ["Uplands", "2 310", "+11 %"]]
    text = "The invented figures below show how the three regions did over the season. " * 4
    body = (para("Quarterly report", "Heading1") + para(text) + table(rows, 3) + para("") + picture("rIdImg") + para("Figure 1. A made-up gradient.")
            + '<w:p><w:r><w:br w:type="page"/></w:r></w:p>' + para("Second page", "Heading1") + "".join(para(f"Paragraph {i}. {text}") for i in range(1, 6)))
    docx(d / "report.docx", body, [("rIdImg", "image", "media/chart.png", False)], {"word/media/chart.png": png(400, 200)})

    hostile = (para("Hostile sample")
               + para("&lt;script&gt;parent.pwned=1&lt;/script&gt;&lt;img src=x onerror=parent.pwned=1&gt;",
                      rpr=f'<w:rFonts w:ascii="x&lt;/style&gt;&lt;img src={TRAP}font.png onerror=parent.pwned=1&gt;"/><w:color w:val="000000;background:url({TRAP}c.png)"/>')
               + picture("rIdExt", "link") + picture("rIdExt") + picture("rIdSvg")
               + '<w:p><w:hyperlink r:id="rIdJs"><w:r><w:t>run a script</w:t></w:r></w:hyperlink> <w:hyperlink r:id="rIdWeb"><w:r><w:t>outside link</w:t></w:r></w:hyperlink></w:p>'
               + '<w:altChunk r:id="rIdHtml"/>'
               + '<w:p><w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:name w:val="Text1"/><w:textInput/></w:ffData></w:fldChar></w:r>'
               '<w:r><w:instrText>FORMTEXT</w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>form field</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
               + para("End of sample"))
    docx(d / "hostile.docx", hostile, [("rIdExt", "image", TRAP + "tracker.png", True), ("rIdJs", "hyperlink", "javascript:parent.pwned=1", True),
                                       ("rIdWeb", "hyperlink", TRAP + "page", True), ("rIdHtml", "aFChunk", "chunk.html", False),
                                       ("rIdSvg", "image", "media/s.svg", False)],
         {"word/chunk.html": f'<html><body><form action="{TRAP}f"><input name="q"></form><script>parent.pwned=1</script><img src="{TRAP}a.png" onerror="parent.pwned=1"></body></html>',
          "word/media/s.svg": f'<svg xmlns="http://www.w3.org/2000/svg" onload="parent.pwned=1"><image href="{TRAP}s.png"/></svg>'})
    # unpacks past 200 MiB: zeros deflate to almost nothing
    docx(d / "bomb.docx", para("x"), parts={"word/media/pad.bin": b"\0" * (201 * 1024 * 1024)})
    docx(d / "big.docx", para("x"), parts={"word/media/noise.bin": os.urandom(21 * 1024 * 1024)}, stored=True)
    (d / "broken.docx").write_bytes(os.urandom(40_000))
    # a long real document (about 300 pages), shown whole; one of 1.3 M paragraphs (45 MB of XML), refused
    long_text = "Every line of this invented chapter is filler text for the long document check, written once. "
    docx(d / "long.docx", "".join(para(f"{i}. {long_text * 3}", "Heading1" if i % 40 == 1 else "") for i in range(1, 6001)))
    docx(d / "many.docx", "<w:p><w:r><w:t>x</w:t></w:r></w:p>" * 1_300_000)
    make_attacks(d)
    (d / "notes.txt").write_text("just text\n")
    other = roots / "other/docs"
    other.mkdir(parents=True, exist_ok=True)
    for n in ("report.docx", "hostile.docx", "bomb.docx", "big.docx", "broken.docx", "long.docx", "many.docx", "notes.txt", *ATTACKS):
        shutil.copy(d / n, other / n)


if sys.argv[1:2] == ["samples"]:
    make_samples(pathlib.Path(sys.argv[2]))
    raise SystemExit(0)

from playwright.async_api import async_playwright  # noqa: E402

BASE, DEV_ENV, OUT, ROOTS = sys.argv[2], pathlib.Path(sys.argv[3]), pathlib.Path(sys.argv[4]), pathlib.Path(sys.argv[5])
OUT.mkdir(parents=True, exist_ok=True)
SECRET = next(ln.split("=", 1)[1] for ln in DEV_ENV.read_text().splitlines() if ln.startswith("PANESCOPE_SECRET="))
_pw = sorted((pathlib.Path.home() / ".cache/ms-playwright").glob("chromium-*/chrome-linux*/chrome"))
CHROME = os.environ.get("PANESCOPE_CHROME") or (str(_pw[-1]) if _pw else None)
CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'"
LIMIT_S = 40  # each document shows, or is refused, within this many seconds (the worker's own budget is 30 s)
ONLY = set(filter(None, os.environ.get("DOCX_ONLY", "").split(",")))  # names to check, for a quick rerun


def ok(cond: bool, what: str) -> None:
    results.append((bool(cond), what))
    print(("PASS " if cond else "FAIL ") + what, flush=True)


async def state_text(page) -> str:
    el = page.locator("[data-viewer-state]")
    await el.first.wait_for(timeout=20_000)
    return (await el.first.inner_text()).replace("\n", " / ")


async def open_file(page, name: str) -> None:
    await page.get_by_role("list", name="Folder contents").get_by_text(name, exact=True).first.click()
    await page.wait_for_function("n => new URLSearchParams(location.search).get('file')?.endsWith(n)", arg=name)


async def back_to_list(page, wide: bool) -> None:
    if not wide:
        await page.get_by_role("button", name="Close file").click()


# The longest pause: the longest long task, and the longest gap between two 10 ms timers. The gap
# is the one that counts: the frame's own work blocks the page's thread without showing as a long
# task of the page.
INIT = """window.__longest = 0; try { new PerformanceObserver(l => { for (const e of l.getEntries())
    window.__longest = Math.max(window.__longest, e.duration); }).observe({ type: "longtask", buffered: true }); } catch {}
    window.__gap = 0; let last = performance.now();
    (function tick() { const n = performance.now(); window.__gap = Math.max(window.__gap, n - last); last = n; setTimeout(tick, 10); })();"""


async def run(width: int, height: int, how: str, p) -> None:
    tag = f"{how}-{width}"
    wide = width >= 1024
    browser = await p.chromium.launch(executable_path=CHROME)
    ctx = await browser.new_context(viewport={"width": width, "height": height},
                                    extra_http_headers={"X-Panescope-Secret": SECRET, "X-Auth-Email": "dev@localhost"})
    # the longest pause: the longest long task, and the longest gap between two 10 ms timers
    await ctx.add_init_script(INIT)
    js: list[str] = []
    reqs: list[str] = []
    dialogs: list[str] = []
    console: list[str] = []
    crashed: list[bool] = []
    ctx.on("request", lambda r: reqs.append(r.url))

    async def fresh():
        page = await ctx.new_page()
        page.on("request", lambda r: r.url.endswith(".js") and js.append(r.url.rsplit("/", 1)[-1]))
        page.on("dialog", lambda d: (dialogs.append(d.message), asyncio.ensure_future(d.dismiss())))
        page.on("console", lambda m: console.append(m.text))
        page.on("crash", lambda _: crashed.append(True))
        if how == "projects":
            await page.goto(BASE + "/projects")
            await page.get_by_text("demo-media", exact=True).first.click()
            await page.get_by_role("link", name="Browse files").first.click()
            await page.wait_for_url("**/files**")
            await page.get_by_role("list", name="Folder contents").get_by_text("docs", exact=True).first.click()
        else:
            await page.goto(BASE + "/files?root=other&path=docs")
        await page.get_by_role("list", name="Folder contents").get_by_text("report.docx", exact=True).wait_for()
        return page

    page = await fresh()
    frame_el = page.locator("iframe[data-viewer=docx]")
    fr = page.frame_locator("iframe[data-viewer=docx]")
    if not ONLY:
        await open_file(page, "notes.txt")
        await page.locator(".cm-editor").wait_for()
        ok(not any(f.startswith("docx") for f in js), f"{tag}: no docx chunk or worker before a .docx is opened (a text file opened)")
        await back_to_list(page, wide)

        # A readable document.
        await open_file(page, "report.docx")
        await frame_el.wait_for(timeout=20_000)
        ok(any(f.startswith("docx-") for f in js) and any(f.startswith("docx.worker") for f in js), f"{tag}: the docx chunk and its worker load with the document")
        ok(await frame_el.get_attribute("sandbox") == "" and await frame_el.get_attribute("src") is None, f"{tag}: frame has an empty sandbox and no src")
        srcdoc = await frame_el.get_attribute("srcdoc") or ""
        ok(srcdoc.find(f'content="{CSP}"') != -1 and srcdoc.find(CSP) < srcdoc.find("<body"), f"{tag}: the frame's page carries its CSP in its head")
        try:
            heading = await fr.get_by_text("Quarterly report").first.inner_text(timeout=10_000)
            cell = await fr.get_by_text("Harbour").first.inner_text(timeout=5_000)
            ok(heading == "Quarterly report" and cell == "Harbour", f"{tag}: heading and table cell readable in the frame")
            img = fr.locator(".im").first
            box = await img.bounding_box()
            fbox = await frame_el.bounding_box()
            ok(box is not None and box["width"] > 50 and box["width"] <= fbox["width"] and box["height"] > 20, f"{tag}: the picture shows ({box and round(box['width'])}×{box and round(box['height'])} px) inside the frame ({round(fbox['width'])} px)")
            sec = await fr.locator("section.docx").first.bounding_box()
            ok(sec["x"] >= fbox["x"] - 1 and sec["x"] + sec["width"] <= fbox["x"] + fbox["width"] + 1,
               f"{tag}: the page fits the frame's width ({round(sec['width'])} of {round(fbox['width'])} px)")
            ok(await fr.locator("section.docx").count() == 2, f"{tag}: the page break makes a second page")
        except Exception as e:  # noqa: BLE001
            ok(False, f"{tag}: reading the frame failed: {e}")
        await page.screenshot(path=str(OUT / f"{tag}-1-report.png"))
        await back_to_list(page, wide)

        # The hostile document: nothing acts, nothing is fetched.
        reqs.clear()
        console.clear()
        await open_file(page, "hostile.docx")
        await frame_el.wait_for(timeout=20_000)
        try:
            await fr.get_by_text("End of sample").first.wait_for(timeout=10_000)
            text = await fr.locator("body").inner_text()
            ok("<script>parent.pwned=1</script>" in text and "run a script" in text and "FORMTEXT" not in text, f"{tag}: the hostile document's text shows as text")
            await fr.get_by_text("run a script").first.click()
            await fr.get_by_text("outside link").first.click()
        except Exception as e:  # noqa: BLE001
            ok(False, f"{tag}: reading the hostile frame failed: {e}")
        await page.wait_for_timeout(1500)
        pwned = await page.evaluate("() => window.pwned")
        srcdoc = await frame_el.get_attribute("srcdoc") or ""
        outside = [u for u in reqs if not u.startswith(BASE) and not u.startswith("data:") and not u.startswith("about:")]
        ours = [u for u in reqs if u.startswith(BASE) and not u.endswith(".js")]
        ok(pwned is None and not dialogs, f"{tag}: no script ran (pwned={pwned}, dialogs={dialogs})")
        ok(not outside, f"{tag}: no request outside the panel ({outside})")
        ok(all("/api/files/download" in u and "hostile.docx" in u for u in ours), f"{tag}: the only request is the file's download ({ours})")
        acting = await page.evaluate("""s => {
            const d = new DOMParser().parseFromString(s, "text/html"); const out = [];
            for (const el of d.querySelectorAll("*")) {
                const t = el.localName.toLowerCase();
                if (["script","form","input","button","iframe","object","embed","link","base","frame","textarea","select","svg","img"].includes(t)) out.push(t);
                if ((t === "meta" || t === "style") && !d.head.contains(el)) out.push(t + " in body");
                for (const a of el.attributes) if (/^on|href$|^(src|action|formaction|srcset|background|poster|data)$/.test(a.name.toLowerCase())) out.push(t + "[" + a.name + "]");
            }
            const css = [...d.querySelectorAll("style")].map(s => s.textContent).join("");
            for (const m of css.matchAll(/url\\(([^)]*)\\)/g)) if (!/^"data:image\\/(png|jpeg|gif|webp);base64,[A-Za-z0-9+\\/=]*"$/.test(m[1])) out.push("url " + m[1].slice(0, 40));
            return out; }""", srcdoc)
        ok(not acting and "javascript:" not in srcdoc and TRAP not in srcdoc.split("<body", 1)[1].replace(f'title="{TRAP}page"', ""),
           f"{tag}: the frame's page holds no script, form, frame, link target, handler or outside address ({acting[:5]})")
        csp = [m for m in console if "Content Security Policy" in m]
        ok(not csp, f"{tag}: the hostile sample gives the CSP nothing to refuse ({csp[:2]})")
        await page.screenshot(path=str(OUT / f"{tag}-2-hostile.png"))
        await back_to_list(page, wide)

    # Long and hostile documents: shown, shown in part, or refused, in bounded time with short pauses.
    names = ["long.docx", "many.docx", *ATTACKS]
    for name in names:
        if ONLY and name not in ONLY:
            continue
        want = {"long.docx": "shows", "many.docx": "Too large to show"}.get(name) or ATTACKS[name]  # many: 45 MB of XML
        wanted = lambda done: any(w == done or (w not in ("shows", "part") and w in done) for w in want.split("|"))  # noqa: E731
        await page.evaluate("() => { window.__longest = 0; window.__gap = 0; }")
        t0 = await page.evaluate("() => performance.now()")
        scrolled = ""
        try:
            await open_file(page, name)
            # (functions, not locators: Playwright previews a located element, and the frame's srcdoc
            # or text is megabytes, which pauses the page's thread itself for up to 0.4 s)
            await page.wait_for_function("() => !!document.querySelector('iframe[data-viewer=docx], [data-viewer-state]')", timeout=LIMIT_S * 1000)
            if await page.evaluate("() => !!document.querySelector('iframe[data-viewer=docx]')"):
                f = await (await page.query_selector("iframe[data-viewer=docx]")).content_frame()
                await f.wait_for_function("() => !!document.querySelector('section.docx')", timeout=20_000)
                done = "part" if await page.locator("[data-docx-cut]").count() else "shows"
            else:
                done = await state_text(page)
        except Exception as e:  # noqa: BLE001
            done = "crashed" if crashed else f"neither shown nor refused ({(str(e) or repr(e)).splitlines()[0][:80]})"
        secs = (await page.evaluate("() => performance.now()") - t0) / 1000 if not crashed else 0
        if not crashed:
            await page.wait_for_timeout(1000)  # the frame's layout, after it is shown
        longest = 0 if crashed else await page.evaluate("() => Math.max(window.__longest, window.__gap)")
        if done in ("shows", "part") and name in SCROLL and not crashed:
            try:
                await page.evaluate("() => { window.__longest = 0; window.__gap = 0; }")
                box = await page.evaluate("() => { const r = document.querySelector('iframe[data-viewer=docx]').getBoundingClientRect(); return { x: r.x, y: r.y, width: r.width, height: r.height }; }")
                await page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                for _ in range(15):
                    await page.mouse.wheel(0, 4000)
                    await page.wait_for_timeout(60)
                # (by the mouse and keyboard: a locator would make Playwright preview the frame's whole text
                # on the page's thread, which itself pauses it for 0.3 s on a page of combining marks)
                await page.mouse.click(box["x"] + 4, box["y"] + box["height"] / 2)
                await page.keyboard.press("End")
                await page.wait_for_timeout(800)
                await page.mouse.wheel(0, -6000)
                await page.wait_for_timeout(500)
                scroll = await page.evaluate("() => Math.max(window.__longest, window.__gap)")
                scrolled = f", scrolling {scroll:.0f} ms"
                longest = max(longest, scroll)
            except Exception as e:  # noqa: BLE001
                scrolled = ", scrolling crashed" if crashed else f", scrolling failed ({str(e).splitlines()[0][:60]})"
                longest = max(longest, 10_000)
        ok(wanted(done) and secs < LIMIT_S and longest < PAUSE_MS and not crashed,
           f"{tag}: {name} → {done.split(' / ')[0]}{'' if wanted(done) else ' (want ' + want + ')'} in {secs:.1f} s, longest pause {longest:.0f} ms{scrolled}")
        if crashed:
            crashed.clear()
            await page.close()
            page = await fresh()
            frame_el = page.locator("iframe[data-viewer=docx]")
            fr = page.frame_locator("iframe[data-viewer=docx]")
            continue
        await page.screenshot(path=str(OUT / f"{tag}-3-{name}.png"))
        await back_to_list(page, wide)

    if not ONLY:
        # What cannot be shown: plain words and the download.
        for name, want in (("bomb.docx", "unpacks to more than 200 MiB"), ("big.docx", "Files over 20 MiB"), ("broken.docx", "Cannot show this file")):
            await open_file(page, name)
            s = await state_text(page)
            dl = page.locator("a[download]")
            href = await dl.first.get_attribute("href") if await dl.count() else None
            ok(want in s and href and "/api/files/download" in href and name in href, f"{tag}: {name} → \"{s}\", download {bool(href)}")
            await page.screenshot(path=str(OUT / f"{tag}-3-{name}.png"))
            await back_to_list(page, wide)
    await browser.close()


async def main() -> int:
    async with async_playwright() as p:
        for how in ("projects", "files"):
            for w, h in ((1440, 900), (390, 844)):
                await run(w, h, how, p)
    bad = [w for good, w in results if not good]
    print(f"\n{len(results) - len(bad)} of {len(results)} passed")
    return 1 if bad else 0


raise SystemExit(asyncio.run(main()))
