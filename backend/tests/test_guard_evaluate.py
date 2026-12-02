from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from app.cards.context import build_context
from app.core import bank, clock, db, seed
from app.guard import evaluate, find_merge_hold, proposal_version, select_questions
from app.schemas import (
    AddPayeeProposal, Answer, ConversationMessage, CustomerProfile, Event, Evidence,
    GuardContext, Hold, HoldRelease, PayeeFacts, Predeclaration, SemanticResult, TransferProposal,
)

NOW = datetime(2026, 12, 2, 12, tzinfo=timezone(timedelta(hours=8)))
PAYEE_KEY = "008:123456789"
PROPOSAL = TransferProposal(from_account_id="account", payee_id="payee", amount=40_000)
LARGE = PROPOSAL.model_copy(update={"amount": 500_000})


def context(*, payee=None, customer=None, **kwargs):
    fields = {
        "now": NOW,
        "stage": "propose",
        "customer": CustomerProfile(
            customer_id="customer", name="王小明", history_days=90, max_single_transfer=100_000,
            usual_daily_transfers=2, daily_limit=600_000,
        ).model_copy(update=customer or {}),
        "payee": PayeeFacts(
            payee_id="payee", payee_key=PAYEE_KEY, added_at=NOW - timedelta(days=60),
            effective_at=NOW - timedelta(days=59), verified_name="陳小華", holder_type="individual",
            prior_transfers=0,
        ).model_copy(update=payee or {}),
        "events": [],
    }
    return GuardContext(**(fields | kwargs))


def event(kind, hours_ago, **data):
    return Event(id=f"{kind}_{hours_ago}", customer_id="customer", type=kind,
                 at=NOW - timedelta(hours=hours_ago), data=data)


def hold(proposal=PROPOSAL, **kwargs):
    fields = {
        "id": "hold", "customer_id": "customer", "payee_key": PAYEE_KEY, "card_id": "card",
        "case_id": "case", "proposal_version": proposal_version(proposal), "reasons": [],
        "release_policy": "reevaluate", "created_at": NOW - timedelta(minutes=1),
        "earliest_reeval_at": NOW,
    }
    return Hold(**(fields | kwargs))


def points(decision, code):
    return sum(reason.points for reason in decision.reasons if reason.code.split(":")[0] == code)


def codes(decision):
    return {reason.code for reason in decision.reasons}


def with_semantic(quote, features, **kwargs):
    return {
        "conversation": [ConversationMessage(id="m", role="customer", text=quote, at=NOW)],
        "semantic": SemanticResult(
            scam_type="investment", llm_level="low",
            evidence=[Evidence(
                message_id="m", speaker="customer", quote=quote, feature=feature,
                timeframe="current", relates_to_current_payment="yes",
            ) for feature in features],
            **kwargs,
        ),
        "semantic_status": "sufficient",
    }


def test_guard_r01_at_72_hours_then_expires():
    recent = NOW - timedelta(hours=72)
    assert points(evaluate(PROPOSAL, context(payee={"added_at": recent})), "R01") == 20
    assert points(evaluate(PROPOSAL, context(payee={"added_at": recent - timedelta(seconds=1)})), "R01") == 0


@pytest.mark.parametrize(("history_days", "amount", "already_sent", "expected"), [
    (90, 300_001, 0, 20), (90, 300_000, 0, 0), (90, 100_000, 200_001, 20),
    (29, 150_001, 0, 20), (29, 150_000, 0, 0), (30, 150_001, 0, 0),
])
def test_guard_r02_uses_single_or_rolling_sum_and_short_history_baseline(history_days, amount, already_sent, expected):
    proposal = PROPOSAL.model_copy(update={"amount": amount})
    assert points(evaluate(proposal, context(
        customer={"history_days": history_days}, transfers_to_payee_24h=already_sent,
    )), "R02") == expected


def test_guard_r02_excludes_the_rolling_window_from_the_historical_maximum():
    customer, account, payee = seed.ELDER_CUSTOMER_ID, seed.ELDER_ACCOUNT_ID, seed.LANDLORD_PAYEE_ID
    proposal = TransferProposal(from_account_id=account, payee_id=payee, amount=90_000)
    with closing(db.connect()) as conn:
        seed.reset(conn)
        now = clock.DEMO_START
        bank.change_daily_limit(conn, customer, account, 300_000, now - timedelta(days=2))
        assert points(evaluate(proposal, build_context(conn, customer, proposal, "propose", now=now)), "R02") == 0

        bank.transfer(conn, customer, account, payee, proposal.amount, now)
        for elapsed in (timedelta(hours=1), timedelta(hours=24)):
            second = build_context(conn, customer, proposal, "propose", now=now + elapsed)
            assert (second.customer.max_single_transfer, second.transfers_to_payee_24h) == (50_000, 90_000)
            assert points(evaluate(proposal, second), "R02") == 20
        after_boundary = build_context(
            conn, customer, proposal, "propose", now=now + timedelta(days=1, seconds=1),
        )

    assert (after_boundary.customer.max_single_transfer, after_boundary.transfers_to_payee_24h) == (90_000, 0)
    assert points(evaluate(proposal, after_boundary), "R02") == 0


def test_guard_r03_counts_add_and_transfer_to_the_same_payee_once():
    journey = [
        event("transfer", 1, payee_key=PAYEE_KEY, new_payee=True),
        event("payee_added", 2, payee_key=PAYEE_KEY),
    ]
    assert points(evaluate(PROPOSAL, context(events=journey)), "R03") == 0
    assert points(evaluate(PROPOSAL, context(events=journey + [event("limit_raised", 0.5)])), "R03") == 25
    assert points(evaluate(PROPOSAL, context(events=journey + [event(
        "transfer", 2.5, payee_key="008:other", new_payee=True,
    )])), "R03") == 25
    assert points(evaluate(PROPOSAL, context(events=journey + [event("limit_raised", 24.1)])), "R03") == 0
    assert points(evaluate(PROPOSAL, context(events=journey + [event(
        "transfer", 2.5, payee_key="008:established", new_payee=False,
    )])), "R03") == 0


def test_guard_r04_is_explicit_and_disables_every_negative_rule():
    facts = {
        "holder_type": "company", "institution": "測試車行", "prior_transfers": 2,
        "first_transfer_at": NOW - timedelta(days=32),
    }
    declared = [Predeclaration(payee_key=PAYEE_KEY, amount=40_000, declared_at=NOW - timedelta(days=2))]
    common = dict(recurring_payment_match=True, predeclarations=declared, stage="reevaluate",
                  open_holds=[hold()], questionnaire_complete=True)
    assert points(evaluate(PROPOSAL, context(payee=facts, **common)), "R04") == 0
    decision = evaluate(PROPOSAL, context(payee=facts | {"watchlist": "suspicious"}, **common))
    assert (decision.score, decision.release_policy) == (60, "teller_only")
    assert codes(decision).isdisjoint({"R09", "R10", "R13", "R14", "R16"})


def test_guard_r05_is_retired():
    assert "R05" not in codes(evaluate(LARGE, context()))


@pytest.mark.parametrize(("hour", "expected"), [(0, 5), (5, 5), (6, 0), (23, 0)])
def test_guard_r06_taipei_night_boundaries(hour, expected):
    now = NOW.replace(hour=hour).astimezone(timezone.utc)
    assert points(evaluate(PROPOSAL, context(now=now)), "R06") == expected


@pytest.mark.parametrize(("features", "level", "expected"), [
    ([], "low", 0), (["guaranteed_profit"], "medium", 15),
    (["guaranteed_profit", "line_profit_screenshots"], "high", 30),
])
def test_guard_r07_computed_semantic_level_scores(features, level, expected):
    decision = evaluate(PROPOSAL, context(**with_semantic("投資對話", features)))
    assert (decision.semantic_level, points(decision, "R07")) == (level, expected)
    if expected:
        assert decision.reasons[0].basis == "ai_inference"


def test_guard_reports_caller_supplied_semantic_model_version():
    semantic = with_semantic("請不要告訴家人", ["secrecy"], model_version="offline-fixture-v1")
    decision = evaluate(PROPOSAL, context(**semantic))
    blocked = evaluate(PROPOSAL, context(payee={"watchlist": "formal_alert"}, **semantic))
    assert decision.model_version == blocked.model_version == "offline-fixture-v1"
    assert evaluate(PROPOSAL, context()).model_version is None


def test_guard_r08_requires_verified_coached_phrase_and_bank_signal():
    quote = "我自願"
    semantic = with_semantic(quote, [], coached_phrases=[{"message_id": "m", "quote": quote}])
    assert points(evaluate(PROPOSAL, context(**semantic)), "R08") == 0
    assert points(evaluate(LARGE, context(**semantic)), "R08") == 15
    semantic["conversation"] = []
    assert points(evaluate(LARGE, context(**semantic)), "R08") == 0


@pytest.mark.parametrize(("days", "transfers", "expected"), [(30, 2, -15), (29, 2, 0), (30, 1, 0)])
def test_guard_r09_requires_established_relationship(days, transfers, expected):
    assert points(evaluate(PROPOSAL, context(payee={
        "first_transfer_at": NOW - timedelta(days=days), "prior_transfers": transfers,
    })), "R09") == expected


def test_guard_r10_uses_bank_recurring_payment_match():
    assert points(evaluate(PROPOSAL, context(recurring_payment_match=True)), "R10") == -20
    assert points(evaluate(PROPOSAL, context(recurring_payment_match=False)), "R10") == 0


@pytest.mark.parametrize(("option", "holder_type", "name", "expected"), [
    ("pay_company", "individual", "裝潢公司", 15), ("pay_company", "company", "裝潢公司", 0),
    ("pay_company", "institution", "測試大學", 0), ("family", "individual", "陳小華", 0),
    ("own_account", "self", "陳小華", 15), ("own_account", "self", "王小明", 0),
    ("own_account", "self", "", 0), (None, "individual", "陳小華", 0),
])
def test_guard_r11_verified_type_and_name_or_unverified(option, holder_type, name, expected):
    decision = evaluate(PROPOSAL, context(
        answers=[Answer(question_id="purpose", option_id=option, other_text="給兒子" if option is None else None)],
        payee={"holder_type": holder_type, "verified_name": name},
    ))
    assert points(decision, "R11") == expected


def test_guard_r11_counts_distinct_contradictions():
    decision = evaluate(PROPOSAL, context(answers=[
        Answer(question_id="purpose", option_id="pay_company"),
        Answer(question_id="relationship", option_id="myself"),
    ]))
    assert points(decision, "R11") == 30


@pytest.mark.parametrize(("option", "expected"), [
    ("remote_instruction", 25), ("no", 0), ("family_in_person", 0), ("family_remote", 0), ("unknown", 0),
])
def test_guard_r12_recognizes_only_scoring_options(option, expected):
    decision = evaluate(PROPOSAL, context(answers=[Answer(question_id="guidance", option_id=option)]))
    assert points(decision, "R12") == expected
    if expected:
        assert next(reason for reason in decision.reasons if reason.code == "R12").basis == "customer_statement"


def test_guard_r13_uses_verified_registry_match():
    assert points(evaluate(PROPOSAL, context(payee={"institution": "測試學校"})), "R13") == -20
    assert points(evaluate(PROPOSAL, context(payee={"holder_type": "institution"})), "R13") == 0


@pytest.mark.parametrize(("hours", "amount", "key", "expected"), [
    (24, 40_000, PAYEE_KEY, -15), (23, 40_000, PAYEE_KEY, 0),
    (25, 40_001, PAYEE_KEY, 0), (25, 40_000, "other", 0),
])
def test_guard_r14_matches_age_payee_and_amount(hours, amount, key, expected):
    predeclaration = Predeclaration(payee_key=key, amount=amount, declared_at=NOW - timedelta(hours=hours))
    assert points(evaluate(PROPOSAL, context(predeclarations=[predeclaration])), "R14") == expected


def test_guard_r15_includes_current_transfer_in_rolling_count():
    assert points(evaluate(PROPOSAL, context(transfers_count_24h=6)), "R15") == 10
    assert points(evaluate(PROPOSAL, context(transfers_count_24h=5)), "R15") == 0


@pytest.mark.parametrize(("stage", "policy", "complete", "new_events", "answer", "expected"), [
    ("reevaluate", "reevaluate", True, False, None, -20),
    ("confirm", "reevaluate", True, False, None, 0),
    ("reevaluate", "teller_only", True, False, None, 0),
    ("reevaluate", "reevaluate", False, False, None, 0),
    ("reevaluate", "reevaluate", True, True, None, 0),
    ("reevaluate", "reevaluate", True, False, ("purpose", "pay_company"), 0),
    ("reevaluate", "reevaluate", True, False, ("guidance", "remote_instruction"), 0),
])
def test_guard_r16_requires_eligible_hold_and_clean_completed_questionnaire(
    stage, policy, complete, new_events, answer, expected,
):
    decision = evaluate(PROPOSAL, context(
        stage=stage, open_holds=[hold(release_policy=policy)], questionnaire_complete=complete,
        new_suspicious_events_since_hold=new_events,
        answers=[Answer(question_id=answer[0], option_id=answer[1])] if answer else [],
    ))
    assert points(decision, "R16") == expected
    if not expected:
        assert decision.decision == "cooldown"


def test_guard_negative_cap_keeps_total_and_reasons_consistent():
    decision = evaluate(PROPOSAL, context(payee={
        "prior_transfers": 2, "first_transfer_at": NOW - timedelta(days=45), "institution": "測試車行",
    }, recurring_payment_match=True))
    assert {"R09", "R10", "R13"} <= codes(decision)
    assert decision.score == sum(reason.points for reason in decision.reasons) == -30


def test_guard_dedup_keeps_highest_across_r07_r08_and_r12():
    quote = "不要告訴家人"
    decision = evaluate(LARGE, context(
        **with_semantic(quote, ["secrecy"], coached_phrases=[{"message_id": "m", "quote": quote}]),
        answers=[Answer(question_id="secrecy", option_id="yes")],
    ))
    assert (points(decision, "R07"), points(decision, "R08"), points(decision, "R12")) == (30, 0, 0)
    assert decision.score == 50


def test_guard_dedup_keeps_independent_features_and_the_higher_questionnaire_score():
    decision = evaluate(PROPOSAL, context(
        **with_semantic("看看群組，他說會賺錢", ["guaranteed_profit", "line_profit_screenshots"]),
        answers=[Answer(question_id="investment_profit", option_id="yes")],
    ))
    assert (points(decision, "R07"), points(decision, "R12")) == (15, 20)
    assert (decision.semantic_level, decision.release_policy) == ("high", "teller_only")


@pytest.mark.parametrize(("payee_facts", "transferred_today", "expected"), [
    ({"watchlist": "formal_alert"}, 0, "L1:formal_alert"),
    ({"effective_at": NOW + timedelta(seconds=1)}, 0, "L1:payee_not_effective"),
    ({}, 560_001, "L1:daily_limit"),
])
def test_guard_layer_one_blocks(payee_facts, transferred_today, expected):
    decision = evaluate(PROPOSAL, context(payee=payee_facts, transferred_today=transferred_today))
    assert (decision.decision, decision.layer, decision.score, codes(decision)) == ("blocked", 1, 0, {expected})


def test_guard_layer_one_allows_at_daily_limit_and_at_effective_time():
    decision = evaluate(PROPOSAL, context(payee={"effective_at": NOW}, transferred_today=560_000))
    assert decision.decision == "allow"


def test_guard_layer_one_requires_payee_facts_for_the_proposed_payee():
    assert codes(evaluate(PROPOSAL, context(payee={"payee_id": "wrong"}))) == {"L1:payee_unverified"}
    assert codes(evaluate(PROPOSAL, context().model_copy(update={"payee": None}))) == {"L1:payee_unverified"}
    assert evaluate(AddPayeeProposal(bank_code="008", account_no="123", nickname="公司"), context()).decision == "allow"


@pytest.mark.parametrize("policy", ["reevaluate", "teller_only"])
def test_guard_inherits_hold_by_payee_key_even_after_transaction_cancelled(policy):
    proposed = PROPOSAL.model_copy(update={"payee_id": "readded"})
    context_ = context(payee={"payee_id": "readded"}, open_holds=[
        hold(release_policy=policy, transaction_cancelled=True),
    ])
    decision = evaluate(proposed, context_)
    assert (decision.decision, decision.layer, decision.release_policy) == ("cooldown", 2, policy)
    assert "L2:open_hold" in codes(decision)


def test_guard_merges_recent_payee_into_other_teller_hold():
    prior = [hold(payee_key="other", release_policy="teller_only", status="escalated")]
    recent = evaluate(PROPOSAL, context(payee={"added_at": NOW - timedelta(hours=72)}, open_holds=prior))
    old = evaluate(PROPOSAL, context(open_holds=prior))
    assert (recent.decision, recent.layer, recent.release_policy) == ("cooldown", 2, "teller_only")
    assert "L2:merged_hold" in codes(recent)
    assert old.decision == "allow"


def test_guard_merge_target_uses_oldest_eligible_case():
    earliest = hold(id="earlier", payee_key="another", release_policy="teller_only", case_id="earlier_case",
                    created_at=NOW - timedelta(hours=1))
    latest = hold(payee_key="other", release_policy="teller_only")
    unrelated = earliest.model_copy(update={"customer_id": "unrelated", "created_at": NOW - timedelta(hours=2)})
    facts = {"added_at": NOW - timedelta(hours=1)}
    ctx = context(payee=facts, open_holds=[latest, unrelated, earliest])
    assert find_merge_hold(PROPOSAL, ctx).case_id == "earlier_case"
    assert find_merge_hold(PROPOSAL, context(payee=facts | {"watchlist": "formal_alert"}, open_holds=[earliest])) is None


def test_guard_explicit_cue_below_30_still_holds():
    decision = evaluate(PROPOSAL, context(answers=[Answer(question_id="police_contact", option_id="yes")]))
    assert (decision.score, decision.decision, decision.layer, decision.release_policy) == (10, "cooldown", 2, "teller_only")


def test_guard_degradation_from_step_up_and_background_question():
    recent = {"added_at": NOW - timedelta(hours=2)}
    normal = evaluate(LARGE, context(payee=recent, semantic_status="no_context"))
    failed = evaluate(LARGE, context(payee=recent, semantic_status="failed"))
    assert (normal.decision, normal.score, normal.background_question) == ("step_up", 40, True)
    assert (failed.decision, failed.score, failed.release_policy) == ("cooldown", 40, "reevaluate")
    assert failed.semantic_level == "unavailable"
    assert not failed.background_question
    assert evaluate(PROPOSAL, context(payee=recent, semantic_status="failed")).decision == "allow"
    assert not evaluate(LARGE, context(payee=recent | {"prior_transfers": 1})).background_question


def test_guard_failed_semantics_with_strong_keyword_starts_reevaluation_hold_below_30():
    message = ConversationMessage(id="m", role="customer", text="他說要先繳保證金才能出金", at=NOW)
    decision = evaluate(PROPOSAL, context(semantic_status="failed", conversation=[message]))
    assert (decision.score, decision.decision, decision.release_policy) == (0, "cooldown", "reevaluate")
    assert (decision.semantic_level, codes(decision)) == ("unavailable", {"L3:keyword_fallback"})
    external = message.model_copy(update={"role": "external"})
    assert evaluate(PROPOSAL, context(semantic_status="failed", conversation=[external])).decision == "allow"


def test_guard_score_can_raise_explicit_cue_to_reject():
    decision = evaluate(LARGE, context(payee={"watchlist": "suspicious"}, transfers_count_24h=7))
    assert (decision.score, decision.decision, decision.layer, decision.release_policy) == (90, "reject", 3, "teller_only")


@pytest.fixture
def demo():
    return context(
        payee={"added_at": NOW - timedelta(hours=25), "effective_at": NOW - timedelta(hours=1)},
        events=[event("payee_added", 25, payee_key=PAYEE_KEY), event("limit_raised", 1)],
        **with_semantic("這是付款。", []),
    )


def test_guard_demo_scam_starts_at_65(demo):
    decision = evaluate(LARGE, demo)
    assert (decision.score, decision.decision, decision.release_policy) == (65, "cooldown", "reevaluate")
    assert codes(decision) == {"R01", "R02", "R03"}


def test_guard_demo_scam_company_claim_is_80_and_teller_only(demo):
    decision = evaluate(LARGE, demo.model_copy(update={
        "open_holds": [hold(LARGE, created_at=NOW)],
        "answers": [Answer(question_id="purpose", option_id="pay_company")],
    }))
    assert (decision.score, decision.decision, decision.release_policy) == (80, "cooldown", "teller_only")
    assert (points(decision, "R11"), decision.semantic_level, points(decision, "R08")) == (15, "low", 0)
    assert "R11:relation_unverified" in codes(decision)


def test_guard_demo_car_starts_at_65(demo):
    car = LARGE.model_copy(update={"purpose": "購買二手車"})
    decision = evaluate(car, demo)
    assert (decision.score, decision.decision, decision.release_policy) == (65, "cooldown", "reevaluate")


def test_guard_demo_car_reevaluation_freezes_windows_and_reaches_45(demo):
    car = LARGE.model_copy(update={"purpose": "購買二手車"})
    reevaluate_at = NOW + timedelta(hours=73)
    decision = evaluate(car, demo.model_copy(update={
        "stage": "reevaluate", "now": reevaluate_at,
        "open_holds": [hold(car, created_at=NOW, earliest_reeval_at=NOW + timedelta(minutes=1))],
        "answers": [Answer(question_id="purpose", option_id="private_purchase")],
        "questionnaire_complete": True,
    }))
    assert (decision.score, decision.decision, decision.release_policy) == (45, "step_up", None)
    assert codes(decision) == {"R01", "R02", "R03", "R16"}


def released_context(demo):
    pending = hold(LARGE, release_policy="teller_only")
    release = HoldRelease(
        released_at=NOW - timedelta(seconds=30), by="teller", reason="已核實",
        verified_reasons=["R01", "R02", "R03", "R04", "R07:high", "R11", "R12"],
        proposal_version=proposal_version(LARGE), expires_at=NOW + timedelta(hours=3),
    )
    return demo.model_copy(update={
        "stage": "confirm", "open_holds": [pending], "release": release,
        "answers": [Answer(question_id="purpose", option_id="pay_company", answered_at=pending.created_at)],
        "payee": demo.payee.model_copy(update={"watchlist": "suspicious", "watchlist_updated_at": pending.created_at}),
    })


def test_guard_release_verified_reasons_do_not_rehold(demo):
    decision = evaluate(LARGE, released_context(demo))
    assert (decision.decision, decision.score, decision.release_policy) == ("allow", 0, None)


def test_guard_release_accepts_a_verified_reason_subtype(demo):
    ctx = released_context(demo)
    ctx.answers[0].answered_at = None
    ctx.release.verified_reasons.remove("R11")
    ctx.release.verified_reasons.append("R11:relation_unverified")
    assert evaluate(LARGE, ctx).decision == "allow"


def test_guard_release_without_event_uses_release_time_even_for_unverified_old_evidence(demo):
    ctx = released_context(demo)
    ctx.release.verified_reasons = []
    decision = evaluate(LARGE, ctx)
    assert (decision.decision, decision.score) == ("allow", 0)


def test_guard_release_formal_alert_added_after_release_still_blocks(demo):
    ctx = released_context(demo)
    ctx.payee.watchlist = "formal_alert"
    ctx.payee.watchlist_updated_at = NOW
    decision = evaluate(LARGE, ctx)
    assert (decision.decision, decision.layer, codes(decision)) == ("blocked", 1, {"L1:formal_alert"})


def test_guard_release_still_checks_effective_time_and_daily_limit(demo):
    ctx = released_context(demo)
    ctx.payee.effective_at = NOW + timedelta(seconds=5)
    ctx.transferred_today = 101_000
    assert codes(evaluate(LARGE, ctx)) == {"L1:payee_not_effective", "L1:daily_limit"}


@pytest.mark.parametrize("change", [
    {"used": True}, {"expires_at": NOW}, {"released_at": NOW + timedelta(seconds=1)},
    {"proposal_version": proposal_version(PROPOSAL)},
])
def test_guard_release_rejects_used_expired_and_mismatched_authorization(demo, change):
    ctx = released_context(demo)
    ctx.release = ctx.release.model_copy(update=change)
    decision = evaluate(LARGE, ctx)
    assert "L2:open_hold" in codes(decision)
    assert decision.release_policy == "teller_only"


@pytest.mark.parametrize(("seconds_after_release", "expected"), [(-1, 0), (0, 0), (1, 60)])
def test_guard_release_rechecks_suspicious_list_changes_after_cutoff(demo, seconds_after_release, expected):
    ctx = released_context(demo)
    ctx.payee.watchlist_updated_at = ctx.release.released_at + timedelta(seconds=seconds_after_release)
    decision = evaluate(LARGE, ctx)
    assert points(decision, "R04") == expected
    assert decision.release_policy == ("teller_only" if expected else None)


@pytest.mark.parametrize(("question_id", "option_id", "code", "risk_points"), [
    ("purpose", "pay_company", "R11", 15),
    ("guidance", "remote_instruction", "R12", 25),
])
@pytest.mark.parametrize("seconds_after_release", [-1, 0, 1])
def test_guard_release_rescores_new_answers_even_for_verified_codes(
    demo, question_id, option_id, code, risk_points, seconds_after_release,
):
    ctx = released_context(demo)
    ctx.answers = [Answer(
        question_id=question_id, option_id=option_id,
        answered_at=ctx.release.released_at + timedelta(seconds=seconds_after_release),
    )]
    decision = evaluate(LARGE, ctx)
    expected = risk_points if seconds_after_release > 0 else 0
    assert points(decision, code) == expected
    assert decision.release_policy == ("teller_only" if expected else None)


def test_guard_release_only_suppresses_verified_undated_signals(demo):
    ctx = released_context(demo)
    ctx.payee.watchlist_updated_at = None
    ctx.answers[0].answered_at = None
    ctx.answers.append(Answer(question_id="guidance", option_id="remote_instruction"))
    assert evaluate(LARGE, ctx).decision == "allow"
    ctx.release.verified_reasons = []
    decision = evaluate(LARGE, ctx)
    assert (points(decision, "R04"), points(decision, "R11"), points(decision, "R12")) == (60, 15, 25)


def test_guard_release_keeps_latest_dated_answer_per_question(demo):
    ctx = released_context(demo)
    ctx.answers = [
        Answer(question_id="guidance", option_id="remote_instruction", answered_at=NOW),
        Answer(question_id="guidance", option_id="no", answered_at=NOW - timedelta(seconds=1)),
        Answer(question_id="guidance", option_id="no"),
        Answer(question_id="guidance", option_id="no", answered_at=NOW + timedelta(seconds=1)),
    ]
    assert points(evaluate(LARGE, ctx), "R12") == 25


def test_guard_release_filters_old_evidence_but_new_evidence_can_rehold(demo):
    ctx = released_context(demo)
    ctx.events.append(event(
        "hold_released", 0, hold_id=ctx.open_holds[0].id, proposal_version=ctx.release.proposal_version,
    ))
    scoped = with_semantic("不要告訴家人", ["secrecy"])
    message = scoped["conversation"][0]
    old = ctx.model_copy(update=scoped | {
        "conversation": [message.model_copy(update={"at": NOW - timedelta(minutes=2)})],
    })
    assert evaluate(LARGE, old).decision == "allow"
    new = ctx.model_copy(update=scoped)
    decision = evaluate(LARGE, new)
    assert (decision.decision, decision.release_policy, decision.score) == ("cooldown", "teller_only", 30)


def test_guard_release_new_journey_can_rehold_even_when_same_codes_verified(demo):
    ctx = released_context(demo)
    ctx.payee.added_at = NOW - timedelta(seconds=10)
    ctx.recurring_payment_match = True
    ctx.events.extend([event("limit_raised", 0), event("transfer", 0, payee_key=PAYEE_KEY, amount=100)])
    decision = evaluate(LARGE, ctx)
    assert (decision.decision, decision.release_policy, decision.score) == ("cooldown", "reevaluate", 65)


def test_guard_release_cannot_clear_another_hold_for_same_payee(demo):
    ctx = released_context(demo)
    ctx.open_holds.append(hold(id="another", release_policy="reevaluate"))
    decision = evaluate(LARGE, ctx)
    assert (decision.decision, decision.release_policy, decision.score) == ("cooldown", "reevaluate", 0)


def test_guard_release_cannot_clear_later_hold_with_same_proposal_version(demo):
    ctx = released_context(demo)
    ctx.open_holds = [hold(LARGE, created_at=NOW, release_policy="teller_only")]
    decision = evaluate(LARGE, ctx)
    assert (decision.decision, decision.release_policy, decision.score) == ("cooldown", "teller_only", 0)


@pytest.mark.parametrize(("scam_type", "expected"), [
    ("investment", ["investment_profit", "investment_group", "investment_withdrawal"]),
    ("fake_police", ["police_contact", "police_supervision"]),
    ("romance", ["romance_meeting", "romance_emergency"]),
    ("installment", ["installment_call"]),
    ("none", ["guidance", "secrecy"]),
])
def test_guard_question_bank_orders_generic_typed_questions_and_options(demo, scam_type, expected):
    demo.semantic.scam_type = scam_type
    questions = select_questions(evaluate(LARGE, demo), demo)
    assert [question.id for question in questions] == ["purpose", "relationship", *expected]
    assert [option.id for option in questions[0].options][:3] == ["pay_company", "own_account", "family"]
    assert all(question.allow_other for question in questions)
    if scam_type == "none":
        assert [option.id for option in questions[2].options] == [
            "no", "family_in_person", "family_remote", "remote_instruction",
        ]
    elif scam_type != "romance":
        assert [option.id for option in questions[2].options] == ["no", "yes", "unsure"]
