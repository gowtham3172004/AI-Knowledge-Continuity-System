"""Conversation memory: what the assistant remembers about a conversation and how it stays bounded.

* Recent turns are passed verbatim (last ``MAX_HISTORY_TURNS`` exchanges).
* Older turns are folded into a rolling LLM-written ``summary`` (persisted on the conversation) by a background task, so
  long conversations keep their goals, established facts and open items without growing the prompt.
* ``state`` tracks the current topic and the user's goal across turns (from the turn analyzer).
* Until the background summary catches up, older user questions are listed as a stop-gap, so nothing is forgotten in between.
"""
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select

from app.core.errors import LLMError, NotFound
from app.core.logging import get_logger
from app.database import session_scope
from app.llm.types import Message as LLMMessage
from app.models import Conversation, Message
from app.rag import prompts
from app.rag.understanding import (CONVERSE_ACTS, ConversationContext, TurnAnalysis, kb_summary, strip_markers)
from app.services.auth import Principal
from app.services.container import Services
from app.services.llm_prefs import use_org_llm
from app.services.suggestions import ConversationHelper

log = get_logger(__name__)


@dataclass
class LoadedConversation:
    conversation_id: str
    ctx: ConversationContext
    total_messages: int


class ConversationMemory:
    def __init__(self, services: Services, helper: ConversationHelper) -> None:
        self.svc = services
        self.helper = helper

    @property
    def window(self) -> int:
        return self.svc.settings.MAX_HISTORY_TURNS * 2

    # ------------------------------------------------------------------------------- load
    def load(self, p: Principal, conv_id: str | None, question: str) -> LoadedConversation:
        """Open (or create) the conversation, record the user's message, and assemble everything remembered about it."""
        inventory = self.helper.inventory(p.org_id)
        with session_scope() as s:
            if conv_id:
                conv = s.scalar(select(Conversation).where(
                    Conversation.id == conv_id, Conversation.org_id == p.org_id, Conversation.user_id == p.user_id))
                if conv is None:  # also covers other users'/orgs' ids: never reveal or hijack
                    raise NotFound("Conversation not found.")
            else:
                conv = Conversation(org_id=p.org_id, user_id=p.user_id, title=question[:80], state={})
                s.add(conv)
                s.flush()
            msgs = list(s.scalars(select(Message).where(
                Message.conversation_id == conv.id, Message.org_id == p.org_id).order_by(Message.created_at)))
            recent = msgs[-self.window:] if self.window else []
            overflow = msgs[: len(msgs) - len(recent)]
            summary = conv.summary or ""
            if len(overflow) > conv.summary_upto:  # background summary not caught up yet → stop-gap list of older questions
                pending = [m.content[:100] for m in overflow[conv.summary_upto:] if m.role == "user"]
                if pending:
                    summary = (summary + "\n" if summary else "") + "Also asked earlier: " + " | ".join(pending[-8:])
            prev: dict = {}
            last_was_clarification = False
            seen_last = False
            for m in reversed(msgs):
                if m.role != "assistant":
                    continue
                meta = m.meta or {}
                if not seen_last:
                    seen_last = True
                    last_was_clarification = meta.get("act") == "clarify"
                if meta.get("act") not in CONVERSE_ACTS and meta.get("act") != "clarify" and not meta.get("gap_detected"):
                    prev = {"message_id": m.id, "answer": m.content, "citations": meta.get("citations") or [],
                            "suggestions": meta.get("suggestions") or [], "standalone_query": meta.get("standalone_query", ""),
                            "act": meta.get("act")}
                    break
            ctx = ConversationContext(
                history=[(m.role, m.content) for m in recent], summary=summary, state=dict(conv.state or {}), prev=prev,
                last_was_clarification=last_was_clarification, kb_summary=kb_summary(inventory), user_name=p.full_name or "")
            s.add(Message(org_id=p.org_id, conversation_id=conv.id, role="user", content=question))
            return LoadedConversation(conv.id, ctx, len(msgs) + 1)

    # ------------------------------------------------------------------------ state tracking
    def record_analysis(self, p: Principal, conv_id: str, a: TurnAnalysis, *, degraded: bool) -> None:
        """Persist the tracked topic and user goal; give the conversation a meaningful title once the topic is known."""
        if degraded:
            return
        with session_scope() as s:
            conv = s.scalar(select(Conversation).where(Conversation.id == conv_id, Conversation.org_id == p.org_id))
            if conv is None:
                return
            state = dict(conv.state or {})
            if a.topic:
                state["topic"] = a.topic
            if a.user_goal:
                state["user_goal"] = a.user_goal
            if a.topic and not state.get("title_set") and a.act in ("question", "elaborate"):
                conv.title = a.topic[:1].upper() + a.topic[1:][:119]
                state["title_set"] = True
            conv.state = state  # reassign so the JSON column is flushed

    # ----------------------------------------------------------------------- summarisation
    async def summarize_if_needed(self, org_id: str, conv_id: str) -> bool:
        """Fold turns that left the context window into the persisted rolling summary. Safe to call repeatedly."""
        gateway = self.svc.gateway
        if not gateway.is_configured() or not self.window:
            return False
        with session_scope() as s:
            conv = s.scalar(select(Conversation).where(Conversation.id == conv_id, Conversation.org_id == org_id))
            if conv is None:
                return False
            msgs = list(s.scalars(select(Message).where(
                Message.conversation_id == conv_id, Message.org_id == org_id).order_by(Message.created_at)))
            end = len(msgs) - self.window
            start, old_summary = conv.summary_upto, conv.summary or ""
            if end <= start:
                return False
            new_turns = "\n".join(f"{m.role}: {strip_markers(m.content)[:600]}" for m in msgs[start:end])
        user = f"SUMMARY:\n{old_summary or '(empty)'}\n\nNEW TURNS:\n{new_turns}"
        try:
            with use_org_llm(org_id):
                resp = await gateway.complete([LLMMessage("system", prompts.SUMMARIZE_SYSTEM), LLMMessage("user", user)],
                                              temperature=0.2, max_tokens=400)
        except LLMError as e:
            log.warning("conversation summary skipped: %s", e.message)
            return False
        text = resp.content.strip()
        if not text:
            return False
        with session_scope() as s:
            conv = s.scalar(select(Conversation).where(Conversation.id == conv_id, Conversation.org_id == org_id))
            if conv is None or conv.summary_upto != start:  # a concurrent run already advanced it
                return False
            conv.summary, conv.summary_upto = text[:2000], end
        return True
