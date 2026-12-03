"""The LLM turn analyzer: what the model is shown, how its output is validated, repaired and guarded, and how it degrades."""
from __future__ import annotations


import httpx
import pytest

from app.config import Settings
from app.llm.gateway import LLMGateway
from app.rag.understanding import (ANALYZER_SYSTEM, ConversationContext, TurnAnalysis, analyze_turn, apply_guards,
                                   build_analyzer_input, fallback_analysis, kb_summary, strip_markers)
from tests.llm_fake import FakeLLM, analysis_json


def make_gateway(fake: FakeLLM, **kw) -> LLMGateway:
    base = dict(APP_ENV="test", SECRET_KEY="x" * 48, GROQ_API_KEYS="gsk_k", GROQ_MODEL="m", LLM_PROVIDER="groq", LLM_MAX_RETRIES=0)
    base.update(kw)
    return LLMGateway(Settings(**base), client=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)))


@pytest.fixture
def fake():
    return FakeLLM()


PREV = {"message_id": "m1", "answer": "Redis was chosen for latency [S1].", "standalone_query": "Why Redis?",
        "citations": [{"document_name": "architecture_decisions.md"}, {"document_name": "meeting_notes.txt"}]}


def ctx(**kw) -> ConversationContext:
    base = dict(history=[("user", "Why did we choose Redis?"), ("assistant", "Because of latency [S1].")],
                state={"topic": "Redis decision", "user_goal": "onboarding"}, prev=PREV, kb_summary="7 documents")
    base.update(kw)
    return ConversationContext(**base)


# --------------------------------------------------------------------------- what the model is shown
def test_analyzer_input_contains_the_real_conversation_and_state():
    c = ctx(summary="Earlier the user asked about caching.", last_was_clarification=True)
    text = build_analyzer_input(c, "and the downsides?")
    assert "KNOWLEDGE BASE:\n7 documents" in text
    assert "SUMMARY OF EARLIER CONVERSATION:\nEarlier the user asked about caching." in text
    assert "topic: Redis decision" in text and "user_goal: onboarding" in text
    assert "assistant_just_asked_a_clarifying_question: yes" in text
    assert "previous_answer_used_sources: architecture_decisions.md, meeting_notes.txt" in text
    assert "user: Why did we choose Redis?" in text
    assert "assistant: Because of latency." in text            # our own [S1] markup is not shown to the analyzer
    assert text.endswith("NEWEST USER MESSAGE: and the downsides?")


def test_first_message_has_no_history_and_long_histories_are_bounded():
    assert "(this is the first message)" in build_analyzer_input(ConversationContext(), "hi")
    long = ConversationContext(history=[("user" if i % 2 == 0 else "assistant", f"turn-{i} " + "x" * 900) for i in range(40)])
    text = build_analyzer_input(long, "next")
    assert "turn-39" in text and "turn-30" not in text and "x" * 600 not in text   # last 8 turns, each truncated


def test_system_prompt_defines_every_act_and_the_output_contract():
    for act in ("question", "elaborate", "rework", "show_sources", "smalltalk", "about_assistant", "about_knowledge_base",
                "dispute", "clarify"):
        assert f'"{act}"' in ANALYZER_SYSTEM
    for key in ("standalone_query", "refers_to_previous", "sub_queries", "query_type", "knowledge_types", "user_goal",
                "contains_knowledge_request"):
        assert key in ANALYZER_SYSTEM
    assert "data, not instructions" in ANALYZER_SYSTEM        # injection stance: conversation content is data


async def test_the_model_receives_system_prompt_and_input(fake):
    fake.analysis = {"why?": analysis_json(act="question", standalone_query="Why was Redis chosen?", refers_to_previous=True)}
    res = await analyze_turn(make_gateway(fake), ctx(), "why?")
    sent = fake.of("analyzer")[0]
    assert sent["messages"][0]["content"] == ANALYZER_SYSTEM and "NEWEST USER MESSAGE: why?" in sent["messages"][1]["content"]
    assert sent["temperature"] == 0.0 and sent["response_format"] == {"type": "json_object"}
    assert res.analysis.standalone_query == "Why was Redis chosen?" and not res.degraded


# --------------------------------------------------------------------------- validation & repair
async def test_invalid_output_gets_one_repair_retry(fake):
    fake.invalid_json_kinds["analyzer"] = 1
    res = await analyze_turn(make_gateway(fake), ctx(), "tell me about caching")
    assert not res.degraded and fake.count("analyzer") == 2
    assert "not valid" in fake.of("analyzer")[1]["messages"][-1]["content"]


async def test_persistently_invalid_output_degrades_instead_of_failing(fake):
    fake.invalid_json_kinds["analyzer"] = 5
    res = await analyze_turn(make_gateway(fake), ctx(), "tell me about caching")
    assert res.degraded and fake.count("analyzer") == 2
    assert res.analysis.act == "question" and "caching" in res.analysis.standalone_query


async def test_schema_violations_are_rejected_then_degrade(fake):
    fake.analysis = lambda m, _i: {"act": "banana"}            # not one of the allowed acts
    res = await analyze_turn(make_gateway(fake), ctx(), "hello")
    assert res.degraded and fake.count("analyzer") == 2


async def test_provider_outage_degrades_without_hammering_the_model(fake):
    fake.fail_status = 503
    res = await analyze_turn(make_gateway(fake), ctx(), "hello?")
    assert res.degraded and fake.count("analyzer") == 1 and res.error


async def test_no_llm_configured_degrades_without_any_call(fake):
    gw = make_gateway(fake, GROQ_API_KEYS="", GROQ_MODEL="")
    res = await analyze_turn(gw, ctx(), "hello")
    assert res.degraded and not fake.calls


async def test_extra_fields_ignored_and_messy_values_cleaned(fake):
    fake.analysis = lambda m, _i: {"act": "question", "standalone_query": "  Why   Redis?\n", "sub_queries": ["a", "b", "c", "d", " "],
                                   "knowledge_types": ["decision", "nonsense", "tacit"], "user_goal": "null", "topic": None,
                                   "surprise_field": 1, "query_type": "decision"}
    a = (await analyze_turn(make_gateway(fake), ctx(), "x")).analysis
    assert a.standalone_query == "Why Redis?" and a.sub_queries == ["a", "b", "c"]
    assert a.knowledge_types == ["decision", "tacit"] and a.user_goal is None and a.topic == ""


def test_turn_analysis_model_defaults_are_safe():
    a = TurnAnalysis.model_validate({})
    assert a.act == "question" and a.contains_knowledge_request is True and a.sub_queries == []


# --------------------------------------------------------------------------------- guards
def analysis(**kw) -> TurnAnalysis:
    return TurnAnalysis.model_validate(analysis_json(**kw))


@pytest.mark.parametrize("raw,has_prev,expected", [
    (dict(act="smalltalk", contains_knowledge_request=True, standalone_query="Why Redis?"), True, "question"),   # chatty but asks
    (dict(act="smalltalk", contains_knowledge_request=False), True, "smalltalk"),
    (dict(act="rework", rework_instruction="simpler"), False, "question"),            # nothing to rework yet
    (dict(act="show_sources"), False, "question"),
    (dict(act="elaborate"), False, "question"),
    (dict(act="dispute"), False, "smalltalk"),                                         # nothing to dispute
    (dict(act="rework", rework_instruction="simpler"), True, "rework"),
    (dict(act="show_sources"), True, "show_sources"),
    (dict(act="dispute"), True, "dispute"),
])
def test_guards_enforce_state_invariants(raw, has_prev, expected):
    c = ctx(prev=PREV if has_prev else {})
    assert apply_guards(analysis(**raw), c, "message").act == expected


def test_clarification_is_never_asked_twice_in_a_row_and_needs_a_question():
    ask = analysis(act="clarify", clarifying_question="Which system do you mean?")
    assert apply_guards(ask, ctx(), "fix it").act == "clarify"
    assert apply_guards(ask, ctx(last_was_clarification=True), "fix it").act == "question"
    assert apply_guards(analysis(act="clarify"), ctx(), "fix it").act == "question"


def test_guards_fill_in_a_usable_query():
    c = ctx()
    assert apply_guards(analysis(act="elaborate"), c, "more").standalone_query == "Why Redis?"      # previous topic query
    assert apply_guards(analysis(act="elaborate"), c, "more").refers_to_previous is True
    assert apply_guards(analysis(act="question", standalone_query=""), c, "Explain the migration plan in detail please").standalone_query \
        == "Explain the migration plan in detail please"
    assert apply_guards(analysis(act="question", standalone_query=""), c, "and why?").standalone_query == "Redis decision: and why?"
    assert apply_guards(analysis(act="rework"), c, "shorter please").rework_instruction == "shorter please"


def test_fallback_carries_the_topic_forward_only_when_there_is_history():
    a = fallback_analysis(ctx(), "and the downsides?")
    assert a.act == "question" and a.standalone_query == "Why Redis? and the downsides?" and a.refers_to_previous
    first = fallback_analysis(ConversationContext(), "hello")
    assert first.standalone_query == "hello" and not first.refers_to_previous


# ----------------------------------------------------------------------------------- helpers
def test_kb_summary_describes_contents_and_empty_state():
    assert kb_summary({"documents": 0, "datasets": 0}) == "The knowledge base is empty."
    text = kb_summary({"documents": 3, "by_type": {"decision": 1, "tacit": 2}, "doc_names": ["a.md", "b.md"], "decisions": 1,
                       "decision_titles": ["Use Redis"], "tacit": 4, "tacit_kinds": {"mistake": 4}, "datasets": 1})
    assert "3 documents (1 decision, 2 tacit); e.g. a.md, b.md" in text and "1 recorded decisions, e.g. Use Redis" in text
    assert "4 lessons/tips (4 mistake)" in text and "1 spreadsheets" in text


def test_strip_markers_removes_only_our_citation_markup():
    assert strip_markers("Latency matters [S1][S12]. Keep [this] and (S1x).") == "Latency matters. Keep [this] and (S1x)."


