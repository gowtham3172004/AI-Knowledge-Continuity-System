"""Text normalisation used to compare quotes/gold phrases against source text."""
from __future__ import annotations

import re

_EMPH = re.compile(r"[*_`]")
_LINE_MARK = re.compile(r"(?m)^\s*(?:#{1,6}\s+|>+\s*|[-•*]\s+)")
_WS = re.compile(r"\s+")


def norm_match(s: str) -> str:
    """Lower-case, strip markdown emphasis / heading / bullet markers, collapse whitespace."""
    return _WS.sub(" ", _LINE_MARK.sub("", _EMPH.sub("", s))).strip().lower()
