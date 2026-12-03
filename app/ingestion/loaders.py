"""Document loaders. Return plain text per page/section; never execute or render content."""
from __future__ import annotations

import io
import json
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

from app.core.errors import ValidationFailed


@dataclass
class PageText:
    text: str
    page: int | None = None


@dataclass
class ParsedDocument:
    pages: list[PageText]
    title: str | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return "\n\n".join(p.text for p in self.pages)


class _TextExtractor(HTMLParser):
    _SKIP = {"script", "style", "noscript", "head"}

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0
        self.title: str | None = None
        self._in_title = False

    def handle_starttag(self, tag, attrs):  # noqa: ANN001
        if tag in self._SKIP:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag in {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.parts.append("\n")
        if tag in {"h1", "h2", "h3"}:
            self.parts.append("## ")

    def handle_endtag(self, tag):  # noqa: ANN001
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False

    def handle_data(self, data):  # noqa: ANN001
        if self._in_title:
            self.title = (self.title or "") + data.strip()
        elif not self._skip:
            self.parts.append(data)


def decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return data.decode("utf-8", errors="replace")


def _load_pdf(data: bytes) -> ParsedDocument:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            raise ValidationFailed("Encrypted PDFs are not supported.")
        pages = [PageText((p.extract_text() or "").strip(), i + 1) for i, p in enumerate(reader.pages)]
    except PdfReadError as e:
        raise ValidationFailed(f"Could not read PDF: {e}") from e
    warnings = []
    if pages and not any(p.text for p in pages):
        warnings.append("PDF contains no extractable text (scanned image?). OCR is not enabled.")
    meta_title = (reader.metadata.title if reader.metadata else None) or None
    return ParsedDocument([p for p in pages if p.text], meta_title, warnings)


def _load_docx(data: bytes) -> ParsedDocument:
    import docx

    try:
        d = docx.Document(io.BytesIO(data))
    except Exception as e:  # noqa: BLE001 - python-docx raises many types on corrupt zips
        raise ValidationFailed(f"Could not read DOCX: {type(e).__name__}") from e
    lines: list[str] = []
    for p in d.paragraphs:
        t = p.text.strip()
        if not t:
            continue
        style = (p.style.name or "") if p.style is not None else ""
        m = re.match(r"Heading (\d)", style)
        lines.append(("#" * int(m.group(1)) + " " + t) if m else t)
    for table in d.tables:
        for row in table.rows:
            lines.append(" | ".join(c.text.strip() for c in row.cells))
    title = d.core_properties.title or None
    return ParsedDocument([PageText("\n".join(lines))], title)


def _load_html(data: bytes) -> ParsedDocument:
    ex = _TextExtractor()
    ex.feed(decode_text(data))
    text = re.sub(r"\n{3,}", "\n\n", "".join(ex.parts)).strip()
    return ParsedDocument([PageText(text)], ex.title)


def _load_json(data: bytes) -> ParsedDocument:
    raw = decode_text(data)
    try:
        return ParsedDocument([PageText(json.dumps(json.loads(raw), indent=2, ensure_ascii=False))])
    except json.JSONDecodeError:
        return ParsedDocument([PageText(raw)], warnings=["Invalid JSON; indexed as plain text."])


def load_document(extension: str, data: bytes) -> ParsedDocument:
    ext = extension.lower()
    if ext == ".pdf":
        doc = _load_pdf(data)
    elif ext == ".docx":
        doc = _load_docx(data)
    elif ext in {".html", ".htm"}:
        doc = _load_html(data)
    elif ext == ".json":
        doc = _load_json(data)
    else:  # .txt .md .log .rst .yaml .yml
        doc = ParsedDocument([PageText(decode_text(data))])
    doc.pages = [PageText(_clean(p.text), p.page) for p in doc.pages if p.text.strip()]
    if not doc.pages:
        raise ValidationFailed("No extractable text found in the document.")
    return doc


_NUL = re.compile(r"[\x00\x0b\x0c]")


def _clean(text: str) -> str:
    text = _NUL.sub(" ", text).replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"[ \t]+\n", "\n", text).strip()
