"""The conversation evaluator itself: dataset integrity, scoring mechanics, and that it can tell a good analyzer from a bad one."""
from __future__ import annotations

import os

import pytest

from app.evaluation.conversation import VALID_ACTS, load_dialogues, run_dialogues
from app.services.qa import QAService
from tests.conftest import EXAMPLES

DIALOGUES = load_dialogues(EXAMPLES / "eval" / "conversations.json")
SUBSET = {"pitfalls-then-okay", "greeting-and-discovery", "redis-follow-ups", "dispute"}


REWRITES = {   # what a competent LLM writes as the standalone query for each follow-up
    "and what did we give up with that?": "What trade-offs were accepted when choosing Redis instead of RabbitMQ?",
    "who decided it and when?": "Who made the Redis decision and when?",
}


def competent(fake):
    """A fake model that analyses each dataset turn the way a good LLM would (derived from the expectations)."""
    turns = {}
    for d in DIALOGUES:
        for t in d.turns:
            act = t.expect.acts[0]
            data = {"act": act, "contains_knowledge_request": act in ("question", "elaborate", "clarify")}
            if t.expect.standalone_contains:
                data["standalone_query"] = REWRITES.get(t.user, t.user)
                data["refers_to_previous"] = True
            if act == "rework":
                data["rework_instruction"] = "simplify"
            turns[t.user] = data
    fake.script(turns)


def test_dataset_is_well_formed():
    assert len(DIALOGUES) >= 10 and sum(len(d.turns) for d in DIALOGUES) >= 20
    assert all(a in VALID_ACTS for d in DIALOGUES for t in d.turns for a in t.expect.acts)
    ids = [d.id for d in DIALOGUES]
    assert len(ids) == len(set(ids)) and "pitfalls-then-okay" in ids          # the reported transcript is part of the set


async def _index(ingest, owner, examples_dir):
    for f in sorted(examples_dir.iterdir()):
        await ingest(owner, f)


async def test_a_competent_analyzer_scores_perfectly_on_the_mechanics(services, owner, ingest, examples_dir, fake_llm):
    await _index(ingest, owner, examples_dir)
    competent(fake_llm)
    fake_llm.reply = "Redis was chosen for latency [S1]."
    chosen = [d for d in DIALOGUES if d.id in SUBSET]
    rep = await run_dialogues(QAService(services), owner, chosen)
    s = rep.summary()
    assert s["act_accuracy"] == 1.0 and s["routing_accuracy"] == 1.0 and s["gap_policy_accuracy"] == 1.0, rep.to_markdown()
    assert s["followup_resolution"] == 1.0 and s["degraded_turns"] == 0


async def test_the_evaluator_catches_a_naive_analyzer_that_treats_everything_as_a_question(services, owner, ingest, examples_dir, fake_llm):
    await _index(ingest, owner, examples_dir)                                  # default fake analyzer: everything is a question
    rep = await run_dialogues(QAService(services), owner, [d for d in DIALOGUES if d.id in SUBSET])
    s = rep.summary()
    assert s["act_accuracy"] < 0.6
    failed = {(r.dialogue, r.user) for r in rep.results if not r.passed}
    assert ("pitfalls-then-okay", "okay") in failed and ("greeting-and-discovery", "hi there") in failed
    assert "## Failures" in rep.to_markdown()


async def test_an_unavailable_analyzer_is_reported_as_degraded_turns(services, owner, ingest, examples_dir, fake_llm):
    await _index(ingest, owner, examples_dir)
    fake_llm.fail_kinds = {"analyzer"}
    rep = await run_dialogues(QAService(services), owner, [d for d in DIALOGUES if d.id == "pitfalls-then-okay"])
    assert rep.summary()["degraded_turns"] == len(rep.results) == 3


@pytest.mark.live
async def test_live_model_meets_the_conversation_quality_bar():
    """Real provider. RUN_LIVE_TESTS=1 plus LLM keys in the environment. Embeddings default to the real model."""
    from app.evaluation.world import build_eval_world
    svc, principal = await build_eval_world(os.environ.get("EVAL_EMBEDDING"))
    if not svc.gateway.is_configured():
        pytest.skip("no LLM configured")
    rep = await run_dialogues(QAService.of(svc), principal, DIALOGUES)
    assert (rep.summary()["act_accuracy"] or 0) >= 0.85, rep.to_markdown()
