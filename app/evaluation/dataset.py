"""Evaluation dataset loading and validation."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class EvalCase:
    id: str
    question: str
    answerable: bool = True
    docs: list[str] = field(default_factory=list)      # documents that contain the answer
    gold: list[str] = field(default_factory=list)      # verbatim evidence phrases
    keywords: list[str] = field(default_factory=list)  # words a correct answer should contain


def load_cases(path: Path) -> list[EvalCase]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    cases = []
    for c in raw["cases"]:
        cases.append(EvalCase(id=c["id"], question=c["question"], answerable=c.get("answerable", True),
                              docs=c.get("docs", []), gold=c.get("gold", []), keywords=c.get("keywords", [])))
    return cases


def validate_gold(cases: list[EvalCase], documents_dir: Path) -> list[str]:
    """Return problems: gold phrases that do not occur verbatim in their documents."""
    problems = []
    for c in cases:
        if not c.answerable:
            continue
        for g in c.gold:
            if not any(g.lower() in " ".join((documents_dir / d).read_text(encoding="utf-8").split()).lower()
                       for d in c.docs):
                problems.append(f"{c.id}: gold phrase not found: {g!r}")
    return problems
