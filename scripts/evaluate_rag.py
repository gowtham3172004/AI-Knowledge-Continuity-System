"""Evaluate retrieval (and optionally end-to-end answers) on examples/eval/rag_eval.json.

Usage:
  python scripts/evaluate_rag.py                       # retrieval only, uses EMBEDDING_PROVIDER from env (default fastembed)
  python scripts/evaluate_rag.py --embedding hash      # deterministic, offline
  python scripts/evaluate_rag.py --answers --judge     # also run the full pipeline with the configured LLM (+ LLM judge)
  python scripts/evaluate_rag.py --out report.md

Everything runs in a throw-away temp directory; your real data is never touched.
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
    ap.add_argument("--answers", action="store_true", help="run the full QA pipeline (needs a configured LLM)")
    ap.add_argument("--judge", action="store_true", help="add an LLM faithfulness judge (needs --answers)")
    ap.add_argument("-k", type=int, default=5)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args()

    from app.evaluation.dataset import load_cases, validate_gold
    from app.evaluation.runner import evaluate_answers, evaluate_retrieval
    from app.evaluation.world import build_eval_world
    from app.retrieval.hybrid import HybridRetriever

    svc, principal = await build_eval_world(args.embedding)
    emb = svc.embedder
    cases = load_cases(ROOT / "examples" / "eval" / "rag_eval.json")
    problems = validate_gold(cases, ROOT / "examples" / "documents")
    if problems:
        print("Dataset problems:\n" + "\n".join(problems))
        return 2
    print(f"Embedding: {emb.name} ({emb.dim} dims) | documents indexed: {len(list((ROOT / 'examples' / 'documents').iterdir()))}")
    if args.answers:
        if not svc.gateway.is_configured():
            print("No LLM configured (set LLM_PROVIDER + keys). Aborting --answers.")
            return 2
        rep = await evaluate_answers(svc, principal, cases, k=args.k, use_llm_judge=args.judge)
    else:
        rep = evaluate_retrieval(HybridRetriever(emb, svc.vectors), principal.org_id, cases, k=args.k)
    text = rep.to_markdown()
    print(text)
    if args.out:
        args.out.write_text(text + "\n", encoding="utf-8")
        args.out.with_suffix(".json").write_text(rep.to_json(), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
