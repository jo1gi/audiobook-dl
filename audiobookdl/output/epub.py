"""
Merging of "sliced" epubs into a single epub.

Some sources (e.g. Nextory) deliver an ebook as one small, standalone epub per
spine item (usually one chapter each). Every slice carries its own copy of the
shared assets (fonts, stylesheets) and a `content.opf` that only lists its own
chapter. `merge_epub_slices` combines such slices into one valid epub.
"""

import collections
import html
import io
import posixpath
import re
import uuid
import zipfile
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape, quoteattr

from audiobookdl import AudiobookMetadata

CONTAINER_NS = "{urn:oasis:names:tc:opendocument:xmlns:container}"
OPF_NS = "{http://www.idpf.org/2007/opf}"
NCX_MEDIA_TYPE = "application/x-dtbncx+xml"


class EpubMergeError(Exception):
    """Raised when slices cannot be merged into an epub"""


def _opf_path(slice_zip: zipfile.ZipFile) -> str:
    """Find the path of the package document (opf) inside a slice"""
    container = ET.fromstring(slice_zip.read("META-INF/container.xml"))
    rootfile = container.find(f".//{CONTAINER_NS}rootfile")
    if rootfile is None or not rootfile.get("full-path"):
        raise EpubMergeError("epub slice has no rootfile")
    return rootfile.get("full-path")  # type: ignore[return-value]


def _manifest(opf: ET.Element) -> Dict[str, Tuple[str, str]]:
    """Returns {item id: (href, media type)} for the manifest of an opf"""
    return {
        item.get("id", ""): (item.get("href", ""), item.get("media-type", ""))
        for item in opf.iter(f"{OPF_NS}item")
        if item.get("id") and item.get("href")
    }


def _spine_idrefs(opf: ET.Element) -> List[str]:
    return [
        ref.get("idref", "")
        for ref in opf.iter(f"{OPF_NS}itemref")
        if ref.get("idref")
    ]


def _css_blocks(css: str) -> List[str]:
    """Split a stylesheet into its top-level rules (handles nested @media blocks)"""
    blocks: List[str] = []
    depth = 0
    start = 0
    for position, char in enumerate(css):
        if char == "{":
            depth += 1
        elif char == "}":
            depth = max(depth - 1, 0)
            if depth == 0:
                blocks.append(css[start:position + 1].strip())
                start = position + 1
        elif char == ";" and depth == 0:
            # Top-level statement such as @import or @charset
            blocks.append(css[start:position + 1].strip())
            start = position + 1
    return [block for block in blocks if block]


def _merge_css(base: bytes, extra: bytes) -> bytes:
    """Append the rules of `extra` that are not already present in `base`"""
    base_text = base.decode("utf-8", errors="replace")
    seen = {" ".join(block.split()) for block in _css_blocks(base_text)}
    additions = []
    for block in _css_blocks(extra.decode("utf-8", errors="replace")):
        normalized = " ".join(block.split())
        if normalized not in seen:
            seen.add(normalized)
            additions.append(block)
    if not additions:
        return base
    return (base_text.rstrip() + "\n" + "\n".join(additions) + "\n").encode("utf-8")


# Body text smaller than this (percent of the base size) is scaled up
RESCALE_THRESHOLD = 95.0


def _dominant_text_size(css: str, pages: Sequence[str]) -> Optional[float]:
    """
    Find the font size (percent of the base size) most paragraph text is set in.

    Some publishers set all body text to a fraction of the base size (e.g.
    65.6%), which readers other than the source's own show far too small.
    Only paragraphs with simple class selectors are considered, and the size
    of each paragraph is weighted by the amount of text in it.
    """
    sizes: Dict[str, Tuple[int, float]] = {}
    paragraph_size = 100.0
    for order, block in enumerate(_css_blocks(css)):
        selectors, _, body = block.partition("{")
        size = re.search(r"(?<![\w-])font-size\s*:\s*([\d.]+)%", body)
        if size is None:
            continue
        for selector in selectors.split(","):
            selector = selector.strip()
            if selector == "p":
                paragraph_size = float(size.group(1))
            elif re.fullmatch(r"\.[\w-]+", selector):
                sizes[selector[1:]] = (order, float(size.group(1)))
    weights: Dict[float, int] = collections.Counter()
    for page in pages:
        for attributes, inner in re.findall(r"<p\b([^>]*)>(.*?)</p>", page, re.DOTALL):
            length = len(html.unescape(re.sub(r"<[^>]+>", "", inner)).strip())
            if not length:
                continue
            match = re.search(r'class="([^"]*)"', attributes)
            classes = match.group(1).split() if match else []
            # Among matching classes the one defined last in the css wins
            styled = [sizes[c] for c in classes if c in sizes]
            weights[max(styled)[1] if styled else paragraph_size] += length
    if not weights:
        return None
    return max(weights.items(), key=lambda item: item[1])[0]


def _nav_points(entries: Sequence[dict], counter: List[int], indent: int = 2) -> str:
    """Render API toc entries as nested ncx navPoints"""
    pad = "  " * indent
    result = ""
    for entry in entries:
        counter[0] += 1
        n = counter[0]
        result += (
            f'{pad}<navPoint id="navPoint-{n}" playOrder="{n}">\n'
            f'{pad}  <navLabel><text>{escape(str(entry.get("name", "")))}</text></navLabel>\n'
            f'{pad}  <content src={quoteattr(str(entry.get("src", "")))}/>\n'
        )
        result += _nav_points(entry.get("childrens") or [], counter, indent + 1)
        result += f"{pad}</navPoint>\n"
    return result


def _build_opf(
    metadata: AudiobookMetadata,
    identifier: str,
    manifest: Sequence[Tuple[str, str, str]],
    spine: Sequence[str],
) -> str:
    language = metadata.language
    lang_code = getattr(language, "alpha_2", None) or "en"
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="BookId">',
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">',
        f'    <dc:identifier id="BookId">{escape(identifier)}</dc:identifier>',
        f"    <dc:title>{escape(metadata.title)}</dc:title>",
        f"    <dc:language>{escape(lang_code)}</dc:language>",
    ]
    for author in metadata.authors:
        lines.append(f"    <dc:creator>{escape(author)}</dc:creator>")
    if metadata.publisher:
        lines.append(f"    <dc:publisher>{escape(metadata.publisher)}</dc:publisher>")
    if metadata.description:
        lines.append(f"    <dc:description>{escape(metadata.description)}</dc:description>")
    if metadata.isbn:
        lines.append(f"    <dc:identifier>{escape(metadata.isbn)}</dc:identifier>")
    lines += ["  </metadata>", "  <manifest>"]
    lines.append(f'    <item id="ncx" href="toc.ncx" media-type="{NCX_MEDIA_TYPE}"/>')
    for item_id, href, media_type in manifest:
        lines.append(
            f"    <item id={quoteattr(item_id)} href={quoteattr(href)} media-type={quoteattr(media_type)}/>"
        )
    lines += ["  </manifest>", '  <spine toc="ncx">']
    for idref in spine:
        lines.append(f"    <itemref idref={quoteattr(idref)}/>")
    lines += ["  </spine>", "</package>", ""]
    return "\n".join(lines)


def _build_ncx(metadata: AudiobookMetadata, identifier: str, toc: Sequence[dict],
               fallback: Sequence[Tuple[str, str]]) -> str:
    """
    Build toc.ncx. `toc` is the table of contents from the source; if it is
    empty, `fallback` ((title, href) pairs) is used instead.
    """
    if not toc:
        toc = [{"name": title, "src": href} for title, href in fallback]
    counter = [0]
    points = _nav_points(toc, counter)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        "  <head>\n"
        f'    <meta name="dtb:uid" content={quoteattr(identifier)}/>\n'
        "  </head>\n"
        f"  <docTitle><text>{escape(metadata.title)}</text></docTitle>\n"
        "  <navMap>\n"
        f"{points}"
        "  </navMap>\n"
        "</ncx>\n"
    )


def _rescale_font(files: Dict[str, bytes], items: Dict[str, Tuple[str, str]], opf_dir: str):
    """Add a root font size rule to the stylesheets if the body text is too small"""
    css_members = [
        posixpath.join(opf_dir, href) for href, media in items.values() if media == "text/css"
    ]
    pages = [
        files[member].decode("utf-8", errors="replace")
        for member in (posixpath.join(opf_dir, href) for href, media in items.values()
                       if media == "application/xhtml+xml")
    ]
    css = "\n".join(files[member].decode("utf-8", errors="replace") for member in css_members)
    dominant = _dominant_text_size(css, pages)
    if dominant is None or not 20 <= dominant < RESCALE_THRESHOLD:
        return
    rule = f"\nhtml {{ font-size: {round(10000 / dominant, 2)}% }}\n"
    for member in css_members:
        files[member] = files[member] + rule.encode("utf-8")


def merge_epub_slices(
    slices: Sequence[bytes],
    metadata: AudiobookMetadata,
    toc: Optional[Sequence[dict]] = None,
    rescale_font: bool = True,
) -> bytes:
    """
    Merge standalone single-chapter epubs into one epub

    :param slices: Decrypted epub slices in reading order
    :param metadata: Book metadata written into the new package document
    :param toc: Optional nested table of contents (`name`, `src`, `childrens`)
    :param rescale_font: Scale the root font size up when the publisher's css
        sets the main body text much smaller than the base size
    :returns: The merged epub file
    """
    if not slices:
        raise EpubMergeError("no epub slices to merge")
    opf_dir = ""
    # Manifest items of the merged book: id -> (href, media type)
    items: Dict[str, Tuple[str, str]] = {}
    # Files to copy: path in merged zip -> data
    files: Dict[str, bytes] = {}
    spine: List[str] = []
    titles: List[Tuple[str, str]] = []
    for index, data in enumerate(slices):
        try:
            slice_zip = zipfile.ZipFile(io.BytesIO(data))
            opf_path = _opf_path(slice_zip)
            opf = ET.fromstring(slice_zip.read(opf_path))
        except (zipfile.BadZipFile, KeyError, ET.ParseError) as e:
            raise EpubMergeError(f"epub slice {index} is invalid: {e}")
        if index == 0:
            opf_dir = posixpath.dirname(opf_path)
        elif posixpath.dirname(opf_path) != opf_dir:
            raise EpubMergeError("epub slices have different package locations")
        manifest = _manifest(opf)
        for item_id, (href, media_type) in manifest.items():
            if media_type == NCX_MEDIA_TYPE:
                continue
            member = posixpath.join(opf_dir, href)
            try:
                content = slice_zip.read(member)
            except KeyError:
                raise EpubMergeError(f"epub slice {index} is missing {member}")
            if member not in files:
                files[member] = content
            elif media_type == "text/css" and files[member] != content:
                # Slices may each carry only the style rules their own chapter
                # uses, so stylesheets with the same path must be combined
                files[member] = _merge_css(files[member], content)
            existing = items.get(item_id)
            if existing is not None and existing[0] != href:
                raise EpubMergeError(f"conflicting manifest id {item_id}")
            items[item_id] = (href, media_type)
        for idref in _spine_idrefs(opf):
            if idref in manifest and idref not in spine:
                spine.append(idref)
                titles.append((idref, manifest[idref][0]))
    if rescale_font:
        _rescale_font(files, items, opf_dir)
    identifier = f"urn:uuid:{uuid.uuid4()}"
    manifest_list = [(i, h, m) for i, (h, m) in items.items()]
    opf_name = posixpath.join(opf_dir, "content.opf")
    ncx_name = posixpath.join(opf_dir, "toc.ncx")
    fallback = [(f"Part {n + 1}", items[idref][0]) for n, (idref, _) in enumerate(titles)]
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as out:
        # The mimetype file must be first and stored uncompressed
        out.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", zipfile.ZIP_STORED)
        out.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>\n'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
            f'  <rootfiles><rootfile full-path={quoteattr(opf_name)} '
            'media-type="application/oebps-package+xml"/></rootfiles>\n'
            "</container>\n",
        )
        out.writestr(opf_name, _build_opf(metadata, identifier, manifest_list, spine))
        out.writestr(ncx_name, _build_ncx(metadata, identifier, toc or [], fallback))
        for name, content in files.items():
            out.writestr(name, content)
    return output.getvalue()
