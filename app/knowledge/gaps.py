"""Rule-based knowledge-gap and conflict detection. Pure functions over plain data (easily tested).

Each finding carries the *evidence* that triggered it (quote, document ids, dates). Severity comes
from documented rules below — there are no probabilistic "confidence scores".
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

GAP_KINDS = ["unanswered_question", "missing_information", "conflicting_information",
             "outdated_document", "missing_decision_context", "knowledge_dependency",
             "unverified_assumption", "answer_feedback"]


@dataclass
class GapCandidate:
    kind: str
    title: str
    description: str
    severity: str
    evidence: dict = field(default_factory=dict)
    document_ids: list[str] = field(default_factory=list)
    detected_by: str = "rule"

    @property
    def fingerprint(self) -> str:
        key = self.evidence.get("fingerprint_key") or self.title
        return hashlib.sha1(f"{self.kind}|{key}".lower().encode()).hexdigest()


def normalize_question(q: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", q.lower()))


# ----------------------------------------------------------------------------- outdated
def detect_outdated(docs: list[dict], *, now: datetime, stale_days: int) -> list[GapCandidate]:
    """docs: {id, name, source_date, uploaded_at}. The *content date* wins over upload date."""
    out = []
    for d in docs:
        ref = d.get("source_date") or d.get("uploaded_at")
        if ref is None:
            continue
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        age = (now - ref).days
        if age > stale_days:
            basis = "date written in the document" if d.get("source_date") else "upload date"
            sev = "high" if age > stale_days * 2 else "medium"
            out.append(GapCandidate(
                "outdated_document", f"Possibly outdated: {d['name']}",
                f"Last dated {ref.date().isoformat()} ({age} days ago, based on {basis}); "
                f"threshold is {stale_days} days.",
                sev, {"age_days": age, "reference_date": ref.date().isoformat(), "basis": basis,
                      "fingerprint_key": d["id"]}, [d["id"]]))
    return out


# --------------------------------------------------------------- missing decision context
def detect_missing_decision_context(decisions: list[dict]) -> list[GapCandidate]:
    """decisions: {id, title, missing_fields, document_id}."""
    out = []
    for d in decisions:
        missing = [m for m in d.get("missing_fields", []) if m not in ("author", "date")]
        why_missing = [m for m in missing if m in ("reasons", "alternatives", "context")]
        meta_missing = [m for m in d.get("missing_fields", []) if m in ("author", "date")]
        if not why_missing and not meta_missing:
            continue
        sev = "high" if "reasons" in why_missing else ("medium" if why_missing else "low")
        parts = []
        if why_missing:
            parts.append("missing " + ", ".join(why_missing))
        if meta_missing:
            parts.append("no " + " / ".join(meta_missing) + " recorded")
        out.append(GapCandidate(
            "missing_decision_context", f"Decision lacks context: {d['title'][:120]}",
            "; ".join(parts).capitalize() + ".", sev,
            {"decision_id": d["id"], "missing_fields": d.get("missing_fields", []),
             "fingerprint_key": d["id"]}, [d["document_id"]] if d.get("document_id") else []))
    return out


# ------------------------------------------------------ assumptions / placeholders / TODOs
_ASSUMPTION = re.compile(
    r"\b(?:we\s+assume[d]?|assuming(?:\s+that)?|it\s+is\s+assumed|we\s+believe|we\s+think|presumably|"
    r"probably|should\s+be\s+fine|not\s+(?:yet\s+)?(?:verified|validated|tested)|unverified|"
    r"to\s+be\s+confirmed|needs?\s+(?:verification|validation))\b", re.I)
_PLACEHOLDER = re.compile(
    r"\b(?:TBD|TBC|TODO|FIXME|to\s+be\s+(?:determined|decided|defined|documented)|"
    r"(?:fill|insert)\s+(?:in|here)|\[(?:placeholder|todo|tbd)[^\]]*\]|XXX)\b|\?\?\?", re.I)


def _sentences(text: str) -> list[str]:
    flat = re.sub(r"[ \t]+", " ", text)
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", flat) if len(s.strip()) > 12]


def detect_assumptions(doc_id: str, doc_name: str, text: str, limit: int = 5) -> list[GapCandidate]:
    out = []
    for s in _sentences(text):
        if _ASSUMPTION.search(s):
            out.append(GapCandidate(
                "unverified_assumption", f"Unverified assumption in {doc_name}", s[:300], "medium",
                {"quote": s[:300], "fingerprint_key": f"{doc_id}:{s[:80]}"}, [doc_id]))
            if len(out) >= limit:
                break
    return out


def detect_placeholders(doc_id: str, doc_name: str, text: str, limit: int = 5) -> list[GapCandidate]:
    out = []
    for s in _sentences(text):
        if _PLACEHOLDER.search(s):
            out.append(GapCandidate(
                "missing_information", f"Incomplete content in {doc_name}", s[:300], "medium",
                {"quote": s[:300], "fingerprint_key": f"{doc_id}:{s[:80]}"}, [doc_id]))
            if len(out) >= limit:
                break
    return out


# ------------------------------------------------------------------------- key-person risk
def detect_key_person_dependencies(people: list[dict], *, min_docs: int = 2) -> list[GapCandidate]:
    """people: {name, document_ids}. Knowledge held by one named person across several documents."""
    out = []
    for p in people:
        docs = sorted(set(p["document_ids"]))
        if len(docs) >= min_docs:
            out.append(GapCandidate(
                "knowledge_dependency", f"Knowledge concentrated in {p['name']}",
                f"{p['name']} is the named owner/author in {len(docs)} documents; "
                "verify that this knowledge is shared with others.", "medium",
                {"person": p["name"], "documents": len(docs), "fingerprint_key": p["name"]}, docs))
    return out


# ----------------------------------------------------------------- numeric conflict finder
_FACT = re.compile(
    r"(?P<subj>(?:[A-Za-z][A-Za-z\-]*\s+){1,3}?)(?:is|are|was|were|of|=|:|set to|equals|takes|within|after|every)\s+"
    r"(?:about\s+|approximately\s+|around\s+)?(?P<num>\d+(?:[.,]\d+)?)\s*(?P<unit>%|[A-Za-z]+(?:/[a-z]+)?)?", re.I)
_STOP = {"the", "a", "an", "is", "are", "was", "were", "of", "to", "in", "for", "and", "or", "on", "at",
         "by", "with", "our", "we", "it", "its", "this", "that", "these", "those", "default", "currently"}
_NUMERIC_UNITS = {"ms", "s", "sec", "seconds", "second", "minutes", "minute", "min", "hours", "hour",
                  "days", "day", "weeks", "week", "months", "month", "years", "year", "%", "mb", "gb", "kb",
                  "tb", "requests", "users", "connections", "retries", "workers", "instances", "nodes",
                  "percent", "x", "times", "rps", "req/s", "chunks", "tokens", "dimensions", "characters"}


def extract_numeric_facts(text: str) -> list[tuple[str, str, str, str]]:
    """Returns (subject_key, unit, number, sentence) tuples."""
    facts = []
    for sent in _sentences(text):
        for m in _FACT.finditer(sent):
            unit = (m.group("unit") or "").lower()
            if unit not in _NUMERIC_UNITS:
                continue
            words = [w.lower() for w in m.group("subj").split() if w.lower() not in _STOP]
            if not words:
                continue
            key = " ".join(words[-2:])
            facts.append((key, unit, m.group("num").replace(",", "."), sent[:300]))
    return facts


def detect_numeric_conflicts(docs: list[dict]) -> list[GapCandidate]:
    """docs: {id, name, text}. Same subject+unit with different numbers in *different* documents."""
    seen: dict[tuple[str, str], dict[str, tuple[str, str, str]]] = {}
    for d in docs:
        for key, unit, num, sent in extract_numeric_facts(d["text"]):
            seen.setdefault((key, unit), {}).setdefault(num, (d["id"], d["name"], sent))
    out = []
    for (key, unit), by_num in seen.items():
        if len(by_num) < 2:
            continue
        doc_ids = {v[0] for v in by_num.values()}
        if len(doc_ids) < 2:
            continue  # same document restating itself is not a cross-document conflict
        items = [{"value": f"{n} {unit}".strip(), "document": v[1], "quote": v[2]} for n, v in by_num.items()]
        out.append(GapCandidate(
            "conflicting_information", f"Conflicting values for “{key}”",
            "Different documents state different values: " + "; ".join(f"{i['value']} ({i['document']})" for i in items)
            + ". Needs human review (heuristic match).", "high",
            {"subject": key, "unit": unit, "values": items, "fingerprint_key": f"{key}|{unit}"},
            sorted(doc_ids)))
    return out
