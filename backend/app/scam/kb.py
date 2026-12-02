"""Deterministic keyword lookup for the small synthetic scam knowledge base."""

import json
from pathlib import Path
from typing import TypedDict
from unicodedata import normalize


class Pattern(TypedDict):
    pattern_id: str
    type: str
    name: str
    signs: list[str]
    care_questions: list[str]


def _normalize(text: str) -> str:
    return "".join(normalize("NFKC", text).casefold().split())


_PATTERNS = json.loads(Path(__file__).with_name("patterns.json").read_text(encoding="utf-8"))["patterns"]


def search_scam_kb(query: str) -> list[Pattern]:
    term = _normalize(query)
    if not term:
        return []
    ranked = []
    for pattern in _PATTERNS:
        keys = {
            _normalize(value) for value in (pattern["pattern_id"], pattern["type"], pattern["name"], *pattern["keywords"])
        }
        score = max((len(key) for key in keys if key in term or term in key), default=0)
        if score:
            ranked.append((score, pattern))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return [Pattern(
        pattern_id=pattern["pattern_id"], type=pattern["type"], name=pattern["name"],
        signs=pattern["signs"].copy(), care_questions=pattern["care_questions"].copy(),
    ) for _, pattern in ranked]
