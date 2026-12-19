"""Small deterministic OOXML originals with explicit native gold identities."""

import io
import zipfile
from xml.sax.saxutils import escape

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"


def archive(parts, *, compression=zipfile.ZIP_DEFLATED, descriptor=False):
    class StreamingBytes(io.BytesIO):
        def seek(self, *args):
            raise io.UnsupportedOperation("fixture stream is not seekable")

    stream = StreamingBytes() if descriptor else io.BytesIO()
    with zipfile.ZipFile(stream, "w", compression=compression) as output:
        for name, text in parts.items() if isinstance(parts, dict) else parts:
            entry = zipfile.ZipInfo(name, (2026, 12, 18, 0, 0, 0))
            entry.compress_type = compression
            output.writestr(entry, text.encode() if isinstance(text, str) else text)
    return stream.getvalue()


def rels(*entries):
    return (
        f'<Relationships xmlns="{PKG}">'
        + "".join(
            f'<Relationship Id="{identity}" Type="{R}/{kind}" Target="{target}"/>'
            for identity, kind, target in entries
        )
        + "</Relationships>"
    )


def types(entries):
    return (
        f'<Types xmlns="{CT}"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
        + "".join(
            f'<Override PartName="/{part}" ContentType="application/vnd.openxmlformats-officedocument.{kind}"/>'
            for part, kind in entries
        )
        + "</Types>"
    )


def wp(text="", properties=""):
    return f'<w:p>{properties}<w:r><w:t xml:space="preserve">{escape(text)}</w:t></w:r></w:p>'


def docx_parts():
    def cell(text, props=""):
        return f"<w:tc><w:tcPr>{props}</w:tcPr>{wp(text)}</w:tc>"

    table = "<w:tbl><w:tblGrid><w:gridCol/><w:gridCol/><w:gridCol/></w:tblGrid>"
    table += (
        "<w:tr><w:trPr><w:tblHeader/></w:trPr>"
        + cell("Header", '<w:gridSpan w:val="2"/>')
        + cell("B")
        + "</w:tr>"
    )
    table += (
        "<w:tr>"
        + cell("Vertical", '<w:vMerge w:val="restart"/>')
        + cell("same")
        + cell("E")
        + "</w:tr>"
    )
    table += "<w:tr>" + cell("", "<w:vMerge/>") + cell("same") + cell("F") + "</w:tr></w:tbl>"
    body = (
        wp("Tiếng Việt 👩‍💻", '<w:pPr><w:pStyle w:val="HeadingOne"/></w:pPr>')
        + wp()
        + wp("same")
        + table
        + wp("same")
        + wp(
            "List item", '<w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
        )
    )
    return {
        "[Content_Types].xml": types(
            [
                ("word/document.xml", "wordprocessingml.document.main+xml"),
                ("word/styles.xml", "wordprocessingml.styles+xml"),
                ("word/numbering.xml", "wordprocessingml.numbering+xml"),
            ]
        ),
        "_rels/.rels": rels(("rId1", "officeDocument", "word/document.xml")),
        "word/document.xml": f'<w:document xmlns:w="{W}" xmlns:r="{R}"><w:body>{body}<w:sectPr/></w:body></w:document>',
        "word/_rels/document.xml.rels": rels(
            ("rIdStyles", "styles", "styles.xml"), ("rIdNumber", "numbering", "numbering.xml")
        ),
        "word/styles.xml": f'<w:styles xmlns:w="{W}"><w:style w:type="paragraph" w:styleId="HeadingOne"><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style></w:styles>',
        "word/numbering.xml": f'<w:numbering xmlns:w="{W}"><w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/></w:lvl></w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num></w:numbering>',
    }


def shape(identity, text):
    return f'<p:sp><p:nvSpPr><p:cNvPr id="{identity}" name="shape"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr/><p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>{escape(text)}</a:t></a:r></a:p></p:txBody></p:sp>'


def pptx_parts():
    def slide(shapes, hidden=False, kind="sld"):
        return (
            f'<p:{kind} xmlns:p="{P}" xmlns:a="{A}" xmlns:r="{R}"'
            + (' show="0"' if hidden else "")
            + f'><p:cSld><p:spTree><p:nvGrpSpPr><p:cNvPr id="1" name=""/></p:nvGrpSpPr><p:grpSpPr/>{shapes}</p:spTree></p:cSld></p:{kind}>'
        )

    def cell(text, flags=""):
        return f"<a:tc{flags}><a:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>{text}</a:t></a:r></a:p></a:txBody><a:tcPr/></a:tc>"

    table = (
        '<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="7" name="table"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr><p:xfrm/><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/table"><a:tbl><a:tblPr firstRow="1"/><a:tblGrid><a:gridCol w="1"/><a:gridCol w="1"/></a:tblGrid><a:tr h="1">'
        + cell("Merged", ' gridSpan="2"')
        + cell("", ' hMerge="1"')
        + '</a:tr><a:tr h="1">'
        + cell("L")
        + cell("R")
        + "</a:tr></a:tbl></a:graphicData></a:graphic></p:graphicFrame>"
    )
    group = (
        '<p:grpSp><p:nvGrpSpPr><p:cNvPr id="8" name="group"/></p:nvGrpSpPr><p:grpSpPr/>'
        + shape(9, "Nested 👩‍💻")
        + "</p:grpSp>"
    )
    return {
        "[Content_Types].xml": types(
            [
                ("ppt/presentation.xml", "presentationml.presentation.main+xml"),
                ("ppt/slides/slide9.xml", "presentationml.slide+xml"),
                ("ppt/slides/slide1.xml", "presentationml.slide+xml"),
                ("ppt/notesSlides/notesSlide42.xml", "presentationml.notesSlide+xml"),
            ]
        ),
        "_rels/.rels": rels(("rId1", "officeDocument", "ppt/presentation.xml")),
        "ppt/presentation.xml": f'<p:presentation xmlns:p="{P}" xmlns:r="{R}"><p:sldIdLst><p:sldId id="513" r:id="r9"/><p:sldId id="257" r:id="r1"/></p:sldIdLst></p:presentation>',
        "ppt/_rels/presentation.xml.rels": rels(
            ("r9", "slide", "slides/slide9.xml"), ("r1", "slide", "slides/slide1.xml")
        ),
        "ppt/slides/slide9.xml": slide(shape(2, "Tiếng Việt") + group + table),
        "ppt/slides/slide1.xml": slide(shape(3, "Hidden same"), True),
        "ppt/slides/_rels/slide1.xml.rels": rels(
            ("notes42", "notesSlide", "../notesSlides/notesSlide42.xml")
        ),
        "ppt/notesSlides/notesSlide42.xml": slide(shape(5, "Speaker notes same"), kind="notes"),
    }


DOCX_TEXT = "Tiếng Việt 👩‍💻\n\nsame\nHeader\nB\nVertical\nsame\nE\nsame\nF\nsame\nList item"
PPTX_TEXT = "Tiếng Việt\nNested 👩‍💻\nMerged\nL\nR\nHidden same\nSpeaker notes same"


def gold(format):
    parts = docx_parts() if format == "docx" else pptx_parts()
    # Deliberately disagree with presentation order as well as numeric filenames.
    # A ZIP-order traversal must fail the PPTX source/order oracle.
    return archive(dict(reversed(tuple(parts.items()))) if format == "pptx" else parts)
