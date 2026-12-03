"""DEMO / SCREENSHOT ONLY — a tiny Groq-compatible server that stands in for a language model so the UI can be shown without an API key.

It is NOT a language model and is never used by the product (point GROQ_BASE_URL at it explicitly). It answers *extractively*
from the sources in the prompt, and fakes the structured outputs the product asks a model for (turn analysis, suggestion picks,
summaries) with a deliberately crude rule table — real conversation understanding is what a real LLM provides.

    python scripts/mock_llm_server.py            # listens on :9099
    GROQ_BASE_URL=http://127.0.0.1:9099/openai/v1 GROQ_API_KEYS=demo GROQ_MODEL=extractive-stub python -m uvicorn app.main:get_app --factory
"""
from __future__ import annotations

import json
import re

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

app = FastAPI()
_WORD = re.compile(r"[a-z0-9]+")
_SOCIAL = {"okay", "ok", "thanks", "thank you", "thanks!", "great", "got it", "cool", "hi", "hello", "hey", "hi there"}


def _analysis(user: str) -> dict:
    message = user.rsplit("NEWEST USER MESSAGE:", 1)[-1].strip()
    low = message.lower().strip(" !?.")
    base = {"act": "question", "contains_knowledge_request": True, "standalone_query": message, "refers_to_previous": False,
            "sub_queries": [], "query_type": "factual", "knowledge_types": [], "rework_instruction": "", "clarifying_question": "",
            "topic": "", "user_goal": None}
    if low in _SOCIAL:
        base.update(act="smalltalk", contains_knowledge_request=False, standalone_query="")
    elif "where did you get" in low or low in {"sources", "which documents did you use"}:
        base.update(act="show_sources", contains_knowledge_request=False, standalone_query="", refers_to_previous=True)
    elif "simpler" in low or "shorter" in low:
        base.update(act="rework", contains_knowledge_request=False, standalone_query="", rework_instruction=message)
    elif "what do you have" in low or "what documents" in low:
        base.update(act="about_knowledge_base", contains_knowledge_request=False, standalone_query="")
    elif low.startswith("why did we choose redis"):
        base.update(query_type="decision", knowledge_types=["decision"], topic="Redis vs RabbitMQ decision")
    return base


def answer(messages: list[dict]) -> str:
    system, user = messages[0]["content"], messages[-1]["content"]
    if "TURN ANALYZER" in system:
        return json.dumps(_analysis(user))
    if "CONVERSE mode" in system:
        facts = system.split("FACTS:", 1)[-1]
        if "SOURCES OF THE PREVIOUS ANSWER" in facts:
            return "Here is where that came from:\n\n" + facts.split("SOURCES OF THE PREVIOUS ANSWER:", 1)[-1].strip()
        if "KNOWLEDGE BASE:" in facts and user.lower().startswith("what"):
            return "Here is what I can draw on right now: " + facts.split("KNOWLEDGE BASE:", 1)[-1].splitlines()[0].strip()
        return "Glad that helped! If you want to go deeper, pick one of the ideas below — or just ask me something else."
    if "found nothing relevant" in system:
        return "I could not find that in the knowledge base. Try naming the specific system or document, or pick one of the topics below."
    if "running memory of a conversation" in system:
        return "The user is exploring the organization's documented decisions."
    if "choose the best next questions" in system:
        return json.dumps({"picks": [1, 2, 3]})
    if "You extract organizational knowledge" in system or ("JSON" in system and "SQL" not in system):
        return json.dumps({"items": []})
    if "SQL" in system and "JSON" in system:
        return json.dumps({"sql": "SELECT 1 AS demo", "explanation": "Stub model: no SQL generation.", "chart": None})
    q = set(_WORD.findall(user.rsplit("Question:", 1)[-1].lower()))
    scored = []
    for label, body in re.findall(r'<document id="(S\d+)">\n(.*?)\n</document>', user, re.S):
        for sent in re.split(r"(?<=[.!?])\s+|\n+", body):
            sent = sent.strip(" -*#>")
            if len(sent) > 20:
                scored.append((len(q & set(_WORD.findall(sent.lower()))) / (1 + len(sent) / 150), label, sent))
    scored.sort(reverse=True)
    return " ".join(f"{s} [{lb}]" for _, lb, s in scored[:3]) or "INSUFFICIENT_EVIDENCE: nothing relevant was provided."


@app.post("/openai/v1/chat/completions")
async def chat(req: Request):
    body = await req.json()
    text = answer(body["messages"])
    if body.get("stream"):
        def gen():
            for w in text.split(" "):
                yield f"data: {json.dumps({'choices': [{'delta': {'content': w + ' '}}]})}\n\n"
            yield 'data: {"choices":[],"usage":{"prompt_tokens":0,"completion_tokens":0}}\n\n'
            yield "data: [DONE]\n\n"
        return StreamingResponse(gen(), media_type="text/event-stream")
    return JSONResponse({"choices": [{"message": {"content": text}}], "usage": {"prompt_tokens": 0, "completion_tokens": 0}})


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=9099)
