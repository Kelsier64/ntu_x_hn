"""Shared contract types. Owned by the lead (Claude); Codex tasks must not change this file.

Spec: docs/DESIGN.md (section numbers in comments). Endpoints and events: docs/CONTRACTS.md.
Money is whole New Taiwan dollars (int). Times are timezone-aware datetimes (Asia/Taipei).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

# ---------------------------------------------------------------- identities

Actor = Literal["customer", "agent", "teller", "contact", "demo"]

# ---------------------------------------------------------------- proposals (DESIGN 6)


class TransferProposal(BaseModel):
    kind: Literal["transfer"] = "transfer"
    from_account_id: str
    payee_id: str
    amount: int = Field(gt=0)
    memo: str | None = None
    purpose: str | None = None  # what the customer said it is for, as stated (customer claim)


class AddPayeeProposal(BaseModel):
    kind: Literal["add_payee"] = "add_payee"
    bank_code: str
    account_no: str
    nickname: str


class ChangeLimitProposal(BaseModel):
    kind: Literal["change_limit"] = "change_limit"
    account_id: str
    new_daily_limit: int = Field(gt=0)


class PayBillProposal(BaseModel):
    kind: Literal["pay_bill"] = "pay_bill"
    bill_id: str
    from_account_id: str


class TrustedContactProposal(BaseModel):
    kind: Literal["trusted_contact"] = "trusted_contact"
    name: str
    phone: str
    share_details: bool = False  # 5.5: minimal info unless the customer opts in


class PredeclareProposal(BaseModel):
    kind: Literal["predeclare"] = "predeclare"
    payee_id: str
    amount: int = Field(gt=0)
    note: str | None = None


Proposal = Annotated[
    TransferProposal
    | AddPayeeProposal
    | ChangeLimitProposal
    | PayBillProposal
    | TrustedContactProposal
    | PredeclareProposal,
    Field(discriminator="kind"),
]

# ---------------------------------------------------------------- semantic evidence (DESIGN 5.7)

ScamType = Literal["investment", "fake_police", "romance", "installment", "other", "none"]


class Evidence(BaseModel):
    message_id: str
    speaker: Literal["customer", "quoted_other", "screenshot"]
    quote: str
    feature: str  # feature code shared with the question bank, e.g. "guaranteed_profit"
    negated: bool = False
    timeframe: Literal["current", "past", "hypothetical", "unclear"]
    relates_to_current_payment: Literal["yes", "no", "unclear"]


class CoachedPhrase(BaseModel):
    message_id: str
    quote: str


class SemanticResult(BaseModel):
    """Raw LLM output. The guard re-checks quotes and computes the level itself."""

    scam_type: ScamType
    evidence: list[Evidence] = []
    coached_phrases: list[CoachedPhrase] = []
    llm_level: Literal["low", "medium", "high"]  # audit and comparison only
    analysis: str = ""
    suggested_question: str = ""
    model_version: str | None = None  # filled by the caller for the audit log


SemanticStatus = Literal["sufficient", "no_context", "failed", "not_run"]  # 5.4: kept apart

# ---------------------------------------------------------------- questionnaire (DESIGN 5.6)


class QuestionOption(BaseModel):
    id: str
    label: str


class Question(BaseModel):
    id: str
    text: str
    options: list[QuestionOption]  # fixed order (5.6)
    allow_other: bool = True


class Answer(BaseModel):
    question_id: str
    option_id: str | None = None
    other_text: str | None = None
    answered_at: datetime | None = None  # set by the server; separates answers before and after a release


# ---------------------------------------------------------------- guard input (DESIGN 5.1)


class PayeeFacts(BaseModel):
    payee_id: str
    payee_key: str  # bank_code + account_no (5.5)
    added_at: datetime
    effective_at: datetime
    verified_name: str  # bank-verified holder name; never the nickname (5.3 R11)
    holder_type: Literal["self", "individual", "company", "institution"]
    prior_transfers: int  # completed transfers to this payee_key
    first_transfer_at: datetime | None = None
    watchlist: Literal["none", "suspicious", "formal_alert"] = "none"
    watchlist_updated_at: datetime | None = None  # tells a listing after a teller release apart (5.5)
    institution: str | None = None  # registry match (R13), None when not in the registry


class CustomerProfile(BaseModel):
    customer_id: str
    name: str
    history_days: int
    max_single_transfer: int  # historical, R02
    usual_daily_transfers: float  # R15
    daily_limit: int
    existing_risk_level: str | None = None  # 1.2: bank's existing detection system; demo leaves None


class Event(BaseModel):
    id: str
    customer_id: str
    type: Literal[
        "login", "limit_raised", "payee_added", "transfer", "bill_paid",
        "hold_created", "hold_released", "card_cancelled", "predeclared",
    ]
    at: datetime
    data: dict[str, Any] = {}


class Predeclaration(BaseModel):
    payee_key: str
    amount: int
    declared_at: datetime


class ConversationMessage(BaseModel):
    id: str  # "m12"
    role: Literal["customer", "agent", "external"]  # external = memo/nickname/screenshot text (6)
    text: str
    at: datetime


class GuardContext(BaseModel):
    """Everything evaluate() needs. Built by the caller; the guard reads no database or clock."""

    now: datetime
    stage: Literal["propose", "confirm", "reevaluate"]
    customer: CustomerProfile
    payee: PayeeFacts | None = None  # None for non-transfer proposals
    events: list[Event]  # this customer, last 7 days, including the current journey
    transfers_to_payee_24h: int = 0  # amount already sent to this payee_key in 24 h (R02)
    transfers_count_24h: int = 0  # R15
    transferred_today: int = 0  # layer 1 daily limit: amount already sent today from this account
    recurring_payment_match: bool = False  # R10: core found a recurring payment to this payee with a similar amount
    predeclarations: list[Predeclaration] = []
    open_holds: list[Hold] = []  # this customer's open holds (any payee)
    release: HoldRelease | None = None  # an unused teller release bound to this proposal (5.5)
    conversation: list[ConversationMessage] = []
    semantic: SemanticResult | None = None
    semantic_status: SemanticStatus = "not_run"
    answers: list[Answer] = []  # questionnaire and background-question answers so far
    questionnaire_complete: bool = False
    new_suspicious_events_since_hold: bool = False  # R16 precondition, computed by the caller


# ---------------------------------------------------------------- guard output (DESIGN 5.2–5.4)

Decision = Literal["allow", "step_up", "cooldown", "reject", "blocked"]
# allow <30 | step_up 30–59 | cooldown 60–84 or explicit cue | reject >=85 | blocked = layer 1


class ReasonItem(BaseModel):
    code: str  # "R01", "R07:high", "L1:formal_alert", "L2:open_hold"
    points: int = 0
    text: str  # plain-language reason shown to customer or teller
    basis: Literal["bank_verified", "customer_statement", "ai_inference"]  # 5.6 item 5.4
    quote: str | None = None


class GuardDecision(BaseModel):
    decision: Decision
    layer: Literal[1, 2, 3]
    score: int
    reasons: list[ReasonItem]
    release_policy: Literal["reevaluate", "teller_only"] | None = None  # set when a hold is needed
    background_question: bool = False  # 5.4: one question before the confirm card
    follow_up_question: str | None = None  # 5.7 item 2: evidence with "unclear" context
    semantic_status: SemanticStatus = "not_run"
    semantic_level: Literal["low", "medium", "high", "unavailable"] | None = None
    rules_version: str
    model_version: str | None = None


# ---------------------------------------------------------------- holds (DESIGN 5.5)


class HoldRelease(BaseModel):
    released_at: datetime
    by: str
    reason: str
    verified_reasons: list[str]
    proposal_version: str
    expires_at: datetime
    used: bool = False


class Hold(BaseModel):
    id: str
    customer_id: str
    case_id: str | None = None
    payee_key: str | None = None
    card_id: str
    proposal_version: str
    reasons: list[str]  # frozen at creation
    release_policy: Literal["reevaluate", "teller_only"]
    earliest_reeval_at: datetime | None = None
    status: Literal["open", "released", "escalated"] = "open"
    transaction_cancelled: bool = False
    release: HoldRelease | None = None
    created_at: datetime


GuardContext.model_rebuild()

# ---------------------------------------------------------------- cards (DESIGN 7, 7.1)

CardKind = Literal[
    "info", "confirm", "form", "verify", "cooldown", "questionnaire", "scam_analysis", "fraud_report",
]
CardStatus = Literal["proposed", "confirmed", "executed", "held", "cancelled", "expired", "superseded", "answered"]


class CardOption(BaseModel):
    id: str
    label: str
    action: Literal["confirm", "cancel", "answer", "message", "escalate"]


class Card(BaseModel):
    id: str
    kind: CardKind
    title: str
    body: str
    status: CardStatus
    created_at: datetime
    expires_at: datetime | None = None
    proposal: Proposal | None = None  # transaction cards
    proposal_version: str | None = None  # hash of the proposal content
    options: list[CardOption] = []
    allow_free_text: bool = True
    required: bool = False  # 7.1 / 12.2: locks only this transaction
    guard: GuardDecision | None = None
    questions: list[Question] = []  # questionnaire and background-question cards
    hold_id: str | None = None
    data: dict[str, Any] = {}  # kind-specific display data (balances, analysis result...)


# ---------------------------------------------------------------- confirm endpoint (DESIGN 7.2)


class ConfirmRequest(BaseModel):
    proposal_version: str
    idempotency_key: str


class ConfirmResult(BaseModel):
    status: Literal["needs_verification", "executed", "held", "rejected"]
    card: Card  # the confirm card in its new state
    next_card: Card | None = None  # verify card, or cooldown/questionnaire when the re-check holds it
    transaction_id: str | None = None


class AnswerRequest(BaseModel):
    answers: list[Answer] = []
    free_text: str | None = None  # goes back to the agent, never executes (7.1)


class VerifyRequest(BaseModel):
    code: str  # never logged, never sent to the model


# ---------------------------------------------------------------- teller and cases (DESIGN 5.6 item 5, 8)


class TimelineItem(BaseModel):
    at: datetime
    kind: str
    text: str


class CasePayee(BaseModel):
    nickname: str
    account_masked: str  # "008-****-0101"
    verified_name: str | None = None
    holder_type: Literal["self", "individual", "company", "institution"] | None = None
    added_at: datetime


class Case(BaseModel):
    id: str
    customer_id: str
    customer_name: str
    hold_ids: list[str]
    payee: CasePayee | None = None  # who receives the money; the verified holder is the R11 point
    release_policy: Literal["reevaluate", "teller_only"] | None = None
    earliest_reeval_at: datetime | None = None
    priority: Literal["normal", "high", "urgent"]
    status: Literal["open", "released", "kept", "reported"]
    headline: str  # "暫緩中，需行員核實：收款帳戶在可疑名單"
    proposal: Proposal | None = None
    proposal_version: str | None = None  # what the teller is reviewing; a release must echo it
    score: int
    scam_type: ScamType | None = None
    reasons: list[ReasonItem]
    timeline: list[TimelineItem]
    suggested_questions: list[str] = []
    conversation: list[ConversationMessage] = []
    feedback: Literal["correct", "false_positive"] | None = None
    created_at: datetime
    updated_at: datetime


class ReleaseRequest(BaseModel):
    reason: str = Field(min_length=1)
    verified_reasons: list[str]
    proposal_version: str  # the Case.proposal_version the teller reviewed; stale → 409 case_proposal_changed


class ContactNotification(BaseModel):
    id: str
    customer_display_name: str
    customer_phone: str  # for the "call them" button; part of the minimal info (5.5)
    message: str  # minimal by default (5.5)
    details: dict[str, Any] | None = None  # only with the customer's consent
    case_id: str
    created_at: datetime


# ---------------------------------------------------------------- server-sent events (CONTRACTS.md)


class StreamEvent(BaseModel):
    type: Literal[
        "message.delta", "message.done", "card", "card.updated",
        "case.created", "case.updated", "contact.notification", "error",
    ]
    data: dict[str, Any]
