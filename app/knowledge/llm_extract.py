"""Optional LLM-assisted extraction with *evidence verification*.

The model must return, for every item, a verbatim ``evidence_quote``. We check the quote against the
source text: if it is found (whitespace/case-insensitive) the item is labelled ``extracted``; otherwise it is
kept but labelled ``ai_interpretation`` so the UI can distinguish facts from interpretation.
Document text is untrusted: it is wrapped/sanitised and the model has no tools.
"""
from __future__ import annotations

from dataclasses import dataclass

from app.core.errors import LLMError
from app.core.textnorm import norm_match
from app.core.logging import get_logger
from app.knowledge.tacit import TacitItem
from app.llm.gateway import LLMGateway
from app.llm.types import Message
from app.security.injection import UNTRUSTED_NOTICE, wrap_untrusted

log = get_logger(__name__)

KINDS = ["lesson", "mistake", "best_practice", "troubleshooting", "operational", "experience"]
MAX_CHARS = 9000

SYSTEM = (
    "You extract organizational knowledge from a document. " + UNTRUSTED_NOTICE + "\n"
    "Return ONLY JSON: {\"items\":[{\"kind\":one of " + str(KINDS) + ",\"title\":short,"
    "\"statement\":one sentence in your own words,\"evidence_quote\":an EXACT verbatim quote (<=300 chars) "
    "from the document that supports it}]}. Only include knowledge explicitly supported by the text. "
    "Do not invent facts. At most 15 items."
)


def quote_in_source(quote: str, source: str) -> bool:
    q = norm_match(quote)
    return len(q) >= 12 and q in norm_match(source)


@dataclass
class VerifiedItem:
    item: TacitItem
    origin: str  # ai_supported | ai_interpretation


async def extract_tacit_llm(gateway: LLMGateway, text: str, filename: str) -> list[VerifiedItem]:
    out: list[VerifiedItem] = []
    window = text[:MAX_CHARS]
    try:
        data = await gateway.complete_json([
            Message("system", SYSTEM),
            Message("user", f"Document name: {filename}\n\n{wrap_untrusted(window, source_id='doc')}"),
        ], temperature=0.0, max_tokens=1500)
    except LLMError as e:
        log.warning("LLM tacit extraction skipped: %s", e.message)
        return out
    items = data.get("items", []) if isinstance(data, dict) else data
    for raw in items if isinstance(items, list) else []:
        if not isinstance(raw, dict):
            continue
        kind, statement = str(raw.get("kind", "")), str(raw.get("statement", "")).strip()
        quote = str(raw.get("evidence_quote", "")).strip()
        if kind not in KINDS or len(statement) < 10:
            continue
        origin = "ai_supported" if quote_in_source(quote, window) else "ai_interpretation"
        out.append(VerifiedItem(TacitItem(kind, str(raw.get("title") or statement)[:200], statement,
                                          quote if origin == "ai_supported" else "", None), origin))
    return out
