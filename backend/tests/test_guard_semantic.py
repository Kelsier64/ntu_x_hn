from datetime import datetime, timezone

import pytest

from app.guard import compute_semantic_level
from app.schemas import ConversationMessage, Evidence, SemanticResult

QUOTE = "保證獲利"
MESSAGE = ConversationMessage(id="m1", role="customer", text=f"對方說{QUOTE}", at=datetime(2026, 12, 2, tzinfo=timezone.utc))


def evidence(**updates):
    fields = dict(message_id="m1", speaker="quoted_other", quote=QUOTE, feature="guaranteed_profit",
                  timeframe="current", relates_to_current_payment="yes")
    return Evidence(**(fields | updates))


def result(*items, **kwargs):
    return SemanticResult(scam_type="investment", evidence=list(items), llm_level="high", **kwargs)


@pytest.mark.parametrize("updates", [{"message_id": "absent"}, {"quote": "保證倍增"}, {"quote": ""}])
def test_guard_semantic_quote_must_appear_in_the_specified_message(updates):
    assert compute_semantic_level(result(evidence(**updates)), [MESSAGE]) == ("unavailable", [], None)


@pytest.mark.parametrize("updates", [
    {"negated": True}, {"timeframe": "past"}, {"timeframe": "hypothetical"},
    {"relates_to_current_payment": "no"}, {"negated": True, "timeframe": "unclear"},
])
def test_guard_semantic_negated_past_hypothetical_or_unrelated_ignored(updates):
    assert compute_semantic_level(result(evidence(**updates)), [MESSAGE]) == ("unavailable", [], None)


@pytest.mark.parametrize("updates", [{"timeframe": "unclear"}, {"relates_to_current_payment": "unclear"}])
def test_guard_semantic_unclear_gives_a_follow_up(updates):
    follow_up = "您說的投資跟這筆轉帳有關嗎？"
    raw = result(evidence(**updates), suggested_question=follow_up)
    assert compute_semantic_level(raw, [MESSAGE]) == ("unavailable", [], follow_up)


@pytest.mark.parametrize("feature", ["pay_to_withdraw", "supervised_account", "remote_instruction", "secrecy"])
def test_guard_semantic_one_strong_feature_is_high(feature):
    strong = evidence(feature=feature)
    assert compute_semantic_level(result(strong), [MESSAGE]) == ("high", [strong], None)


def test_guard_semantic_counts_each_feature_once_and_ignores_llm_level():
    first = evidence()
    duplicate = evidence(quote="對方說保證獲利")
    second = evidence(feature="line_profit_screenshots")
    assert compute_semantic_level(result(first, duplicate), [MESSAGE]) == ("medium", [first], None)
    assert compute_semantic_level(result(first, duplicate, second), [MESSAGE]) == ("high", [first, second], None)


def test_guard_semantic_no_evidence_is_low_and_a_data_contradiction_can_be_medium():
    assert compute_semantic_level(result(), [MESSAGE]) == ("low", [], None)
    assert compute_semantic_level(result(), [MESSAGE], data_contradiction=True) == ("medium", [], None)
    assert compute_semantic_level(
        result(evidence(negated=True)), [MESSAGE], data_contradiction=True,
    ) == ("unavailable", [], None)


def test_guard_semantic_family_assistance_is_retained_without_risk_points():
    assistance = evidence(feature="family_assist")
    profit = evidence()
    assert compute_semantic_level(result(assistance), [MESSAGE]) == ("low", [assistance], None)
    assert compute_semantic_level(result(assistance, profit), [MESSAGE]) == ("medium", [assistance, profit], None)
