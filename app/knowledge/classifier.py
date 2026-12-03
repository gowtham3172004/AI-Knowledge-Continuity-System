"""Deterministic document + query classification into explicit / tacit / decision knowledge.

Ported from the V1 classifier with its vocabularies, with these fixes: all keyword matching uses
word boundaries (V1 matched "adr" inside "address"), noisy words were removed, and the result
reports the *signals* that fired (matched terms and counts) instead of an invented confidence.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum


class KnowledgeType(str, Enum):
    EXPLICIT = "explicit"
    TACIT = "tacit"
    DECISION = "decision"


def _alt(words: list[str]) -> re.Pattern[str]:
    return re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(words) + r")(?![A-Za-z0-9])", re.I)


TACIT_FILENAME = _alt([r"exit[_\-\s]*(?:interview|knowledge|transfer)", r"lessons?[_\-\s]*learned?",
                       r"post[_\-\s]?mortems?", r"retrospectives?", r"retro", r"pitfalls?", r"gotchas?",
                       r"best[_\-\s]practices?", r"war[_\-\s]stories", r"hand[_\-\s]?over",
                       r"knowledge[_\-\s]transfer", r"onboarding[_\-\s]notes?", r"tips[_\-\s]and[_\-\s]tricks"])
DECISION_FILENAME = _alt([r"adr[_\-\s]?\d*", r"architecture[_\-\s]decisions?", r"decision[_\-\s]records?",
                          r"design[_\-\s]docs?", r"design[_\-\s]documents?", r"tech[_\-\s]spec",
                          r"rfc[_\-\s]?\d*", r"proposals?", r"rationale", r"trade[_\-\s]?offs?",
                          r"technology[_\-\s]stack", r"tech[_\-\s]stack", r"decisions?"])

TACIT_TERMS = ["lessons? learned", "we learned", "i learned", "mistakes?", "pitfalls?", "gotchas?",
               "pro tip", "word of caution", "watch out", "be careful", "hindsight", "looking back",
               "if i had to do it again", "in my experience", "over the years", "the hard way",
               "best practices?", "recommendations? for", "common (?:pitfalls?|mistakes?)",
               "important insights?", "key insights?", "avoid\\b", "always remember", "never forget"]
DECISION_TERMS = ["decision", "decided", "rationale", "trade-?offs?", "alternatives?", "we chose",
                  "was selected", "selected", "rejected", "considered", "why we", "pros and cons",
                  "consequences?", "outcome", "options? (?:considered|evaluated)", "adr"]

_TACIT_RE = [re.compile(r"(?<![A-Za-z0-9])" + t + r"(?![A-Za-z0-9])", re.I) for t in TACIT_TERMS]
_DECISION_RE = [re.compile(r"(?<![A-Za-z0-9])" + t + r"(?![A-Za-z0-9])", re.I) for t in DECISION_TERMS]



@dataclass
class Classification:
    knowledge_type: KnowledgeType
    tacit_hits: int = 0
    decision_hits: int = 0
    signals: list[str] = field(default_factory=list)  # human-readable reasons (filename match, terms)

    def as_dict(self) -> dict:
        return {"tacit_hits": self.tacit_hits, "decision_hits": self.decision_hits,
                "signals": self.signals[:12]}


def _count(patterns: list[re.Pattern[str]], text: str) -> tuple[int, list[str]]:
    total, matched = 0, []
    for p in patterns:
        n = len(p.findall(text))
        if n:
            total += n
            matched.append(f"{p.pattern.split(')(?:')[-1][:20]}×{n}")
    return total, matched


def classify_document(filename: str, text: str, *, sample_chars: int = 20_000) -> Classification:
    """Filename evidence is weighted above body keywords; body requires repeated evidence."""
    body = text[:sample_chars]
    t_hits, t_matched = _count(_TACIT_RE, body)
    d_hits, d_matched = _count(_DECISION_RE, body)
    signals: list[str] = []
    # Body keywords alone are weak evidence: count *distinct* terms, capped below the decision threshold
    # unless many different cues agree (V1 let a single repeated word decide the type).
    t_score = float(min(len(t_matched), 5))
    d_score = float(min(len(d_matched), 5))
    if TACIT_FILENAME.search(filename):
        t_score += 6
        signals.append("filename suggests tacit knowledge")
    if DECISION_FILENAME.search(filename):
        d_score += 6
        signals.append("filename suggests a decision record")
    # structural cues in the body
    if re.search(r"^#{1,6}\s*(?:decision|rationale|alternatives?(?: considered)?|trade-?offs?)\b", body, re.I | re.M):
        d_score += 4
        signals.append("ADR-style headings")
    if re.search(r"^#{0,6}\s*(?:important insights?|common pitfalls?|lessons? learned|recommendations?)\b",
                 body, re.I | re.M):
        t_score += 4
        signals.append("lessons/pitfalls headings")
    signals += t_matched[:4] + d_matched[:4]
    if max(t_score, d_score) < 5:
        return Classification(KnowledgeType.EXPLICIT, t_hits, d_hits, signals)
    ktype = KnowledgeType.DECISION if d_score > t_score else KnowledgeType.TACIT
    return Classification(ktype, t_hits, d_hits, signals)
