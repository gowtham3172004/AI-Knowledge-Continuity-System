"""Minimal deterministic replies used ONLY when the language model is unavailable.

Normal operation never uses these: conversational replies, dead-end messages and rework are written by the LLM from facts
(see ``RAGWorkflow.converse`` / ``no_answer``). Nothing here interprets what the user meant.
"""
from __future__ import annotations

from app.rag.understanding import ConversationContext


def sources_text(citations: list[dict]) -> str:
    if not citations:
        return "My last answer wasn't based on specific documents, so there are no sources to show."
    lines = ["My last answer was based on these sources:", ""]
    for c in citations:
        where = ", ".join(x for x in [f"page {c['page']}" if c.get("page") else "",
                                      f"section “{c['section']}”" if c.get("section") else ""] if x)
        lines.append(f"- **{c['document_name']}**" + (f" — {where}" if where else ""))
    return "\n".join(lines)


def converse_fallback(act: str, ctx: ConversationContext) -> str:
    if act == "show_sources":
        return sources_text(ctx.prev.get("citations") or [])
    if act in ("about_knowledge_base", "about_assistant"):
        return f"Here is what I can draw on right now: {ctx.kb_summary}"
    if act == "dispute":
        return "Sorry about that. Tell me what was off — the wrong document, outdated information, or not what you meant — and I'll search again."
    return "I'm here whenever you want to look something up."


def no_answer_fallback(recorded: bool) -> str:
    text = ("I could not find anything relevant to that in the knowledge base. Try naming the specific system, project or "
            "document you mean.")
    return text + (" I've noted this as a knowledge gap so your team can document it." if recorded else "")
