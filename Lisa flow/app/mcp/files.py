"""A file from a chat, turned into what a Claude session can take in: text, or images.

    image                  the picture itself (made smaller when it is over the size models take)
    PDF                    its text, page by page; a scan with no text gives its pages as images
    Word (.docx)           its paragraphs and tables, as text
    Excel (.xlsx)          each sheet's rows, tab-separated
    PowerPoint (.pptx)     each slide's text
    text, CSV, JSON, HTML  as it is

Everything here is pure and works on bytes: no network, no database. What comes out is capped, so
one file never floods the session's context: TEXT_CHARS of text, MAX_IMAGES pictures. A longer
PDF is read in page ranges (`pages`); any other long text in parts of TEXT_CHARS (`part`)."""
from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from typing import Optional
from xml.etree import ElementTree

TEXT_CHARS = 40_000          # text handed back at most (a long PDF is read in page ranges)
IMAGE_MAX_BYTES = 3_750_000  # a picture larger than this is re-encoded smaller
IMAGE_MAX_SIDE = 1600        # ... to at most this many pixels on its longest side
MAX_IMAGES = 3               # pictures handed back at most (scanned PDF pages)
SHEETS_MAX = 5
ROWS_PER_SHEET = 300

_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
_TEXT_TYPES = {"text/plain", "text/csv", "text/markdown", "application/json", "text/html",
               "text/xml", "application/xml", "text/vcard", "text/x-vcard"}
_EXT = {".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ".txt": "text/plain", ".csv": "text/csv", ".md": "text/markdown", ".json": "application/json",
        ".html": "text/html", ".htm": "text/html", ".xml": "text/xml", ".vcf": "text/vcard",
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif",
        ".webp": "image/webp"}
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"


class Unreadable(Exception):
    """A file this module cannot turn into text or images; the message says what it is."""


@dataclass
class FileView:
    text: str = ""                                   # what the file says, already capped
    images: list = field(default_factory=list)       # [(bytes, mimetype)]
    pages: Optional[int] = None                      # a PDF's page count
    notes: list = field(default_factory=list)        # how it was read: range, cuts, conversions


def kind_of(mimetype: str, name: str) -> str:
    """The mimetype to read a file as: the declared one, unless it is generic and the name says
    better (WhatsApp sends many documents as application/octet-stream)."""
    mt = (mimetype or "").split(";")[0].strip().lower()
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in (name or "") else ""
    if mt in ("", "application/octet-stream", "application/zip", "binary/octet-stream") and ext in _EXT:
        return _EXT[ext]
    return mt


def parse_pages(spec: Optional[str], n: int) -> tuple[int, int]:
    """'3-7', '4' or None (all) as a 1-based inclusive range within 1..n."""
    if not spec or not str(spec).strip():
        return 1, n
    m = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+)\s*)?", str(spec))
    if not m:
        raise Unreadable(f'pages: "{spec}" is not a page range. Use "3" or "3-7".')
    a = int(m.group(1))
    b = int(m.group(2) or a)
    if a < 1 or b < a:
        raise Unreadable(f'pages: "{spec}" is not a page range. Use "3" or "3-7".')
    if a > n:
        raise Unreadable(f"pages: the PDF has {n} page{'s' if n != 1 else ''}.")
    return a, min(b, n)


def read_file(raw: bytes, mimetype: str, name: str, *, pages: Optional[str] = None,
              part: Optional[int] = None) -> FileView:
    mt = kind_of(mimetype, name)
    if mt in _IMAGE_TYPES or mt.startswith("image/"):
        return FileView(images=[fit_image(raw, mt)])
    if mt == "application/pdf":
        return _pdf(raw, pages)
    if mt.endswith("wordprocessingml.document"):
        return _capped(_docx(raw), part)
    if mt.endswith("spreadsheetml.sheet"):
        return _capped(_xlsx(raw), part)
    if mt.endswith("presentationml.presentation"):
        return _capped(_pptx(raw), part)
    if mt in _TEXT_TYPES or mt.startswith("text/"):
        return _capped(raw.decode("utf-8", errors="replace"), part)
    raise Unreadable(f"{name} is {mt or 'of an unknown type'}, which cannot be read here.")


def _capped(text: str, part: Optional[int] = None) -> FileView:
    """The text, or its `part`-th slice of TEXT_CHARS when it is longer than that."""
    text = (text or "").strip()
    if not text:
        return FileView(notes=["it holds no text"])
    n = -(-len(text) // TEXT_CHARS)
    p = int(part or 1)
    if p < 1 or p > n:
        raise Unreadable(f"part: the text has {n} part{'s' if n != 1 else ''} of "
                         f"{TEXT_CHARS:,} characters")
    if n == 1:
        return FileView(text=text)
    notes = [f"part {p} of {n} ({len(text):,} characters in all)"]
    if p < n:
        notes.append(f"read on with part={p + 1}")
    return FileView(text=text[(p - 1) * TEXT_CHARS:p * TEXT_CHARS], notes=notes)


# --- images -----------------------------------------------------------------------------------

def fit_image(raw: bytes, mimetype: str) -> tuple[bytes, str]:
    """The picture as a model takes it: as it is when small enough and of a common type, else
    re-encoded as JPEG at most IMAGE_MAX_SIDE pixels on its longest side."""
    if mimetype in _IMAGE_TYPES and len(raw) <= IMAGE_MAX_BYTES:
        return raw, mimetype
    try:
        from PIL import Image
    except ImportError as exc:
        raise Unreadable(f"the picture is {mimetype} or too large, and no image library is "
                         f"installed to convert it") from exc
    try:
        img = Image.open(io.BytesIO(raw))
        img.load()
    except Exception as exc:
        raise Unreadable(f"the picture ({mimetype}) could not be opened") from exc
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    img.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE))
    out = io.BytesIO()
    img.save(out, format="JPEG", quality=82)
    return out.getvalue(), "image/jpeg"


# --- PDF --------------------------------------------------------------------------------------

def _pdf(raw: bytes, pages: Optional[str]) -> FileView:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise Unreadable("no PDF library is installed here") from exc
    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted and not reader.decrypt(""):
            raise Unreadable("the PDF is password-protected")
        n = len(reader.pages)
    except Unreadable:
        raise
    except Exception as exc:
        raise Unreadable(f"the PDF could not be opened ({type(exc).__name__})") from exc
    if n == 0:
        raise Unreadable("the PDF has no pages")
    a, b = parse_pages(pages, n)
    parts, used, last, with_text = [], 0, a - 1, 0
    for i in range(a, b + 1):
        try:
            t = (reader.pages[i - 1].extract_text() or "").strip()
        except Exception:
            t = ""
        block = f"--- page {i} ---\n{t}" if t else f"--- page {i} --- (no text)"
        if used + len(block) > TEXT_CHARS and parts:
            break
        parts.append(block)
        used += len(block)
        with_text += 1 if t else 0
        last = i
    notes = [f"pages {a}-{last} of {n}" if (a, last) != (1, n) else f"all {n} page{'s' if n != 1 else ''}"]
    if last < b:
        notes.append(f"stopped at page {last} to keep this short; read on with pages=\"{last + 1}-{b}\"")
    if with_text * 2 >= (last - a + 1):  # most pages have text: a document, not a scan
        return FileView(text="\n\n".join(parts)[:TEXT_CHARS + 200], pages=n, notes=notes)
    # Almost no text: a scan. Its pages are pictures; hand back the first few.
    images = []
    for i in range(a, b + 1):
        if len(images) >= MAX_IMAGES:
            break
        try:
            page_images = list(reader.pages[i - 1].images)
        except Exception:
            page_images = []
        if not page_images:
            continue
        biggest = max(page_images, key=lambda im: len(im.data))
        try:
            images.append(fit_image(biggest.data, _image_type(biggest.name)))
        except Unreadable:
            continue
    if images:
        shown = f"pages {a}-{a + len(images) - 1}" if len(images) > 1 else f"page {a}"
        more = f"; read on with pages=\"{a + len(images)}-{b}\"" if a + len(images) <= b else ""
        return FileView(pages=n, images=images,
                        notes=[f"a scan with no text: {shown} of {n} shown as pictures{more}"])
    return FileView(text="\n\n".join(parts), pages=n,
                    notes=notes + ["it has almost no text, and no page pictures could be read"])


def _image_type(name: str) -> str:
    ext = ("." + name.rsplit(".", 1)[-1].lower()) if "." in (name or "") else ""
    return _EXT.get(ext, "image/png")


# --- Office files (zip + XML) -----------------------------------------------------------------

def _zip(raw: bytes) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise Unreadable("the file is damaged (not a valid Office document)") from exc


def _docx(raw: bytes) -> str:
    z = _zip(raw)
    try:
        root = ElementTree.fromstring(z.read("word/document.xml"))
    except (KeyError, ElementTree.ParseError) as exc:
        raise Unreadable("the Word document has no readable body") from exc
    lines = []
    for p in root.iter(f"{_W}p"):
        text = "".join((t.text or "") for t in p.iter(f"{_W}t"))
        if text.strip():
            lines.append(text)
    return "\n".join(lines)


def _pptx(raw: bytes) -> str:
    z = _zip(raw)
    slides = sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                    key=lambda n: int(re.search(r"(\d+)", n.rsplit("/", 1)[-1]).group(1)))
    out = []
    for i, n in enumerate(slides, 1):
        try:
            root = ElementTree.fromstring(z.read(n))
        except ElementTree.ParseError:
            continue
        paras = []
        for p in root.iter(f"{_A}p"):
            t = "".join((r.text or "") for r in p.iter(f"{_A}t")).strip()
            if t:
                paras.append(t)
        out.append(f"--- slide {i} ---\n" + "\n".join(paras))
    return "\n\n".join(out)


def _xlsx(raw: bytes) -> str:
    try:
        import openpyxl
    except ImportError as exc:
        raise Unreadable("no spreadsheet library is installed here") from exc
    try:
        wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as exc:
        raise Unreadable(f"the spreadsheet could not be opened ({type(exc).__name__})") from exc
    out = []
    for ws in wb.worksheets[:SHEETS_MAX]:
        rows = []
        for row in ws.iter_rows(values_only=True):
            if len(rows) >= ROWS_PER_SHEET:
                rows.append(f"(… more rows; only the first {ROWS_PER_SHEET} are shown)")
                break
            cells = ["" if v is None else str(v) for v in row]
            while cells and not cells[-1]:
                cells.pop()
            if cells:
                rows.append("\t".join(cells))
        out.append(f"--- sheet \"{ws.title}\" ---\n" + ("\n".join(rows) if rows else "(empty)"))
    if len(wb.worksheets) > SHEETS_MAX:
        out.append(f"(… {len(wb.worksheets) - SHEETS_MAX} more sheets not shown)")
    wb.close()
    return "\n\n".join(out)
