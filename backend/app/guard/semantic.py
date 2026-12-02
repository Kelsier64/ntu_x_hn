"""Validate LLM evidence against the supplied conversation."""

import json
from collections.abc import Iterator
from typing import Literal

from app.schemas import ConversationMessage, Evidence, SemanticResult

from .settings import RULES, STRONG_FEATURES

SemanticLevel = Literal["low", "medium", "high", "unavailable"]
UnscoredReason = Literal["negated", "unrelated", "past", "hypothetical"]
INFORMATIONAL_FEATURES = frozenset({"family_assist"})

# The R08 phrase extractor has no feature field. These map the quoted cues
# back to the same feature codes used by the questionnaire and semantic evidence.
COACHED_CUES = {
    "secrecy": (*RULES["strong_keywords"]["secrecy"], "不要告訴銀行"),
    "voluntary": ("我自願", "我完全自願", "是我自願"),
    "dont_ask": ("不要問", "不用問", "別再問"),
}


def _screenshot_text(message: ConversationMessage) -> str | None:
    try:
        value = json.loads(message.text)
    except ValueError:
        return None
    if isinstance(value, dict) and value.get("source") == "screenshot" and isinstance(value.get("text"), str):
        return value["text"]
    return None


def quote_matches(quote: str, message: ConversationMessage | None) -> bool:
    if message is None or not quote.strip():
        return False
    text = _screenshot_text(message) if message.role == "external" else message.text
    return text is not None and quote in text


def evidence_source(message: ConversationMessage | None, speaker: str | None = None) -> bool:
    if message is None:
        return False
    if message.role == "customer":
        return speaker != "screenshot"
    if message.role != "external" or speaker not in (None, "screenshot"):
        return False
    return _screenshot_text(message) is not None


def _validated_evidence(
    result: SemanticResult,
    conversation: list[ConversationMessage],
) -> Iterator[Evidence]:
    messages = {message.id: message for message in conversation}
    for evidence in result.evidence:
        message = messages.get(evidence.message_id)
        if (evidence.feature.strip() and evidence_source(message, evidence.speaker)
                and quote_matches(evidence.quote, message)):
            yield evidence


def _unscored_reason(evidence: Evidence) -> UnscoredReason | None:
    if evidence.negated:
        return "negated"
    if evidence.relates_to_current_payment == "no":
        return "unrelated"
    if evidence.timeframe in ("past", "hypothetical"):
        return evidence.timeframe
    return None


def unscored_evidence(
    result: SemanticResult,
    conversation: list[ConversationMessage],
) -> Iterator[tuple[Evidence, UnscoredReason]]:
    for evidence in _validated_evidence(result, conversation):
        if (reason := _unscored_reason(evidence)) is not None:
            yield evidence, reason


def compute_semantic_level(
    result: SemanticResult,
    conversation: list[ConversationMessage],
) -> tuple[SemanticLevel, list[Evidence], str | None]:
    kept: dict[str, Evidence] = {}
    has_valid_evidence = False
    needs_clarification = False
    for evidence in _validated_evidence(result, conversation):
        has_valid_evidence = True
        if _unscored_reason(evidence) is not None:
            continue
        if evidence.timeframe == "unclear" or evidence.relates_to_current_payment == "unclear":
            needs_clarification = True
            continue
        kept.setdefault(evidence.feature, evidence)

    question = None
    if needs_clarification:
        question = result.suggested_question.strip() or "您剛才提到的情況，跟這筆轉帳有關嗎？"
    scoring_features = kept.keys() - INFORMATIONAL_FEATURES
    if scoring_features & STRONG_FEATURES or len(scoring_features) >= 2:
        level = "high"
    elif result.evidence and not has_valid_evidence:
        level = "unavailable"
    elif scoring_features:
        level = "medium"
    else:
        level = "low"
    return level, list(kept.values()), question


def has_strong_keyword(conversation: list[ConversationMessage]) -> bool:
    return any(
        keyword in message.text
        for message in conversation if message.role == "customer"
        for keywords in RULES["strong_keywords"].values()
        for keyword in keywords
    )


def coached_quotes(
    result: SemanticResult, conversation: list[ConversationMessage]
) -> dict[str, str]:
    customer_messages = {message.id: message for message in conversation if message.role == "customer"}
    quotes: dict[str, str] = {}
    for phrase in result.coached_phrases:
        if quote_matches(phrase.quote, customer_messages.get(phrase.message_id)):
            for feature, cues in COACHED_CUES.items():
                if any(cue in phrase.quote for cue in cues):
                    quotes.setdefault(feature, phrase.quote)
    return quotes
