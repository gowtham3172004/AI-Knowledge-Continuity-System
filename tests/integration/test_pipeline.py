"""Ingestion -> retrieval -> QA, using the repository's sample organisational documents."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.core.errors import Conflict
from app.database import session_scope
from app.ingestion.pipeline import IngestionService
from app.models import Chunk, Decision, Document, KnowledgeGap, KnowledgeItem
from app.retrieval.hybrid import HybridRetriever
from app.services.qa import QAService


async def test_ingest_indexes_and_extracts(services, owner, ingest, examples_dir):
    doc_id = await ingest(owner, examples_dir / "architecture_decisions.md")
    with session_scope() as s:
        doc = s.get(Document, doc_id)
        assert doc.status == "indexed", doc.error
        assert doc.knowledge_type == "decision" and doc.chunk_count >= 1
        decisions = list(s.scalars(select(Decision).where(Decision.org_id == owner.org_id)))
        assert [d.title for d in decisions] == [
            "Use Redis instead of RabbitMQ for caching and task coordination"]
        d = decisions[0]
        assert d.author == "Senior Backend Engineer" and d.decided_on.year == 2023
        assert "sub-millisecond latency" in d.reasons
        assert d.origin == "extracted"
        n_chunks = doc.chunk_count
    assert services.vectors.count(owner.org_id) == n_chunks


async def test_tacit_items_are_verbatim_extractions(services, owner, ingest, examples_dir):
    await ingest(owner, examples_dir / "employee_exit_knowledge.txt")
    text = (examples_dir / "employee_exit_knowledge.txt").read_text(encoding="utf-8")
    with session_scope() as s:
        items = list(s.scalars(select(KnowledgeItem).where(KnowledgeItem.org_id == owner.org_id)))
    assert items and all(i.origin == "extracted" for i in items)
    assert all(i.evidence_quote in text for i in items)  # every quote is literally in the source
    assert {"mistake", "best_practice"} <= {i.kind for i in items}


async def test_duplicate_upload_rejected(services, owner, ingest, examples_dir):
    await ingest(owner, examples_dir / "architecture_decisions.md")
    with pytest.raises(Conflict):
        await ingest(owner, examples_dir / "architecture_decisions.md", name="copy.md")


async def test_new_version_supersedes_without_full_rebuild(services, owner, ingest, tmp_path):
    v1 = tmp_path / "policy.md"
    v1.write_text("# Policy\n\nThe on-call rotation changes every 2 weeks.\n" * 3, encoding="utf-8")
    id1 = await ingest(owner, v1)
    other = tmp_path / "other.md"
    other.write_text("# Other\n\nUnrelated note about the cafeteria menu and lunch hours today.\n",
                     encoding="utf-8")
    await ingest(owner, other)
    v1.write_text("# Policy\n\nThe on-call rotation changes every 4 weeks. Escalate to the lead.\n",
                  encoding="utf-8")
    id2 = await ingest(owner, v1)
    with session_scope() as s:
        old, new = s.get(Document, id1), s.get(Document, id2)
        assert (old.status, old.is_current, new.version, new.is_current) == (
            "superseded", False, 2, True)
        assert new.group_id == old.group_id
        assert s.scalar(select(Chunk).where(Chunk.document_id == id1)) is None
    r = HybridRetriever(services.embedder, services.vectors)
    hits = r.retrieve(owner.org_id, "on-call rotation weeks", top_k=5, candidates=10)
    assert hits and all(h.document_id == id2 or h.document_name == "other.md" for h in hits)
    assert "4 weeks" in hits[0].text and not any("2 weeks" in h.text for h in hits)


async def test_delete_removes_vectors_chunks_and_derived(services, owner, ingest, examples_dir):
    doc_id = await ingest(owner, examples_dir / "architecture_decisions.md")
    await IngestionService(services).delete_document(owner, doc_id)
    assert services.vectors.count(owner.org_id) == 0
    with session_scope() as s:
        assert s.get(Document, doc_id) is None
        assert not list(s.scalars(select(Decision)))
        assert not list(s.scalars(select(Chunk)))


async def test_hybrid_retrieval_finds_relevant_doc(services, owner, ingest, examples_dir):
    for f in examples_dir.iterdir():
        await ingest(owner, f)
    r = HybridRetriever(services.embedder, services.vectors)
    top = r.retrieve(owner.org_id, "Why did we choose Redis instead of RabbitMQ?", top_k=3,
                     candidates=20)
    assert top[0].document_name in {"architecture_decisions.md", "meeting_notes_backend.txt"}
    assert any(c.dense_score is not None for c in top) and any(c.bm25_score is not None for c in top)


async def test_ask_returns_cited_answer(services, owner, ingest, examples_dir, fake_llm):
    await ingest(owner, examples_dir / "architecture_decisions.md")
    fake_llm.reply = "Redis was chosen for its sub-millisecond latency [S1]. Invented claim [S9]."
    fake_llm.script({"Why did we choose Redis instead of RabbitMQ?": {"query_type": "decision", "knowledge_types": ["decision"]}})
    qa = QAService(services)
    a = await qa.ask(owner, "Why did we choose Redis instead of RabbitMQ?")
    assert a.query_class == "decision"
    assert a.citations and a.citations[0]["document_name"] == "architecture_decisions.md"
    assert "[S9]" not in a.answer                       # invalid citation stripped
    assert any("unknown sources" in w for w in a.warnings)
    assert a.signals["sufficient"] and a.signals["citation_coverage"] > 0
    sent = fake_llm.calls[-1]["messages"]               # evidence is wrapped as untrusted data
    assert "untrusted" in sent[0]["content"] and '<document id="S1">' in sent[-1]["content"]


async def test_unanswerable_question_logs_gap_and_skips_llm(services, owner, ingest, examples_dir,
                                                            fake_llm):
    await ingest(owner, examples_dir / "architecture_decisions.md")
    fake_llm.clear()
    q = "What is the cafeteria vegetarian menu on Fridays?"
    a = await QAService(services).ask(owner, q)
    assert a.gap_detected and "could not find" in a.answer.lower()
    assert fake_llm.count("generate") == 0  # no grounded generation without evidence
    with session_scope() as s:
        gaps = list(s.scalars(select(KnowledgeGap).where(KnowledgeGap.kind == "unanswered_question")))
    assert len(gaps) == 1 and gaps[0].occurrences == 1
    await QAService(services).ask(owner, q)
    with session_scope() as s:
        gaps = list(s.scalars(select(KnowledgeGap).where(KnowledgeGap.kind == "unanswered_question")))
    assert len(gaps) == 1 and gaps[0].occurrences == 2   # de-duplicated, counted


async def test_model_can_declare_insufficient_evidence(services, owner, ingest, examples_dir, fake_llm):
    await ingest(owner, examples_dir / "architecture_decisions.md")
    fake_llm.reply = "INSUFFICIENT_EVIDENCE: the documents do not say who approved it."
    a = await QAService(services).ask(owner, "Who approved the Redis decision?")
    assert a.gap_detected and "approved" in a.gap_reason.lower()


async def test_llm_outage_degrades_to_evidence(services, owner, ingest, examples_dir, fake_llm):
    await ingest(owner, examples_dir / "architecture_decisions.md")
    fake_llm.fail_status = 500
    a = await QAService(services).ask(owner, "Why did we choose Redis instead of RabbitMQ?")
    assert "could not be reached" in a.answer and any("LLM unavailable" in w for w in a.warnings)


async def test_streaming_tokens(services, owner, ingest, examples_dir, fake_llm):
    await ingest(owner, examples_dir / "architecture_decisions.md")
    fake_llm.reply = "Redis was chosen for latency [S1]."
    got: list[str] = []

    async def on_token(t: str):
        got.append(t)

    a = await QAService(services).ask(owner, "Why did we choose Redis instead of RabbitMQ?",
                                      on_token=on_token)
    assert "".join(got).strip() == a.answer.strip() and len(got) > 2


async def test_follow_up_uses_conversation_context(services, owner, ingest, examples_dir, fake_llm):
    await ingest(owner, examples_dir / "architecture_decisions.md")
    qa = QAService(services)
    a1 = await qa.ask(owner, "Why did we choose Redis instead of RabbitMQ?")
    fake_llm.script({"What about the trade-offs of that?": {
        "standalone_query": "What trade-offs did choosing Redis instead of RabbitMQ involve?", "refers_to_previous": True}})
    a2 = await qa.ask(owner, "What about the trade-offs of that?", conversation_id=a1.conversation_id)
    assert "redis" in a2.standalone_query.lower()
    assert len(qa.get_messages(owner, a1.conversation_id)) == 4
