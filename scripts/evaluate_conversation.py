"""Measure how well your configured LLM drives the conversation (turn understanding, follow-ups, routing, gap policy).

    python scripts/evaluate_conversation.py                      # uses EMBEDDING_PROVIDER from env (default fastembed)
    python scripts/evaluate_conversation.py --embedding hash     # offline retrieval (lexical)
    python scripts/evaluate_conversation.py --out report.md

Needs a configured LLM provider (LLM_PROVIDER + keys/model). Runs against a throw-away database with the example
documents indexed; your real data is never touched. Exit code 1 if the act accuracy is below --min-act-accuracy.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--embedding", choices=["fastembed", "hash", "ollama", "gemini"], default=None)
    ap.add_argument("--dialogues", type=Path, default=ROOT / "examples" / "eval" / "conversations.json")
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--min-act-accuracy", type=float, default=0.85)
    args = ap.parse_args()

    from app.evaluation.conversation import load_dialogues, run_dialogues
    from app.evaluation.world import build_eval_world
    from app.services.qa import QAService

    svc, principal = await build_eval_world(args.embedding)
    if not svc.gateway.is_configured():
        print("No LLM configured (set LLM_PROVIDER plus GROQ_API_KEYS/GROQ_MODEL, GEMINI_API_KEY/GEMINI_MODEL or OLLAMA_*).")
        return 2
    print(f"LLM order: {svc.gateway.provider_order()} | embedding: {svc.embedder.name}")
    report = await run_dialogues(QAService.of(svc), principal, load_dialogues(args.dialogues))
    text = report.to_markdown()
    print(text)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
    acc = report.summary()["act_accuracy"] or 0.0
    return 0 if acc >= args.min_act_accuracy else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
