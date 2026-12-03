"""Section-aware chunking that preserves page numbers, headings and character offsets."""
from __future__ import annotations

import re
from dataclasses import dataclass

from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.ingestion.loaders import ParsedDocument

_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$|^(?:\*\*)(.+?)(?:\*\*)\s*:?\s*$", re.M)


@dataclass
class TextChunk:
    ordinal: int
    text: str
    page: int | None
    section: str | None
    char_start: int
    char_end: int


def _sections(text: str) -> list[tuple[str | None, int, str]]:
    """Split into (heading, offset, body) pieces on markdown-style headings."""
    matches = [m for m in _HEADING.finditer(text) if (m.group(2) or m.group(3))]
    if not matches:
        return [(None, 0, text)]
    out: list[tuple[str | None, int, str]] = []
    if matches[0].start() > 0 and text[: matches[0].start()].strip():
        out.append((None, 0, text[: matches[0].start()]))
    for i, m in enumerate(matches):
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        out.append(((m.group(2) or m.group(3)).strip(), m.start(), text[m.start():end]))
    return _merge_tiny(out)


def _merge_tiny(sections: list[tuple[str | None, int, str]], min_chars: int = 80) -> list[tuple[str | None, int, str]]:
    """A heading with (almost) no body (e.g. a document title) is merged into the section that follows."""
    merged: list[tuple[str | None, int, str]] = []
    carry: tuple[str | None, int, str] | None = None
    for head, off, body in sections:
        if carry is not None:
            body = carry[2] + body  # sections are contiguous in the source, so offsets stay exact
            head, off = (head if head is not None else carry[0]), carry[1]
            carry = None
        if len(body.strip()) < min_chars:
            carry = (head, off, body)
            continue
        merged.append((head, off, body))
    if carry is not None:
        merged.append(carry)
    return merged


def chunk_document(doc: ParsedDocument, *, chunk_size: int, overlap: int) -> list[TextChunk]:
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size, chunk_overlap=overlap, add_start_index=True,
        separators=["\n\n", "\n", ". ", "; ", ", ", " ", ""],
    )
    chunks: list[TextChunk] = []
    base_offset = 0
    for page in doc.pages:
        for heading, off, body in _sections(page.text):
            if not body.strip():
                continue
            for piece in splitter.create_documents([body]):
                text = piece.page_content.strip()
                if len(text) < 20 and chunks:  # drop crumbs
                    continue
                start = base_offset + off + int(piece.metadata.get("start_index", 0))
                chunks.append(TextChunk(len(chunks), text, page.page, heading, start, start + len(text)))
        base_offset += len(page.text) + 2
    return chunks


def contextual_text(doc_name: str, section: str | None, text: str) -> str:
    """Header prepended to a chunk for embedding/BM25 only (stored text stays clean): "doc title > section"."""
    title = re.sub(r"[_\-.]+", " ", re.sub(r"\.[A-Za-z0-9]{1,5}$", "", doc_name)).strip()
    head = f"{title} > {section}" if section else title
    return head + "\n" + text
