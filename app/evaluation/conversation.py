"""Conversation evaluation: scripted multi-turn dialogues run through the real pipeline, scored against expectations.

Measures how well the configured LLM drives the conversation (the system's plumbing is covered by the unit/integration tests):
* act accuracy        – did the turn analyzer pick an acceptable act for each message?
* routing accuracy    – was a knowledge search run exactly when expected?
* gap policy accuracy – was a knowledge gap recorded exactly when expected (never for small talk)?
* follow-up resolution – does the standalone query contain the subject the follow-up referred to?
* citation rate       – do answers that should be grounded carry citations?
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from app.services.auth import Principal
from app.services.qa import QAService

VALID_ACTS = {"question", "elaborate", "rework", "show_sources", "smalltalk", "about_assistant", "about_knowledge_base",
              "dispute", "clarify"}


@dataclass
class Expect:
    acts: list[str]
    retrieval: bool | None = None
    gap: bool | None = None
    cites: bool | None = None
    standalone_contains: list[str] = field(default_factory=list)


@dataclass
class Turn:
    user: str
    expect: Expect


@dataclass
class Dialogue:
    id: str
    turns: list[Turn]


@dataclass
class TurnResult:
    dialogue: str
    user: str
    act: str
    standalone: str
    checks: dict[str, bool]          # only the checks that applied to this turn
    degraded: bool = False

    @property
    def passed(self) -> bool:
        return all(self.checks.values())


@dataclass
class ConversationReport:
    results: list[TurnResult] = field(default_factory=list)

    def rate(self, check: str) -> float | None:
        vals = [r.checks[check] for r in self.results if check in r.checks]
        return sum(vals) / len(vals) if vals else None

    def summary(self) -> dict:
        return {"turns": len(self.results), "passed_turns": sum(r.passed for r in self.results),
                "act_accuracy": self.rate("act"), "routing_accuracy": self.rate("retrieval"),
                "gap_policy_accuracy": self.rate("gap"), "followup_resolution": self.rate("standalone"),
                "citation_rate": self.rate("cites"), "degraded_turns": sum(r.degraded for r in self.results)}

    def to_markdown(self) -> str:
        s = self.summary()
        f = lambda v: "n/a" if v is None else f"{v:.2f}"  # noqa: E731
        lines = ["# Conversation evaluation", "", "| metric | value |", "|---|---|",
                 f"| turns passed | {s['passed_turns']}/{s['turns']} |", f"| act accuracy | {f(s['act_accuracy'])} |",
                 f"| routing accuracy (search when expected) | {f(s['routing_accuracy'])} |",
                 f"| gap policy accuracy | {f(s['gap_policy_accuracy'])} |",
                 f"| follow-up resolution | {f(s['followup_resolution'])} |", f"| citation rate | {f(s['citation_rate'])} |",
                 f"| degraded turns (analyzer unavailable) | {s['degraded_turns']} |", ""]
        failed = [r for r in self.results if not r.passed]
        if failed:
            lines += ["## Failures", "| dialogue | message | act | failed checks |", "|---|---|---|---|"]
            lines += [f"| {r.dialogue} | {r.user} | {r.act} | {', '.join(k for k, v in r.checks.items() if not v)} |" for r in failed]
        return "\n".join(lines)


def load_dialogues(path: Path) -> list[Dialogue]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for d in raw["dialogues"]:
        turns = []
        for t in d["turns"]:
            e = t["expect"]
            bad = [a for a in e["acts"] if a not in VALID_ACTS]
            if bad:
                raise ValueError(f"{d['id']}: unknown act(s) {bad}")
            turns.append(Turn(t["user"], Expect(e["acts"], e.get("retrieval"), e.get("gap"), e.get("cites"),
                                                e.get("standalone_contains", []))))
        out.append(Dialogue(d["id"], turns))
    return out


async def run_dialogues(qa: QAService, principal: Principal, dialogues: list[Dialogue]) -> ConversationReport:
    report = ConversationReport()
    for d in dialogues:
        conv_id: str | None = None
        for turn in d.turns:
            a = await qa.ask(principal, turn.user, conversation_id=conv_id)
            conv_id = a.conversation_id
            e, checks = turn.expect, {"act": a.act in turn.expect.acts}
            if e.retrieval is not None:
                checks["retrieval"] = any(t["node"] == "retrieve" for t in a.trace) == e.retrieval
            if e.gap is not None:
                checks["gap"] = a.gap_detected == e.gap
            if e.cites:
                checks["cites"] = bool(a.citations)
            if e.standalone_contains:
                checks["standalone"] = all(w.lower() in a.standalone_query.lower() for w in e.standalone_contains)
            report.results.append(TurnResult(d.id, turn.user, a.act, a.standalone_query, checks, a.degraded))
        await qa.drain()
    return report
