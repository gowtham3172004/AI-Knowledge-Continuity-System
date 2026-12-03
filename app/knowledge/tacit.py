"""Deterministic tacit-knowledge extraction (lessons, pitfalls, best practices, troubleshooting...).

Every returned item carries the *verbatim* source line as ``evidence_quote`` and
``origin="extracted"``. AI interpretation is a separate, clearly labelled path (llm_extract.py).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_HEADING_KIND: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"^problem:?$|root cause|what went wrong|impact:?$", re.I), "mistake"),
    (re.compile(r"^solutions?(?: implemented)?:?$|^resolution:?$|what we did|^fix(?:es)?:?$", re.I), "troubleshooting"),
    (re.compile(r"pitfalls?|mistakes?|gotchas?|what went wrong|common problems?|anti-?patterns?|caveats?", re.I), "mistake"),
    (re.compile(r"troubleshoot\w*|workarounds?|how to fix|debugging|runbook|fixes?\b", re.I), "troubleshooting"),
    (re.compile(r"best practices?|recommendations?|tips?|dos? and don'?ts|guidelines?|advice", re.I), "best_practice"),
    (re.compile(r"lessons?(?: learned)?|what we learned|takeaways?|retrospective", re.I), "lesson"),
    (re.compile(r"operations?|operational|on-?call|deployment notes|monitoring|maintenance", re.I), "operational"),
    (re.compile(r"insights?|experience|history|background story|war stor(?:y|ies)", re.I), "experience"),
]
_HEADING = re.compile(r"^(?:#{1,6}\s+(?P<md>.+?)|\*\*(?P<bold>[^*]{3,80})\*\*\s*:?|(?P<plain>[A-Z][A-Za-z &/\-]{3,60}):)\s*$")
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(?P<t>.*\S)\s*$")
_IMPERATIVE = re.compile(
    r"^(?:avoid|never|always|don'?t|do not|make sure|remember|ensure|prefer|beware|watch out|be careful)\b", re.I)


@dataclass
class TacitItem:
    kind: str
    title: str
    statement: str
    evidence_quote: str
    section: str | None = None


def _kind_for(heading: str | None) -> str | None:
    if not heading:
        return None
    for pat, kind in _HEADING_KIND:
        if pat.search(heading):
            return kind
    return None


def _title(statement: str) -> str:
    first = re.split(r"(?<=[.!?:;])\s", statement, maxsplit=1)[0]
    return (first[:120] + "…") if len(first) > 120 else first


def extract_tacit(text: str, *, max_items: int = 200,
                  default_kind: str | None = None) -> list[TacitItem]:
    items: list[TacitItem] = []
    seen: set[str] = set()
    kind: str | None = None
    heading: str | None = None
    para: list[str] = []

    def add(k: str, line: str) -> None:
        stmt = re.sub(r"\s+", " ", re.sub(r"[*_`]", "", line)).strip()
        key = stmt.lower()
        if len(stmt) < 12 or key in seen or len(items) >= max_items:
            return
        seen.add(key)
        items.append(TacitItem(k, _title(stmt), stmt, line.strip(), heading))

    def flush_para() -> None:
        if para and kind in ("lesson", "experience", "mistake", "best_practice", "troubleshooting"):
            joined = " ".join(para).strip()
            if 20 <= len(joined) <= 500:
                add(kind, joined)
        para.clear()

    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip():
            flush_para()
            continue
        h = _HEADING.match(line.strip())
        if h and not _BULLET.match(line):
            flush_para()
            heading = (h.group("md") or h.group("bold") or h.group("plain") or "").strip()
            matched = _kind_for(heading)
            if matched:
                kind = matched
            elif h.group("md") is not None:
                kind = default_kind  # unmatched markdown heading: fall back to the document default
            else:
                kind = None  # unmatched bold/plain label ends the tacit section
            continue
        b = _BULLET.match(line)
        if b and kind:
            flush_para()
            add(kind, b.group("t"))
            continue
        if kind and not b:
            para.append(line.strip())
        elif _IMPERATIVE.match(line.strip()) and len(line.strip()) >= 20:
            add("best_practice", line.strip())
    flush_para()
    return items
