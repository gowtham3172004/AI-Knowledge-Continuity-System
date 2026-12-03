"""A scriptable fake of the Groq chat endpoint that behaves per *kind of prompt*.

The product uses the LLM for several distinct jobs; the fake recognises each by its system prompt and answers accordingly so
that tests exercise the real plumbing (history building, routing, memory, gap policy, streaming):

  analyzer   → JSON turn analysis. Default: "this is a question", standalone_query = the message. Scripted with ``analysis``.
  converse   → conversational reply from facts            (``converse``)
  no_answer  → dead-end message                           (``no_answer``)
  generate   → grounded answer with [S#] citations        (``reply``; also used for rework)
  summarize  → rolling conversation summary               (``summary``)
  select     → chosen suggestion numbers                  (``picks``)
  extract    → knowledge extraction during ingestion (returns no items)

Every request is recorded in ``calls`` with its ``kind`` so tests can assert what the model was (not) asked.
These tests verify the system's handling of model output. How well a real model classifies turns is measured separately by
``scripts/evaluate_conversation.py`` (needs real API keys).
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable

import httpx


def analysis_json(**kw) -> dict:
    base = {"act": "question", "contains_knowledge_request": True, "standalone_query": "", "refers_to_previous": False,
            "sub_queries": [], "query_type": "factual", "knowledge_types": [], "rework_instruction": "",
            "clarifying_question": "", "topic": "", "user_goal": None}
    base.update(kw)
    return base


def _kind(system: str) -> str:
    if "TURN ANALYZER" in system:
        return "analyzer"
    if "CONVERSE mode" in system:
        return "converse"
    if "found nothing relevant" in system:
        return "no_answer"
    if "rework your previous answer" in system:
        return "rework"
    if "running memory of a conversation" in system:
        return "summarize"
    if "choose the best next questions" in system:
        return "select"
    if "You extract organizational knowledge" in system:
        return "extract"
    return "generate"


class FakeLLM:
    def __init__(self) -> None:
        self.reply: str | Callable = "Answer based on sources [S1]."       # generate / rework
        self.analysis: dict | Callable | None = None                         # message -> partial analysis (see below)
        self.converse: str | Callable = "Happy to help!"
        self.no_answer: str | Callable = "I could not find this in the knowledge base. Try naming the system or document."
        self.summary: str | Callable = "The user is exploring the knowledge base."
        self.picks: list[int] | Callable = [1, 2, 3]
        self.calls: list[dict] = []
        self.kinds: list[str] = []
        self.fail_status: int | None = None
        self.fail_kinds: set[str] = set()                                    # kinds that return HTTP 500
        self.invalid_json_kinds: dict[str, int] = {}                         # kind -> how many times to return garbage

    # ------------------------------------------------------------------ test helpers
    def of(self, kind: str) -> list[dict]:
        return [c for c, k in zip(self.calls, self.kinds, strict=True) if k == kind]

    def count(self, kind: str) -> int:
        return len(self.of(kind))

    def clear(self) -> None:
        self.calls.clear()
        self.kinds.clear()

    def script(self, turns: dict[str, dict]) -> None:
        """``turns``: newest-user-message -> partial analysis dict, e.g. {"okay": {"act": "smalltalk", ...}}."""
        self.analysis = lambda message, _input: turns.get(message)

    # ---------------------------------------------------------------------- handler
    @staticmethod
    def newest_message(user_input: str) -> str:
        m = re.search(r"NEWEST USER MESSAGE: (.*)\Z", user_input, re.S)
        return m.group(1).strip() if m else ""

    def _text(self, kind: str, body: dict) -> str:
        msgs = body["messages"]
        user = msgs[-1]["content"]
        if kind == "analyzer":
            message = self.newest_message(user)
            partial = self.analysis(message, user) if callable(self.analysis) else (self.analysis or {}).get(message) \
                if isinstance(self.analysis, dict) else None
            data = analysis_json(standalone_query=message)
            if partial is not None:
                data.update(partial)
            return json.dumps(data)
        if kind == "extract":
            return json.dumps({"items": []})
        if kind == "select":
            picks = self.picks(msgs) if callable(self.picks) else self.picks
            return json.dumps({"picks": picks})
        source = {"converse": self.converse, "no_answer": self.no_answer, "summarize": self.summary,
                  "rework": self.reply, "generate": self.reply}[kind]
        return source(msgs) if callable(source) else source

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        kind = _kind(body["messages"][0]["content"])
        self.calls.append(body)
        self.kinds.append(kind)
        if self.fail_status or kind in self.fail_kinds:
            return httpx.Response(self.fail_status or 500)
        if self.invalid_json_kinds.get(kind, 0) > 0:
            self.invalid_json_kinds[kind] -= 1
            text = "Sorry, I cannot produce JSON right now."
        else:
            text = self._text(kind, body)
        if body.get("stream"):
            sse = "".join(f'data: {json.dumps({"choices": [{"delta": {"content": w + " "}}]})}\n\n'
                          for w in text.split()) + "data: [DONE]\n\n"
            return httpx.Response(200, text=sse)
        return httpx.Response(200, json={"choices": [{"message": {"content": text}}],
                                         "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
