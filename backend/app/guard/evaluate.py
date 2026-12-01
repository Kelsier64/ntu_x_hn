"""Evaluate hard limits, holds and fraud signals from a GuardContext."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from typing import Literal

from app.schemas import (
    ConversationMessage, Decision, Event, Evidence, GuardContext, GuardDecision,
    Hold, HoldRelease, PayeeFacts, Proposal, ReasonItem, TransferProposal,
)

from .questions import score_answers
from .semantic import INFORMATIONAL_FEATURES, SemanticLevel, coached_quotes, compute_semantic_level, has_strong_keyword
from .settings import LIMITS, RULES, SCORES, STRONG_FEATURES, THRESHOLDS, WINDOWS

ReleasePolicy = Literal["reevaluate", "teller_only"]
TAIPEI = timezone(timedelta(hours=8))
NEW_PAYEE_WINDOW = timedelta(hours=WINDOWS["new_payee_hours"])
JOURNEY_WINDOW = timedelta(hours=WINDOWS["journey_hours"])

RULE_TEXT = {
    "R01": "這個收款帳戶是在最近三天內新增的。",
    "R02": "單筆或一天內轉給這個帳戶的累計金額，高於您的歷史轉帳基準。",
    "R03": "一天內調高了限額並涉及新收款帳戶，或涉及兩個以上的新收款帳戶。",
    "R04": "這個收款帳戶在銀行的可疑情資名單上，需要行員核實。",
    "R06": "目前是深夜時段，銀行會再確認這筆轉帳。",
    "R08": "您的訊息出現可能有人事先教您怎麼回答的話，需要再確認。",
    "R09": "銀行查到您與這個收款帳戶有持續往來紀錄。",
    "R10": "銀行查到這筆款項和您過去的定期付款相符。",
    "R13": "銀行已確認這個收款帳戶登記在機構帳戶名冊上。",
    "R14": "銀行查到您至少一天前就已報備相同的收款帳戶與金額。",
    "R15": "近一天的轉帳筆數高於您平常的轉帳頻率。",
    "R16": "您已答完問題，銀行也沒有在冷靜期內發現新的可疑操作。",
}


def proposal_version(proposal: Proposal) -> str:
    """Hash normalized proposal content for cards, holds, and teller releases."""
    content = json.dumps(proposal.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(content.encode("utf-8")).hexdigest()


def _rule(code: str) -> ReasonItem:
    return ReasonItem(code=code, points=SCORES[code], text=RULE_TEXT[code], basis="bank_verified")


def _bank_reason(code: str, text: str) -> ReasonItem:
    return ReasonItem(code=code, text=text, basis="bank_verified")


def _output(
    ctx: GuardContext,
    decision: Decision,
    layer: Literal[1, 2, 3],
    score: int,
    reasons: list[ReasonItem],
    *,
    policy: ReleasePolicy | None = None,
    background: bool = False,
    semantic_level: SemanticLevel | None = None,
    question: str | None = None,
) -> GuardDecision:
    return GuardDecision(
        decision=decision, layer=layer, score=score, reasons=reasons,
        release_policy=policy, background_question=background, follow_up_question=question,
        semantic_status=ctx.semantic_status, semantic_level=semantic_level,
        rules_version=RULES["rules_version"],
    )


def _hard_blocks(proposal: TransferProposal, ctx: GuardContext, payee: PayeeFacts | None) -> list[ReasonItem]:
    reasons = []
    if payee is None or payee.payee_id != proposal.payee_id:
        reasons.append(_bank_reason("L1:payee_unverified", "銀行目前無法核實這筆轉帳的收款帳戶。"))
    else:
        if payee.watchlist == "formal_alert":
            reasons.append(_bank_reason("L1:formal_alert", "這個收款帳戶是正式警示帳戶，無法轉帳。"))
        if payee.effective_at > ctx.now:
            reasons.append(_bank_reason("L1:payee_not_effective", "這個約定收款帳戶尚未生效。"))
    if proposal.amount + ctx.transferred_today > ctx.customer.daily_limit:
        reasons.append(_bank_reason("L1:daily_limit", "這筆金額加上今天已轉的金額，超過您的每日限額。"))
    return reasons


@dataclass(frozen=True)
class ReleaseScope:
    release: HoldRelease | None = None
    at: datetime | None = None
    hold_id: str | None = None

    def after(self, at: datetime) -> bool:
        return self.at is None or at > self.at

    def covers_undated(self, code: str) -> bool:
        if self.release is None:
            return False
        return code in self.release.verified_reasons or code.split(":")[0] in self.release.verified_reasons


def _release_scope(ctx: GuardContext, version: str, holds: list[Hold], events: list[Event]) -> ReleaseScope:
    release = ctx.release
    if release is None or release.used or release.expires_at <= ctx.now or release.proposal_version != version:
        return ReleaseScope()

    matching_holds = [hold for hold in holds if hold.proposal_version == version]
    attached_ids = {hold.id for hold in matching_holds if hold.release == release}
    matching_ids = {hold.id for hold in matching_holds}
    # Use a bank-recorded release event when present. Expiry may be customized
    # and cannot establish when the teller authorized this transaction.
    recorded = max((
        event for event in events
        if event.type == "hold_released" and event.at < release.expires_at
        and (_event_id(event, "hold_id") in (attached_ids or matching_ids)
             or event.data.get("proposal_version") == version)
    ), key=lambda event: event.at, default=None)
    recorded_id = _event_id(recorded, "hold_id") if recorded else None
    hold_id = next(iter(attached_ids)) if len(attached_ids) == 1 else None
    if hold_id is None and recorded_id in matching_ids:
        hold_id = recorded_id
    if hold_id is None and len(matching_holds) == 1:
        hold_id = matching_holds[0].id
    return ReleaseScope(release, recorded.at if recorded else None, hold_id)


def _recent(at: datetime, as_of: datetime, window: timedelta) -> bool:
    return as_of - window <= at <= as_of


def _event_id(event: Event, field: str) -> str | None:
    value = event.data.get(field)
    return value if isinstance(value, str) and value else None


def _merge_hold(payee: PayeeFacts, now: datetime, holds: list[Hold], release: ReleaseScope) -> Hold | None:
    if not _recent(payee.added_at, now, NEW_PAYEE_WINDOW):
        return None
    candidates = [
        hold for hold in holds
        if hold.release_policy == "teller_only" and hold.payee_key != payee.payee_key and hold.id != release.hold_id
    ]
    return min(candidates, key=lambda hold: (hold.created_at, hold.id), default=None)


def _hold_constraints(
    ctx: GuardContext, payee: PayeeFacts, holds: list[Hold], version: str, release: ReleaseScope,
) -> tuple[Hold | None, list[tuple[ReleasePolicy, ReasonItem]]]:
    same_payee = [hold for hold in holds if hold.payee_key == payee.payee_key and hold.id != release.hold_id]
    reevaluation = None
    if ctx.stage == "reevaluate":
        reevaluation = min(
            (hold for hold in same_payee if hold.proposal_version == version),
            key=lambda hold: (hold.release_policy != "teller_only", hold.created_at, hold.id),
            default=None,
        )

    constraints = []
    for hold in same_payee:
        if hold != reevaluation or not _can_reevaluate(hold, ctx):
            constraints.append((
                hold.release_policy,
                _bank_reason("L2:open_hold", "這個收款帳戶已有尚未解除的暫緩紀錄。"),
            ))
    if _merge_hold(payee, ctx.now, holds, release):
        constraints.append((
            "teller_only",
            _bank_reason("L2:merged_hold", "目前已有一筆轉帳需要行員核實，這筆轉給新帳戶的款項會一併處理。"),
        ))
    return reevaluation, constraints


def _can_reevaluate(hold: Hold, ctx: GuardContext) -> bool:
    return (
        hold.release_policy == "reevaluate"
        and hold.status == "open"
        and (hold.earliest_reeval_at is None or ctx.now >= hold.earliest_reeval_at)
        and ctx.questionnaire_complete
        and not ctx.new_suspicious_events_since_hold
    )


def _journey_hit(payee: PayeeFacts, as_of: datetime, events: list[Event], release: ReleaseScope) -> bool:
    recent = [event for event in events if _recent(event.at, as_of, JOURNEY_WINDOW)]
    new_payee_keys = {
        payee_key for event in recent
        if (event.type == "payee_added" or (event.type == "transfer" and event.data.get("new_payee") is True))
        and (payee_key := _event_id(event, "payee_key"))
    }
    first_transfer = payee.prior_transfers == 0 or (
        payee.first_transfer_at is not None and payee.first_transfer_at >= as_of
    )
    # The unexecuted transfer counts as a class during a normal evaluation.
    # After release it is already covered, unless this payee was newly added.
    new_payee = first_transfer or _recent(payee.added_at, as_of, NEW_PAYEE_WINDOW)
    if new_payee and payee.added_at <= as_of and (
        release.release is None or (release.at is not None and release.after(payee.added_at))
    ):
        new_payee_keys.add(payee.payee_key)
    # PayeeFacts can be present before the caller's event feed includes its add event.
    if _recent(payee.added_at, as_of, JOURNEY_WINDOW) and release.after(payee.added_at):
        new_payee_keys.add(payee.payee_key)
    limit_raised = any(event.type == "limit_raised" for event in recent)
    return len(new_payee_keys) + limit_raised >= 2


def _night(at: datetime) -> bool:
    hour = at.astimezone(TAIPEI).hour
    return WINDOWS["night_start_hour"] <= hour < WINDOWS["night_end_hour"]


def _bank_signals(
    proposal: TransferProposal, ctx: GuardContext, payee: PayeeFacts, as_of: datetime,
    events: list[Event], release: ReleaseScope,
) -> set[str]:
    hits = set()
    if (_recent(payee.added_at, as_of, NEW_PAYEE_WINDOW) and release.after(payee.added_at)
            and (release.at is not None or not release.covers_undated("R01"))):
        hits.add("R01")
    baseline = (
        LIMITS["short_history_baseline"] if ctx.customer.history_days < WINDOWS["history_days"]
        else ctx.customer.max_single_transfer
    )
    amount = proposal.amount + ctx.transfers_to_payee_24h
    count = ctx.transfers_count_24h + 1
    amount_is_new = count_is_new = release.release is None
    if release.at is not None:
        transfers = [event for event in events if event.type == "transfer" and _recent(event.at, ctx.now, JOURNEY_WINDOW)]
        same_payee = [event for event in transfers if event.data.get("payee_key") == payee.payee_key]
        amounts = [amount for event in same_payee if type(amount := event.data.get("amount")) is int and amount > 0]
        amount = proposal.amount + sum(amounts)
        count = len(transfers) + 1
        amount_is_new, count_is_new = bool(amounts), bool(transfers)
    elif release.release is not None:
        amount_is_new = not release.covers_undated("R02")
        count_is_new = not release.covers_undated("R15")
    if amount_is_new and amount > baseline * LIMITS["amount_multiplier"]:
        hits.add("R02")
    if (release.at is not None or not release.covers_undated("R03")) and _journey_hit(payee, as_of, events, release):
        hits.add("R03")
    if payee.watchlist == "suspicious" and not release.covers_undated("R04"):
        hits.add("R04")
    if _night(ctx.now) and (
        (release.at is None and not release.covers_undated("R06"))
        or (release.at is not None and not _night(release.at))
    ):
        hits.add("R06")
    if count_is_new and count > ctx.customer.usual_daily_transfers * LIMITS["frequency_multiplier"]:
        hits.add("R15")
    return hits


def _negative_signals(
    proposal: TransferProposal, ctx: GuardContext, payee: PayeeFacts,
    events: list[Event], release: ReleaseScope, clean_reevaluation: bool,
) -> set[str]:
    hits = set()
    if release.release is None:
        if (payee.prior_transfers >= LIMITS["established_transfers"] and payee.first_transfer_at
                and ctx.now - max(payee.added_at, payee.first_transfer_at) >= timedelta(days=WINDOWS["established_days"])):
            hits.add("R09")
        if payee.institution is not None:
            hits.add("R13")
    if any(
        event.type in {"transfer", "bill_paid"} and event.data.get("recurring") is True
        and event.data.get("payee_key") == payee.payee_key
        and isinstance(event.data.get("amount"), int) and event.data["amount"] > 0
        and abs(event.data["amount"] - proposal.amount) * 100
        <= event.data["amount"] * LIMITS["recurring_amount_tolerance_percent"]
        for event in events
    ):
        hits.add("R10")
    if any(
        item.payee_key == payee.payee_key and item.amount == proposal.amount
        and release.after(item.declared_at)
        and ctx.now - item.declared_at >= timedelta(hours=WINDOWS["predeclaration_hours"])
        for item in ctx.predeclarations
    ):
        hits.add("R14")
    if clean_reevaluation:
        hits.add("R16")
    return hits


def _semantic_signals(
    ctx: GuardContext, release: ReleaseScope, conversation: list[ConversationMessage],
) -> tuple[SemanticLevel | None, list[Evidence], str | None, dict[str, str]]:
    if ctx.semantic_status == "failed":
        return "unavailable", [], None, {}
    if ctx.semantic is None:
        return None, [], None, {}
    removed_ids = {message.id for message in ctx.conversation} - {message.id for message in conversation}
    result = ctx.semantic.model_copy(update={
        "evidence": [evidence for evidence in ctx.semantic.evidence if evidence.message_id not in removed_ids],
    })
    level, evidence, question = compute_semantic_level(result, conversation)
    evidence = [item for item in evidence if item.feature not in INFORMATIONAL_FEATURES]
    if release.at is None and release.covers_undated(f"R07:{level}"):
        evidence = []
    coached = coached_quotes(result, conversation) if release.at is not None or not release.covers_undated("R08") else {}
    return level, evidence, question, coached


def _semantic_points(evidence: list[Evidence]) -> int:
    if len(evidence) >= 2 or any(item.feature in STRONG_FEATURES for item in evidence):
        return SCORES["R07"]["high"]
    return SCORES["R07"]["medium"] if evidence else 0


def _score_features(
    evidence: list[Evidence], coached: dict[str, str], answers: dict[str, ReasonItem],
) -> tuple[list[Evidence], str | None, list[ReasonItem]]:
    """Assign each feature to the highest-scoring combination of rules."""
    best = (-1, 0, 0)
    kept_evidence, kept_quote, kept_answers = [], None, []
    for coach in (None, *coached):
        available = [item for item in evidence if item.feature != coach]
        ordinary = [item for item in available if item.feature not in STRONG_FEATURES]
        strong = [item for item in available if item.feature in STRONG_FEATURES]

        def answer_points(item: Evidence) -> int:
            reason = answers.get(item.feature)
            return reason.points if reason else 0

        ordinary.sort(key=answer_points)
        candidates = [ordinary[:size] for size in range(min(2, len(ordinary)) + 1)]
        if strong:
            candidates.append([min(strong, key=answer_points)])
        for candidate in candidates:
            occupied = {item.feature for item in candidate} | {coach}
            remaining = [reason for feature, reason in answers.items() if feature not in occupied]
            semantic = _semantic_points(candidate)
            coaching = SCORES["R08"] if coach is not None else 0
            rank = (semantic + coaching + sum(reason.points for reason in remaining), semantic, coaching)
            if rank > best:
                best = rank
                kept_evidence, kept_quote, kept_answers = candidate, coached.get(coach), remaining
    return kept_evidence, kept_quote, kept_answers


def _scoring_band(score: int, degraded_hold: bool) -> tuple[Decision, ReleasePolicy | None]:
    if score >= THRESHOLDS["reject"]:
        return "reject", "reevaluate"
    if score >= THRESHOLDS["cooldown"] or degraded_hold:
        return "cooldown", "reevaluate"
    return ("step_up" if score >= THRESHOLDS["step_up"] else "allow"), None


def _hold_inputs(ctx: GuardContext, version: str) -> tuple[list[Hold], list[Event], ReleaseScope]:
    holds = [
        hold for hold in ctx.open_holds
        if hold.customer_id == ctx.customer.customer_id and hold.status != "released" and hold.created_at <= ctx.now
    ]
    events = [event for event in ctx.events if event.customer_id == ctx.customer.customer_id and event.at <= ctx.now]
    release = _release_scope(ctx, version, holds, events)
    return holds, [event for event in events if release.after(event.at)], release


def find_merge_hold(proposal: Proposal, ctx: GuardContext) -> Hold | None:
    """Return the existing teller hold whose case should receive this transfer."""
    payee = ctx.payee
    if not isinstance(proposal, TransferProposal) or payee is None or _hard_blocks(proposal, ctx, payee):
        return None
    holds, _, release = _hold_inputs(ctx, proposal_version(proposal))
    return _merge_hold(payee, ctx.now, holds, release)


def evaluate(proposal: Proposal, ctx: GuardContext) -> GuardDecision:
    if not isinstance(proposal, TransferProposal):
        return _output(ctx, "allow", 3, 0, [])
    payee = ctx.payee
    blocks = _hard_blocks(proposal, ctx, payee)
    if blocks:
        return _output(ctx, "blocked", 1, 0, blocks)
    assert payee is not None

    version = proposal_version(proposal)
    holds, events, release = _hold_inputs(ctx, version)
    reevaluation, constraints = _hold_constraints(ctx, payee, holds, version, release)
    as_of = reevaluation.created_at if reevaluation else ctx.now

    bank_hits = _bank_signals(proposal, ctx, payee, as_of, events, release)
    conversation = [message for message in ctx.conversation if message.at <= ctx.now and release.after(message.at)]
    level, evidence, question, coached = _semantic_signals(ctx, release, conversation)
    contradictions, answer_features = score_answers(ctx.answers, payee, ctx.customer.name)
    contradictions = [reason for reason in contradictions if not release.covers_undated(reason.code)]
    if release.covers_undated("R12"):
        answer_features = {}

    explicit_cue = bool("R04" in bank_hits or (level == "high" and evidence) or contradictions or answer_features)
    if explicit_cue:
        constraints.append((
            "teller_only",
            _bank_reason("L2:explicit_cue", "這筆轉帳有需要行員核實的詐騙線索，已暫緩處理。"),
        ))
    clean_reevaluation = bool(
        reevaluation and _can_reevaluate(reevaluation, ctx) and not (contradictions or answer_features)
    )

    if not bank_hits.intersection({"R01", "R02", "R04"}):
        coached = {}
    retained, coach_quote, answer_reasons = _score_features(evidence, coached, answer_features)
    reasons = [_rule(code) for code in sorted(bank_hits)]
    if evidence:
        reasons.append(ReasonItem(
            code=f"R07:{level}", points=_semantic_points(retained), basis="ai_inference",
            text="對話中提到可能與這筆付款有關的詐騙線索。",
            quote=(retained or evidence)[0].quote,
        ))
    if coach_quote:
        reasons.append(ReasonItem(
            code="R08", points=SCORES["R08"], text=RULE_TEXT["R08"], basis="ai_inference", quote=coach_quote,
        ))
    reasons.extend(contradictions)
    reasons.extend(answer_reasons)

    if "R04" not in bank_hits:
        remaining = RULES["negative_cap"]
        for code in sorted(_negative_signals(proposal, ctx, payee, events, release, clean_reevaluation)):
            reason = _rule(code)
            reason.points = max(reason.points, remaining)
            remaining -= reason.points
            reasons.append(reason)
    score = sum(reason.points for reason in reasons)
    keyword_hit = ctx.semantic_status == "failed" and has_strong_keyword(conversation)
    if keyword_hit:
        reasons.append(ReasonItem(
            code="L3:keyword_fallback", basis="customer_statement",
            text="暫時無法判讀對話，請先回答問題，協助我們確認這筆轉帳。",
        ))
    degraded_hold = ctx.semantic_status == "failed" and (score >= THRESHOLDS["step_up"] or keyword_hit)
    decision, policy = _scoring_band(score, degraded_hold)
    layer: Literal[2, 3] = 3
    if constraints:
        if decision != "reject":
            decision, layer = "cooldown", 2
        policy = "teller_only" if any(policy == "teller_only" for policy, _ in constraints) else "reevaluate"
        reasons.extend(reason for _, reason in constraints)
    return _output(
        ctx, decision, layer, score, reasons, policy=policy, semantic_level=level, question=question,
        background=decision == "step_up" and payee.prior_transfers == 0,
    )
