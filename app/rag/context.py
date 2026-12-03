"""Context construction: de-duplication, extractive compression, citation labelling."""
from __future__ import annotations

import re
from dataclasses import dataclass

from app.retrieval.hybrid import Candidate, tokenize
from app.security.injection import sanitize, scan, wrap_untrusted


@dataclass
class ContextSource:
    label: str          # S1, S2 ...
    candidate: Candidate
    text: str           # possibly compressed text actually sent to the model
    compressed: bool
    injection_flags: list[str]


def _jaccard(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def dedupe(cands: list[Candidate], threshold: float = 0.85) -> list[Candidate]:
    kept: list[Candidate] = []
    sigs: list[set[str]] = []
    for c in cands:
        sig = set(tokenize(c.text))
        if any(_jaccard(sig, s) >= threshold for s in sigs):
            continue
        kept.append(c)
        sigs.append(sig)
    return kept


def compress(text: str, query: str, max_chars: int) -> tuple[str, bool]:
    """Extractive compression: keep the highest-overlap sentences (in original order)."""
    if len(text) <= max_chars:
        return text, False
    sents = [s for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]
    q = set(tokenize(query))
    scored = sorted(((len(q & set(tokenize(s))) / (1 + len(s) / 200), i) for i, s in enumerate(sents)),
                    reverse=True)
    chosen: set[int] = set()
    used = 0
    for _, i in scored:
        if used + len(sents[i]) > max_chars:
            continue
        chosen.add(i)
        used += len(sents[i]) + 1
        if used >= max_chars:
            break
    if not chosen:
        return text[:max_chars], True
    return " ".join(sents[i] for i in sorted(chosen)), True


def build_context(cands: list[Candidate], query: str, *, budget_chars: int = 7000,
                  per_chunk_chars: int = 1400) -> list[ContextSource]:
    out: list[ContextSource] = []
    used = 0
    for c in dedupe(cands):
        text, was = compress(c.text, query, per_chunk_chars)
        if used + len(text) > budget_chars and out:
            break
        used += len(text)
        out.append(ContextSource(f"S{len(out) + 1}", c, text, was, scan(c.text)))
    return out


def render_context(sources: list[ContextSource]) -> str:
    parts = []
    for s in sources:
        head = f"[{s.label}] {sanitize(s.candidate.document_name)}"
        if s.candidate.section:
            head += f" — {sanitize(s.candidate.section)}"
        parts.append(head + "\n" + wrap_untrusted(s.text, source_id=s.label))
    return "\n\n".join(parts)
