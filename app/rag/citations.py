"""Citation parsing and verification. Everything here is measured from the answer + sources."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.rag.context import ContextSource
from app.retrieval.hybrid import tokenize

_MARK = re.compile(r"\[(S\d+)\]")
# Models often emit other bracket styles: 【S1】, 【S1†source】, [S1, S2], (S1), (S1; S2)
_MULTI = re.compile(r"[\[【(]\s*((?:S\d+\s*[,;/&]\s*)+S\d+)\s*[\]】)]")
_SINGLE = re.compile(r"[【\[]\s*(S\d+)(?:\s*[†:#][^】\]]*)?\s*[】\]]|\((S\d+)\)")


def normalize_citations(text: str) -> str:
    """Rewrite every recognised citation style to the canonical ``[S1][S2]`` form."""
    text = _MULTI.sub(lambda m: "".join(f"[{x}]" for x in re.findall(r"S\d+", m.group(1))), text)
    return _SINGLE.sub(lambda m: f"[{m.group(1) or m.group(2)}]", text)


_SENT = re.compile(r"(?<=[.!?])\s+|\n+")


@dataclass
class CitationReport:
    cited_labels: list[str]
    invalid_labels: list[str]
    sentences: int
    cited_sentences: int
    supported_sentences: int
    unsupported: list[str] = field(default_factory=list)

    @property
    def coverage(self) -> float:
        """Share of substantive sentences that carry at least one valid citation."""
        return self.cited_sentences / self.sentences if self.sentences else 0.0

    @property
    def support_rate(self) -> float:
        """Share of cited sentences whose content words overlap the cited source text."""
        return self.supported_sentences / self.cited_sentences if self.cited_sentences else 0.0


def verify_citations(answer: str, sources: list[ContextSource], *, min_overlap: float = 0.3) -> tuple[str, CitationReport]:
    """Remove invalid markers (labels that do not exist) and measure support."""
    answer = normalize_citations(answer)
    valid = {s.label: s for s in sources}
    invalid: list[str] = []

    def _fix(m: re.Match[str]) -> str:
        if m.group(1) in valid:
            return m.group(0)
        invalid.append(m.group(1))
        return ""

    cleaned = _MARK.sub(_fix, answer)
    cited: list[str] = []
    n_sent = n_cited = n_supported = 0
    unsupported: list[str] = []
    for sent in _SENT.split(cleaned):
        body = _MARK.sub("", sent).strip(" -*•#>\t")
        words = tokenize(body)
        if len(words) < 4:  # headings / fragments are not claims
            continue
        n_sent += 1
        labels = _MARK.findall(sent)
        cited += labels
        if not labels:
            continue
        n_cited += 1
        src_words = set()
        for lb in labels:
            src_words |= set(tokenize(valid[lb].candidate.text))
        overlap = sum(1 for w in set(words) if w in src_words) / len(set(words))
        if overlap >= min_overlap:
            n_supported += 1
        else:
            unsupported.append(body[:200])
    return cleaned, CitationReport(sorted(set(cited), key=lambda x: int(x[1:])), sorted(set(invalid)),
                                   n_sent, n_cited, n_supported, unsupported)
