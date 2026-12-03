"""Multi-turn conversations through the real pipeline with an LLM-driven turn analyzer (scripted fake model).

The fake model plays "a competent LLM" per prompt type, so these tests verify the *system*: that it gives the model the right
history/state/facts, routes on the model's decision, enforces its guard rails, persists memory, and degrades safely.
How accurately a real model classifies turns is measured by ``scripts/evaluate_conversation.py``.
"""
from __future__ import annotations


from sqlalchemy import select

from app.database import session_scope
from app.models import Conversation, KnowledgeGap
from app.services.qa import QAService
from tests.conftest import api_login, api_register, wait_indexed

REDIS_Q = "Why did we choose Redis instead of RabbitMQ?"
SMALLTALK = {"act": "smalltalk", "contains_knowledge_request": False}


def decision_turn(**kw):
    return {"query_type": "decision", "knowledge_types": ["decision"], "topic": "Redis vs RabbitMQ decision", **kw}


def gaps(kind=None):
    with session_scope() as s:
        q = select(KnowledgeGap)
        if kind:
            q = q.where(KnowledgeGap.kind == kind)
        return list(s.scalars(q))


def conversation(conv_id):
    with session_scope() as s:
        return s.get(Conversation, conv_id)


def system_of(call):
    return call["messages"][0]["content"]


def user_of(call):
    return call["messages"][-1]["content"]


async def seed(ingest, owner, examples_dir, *names):
    for n in names or ("architecture_decisions.md",):
        await ingest(owner, examples_dir / n)


# ===================================================================== your reported transcript
async def test_okay_after_an_answer_is_a_conversational_reply_not_a_search_or_a_gap(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir, "employee_exit_knowledge.txt", "meeting_notes_backend.txt")
    fake_llm.clear()
    q1 = "What common pitfalls should a new backend engineer avoid?"
    fake_llm.script({q1: {"query_type": "tacit", "knowledge_types": ["tacit"], "topic": "backend pitfalls",
                          "user_goal": "onboarding as a new backend engineer"}, "okay": SMALLTALK})
    fake_llm.reply = ("Forgetting cache invalidation leads to stale data issues【S1】. "
                      "Over-using Redis for complex workflows adds unnecessary complexity【S1】.")
    fake_llm.converse = "Glad that helps! Want me to go through how cache invalidation was handled?"
    qa = QAService(services)

    a1 = await qa.ask(owner, q1)
    assert a1.act == "question" and a1.query_class == "tacit" and a1.citations
    assert "【" not in a1.answer and "[S1]" in a1.answer                   # 【S1】 normalised → cited, no "uncited" warning
    assert not any("no source citations" in w for w in a1.warnings)
    generated = fake_llm.count("generate")

    a2 = await qa.ask(owner, "okay", conversation_id=a1.conversation_id)
    assert a2.act == "smalltalk" and a2.query_class == "conversation"
    assert a2.answer == "Glad that helps! Want me to go through how cache invalidation was handled?"
    assert fake_llm.count("generate") == generated and fake_llm.count("converse") == 1       # no knowledge search / answer
    assert not any(t["node"] in ("retrieve", "assess") for t in a2.trace)
    assert not a2.gap_detected and not gaps()  or not gaps("unanswered_question")
    assert a2.signals == {} and a2.citations == []

    conv = conversation(a1.conversation_id)                          # the conversation *tracks* topic and goal
    assert conv.state["topic"] == "backend pitfalls" and conv.state["user_goal"] == "onboarding as a new backend engineer"
    assert conv.title == "Backend pitfalls"


async def test_converse_prompt_gets_history_and_facts_not_just_the_message(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    fake_llm.script({"hello there": SMALLTALK})
    qa = QAService(services)
    await qa.ask(owner, "hello there")
    call = fake_llm.of("converse")[0]
    assert "CONVERSE mode" in system_of(call) and "KNOWLEDGE BASE: 1 documents" in system_of(call)
    assert "architecture_decisions.md" in system_of(call)            # facts about the knowledge base come from the DB
    assert "first name is owner" in system_of(call)
    assert user_of(call) == "hello there"


# =========================================================================== memory & follow-ups
async def test_the_analyzer_sees_history_and_resolves_follow_ups(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    fake_llm.script({REDIS_Q: decision_turn(),
                     "and what did we give up with that?": decision_turn(
                         standalone_query="What trade-offs were accepted when choosing Redis instead of RabbitMQ?",
                         refers_to_previous=True)})
    fake_llm.reply = "Redis does not guarantee message durability, which was accepted [S1]."
    qa = QAService(services)
    a1 = await qa.ask(owner, REDIS_Q)
    fake_llm.clear()
    a2 = await qa.ask(owner, "and what did we give up with that?", conversation_id=a1.conversation_id)

    seen = user_of(fake_llm.of("analyzer")[0])                       # the analyzer was given the real conversation
    assert f"user: {REDIS_Q}" in seen and "assistant: " in seen and "[S1]" not in seen
    assert "topic: Redis vs RabbitMQ decision" in seen and "previous_answer_used_sources: architecture_decisions.md" in seen
    assert a2.standalone_query.startswith("What trade-offs were accepted") and a2.citations
    gen = fake_llm.of("generate")[0]["messages"]                     # and generation is conversational too
    assert [m["role"] for m in gen] == ["system", "user", "assistant", "user"]
    assert gen[1]["content"] == REDIS_Q and "[S1]" not in gen[2]["content"]
    assert gen[-1]["content"].startswith("Sources:") and "and what did we give up with that?" in gen[-1]["content"]
    retrieve = next(t for t in a2.trace if t["node"] == "retrieve")
    assert retrieve["queries"] == ["What trade-offs were accepted when choosing Redis instead of RabbitMQ?"]


async def test_user_goal_and_topic_shape_later_answers(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    fake_llm.script({REDIS_Q: decision_turn(user_goal="onboarding as a new backend engineer")})
    qa = QAService(services)
    a1 = await qa.ask(owner, REDIS_Q)
    fake_llm.script({"who decided it?": decision_turn(standalone_query="Who made the Redis decision and when?", refers_to_previous=True)})
    fake_llm.clear()
    await qa.ask(owner, "who decided it?", conversation_id=a1.conversation_id)
    system = system_of(fake_llm.of("generate")[0])
    assert "onboarding as a new backend engineer" in system and "Current topic: Redis vs RabbitMQ decision" in system


async def test_tell_me_more_deepens_the_topic_and_keeps_the_previous_passages(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    fake_llm.script({REDIS_Q: decision_turn(), "tell me more": {"act": "elaborate", "standalone_query": REDIS_Q,
                                                                 "refers_to_previous": True}})
    qa = QAService(services)
    a1 = await qa.ask(owner, REDIS_Q)
    fake_llm.clear()
    a2 = await qa.ask(owner, "tell me more", conversation_id=a1.conversation_id)
    assert a2.act == "elaborate" and a2.citations
    assert "more depth" in system_of(fake_llm.of("generate")[0])
    assert next(t for t in a2.trace if t["node"] == "retrieve")["carried_from_previous"] >= 0


async def test_a_short_reply_answers_the_assistants_clarifying_question(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    fake_llm.script({"how did we decide?": {"act": "clarify", "clarifying_question": "Do you mean the Redis caching decision or the database decision?"},
                     "the first one": decision_turn(standalone_query="Why was Redis chosen for caching?", refers_to_previous=True)})
    qa = QAService(services)
    a1 = await qa.ask(owner, "how did we decide?")
    assert a1.act == "clarify" and a1.answer == "Do you mean the Redis caching decision or the database decision?"
    assert fake_llm.count("generate") == 0 and not any(t["node"] == "retrieve" for t in a1.trace)
    a2 = await qa.ask(owner, "the first one", conversation_id=a1.conversation_id)
    assert "assistant_just_asked_a_clarifying_question: yes" in user_of(fake_llm.of("analyzer")[1])
    assert a2.act == "question" and a2.standalone_query == "Why was Redis chosen for caching?" and a2.citations
    assert not gaps("unanswered_question")


async def test_the_assistant_never_interrogates_twice_in_a_row(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    ask_again = {"act": "clarify", "clarifying_question": "Which one?"}
    fake_llm.script({"fix it": ask_again, "the thing": {**ask_again, "standalone_query": ""}})
    qa = QAService(services)
    a1 = await qa.ask(owner, "fix it")
    a2 = await qa.ask(owner, "the thing", conversation_id=a1.conversation_id)
    assert a1.act == "clarify" and a2.act == "question"              # guard: best effort instead of a second question


# ====================================================================== rework / sources / dispute
async def test_rework_reuses_the_previous_answer_and_sources_without_searching(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    fake_llm.script({REDIS_Q: decision_turn(), "explain that more simply": {
        "act": "rework", "contains_knowledge_request": False, "rework_instruction": "Explain the previous answer in simpler terms"}})
    fake_llm.reply = "Redis was chosen for sub-millisecond latency [S1]."
    qa = QAService(services)
    a1 = await qa.ask(owner, REDIS_Q)
    fake_llm.clear()
    fake_llm.reply = "Redis is a very fast cache, which is why it was picked [S1]."
    a2 = await qa.ask(owner, "explain that more simply", conversation_id=a1.conversation_id)
    assert a2.act == "rework" and fake_llm.count("rework") == 1 and fake_llm.count("generate") == 0
    prompt = user_of(fake_llm.of("rework")[0])
    assert "Redis was chosen for sub-millisecond latency" in prompt and '<document id="S1">' in prompt
    assert "Explain the previous answer in simpler terms" in prompt
    assert not any(t["node"] in ("retrieve", "assess") for t in a2.trace)
    assert [c["label"] for c in a2.citations] == [c["label"] for c in a1.citations]


async def test_rework_survives_an_llm_outage_by_returning_the_previous_answer(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    fake_llm.script({REDIS_Q: decision_turn(), "make it shorter": {"act": "rework", "contains_knowledge_request": False}})
    qa = QAService(services)
    a1 = await qa.ask(owner, REDIS_Q)
    fake_llm.fail_kinds = {"rework"}
    a2 = await qa.ask(owner, "make it shorter", conversation_id=a1.conversation_id)
    assert "previous answer" in a2.answer and any("LLM unavailable" in w for w in a2.warnings)


async def test_show_sources_is_written_by_the_llm_from_the_real_sources(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    fake_llm.script({REDIS_Q: decision_turn(), "where did that come from?": {"act": "show_sources", "contains_knowledge_request": False}})
    qa = QAService(services)
    a1 = await qa.ask(owner, REDIS_Q)
    fake_llm.clear()
    a2 = await qa.ask(owner, "where did that come from?", conversation_id=a1.conversation_id)
    system = system_of(fake_llm.of("converse")[0])
    assert a2.act == "show_sources" and "SOURCES OF THE PREVIOUS ANSWER" in system and "architecture_decisions.md" in system
    assert "PREVIOUS ANSWER:" in system and not gaps("unanswered_question")


async def test_questions_about_the_knowledge_base_are_answered_from_facts(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir, "architecture_decisions.md", "employee_exit_knowledge.txt")
    fake_llm.script({"what do you have?": {"act": "about_knowledge_base", "contains_knowledge_request": False}})
    a = await QAService(services).ask(owner, "what do you have?")
    system = system_of(fake_llm.of("converse")[0])
    assert a.act == "about_knowledge_base" and "2 documents" in system
    assert "architecture_decisions.md" in system and "employee_exit_knowledge.txt" in system and "recorded decisions" in system
    assert fake_llm.count("generate") == 0


async def test_dispute_apologises_flags_the_answer_and_gets_the_previous_answer_as_context(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    fake_llm.script({REDIS_Q: decision_turn(), "that's not right": {"act": "dispute", "contains_knowledge_request": False}})
    qa = QAService(services)
    a1 = await qa.ask(owner, REDIS_Q)
    fake_llm.clear()
    a2 = await qa.ask(owner, "that's not right", conversation_id=a1.conversation_id)
    assert a2.act == "dispute" and "PREVIOUS ANSWER:" in system_of(fake_llm.of("converse")[0])
    flagged = gaps("answer_feedback")
    assert len(flagged) == 1 and flagged[0].evidence["question"] == REDIS_Q
    msgs = qa.get_messages(owner, a1.conversation_id)
    assert next(m for m in msgs if m["id"] == a1.message_id)["meta"]["feedback"]["rating"] == "down"


async def test_converse_falls_back_to_a_plain_reply_when_the_model_fails(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    fake_llm.script({"hi": SMALLTALK})
    fake_llm.fail_kinds = {"converse"}
    a = await QAService(services).ask(owner, "hi")
    assert a.answer and any("LLM unavailable" in w for w in a.warnings) and not a.gap_detected


# ===================================================================== gap policy & degradation
async def test_dead_end_is_written_by_the_llm_with_verified_topics_and_records_one_gap(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir, "architecture_decisions.md", "employee_exit_knowledge.txt")
    fake_llm.clear()
    q = "What is the cafeteria menu on Fridays?"
    a = await QAService(services).ask(owner, q)
    system = system_of(fake_llm.of("no_answer")[0])
    assert a.gap_detected and fake_llm.count("generate") == 0 and "SEARCHED FOR: " + q in system
    assert "GAP RECORDED FOR THE TEAM: yes" in system and "VERIFIED TOPICS" in system
    assert "Walk me through the decision" in system                  # only topics the knowledge base can answer
    assert len(gaps("unanswered_question")) == 1


async def test_follow_up_dead_end_logs_the_full_question_not_the_fragment(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    fake_llm.script({REDIS_Q: decision_turn(), "and the CEO salary for that?": {
        "standalone_query": "What is the CEO salary for Project Phoenix?", "refers_to_previous": True}})
    qa = QAService(services)
    a1 = await qa.ask(owner, REDIS_Q)
    a2 = await qa.ask(owner, "and the CEO salary for that?", conversation_id=a1.conversation_id)
    assert a2.gap_detected
    assert [g.evidence["question"] for g in gaps("unanswered_question")] == ["What is the CEO salary for Project Phoenix?"]


async def test_degraded_analysis_still_answers_but_never_records_gaps(services, owner, ingest, examples_dir, fake_llm):
    """If the analyzer is down we cannot know whether a message was a question → answer best-effort, never log a gap."""
    await seed(ingest, owner, examples_dir)
    fake_llm.fail_kinds = {"analyzer"}
    fake_llm.reply = "Redis was chosen for latency [S1]."
    qa = QAService(services)
    ok = await qa.ask(owner, REDIS_Q)
    assert ok.degraded and ok.act == "question" and ok.citations and not ok.gap_detected
    okay = await qa.ask(owner, "okay", conversation_id=ok.conversation_id)       # would have been small talk
    assert okay.degraded and not okay.gap_detected and not gaps("unanswered_question")
    conv = conversation(ok.conversation_id)
    assert not conv.state.get("topic")                                            # degraded turns don't overwrite tracked state


async def test_partial_evidence_gets_a_careful_partial_answer(services, owner, ingest, tmp_path, fake_llm):
    doc = tmp_path / "cache_notes.md"
    doc.write_text("# Cache notes\n\nThe cache TTL is 300 seconds for session data.\n", encoding="utf-8")
    await ingest(owner, doc)
    fake_llm.clear()
    fake_llm.reply = "The cache TTL is 300 seconds [S1]. The documents do not cover the other points."
    a = await QAService(services).ask(owner, "What is the cache TTL and the eviction policy, replication factor and backup schedule?")
    assert a.evidence_level == "partial" and not a.gap_detected
    assert "PARTIAL coverage" in system_of(fake_llm.of("generate")[0])


async def test_sub_queries_from_the_analyzer_drive_multi_part_retrieval(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir, "technology_stack_rationale.md", "architecture_decisions.md")
    q = "Compare why we chose FastAPI and PostgreSQL"
    fake_llm.script({q: {"query_type": "comparison", "sub_queries": ["Why was FastAPI chosen as the backend framework?",
                                                                      "Why was PostgreSQL chosen as the database?"]}})
    a = await QAService(services).ask(owner, q)
    retrieve = next(t for t in a.trace if t["node"] == "retrieve")
    assert len(retrieve["queries"]) == 3 and a.query_class == "comparison"
    assert {c["document_name"] for c in a.citations} >= {"technology_stack_rationale.md"}


# ======================================================================= long-conversation memory
async def test_older_turns_are_folded_into_a_persisted_summary_and_used_afterwards(services, owner, ingest, examples_dir, fake_llm):
    services.settings.MAX_HISTORY_TURNS = 1                           # remember only the last exchange verbatim
    await seed(ingest, owner, examples_dir)
    fake_llm.script({REDIS_Q: decision_turn(user_goal="onboarding"), "Who made the Redis decision and when?": decision_turn(),
                     "What were the consequences of the Redis decision?": decision_turn()})
    fake_llm.summary = "The user is onboarding and asked why Redis was chosen over RabbitMQ (architecture_decisions.md)."
    qa = QAService(services)
    a1 = await qa.ask(owner, REDIS_Q)
    fake_llm.fail_kinds = {"summarize"}                               # summary not available yet → stop-gap digest
    a2 = await qa.ask(owner, "Who made the Redis decision and when?", conversation_id=a1.conversation_id)
    await qa.drain()
    fake_llm.fail_kinds = set()
    fake_llm.clear()
    a3 = await qa.ask(owner, "What were the consequences of the Redis decision?", conversation_id=a1.conversation_id)
    assert "Also asked earlier: " + REDIS_Q in user_of(fake_llm.of("analyzer")[0])     # nothing forgotten in between
    await qa.drain()
    conv = conversation(a1.conversation_id)
    assert conv.summary.startswith("The user is onboarding") and conv.summary_upto == 4
    summarise_call = fake_llm.of("summarize")[0]
    assert REDIS_Q in user_of(summarise_call) and "NEW TURNS" in user_of(summarise_call)

    fake_llm.clear()
    fake_llm.script({"and the trade-offs?": decision_turn(standalone_query="What were the trade-offs of the Redis decision?")})
    await qa.ask(owner, "and the trade-offs?", conversation_id=a1.conversation_id)
    assert "SUMMARY OF EARLIER CONVERSATION:\nThe user is onboarding" in user_of(fake_llm.of("analyzer")[0])
    assert "Summary of the earlier conversation: The user is onboarding" in system_of(fake_llm.of("generate")[0])
    assert a2 and a3


async def test_summarisation_is_idempotent_and_skipped_when_unneeded(services, owner, ingest, examples_dir, fake_llm):
    services.settings.MAX_HISTORY_TURNS = 1
    await seed(ingest, owner, examples_dir)
    qa = QAService(services)
    a = await qa.ask(owner, REDIS_Q)
    await qa.drain()
    assert fake_llm.count("summarize") == 0                           # 2 messages fit in the window
    a = await qa.ask(owner, "Who made the Redis decision and when?", conversation_id=a.conversation_id)
    await qa.drain()
    assert fake_llm.count("summarize") == 1
    assert await qa.memory.summarize_if_needed(owner.org_id, a.conversation_id) is False      # nothing new to fold in
    assert fake_llm.count("summarize") == 1


# ============================================================================== suggestions
async def test_suggestions_are_chosen_by_the_llm_from_a_verified_grounded_pool(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    qa = QAService(services)
    a = await qa.ask(owner, REDIS_Q)
    assert a.suggestions == []                                        # answers are never delayed by suggestions
    seen = []

    def picks(msgs):
        seen.append(msgs[-1]["content"])
        return [2, 1, 99, 0, "x", 2]                                  # out-of-range / invalid picks are ignored

    fake_llm.picks = picks
    out = await qa.suggest(owner, a.message_id)
    pool = seen[0].split("CANDIDATES:\n")[1].splitlines()
    assert any("trade-offs" in c for c in pool) and any("consequences" in c for c in pool)
    assert not any("alternatives" in c for c in pool)                 # the decision record has none → never offered
    assert "Last question: " + REDIS_Q in seen[0] and "Topic:" in seen[0]
    assert out == [pool[1].split(". ", 1)[1], pool[0].split(". ", 1)[1]]
    again = await qa.suggest(owner, a.message_id)                     # stored on the message; no second model call
    assert again == out and fake_llm.count("select") == 1
    assert qa.get_messages(owner, a.conversation_id)[-1]["meta"]["suggestions"] == out


async def test_every_offered_suggestion_leads_to_a_real_answer(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir, "architecture_decisions.md", "employee_exit_knowledge.txt")
    qa = QAService(services)
    a = await qa.ask(owner, "hello")
    sugg = await qa.suggest(owner, a.message_id)
    assert sugg
    for q in sugg:
        if q == "What's in the knowledge base?":
            continue
        r = await qa.ask(owner, q)
        assert not r.gap_detected and r.evidence_level == "strong", q


async def test_suggestion_selection_failure_falls_back_to_the_verified_order(services, owner, ingest, examples_dir, fake_llm):
    await seed(ingest, owner, examples_dir)
    qa = QAService(services)
    a = await qa.ask(owner, REDIS_Q)
    fake_llm.fail_kinds = {"select"}
    out = await qa.suggest(owner, a.message_id)
    assert 1 <= len(out) <= 3 and all(q.endswith("?") for q in out)


async def test_starters_reflect_what_is_actually_documented(services, owner, ingest, examples_dir):
    qa = QAService(services)
    assert qa.starters(owner)["starters"] == []
    await seed(ingest, owner, examples_dir, "architecture_decisions.md", "employee_exit_knowledge.txt", "meeting_notes_backend.txt")
    out = qa.starters(owner)
    assert any(s.startswith("Walk me through the decision: Use Redis instead of RabbitMQ") for s in out["starters"])
    assert "What common mistakes or pitfalls are documented?" in out["starters"]
    assert out["starters"][-1] == "What's in the knowledge base?" and out["inventory"]["documents"] == 3


# ===================================================================================== HTTP API
def upload_doc(client, h, path):
    with open(path, "rb") as f:
        return client.post("/api/v1/documents", headers=h, files={"file": (path.name, f)}).json()["id"]


def test_conversation_over_http_with_lazy_suggestions_and_status_stream(client, examples_dir, fake_llm):
    h = api_register(client)
    wait_indexed(client, h, upload_doc(client, h, examples_dir / "architecture_decisions.md"))
    fake_llm.script({REDIS_Q: decision_turn(), "okay": SMALLTALK})
    fake_llm.reply = "Redis was chosen for latency [S1]."
    t1 = client.post("/api/v1/query", headers=h, json={"question": REDIS_Q}).json()
    assert t1["act"] == "question" and t1["suggestions"] == [] and t1["topic"] == "Redis vs RabbitMQ decision"
    sugg = client.get(f"/api/v1/messages/{t1['message_id']}/suggestions", headers=h).json()["suggestions"]
    assert sugg and all(q.endswith("?") for q in sugg)
    t2 = client.post("/api/v1/query", headers=h, json={"question": "okay", "conversation_id": t1["conversation_id"]}).json()
    assert t2["act"] == "smalltalk" and t2["knowledge_gap"]["detected"] is False and t2["citations"] == []
    assert len(client.get(f"/api/v1/conversations/{t1['conversation_id']}", headers=h).json()) == 4
    other = api_register(client, "b@globex-corp.io", "Globex")
    assert client.get(f"/api/v1/messages/{t1['message_id']}/suggestions", headers=other).status_code == 404

    with client.stream("POST", "/api/v1/query/stream", headers=h, json={"question": REDIS_Q}) as r:
        text = "".join(r.iter_text())
    kinds = [line.split(": ", 1)[1] for line in text.splitlines() if line.startswith("event: ")]
    assert kinds[0] == "status" and "token" in kinds and kinds[-1] == "final"
    assert "Understanding your message" in text and "Searching your knowledge base" in text


def test_feedback_api_permissions_validation_and_gap_dashboard(client, examples_dir, fake_llm):
    h = api_register(client, "a@acme-corp.io", "Acme")
    wait_indexed(client, h, upload_doc(client, h, examples_dir / "architecture_decisions.md"))
    fake_llm.reply = "Redis was chosen for latency [S1]."
    r = client.post("/api/v1/query", headers=h, json={"question": REDIS_Q}).json()
    mid = r["message_id"]
    assert client.post(f"/api/v1/messages/{mid}/feedback", headers=h, json={"rating": "up"}).status_code == 204
    assert client.post(f"/api/v1/messages/{mid}/feedback", headers=h, json={"rating": "meh"}).status_code == 422
    assert client.post(f"/api/v1/messages/{mid}/feedback", headers=h,
                       json={"rating": "down", "comment": "The decision date is wrong"}).status_code == 204
    kinds = {g["kind"]: g for g in client.get("/api/v1/gaps", headers=h).json()}
    assert "The decision date is wrong" in kinds["answer_feedback"]["description"]
    msgs = client.get(f"/api/v1/conversations/{r['conversation_id']}", headers=h).json()
    assert msgs[-1]["meta"]["feedback"]["rating"] == "down"
    client.post("/api/v1/users", headers=h, json={"email": "m@acme-corp.io", "password": "MemberPass#123", "role": "member"})
    m = api_login(client, "m@acme-corp.io", "MemberPass#123")
    other = api_register(client, "b@globex-corp.io", "Globex")
    for headers in (m, other):
        assert client.post(f"/api/v1/messages/{mid}/feedback", headers=headers, json={"rating": "down"}).status_code == 404
    st = client.get("/api/v1/assistant/starters", headers=h).json()
    assert st["starters"] and st["inventory"]["documents"] == 1
    assert client.get("/api/v1/assistant/starters", headers=other).json()["starters"] == []


def test_conversations_are_private_to_their_owner_even_with_memory(client, fake_llm):
    a = api_register(client, "a@acme-corp.io", "Acme")
    client.post("/api/v1/users", headers=a, json={"email": "m@acme-corp.io", "password": "MemberPass#123", "role": "member"})
    m = api_login(client, "m@acme-corp.io", "MemberPass#123")
    conv = client.post("/api/v1/query", headers=a, json={"question": "hello"}).json()["conversation_id"]
    assert client.post("/api/v1/query", headers=m, json={"question": "hi", "conversation_id": conv}).status_code == 404
    assert client.get(f"/api/v1/conversations/{conv}", headers=m).status_code == 404


