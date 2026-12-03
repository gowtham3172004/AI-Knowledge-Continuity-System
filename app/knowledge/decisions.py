"""Deterministic extraction of structured decision records (ADR / RFC / meeting-note style).

Only text that is actually present in the source is returned. Fields that cannot be found are
reported in ``missing_fields`` — they are never invented. ``parse_date`` is shared with other modules.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

_ISO = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_DMY = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})\b")
_MDY = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b")
_MY = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{4})\b")
_SLASH = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b")


def _mk(y: int, m: int, d: int = 1) -> datetime | None:
    try:
        return datetime(y, m, d, tzinfo=timezone.utc)
    except ValueError:
        return None


def parse_date(text: str) -> datetime | None:
    """First recognisable date in ``text`` (ISO, '14 Aug 2023', 'Aug 14, 2023', 'February 2026')."""
    if not text:
        return None
    if m := _ISO.search(text):
        return _mk(int(m[1]), int(m[2]), int(m[3]))
    if m := _DMY.search(text):
        mon = _MONTHS.get(m[2][:3].lower())
        if mon:
            return _mk(int(m[3]), mon, int(m[1]))
    if m := _MDY.search(text):
        mon = _MONTHS.get(m[1][:3].lower())
        if mon:
            return _mk(int(m[3]), mon, int(m[2]))
    if m := _SLASH.search(text):  # day-first is ambiguous; only accept when unambiguous
        a, b, y = int(m[1]), int(m[2]), int(m[3])
        if a > 12:
            return _mk(y, b, a)
        if b > 12:
            return _mk(y, a, b)
    if m := _MY.search(text):
        mon = _MONTHS.get(m[1][:3].lower())
        if mon:
            return _mk(int(m[2]), mon)
    return None


FIELD_ALIASES: dict[str, list[str]] = {
    "context": ["context", "background", "situation", "topics discussed", "key points", "discussion"],
    "problem": ["problem", "problem statement", "issue", "challenge"],
    "alternatives": ["alternatives", "alternatives considered", "options", "options considered",
                     "considered options", "options evaluated"],
    "selected_solution": ["decision", "decision outcome", "chosen option", "selected solution",
                          "solution", "resolution"],
    "reasons": ["rationale", "reasons", "reasoning", "justification", "why"],
    "tradeoffs": ["trade-offs", "tradeoffs", "trade offs", "pros and cons", "drawbacks"],
    "consequences": ["consequences", "outcome", "results", "impact", "implications"],
    "author": ["author", "authors", "decided by", "deciders", "owner", "team", "responsible",
               "participants", "attendees"],
    "date": ["date", "decided on", "decision date"],
    "status": ["status"],
    "related": ["related documents", "related", "references", "see also", "supersedes"],
}
_ALIAS_TO_FIELD = {a: f for f, al in FIELD_ALIASES.items() for a in al}
REQUIRED_FIELDS = ["context", "alternatives", "selected_solution", "reasons", "tradeoffs",
                   "consequences", "author", "date"]

_BLOCK_START = re.compile(
    r"^(#{1,3})\s*(?:(?:decision|adr|rfc)[-\s]*(?:\d+)?\s*[:\-–—]\s*(?P<t1>\S.*)|(?P<ref>(?:adr|rfc)[-\s]?\d+)\b[:\-–—\s]*(?P<t2>.*))$",
    re.I | re.M)
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$", re.M)
_LABEL_LINE = re.compile(r"^\s*(?:\*\*)?([A-Za-z][A-Za-z \-/]{1,30}?)(?:\*\*)?\s*:\s*(?:\*\*)?\s*(.*)$")
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.*\S)\s*$")


@dataclass
class ParsedDecision:
    title: str
    ref: str = ""
    author: str | None = None
    date: datetime | None = None
    status: str | None = None
    context: str = ""
    problem: str = ""
    alternatives: list[str] = field(default_factory=list)
    selected_solution: str = ""
    reasons: str = ""
    tradeoffs: list[str] = field(default_factory=list)
    consequences: str = ""
    related_documents: list[str] = field(default_factory=list)
    missing_fields: list[str] = field(default_factory=list)


def _bullets(text: str) -> list[str]:
    items = [m[1].strip() for line in text.splitlines() if (m := _BULLET.match(line))]
    if items:
        return items
    t = text.strip()
    return [s.strip() for s in re.split(r"(?<=[.;])\s+(?=[A-Z])", t) if s.strip()] if t else []


def _collect_fields(block: str) -> dict[str, str]:
    """Map canonical field -> text, using markdown sub-headings or 'Label: value' lines."""
    fields: dict[str, list[str]] = {}
    current: str | None = None
    for line in block.splitlines():
        h = _HEADING.match(line)
        if h:
            name = re.sub(r"[*_`]", "", h.group(2)).strip().lower().rstrip(":")
            current = _ALIAS_TO_FIELD.get(name)
            if current and current not in fields:
                fields[current] = []
            continue
        lab = _LABEL_LINE.match(line)
        if lab:
            key = lab.group(1).strip().lower()
            if key in _ALIAS_TO_FIELD:
                current = _ALIAS_TO_FIELD[key]
                fields.setdefault(current, [])
                if lab.group(2).strip():
                    fields[current].append(lab.group(2).strip())
                continue
            if not lab.group(2).strip() and line.strip().endswith(":") and key.istitle() | key.islower():
                current = None  # an unrecognised "Label:" line (e.g. Action Items) ends the field
                continue
        if current is not None:
            fields[current].append(line)
    cleaned: dict[str, str] = {}
    for key, lines in fields.items():
        kept = [ln for ln in lines if not re.fullmatch(r"\s*(?:-{3,}|\*{3,}|_{3,})\s*", ln)]  # horizontal rules
        text = "\n".join(kept).strip()
        if text:
            cleaned[key] = text
    return cleaned


def _build(title: str, ref: str, block: str) -> ParsedDecision:
    f = _collect_fields(block)
    d = ParsedDecision(title=title.strip(" *#:"), ref=ref.upper().replace(" ", "-") if ref else "")
    d.context = f.get("context", "")
    d.problem = f.get("problem", "")
    d.alternatives = _bullets(f["alternatives"]) if "alternatives" in f else []
    d.selected_solution = f.get("selected_solution", "")
    d.reasons = f.get("reasons", "")
    d.tradeoffs = _bullets(f["tradeoffs"]) if "tradeoffs" in f else []
    d.consequences = f.get("consequences", "")
    d.author = (f.get("author") or "").splitlines()[0].strip() or None if f.get("author") else None
    d.date = parse_date(f.get("date", ""))
    d.status = (f.get("status") or "").splitlines()[0].strip() or None if f.get("status") else None
    d.related_documents = _bullets(f["related"]) if "related" in f else []
    present = {
        "context": d.context, "alternatives": d.alternatives, "selected_solution": d.selected_solution,
        "reasons": d.reasons, "tradeoffs": d.tradeoffs, "consequences": d.consequences,
        "author": d.author, "date": d.date,
    }
    d.missing_fields = [k for k in REQUIRED_FIELDS if not present[k]]
    return d


_SELECTION = re.compile(
    r"\b(?:was|were|is|are)\s+(?:selected|chosen|adopted|picked)\b|\b(?:selected|chosen|adopted)\s+(?:due to|because|for|over)\b"
    r"|\bwe\s+(?:chose|selected|decided|adopted)\b", re.I)
_REJECTED = re.compile(r"\b(?:rejected|evaluated but|not (?:chosen|selected)|ruled out)\b", re.I)


def _prose_decisions(text: str) -> list[ParsedDecision]:
    """Sections like '## Database: PostgreSQL / PostgreSQL was chosen for ...' (no ADR template)."""
    heads = list(re.finditer(r"^##\s+(.+?)\s*$", text, re.M))
    out: list[ParsedDecision] = []
    for i, h in enumerate(heads):
        body = text[h.end(): heads[i + 1].start() if i + 1 < len(heads) else len(text)].strip()
        sentence = next((s for s in re.split(r"(?<=[.!?])\s+", " ".join(body.split())) if _SELECTION.search(s)), None)
        rejected = bool(_REJECTED.search(body))
        if not sentence and not rejected:
            continue
        d = ParsedDecision(title=h.group(1).strip(" *"))
        d.selected_solution = sentence or ""
        bl = _bullets(body)
        if rejected:
            d.alternatives = [b for b in bl if len(b) > 3][:0] or []
            d.reasons = " ".join(bl)
        else:
            d.reasons = " ".join(s for s in re.split(r"(?<=[.!?])\s+", " ".join(body.split())) if s != sentence)
        d.missing_fields = [k for k in REQUIRED_FIELDS if not {
            "context": d.context, "alternatives": d.alternatives, "selected_solution": d.selected_solution,
            "reasons": d.reasons, "tradeoffs": d.tradeoffs, "consequences": d.consequences,
            "author": d.author, "date": d.date}[k]]
        out.append(d)
    return out


def parse_decisions(text: str, *, fallback_title: str = "Untitled decision",
                    allow_whole_document: bool = False) -> list[ParsedDecision]:
    """Return every decision block found. ``allow_whole_document`` treats an unstructured
    decision-classified document as one record when no explicit decision headings exist."""
    starts = list(_BLOCK_START.finditer(text))
    out: list[ParsedDecision] = []
    for i, m in enumerate(starts):
        end = starts[i + 1].start() if i + 1 < len(starts) else len(text)
        # a decision block ends at the next heading of the same-or-higher level that is not a field
        title = (m.group("t1") or m.group("t2") or "").strip() or fallback_title
        ref = m.group("ref") or ""
        block = text[m.end():end]
        d = _build(title, ref, block)
        if d.selected_solution or d.reasons or d.context:
            out.append(d)
    if not out:
        # whole-document template, e.g. meeting notes with a "Decision:" label
        first = next((ln.strip(" #*") for ln in text.splitlines() if ln.strip()), fallback_title)
        d = _build(first, "", text)
        if d.selected_solution:
            out.append(d)
    if not out and allow_whole_document:
        out = _prose_decisions(text)
    return out
