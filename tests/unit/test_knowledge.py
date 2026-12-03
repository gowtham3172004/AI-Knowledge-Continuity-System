"""Deterministic knowledge extraction: classifier, decisions, tacit items, entities, gap rules, citations."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.knowledge import gaps as g
from app.knowledge.classifier import KnowledgeType, classify_document
from app.knowledge.decisions import parse_date, parse_decisions
from app.knowledge.entities import extract_entities, extract_relations
from app.knowledge.llm_extract import quote_in_source
from app.knowledge.tacit import extract_tacit
from app.rag.citations import verify_citations
from app.rag.context import ContextSource, compress, dedupe
from app.retrieval.hybrid import Candidate, rerank, tokenize
from tests.conftest import EXAMPLES

DOCS = EXAMPLES / "documents"


def read(name):
    return (DOCS / name).read_text(encoding="utf-8")


# ------------------------------------------------------------------------------ classifier
@pytest.mark.parametrize("name,expected", [
    ("architecture_decisions.md", KnowledgeType.DECISION), ("technology_stack_rationale.md", KnowledgeType.DECISION),
    ("employee_exit_knowledge.txt", KnowledgeType.TACIT), ("retrospective_lessons_learned.md", KnowledgeType.TACIT),
    ("technical_guide_api_docs.md", KnowledgeType.EXPLICIT), ("project_x_system_design.txt", KnowledgeType.EXPLICIT)])
def test_sample_documents_classified(name, expected):
    assert classify_document(name, read(name)).knowledge_type is expected


def test_classifier_uses_word_boundaries_unlike_v1():
    # V1 matched "adr" inside "address" and "tip" inside "multiple"
    text = "Please send the address of the multiple options tip " * 3
    assert classify_document("contact_address_list.txt", text).knowledge_type is KnowledgeType.EXPLICIT


def test_classification_reports_signals_not_confidence():
    c = classify_document("adr-001.md", "# Decision\n\nWe decided to use X. Rationale: because Y.")
    assert c.knowledge_type is KnowledgeType.DECISION and c.signals and not hasattr(c, "confidence")


# ------------------------------------------------------------------------------- decisions
def test_parse_date_formats():
    d = lambda s: parse_date(s)  # noqa: E731
    assert d("2023-08-14") == datetime(2023, 8, 14, tzinfo=timezone.utc)
    assert d("14 Aug 2023").month == 8 and d("August 14, 2023").day == 14
    assert d("February 2026") == datetime(2026, 2, 1, tzinfo=timezone.utc)
    assert d("25/12/2024").day == 25 and d("12/25/2024").month == 12
    assert d("03/04/2024") is None            # ambiguous day/month is not guessed
    assert d("no date here") is None and d("") is None and d("2023-13-45") is None


def test_adr_parsing_extracts_all_structured_fields():
    (dec,) = parse_decisions(read("architecture_decisions.md"))
    assert dec.title == "Use Redis instead of RabbitMQ for caching and task coordination"
    assert "RabbitMQ" in dec.context and dec.selected_solution.startswith("Redis was selected")
    assert "sub-millisecond latency" in dec.reasons and len(dec.tradeoffs) == 2
    assert dec.author == "Senior Backend Engineer" and dec.date == datetime(2023, 8, 14, tzinfo=timezone.utc)
    assert "35%" in dec.consequences
    assert dec.missing_fields == ["alternatives"]          # not invented: reported as missing


def test_meeting_notes_decision_and_missing_fields():
    (dec,) = parse_decisions(read("meeting_notes_backend.txt"))
    assert dec.selected_solution.startswith("Proceed with Redis integration")
    assert {"alternatives", "reasons", "tradeoffs", "consequences"} <= set(dec.missing_fields)
    assert dec.date.year == 2023 and "Backend Lead" in (dec.author or "")


def test_prose_stack_rationale_yields_decisions_without_inventing_fields():
    decs = parse_decisions(read("technology_stack_rationale.md"), allow_whole_document=True)
    titles = [d.title for d in decs]
    assert "Backend Framework: FastAPI" in titles and "Database: PostgreSQL" in titles
    assert all("author" in d.missing_fields and "date" in d.missing_fields for d in decs)


def test_multiple_adrs_in_one_file():
    text = ("## Decision: Use Kafka\n### Context\nNeed streaming.\n### Decision\nKafka chosen.\n### Rationale\nThroughput.\n"
            "## Decision: Use Avro\n### Context\nSchemas.\n### Decision\nAvro chosen.\n### Rationale\nCompact.\n")
    assert [d.title for d in parse_decisions(text)] == ["Use Kafka", "Use Avro"]
    assert parse_decisions("Just some prose without any decision structure.") == []


# ----------------------------------------------------------------------------------- tacit
def test_tacit_items_are_verbatim_and_typed():
    text = read("employee_exit_knowledge.txt")
    items = extract_tacit(text)
    kinds = {i.kind for i in items}
    assert {"mistake", "best_practice"} <= kinds
    for it in items:
        assert it.evidence_quote.strip() in text
    stmts = [i.statement for i in items]
    assert any("Forgetting cache invalidation" in s for s in stmts) and any("Avoid caching user-specific" in s for s in stmts)
    assert not any("Designed caching strategy" in s for s in stmts)       # "Key Knowledge Areas" is not tacit


def test_tacit_default_kind_and_imperatives():
    text = ("# Notes\n\n## Misc\n- Always rotate the signing key before the weekend release.\n"
            "Never deploy without a rollback plan in place.\n")
    # inside a document-level "lessons" context, unmatched headings fall back to the default kind
    assert {i.kind for i in extract_tacit(text, default_kind="lesson")} == {"lesson"}
    # without headings, imperative sentences are still captured as best practices
    plain = "Always rotate the signing key before the weekend release.\nNever deploy without a rollback plan in place.\n"
    assert {i.kind for i in extract_tacit(plain)} == {"best_practice"}
    assert extract_tacit("Short.\nx\n") == []


# -------------------------------------------------------------------------------- entities
def test_entities_and_relations_only_from_explicit_statements():
    text = read("architecture_decisions.md") + "\nEmployee: Rahul Verma\nTeam: Platform Engineering\n"
    ents = {(e.name, e.type) for e in extract_entities(text)}
    assert ("Redis", "technology") in ents and ("RabbitMQ", "technology") in ents
    assert ("Rahul Verma", "person") in ents and ("Platform Engineering", "team") in ents
    assert not any(n == "Senior Backend Engineer" for n, _ in ents)       # a role, not a person
    rels = extract_relations("We chose Redis instead of RabbitMQ. We migrated from MySQL to PostgreSQL. Redis was nice.")
    assert {(r.source, r.target, r.relation) for r in rels} == {("Redis", "RabbitMQ", "chosen_over"),
                                                                ("PostgreSQL", "MySQL", "replaced")}


# ------------------------------------------------------------------------------ gap rules
def now():
    return datetime(2026, 6, 1, tzinfo=timezone.utc)


def test_outdated_uses_document_date_over_upload_date():
    docs = [{"id": "a", "name": "old.md", "source_date": datetime(2020, 1, 1, tzinfo=timezone.utc),
             "uploaded_at": now()},
            {"id": "b", "name": "fresh.md", "source_date": None, "uploaded_at": now() - timedelta(days=10)},
            {"id": "c", "name": "undated-old-upload.md", "source_date": None, "uploaded_at": now() - timedelta(days=900)}]
    found = {x.document_ids[0]: x for x in g.detect_outdated(docs, now=now(), stale_days=365)}
    assert set(found) == {"a", "c"} and found["a"].severity == "high" and found["a"].evidence["basis"] == "date written in the document"


def test_missing_decision_context_severity_rules():
    out = g.detect_missing_decision_context([
        {"id": "1", "title": "A", "missing_fields": ["reasons"], "document_id": "d"},
        {"id": "2", "title": "B", "missing_fields": ["alternatives"], "document_id": "d"},
        {"id": "3", "title": "C", "missing_fields": ["author", "date"], "document_id": "d"},
        {"id": "4", "title": "D", "missing_fields": [], "document_id": "d"}])
    assert [(x.evidence["decision_id"], x.severity) for x in out] == [("1", "high"), ("2", "medium"), ("3", "low")]


def test_assumptions_placeholders_and_fingerprints_are_stable():
    text = "We assume the queue will probably drain overnight. Rollback steps: TBD. All good here."
    a = g.detect_assumptions("d1", "x.md", text)
    p = g.detect_placeholders("d1", "x.md", text)
    assert len(a) == 1 and len(p) == 1 and a[0].kind == "unverified_assumption"
    assert a[0].fingerprint == g.detect_assumptions("d1", "x.md", text)[0].fingerprint
    assert a[0].fingerprint != g.detect_assumptions("d2", "x.md", text)[0].fingerprint


def test_numeric_conflicts_cross_document_only():
    docs = [{"id": "a", "name": "a.md", "text": "The session timeout is 30 minutes."},
            {"id": "b", "name": "b.md", "text": "Our session timeout is 60 minutes."},
            {"id": "c", "name": "c.md", "text": "The retry limit is 3 retries. The retry limit is 5 retries."}]
    out = g.detect_numeric_conflicts(docs)
    assert len(out) == 1 and out[0].evidence["subject"] == "session timeout" and set(out[0].document_ids) == {"a", "b"}
    assert g.detect_numeric_conflicts([docs[0], {"id": "z", "name": "z.md", "text": "The session timeout is 30 minutes."}]) == []


def test_key_person_dependency_and_question_normalisation():
    out = g.detect_key_person_dependencies([{"name": "Rahul", "document_ids": ["a", "b", "a"]}, {"name": "Sam", "document_ids": ["a"]}])
    assert len(out) == 1 and out[0].document_ids == ["a", "b"]
    assert g.normalize_question("  Why  did we choose Redis??") == "why did we choose redis"


def test_quote_verification():
    src = "Redis provides **sub-millisecond latency**, which is critical."
    assert quote_in_source("sub-millisecond latency, which is critical", src)
    assert not quote_in_source("Redis is the slowest cache available", src) and not quote_in_source("short", src)


# ------------------------------------------------------------------ retrieval helpers / citations
def cand(i, text, **kw):
    return Candidate(chunk_id=f"c{i}", document_id=f"d{i}", document_name=f"doc{i}.md", text=text, ordinal=0, page=None,
                     section=None, knowledge_type=kw.pop("kt", None), version=1, **kw)


def test_tokenizer_stems_and_drops_stopwords():
    assert tokenize("The caching of Caches is cached") == ["cach", "cach", "cach"]
    assert tokenize("Redis-ADR_001 v2.0") == ["redis-adr_001", "v2.0"]


def test_reranker_prefers_coverage_and_applies_transparent_boost():
    a = cand(1, "unrelated text about the weather and lunch", fused_score=0.03)
    b = cand(2, "Redis caching latency trade-offs explained in depth", fused_score=0.02, kt="decision")
    ranked = rerank("redis caching latency", [a, b], top_k=2, boost_types=["decision"])
    assert ranked[0].chunk_id == "c2" and ranked[0].boosted_by == "decision" and ranked[1].boosted_by is None
    assert rerank("q", [], top_k=3) == []


def test_context_dedupe_and_compression():
    a = cand(1, "Redis is fast and cheap for caching. " * 5)
    b = cand(2, "Redis is fast and cheap for caching. " * 5)
    assert [c.chunk_id for c in dedupe([a, b])] == ["c1"]
    long = " ".join(f"Sentence number {i} about topic{i}." for i in range(100)) + " Redis latency matters most here."
    short, was = compress(long, "redis latency", 200)
    assert was and len(short) <= 260 and "Redis latency matters" in short
    assert compress("tiny", "q", 100) == ("tiny", False)


def test_citation_verification_strips_unknown_and_flags_unsupported():
    src = ContextSource("S1", cand(1, "Redis provides sub-millisecond latency for API response times."),
                        "Redis provides sub-millisecond latency for API response times.", False, [])
    answer = ("Redis provides sub-millisecond latency for API response times [S1]. "
              "Penguins migrate across the frozen tundra every winter season [S1]. "
              "Something with a fake source reference here for testing [S7]. Plain heading.")
    cleaned, rep = verify_citations(answer, [src])
    assert "[S7]" not in cleaned and rep.invalid_labels == ["S7"]
    assert rep.sentences == 3 and rep.cited_sentences == 2 and rep.supported_sentences == 1
    assert rep.coverage == pytest.approx(2 / 3) and rep.support_rate == 0.5 and len(rep.unsupported) == 1
