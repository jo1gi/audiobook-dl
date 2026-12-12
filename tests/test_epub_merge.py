import io
import zipfile
import xml.etree.ElementTree as ET

import pytest

from audiobookdl import AudiobookMetadata
from audiobookdl.output.epub import EpubMergeError, merge_epub_slices

CONTAINER = (
    '<?xml version="1.0"?><container version="1.0" '
    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
    '<rootfile full-path="OEBPS/content.opf" '
    'media-type="application/oebps-package+xml"/></rootfiles></container>'
)


def make_slice(chapter: str, extra_files=None) -> bytes:
    opf = (
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0">'
        "<manifest>"
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
        f'<item id="{chapter}" href="{chapter}.xhtml" media-type="application/xhtml+xml"/>'
        '<item id="style.css" href="css/style.css" media-type="text/css"/>'
        "</manifest>"
        f'<spine toc="ncx"><itemref idref="{chapter}"/></spine></package>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", CONTAINER)
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/toc.ncx", "<ncx/>")
        z.writestr(f"OEBPS/{chapter}.xhtml", f"<html>{chapter}</html>")
        z.writestr("OEBPS/css/style.css", "body {}")
    return buf.getvalue()


def test_merge_combines_chapters_in_order():
    metadata = AudiobookMetadata(title="Book & Co", authors=["A. Author"])
    toc = [{"name": "One", "src": "c1.xhtml#a", "childrens": []},
           {"name": "Two", "src": "c2.xhtml", "childrens": []}]
    merged = merge_epub_slices([make_slice("c1"), make_slice("c2")], metadata, toc)
    z = zipfile.ZipFile(io.BytesIO(merged))
    assert z.namelist()[0] == "mimetype"
    assert z.getinfo("mimetype").compress_type == zipfile.ZIP_STORED
    assert z.read("OEBPS/c1.xhtml") == b"<html>c1</html>"
    assert z.read("OEBPS/c2.xhtml") == b"<html>c2</html>"
    # Shared assets appear once
    assert z.namelist().count("OEBPS/css/style.css") == 1
    ns = {"o": "http://www.idpf.org/2007/opf"}
    opf = ET.fromstring(z.read("OEBPS/content.opf"))
    assert [r.get("idref") for r in opf.findall(".//o:itemref", ns)] == ["c1", "c2"]
    assert opf.find(".//{http://purl.org/dc/elements/1.1/}title").text == "Book & Co"
    ncx = z.read("OEBPS/toc.ncx").decode()
    assert "One" in ncx and "c2.xhtml" in ncx


def test_merge_without_toc_uses_fallback():
    merged = merge_epub_slices([make_slice("c1")], AudiobookMetadata(title="T"))
    assert b"Part 1" in zipfile.ZipFile(io.BytesIO(merged)).read("OEBPS/toc.ncx")


def test_merge_rejects_invalid_slice():
    with pytest.raises(EpubMergeError):
        merge_epub_slices([b"not a zip"], AudiobookMetadata(title="T"))
    with pytest.raises(EpubMergeError):
        merge_epub_slices([], AudiobookMetadata(title="T"))


def test_merge_combines_differing_stylesheets():
    def slice_with_css(chapter: str, css: str) -> bytes:
        data = io.BytesIO(make_slice(chapter))
        out = io.BytesIO()
        with zipfile.ZipFile(data) as src, zipfile.ZipFile(out, "w") as dst:
            for item in src.infolist():
                content = css.encode() if item.filename.endswith(".css") else src.read(item)
                dst.writestr(item.filename, content)
        return out.getvalue()

    merged = merge_epub_slices(
        [
            slice_with_css("c1", "p { margin: 0 }\n.s1 { color: #fff }"),
            slice_with_css("c2", "p { margin: 0 }\n.s2 { font-size: 80% }\n@media print { .s3 { color: red } }"),
            slice_with_css("c3", ".s2 {  font-size: 80% }"),
        ],
        AudiobookMetadata(title="T"),
    )
    css = zipfile.ZipFile(io.BytesIO(merged)).read("OEBPS/css/style.css").decode()
    assert css.count("p { margin: 0 }") == 1
    assert ".s1 { color: #fff }" in css
    assert css.count(".s2") == 1
    assert "@media print { .s3 { color: red } }" in css


def _slice_with_text(chapter: str, css: str, paragraph_class: str) -> bytes:
    data = io.BytesIO(make_slice(chapter))
    out = io.BytesIO()
    with zipfile.ZipFile(data) as src, zipfile.ZipFile(out, "w") as dst:
        for item in src.infolist():
            content = src.read(item)
            if item.filename.endswith(".css"):
                content = css.encode()
            elif item.filename.endswith(".xhtml"):
                content = (
                    f'<html><body><h1 class="s1">Title</h1>'
                    f'<p class="{paragraph_class}">{"Lorem ipsum " * 50}</p>'
                    f'<p class="s5">short</p></body></html>'
                ).encode()
            dst.writestr(item.filename, content)
    return out.getvalue()


STYLES = ".s1 { font-size: 87.5% }\n.s2 { font-size: 65% }\n.s5 { font-size: 150% }\n.s6 { font-style: italic }"


def merge_css(slices, **kwargs) -> str:
    merged = merge_epub_slices(slices, AudiobookMetadata(title="T"), **kwargs)
    return zipfile.ZipFile(io.BytesIO(merged)).read("OEBPS/css/style.css").decode()


def test_small_body_text_is_scaled_up():
    css = merge_css([_slice_with_text("c1", STYLES, "s2 s6")])
    assert "html { font-size: 153.85% }" in css


def test_normal_body_text_is_left_alone():
    css = merge_css([_slice_with_text("c1", STYLES, "s6")])
    assert "html {" not in css


def test_rescale_can_be_disabled():
    css = merge_css([_slice_with_text("c1", STYLES, "s2")], rescale_font=False)
    assert "html {" not in css
